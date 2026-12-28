# SPDX-License-Identifier: Apache-2.0
"""Shared xAI credentials and JSON transport for direct image/video generation.

The user's Grok subscription login takes precedence over XAI_API_KEY. The key
is used only when no login file exists, or when SPRITE_GEN_LOGINS=off reads no
login (`base.logins_on`). Which login: the one in the home a grok call runs on
(`account_pool.call_home`: `GROK_HOME`, else an account pool's account, else
`~/.grok`); a request an account of the pool refused for its used-up usage goes
once more on the account the pool moves it to (`post`). The Grok CLI alone
writes/refreshes a login. Never spawn an agent or switch sources after a login
failure. Where the calls go is `address` ("xai"), read at each call.
"""
from __future__ import annotations

import http.client
import json
import os
import shlex
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from . import account_pool, address, refusal, retry
from .base import CAUSE_LOGIN, LOGINS_ENV, LOGINS_OFF, ProviderCannotRun, env_api_key, logins_on

AUTH_ENV = "XAI_API_KEY"
AUTH_SOURCE_API_KEY = AUTH_ENV
AUTH_SOURCE_GROK_LOGIN = "grok-login"
HTTP_TIMEOUT_SECONDS = 120

# The refresh instruction for an expired login. The grok CLI refreshes the token
# lazily, on its next API round-trip after `expires_at` has passed (2026-09-13
# measurement: while the token is still valid no command moves expires_at).
# The command must be a non-agent round-trip: a bare prompt (`grok -p ok`) starts
# the coding agent, which reads the cwd, may write files and may call paid APIs
# on its own (2026-09-13 incident, sprite-gen worktree). `grok models` only lists
# models and exits. Run it from an empty directory anyway so nothing of the
# user's is in reach. `grok login` is the full re-sign-in for a revoked, missing
# or non-refreshable login.
GROK_REFRESH_COMMAND = "grok models"
GROK_REFRESH_WHERE = "from an empty directory (e.g. `cd \"$(mktemp -d)\"`)"
GROK_LOGIN_COMMAND = "grok login"
LOGIN_FILE = "auth.json"  # in the grok home


def at_home(home: account_pool.EngineHome | None, command: str) -> str:
    """`command` as it is typed for the login of `home`: with GROK_HOME in front where that is not grok's own default."""
    return command if home is None or not home.env else f"GROK_HOME={shlex.quote(str(home.root))} {command}"


@dataclass(frozen=True)
class Credential:
    token: str = field(repr=False)
    source: str  # AUTH_SOURCE_API_KEY | AUTH_SOURCE_GROK_LOGIN
    expires_at: str | None = None
    home: account_pool.EngineHome | None = None  # where a login was read; None for a key

    def report(self) -> dict[str, Any]:
        """The account an account pool ran the call on, as the report keeps it; nothing without one."""
        return {} if self.home is None else self.home.report()


def _parse_expiry(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _load_grok_login(home: account_pool.EngineHome, *, now: datetime) -> Credential:
    auth_path, sign_in = home.root / LOGIN_FILE, at_home(home, GROK_LOGIN_COMMAND)
    if not auth_path.is_file():
        raise SystemExit(
            f"xai: grok login path {auth_path} is not a readable file; "
            f"run `{sign_in}`. Refusing API-credit fallback."
        )
    try:
        auth = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"xai: cannot read grok login file {auth_path}: {exc}") from exc
    entries = [entry for entry in (auth.values() if isinstance(auth, dict) else []) if isinstance(entry, dict)]
    if len(entries) != 1:
        raise SystemExit(
            f"xai: grok login file {auth_path} holds {len(entries)} account entr"
            f"{'y' if len(entries) == 1 else 'ies'}; expected exactly one — refusing to pick one silently. "
            f"Run `{sign_in}` to reset it."
        )
    entry = entries[0]
    token = entry.get("key")
    if not isinstance(token, str) or not token.strip():
        raise SystemExit(f"xai: grok login file {auth_path} has no access token; run `{sign_in}`.")
    expires_at = entry.get("expires_at")
    if isinstance(expires_at, str) and expires_at.strip():
        try:
            expiry = _parse_expiry(expires_at)
        except ValueError as exc:
            raise SystemExit(f"xai: grok login file {auth_path} has an unreadable expires_at {expires_at!r}: {exc}") from exc
        if expiry <= now:
            raise ProviderCannotRun(
                f"xai: the grok login token expired at {expires_at} (now {now.isoformat()}); nothing was uploaded.\n"
                f"  refresh it with `{at_home(home, GROK_REFRESH_COMMAND)}` run {GROK_REFRESH_WHERE} — a non-agent "
                f"round-trip; never a bare prompt like `grok -p …`, which starts the coding agent in your cwd — "
                f"or sign in again with `{sign_in}`. This tool never rewrites {auth_path} itself.",
                cause=CAUSE_LOGIN, said=f"the grok login expired at {expires_at}",
            )
    return Credential(token=token, source=AUTH_SOURCE_GROK_LOGIN,
                      expires_at=expires_at if isinstance(expires_at, str) else None, home=home)


