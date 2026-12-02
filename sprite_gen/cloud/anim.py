# SPDX-License-Identifier: Apache-2.0
"""`sprite-gen anim --provider cloud` (docs/cloud.md): a character's motion clips made by the cloud, on MAGI-2.

Three things it asks for, one per run:

- `--state NAME [--still PATH]`: one state's clip (`POST .../states`), from a still the cloud made or, without
  `--still`, from the character's standing still (its first still);
- `--bridge NAME --from STATE[:ANCHOR] --to STATE[:ANCHOR]`: a clip between a frame of one state and a frame of
  another (`POST .../transitions`). An anchor is `first`, `last` or `frame:N`, and `mirror:` before it takes the
  frame turned over, so `Idle:first` to `Idle:mirror:first` is a turn. Left out, a bridge leaves its first state
  at its `last` frame and enters the next at its `first`;
- `--spec FILE`: several of both, quoted together and confirmed once.

Every clip is MAGI-2 (`--model magi_2`, the one choice), 4 to 30 whole seconds (4 unless `--duration` says longer),
and says what its motion is (`--prompt`, which the cloud requires). Nothing is bought before the price was asked
and confirmed (`spend`), and each clip goes under its own `Idempotency-Key`. The clips are waited for unless
`--no-wait`; since the cloud films a bridge from frames of both its states, the states of the same run a bridge
joins are waited for before the bridge is bought. The frames are cut, looked at and approved on the board
(`sprite-gen open`) and come to the project with `sprite-gen pull`: this verb draws no frame here and needs no
ffmpeg.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any

from sprite_gen.gen.base import PROVIDER_CLOUD

from . import client, names, session, spend, still

WHO = "anim"
MODEL = "magi_2"
MODELS = (MODEL,)
DEFAULT_SECONDS = 4
MIN_SECONDS, MAX_SECONDS = 4, 30  # the MAGI-2 clips the cloud makes, in whole seconds
KINDS = ("loop", "oneshot", "phased")
DEFAULT_KIND = "loop"
ANCHOR = re.compile(r"(mirror:)?(first|last|frame:\d+)")
DEFAULT_FROM_ANCHOR, DEFAULT_TO_ANCHOR = "last", "first"
WAIT_SECONDS = 900.0
KIND_REPORT = "sprite-gen-cloud-anim-report"
STATE, BRIDGE = "state", "bridge"
QUOTE_KIND = {STATE: "state_clip", BRIDGE: "bridge_clip"}
SPEC_KEYS = {"character", "still", "model", "duration", "states", "bridges"}
SPEC_STATE_KEYS = {"name", "kind", "prompt", "still", "duration"}
SPEC_BRIDGE_KEYS = {"name", "from", "to", "prompt", "duration"}
# Statuses of a clip this run did not see through: the cloud refused it, or it was not sent after a refusal.
REFUSED, NOT_SENT, QUEUED = "refused", "not_sent", "queued"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--provider", required=True, choices=(PROVIDER_CLOUD,), help="where the clips are made: the "
                        "cloud, named so that a run that spends its credits says so")
    parser.add_argument("--character", required=True, metavar="SLUG", help="the character the clips belong to")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--state", metavar="NAME", help="make this state's clip, from --still or the character's "
                      "standing still")
    what.add_argument("--bridge", metavar="NAME", help="make the clip between --from and --to under this name")
    what.add_argument("--spec", type=Path, metavar="FILE", help="a JSON plan of several states and bridges "
                      "(docs/cloud.md), quoted together and confirmed once")
    parser.add_argument("--still", type=Path, metavar="PATH", help="the still a state starts from: one `gen "
                        "--provider cloud` made, with its receipt beside it. Left out, the character's standing still "
                        "(its first still)")
    parser.add_argument("--kind", choices=KINDS, help=f"with --state: how the state plays (default {DEFAULT_KIND})")
    parser.add_argument("--from", dest="from_", metavar="STATE[:ANCHOR]", help="with --bridge: the state it leaves "
                        f"and at which frame (first, last, frame:N; default {DEFAULT_FROM_ANCHOR})")
    parser.add_argument("--to", metavar="STATE[:ANCHOR]", help="with --bridge: the state it enters and at which "
                        f"frame (default {DEFAULT_TO_ANCHOR}; mirror:first is that frame turned over)")
    parser.add_argument("--prompt", help="with --state or --bridge: what the motion is (the cloud requires it), "
                        "1 to 2000 characters")
    parser.add_argument("--model", choices=MODELS, default=MODEL, help="the video model: MAGI-2, the one the cloud runs")
    parser.add_argument("--duration", type=int, default=DEFAULT_SECONDS, metavar="SECONDS",
                        help=f"clip length in whole seconds, {MIN_SECONDS} to {MAX_SECONDS} (default "
                        f"{DEFAULT_SECONDS})")
    parser.add_argument("--wait", dest="wait", action="store_true", default=True, help="wait for the clips (default)")
    parser.add_argument("--no-wait", dest="wait", action="store_false", help="return once the clips are queued")
    parser.add_argument("--timeout", type=float, default=WAIT_SECONDS, metavar="SECONDS",
                        help=f"with --wait: how long to wait for each clip (default {WAIT_SECONDS:g}); a clip still "
                        "being made goes on in the cloud")
    parser.add_argument("--yes", action="store_true", help="buy without being asked: the price is still asked and "
                        "said first. Without it, a run with nobody at the terminal exits 2 having sent nothing")
    parser.add_argument("--dry-run", action="store_true", help="ask the price, say it and buy nothing")
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    parser.add_argument("--idempotency-key", metavar="KEY", help="the key the clips are bought under (8 to 128 "
                        "letters, digits, _ and -); the same key again buys nothing again, so a run that got no "
                        "answer can be made again with it")


def _end(value: str, *, flag: str, default_anchor: str) -> tuple[str, str]:
    """`STATE[:ANCHOR]` as a state name and an anchor."""
    name, _, anchor = value.partition(":")
    anchor = anchor or default_anchor
    if not ANCHOR.fullmatch(anchor):
        raise SystemExit(f"anim: {flag} {value!r}: {anchor!r} is not an anchor (first, last, frame:N, each also "
                         "after mirror:)")
    return names.state(name, who=WHO, flag=flag), anchor


def _seconds(value: Any, *, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SystemExit(f"anim: {where} is not a whole number of seconds")
    if not MIN_SECONDS <= value <= MAX_SECONDS:
        raise SystemExit(f"anim: {where} {value} is not the length of a MAGI-2 clip the cloud makes ({MIN_SECONDS} "
                         f"to {MAX_SECONDS} seconds)")
    return value


def _prompt(prompt: str | None, *, where: str) -> str:
    """A clip's prompt, which the cloud requires: `--prompt` for one clip, `prompt` for each clip of a spec."""
    flag = "--prompt" if where in ("--state", "--bridge") else f"{where}.prompt"
    if prompt is None:
        raise SystemExit(f"anim: {where} has no prompt ({flag}): what the motion is, which the cloud's clip request "
                         "requires (\"breathing in place\", \"pushes off into a run\")")
    return names.prompt(prompt, who=WHO, flag=flag)


