# SPDX-License-Identifier: Apache-2.0
"""Higgsfield image and video generation: which credential a call runs on, what a model takes, and one job from
its request to the bytes it made. The image provider (`higgsfield_provider`) and `video --provider higgsfield` both
run through here (docs/gen.md "Higgsfield").

Two routes, in a fixed order, the order every provider keeps (`base.logins_on`):

1. The official `higgsfield` CLI signed in to the person's own subscription (`higgsfield auth login`). The binary
   signs itself in; this module never reads, stores or forwards its token. `higgsfield account status --json`
   answers exit 0 signed in and exit 2 with the hint `hf auth login` when no usable login is here; any other
   answer is refused rather than guessed (CLI 1.1.20, measured 2026-12-01). `SPRITE_GEN_LOGINS=off` asks the
   binary nothing.
2. Only when no login is here: the official REST API on an API key, `Authorization: Key <id>:<secret>`, from
   `HF_API_KEY_ID` + `HF_API_KEY_SECRET` or `HF_CREDENTIALS` (`<id>:<secret>`) — prepaid and billed per call, so
   it says so on stderr before anything is sent (`base.announce_api_billing`). Where its calls go is `address`
   (`higgsfield`, `SPRITE_GEN_HIGGSFIELD_BASE_URL`), read at each call.

A login that is here but fails never switches to the key, and neither route is tried after the other failed.

What a model takes is the model's own declaration, read before anything is bought, so a flag it does not take is
refused instead of dropped (No Silent Fallback). On the CLI that is `higgsfield model get <job_type> --json`; the
REST API documents its models one page each and offers no listing, so `API_MODELS` holds the endpoints whose pages
were read (docs.higgsfield.ai, 2026-12-01; MAGI-2's in the model catalog, 2026-12-02), and `--model` names one of
those there, or the CLI job type that is one of them (`API_JOB_TYPES`).

One job: create, wait, download. On the CLI `higgsfield generate create <job_type> --<param>=<value>... --json`
answers the new job ids, local media paths are uploaded by the binary itself (`--image-references=`,
`--start-image=`, `--end-image=`), `higgsfield generate wait <id> --json --timeout=<n>s` the finished job with its
`result_url` (exit 3 and `timed out waiting for job` when the time ran out). On the API `POST /{model}` answers
`request_id`, `GET /requests/{id}/status` the status and `images[].url` or `video.url`, and a local still is
uploaded first (`POST /files/generate-upload-url`, then a `PUT` of its bytes to the signed `upload_url`, its
`public_url` going in the body). A job is `queued`, `in_progress`, then `completed`, or `failed`, `nsfw` (a
moderation block) or `canceled`.

Truth is the bytes downloaded. Tokens, signed upload URLs and result URLs are never printed or written to a report:
a report keeps the job id (what a later run asks for again) and the result's host.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from PIL import Image, UnidentifiedImageError

from . import address, refusal, retry, xai
from .base import (
    CAUSE_LOGIN,
    CAUSE_USAGE,
    LOGINS_ENV,
    LOGINS_OFF,
    ProviderCannotRun,
    announce_api_billing,
    env_api_key,
    logins_on,
    provider_binary,
    provider_subprocess_env,
)

BINARY = "higgsfield"
AUTH_SOURCE_LOGIN = "higgsfield-login"
AUTH_SOURCE_API_KEY = "higgsfield-api-key"
CREDENTIALS_ENV = "HF_CREDENTIALS"
KEY_ID_ENV = "HF_API_KEY_ID"
KEY_SECRET_ENV = "HF_API_KEY_SECRET"
LOGIN_COMMAND = "higgsfield auth login"
LOGIN_HINT = f"`{LOGIN_COMMAND}` signs your Higgsfield subscription in"
KEY_HINT = (f"export {KEY_ID_ENV}=<API key id> {KEY_SECRET_ENV}=<API key secret> "
            f"(or {CREDENTIALS_ENV}=<id>:<secret>), billed per call")
TRANSPORT_CLI = "higgsfield-cli"
TRANSPORT_API = "higgsfield-api"

NOT_SIGNED_IN_EXIT = 2  # `account status` with no usable login (CLI 1.1.20); every other failure is not known
STATUS_TIMEOUT_SECONDS = 30
CLI_TIMEOUT_SECONDS = 180  # one `model get`, `generate create` (it uploads the media) or `generate get`
WAIT_GRACE_SECONDS = 60  # past the binary's own `--timeout`, before its `generate wait` is stopped
HTTP_TIMEOUT_SECONDS = xai.HTTP_TIMEOUT_SECONDS
POLL_INTERVAL_SECONDS = 3.0  # the CLI's own wait interval; the API docs start polls at two seconds
DOWNLOAD_ATTEMPTS = 3

KIND_IMAGE, KIND_VIDEO = "image", "video"
# The defaults, chosen on the costs `higgsfield generate cost` answered and the parameters `model get` declared
# (2026-12-01). GPT Image 2.6: 0.75 credits at its own defaults, the whole shared `--quality` vocabulary, 1k/2k/4k,
# references, PNG. Seedance 2.0 Mini: the cheapest clip that takes every `video` mode — a start frame, an end frame
# (alone too) and up to nine references — 2 credits for 4 s at 480p; it takes 4..15 s.
DEFAULT_IMAGE_MODEL = "gpt_image_2_6"
DEFAULT_VIDEO_MODEL = "seedance_2_0_mini"
# On the API key: the documented endpoints nearest those (no GPT Image or Seedance Mini is documented there).
API_DEFAULT_IMAGE_MODEL = "xai/grok-imagine-image-2.0"
API_IMAGE_TO_VIDEO = "bytedance/seedance-2.0/image-to-video"
API_REFERENCE_TO_VIDEO = "bytedance/seedance-2.0/reference-to-video"
API_MAGI_2 = "sand/magi-2/image-to-video"

DONE = "completed"
POLICY_STATUS = "nsfw"
ENDED_STATUSES = ("failed", POLICY_STATUS, "canceled", "cancelled")

# The media a request carries, by role, and the flag of sprite-gen's that gives each.
ROLE_REFS, ROLE_START, ROLE_END, ROLE_MASK = "refs", "start", "end", "mask"
# CLI parameter -> (role, the binary's flag for it). The binary uploads a local path given to one of these.
CLI_MEDIA = {"image_references": (ROLE_REFS, "--image-references"), "start_image": (ROLE_START, "--start-image"),
             "end_image": (ROLE_END, "--end-image")}
# The one medium the binary has no flag to upload for: `--mask` takes a media object, so the mask is uploaded first
# (`_cli_upload`). Higgsfield documents neither the object nor which side of a mask is redrawn, and the services behind
# its models differ in that, so a mask goes only to the models whose own maker documents it: Nano Banana 3, "White
# pixels (> 127) are editable; black pixels (<= 127) remain preserved" (ai.google.dev, image generation, "Hard
# mask-based editing", 2026-12-21), the form `GenRequest.mask` has. Any other model declaring `mask` refuses it.
CLI_MASK = "mask"
MASK_MODELS = ("nano_banana_3",)
MEDIA_TYPES = ("image/png", "image/jpeg", "image/webp")


@dataclass(frozen=True)
class Spec:
    """What one model takes: its parameters other than the prompt and the media (`enum`, `minimum`, `maximum`
    where declared), which parameter carries each media role, the roles it must be given, and at most how many."""

    name: str
    kind: str
    params: dict[str, dict[str, Any]]
    media: dict[str, str]
    transport: str
    required: tuple[str, ...] = ()
    most: dict[str, int] = field(default_factory=dict)


def _enum(*values: str) -> dict[str, Any]:
    return {"type": "string", "enum": list(values)}


def _span(low: int, high: int) -> dict[str, Any]:
    return {"type": "integer", "minimum": low, "maximum": high}


_BOOLEAN = {"type": "boolean"}
_SEEDANCE_RESOLUTIONS = _enum("480p", "720p", "1080p", "4k")


def _api(name: str, kind: str, params: dict[str, dict[str, Any]], media: dict[str, str], *,
         required: tuple[str, ...] = (), most: dict[str, int] | None = None) -> tuple[str, Spec]:
    return name, Spec(name, kind, params, media, TRANSPORT_API, required, most or {})


# The REST endpoints whose pages were read (docs.higgsfield.ai/docs/models/..., 2026-12-01): grok-image-2
# generate-and-edit, z-image-turbo generate, seedance-2 image-to-video and reference-to-video, kling-3 standard and
# pro image-to-video. Kling names its pinned last frame `last_image_url`, Seedance `end_image_url`.
# MAGI-2 image-to-video has no page there. The index of those docs (/docs/llms.txt) names the model catalog as where
# a model's endpoint and schema are, and its page there was read (2026-12-02):
# console.higgsfield.ai/models/sand/magi-2/image-to-video. A closed schema (`additionalProperties: false`): a start
# frame, an end frame under Seedance's name, 4..30 s, 1080p alone, and sound unless `generate_audio` is false.
API_MODELS: dict[str, Spec] = dict((
    _api(API_DEFAULT_IMAGE_MODEL, KIND_IMAGE, {
        "aspect_ratio": _enum("auto", "1:1", "1:2", "2:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16"),
        "quality": _enum("low", "medium"), "resolution": _enum("1k", "2k")},
        {ROLE_REFS: "image_urls"}, most={ROLE_REFS: 10}),
    _api("z-image/turbo", KIND_IMAGE, {
        "aspect_ratio": _enum("1:1", "2:3", "3:2", "3:4", "4:3", "7:9", "9:7", "9:16", "16:9", "21:9"),
        "resolution": _enum("1k", "2k")}, {}),
    _api(API_IMAGE_TO_VIDEO, KIND_VIDEO, {
        "duration": _span(4, 15), "resolution": _SEEDANCE_RESOLUTIONS, "generate_audio": _BOOLEAN},
        {ROLE_START: "image_url", ROLE_END: "end_image_url"}, required=(ROLE_START,)),
    _api(API_REFERENCE_TO_VIDEO, KIND_VIDEO, {
        "duration": _span(4, 15), "resolution": _SEEDANCE_RESOLUTIONS, "generate_audio": _BOOLEAN,
        "aspect_ratio": _enum("16:9", "4:3", "1:1", "3:4", "9:16", "21:9")},
        {ROLE_REFS: "image_urls"}, required=(ROLE_REFS,), most={ROLE_REFS: 9}),
    *(_api(f"kling-video/v3.0/{tier}/image-to-video", KIND_VIDEO, {"duration": _span(3, 15)},
           {ROLE_START: "image_url", ROLE_END: "last_image_url"}, required=(ROLE_START,)) for tier in ("std", "pro")),
    _api(API_MAGI_2, KIND_VIDEO, {
        "duration": _span(4, 30), "resolution": _enum("1080p"), "generate_audio": _BOOLEAN,
        "aspect_ratio": _enum("21:9", "16:9", "4:3", "1:1", "3:4", "9:16")},
        {ROLE_START: "image_url", ROLE_END: "end_image_url"}, required=(ROLE_START,)),
))
# A CLI job type that names one of those endpoints on the key: `--model magi_2` animates a still there as it does on
# the login (the job type's reference and text modes are other endpoints, not in the table), and the charge line and
# the report name the endpoint. The login route turns no name into another.
API_JOB_TYPES = {"magi_2": API_MAGI_2}


# --- credentials ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Credential:
    source: str  # AUTH_SOURCE_LOGIN | AUTH_SOURCE_API_KEY
    token: str | None = field(default=None, repr=False)  # `<id>:<secret>` on the key; None on the login
    key_env: str | None = None  # which variable(s) the key came from


Spawn = Callable[..., "subprocess.CompletedProcess[str]"]


def _spawn(argv: list[str], *, env: Mapping[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
    """The one place the binary runs. It writes UTF-8; what is read is JSON and its own error lines."""
    return subprocess.run(argv, env=dict(env), capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout)


def _cli(args: list[str], *, timeout: float, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return _spawn([provider_binary(BINARY), *args], env=provider_subprocess_env(env), timeout=timeout)


def _said(done: subprocess.CompletedProcess[str]) -> str:
    """What the binary said when it refused, on one line, keys and URL query strings masked."""
    text = (done.stderr or done.stdout or "").strip().replace("\n", " ")
    return refusal.redact(text)[:400] or f"exit {done.returncode} and nothing said"


def login(env: Mapping[str, str] | None = None) -> bool:
    """Whether the binary is signed in here. False: it is not installed, or it says no usable login is here
    (exit NOT_SIGNED_IN_EXIT). An answer that cannot be read is refused — not knowing is not the same as no login,
    and the key bills per call."""
    try:
        done = _cli(["account", "status", "--json"], timeout=STATUS_TIMEOUT_SECONDS, env=env)
    except FileNotFoundError:
        return False
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(f"higgsfield: `higgsfield account status` did not answer ({exc}); refusing to guess "
                         "whether your Higgsfield subscription is signed in") from exc
    if done.returncode == NOT_SIGNED_IN_EXIT:
        return False
    try:
        status = json.loads(done.stdout)
    except json.JSONDecodeError:
        status = None
    if done.returncode != 0 or not isinstance(status, dict):
        raise SystemExit(f"higgsfield: `higgsfield account status --json` answered {_said(done)!r}; refusing to "
                         f"guess whether your Higgsfield subscription is signed in — fix it with `{LOGIN_COMMAND}` "
                         f"(or `higgsfield workspace set`), or set {LOGINS_ENV}=off to run on the API key")
    return True


def api_key(env: Mapping[str, str] | None = None, *, who: str = "higgsfield") -> tuple[str, str] | None:
    """The API key as `<id>:<secret>` and the variable(s) it came from, or None when none is set. Half a pair, a
    `HF_CREDENTIALS` with no `:`, or both forms naming different keys is refused."""
    whole = env_api_key(CREDENTIALS_ENV, env, who=who)
    key_id = env_api_key(KEY_ID_ENV, env, who=who)
    secret = env_api_key(KEY_SECRET_ENV, env, who=who)
    pair = None
    if key_id or secret:
        if not (key_id and secret):
            missing = KEY_SECRET_ENV if key_id else KEY_ID_ENV
            raise SystemExit(f"{who}: {KEY_ID_ENV if key_id else KEY_SECRET_ENV} is set without {missing}; "
                             "set both (the API key's id and its secret), or neither")
        pair = f"{key_id}:{secret}"
    if whole is not None:
        named_id, colon, named_secret = whole.partition(":")
        if not (colon and named_id and named_secret):
            raise SystemExit(f"{who}: {CREDENTIALS_ENV} must be <API key id>:<API key secret>")
        if pair is not None and pair != whole:
            raise SystemExit(f"{who}: {CREDENTIALS_ENV} and {KEY_ID_ENV}/{KEY_SECRET_ENV} name two different keys; "
                             "refusing to pick one — unset one of them")
        return whole, CREDENTIALS_ENV
    if pair is not None:
        return pair, f"{KEY_ID_ENV}/{KEY_SECRET_ENV}"
    return None


def resolve_credential(*, env: Mapping[str, str] | None = None, who: str = "higgsfield") -> Credential:
    """The subscription login first; the API key only when no login is here, or with SPRITE_GEN_LOGINS=off, which
    asks the binary nothing. Neither is a refusal naming both."""
    asks = logins_on(env)
    if asks and login(env):
        return Credential(AUTH_SOURCE_LOGIN)
    key = api_key(env, who=who)
    if key is not None:
        return Credential(AUTH_SOURCE_API_KEY, token=key[0], key_env=key[1])
    if not asks:
        raise ProviderCannotRun(f"{who}: no Higgsfield credential — {LOGINS_ENV}=off reads no `higgsfield` login and no "
                                f"API key is set.\n  {KEY_HINT}, or unset {LOGINS_ENV} to run on your subscription.",
                                cause=CAUSE_LOGIN, said=f"{LOGINS_OFF} and no Higgsfield API key is set")
    raise ProviderCannotRun(f"{who}: no Higgsfield credential — the `higgsfield` CLI is not signed in here (or not "
                            f"installed: npm install -g @higgsfield/cli) and no API key is set.\n  {LOGIN_HINT} (no "
                            f"per-call charge), or {KEY_HINT}.", cause=CAUSE_LOGIN,
                            said="no higgsfield login and no API key")


def rejected_fix(credential: Credential) -> str:
    if credential.source == AUTH_SOURCE_LOGIN:
        return f"sign in again with `{LOGIN_COMMAND}`"
    return f"check {credential.key_env or f'{KEY_ID_ENV}/{KEY_SECRET_ENV}'} ({KEY_ID_ENV} and {KEY_SECRET_ENV})"


def announce(credential: Credential, who: str, spec: Spec, params: Mapping[str, Any]) -> None:
    """The per-call charge line, before the request leaves, with what the call is priced on. Silent on the login."""
    if credential.source != AUTH_SOURCE_API_KEY:
        return
    priced = ", ".join([f"model={spec.name}", *(f"{name}={_word(value)}{'s' if name == 'duration' else ''}"
                                                 for name, value in params.items())])
    announce_api_billing(who, credential.key_env or KEY_ID_ENV, f" ({priced}) — {LOGIN_HINT}.")


# --- what a model takes ------------------------------------------------------------------------------------------


def default_model(credential: Credential, kind: str, *, refs: bool = False) -> str:
    """The model a call that names none runs: per route, and on the API key per clip mode."""
    if credential.source == AUTH_SOURCE_LOGIN:
        return DEFAULT_IMAGE_MODEL if kind == KIND_IMAGE else DEFAULT_VIDEO_MODEL
    if kind == KIND_IMAGE:
        return API_DEFAULT_IMAGE_MODEL
    return API_REFERENCE_TO_VIDEO if refs else API_IMAGE_TO_VIDEO


def model_spec(credential: Credential, model: str, kind: str, *, who: str) -> Spec:
    """`model`'s declaration on the route `credential` runs: the CLI's `model get`, or the documented table, where
    a job type in `API_JOB_TYPES` is its endpoint."""
    if credential.source == AUTH_SOURCE_API_KEY:
        spec = API_MODELS.get(API_JOB_TYPES.get(model, model))
        if spec is None:
            raise SystemExit(f"{who}: {model!r} is not one of the API endpoints sprite-gen has documented parameters "
                             f"for ({', '.join(name for name, s in API_MODELS.items() if s.kind == kind)}); a CLI job "
                             f"type runs on a signed-in `higgsfield` CLI ({LOGIN_HINT})")
        if spec.kind != kind:
            raise SystemExit(f"{who}: {model} is a {spec.kind} model, not an {kind} model")
        return spec
    try:
        done = _cli(["model", "get", model, "--json"], timeout=CLI_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(f"{who}: `higgsfield model get {model}` did not answer ({exc})") from exc
    if done.returncode != 0:
        raise SystemExit(f"{who}: `higgsfield model get {model}` refused it: {_said(done)}")
    try:
        declared = json.loads(done.stdout)
        params = {entry["name"]: entry for entry in declared["params"]}
        declared_kind = declared.get("type")
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise SystemExit(f"{who}: `higgsfield model get {model} --json` answered something that is not a model "
                         "declaration; nothing was bought") from exc
    if declared_kind != kind:
        raise SystemExit(f"{who}: {model} is a {declared_kind} model, not an {kind} model; name a "
                         f"{kind} model (`higgsfield model list --{kind}`)")
    media = {role: name for name, (role, _flag) in CLI_MEDIA.items() if name in params}
    if CLI_MASK in params and model in MASK_MODELS:
        media[ROLE_MASK] = CLI_MASK
    rest = {name: entry for name, entry in params.items() if name not in (*CLI_MEDIA, CLI_MASK, "prompt")}
    return Spec(model, kind, rest, media, TRANSPORT_CLI)


def _word(value: Any) -> str:
    """A value as the CLI's `--name=value` and a refusal line spell it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _takes(spec: Spec) -> str:
    named = sorted(spec.params)
    return f"it takes {', '.join(named)}" if named else "it takes no setting but the prompt"


