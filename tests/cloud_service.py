# SPDX-License-Identifier: Apache-2.0
"""A stand-in for the SpriteGen cloud's CLI API on 127.0.0.1, for the offline tests of `sprite_gen.cloud`
(docs/cloud.md). A real HTTP server on a free loopback port, so the CLI's own transport, its loopback sign-in
listener and a `sprite-gen` run as a subprocess all talk to it as they would to the cloud; nothing reaches the
network and nothing is bought.

It answers the routes of the CLI contract as the cloud words them: the authorize redirect and the PKCE token
trade (S256 checked for real: the verifier's sha256 against the challenge the redirect was asked with), the
single-use rolling refresh token, `me`, `quote`, the three paid routes with their `Idempotency-Key` (a key seen
before answers with the job it made and charges nothing), `jobs`, the bundle and the files it hands back.
Every request is kept in `requests`, so a test can say how many were made and what each carried.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import re
import threading
import urllib.parse
import zipfile
from dataclasses import dataclass, field
from typing import Any

import pytest
from PIL import Image

IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9_-]{8,128}")
PRICES = {"still": 6, "state_clip": 70, "bridge_clip": 70}


@dataclass
class Asked:
    method: str
    path: str  # with its query
    headers: dict[str, str]
    body: Any = None

    @property
    def route(self) -> str:
        return urllib.parse.urlsplit(self.path).path

    @property
    def query(self) -> dict[str, str]:
        return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}


def png(size: tuple[int, int] = (24, 32), *, colour=(200, 60, 40, 255), transparent: bool = True) -> bytes:
    """A small figure: an opaque block on a clear (or opaque white) ground."""
    width, height = size
    image = Image.new("RGBA", size, (0, 0, 0, 0) if transparent else (255, 255, 255, 255))
    for x in range(width // 4, width - width // 4):
        for y in range(height // 8, height - height // 8):
            image.putpixel((x, y), (colour[0], min(255, colour[1] + 4 * y), colour[2], 255))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def bundle(character: str = "caryl", *, states: dict[str, int] | None = None, still: bool = True,
           pivots: dict[str, list[float]] | None = None, extra: dict[str, bytes] | None = None,
           anim: dict[str, Any] | None = None) -> bytes:
    """A Unity bundle as the cloud zips it: anim.json (the flat contract), each state's frames, and beside them
    the effects manifest, pivots.json and the base still."""
    states = {"Idle": 2, "Run": 3} if states is None else states
    listed = []
    files: dict[str, bytes] = {}
    for index, (name, frames) in enumerate(states.items()):
        names = [f"{name}/{name.lower()}_{n:02d}.png" for n in range(frames)]
        for n, path in enumerate(names):
            files[path] = png(colour=(40 + 60 * index, 60 + 20 * n, 200, 255))
        listed.append({"name": name, "clip": f"job_{name.lower()}", "files": names, "loop": name != "Attack1",
                       "pivot": [0.48, 0.0045], "fps": 25.0, "footfalls": [1], "ground_speed": 3.4})
    document = {"character": character, "height": 2.35, "ppu": 161.7021, "pure_motion": True, "states": listed}
    files["anim.json"] = json.dumps(document if anim is None else anim, indent=1).encode("utf-8")
    files["effects_manifest.json"] = json.dumps({"schema_version": 1, "character": character, "revision": 12,
                                                 "triggers": []}).encode("utf-8")
    files["pivots.json"] = json.dumps({character: [0.4632, 0.0]} if pivots is None else pivots).encode("utf-8")
    if still:
        files[f"{character}.png"] = png((48, 76))
    files.update(extra or {})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in files.items():
            archive.writestr(path, data)
    return buffer.getvalue()


@dataclass
class Service:
    """The cloud's state and what a test may turn: the balance, how many polls a job takes, what a job ends as,
    answers to lose after the request was taken, and the bundle it hands out."""

    credits: int = 800
    email: str = "student@example.test"
    expires_in: int = 3600
    polls: int = 2  # the poll that first answers `succeeded`
    job_ends: str = "succeeded"
    lose_answers: int = 0  # paid POSTs taken and charged, their answer never sent
    deny: bool = False  # the person refuses at the authorize page
    answer_state: str | None = None  # a state the redirect carries instead of the one it was asked with
    still: bytes = field(default_factory=png)
    bundle_zip: bytes = field(default_factory=bundle)
    bundle_sha256: str | None = None  # None: the zip's own
    revision: int = 12
    signed_host: str | None = None  # the host handed-back URLs name instead of this server's (the same server)
    moved_to: str | None = None  # a host `me` redirects to (the same server under another name)
    clip_status: str | None = None  # the status a new clip's answer names, where it names one
    requests: list[Asked] = field(default_factory=list)
    codes: dict[str, dict[str, str]] = field(default_factory=dict)
    access: set[str] = field(default_factory=set)
    refresh: set[str] = field(default_factory=set)
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    made: dict[str, dict[str, Any]] = field(default_factory=dict)  # by Idempotency-Key
    charged: list[int] = field(default_factory=list)
    coupons: list[str] = field(default_factory=list)
    _minted: int = 0
    _server: http.server.ThreadingHTTPServer | None = None

    # ---- the server ----

    def start(self) -> str:
        service = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:
                pass

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    body = raw
                asked = Asked(method, self.path, {k.lower(): v for k, v in self.headers.items()}, body)
                service.requests.append(asked)
                answer = service.answer(asked)
                if answer is None:  # taken, and the answer lost on the way
                    self.close_connection = True
                    self.connection.close()
                    return
                status, headers, data = answer
                payload = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                if not isinstance(data, bytes):
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        # a short poll: `shutdown` waits one, and every test stops its own server
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return self.origin

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    @property
    def origin(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def asked(self, route: str | None = None, method: str | None = None) -> list[Asked]:
        return [a for a in self.requests if (route is None or a.route == route) and (method is None or a.method == method)]

    def api(self) -> list[Asked]:
        """Every request to the API, the authorize page and the files apart."""
        return [a for a in self.requests if a.route.startswith("/api/")]

    # ---- its answers ----

    def _mint(self, kind: str) -> str:
        self._minted += 1
        return f"{kind}-{self._minted:04d}"

    def _tokens(self, **more: Any) -> tuple[int, dict[str, str], dict[str, Any]]:
        access, refresh = self._mint("access"), self._mint("refresh")
        self.access.add(access)
        self.refresh.add(refresh)
        return 200, {}, {"access_token": access, "refresh_token": refresh, "expires_in": self.expires_in,
                         "user": {"id": "user-1", "email": self.email, "credits": self.credits}, **more}

    def _file_url(self, path: str) -> str:
        host = self.signed_host or urllib.parse.urlsplit(self.origin).netloc
        return f"http://{host}{path}"

    @staticmethod
    def _refused(status: int, code: str) -> tuple[int, dict[str, str], dict[str, Any]]:
        return status, {}, {"ok": False, "error": code}

    def answer(self, asked: Asked) -> tuple[int, dict[str, str], Any] | None:
        route, query, body = asked.route, asked.query, asked.body
        if route == "/oauth/cli/authorize":
            return self._authorize(query)
        if route == "/api/cli/token":
            return self._token(body if isinstance(body, dict) else {})
        if route.startswith("/files/"):
            return self._file(route)
        if not route.startswith("/api/cli/"):
            return self._refused(404, "not_found")
        if route == "/api/cli/me" and self.moved_to and asked.headers.get("host") != self.moved_to:
            return 302, {"Location": f"http://{self.moved_to}{asked.path}"}, b""
        bearer = asked.headers.get("authorization", "")
        if not bearer.startswith("Bearer ") or bearer[7:] not in self.access:
            return self._refused(401, "unauthenticated")
        if route == "/api/cli/me":
            return 200, {}, {"user_id": "user-1", "email": self.email, "credits": self.credits, "credits_seq": 7,
                             "active_characters": [{"slug": "caryl", "name": "Caryl"}]}
        if route == "/api/cli/quote" and asked.method == "POST":
            return self._quote(body or {})
        if route == "/api/cli/stills" and asked.method == "POST":
            return self._paid(asked, "still", lambda job: {"job_id": job, "character_id": "char-1",
                                                           "status": "queued", "charged_credits": PRICES["still"]})
        made = re.fullmatch(r"/api/cli/characters/([^/]+)/(states|transitions)", route)
        if made and asked.method == "POST":
            slug, kind = made.groups()
            return self._clip(asked, slug, kind)
        job = re.fullmatch(r"/api/cli/jobs/([^/]+)", route)
        if job and asked.method == "GET":
            return self._job(job.group(1))
        pulled = re.fullmatch(r"/api/cli/characters/([^/]+)/bundle", route)
        if pulled and asked.method == "GET":
            sha256 = self.bundle_sha256 or hashlib.sha256(self.bundle_zip).hexdigest()
            return 200, {}, {"revision": self.revision, "sha256": sha256, "character_id": "char-1",
                             "manifest_url": self._file_url("/files/bundle/anim.json"),
                             "bundle_zip_url": self._file_url("/files/bundle/bundle.zip"),
                             "states_summary": [{"name": "Idle", "frames": 2, "approved": True}]}
        return self._refused(404, "not_found")

    def _authorize(self, query: dict[str, str]) -> tuple[int, dict[str, str], Any]:
        redirect = query.get("redirect_uri", "")
        split = urllib.parse.urlsplit(redirect)
        if (query.get("code_challenge_method") != "S256" or not query.get("code_challenge") or not query.get("state")
                or split.scheme != "http" or split.hostname != "127.0.0.1" or split.path != "/callback"):
            return self._refused(400, "invalid_request")
        state = self.answer_state or query["state"]
        if self.deny:
            back = {"error": "access_denied", "state": state}
        else:
            code = self._mint("code")
            self.codes[code] = {"challenge": query["code_challenge"], "redirect_uri": redirect,
                                "coupon": query.get("coupon", "")}
            back = {"code": code, "state": state}
        return 302, {"Location": f"{redirect}?{urllib.parse.urlencode(back)}"}, b""

    def _token(self, body: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        if body.get("grant_type") == "authorization_code":
            issued = self.codes.pop(str(body.get("code")), None)  # a code is traded once
            verifier = str(body.get("code_verifier") or "")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
            if issued is None or challenge != issued["challenge"] or body.get("redirect_uri") != issued["redirect_uri"]:
                return self._refused(400, "invalid_grant")
            if issued["coupon"]:
                self.coupons.append(issued["coupon"])
                self.credits += 800
                return self._tokens(coupon_result={"code": issued["coupon"], "credits_added": 800})
            return self._tokens()
        if body.get("grant_type") == "refresh_token":
            spent = str(body.get("refresh_token"))
            if spent not in self.refresh:  # single use: the pair it bought ended it
                return self._refused(400, "invalid_grant")
            self.refresh.discard(spent)
            return self._tokens()
        return self._refused(400, "unsupported_grant_type")

    def _quote(self, body: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        kind = body.get("kind")
        if kind not in PRICES:
            return self._refused(400, "invalid_request")
        if kind != "still":
            refusal = self._clip_refusal(body)
            if refusal:
                return refusal
        credits = PRICES[kind] * int(body.get("count", 1))
        return 200, {}, {"credits": credits, "balance": self.credits, "enough": credits <= self.credits,
                         "breakdown": [{"kind": kind, "unit": PRICES[kind], "count": int(body.get("count", 1))}]}

    def _clip_refusal(self, body: dict[str, Any]) -> tuple[int, dict[str, str], Any] | None:
        if body.get("model") != "magi_2":
            return self._refused(400, "unsupported_video_model")
        duration = body.get("duration")
        if not isinstance(duration, int) or isinstance(duration, bool) or duration < 4:
            return self._refused(400, "unsupported_duration")
        return None

    def _paid(self, asked: Asked, kind: str, answer: Any) -> tuple[int, dict[str, str], Any] | None:
        key = asked.headers.get("idempotency-key", "")
        if not IDEMPOTENCY_KEY.fullmatch(key):
            return self._refused(400, "invalid_request_id")
        if key not in self.made:  # a key seen before buys nothing again
            if PRICES[kind] > self.credits:
                return self._refused(402, "insufficient_credits")
            self.credits -= PRICES[kind]
            self.charged.append(PRICES[kind])
            job = self._mint("job")
            self.jobs[job] = {"kind": kind, "polls": 0}
            self.made[key] = answer(job)
        if self.lose_answers:
            self.lose_answers -= 1
            return None
        return 200, {}, self.made[key]

    def _clip(self, asked: Asked, slug: str, kind: str) -> tuple[int, dict[str, str], Any] | None:
        refusal = self._clip_refusal(asked.body or {})
        if refusal:
            return refusal
        board = f"{self.origin}/animator/{slug}"
        said = {"status": self.clip_status} if self.clip_status else {}
        if kind == "states":
            name = asked.body["state_name"]
            return self._paid(asked, "state_clip", lambda job: {"state_id": f"state-{name}", "job_id": job,
                                                                "board_url": f"{board}?state={name}", **said})
        name = asked.body["name"]
        return self._paid(asked, "bridge_clip", lambda job: {"transition_id": f"transition-{name}", "job_id": job,
                                                             "board_url": f"{board}?state={name}", **said})

    def _job(self, job_id: str) -> tuple[int, dict[str, str], Any]:
        job = self.jobs.get(job_id)
        if job is None:
            return self._refused(404, "not_found")
        job["polls"] += 1
        board = f"{self.origin}/animator/caryl"
        if job["polls"] < self.polls:
            return 200, {}, {"status": "queued" if job["polls"] == 1 else "running", "stage": "render",
                             "progress": round(job["polls"] / self.polls, 2), "board_url": board}
        if self.job_ends != "succeeded":
            return 200, {}, {"status": self.job_ends, "stage": "render", "progress": 1.0, "error": "provider_refused",
                             "board_url": board}
        return 200, {}, {"status": "succeeded", "stage": "done", "progress": 1.0, "board_url": board,
                         "result_preview_url": self._file_url(f"/files/jobs/{job_id}/still.png")}

    def _file(self, route: str) -> tuple[int, dict[str, str], Any]:
        if route.endswith("/still.png"):
            return 200, {"Content-Type": "image/png"}, self.still
        if route.endswith("/bundle.zip"):
            return 200, {"Content-Type": "application/zip"}, self.bundle_zip
        return self._refused(404, "not_found")


# ---- what a test of the cloud verbs starts from ----


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch):
    """The stand-in cloud, running, with every wait of the client turned off (`waits` holds what it would have
    waited). The config directory is the test's own (tests/conftest.py `own_settings`), so the sign-in file is too."""
    from sprite_gen.cloud import client

    service = Service()
    service.start()
    service.waits = []
    monkeypatch.setattr(client, "_sleep", service.waits.append)
    yield service
    service.stop()


def sign_in(service: Service, *, expires_in: int | None = None) -> dict[str, Any]:
    """A sign-in the stand-in knows, written as `sprite-gen login` writes it, without the browser round trip."""
    from sprite_gen.cloud import session

    _status, _headers, tokens = service._tokens()
    if expires_in is not None:
        tokens["expires_in"] = expires_in
    return session.store(service.origin, tokens)


def run_cli(argv: list[str]) -> int:
    """`sprite-gen <argv>` in this process: its exit code, a SystemExit's code or 1 for one that carries a line
    (printed on stderr, as the interpreter prints it)."""
    import sys

    from sprite_gen import cli

    try:
        return cli.main(argv)
    except SystemExit as exit_:
        if exit_.code is None or isinstance(exit_.code, int):
            return exit_.code or 0
        print(exit_.code, file=sys.stderr)
        return 1
