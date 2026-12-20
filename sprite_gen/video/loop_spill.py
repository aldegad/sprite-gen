"""`video-loop-spill`: the background-colour cast a video model laid over the subject, taken off a finished loop.

`video-frames --spill reference` takes the cast off as it keys a clip (docs/video-pipeline.md 3a). A loop already cut
from frames keyed with `small` or `full` still carries it, and cutting it again would cut it again: its cells, beat,
place and size are the loop's own and are not this verb's to change. So the same judgment is read on the loop's cells,
which are keyed pictures already (`frames.cast_keep`), and the same spill pass (`extract.trapped_spill`, the matte's
own last pass) runs on each cell, whose keyed-out pixels are its transparent ones. Only colours change: every alpha,
every transparent pixel and every cell's place on the strip are the loop's as they were, and the GIF and WebP play the
same cells in the same order for the same time.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
from pathlib import Path
from typing import Any

from PIL import Image

from sprite_gen._deps import np
from sprite_gen.frames.cutout import _EXTRACT_FRINGE_DELTA, GREEN, KEY_TARGETS, MAGENTA
from sprite_gen.frames.extract import SpillKeep, trapped_spill
from sprite_gen.spec.runio import atomic_write_text, refuse_overlap
from sprite_gen.util.console import utf8_streams
from sprite_gen.util.gif_utils import save_clean_gif
from sprite_gen.video import effect
from sprite_gen.video import evidence as evidence_mod
from sprite_gen.video import frames as frames_mod
from sprite_gen.video import loop as loop_mod
from sprite_gen.video.loop_vocab import CYCLE_LIFETIME

VERB = "video-loop-spill"
KIND = "sprite-gen-video-loop-spill"
# The strip sidecar's record of what this verb did (`<name>.strip.json`): the judgment, and the strip it recoloured.
SPILL_RECORD = "spill"


def recolour(cell: Image.Image, kind: str, keep: SpillKeep) -> Image.Image:
    """One keyed picture with the cast `keep` names taken off, as `video-frames --spill reference` takes it off as it
    keys (`full`'s pass, every tinted cluster whatever its size, the still's own key colours left alone); its alpha as
    it was."""
    data = np.array(cell.convert("RGBA"), dtype=np.uint8)
    target = KEY_TARGETS[kind]
    trapped_spill(data, data[..., 3] == 0, target, target, fringe_delta=_EXTRACT_FRINGE_DELTA,
                  spill_max_fraction=frames_mod.SPILL_FULL_FRACTION, spill_min_tint=frames_mod.SPILL_FULL_MIN_TINT,
                  spill_require_hue=True, spill_keep=keep)
    return Image.fromarray(data, "RGBA")


def recolour_cells(cells: list[Image.Image], reference: Path, key: str) -> tuple[list[Image.Image], dict[str, Any]]:
    """The cells with the cast taken off, and the judgment (`frames.cast_keep`) read on them against `reference`."""
    decision, keep = frames_mod.cast_keep(reference, key, cells)
    if keep is None:
        return list(cells), decision
    return [recolour(cell, decision["key"], keep) for cell in cells], decision


def _played(path: Path) -> tuple[list[bytes], list[int], int | None]:
    """An animation's frames (RGBA bytes), each one's duration, and its loop count (None where it names none)."""
    frames, durations = [], []
    with Image.open(path) as im:
        loop = im.info.get("loop")
        for k in range(getattr(im, "n_frames", 1)):
            im.seek(k)
            frames.append(im.convert("RGBA").tobytes())
            durations.append(int(im.info.get("duration") or 0))
    return frames, durations, loop


def _shown(webp: Path, cells: list[Image.Image]) -> tuple[list[int], int, int | None, int | None]:
    """Which cell each shown frame of the loop's WebP is, as `video-loop` wrote it (its cells as they are, lossless and
    exact; a run of one cell shown twice is one frame of twice the delay), its delay, and the WebP's and the GIF's
    loop counts as `video-loop` gives them (0, or played once: 1 and none). `video-loop` gives every frame a whole
    number of its delay, so the delay is the greatest common divisor of the frames' durations: a loop whose every
    cell is held two times or more shows no frame of the delay alone, and each cell keeps its time."""
    frames, durations, loop = _played(webp)
    by_bytes = {cell.tobytes(): k for k, cell in reversed(list(enumerate(cells)))}
    delay = math.gcd(*(d for d in durations if d > 0))
    if delay <= 0:
        raise SystemExit(f"{VERB}: {webp.name} names no frame delay")
    order: list[int] = []
    for k, (frame, duration) in enumerate(zip(frames, durations)):
        if frame not in by_bytes:
            raise SystemExit(f"{VERB}: frame {k} of {webp.name} is none of the strip's cells; this verb recolours a loop "
                             "as video-loop wrote it")
        order += [by_bytes[frame]] * max(1, duration // delay)
    once = loop == 1
    return order, delay, 1 if once else 0, None if once else 0


def run_loop_spill(loop_dir: Path, name: str, out_dir: Path, *, reference: Path, key: str,
                   report_path: Path | None = None) -> dict[str, Any]:
    """The loop `video-loop` wrote under `loop_dir` as `name` with the cast taken off, written under `out_dir` by the
    same names: the strip, its sidecar (its cell record bound to the new strip, and what this verb did under `spill`),
    the GIF and the WebP. Refused when the loop's WebP is not its cells as `video-loop` wrote them."""
    if key not in (MAGENTA, GREEN):
        raise SystemExit(f"{VERB}: --key is {MAGENTA} or {GREEN}, the keys with a spill pass")
    files = {suffix: loop_dir / f"{name}{suffix}" for suffix in (".strip.png", ".strip.json", ".gif", ".webp")}
    missing = [str(p) for p in files.values() if not p.is_file()]
    if missing:
        raise SystemExit(f"{VERB}: no loop to recolour: {', '.join(missing)} not found")
    outputs = {f"out{suffix}": out_dir / f"{name}{suffix}" for suffix in files}
    if report_path is not None:
        outputs["report"] = Path(report_path)
    refuse_overlap({"--reference": reference, **{f"--loop-dir {s}": p for s, p in files.items()}}, outputs, verb=VERB)

    if not Path(reference).is_file():
        raise SystemExit(f"{VERB}: no still to read the cast against: {reference} not found")
    try:
        with Image.open(reference) as still:
            still.verify()
    except (OSError, SyntaxError) as err:  # Pillow's verify() says a broken PNG chunk with SyntaxError
        raise SystemExit(f"{VERB}: the still {reference} is not a picture: {err}") from err
    strip_bytes = files[".strip.png"].read_bytes()
    try:
        meta = json.loads(files[".strip.json"].read_text(encoding="utf-8"))
        w, h, n = int(meta[loop_mod.Strip.W]), int(meta[loop_mod.Strip.H]), int(meta[loop_mod.Strip.FRAMES])
    except (ValueError, KeyError, TypeError) as err:
        raise SystemExit(f"{VERB}: {files['.strip.json'].name} is not a strip sidecar as video-loop writes it: {err!r}") from err
    try:
        with Image.open(files[".strip.png"]) as opened:
            strip = opened.convert("RGBA")
    except (OSError, SyntaxError) as err:
        raise SystemExit(f"{VERB}: {files['.strip.png'].name} is not a picture: {err}") from err
    cells = [strip.crop((k * w, 0, (k + 1) * w, h)) for k in range(n)]
    try:
        order, delay, webp_loop, gif_loop = _shown(files[".webp"], cells)
    except (OSError, SyntaxError) as err:
        raise SystemExit(f"{VERB}: {files['.webp'].name} is not a picture: {err}") from err
    new_cells, decision = recolour_cells(cells, reference, key)

    changed = int(sum(int(np.any(np.asarray(a) != np.asarray(b), axis=-1).sum()) for a, b in zip(cells, new_cells)))
    out_dir.mkdir(parents=True, exist_ok=True)
    if changed == 0:
        # Nothing to take off: the loop is published as it was, byte for byte (strip, sidecar, GIF and WebP), not
        # encoded again, so a cast-off that changed nothing is no change at all.
        for suffix, source in files.items():
            shutil.copyfile(source, outputs[f"out{suffix}"])
        new_bytes = strip_bytes
    else:
        new_strip = strip.copy()
        for k, cell in enumerate(new_cells):
            new_strip.paste(cell, (k * w, 0))
        new_strip.save(outputs["out.strip.png"])
        new_bytes = outputs["out.strip.png"].read_bytes()
        record = meta.get(loop_mod.CELL_RECORD)
        if isinstance(record, dict):
            # The cells are where they were and the same frames: only their colours changed, so the record is the new strip's.
            meta[loop_mod.CELL_RECORD] = {**record, "strip_sha256": evidence_mod.digest(new_bytes)}
        meta[SPILL_RECORD] = {"verb": VERB, **{k: v for k, v in decision.items() if k != "reference"},
                              "from_strip_sha256": evidence_mod.digest(strip_bytes)}
        atomic_write_text(outputs["out.strip.json"], json.dumps(meta, indent=2) + "\n")

        pick = [new_cells[k] for k in order]
        on_black = meta.get(loop_mod.Strip.KIND) == CYCLE_LIFETIME
        gif_pick = [effect.on_black(im) for im in pick] if on_black else pick
        save_clean_gif(gif_pick, outputs["out.gif"], duration_ms=delay, loop=gif_loop, alpha_threshold=128, opaque=on_black)
        loop_mod.write_webp(pick, outputs["out.webp"], delay_ms=delay, loop=webp_loop)
        played_once = webp_loop == 1
        loop_mod.verify_animation(outputs["out.gif"], expect_frames=loop_mod.shown_runs(gif_pick), check_stale=False,
                                  **({"expected_loop": None} if played_once else {}),
                                  **({"background": "#000000"} if on_black else {}))
        loop_mod.verify_animation(outputs["out.webp"], expect_frames=loop_mod.shown_runs(pick), check_stale=True,
                                  **({"expected_loop": 1} if played_once else {}))

    report = {"kind": KIND, "status": "passed", "loop_dir": str(loop_dir), "name": name, "out_dir": str(out_dir),
              "reference": str(reference), "spill": decision, "cells": n, "changed_px": changed,
              "strip_sha256": {"before": evidence_mod.digest(strip_bytes), "after": evidence_mod.digest(new_bytes)},
              "files": {suffix.lstrip("."): str(path) for suffix, path in outputs.items() if suffix != "report"}}
    if report_path is not None:
        atomic_write_text(Path(report_path), json.dumps(report, indent=2) + "\n")
    return report


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--loop-dir", required=True, type=Path, help="where video-loop wrote the loop (<name>.strip.png, .strip.json, .gif, .webp)")
    parser.add_argument("--name", required=True, help="the loop's name, as video-loop was given it")
    parser.add_argument("--out-dir", required=True, type=Path, help="where the recoloured loop is written, by the same names")
    parser.add_argument("--reference", required=True, type=Path, help="the still the clip was made from")
    parser.add_argument("--key", required=True, choices=(MAGENTA, GREEN), help="the key the clip was filmed on")
    parser.add_argument("--report", type=Path, help="write the report here")


def run(**kwargs: object) -> int:
    report = run_loop_spill(Path(str(kwargs["loop_dir"])), str(kwargs["name"]), Path(str(kwargs["out_dir"])),
                            reference=Path(str(kwargs["reference"])), key=str(kwargs["key"]),
                            report_path=kwargs.get("report"))  # type: ignore[arg-type]
    print(json.dumps({k: report[k] for k in ("status", "spill", "cells", "changed_px", "strip_sha256", "files")},
                     ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    utf8_streams()
    parser = argparse.ArgumentParser(prog=f"sprite-gen {VERB}")
    add_arguments(parser)
    return run(**vars(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