def params_for(spec: Spec, asked: list[tuple[str, str, Any]], *, who: str) -> dict[str, Any]:
    """The parameters to send: each `(parameter, sprite-gen's flag, value)` that was asked for (a value of None was
    not), checked against `spec`. A parameter the model does not declare, a value outside its declared values or
    range, is refused before anything is bought."""
    sent: dict[str, Any] = {}
    for name, flag, value in asked:
        if value is None:
            continue
        declared = spec.params.get(name)
        if declared is None:
            raise SystemExit(f"{who}: {flag} is not a setting {spec.name} takes ({_takes(spec)}); drop it or choose "
                             "another --model — nothing was bought")
        enum = declared.get("enum")
        if enum and _word(value) not in [_word(option) for option in enum]:
            raise SystemExit(f"{who}: {flag} {_word(value)} is not a value {spec.name} takes "
                             f"({', '.join(_word(option) for option in enum)}) — nothing was bought")
        low, high = declared.get("minimum"), declared.get("maximum")
        if isinstance(value, int) and not isinstance(value, bool) and (
                (low is not None and value < low) or (high is not None and value > high)):
            raise SystemExit(f"{who}: {flag} {value} is outside what {spec.name} takes ({low}..{high}) — nothing was "
                             "bought")
        sent[name] = value
    return sent


