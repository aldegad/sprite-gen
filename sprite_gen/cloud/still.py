# SPDX-License-Identifier: Apache-2.0
"""`sprite-gen gen --provider cloud` (docs/cloud.md): one still drawn by the cloud on its credits.

`gen` hands the call over here and runs none of its local pipeline: the cloud draws and stores the still itself.
What this sends is the request the cloud's contract names (`POST /api/cli/stills`: the prompt, the character it
belongs to, `--quality`, `--aspect-ratio`, `--direction`, `--chroma-key`, `--transparent`, a reference still),
after the price was asked and confirmed (`spend`), and only one the cloud draws: a square still, one of its five
qualities, a prompt of 1 to 2000 characters. A flag that steers the local pipeline (its matte, its working folder,
a provider's model) has nothing to act on here and is refused by name before anything is sent, as a local provider
refuses a flag it cannot honour. So is a prompt piece the request has no field for (`--facing`, `--handed`,
`--body-plan`): the cloud writes the view sentence for `direction` itself, and the engine's own sentence in the
prompt would be a second one.

The cloud delivers the still on the chroma background it drew it on (`chroma_key`: green, or magenta for a green
character) and keys nothing. Without `--transparent` it is published as delivered. With it, a picture with no
transparent pixel has that background taken out here by the engine's matte (`key_background`), checked by the
engine's judgment of an alpha band, and published as the cut-out. Beside it goes a receipt (`<out>.cloud.json`:
the job, the character, its chroma key, whether it was keyed here and the published picture's sha256): the cloud's
CLI API takes no upload, so `anim --still` and `gen --ref` name a still by the job that made it, and the receipt is
how a file on disk says which job that was.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from sprite_gen import gen
from sprite_gen.frames import cutout
from sprite_gen.gen import chroma
from sprite_gen.gen.base import PROVIDER_CLOUD, publish_png
from sprite_gen.spec.runio import atomic_write_text

from . import client, names, session, spend

WHO = "gen"
STILLS_PATH = "/api/cli/stills"
WAIT_SECONDS = 600.0
RECEIPT_SUFFIX = ".cloud.json"
KIND_RECEIPT = "sprite-gen-cloud-still"
KIND_REPORT = "sprite-gen-cloud-still-report"
# `gen`'s flags that steer the local pipeline, by their argparse names: given on the cloud, each is refused.
LOCAL_ONLY = ("model", "resolution", "size", "mask", "alpha_mode", "decontam", "facing_fix", "trim_alpha",
              "layout_guide", "white_check", "keep_session", "workdir")
# `gen`'s prompt pieces the still request has no field for: the cloud writes the view sentence for `direction`.
NO_FIELD = ("facing", "handed", "body_plan")
QUALITIES = ("low", "medium", "high", "xhigh", "max")
ASPECT_RATIO = "1:1"  # the cloud draws square stills alone


def given(args: argparse.Namespace, parser: argparse.ArgumentParser, dests: tuple[str, ...]) -> list[str]:
    """Which of `dests` were given: the flags whose value is not the parser's default."""
    return ["--" + dest.replace("_", "-") for dest in dests if getattr(args, dest, None) != parser.get_default(dest)]


# ---- the receipt: which cloud job a still on disk came from ----


def receipt_path(image: Path) -> Path:
    return image.with_name(image.name + RECEIPT_SUFFIX)


def write_receipt(image: Path, *, origin: str, job_id: str, character_id: Any, character: str | None,
                  chroma_key: str | None, keyed: bool) -> Path:
    path = receipt_path(image)
    atomic_write_text(path, json.dumps({
        "kind": KIND_RECEIPT, "origin": origin, "job_id": job_id, "character_id": character_id,
        "character": character, "chroma_key": chroma_key, "keyed": keyed,
        "sha256": hashlib.sha256(image.read_bytes()).hexdigest()}, ensure_ascii=False, indent=2) + "\n")
    return path


def read_receipt(image: Path, *, who: str, flag: str) -> dict[str, Any]:
    """The cloud job `image` came from, by the receipt beside it. Read from this machine alone, so it is checked
    before anything is sent. Refused: a file with no receipt, one changed since the cloud made it, and one made at
    another origin than the one signed in at."""
    image = Path(image).expanduser()
    if not image.is_file():
        raise SystemExit(f"{who}: {flag} {image} is not a file")
    path = receipt_path(image)
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(receipt, dict) or receipt.get("kind") != KIND_RECEIPT or not isinstance(receipt.get("job_id"), str):
            raise ValueError("not a cloud still's receipt")
    except FileNotFoundError:
        raise SystemExit(
            f"{who}: {flag} {image} has no cloud receipt ({path.name}) beside it. The cloud works from a still it "
            f"made, named by its job, and its CLI takes no upload: make the still with `sprite-gen gen --provider "
            f"{PROVIDER_CLOUD}` and pass that file") from None
    except (OSError, ValueError) as exc:
        raise SystemExit(f"{who}: cannot read the cloud receipt {path}: {exc}") from exc
    if hashlib.sha256(image.read_bytes()).hexdigest() != receipt.get("sha256"):
        raise SystemExit(f"{who}: {flag} {image} is not the picture its cloud receipt was written for (it changed "
                         f"since job {receipt['job_id']} made it); the cloud would work from its own copy, not this one")
    kept = session.read()
    if kept is None:
        raise session.not_signed_in(who)
    if receipt.get("origin") != kept["origin"]:
        raise SystemExit(f"{who}: {flag} {image} was made at {receipt.get('origin')}, and this sign-in is at "
                         f"{kept['origin']}; a job of one is not known to the other")
    return receipt