def _state(name: str, *, kind: str | None, prompt: str | None, still_path: Path | None, duration: int,
           where: str) -> dict[str, Any]:
    """One state's clip; `still_path` None films the character's standing still."""
    if kind is not None and kind not in KINDS:
        raise SystemExit(f"anim: {where}: kind {kind!r} is not one of {', '.join(KINDS)}")
    return {"type": STATE, "name": names.state(name, who=WHO, flag=where), "kind": kind or DEFAULT_KIND,
            "prompt": _prompt(prompt, where=where), "still": still_path, "duration": duration}


def _bridge(name: str, *, from_: str | None, to: str | None, prompt: str | None, duration: int,
            where: str) -> dict[str, Any]:
    if not from_ or not to:
        raise SystemExit(f"anim: {where} needs both of its ends: --from STATE[:ANCHOR] and --to STATE[:ANCHOR]")
    from_state, from_anchor = _end(from_, flag="--from", default_anchor=DEFAULT_FROM_ANCHOR)
    to_state, to_anchor = _end(to, flag="--to", default_anchor=DEFAULT_TO_ANCHOR)
    return {"type": BRIDGE, "name": names.state(name, who=WHO, flag=where), "prompt": _prompt(prompt, where=where),
            "duration": duration, "from_state": from_state, "from_anchor": from_anchor, "to_state": to_state,
            "to_anchor": to_anchor}