def check_media(spec: Spec, media: Mapping[str, list[Path]], flags: Mapping[str, str], *, who: str) -> None:
    """Every medium given has a parameter on `spec`, within its count, and every one it needs is given."""
    for role, paths in media.items():
        if not paths:
            continue
        if role not in spec.media:
            raise SystemExit(f"{who}: {flags[role]} is not taken by {spec.name}; drop it or choose another --model "
                             "— nothing was bought")
        most = spec.most.get(role)
        if most is not None and len(paths) > most:
            raise SystemExit(f"{who}: {spec.name} takes at most {most} {flags[role]}, got {len(paths)}")
    for role in spec.required:
        if not media.get(role):
            raise SystemExit(f"{who}: {spec.name} needs {flags[role]} — nothing was bought")


# --- one job -------------------------------------------------------------------------------------------------


@dataclass
class Job:
    id: str
    model: str
    transport: str
    data: bytes
    host: str | None
    polls: int
    elapsed_seconds: float


class JobUnfinished(SystemExit):
    """Higgsfield took the job (it may bill it) and this run ended before its bytes were here: the time ran out, the
    credential stopped working on a poll, or the result it made could not be downloaded (`made`). The line names the
    job id; `wait` asks for the same job again instead of buying a second one."""

    def __init__(self, line: str, *, job_id: str, status: Any, transport: str, polls: int, elapsed_seconds: float,
                 made: bool = False, error: str | None = None, said: str = "") -> None:
        super().__init__(line)
        self.said = said  # what became of the job, the words after its id: a caller with its own line says them
        self.job_id = job_id
        self.status = status
        self.transport = transport
        self.polls = polls
        self.elapsed_seconds = elapsed_seconds
        self.made = made
        self.error = error


