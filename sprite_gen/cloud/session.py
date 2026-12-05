# SPDX-License-Identifier: Apache-2.0
"""The cloud sign-in kept on this machine (docs/cloud.md): one file of tokens, and the origin that issued them.

`cloud-auth.json` sits beside the saved defaults (`workflow.preferences.config_dir`: `SPRITE_GEN_CONFIG_DIR`, else
`~/.config/sprite-gen`), readable and writable by its owner alone (0600). It holds the access token, the refresh
token, when the access token ends, and the origin `sprite-gen login` signed in at. The tokens are sent to that
origin and to no other host, and an origin over plain http is this machine's own or refused: a token never
travels in the clear.

An access token about to end is traded for a new pair before a call (`signed_in`), and one the origin refuses
(401) once more (`cloud.client`). The refresh token rolls and is single-use: each trade ends it. So the trade and
the write of the new pair are made under one file lock, and a process that waited for the lock takes the pair the
other one wrote instead of spending the ended token (`refresh`).
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
from pathlib import Path
from typing import Any

from sprite_gen.gen import xai
from sprite_gen.spec.runio import atomic_write_text, publish_guard
from sprite_gen.workflow.preferences import config_dir

# The documented origin. `sprite-gen login --origin` names another (a staging deployment, a test's stand-in).
DEFAULT_ORIGIN = "https://spritegen.kumastudio.app"
AUTH_FILE = "cloud-auth.json"
VERSION = 1
LOGIN_COMMAND = "sprite-gen login"
LOGOUT_COMMAND = "sprite-gen logout"
TOKEN_PATH = "/api/cli/token"
# An access token is traded this long before it ends, so a call made with it is not cut off on the way.
REFRESH_EARLY_SECONDS = 60
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
NOT_SIGNED_IN = f"not signed in to the cloud: run `{LOGIN_COMMAND}`"


class NotSignedIn(SystemExit):
    """No sign-in to call with: none was made, or the cloud ended it. The line names `sprite-gen login`."""


def auth_path() -> Path:
    try:
        return config_dir() / AUTH_FILE
    except ValueError as exc:
        raise SystemExit(f"cloud: {exc}") from exc


def in_the_clear(split: urllib.parse.SplitResult) -> bool:
    """Whether an address is plain http to another machine: nothing of the cloud's is sent or read that way."""
    return split.scheme == "http" and split.hostname not in LOOPBACK_HOSTS


def _origin(value: str) -> str:
    """`value` as an origin (scheme and host, no path): https, or http on this machine alone."""
    split = urllib.parse.urlsplit(value.strip())
    if split.scheme not in ("http", "https") or not split.hostname:
        raise ValueError("name an https:// origin")
    if split.path not in ("", "/") or split.query or split.fragment or split.username or split.password:
        raise ValueError("name the origin alone, with no path, query or sign-in in it")
    if in_the_clear(split):
        raise ValueError("plain http is taken for this machine alone (127.0.0.1): a token is not sent in the clear")
    return f"{split.scheme}://{split.netloc}"


def checked_origin(value: str) -> str:
    try:
        return _origin(value)
    except ValueError as exc:
        raise SystemExit(f"login: --origin {value!r}: {exc}") from exc


def read() -> dict[str, Any] | None:
    """The sign-in kept here, or None where there is none. A file this version did not write is refused."""
    path = auth_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SystemExit(f"cloud: cannot read the sign-in at {path}: {exc}") from exc
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != VERSION:
            raise ValueError(f"expected a version {VERSION} sign-in")
        for key in ("origin", "access_token", "refresh_token"):
            if not isinstance(data.get(key), str) or not data[key]:
                raise ValueError(f"it holds no {key}")
        if isinstance(data.get("expires_at"), bool) or not isinstance(data.get("expires_at"), (int, float)):
            raise ValueError("it holds no expires_at")
        _origin(data["origin"])
        if not isinstance(data.get("user"), dict):
            raise ValueError("it holds no user")
    except ValueError as exc:
        raise SystemExit(f"cloud: {path} is not a sign-in this version wrote ({exc}); remove it with "
                         f"`{LOGOUT_COMMAND}`, then `{LOGIN_COMMAND}`") from exc
    return data


