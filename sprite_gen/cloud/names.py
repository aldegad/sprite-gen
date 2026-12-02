# SPDX-License-Identifier: Apache-2.0
"""The names a cloud verb sends, checked before anything is sent (docs/cloud.md): a character's slug, a state's or
bridge's name, and the `Idempotency-Key` of a paid request.

A slug and a state name become a folder and a file name in the game project and a path of the cloud's address, so
each is held to letters, digits, `_` and `-`. The cloud takes an `Idempotency-Key` of 8 to 128 of the same
characters; a key it would refuse is refused here, with nothing sent.
"""
from __future__ import annotations

import re
import uuid

SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
STATE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
KEY = re.compile(r"[A-Za-z0-9_-]{8,128}")


def slug(value: str, *, who: str, flag: str = "--character") -> str:
    if not SLUG.fullmatch(value):
        raise SystemExit(f"{who}: {flag} {value!r} is not a character slug: lower-case letters, digits, _ and -, "
                         "starting with a letter or digit (caryl, ash_soldier)")
    return value


def state(value: str, *, who: str, flag: str) -> str:
    if not STATE.fullmatch(value):
        raise SystemExit(f"{who}: {flag} {value!r} is not a state name: letters, digits and _, starting with a "
                         "letter (Idle, Attack1, IdleToRun)")
    return value


def new_key() -> str:
    return uuid.uuid4().hex


def key(value: str, *, who: str, what: str = "--idempotency-key") -> str:
    if not KEY.fullmatch(value):
        raise SystemExit(f"{who}: {what} {value!r} is not a key the cloud takes: 8 to 128 letters, digits, _ and -")
    return value