def _text(value: Any, *, where: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise SystemExit(f"anim: {where} is not text")
    return value


def _spec_items(args: argparse.Namespace) -> list[dict[str, Any]]:
    """The clips a `--spec` file plans. Its paths are read from the file's own folder; a clip's own value comes
    before the file's and the file's before the flag's."""
    for flag, value in (("--kind", args.kind), ("--from", args.from_), ("--to", args.to), ("--prompt", args.prompt)):
        if value is not None:
            raise SystemExit(f"anim: {flag} describes one clip; in a --spec each clip carries its own")
    path = Path(args.spec).expanduser()
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"anim: cannot read --spec {path}: {exc}") from exc
    if not isinstance(spec, dict):
        raise SystemExit(f"anim: --spec {path} is not a JSON object")

    def known(entry: Any, keys: set[str], where: str) -> dict[str, Any]:
        if not isinstance(entry, dict):
            raise SystemExit(f"anim: --spec {where} is not an object")
        unknown = sorted(set(entry) - keys)
        if unknown:
            raise SystemExit(f"anim: --spec {where} has {', '.join(unknown)}, which a plan does not have "
                             f"(it has {', '.join(sorted(keys))})")
        return entry

    known(spec, SPEC_KEYS, "the plan")
    if spec.get("character") is not None and spec["character"] != args.character:
        raise SystemExit(f"anim: --spec {path} plans {spec['character']!r} and --character is {args.character!r}")
    if spec.get("model", MODEL) not in MODELS:
        raise SystemExit(f"anim: --spec model {spec['model']!r}: the cloud's clips are {MODEL}")
    duration = _seconds(spec["duration"], where="--spec duration") if "duration" in spec else args.duration

    def from_spec(value: Any, where: str) -> Path | None:
        text = _text(value, where=where)
        return None if text is None else (path.parent / Path(text).expanduser())

    shared_still = from_spec(spec.get("still"), "still") or args.still
    states, bridges = spec.get("states", []), spec.get("bridges", [])
    if not isinstance(states, list) or not isinstance(bridges, list):
        raise SystemExit("anim: --spec states and bridges are lists")
    items = []
    for index, entry in enumerate(states):
        where = f"states[{index}]"
        entry = known(entry, SPEC_STATE_KEYS, where)
        items.append(_state(str(entry.get("name", "")), kind=_text(entry.get("kind"), where=f"{where}.kind"),
                            prompt=_text(entry.get("prompt"), where=f"{where}.prompt"),
                            still_path=from_spec(entry.get("still"), f"{where}.still") or shared_still,
                            duration=_seconds(entry["duration"], where=f"--spec {where}.duration")
                            if "duration" in entry else duration, where=f"--spec {where}"))
    for index, entry in enumerate(bridges):
        where = f"bridges[{index}]"
        entry = known(entry, SPEC_BRIDGE_KEYS, where)
        items.append(_bridge(str(entry.get("name", "")), from_=_text(entry.get("from"), where=f"{where}.from"),
                             to=_text(entry.get("to"), where=f"{where}.to"),
                             prompt=_text(entry.get("prompt"), where=f"{where}.prompt"),
                             duration=_seconds(entry["duration"], where=f"--spec {where}.duration")
                             if "duration" in entry else duration, where=f"--spec {where}"))
    if not items:
        raise SystemExit(f"anim: --spec {path} plans no state and no bridge")
    seen: set[str] = set()
    for item in items:
        # a bridge is a state of the exported character too, so one name is one clip
        if item["name"] in seen:
            raise SystemExit(f"anim: --spec names {item['name']} twice; a state or bridge name is one clip")
        seen.add(item["name"])
    return items