class _Refused(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


def _http(method: str, url: str, token: str, body: dict | None = None, *, deadline: float | None,
          headers: dict[str, str] | None = None) -> tuple[int, Any]:
    """One API request, its JSON answer read whole, on the `Key` scheme (xai.http_json, the one JSON transport)."""
    return xai.http_json(method, url, token, body, timeout=HTTP_TIMEOUT_SECONDS, deadline=deadline, scheme="Key",
                         headers=headers)


def _fetch(url: str, *, deadline: float | None) -> bytes:
    """A result's bytes, read whole by `deadline`, with no credential: a refusal raises `_Refused`, no answer
    `xai.TransportError`."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url),
                                    timeout=xai.time_left(HTTP_TIMEOUT_SECONDS, deadline)) as response:
            return xai.read_whole(response, HTTP_TIMEOUT_SECONDS, deadline)
    except urllib.error.HTTPError as refused:
        raise _Refused(refused.code) from refused
    except xai.NO_ANSWER as exc:
        raise xai.no_answer(exc) from exc


def _put(url: str, data: bytes, headers: Mapping[str, str], *, deadline: float | None) -> None:
    """A still's bytes to the signed upload URL, with the headers it was issued with and no credential."""
    request = urllib.request.Request(url, data=data, method="PUT")
    for name, value in headers.items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=xai.time_left(HTTP_TIMEOUT_SECONDS, deadline)) as response:
            xai.read_whole(response, HTTP_TIMEOUT_SECONDS, deadline)
    except urllib.error.HTTPError as refused:
        raise _Refused(refused.code) from refused
    except xai.NO_ANSWER as exc:
        raise xai.no_answer(exc) from exc


