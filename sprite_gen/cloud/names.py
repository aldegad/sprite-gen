# SPDX-License-Identifier: Apache-2.0
"""The names and words a cloud verb sends, checked before anything is sent (docs/cloud.md): a character's slug, a
state's or bridge's name, a prompt, and the `Idempotency-Key` of a paid request.

Each is held to the rule the cloud's CLI contract gives it, so a request the cloud would refuse (`invalid_slug`,
`invalid_state_name`, `invalid_prompt`, `invalid_request_id`) is refused here with nothing sent. A slug and a state
name also become a folder and a file name in the game project and a path of the cloud's address, which is why
they are letters, digits, `_` and `-` alone.
"""
from __future__ import annotations

import re
import uuid

SLUG = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,38}[a-z0-9])?")  # 1 to 40, a letter or digit at each end
STATE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")  # a letter, then up to 31 more
KEY = re.compile(r"[A-Za-z0-9_-]{8,128}")
PROMPT_MAX = 2000  # characters, a still's and a clip's alike


def slug(value: str, *, who: str, flag: str = "--character") -> str:
    if not SLUG.fullmatch(value):
        raise SystemExit(f"{who}: {flag} {value!r} is not a character slug: 1 to 40 lower-case letters, digits, _ "
                         "and -, starting and ending with a letter or digit (caryl, ash_soldier)")
    return value


def state(value: str, *, who: str, flag: str) -> str:
    if not STATE.fullmatch(value):
        raise SystemExit(f"{who}: {flag} {value!r} is not a state name: a letter, then up to 31 letters, digits and "
                         "_ (Idle, Attack1, IdleToRun)")
    return value


def prompt(value: str, *, who: str, flag: str = "--prompt") -> str:
    """`value` as the cloud takes a prompt: with the space around it gone, 1 to 2000 characters."""
    text = value.strip()
    if not text:
        raise SystemExit(f"{who}: {flag} is empty")
    if len(text) > PROMPT_MAX:
        raise SystemExit(f"{who}: {flag} is {len(text)} characters, and the cloud takes {PROMPT_MAX} at most")
    return text


def new_key() -> str:
    return uuid.uuid4().hex


def key(value: str, *, who: str, what: str = "--idempotency-key") -> str:
    if not KEY.fullmatch(value):
        raise SystemExit(f"{who}: {what} {value!r} is not a key the cloud takes: 8 to 128 letters, digits, _ and -")
    return value