def _items(args: argparse.Namespace) -> list[dict[str, Any]]:
    """What this run asks for, every flag checked, with nothing sent."""
    if args.spec is not None:
        return _spec_items(args)
    duration = _seconds(args.duration, where="--duration")
    if args.state is not None:
        for flag, value in (("--from", args.from_), ("--to", args.to)):
            if value is not None:
                raise SystemExit(f"anim: {flag} is an end of a --bridge; a --state starts from a still")
        return [_state(args.state, kind=args.kind, prompt=args.prompt, still_path=args.still, duration=duration,
                       where="--state")]
    for flag, value in (("--still", args.still), ("--kind", args.kind)):
        if value is not None:
            raise SystemExit(f"anim: {flag} is a --state's; a --bridge starts from frames of the states it joins")
    return [_bridge(args.bridge, from_=args.from_, to=args.to, prompt=args.prompt, duration=duration,
                    where="--bridge")]


def _body(item: dict[str, Any]) -> dict[str, Any]:
    """The request the contract names for one clip. A state with no still names none: the cloud films the
    character's standing still."""
    if item["type"] == STATE:
        still = {"still_job_id": item["still_job_id"]} if item.get("still_job_id") else {}
        return {"state_name": item["name"], "kind": item["kind"], **still, "prompt": item["prompt"], "model": MODEL,
                "duration": item["duration"], "loop": item["kind"] == "loop"}
    return {"name": item["name"], "from_state": item["from_state"], "from_anchor": item["from_anchor"],
            "to_state": item["to_state"], "to_anchor": item["to_anchor"], "prompt": item["prompt"], "model": MODEL,
            "duration": item["duration"]}