def resolve_credential(*, env: dict[str, str] | None = None, now: datetime | None = None) -> Credential:
    """Prefer the subscription login; a failed login never switches to API credit. With SPRITE_GEN_LOGINS=off no
    login is looked for and the key is the one route."""
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    if not logins_on(env):
        api_key = env_api_key(AUTH_ENV, env, who="xai")
        if api_key:
            return Credential(token=api_key, source=AUTH_SOURCE_API_KEY)
        raise ProviderCannotRun(
            f"xai: no xAI credential — {LOGINS_ENV}=off reads no grok login and {AUTH_ENV} is not set.\n"
            f"  export {AUTH_ENV}=<your xAI console key>, or unset {LOGINS_ENV} to use a grok login.",
            cause=CAUSE_LOGIN, said=f"{LOGINS_OFF} and {AUTH_ENV} is not set")
    return _login_or_key(account_pool.call_home(account_pool.GROK), env, now)


def _login_or_key(home: account_pool.EngineHome, env: Mapping[str, str], now: datetime) -> Credential:
    auth_path = home.root / LOGIN_FILE
    # Only absence allows the API key. Broken links/directories are invalid
    # logins too, not permission to switch to another billing source.
    try:
        auth_path.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise SystemExit(f"xai: cannot inspect grok login file {auth_path}; refusing API-credit fallback") from exc
    else:
        return _load_grok_login(home, now=now)
    if home.account is not None and home.env:
        # The pool named an account of its own: one with no login is that account's to sign in, not a reason to bill a key.
        raise ProviderCannotRun(
            f"xai: the account pool runs this call on account {home.account}, which has no grok login at {auth_path}.\n"
            f"  sign it in with `{at_home(home, GROK_LOGIN_COMMAND)}`.",
            cause=CAUSE_LOGIN, said=f"account {home.account} of the account pool has no grok login")
    api_key = env_api_key(AUTH_ENV, env, who="xai")
    if api_key:
        return Credential(token=api_key, source=AUTH_SOURCE_API_KEY)
    raise ProviderCannotRun(
        f"xai: no xAI credential — no grok login at {auth_path} and {AUTH_ENV} is not set.\n"
        f"  sign in with `{GROK_LOGIN_COMMAND}` (SuperGrok Imagine quota, no API key), "
        f"or export {AUTH_ENV}=<your xAI console key>.",
        cause=CAUSE_LOGIN, said=f"no grok login and {AUTH_ENV} is not set",
    )


def rejected_fix(credential: Credential) -> str:
    """What to do when xAI rejects `credential` (401/403), for every Grok call: a login is refreshed by a
    non-agent round-trip or signed in again; a key is checked."""
    if credential.source == AUTH_SOURCE_GROK_LOGIN:
        return (f"refresh the login with `{at_home(credential.home, GROK_REFRESH_COMMAND)}` run {GROK_REFRESH_WHERE} "
                f"or `{at_home(credential.home, GROK_LOGIN_COMMAND)}`")
    return f"check the {AUTH_ENV} value"


HttpCall = Callable[[str, str, str, dict | None], tuple[int, Any]]


def post(call: HttpCall, url: str, credential: Credential, body: dict, *, who: str, label: str,
         sleep: Callable[[float], None] | None = None,
         deadline: float | None = None) -> tuple[int, Any, int, Credential]:
    """POST `body` with `call` (as http_json), and again after a refusal `retry` sends again within `deadline`,
    the call's time limit (which `call` reads by only when the caller hands it too): (status, answer, sends, the
    credential that answered). xAI documents 429 alone as a request not taken, and no retry-after, so http_json
    keeps no headers.

    A refusal because the login's usage is used up (`usage_used_up`) made nothing. On an account of the pool it goes
    once more on the login of the account the pool moves it to (`account_pool.moved_after_refusal`), and what the
    request made is that account's: a clip is polled with the credential returned here."""
    while True:
        started_at = time.time()
        status, reply, _headers, sends = retry.ask(lambda: (*call("POST", url, credential.token, body), None),
                                                   provider=address.XAI, who=who, label=label, sleep=sleep,
                                                   kind=refusal.provider_code, deadline=deadline)
        moved = account_pool.moved_after_refusal(credential.home, started_at) \
            if credential.home is not None and usage_used_up(status, reply) and not retry.too_late(deadline) else None
        if moved is None:
            return status, reply, sends, credential
        credential = _login_or_key(moved, {}, datetime.now(timezone.utc))


def usage_used_up(status: int, reply: Any) -> bool:
    """Whether xAI refused a request because what the login may use is used up: no ask again changes it before the
    user adds credit, or the plan's window ends (`retry.ACT_FIRST`)."""
    return status == 402 and retry.act_first(address.XAI, reply)


TRANSPORT_FAILED = "xai: request failed or timed out; no automatic retry (the server may have accepted it)"
NOT_JSON = "xai: response was not valid JSON"