def _host(url: str) -> str | None:
    parts = url.split("/")
    return parts[2] if url.startswith("http") and len(parts) > 2 else None


def _detail_code(body: Any) -> str | None:
    """Higgsfield's machine code for a refusal: `detail.code` (`account_queue_full`), else the usual places."""
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        return refusal.identifier(detail.get("code"))
    return refusal.provider_code(body)


def _ended(job_id: str, status: Any, who: str, said: str = "") -> SystemExit:
    """A job that ended without a result: a moderation block is said as one."""
    why = refusal.CONTENT_POLICY if status == POLICY_STATUS else f"ended with status={status!r}"
    return SystemExit(f"{who}: Higgsfield job {job_id} {why}; nothing was written{said}")


def _post(credential: Credential, path: str, body: dict, *, deadline: float, who: str,
          headers: dict[str, str] | None = None) -> tuple[int, Any, int]:
    """POST `body` to `path` on the API, sent again only after a refusal Higgsfield documents as not taken."""
    url = address.url(address.HIGGSFIELD, path)

    def send() -> tuple[int, Any, None]:
        try:
            status, reply = _http("POST", url, credential.token or "", body, deadline=deadline, headers=headers)
        except xai.TransportError as lost:
            raise SystemExit(f"{who}: the Higgsfield request got no answer it could read ({lost.reason}); no automatic "
                             "retry (the server may have accepted it)") from lost
        return status, reply, None

    status, reply, _headers, sends = retry.ask(send, provider=address.HIGGSFIELD, who="higgsfield", label=who,
                                               kind=_detail_code, deadline=deadline)
    if status == 401:
        raise SystemExit(f"{who}: Higgsfield rejected the credential ({credential.source}) (HTTP {status}); "
                         f"{rejected_fix(credential)}{refusal.said(reply, credential.token)}")
    return status, reply, sends


