# SPDX-License-Identifier: Apache-2.0
"""A stand-in for the SpriteGen cloud's CLI API on 127.0.0.1, for the offline tests of `sprite_gen.cloud`
(docs/cloud.md). A real HTTP server on a free loopback port, so the CLI's own transport, its loopback sign-in
listener and a `sprite-gen` run as a subprocess all talk to it as they would to the cloud; nothing reaches the
network and nothing is bought.

It answers the routes of the CLI contract (the cloud's `docs/cli-api.md`) as the cloud words them:

- the authorize redirect and the PKCE token trade (S256 checked for real: the verifier's sha256 against the
  challenge the redirect was asked with), the single-use rolling refresh token, and a coupon's `coupon_result`;
- every success carries `"ok": true` and every refusal is `{"ok": false, "error": <code>}` with the contract's
  status; the refusals that carry more say it (`state_not_ready`: `state_id` and `reason`; `result_expired`:
  `expires_at`);
- the three paid routes under their `Idempotency-Key`: the first request answers 202, the same request sent again
  200 with the same body and nothing charged, and the key given to another request 409 `idempotency_key_reused`;
- a still is delivered on the chroma background it was drawn on (`chroma_key`, green unless asked magenta), keyed
  by nobody; a state is filmed from the still it names or from the character's standing still, and a bridge only
  between two states that have frames;
- the bundle names its character as an object and its base still with `keyed: false`, and its signed address
  answers 409 `bundle_changed` once the character was edited after the address was handed out.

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
from typing import Any, Callable

import pytest
from PIL import Image

IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9_-]{8,128}")
SLUG = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,38}[a-z0-9])?")
STATE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
ANCHOR = re.compile(r"(mirror:)?(first|last|frame:\d+)")
JOB_ID = re.compile(r"job-\d{4}")
PRICES = {"still": 6, "state_clip": 70, "bridge_clip": 70}
QUALITIES = ("low", "medium", "high", "xhigh", "max")
DIRECTIONS = ("side", "front", "back", "front_diagonal", "back_diagonal")
STATE_KINDS = ("loop", "oneshot", "phased")
KEY_COLOURS = {"green": (0, 255, 0, 255), "magenta": (255, 0, 255, 255)}
PROMPT_MAX = 2000
SECONDS = (4, 30)
EXPIRES_AT = "2026-12-02T03:20:31.000Z"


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


def png(size: tuple[int, int] = (24, 32), *, colour=(200, 60, 40, 255), transparent: bool = True,
        chroma: str | None = None) -> bytes:
    """A small figure: an opaque block on a clear ground, an opaque white one, or the `chroma` key's (green or
    magenta) as the cloud draws a still on."""
    width, height = size
    ground = KEY_COLOURS[chroma] if chroma else (0, 0, 0, 0) if transparent else (255, 255, 255, 255)
    image = Image.new("RGBA", size, ground)
    for x in range(width // 4, width - width // 4):
        for y in range(height // 8, height - height // 8):
            image.putpixel((x, y), (colour[0], min(255, colour[1] + (100 * y) // height), colour[2], 255))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def bundle(character: str = "caryl", *, states: dict[str, int] | None = None, still: bool = True,
           still_key: str | None = "green", pivots: dict[str, list[float]] | None = None,
           extra: dict[str, bytes] | None = None, anim: dict[str, Any] | None = None) -> bytes:
    """A Unity bundle as the cloud zips it, entries stored uncompressed: anim.json (the flat contract), each
    state's frames (their background already out), and beside them the effects manifest, pivots.json and the base
    still on its chroma background as it was drawn (`still_key`; None: a still with its background already out)."""
    states = {"Idle": 2, "Run": 3} if states is None else states
    listed = []
    files: dict[str, bytes] = {}
    for index, (name, frames) in enumerate(states.items()):
        names = [f"{name}/{name.lower()}_{n:02d}.png" for n in range(frames)]
        for n, path in enumerate(names):
            files[path] = png(colour=(40 + 60 * index, 60 + 20 * n, 200, 255))
        listed.append({"name": name, "clip": f"job_{name.lower()}", "files": names, "loop": name != "Attack1",
                       "pivot": [0.48, 0.0045], "fps": 25.0, "phase_marks": [], "ground_speed": 3.4,
                       "foot_speeds": [], "footfalls": [1], "after": []})
    document = {"character": character, "height": 2.35, "ppu": 161.7021, "pure_motion": True, "states": listed}
    files["anim.json"] = json.dumps(document if anim is None else anim, indent=1).encode("utf-8")
    files["pivots.json"] = json.dumps({character: [0.4632, 0.0]} if pivots is None else pivots).encode("utf-8")
    files["effects_manifest.json"] = json.dumps({"schema_version": 1, "character": character, "revision": 12,
                                                 "triggers": []}).encode("utf-8")
    if still:
        files[f"{character}.png"] = png((48, 76), chroma=still_key)
    files.update(extra or {})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for path, data in files.items():
            archive.writestr(path, data)
    return buffer.getvalue()


@dataclass
class Service:
    """The cloud's state and what a test may turn: the balance, how many polls a job takes, what a job ends as,
    answers to lose after the request was taken, the stills and bundle it hands out, and its refusals."""

    credits: int = 800
    email: str = "student@example.test"
    expires_in: int = 3600
    polls: int = 2  # the poll that first answers `succeeded`
    job_ends: str = "succeeded"
    lose_answers: int = 0  # paid POSTs taken and charged, their answer never sent
    deny: bool = False  # the person refuses at the authorize page
    answer_state: str | None = None  # a state the redirect carries instead of the one it was asked with
    coupon_error: str | None = None  # the code a coupon is refused with (the sign-in goes through)
    still: bytes | None = None  # the picture every still job delivers; None: a figure on the job's chroma key
    bundle_zip: bytes = field(default_factory=bundle)
    bundle_sha256: str | None = None  # None: the zip's own
    base_still_key: str | None = "green"  # the chroma key `base_still` names; None: `base_still` is null
    bundle_empty: bool = False  # the bundle holds nothing: 409 bundle_empty
    edits: list[bytes] = field(default_factory=list)  # the character edited after each bundle answer, in turn
    revision: int = 12
    job_expired_at: str | None = None  # a job asked for answers 410 result_expired with this expires_at
    signed_host: str | None = None  # the host handed-back URLs name instead of this server's (the same server)
    moved_to: str | None = None  # a host `me` redirects to (the same server under another name)
    clip_status: str | None = None  # the status a new clip's answer names instead of `queued`
    requests: list[Asked] = field(default_factory=list)
    codes: dict[str, dict[str, str]] = field(default_factory=dict)
    access: set[str] = field(default_factory=set)
    refresh: set[str] = field(default_factory=set)
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    made: dict[str, dict[str, Any]] = field(default_factory=dict)  # by Idempotency-Key: the request and its answer
    characters: dict[str, dict[str, Any]] = field(default_factory=dict)  # by slug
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
        """Every request to the API: the authorize page and the files it hands out (a picture, a signed bundle)
        apart."""
        return [a for a in self.requests
                if a.route.startswith("/api/") and not a.route.startswith(("/api/files/", "/api/cli/bundles/"))]

    def picture(self, key: str = "green") -> bytes:
        """The picture a still job drawn on `key` delivers."""
        return self.still if self.still is not None else png(chroma=key)

    def seed_state(self, slug: str, name: str) -> dict[str, Any]:
        """A state of `slug` (made if it is not there) whose clip is done: it has frames to play."""
        character = self.character(slug)
        character["states"][name] = {"id": f"state-{name}", "job": None}
        return character

    # ---- its answers ----

    def _mint(self, kind: str) -> str:
        self._minted += 1
        return f"{kind}-{self._minted:04d}"

    def character(self, slug: str) -> dict[str, Any]:
        if slug not in self.characters:
            self.characters[slug] = {"id": f"char-{len(self.characters) + 1}", "slug": slug, "name": slug,
                                     "base_job": None, "states": {}, "transitions": {}}
        return self.characters[slug]

    def _board(self, character: dict[str, Any], **which: str) -> str:
        return f"{self.origin}/animator/{character['id']}" + (f"?{urllib.parse.urlencode(which)}" if which else "")

    def _tokens(self, **more: Any) -> tuple[int, dict[str, str], dict[str, Any]]:
        access, refresh = self._mint("access"), self._mint("refresh")
        self.access.add(access)
        self.refresh.add(refresh)
        return 200, {}, {"ok": True, "token_type": "Bearer", "access_token": access, "refresh_token": refresh,
                         "expires_in": self.expires_in,
                         "user": {"id": "user-1", "email": self.email, "credits": self.credits, "credits_seq": 1},
                         **more}

    def _file_url(self, path: str) -> str:
        host = self.signed_host or urllib.parse.urlsplit(self.origin).netloc
        return f"http://{host}{path}"

    @staticmethod
    def _refused(status: int, code: str, **more: Any) -> tuple[int, dict[str, str], dict[str, Any]]:
        return status, {}, {"ok": False, "error": code, **more}

    def answer(self, asked: Asked) -> tuple[int, dict[str, str], Any] | None:
        route, query, body = asked.route, asked.query, asked.body
        if route == "/oauth/cli/authorize":
            return self._authorize(query)
        if route == "/api/cli/token":
            return self._token(body if isinstance(body, dict) else {})
        if route.startswith("/api/files/"):
            return self._file(route)
        signed = re.fullmatch(r"/api/cli/bundles/([^/]+)/(bundle\.zip|manifest\.json)", route)
        if signed:  # a signed address: no bearer
            return self._signed(*signed.groups())
        if not route.startswith("/api/cli/"):
            return self._refused(404, "not_found")
        if route == "/api/cli/me" and self.moved_to and asked.headers.get("host") != self.moved_to:
            return 302, {"Location": f"http://{self.moved_to}{asked.path}"}, b""
        bearer = asked.headers.get("authorization", "")
        if not bearer.startswith("Bearer ") or bearer[7:] not in self.access:
            return 401, {"WWW-Authenticate": "Bearer"}, {"ok": False, "error": "unauthenticated"}
        if asked.method == "POST" and not isinstance(body, dict):
            return self._refused(400, "bad_request")
        if route == "/api/cli/me":
            return self._me()
        if route == "/api/cli/quote" and asked.method == "POST":
            return self._quote(body)
        if route == "/api/cli/stills" and asked.method == "POST":
            return self._still(asked)
        made = re.fullmatch(r"/api/cli/characters/([^/]+)/(states|transitions)", route)
        if made and asked.method == "POST":
            slug, kind = made.groups()
            if not SLUG.fullmatch(slug):
                return self._refused(400, "invalid_slug")
            return self._state(asked, slug) if kind == "states" else self._transition(asked, slug)
        job = re.fullmatch(r"/api/cli/jobs/([^/]+)", route)
        if job and asked.method == "GET":
            return self._job(job.group(1))
        pulled = re.fullmatch(r"/api/cli/characters/([^/]+)/bundle", route)
        if pulled and asked.method == "GET":
            return self._bundle(pulled.group(1), query)
        return self._refused(404, "not_found")

    def _authorize(self, query: dict[str, str]) -> tuple[int, dict[str, str], Any]:
        redirect = query.get("redirect_uri", "")
        split = urllib.parse.urlsplit(redirect)
        if (query.get("code_challenge_method") != "S256" or not query.get("code_challenge") or not query.get("state")
                or split.scheme != "http" or split.hostname != "127.0.0.1" or split.path != "/callback"):
            return 400, {"Content-Type": "text/html"}, b"<p>not a sign-in this page takes</p>"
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
                if self.coupon_error:
                    return self._tokens(coupon_result={"ok": False, "error": self.coupon_error})
                self.coupons.append(issued["coupon"])
                self.credits += 800  # registered before the tokens are issued: `user.credits` holds it
                return self._tokens(coupon_result={"ok": True, "code": issued["coupon"], "granted": 800,
                                                   "expires_at": None})
            return self._tokens()
        if body.get("grant_type") == "refresh_token":
            spent = str(body.get("refresh_token"))
            if spent not in self.refresh:  # single use: the pair it bought ended it
                return self._refused(400, "invalid_grant")
            self.refresh.discard(spent)
            return self._tokens()
        return self._refused(400, "unsupported_grant_type")

    def _me(self) -> tuple[int, dict[str, str], Any]:
        return 200, {}, {"ok": True, "user_id": "user-1", "email": self.email, "credits": self.credits,
                         "credits_seq": 7, "active_characters": [
                             {"id": c["id"], "slug": c["slug"], "name": c["name"], "export_revision": self.revision,
                              "has_base_still": c["base_job"] is not None, "updated_at": EXPIRES_AT,
                              "board_url": self._board(c)} for c in self.characters.values()]}

    def _quote(self, body: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        kind = body.get("kind")
        if kind not in PRICES:
            return self._refused(400, "invalid_kind")
        count = body.get("count", 1)
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100:
            return self._refused(400, "invalid_count")
        if kind == "still":
            quality = body.get("quality", "medium")
            if quality not in QUALITIES:
                return self._refused(400, "unsupported_quality")
            detail: dict[str, Any] = {"quality": quality}
        else:
            refusal = self._clip_refusal(body)
            if refusal:
                return refusal
            detail = {"model": body["model"], "duration": body["duration"], "resolution": "1080p"}
        credits = PRICES[kind] * count
        return 200, {}, {"ok": True, "credits": credits, "balance": self.credits, "enough": credits <= self.credits,
                         "breakdown": {"kind": kind, "count": count, "unit_credits": PRICES[kind], **detail}}

    @staticmethod
    def _prompt_refusal(body: dict[str, Any]) -> tuple[int, dict[str, str], Any] | None:
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > PROMPT_MAX:
            return Service._refused(400, "invalid_prompt")
        return None

    def _clip_refusal(self, body: dict[str, Any]) -> tuple[int, dict[str, str], Any] | None:
        if body.get("model") != "magi_2":
            return self._refused(400, "unsupported_video_model")
        duration = body.get("duration")
        if not isinstance(duration, int) or isinstance(duration, bool) or not SECONDS[0] <= duration <= SECONDS[1]:
            return self._refused(400, "unsupported_duration")
        return None

    def _paid(self, asked: Asked, kind: str, first: Callable[[], Any],
              start: Callable[[str], dict[str, Any]]) -> tuple[int, dict[str, str], Any] | None:
        """One paid start under its key: `first` refuses what only a new job is refused for, `start` makes the
        job's answer. The same request again is that answer (200, nothing charged); another request under the
        key is 409 idempotency_key_reused."""
        key = asked.headers.get("idempotency-key", "")
        if not IDEMPOTENCY_KEY.fullmatch(key):
            return self._refused(400, "invalid_request_id")
        request = (asked.route, json.dumps(asked.body, sort_keys=True))
        held = self.made.get(key)
        if held is None:
            refusal = first()
            if refusal:
                return refusal
            if PRICES[kind] > self.credits:
                return self._refused(402, "insufficient_credits")
            self.credits -= PRICES[kind]
            self.charged.append(PRICES[kind])
            job = self._mint("job")
            self.jobs[job] = {"kind": kind, "polls": 0, "status": "queued"}
            held = self.made[key] = {"request": request, "answer": {"ok": True, **start(job)}}
            status = 202
        elif held["request"] != request:
            return self._refused(409, "idempotency_key_reused")
        else:
            status = 200
        if self.lose_answers:
            self.lose_answers -= 1
            return None
        return status, {}, held["answer"]

    def _still(self, asked: Asked) -> tuple[int, dict[str, str], Any] | None:
        body = asked.body
        refusal = self._prompt_refusal(body)
        if refusal:
            return refusal
        if body.get("quality", "medium") not in QUALITIES:
            return self._refused(400, "unsupported_quality")
        slug = body.get("character_slug")
        if slug is not None and (not isinstance(slug, str) or not SLUG.fullmatch(slug)):
            return self._refused(400, "invalid_slug")
        if body.get("aspect_ratio", "1:1") != "1:1":
            return self._refused(400, "unsupported_aspect_ratio")
        if not isinstance(body.get("transparent", False), bool):
            return self._refused(400, "bad_request")
        if body.get("direction", "side") not in DIRECTIONS:
            return self._refused(400, "unsupported_direction")
        key = body.get("chroma_key", "green")
        if key not in KEY_COLOURS:
            return self._refused(400, "invalid_edit")
        ref = body.get("ref_base_id")
        if ref is not None and (not isinstance(ref, str) or not JOB_ID.fullmatch(ref)):
            return self._refused(400, "invalid_base_id")

        def first() -> Any:
            if ref is not None and self.jobs.get(ref, {}).get("kind") != "still":
                return self._refused(404, "base_not_found")
            return None

        def start(job: str) -> dict[str, Any]:
            self.jobs[job]["chroma_key"] = key
            character = None
            if slug is not None:
                character = self.character(slug)
                character["base_job"] = character["base_job"] or job  # its first still is its standing still
                self.jobs[job]["character"] = slug
            return {"job_id": job, "status": "queued", "charged_credits": PRICES["still"],
                    "character_id": character["id"] if character else None, "chroma_key": key,
                    **({"board_url": self._board(character)} if character else {})}

        return self._paid(asked, "still", first, start)

    def _standing(self, state: dict[str, Any]) -> str:
        """Whether a state has frames to play: `ready`, or why not."""
        if state["job"] is None:
            return "ready"
        status = self.jobs[state["job"]]["status"]
        return "ready" if status == "succeeded" else "clip_failed" if status == "failed" else "clip_running"

    def _state(self, asked: Asked, slug: str) -> tuple[int, dict[str, str], Any] | None:
        body = asked.body
        name = body.get("state_name")
        if not isinstance(name, str) or not STATE_NAME.fullmatch(name):
            return self._refused(400, "invalid_state_name")
        if body.get("kind") not in STATE_KINDS:
            return self._refused(400, "invalid_kind")
        refusal = self._prompt_refusal(body) or self._clip_refusal(body)
        if refusal:
            return refusal
        named = body.get("still_job_id")
        if named is not None and (not isinstance(named, str) or not JOB_ID.fullmatch(named)):
            return self._refused(400, "invalid_base_id")
        still: list[str] = []

        def first() -> Any:
            character = self.characters.get(slug)
            wanted = named or (character["base_job"] if character else None)
            if wanted is None:  # no still named, and no standing still to film from
                return self._refused(400, "invalid_base_id")
            job = self.jobs.get(wanted)
            if job is None or job["kind"] != "still":
                return self._refused(404, "base_not_found")
            if job["status"] != "succeeded":
                return self._refused(409, "still_not_ready")
            still.append(wanted)
            return None

        def start(job: str) -> dict[str, Any]:
            character = self.character(slug)
            character["base_job"] = character["base_job"] or still[0]  # its first state's still stands for it
            state = character["states"].setdefault(name, {"id": f"state-{name}", "job": None})
            state["job"] = job
            self.jobs[job].update(character=slug, state=state["id"])
            return {"state_id": state["id"], "job_id": job, "status": self.clip_status or "queued",
                    "charged_credits": PRICES["state_clip"], "board_url": self._board(character, state=state["id"])}

        return self._paid(asked, "state_clip", first, start)

    def _transition(self, asked: Asked, slug: str) -> tuple[int, dict[str, str], Any] | None:
        body = asked.body
        for field_ in ("name", "from_state", "to_state"):
            if not isinstance(body.get(field_), str) or not STATE_NAME.fullmatch(body[field_]):
                return self._refused(400, "invalid_state_name")
        for field_ in ("from_anchor", "to_anchor"):
            if not isinstance(body.get(field_), str) or not ANCHOR.fullmatch(body[field_]):
                return self._refused(400, "invalid_anchor")
        refusal = self._prompt_refusal(body) or self._clip_refusal(body)
        if refusal:
            return refusal
        character = self.characters.get(slug)
        if character is None:  # a bridge makes no character
            return self._refused(404, "character_not_found")
        ends = []
        for field_ in ("from_state", "to_state"):
            state = character["states"].get(body[field_])
            if state is None:
                return self._refused(404, "state_not_found")
            ends.append(state)
        name = body["name"]

        def first() -> Any:
            for state in ends:
                standing = self._standing(state)
                if standing != "ready":
                    return self._refused(409, "state_not_ready", state_id=state["id"], reason=standing)
            return None

        def start(job: str) -> dict[str, Any]:
            transition = character["transitions"].setdefault(name, f"transition-{name}")
            self.jobs[job].update(character=slug, transition=transition)
            return {"transition_id": transition, "job_id": job, "status": self.clip_status or "queued",
                    "charged_credits": PRICES["bridge_clip"], "board_url": self._board(character, transition=transition)}

        return self._paid(asked, "bridge_clip", first, start)

    def _job(self, job_id: str) -> tuple[int, dict[str, str], Any]:
        job = self.jobs.get(job_id)
        if job is None:
            return self._refused(404, "job_not_found")
        if self.job_expired_at:
            return self._refused(410, "result_expired", expires_at=self.job_expired_at)
        job["polls"] += 1
        if job["status"] not in ("succeeded", "failed"):  # an ended job stays as it ended
            job["status"] = ("queued" if job["polls"] == 1 else "running") if job["polls"] < self.polls else self.job_ends
        status, character = job["status"], self.characters.get(job.get("character", ""))
        board = None
        if character is not None:
            board = self._board(character, **({"state": job["state"]} if "state" in job else {}),
                                **({"transition": job["transition"]} if "transition" in job else {}))
        answer: dict[str, Any] = {
            "ok": True, "job_id": job_id, "status": status, "stage": "done" if status == "succeeded" else "render",
            "progress": 1.0 if status in ("succeeded", "failed") else round(job["polls"] / self.polls, 2),
            "board_url": board, "credits": PRICES[job["kind"]],
            "charged_credits": PRICES[job["kind"]] if status == "succeeded" else 0, "refunded_credits": 0,
            "expires_at": None}
        if status == "failed":
            answer.update(error="provider_refused", error_message="the provider refused to make it")
        if status == "succeeded":
            name = "still.png" if job["kind"] == "still" else "preview_strip.webp"
            answer["result_preview_url"] = self._file_url(f"/api/files/jobs/{job_id}/{name}")
        if job["kind"] == "still":
            answer["chroma_key"] = job["chroma_key"]
        return 200, {}, answer

    def _bundle(self, slug: str, query: dict[str, str]) -> tuple[int, dict[str, str], Any]:
        if not SLUG.fullmatch(slug):
            return self._refused(400, "invalid_slug")
        if query.get("format", "unity") != "unity":
            return self._refused(400, "unsupported_format")
        if query.get("only_approved", "true") not in ("true", "false"):
            return self._refused(400, "invalid_edit")
        if self.bundle_empty:
            return self._refused(409, "bundle_empty")
        character = self.character(slug)  # a character pulled that was never made here is made for the pull
        token = f"rev{self.revision}"
        try:
            with zipfile.ZipFile(io.BytesIO(self.bundle_zip)) as archive:
                held = set(archive.namelist())
                listed = json.loads(archive.read("anim.json")).get("states", [])
            summary = [{"name": s["name"], "kind": "state", "approval_status": "approved", "frames": len(s["files"]),
                        "included": True} for s in listed]
        except (zipfile.BadZipFile, KeyError, ValueError, TypeError, AttributeError):
            held, summary = set(), []
        still = f"{slug}.png"
        answer = {
            "ok": True, "character": {"id": character["id"], "slug": slug, "name": character["name"]},
            "revision": self.revision, "sha256": self.bundle_sha256 or hashlib.sha256(self.bundle_zip).hexdigest(),
            "bytes": len(self.bundle_zip), "manifest_url": self._file_url(f"/api/cli/bundles/{token}/manifest.json"),
            "bundle_zip_url": self._file_url(f"/api/cli/bundles/{token}/bundle.zip"), "expires_at": EXPIRES_AT,
            "states_summary": summary,
            "base_still": ({"file": still, "chroma_key": self.base_still_key, "keyed": False}
                           if still in held and self.base_still_key else None),
            "board_url": self._board(character)}
        if self.edits:  # edited on the board after this answer: the address handed out is stale
            self.bundle_zip = self.edits.pop(0)
            self.revision += 1
        return 200, {}, answer

    def _signed(self, token: str, name: str) -> tuple[int, dict[str, str], Any]:
        if token != f"rev{self.revision}":
            return self._refused(409, "bundle_changed")
        if name == "bundle.zip":
            return 200, {"Content-Type": "application/zip"}, self.bundle_zip
        with zipfile.ZipFile(io.BytesIO(self.bundle_zip)) as archive:
            return 200, {"Content-Type": "application/json"}, archive.read("anim.json")

    def _file(self, route: str) -> tuple[int, dict[str, str], Any]:
        found = re.fullmatch(r"/api/files/jobs/([^/]+)/(still\.png|preview_strip\.webp)", route)
        job = self.jobs.get(found.group(1)) if found else None
        if job is None:
            return self._refused(404, "not_found")
        if found.group(2) == "still.png":
            return 200, {"Content-Type": "image/png"}, self.picture(job.get("chroma_key", "green"))
        return 200, {"Content-Type": "image/webp"}, b"RIFF\x00\x00\x00\x00WEBP"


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