class TransportError(SystemExit):
    """No answer that could be read came back: the connection failed or timed out, the answer broke
    after it began (a body shorter than its Content-Length, a status line that is not one), or it came
    whole and was not JSON — and the server may have taken the request. Still the SystemExit and line
    it always was (`NOT_JSON` for the last); a caller that may safely ask again (a poll of an accepted
    request, the download of a clip that is done) catches this type. `reason` is what the transport said."""

    def __init__(self, reason: str, line: str = TRANSPORT_FAILED) -> None:
        super().__init__(line)
        self.reason = reason


# Everything that ends a request before its answer is read whole. http.client raises its own
# HTTPException family (IncompleteRead, BadStatusLine, LineTooLong, …) past urllib once the answer
# has begun; the socket's errors are OSError, inside a URLError while the request is still sent.
NO_ANSWER = (OSError, http.client.HTTPException)


def no_answer(exc: BaseException) -> TransportError:
    return TransportError(no_answer_reason(exc))


def no_answer_reason(exc: BaseException) -> str:
    """What the transport said when a request got no answer it could read: the words every direct
    provider call (xAI here, Anthropic in `anthropic_api`) puts in its line."""
    said = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    # An http.client exception carries what the server sent (BadStatusLine its line, CRLF included);
    # its repr names the kind and keeps that on one line. RemoteDisconnected is a reset too: its words.
    if isinstance(said, http.client.HTTPException) and not isinstance(said, OSError):
        return repr(said)[:200]
    return (str(said) or type(said).__name__)[:200]


ANSWER_CHUNK = 1 << 16  # what one read of an answer bounded by a deadline asks for


def time_left(timeout: float, deadline: float | None) -> float:
    """What one read may wait: `timeout`, cut to what is left before `deadline`, a `time.monotonic()`
    instant (None: no deadline). With nothing left it is a TimeoutError before anything is sent or read."""
    if deadline is None:
        return timeout
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("timed out")
    return min(timeout, left)


def read_whole(response: http.client.HTTPResponse, timeout: float, deadline: float | None) -> bytes:
    """`response`'s body read whole, as `response.read()` reads it — and with a `deadline`, by then.

    A socket's timeout bounds one read, so an answer that keeps coming a little at a time is never cut
    by it. With a deadline the body is read a chunk at a time, each read waiting only what is left, so
    an answer that stalls or comes too slowly ends in `TimeoutError('timed out')` when the deadline
    comes. A body that ends short of its Content-Length raises IncompleteRead, as `read()` does."""
    if deadline is None:
        return response.read()
    chunks: list[bytes] = []
    while not response.isclosed():
        # http.client keeps no public handle on the connection once its answer began; the socket under
        # the response's reader is where a read's wait is set.
        response.fp.raw._sock.settimeout(time_left(timeout, deadline))
        chunk = response.read1(ANSWER_CHUNK)
        if not chunk:
            break
        chunks.append(chunk)
    data = b"".join(chunks)
    if response.length:  # read1 stops where the connection closed, short of the Content-Length, without a word
        raise http.client.IncompleteRead(data, response.length)
    return data


def error_body(refused: urllib.error.HTTPError, timeout: float = HTTP_TIMEOUT_SECONDS, deadline: float | None = None) -> Any:
    """The body of a refusal, read whole (read_whole): its JSON, or its text as `refusal.RawBody`. A refusal's
    status alone is not an answer read whole: a body broken on the way raises what broke it (one of NO_ANSWER),
    which every direct provider transport (`xai`, `anthropic_api`, `openai_provider`) takes as no answer."""
    raw = read_whole(refused.fp, timeout, deadline).decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return refusal.RawBody(raw)


def http_json(method: str, url: str, token: str | None, body: dict | None = None, *, timeout: float = HTTP_TIMEOUT_SECONDS,
              deadline: float | None = None, scheme: str = "Bearer",
              headers: dict[str, str] | None = None, auth_on_redirect: bool = True) -> tuple[int, Any]:
    """One request, its JSON answer read whole. `timeout` bounds each wait on the connection. A `deadline`
    (a `time.monotonic()` instant) cuts the waits for the answer to what is left of it when the request
    goes and the reads of its body to what is left at each (read_whole): an answer that stalls or comes
    too slowly is no answer when it comes (TransportError, `timed out`). The token goes as `Authorization:
    <scheme> <token>` (xAI's `Bearer`, Higgsfield's `Key`), with any `headers` beside it; with no token (None: the
    cloud's public token route, `cloud.session`) no Authorization header is sent. urllib carries a request's
    headers over a redirect, to whatever host it names; `auth_on_redirect=False` sends the token to the address
    asked and leaves it off a request the answer redirects to (`cloud.client`, whose token is one origin's)."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if token is not None:
        add = request.add_header if auth_on_redirect else request.add_unredirected_header
        add("Authorization", f"{scheme} {token}")
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    request.add_header("Accept", "application/json")
    if body is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=time_left(timeout, deadline)) as response:
            raw = read_whole(response, timeout, deadline).decode("utf-8")
            return response.status, (json.loads(raw) if raw else {})
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise TransportError("response was not valid JSON", NOT_JSON) from exc
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, error_body(exc, timeout, deadline)
        except NO_ANSWER as cut:
            raise no_answer(cut) from cut
    except NO_ANSWER as exc:
        raise no_answer(exc) from exc