def _refused_line(who: str, what: str, status: int, reply: Any, sends: int, credential: Credential) -> str:
    code = _detail_code(reply)
    # Higgsfield documents 403 as "Insufficient balance" (concepts/errors, 2026-12-01).
    why = "the API balance is spent (add funds)" if status == 403 else what
    return (f"{who}: {why} (HTTP {status}){f' code={code}' if code else ''}; {retry.tail(sends)}"
            f"{refusal.said(reply, credential.token)}")


def _mime(path: Path, who: str) -> str:
    try:
        with Image.open(path) as image:
            mime = Image.MIME.get(image.format or "")
    except (OSError, UnidentifiedImageError) as exc:
        raise SystemExit(f"{who}: {path} is not an image Higgsfield takes (PNG, JPEG or WebP)") from exc
    if mime not in MEDIA_TYPES:
        raise SystemExit(f"{who}: {path} is {mime or 'an unknown format'}; Higgsfield takes PNG, JPEG or WebP")
    return mime


def _upload(credential: Credential, path: Path, *, deadline: float, who: str) -> str:
    """A local still uploaded to the API: its `public_url`, which goes in the request body."""
    mime = _mime(path, who)
    status, reply, sends = _post(credential, "/files/generate-upload-url", {"content_type": mime},
                                 deadline=deadline, who=who)
    if status != 200 or not isinstance(reply, dict):
        raise SystemExit(_refused_line(who, f"the upload of {path.name} was refused", status, reply, sends,
                                       credential))
    public, signed, headers = reply.get("public_url"), reply.get("upload_url"), reply.get("upload_headers") or {}
    if not (isinstance(public, str) and isinstance(signed, str) and isinstance(headers, dict)):
        raise SystemExit(f"{who}: the upload answer for {path.name} named no upload_url and public_url; nothing "
                         "was bought")
    try:
        _put(signed, path.read_bytes(), {str(k): str(v) for k, v in headers.items()}, deadline=deadline)
    except _Refused as refused:
        raise SystemExit(f"{who}: the upload of {path.name} was refused ({refused.status}); nothing was bought") \
            from refused
    except xai.TransportError as lost:
        raise SystemExit(f"{who}: the upload of {path.name} got no answer ({lost.reason}); nothing was bought") \
            from lost
    return public


@dataclass
class _Waiting:
    """One job between its create and its bytes: what a run that ends early says about it."""

    job_id: str
    transport: str
    who: str
    started: float
    status: Any = None
    polls: int = 0

    def unfinished(self, line: str, *, made: bool = False, error: str | None = None) -> JobUnfinished:
        how = (f"`higgsfield generate wait {self.job_id}` fetches it" if self.transport == TRANSPORT_CLI
               else f"its status is GET /requests/{self.job_id}/status")
        return JobUnfinished(f"{self.who}: Higgsfield job {self.job_id} {line}; it may still finish and be billed — "
                             f"{how}; nothing was written", job_id=self.job_id, status=self.status,
                             transport=self.transport, polls=self.polls,
                             elapsed_seconds=time.monotonic() - self.started, made=made, error=error, said=line)


def _download(url: str, waiting: _Waiting, *, deadline: float, sleep: Callable[[float], None]) -> bytes:
    """The result's bytes: asked again after no answer or a refusal a GET may meet again, up to DOWNLOAD_ATTEMPTS.
    The job is made, so a download that still fails ends naming it, never with a second job. A result the API
    handed back is fetched through SPRITE_GEN_HIGGSFIELD_BASE_URL when it is set (`address.fetched`)."""
    target = address.fetched(address.HIGGSFIELD, url) if waiting.transport == TRANSPORT_API else url
    attempts = 0
    while True:
        attempts += 1
        try:
            return _fetch(target, deadline=deadline)
        except xai.TransportError as lost:
            said, again = f"got no answer ({lost.reason})", True
        except _Refused as refused:
            said, again = f"was refused ({refused.status})", refused.status in retry.GET_AGAIN
        wait = retry.backoff(attempts)
        if again and attempts < DOWNLOAD_ATTEMPTS and not retry.too_late(deadline, wait):
            print(f"[{waiting.who}] download {attempts} of Higgsfield job {waiting.job_id} {said}; downloading again "
                  f"in {wait:g}s", file=sys.stderr)
            sleep(wait)
            if not retry.too_late(deadline):
                continue
        raise waiting.unfinished(f"is done, but its download {said}", made=True, error=said)


