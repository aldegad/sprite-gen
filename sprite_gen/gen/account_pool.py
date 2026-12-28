# SPDX-License-Identifier: Apache-2.0
"""The account a codex or grok call runs on (docs/gen.md "Accounts from an account pool").

Owns: the home an engine's call runs on, and the one move of a call the engine refused because its usage is used up.

- The engine's own home variable (`CODEX_HOME`, `GROK_HOME`) set: the user's choice. Used as it is and never moved;
  set but empty is refused.
- Otherwise, with an account pool on PATH (the Kuma Studio CLI, `kuma`) and SPRITE_GEN_ACCOUNT_POOL not `off`, the
  pool is asked which account a call runs on now (`kuma engine-account call-home <engine> --json`). The pool owns the
  accounts and their usage: it answers an account and its home, and moves off an account it already reads as spent
  before it answers. Nothing here keeps a list of accounts or a limit.
- Otherwise the engine's own default, `~/.codex` or `~/.grok`, as before.

A call that ran on an account the pool answered and that the engine refused for its used-up usage is handed back to the
pool once (`kuma engine-account call-refused <engine> --account … --started-at … --json`): the pool answers another
account with room, or that there is none. A pool that does not answer, or answers what is not its answer, is said on
stderr and the call runs on the engine's own default home, moved by nothing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .base import provider_subprocess_env

# Whether the account pool is asked (`on` where unset or empty, `off` never); anything else is refused.
POOL_ENV = "SPRITE_GEN_ACCOUNT_POOL"
POOL_BINARY = "kuma"
POOL_TIMEOUT_SECONDS = 30
_NOT_ANSWERED = "the account pool did not answer"


@dataclass(frozen=True)
class Engine:
    """An engine whose calls run on a home of its own: its `name` at the pool, the variable that names a home
    (`home_env`), its own default under the user's home (`default`), and `who` opens a refusal of its calls."""

    name: str
    home_env: str
    default: str
    who: str


CODEX = Engine("codex", "CODEX_HOME", ".codex", "codex-gen")
GROK = Engine("grok", "GROK_HOME", ".grok", "xai")


@dataclass(frozen=True)
class EngineHome:
    """Where an engine's call runs: `root` the engine's state root, `env` what names it to a child (`{}` for the
    engine's own default), `account` the pool's account when the pool chose it (None: the user's own choice of home,
    or no pool), and `moves` the account moves this call took, in order, as the report keeps them."""

    engine: Engine
    root: Path
    env: dict[str, str] = field(default_factory=dict)
    account: str | None = None
    moves: tuple[dict[str, Any], ...] = ()

    def child_env(self) -> dict[str, str]:
        """The env a child of the engine runs with: the provider env (`base.provider_subprocess_env`) and this home."""
        return {**provider_subprocess_env(), **self.env}

    def report(self) -> dict[str, Any]:
        """What a call's report says of the account it ran on (`extra.account`, `extra.account_moves`); nothing of a
        home the pool did not choose."""
        return {**({"account": self.account} if self.account is not None else {}),
                **({"account_moves": list(self.moves)} if self.moves else {})}


def pool_on(env: Mapping[str, str] | None = None) -> bool:
    """Whether the account pool may be asked (`POOL_ENV`, in `env`, default `os.environ`)."""
    named = (os.environ if env is None else env).get(POOL_ENV) or "on"
    if named not in ("on", "off"):
        raise SystemExit(f"{POOL_ENV}={named!r}: name off (codex and grok calls run on CODEX_HOME and GROK_HOME or the "
                         "engines' own homes, no account pool asked) or on (the default), or leave it unset")
    return named == "on"


def _pool_binary() -> str | None:
    """The account pool's CLI on PATH, or None when there is none."""
    return shutil.which(POOL_BINARY)


def _default_home(engine: Engine, account: str | None = None, moves: tuple[dict[str, Any], ...] = ()) -> EngineHome:
    return EngineHome(engine, Path.home() / engine.default, {}, account, moves)