# ---- a picture on the cloud's chroma background ----


def key_background(data: bytes, key: str, *, label: str, then: str) -> bytes:
    """`data`, a picture the cloud drew on the `key` chroma background, as a PNG with that background taken out by
    the engine's matte (`gen.chroma.key_transparent`). Refused (`label: ...; then`) where it is no picture, where
    its background is not the `key` the engine would key (`frames.cutout.key_recognised`: a matte run on another
    ground takes the figure with it), and where the matte refuses it."""
    try:
        with Image.open(io.BytesIO(data)) as source:
            rgba = source.convert("RGBA")
    except (OSError, ValueError, UnidentifiedImageError) as exc:
        raise SystemExit(f"{label} is not a picture; {then}") from exc
    recognised, measured = cutout.key_recognised(rgba, key)
    if not recognised:
        ground = "#" + "".join(f"{value:02X}" for value in measured) if measured else "another colour"
        raise SystemExit(f"{label} is not on the {key} chroma background the cloud named (its background is "
                         f"{ground}), so it is not keyed here; {then}")
    with tempfile.TemporaryDirectory(prefix="sprite-gen-cloud-key-") as folder:
        raw, keyed = Path(folder) / "delivered.png", Path(folder) / "keyed.png"
        raw.write_bytes(data)
        try:
            chroma.key_transparent(raw, keyed, key=key)
        except SystemExit as refused:
            raise SystemExit(f"{label}: its {key} background could not be keyed here ({refused.code}); {then}") from refused
        return keyed.read_bytes()


# ---- the run ----