def run_job(credential: Credential, spec: Spec, prompt: str, params: Mapping[str, Any],
            media: Mapping[str, list[Path]], *, timeout: float, who: str,
            sleep: Callable[[float], None] | None = None) -> Job:
    """Create one job for `spec`, wait for it within `timeout` seconds (from now), download its one result."""
    started = time.monotonic()
    deadline = started + timeout
    if credential.source == AUTH_SOURCE_LOGIN:
        job_id = _cli_create(spec, prompt, params, media, deadline=deadline, who=who)
    else:
        job_id = _api_create(credential, spec, prompt, params, media, deadline=deadline, who=who)
    return _finish(credential, job_id, spec.kind, model=spec.name, started=started, deadline=deadline, who=who,
                   sleep=sleep)


def wait_job(credential: Credential, job_id: str, kind: str, *, timeout: float, who: str,
             sleep: Callable[[float], None] | None = None) -> Job:
    """Ask again for a job an earlier run left unfinished, by its id, and download its result. Buys nothing."""
    started = time.monotonic()
    return _finish(credential, job_id, kind, model=None, started=started, deadline=started + timeout, who=who,
                   sleep=sleep)


def _finish(credential: Credential, job_id: str, kind: str, *, model: str | None, started: float, deadline: float,
            who: str, sleep: Callable[[float], None] | None) -> Job:
    sleep = sleep or (lambda seconds: retry._sleep(seconds))
    if credential.source == AUTH_SOURCE_LOGIN:
        waiting = _Waiting(job_id, TRANSPORT_CLI, who, started)
        job = _cli_wait(waiting, deadline=deadline)
        url = job.get("result_url")
        model = model or job.get("job_type")
    else:
        waiting = _Waiting(job_id, TRANSPORT_API, who, started)
        job = _api_wait(credential, waiting, deadline=deadline, sleep=sleep)
        url = _api_result(job, kind)
        model = model or job.get("model")
    if not (isinstance(url, str) and url.lower().startswith(("https://", "http://"))):
        raise waiting.unfinished("is done, but named no result to download", made=True)
    data = _download(url, waiting, deadline=deadline, sleep=sleep)
    return Job(id=job_id, model=model, transport=waiting.transport, data=data, host=_host(url), polls=waiting.polls,
               elapsed_seconds=time.monotonic() - started)


def _cli_upload(path: Path, *, deadline: float, who: str) -> str:
    """A local picture uploaded through the binary: its media id. Nothing is bought by it."""
    try:
        done = _cli(["upload", "create", str(path), "--json"],
                    timeout=max(1.0, min(CLI_TIMEOUT_SECONDS, deadline - time.monotonic())))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(f"{who}: `higgsfield upload create` did not answer ({exc}); nothing was bought") from exc
    try:
        media_id = json.loads(done.stdout)["id"] if done.returncode == 0 else None
    except (json.JSONDecodeError, KeyError, TypeError):
        media_id = None
    if not (isinstance(media_id, str) and media_id):
        raise SystemExit(f"{who}: `higgsfield upload create` gave no media id for {path.name}: {_said(done)}; nothing "
                         "was bought")
    return media_id


def _cli_create(spec: Spec, prompt: str, params: Mapping[str, Any], media: Mapping[str, list[Path]], *,
                deadline: float, who: str) -> str:
    # `--name=value` throughout: a prompt or a path that starts with `-` stays a value.
    args = ["generate", "create", spec.name, f"--prompt={prompt}",
            *(f"--{name}={_word(value)}" for name, value in params.items())]
    for name, (role, flag) in CLI_MEDIA.items():
        if spec.media.get(role) == name:
            args += [f"{flag}={path}" for path in media.get(role) or []]
    for path in media.get(ROLE_MASK) or []:
        args.append(f"--{CLI_MASK}=" + json.dumps({"id": _cli_upload(path, deadline=deadline, who=who),
                                                  "type": "media_input"}))
    try:
        done = _cli([*args, "--json"], timeout=max(1.0, min(CLI_TIMEOUT_SECONDS, deadline - time.monotonic())))
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(f"{who}: `higgsfield generate create {spec.name}` did not answer in time; a job may have "
                         "been created — `higgsfield generate list` shows it; nothing was written") from exc
    except OSError as exc:
        raise SystemExit(f"{who}: `higgsfield generate create` did not start ({exc}); nothing was bought") from exc
    if done.returncode != 0:
        raise SystemExit(f"{who}: `higgsfield generate create {spec.name}` refused the job: {_said(done)}")
    try:
        ids = json.loads(done.stdout)
    except json.JSONDecodeError:
        ids = None
    if not (isinstance(ids, list) and len(ids) == 1 and isinstance(ids[0], str) and ids[0]):
        raise SystemExit(f"{who}: `higgsfield generate create` answered {done.stdout.strip()[:200]!r}, not one job id; "
                         "check `higgsfield generate list` before running again")
    return ids[0]


