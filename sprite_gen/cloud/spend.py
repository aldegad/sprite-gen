# SPDX-License-Identifier: Apache-2.0
"""No silent spend (docs/cloud.md): what stands between a cloud verb and a request that costs credits.

Three steps, in this order, for `gen --provider cloud` and `anim --provider cloud` alike:

1. `gate`, before any request at all: a run with neither `--yes` nor a person at the terminal to ask is refused
   with exit code 2 and nothing sent. `--dry-run` passes, since it buys nothing.
2. `quote`: the price is asked (`POST /api/cli/quote`) and said with the balance on stderr.
3. `confirm`: too few credits ends the run with nothing bought. With `--yes` the buy goes on; otherwise the
   person is asked `[y/N]` and anything but yes ends it with exit code 2.
"""
from __future__ import annotations

import sys
from typing import Any

from . import client

EXIT_UNCONFIRMED = 2
QUOTE_PATH = "/api/cli/quote"
KIND_QUOTE = "sprite-gen-cloud-quote"


def interactive() -> bool:
    """Whether a person is here to be asked: the question goes to stderr and the answer is read from stdin. A
    stream that is not there (a program started with none) is nobody."""
    return all(stream is not None and hasattr(stream, "isatty") and stream.isatty() for stream in (sys.stdin, sys.stderr))


def gate(who: str, *, yes: bool, dry_run: bool) -> None:
    if yes or dry_run or interactive():
        return
    print(f"{who}: this spends cloud credits and nobody is here to confirm it, so nothing was sent. "
          "Pass --dry-run to see the price, then --yes to buy.", file=sys.stderr)
    raise SystemExit(EXIT_UNCONFIRMED)


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def quote(who: str, asks: list[dict[str, Any]]) -> dict[str, Any]:
    """The price of `asks`, each one quote request: the credits together, the balance, and whether it is enough."""
    answers = []
    for ask in asks:
        answer = client.call("POST", QUOTE_PATH, ask, who=who, safe=True)
        if not (_number(answer.get("credits")) and _number(answer.get("balance")) and isinstance(answer.get("enough"), bool)):
            raise SystemExit(f"{who}: the cloud's quote names no credits, balance and enough; nothing was bought")
        answers.append(answer)
    credits, balance = sum(a["credits"] for a in answers), answers[-1]["balance"]
    return {"credits": credits, "balance": balance, "enough": all(a["enough"] for a in answers) and credits <= balance}


def confirm(who: str, priced: dict[str, Any], what: str, *, yes: bool) -> None:
    print(f"{who}: {what} costs {priced['credits']:g} credits; the balance is {priced['balance']:g}", file=sys.stderr)
    if not priced["enough"]:
        raise SystemExit(f"{who}: {priced['credits']:g} credits is more than the balance of {priced['balance']:g}; "
                         "nothing was bought")
    if yes:
        return
    sys.stderr.write(f"{who}: buy it? [y/N] ")
    sys.stderr.flush()
    if sys.stdin.readline().strip().lower() not in ("y", "yes"):
        print(f"{who}: not confirmed; nothing was bought", file=sys.stderr)
        raise SystemExit(EXIT_UNCONFIRMED)


def dry_run_report(priced: dict[str, Any], what: str, *, as_json: bool) -> int:
    """What `--dry-run` prints: the price, with nothing bought."""
    client.say({"kind": KIND_QUOTE, "bought": False, "what": what, **priced},
               [f"{what}: {priced['credits']:g} credits (balance {priced['balance']:g}"
                + ("" if priced["enough"] else ", not enough") + "); nothing was bought"], as_json=as_json)
    return 0