def _quotes(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One quote request for each kind and length of clip, in the order they are first asked for."""
    counts: dict[tuple[str, int], int] = {}
    for item in items:
        key = (QUOTE_KIND[item["type"]], item["duration"])
        counts[key] = counts.get(key, 0) + 1
    return [{"kind": kind, "model": MODEL, "duration": duration, "count": count}
            for (kind, duration), count in counts.items()]


def _reported(item: dict[str, Any]) -> dict[str, Any]:
    kept = ("type", "name", "kind", "from_state", "from_anchor", "to_state", "to_anchor", "model", "duration",
            "idempotency_key", "state_id", "transition_id", "job_id", "board_url", "status", "error")
    return {key: item[key] for key in kept if key in item}


def _going(item: dict[str, Any]) -> bool:
    """Whether the cloud took the clip and has neither made nor ended it."""
    return isinstance(item.get("job_id"), str) and item.get("status") not in (client.JOB_DONE, *client.JOB_ENDED)


def _got_there(item: dict[str, Any], *, waited: bool) -> bool:
    """Whether the clip got as far as the run asked: made, where it waited; taken by the cloud, where it did not."""
    if not isinstance(item.get("job_id"), str):
        return False
    return item.get("status") == client.JOB_DONE if waited else item.get("status") not in client.JOB_ENDED


def run(**kwargs: object) -> int:
    args = client.parsed("sprite-gen anim", add_arguments, kwargs)
    character = names.slug(args.character, who=WHO)
    items = _items(args)
    base_key = names.key(args.idempotency_key, who=WHO) if args.idempotency_key else names.new_key()
    for item in items:
        item["model"] = MODEL
        item["idempotency_key"] = names.key(
            base_key if len(items) == 1 else f"{base_key}-{item['type']}-{item['name']}", who=WHO,
            what=f"the key of {item['type']} {item['name']} (--idempotency-key and its name)")
        if item["type"] == STATE and item["still"] is not None:
            receipt = still.read_receipt(item["still"], who=WHO, flag="--still")
            if receipt.get("character") not in (None, character):
                raise SystemExit(f"anim: --still {item['still']} was made for character {receipt['character']!r}, "
                                 f"not {character!r}")
            item["still_job_id"] = receipt["job_id"]
    spend.gate(WHO, yes=args.yes, dry_run=args.dry_run)

    origin = session.signed_in(WHO)["origin"]
    priced = spend.quote(WHO, _quotes(items))
    what = (f"{len(items)} MAGI-2 clips" if len(items) > 1
            else f"one MAGI-2 {items[0]['type']} clip ({items[0]['name']}, {items[0]['duration']}s)")
    if args.dry_run:
        return spend.dry_run_report(priced, what, as_json=args.json)
    spend.confirm(WHO, priced, what, yes=args.yes)

    slug = urllib.parse.quote(character, safe="")
    paths = {STATE: f"/api/cli/characters/{slug}/states", BRIDGE: f"/api/cli/characters/{slug}/transitions"}
    stopped = False

    def send(batch: list[dict[str, Any]]) -> None:
        nonlocal stopped
        for item in batch:  # a batch is queued before any of it is waited for: its clips are made side by side
            if stopped:
                item["status"] = NOT_SENT
                continue
            try:
                made = client.call("POST", paths[item["type"]], _body(item), who=WHO,
                                   idempotency_key=item["idempotency_key"])
            except client.Refused as refused:
                print(str(refused), file=sys.stderr)
                item.update(status=REFUSED, error=refused.error or str(refused.status))
                stopped = True  # what refused one clip (too few credits, a still it does not know) refuses the next
                continue
            for key in ("state_id", "transition_id", "job_id", "board_url"):
                if made.get(key) is not None:
                    item[key] = made[key]
            item["status"] = made.get("status") or QUEUED

    def wait(batch: list[dict[str, Any]]) -> None:
        for item in batch:
            if not isinstance(item.get("job_id"), str) or item.get("waited"):
                continue
            item["waited"] = True
            try:
                job = client.wait_job(item["job_id"], who=WHO, timeout=args.timeout)
            except (client.JobEnded, client.JobUnfinished) as ended:
                print(str(ended), file=sys.stderr)
                job = ended.job
            item["status"] = job.get("status") or item["status"]
            if job.get("error"):
                item["error"] = job["error"]

    bridges = [item for item in items if item["type"] == BRIDGE]
    joined = {end for item in bridges for end in (item["from_state"], item["to_state"])}
    states = [item for item in items if item["type"] == STATE]
    if args.wait and any(item["name"] in joined for item in states):
        # the cloud films a bridge from frames of both its states: those of this run are made before it is bought
        send(states)
        wait([item for item in states if item["name"] in joined])
        send(bridges)
    else:
        send(items)
    if args.wait:
        wait(items)

    done = all(_got_there(item, waited=args.wait) for item in items)
    payload = {"kind": KIND_REPORT, "provider": PROVIDER_CLOUD, "origin": origin, "character": character,
               "quote": priced, "waited": bool(args.wait), "items": [_reported(item) for item in items]}
    client.say(payload, [f"{item['type']} {item['name']}: {item.get('status')}"
                         + (f" ({item['error']})" if item.get("error") else "")
                         + (f", job {item['job_id']}" if item.get("job_id") else "")
                         + (f", {item['board_url']}" if item.get("board_url") else "") for item in items]
               + ([] if done else ["not every clip is " + ("done" if args.wait else "queued")
                                   + "; see the board (`sprite-gen open`)"]), as_json=args.json)
    if args.wait and any(_going(item) for item in items):
        print(f"anim: run the same command with --idempotency-key {base_key} to wait for the clips still being "
              "made; a clip already bought is not bought twice", file=sys.stderr)
    return 0 if done else 1