def _ask_pool(binary: str, *args: str) -> dict[str, Any] | str:
    """The pool's JSON object for `kuma engine-account <args> --json`, or why there is none. What the pool says on
    stderr is repeated only by its last line, which names no secret."""
    try:
        completed = subprocess.run([binary, "engine-account", *args, "--json"], capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", env=provider_subprocess_env(),
                                   timeout=POOL_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return f"no answer within {POOL_TIMEOUT_SECONDS}s"
    except OSError as exc:
        return f"it could not be run: {type(exc).__name__}"
    if completed.returncode != 0:
        said = (completed.stderr or "").strip().splitlines()
        return f"exit {completed.returncode}" + (f": {said[-1]}" if said else "")
    try:
        answer = json.loads(completed.stdout or "")
    except json.JSONDecodeError:
        return "its answer is not JSON"
    return answer if isinstance(answer, dict) else "its answer is not a JSON object"


def _home_from(engine: Engine, answer: dict[str, Any], moves: tuple[dict[str, Any], ...]) -> EngineHome | str:
    """The home an answer names (`account`, `home`: an absolute path, or null for the engine's own default), or why it
    is not the pool's answer."""
    account, home = answer.get("account"), answer.get("home")
    if not isinstance(account, str) or not account:
        return "its answer names no account"
    if home is None:
        return _default_home(engine, account, moves)
    if not isinstance(home, str) or not Path(home).is_absolute():
        return f"its answer names no absolute home for account {account}"
    return EngineHome(engine, Path(home), {engine.home_env: home}, account, moves)


def _spent_move(answer: dict[str, Any]) -> dict[str, Any] | str:
    """The move a call-home answer made off a spent account, as the report keeps it, or why it is not one."""
    spent = answer.get("spent")
    if not isinstance(answer.get("from"), str) or not isinstance(spent, dict):
        return "its answer moved the call but names no spent account"
    return {"from": answer["from"], "to": answer.get("account"), "cause": "spent", "window": spent.get("window"),
            "resets_at": spent.get("resetsAt")}


def _say(engine: Engine, line: str) -> None:
    print(f"[gen] {engine.name}: {line}", file=sys.stderr, flush=True)


def _spent_words(spent: dict[str, Any]) -> str:
    resets = spent.get("resetsAt")
    return f"{spent.get('window') or spent.get('source')}{f', resets {resets}' if resets else ''}"


def call_home(engine: Engine) -> EngineHome:
    """The home a call of `engine` runs on (see the module): the one the user named, the account pool's, or the
    engine's own default."""
    configured = os.environ.get(engine.home_env)
    if configured is not None:
        if not configured.strip():
            raise SystemExit(f"{engine.who}: {engine.home_env} is set but empty; refusing to use the default root")
        root = Path(configured).expanduser().resolve()
        return EngineHome(engine, root, {engine.home_env: str(root)})
    if not pool_on():
        return _default_home(engine)
    binary = _pool_binary()
    if binary is None:
        return _default_home(engine)
    answer = _ask_pool(binary, "call-home", engine.name)
    if isinstance(answer, dict) and answer.get("engine") != engine.name:
        answer = f"its answer is not for {engine.name}"
    moves: tuple[dict[str, Any], ...] = ()
    if isinstance(answer, dict) and answer.get("moved") is True:
        move = _spent_move(answer)
        answer, moves = (move, ()) if isinstance(move, str) else (answer, (move,))
    home = _home_from(engine, answer, moves) if isinstance(answer, dict) else answer
    if isinstance(home, str):
        _say(engine, f"{_NOT_ANSWERED} ({home}); the call runs on the default {engine.name.capitalize()} home")
        return _default_home(engine)
    if moves:
        _say(engine, f"account {moves[0]['from']} is spent ({_spent_words(answer['spent'])}); the account pool runs "
                     f"the call on account {home.account}")
    elif isinstance(answer.get("spent"), dict):
        _say(engine, f"account {home.account} is spent ({_spent_words(answer['spent'])}) and the account pool has no "
                     f"other account with room ({answer.get('reason') or 'no reason given'})")
    return home


def moved_after_refusal(home: EngineHome, started_at: float) -> EngineHome | None:
    """Where a call the engine refused for its used-up usage on `home` runs again, or None when it is not moved: a home
    the pool did not choose (the user's own, the engine's default without a pool), a home it already moved to (a call
    moves once), a pool with no other account with room, or a pool that does not answer (each said on stderr).
    `started_at` is when the refused run started (`time.time()`): the pool takes a move made since as the answer."""
    if home.account is None or any(move["cause"] == "usage-limit" for move in home.moves):
        return None
    engine, binary = home.engine, _pool_binary()
    answer = _ask_pool(binary, "call-refused", engine.name, "--account", home.account, "--started-at",
                       str(int(started_at * 1000))) if binary else "it is no longer on PATH"
    if isinstance(answer, dict) and answer.get("moved") is False:
        _say(engine, f"account {home.account} hit its usage limit and the account pool has no other account with room "
                     f"({answer.get('reason') or 'no reason given'})")
        return None
    move = {"from": home.account, "to": answer.get("account") if isinstance(answer, dict) else None,
            "cause": "usage-limit"}
    moved = _home_from(engine, answer, (*home.moves, move)) if isinstance(answer, dict) and answer.get("moved") is True \
        else answer if isinstance(answer, str) else "its answer says neither moved nor not"
    if isinstance(moved, str):
        _say(engine, f"account {home.account} hit its usage limit and {_NOT_ANSWERED} ({moved}); the call is not moved")
        return None
    _say(engine, f"account {home.account} hit its usage limit; the account pool runs the call again on account "
                 f"{moved.account}")
    return moved