def _checked(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Refuse, with nothing sent, a flag the cloud has nothing to act on and a still it does not draw."""
    local = given(args, parser, LOCAL_ONLY)
    if local:
        raise SystemExit(f"gen: {', '.join(local)} steer{'s' if len(local) == 1 else ''} the local pipeline and "
                         f"the cloud draws on its own (docs/cloud.md); drop {'it' if len(local) == 1 else 'them'} "
                         f"or generate on a local provider")
    pieces = given(args, parser, NO_FIELD)
    if pieces:
        raise SystemExit(f"gen: the cloud's still request has no field for {', '.join(pieces)}: it takes the view "
                         "alone (--direction) and writes that view's sentence itself, so a second one in the prompt "
                         "would contradict it (docs/cloud.md); drop "
                         f"{'it' if len(pieces) == 1 else 'them'} or generate on a local provider")
    if args.aspect_ratio is not None and args.aspect_ratio != ASPECT_RATIO:
        raise SystemExit(f"gen: --aspect-ratio {args.aspect_ratio}: the cloud draws square stills alone "
                         f"({ASPECT_RATIO})")
    if args.quality is not None and args.quality not in QUALITIES:
        raise SystemExit(f"gen: --quality {args.quality}: the cloud draws at {', '.join(QUALITIES)}")


def run(args: argparse.Namespace, prompt: str, parser: argparse.ArgumentParser) -> int:
    """`gen --provider cloud`: everything checked with nothing sent, then the gate, the price, the buy, the wait
    and the published picture."""
    _checked(args, parser)
    text = names.prompt(prompt, who=WHO, flag="--prompt-file" if args.prompt_file else "--prompt")
    character = names.slug(args.character, who=WHO) if args.character else None
    key = names.key(args.idempotency_key, who=WHO) if args.idempotency_key else names.new_key()
    if len(args.ref) > 1:
        raise SystemExit("gen: the cloud takes one --ref, a still it made")
    out = Path(args.out).expanduser().resolve()
    ref = read_receipt(args.ref[0], who=WHO, flag="--ref") if args.ref else None
    spend.gate(WHO, yes=args.yes, dry_run=args.dry_run)

    origin = session.signed_in(WHO)["origin"]
    asked = {name: value for name, value in (("quality", args.quality), ("aspect_ratio", args.aspect_ratio),
                                             ("direction", args.direction),
                                             ("chroma_key", args.chroma_key if gen.chroma_key_named(args.chroma_key)
                                              else None))
             if value is not None}
    priced = spend.quote(WHO, [{"kind": "still", **({"quality": args.quality} if args.quality else {}), "count": 1}])
    what = "one cloud still"
    if args.dry_run:
        return spend.dry_run_report(priced, what, as_json=True)
    spend.confirm(WHO, priced, what, yes=args.yes)

    started = time.monotonic()
    body = {**({"character_slug": character} if character else {}), "prompt": text, **asked,
            "transparent": bool(args.transparent), **({"ref_base_id": ref["job_id"]} if ref else {})}
    made = client.call("POST", STILLS_PATH, body, who=WHO, idempotency_key=key)
    job_id = made.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise SystemExit(f"gen: the cloud's answer names no job (Idempotency-Key {key}); nothing was published")
    try:
        job = client.wait_job(job_id, who=WHO, timeout=WAIT_SECONDS)
    except client.JobUnfinished as unfinished:
        raise SystemExit(f"{unfinished}. Nothing was published; run the same command with --idempotency-key {key} "
                         "to fetch it once it is done, which buys nothing again") from unfinished
    address = job.get("result_preview_url")
    if not isinstance(address, str) or not address:
        raise SystemExit(f"gen: job {job_id} is done and names no picture (result_preview_url); nothing was published")
    data = client.fetch(address, who=WHO, what=f"job {job_id}'s picture")
    key_named = job.get("chroma_key") or made.get("chroma_key")

    alpha, keyed = None, False
    if args.transparent:
        data, alpha, keyed = _transparent(data, job_id, key_named)
    publish_png(data, out, label=f"gen: job {job_id}")
    receipt = write_receipt(out, origin=origin, job_id=job_id, character_id=made.get("character_id"),
                            character=character, chroma_key=key_named, keyed=keyed)
    payload: dict[str, Any] = {
        "kind": KIND_REPORT, "provider": PROVIDER_CLOUD, "origin": origin, "prompt": text, "out": str(out),
        "bytes": out.stat().st_size, "transparent": bool(args.transparent), "chroma_key": key_named, "keyed": keyed,
        "alpha": alpha, "character": character, "character_id": made.get("character_id"), "job_id": job_id,
        "charged_credits": made.get("charged_credits"), "quote": priced, "idempotency_key": key,
        "board_url": job.get("board_url") or made.get("board_url"), "receipt": str(receipt),
        "elapsed_seconds": round(time.monotonic() - started, 3)}
    if args.report:
        report = Path(args.report).expanduser().resolve()
        atomic_write_text(report, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        payload["report"] = str(report)
    client.say(payload, [], as_json=True)
    return 0


def _alpha(data: bytes, job_id: str) -> dict[str, Any]:
    """The engine's one judgment of a picture's alpha band (`chroma.alpha_verdict`); a picture with no alpha band
    has no transparent pixel."""
    try:
        with Image.open(io.BytesIO(data)) as source:
            band = source.getchannel("A") if "A" in source.getbands() else None
            return (chroma.alpha_verdict(band) if band is not None
                    else {"verdict": chroma.RAW_ALPHA_NONE, "alpha_zero_pct": 0.0, "border_alpha_zero_pct": 0.0})
    except (OSError, ValueError, UnidentifiedImageError) as exc:
        raise SystemExit(f"gen: job {job_id}'s picture is not an image; nothing was published") from exc


def _transparent(data: bytes, job_id: str, key: Any) -> tuple[bytes, dict[str, Any], bool]:
    """The picture asked for as transparent: the bytes to publish, their alpha verdict, and whether its chroma
    background was keyed here. A picture that has its alpha already is not keyed again (the matte would read the
    colour left under its clear pixels as the ground and take the figure's edges with it); one with no transparent
    pixel is keyed on the `key` the cloud named. An opaque picture is not published as a transparent one, and one
    whose transparent part is small or off the border is published and said."""
    verdict, keyed = _alpha(data, job_id), False
    if verdict["verdict"] == chroma.RAW_ALPHA_NONE:
        if key not in chroma.KEYS:
            raise SystemExit(f"gen: --transparent was asked for, job {job_id}'s picture has no transparent pixel and "
                             f"the cloud named no chroma key it was drawn on ({key!r}); nothing was published")
        data = key_background(data, key, label=f"gen: job {job_id}'s picture", then="nothing was published")
        verdict, keyed = _alpha(data, job_id), True
    if verdict["verdict"] == chroma.RAW_ALPHA_NONE:
        raise SystemExit(f"gen: --transparent was asked for and job {job_id}'s picture has no transparent pixel; "
                         "nothing was published (the job is in the cloud, see the board)")
    if verdict["verdict"] == chroma.RAW_ALPHA_AMBIGUOUS:
        print(f"gen: job {job_id}'s picture is transparent on {verdict['alpha_zero_pct']}% of its pixels and "
              f"{verdict['border_alpha_zero_pct']}% of its border: look at it before using it as a cut-out",
              file=sys.stderr)
    return data, verdict, keyed