def store(origin: str, tokens: Any, *, user: dict[str, Any] | None = None) -> dict[str, Any]:
    """Keep the pair a token trade answered with, for the owner alone: the record written. `user` is who the
    sign-in already belonged to, kept where the answer names nobody (a refresh)."""
    if not isinstance(tokens, dict):
        raise SystemExit("cloud: the token answer is not an object; nothing was kept")
    access, refresh_token, expires_in = tokens.get("access_token"), tokens.get("refresh_token"), tokens.get("expires_in")
    if not (isinstance(access, str) and access and isinstance(refresh_token, str) and refresh_token):
        raise SystemExit("cloud: the token answer holds no access_token and refresh_token; nothing was kept")
    if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) or expires_in <= 0:
        raise SystemExit("cloud: the token answer does not say when the access token ends (expires_in); nothing was kept")
    named = tokens.get("user") if isinstance(tokens.get("user"), dict) else (user or {})
    record = {"version": VERSION, "origin": origin, "access_token": access, "refresh_token": refresh_token,
              "expires_at": int(time.time() + expires_in), "user": {"id": named.get("id"), "email": named.get("email")}}
    path = auth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # The temporary file the write goes through is made for its owner alone (mkstemp), so the tokens are never
    # readable by another account on the way; the mode is set again on the file it becomes.
    atomic_write_text(path, json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    os.chmod(path, 0o600)
    return record


def clear() -> bool:
    """Forget the sign-in kept here: whether there was one."""
    try:
        auth_path().unlink()
    except FileNotFoundError:
        return False
    return True


def trade(origin: str, body: dict[str, str]) -> tuple[int, Any]:
    """One token trade (`POST /api/cli/token`, no credential but what the body carries): its status and answer."""
    try:
        return xai.http_json("POST", origin + TOKEN_PATH, None, body)
    except xai.TransportError as lost:
        raise SystemExit(f"cloud: {origin} gave no answer to the token trade ({lost.reason})") from lost


def refused_code(answer: Any) -> str:
    """The cloud's word for a refusal (`{"ok": false, "error": "<code>"}`), or nothing where it gave none."""
    code = answer.get("error") if isinstance(answer, dict) else None
    return code if isinstance(code, str) else ""


def not_signed_in(who: str | None, line: str = NOT_SIGNED_IN) -> NotSignedIn:
    """The refusal of a verb (`who`) that has no sign-in to call with."""
    return NotSignedIn(f"{who}: {line}" if who else line)


def signed_in(who: str | None = None) -> dict[str, Any]:
    """The sign-in to call with, its access token traded for a new one when it is about to end. `who` is the
    verb that asks, named in the line where there is none."""
    record = read()
    if record is None:
        raise not_signed_in(who)
    if record["expires_at"] - REFRESH_EARLY_SECONDS > time.time():
        return record
    return refresh(record, who)


def refresh(stale: dict[str, Any], who: str | None = None) -> dict[str, Any]:
    """Trade `stale`'s refresh token for a new pair and keep it. Under the file's lock: where another process
    traded first, its pair is read back and the ended token is not spent again."""
    path = auth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with publish_guard(path):
        kept = read()
        if kept is None:
            raise not_signed_in(who)
        if kept["refresh_token"] != stale["refresh_token"]:
            return kept
        status, answer = trade(kept["origin"], {"grant_type": "refresh_token", "refresh_token": kept["refresh_token"]})
        if status != 200:
            raise not_signed_in(who, f"the cloud sign-in has ended (the refresh was refused: {status} "
                                     f"{refused_code(answer)}); run `{LOGIN_COMMAND}`")
        return store(kept["origin"], answer, user=kept["user"])