def _cli_job(args: list[str], *, timeout: float) -> dict[str, Any] | None:
    """The job a `generate wait` or `generate get` answered, or None when it answered none that could be read."""
    try:
        done = _cli(args, timeout=timeout)
        job = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    return job if isinstance(job, dict) else None


def _cli_wait(waiting: _Waiting, *, deadline: float) -> dict[str, Any]:
    """`higgsfield generate wait` for what is left of the time limit; when it ran out or its answer could not be
    read, `generate get` says what the job is now."""
    left = max(1, int(deadline - time.monotonic()))
    waiting.polls += 1
    job = _cli_job(["generate", "wait", waiting.job_id, "--json", "--quiet", f"--timeout={left}s",
                    f"--interval={POLL_INTERVAL_SECONDS:g}s"], timeout=left + WAIT_GRACE_SECONDS)
    if job is None:
        waiting.polls += 1
        job = _cli_job(["generate", "get", waiting.job_id, "--json"], timeout=CLI_TIMEOUT_SECONDS)
    waiting.status = job.get("status") if job is not None else None
    if waiting.status == DONE:
        return job  # type: ignore[return-value]
    if waiting.status in ENDED_STATUSES:
        raise _ended(waiting.job_id, waiting.status, waiting.who)
    raise waiting.unfinished(f"is still {waiting.status!r} after the time limit" if waiting.status
                             else "could not be read after its wait")


def _api_create(credential: Credential, spec: Spec, prompt: str, params: Mapping[str, Any],
                media: Mapping[str, list[Path]], *, deadline: float, who: str) -> str:
    body: dict[str, Any] = {"prompt": prompt, **params}
    for role, name in spec.media.items():
        paths = media.get(role) or []
        if paths:
            urls = [_upload(credential, path, deadline=deadline, who=who) for path in paths]
            # References go as a list (`image_urls`); a start or end frame is one URL.
            body[name] = urls if role == ROLE_REFS else urls[0]
    status, reply, sends = _post(credential, f"/{spec.name}", body, deadline=deadline, who=who,
                                 headers={"Idempotency-Key": str(uuid.uuid4())})
    request_id = reply.get("request_id") if isinstance(reply, dict) else None
    if status not in (200, 201, 202) or not isinstance(request_id, str) or not request_id:
        line = _refused_line(who, "generation request refused", status, reply, sends, credential)
        if status == 403:  # "Insufficient balance": nothing was created
            raise ProviderCannotRun(line, cause=CAUSE_USAGE, said="the Higgsfield API balance is spent")
        raise SystemExit(line)
    return request_id


def _api_result(reply: dict[str, Any], kind: str) -> Any:
    if kind == KIND_VIDEO:
        video = reply.get("video")
        return video.get("url") if isinstance(video, dict) else None
    images = reply.get("images")
    if isinstance(images, list) and len(images) == 1 and isinstance(images[0], dict):
        return images[0].get("url")
    return None


def _api_wait(credential: Credential, waiting: _Waiting, *, deadline: float,
              sleep: Callable[[float], None]) -> dict[str, Any]:
    """Poll `/requests/{id}/status` until the request ends. A poll that got no answer, or one refused with
    `retry.GET_AGAIN`, is asked again after the doubling wait (`retry.backoff`): a GET buys nothing."""
    url = address.url(address.HIGGSFIELD, f"/requests/{waiting.job_id}/status")
    failed = 0
    while True:
        waiting.polls += 1
        lost: str | None = None
        try:
            http, reply = _http("GET", url, credential.token or "", None, deadline=deadline)
        except xai.TransportError as no_answer:
            http, reply, lost = None, None, no_answer.reason
        if isinstance(reply, dict) and http == 200:
            waiting.status = reply.get("status")
            if waiting.status == DONE:
                return reply
            if waiting.status in ENDED_STATUSES:
                error = reply.get("error")
                raise _ended(waiting.job_id, waiting.status, waiting.who,
                             f": {refusal.redact(str(error))[:300]}" if error else "")
        if lost is not None or http in retry.GET_AGAIN:
            failed += 1
        elif http == 401:
            raise waiting.unfinished(f"was taken, but the credential was rejected on poll {waiting.polls}; "
                                     f"{rejected_fix(credential)}, then ask for it again")
        elif http != 200:
            raise SystemExit(f"{waiting.who}: the poll of Higgsfield request {waiting.job_id} was refused "
                             f"(HTTP {http}){refusal.said(reply, credential.token)}")
        else:
            failed = 0
        wait = retry.backoff(failed) if failed else POLL_INTERVAL_SECONDS
        if not retry.too_late(deadline, wait):
            sleep(wait)
            if not retry.too_late(deadline):
                continue
        raise waiting.unfinished(f"is still {waiting.status!r} after the time limit ({waiting.polls} polls)"
                                 if lost is None else f"got no answer to its polls until the time limit (last: {lost})")
