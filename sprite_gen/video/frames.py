# SPDX-License-Identifier: Apache-2.0
"""`sprite-gen video-frames` — turn a generated clip into keyed RGBA frames.

ffmpeg extracts every frame (the clip's own fps is recorded, not assumed), then
each frame goes through the same `cutout` engine imported stills use (chroma
green/magenta -> the extract matte; `auto` reads the corners). The report carries
per-frame alpha coverage and an **edge-contact check**: a frame whose subject
touches the top/left/right edge means the model framed too tight (a jump whose
hair left the frame, 2026-09-08) and the run fails loud — the fix is a taller or
wider canvas (`video-canvas`), not a quiet crop.

An opaque edge pixel is not always the subject. When the model painted the key
a little off and part of that background survives the matte, the edge band is
"touched" by leftover *background* (2026-09-11: a (8, 162, 24) green read as
"framed too tight"). The check therefore classifies every contact pixel by its
raw colour — the declared key's hue signature (`extract.is_border_key_candidate`,
the border rule: an edge pixel is border evidence) in a piece of the keyed frame that
holds nothing else is **residual background**; anything else is the **subject**, a
key-tinted pixel joined to the subject included (its antialiased rim, the key blended
into it, reaches the band first) — and the two fail
with different messages: residual points at `video-canvas` normalization of the
base still, subject contact at a taller/wider canvas.

A drawing can be cut by its own frame: a bust whose sleeve runs off the left and whose hair runs
off the top touches those edges in every frame, and no canvas gives it room there. The check
reads that on the clip's first frame (`edge_border`): a side whose outermost row or column the
subject covers for at least `BORDER_MIN_FRACTION` of its length is the drawing's own **border**,
and contact there is accepted in every frame. Contact on any other side is still the subject
framed too tight (a hand that leaves the right). Leftover key is still refused, save the body's
rim the matte cut loose: a key-only piece under `SPECK_MIN_PX` lying wholly within `RIM_REACH`
px of the frame's body, on a border side the frame's subject reaches. A first frame that
crosses no side is judged and worded as before, and the numbers a refusal gives are the pixels
the border does not take.

`--allow-subject-edge-contact` accepts the second and keeps the first: a clip made
from a `video-canvas --fit tight` frame is clipped on purpose, but a frame where only
leftover key background reaches the edge is still a keying defect. A frame where the
subject touches the edge carries key-tinted fringe pixels beside it and is accepted with
them. The contacts stay in the report.

The keyed frames are handed over as `keyed/` only by a run that passed. A refused run keeps
them as `keyed.refused/` (no `keyed/`, not even an earlier run's), and its report, written
either way, says `status`.

A **speck** is not the subject either: a fleck the model drew drifting across the background,
well away from the body, that survived the matte. Every keyed frame has its specks erased
(`drop_specks`) before the edge check reads it, so a few pale pixels drifting through the edge
band far from the body are erased rather than read as the subject framed too tight. A speck is
small — under `SPECK_MIN_FRACTION` of the frame's largest component, the body — and far: more
than `SPECK_APART` of the body's height from it. Its pixels are every opaque one (what the edge
check reads), corners joining them. Near the body, small detached pieces are the subject's own
and stay: the outline's loose pixels one transparent pixel off, a shadow drawn under a shoe, a
shoe's part the matte cut loose. How many each frame lost is in its report row (`specks`).

A **plate** painted into the canvas (`video-canvas --prop-plate`, a low wall for the subject to clear) is taken out of
every keyed frame of a run that passed: `--prop-plate` names that canvas's report, whose box is where the plate is
searched for in the first frame (`prop_plate.read`). It is found in each frame as decoded, where the camera carried it
or the subject turned it (`prop_plate.find`), its place is left out of what the edge pass learns the subject's palette
from (`prop_plate.not_subject`), and the erase runs on the frames before they are handed over (`prop_plate.erase`; the
report's `prop_plate`, a row a frame). A refused run's frames keep it.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from sprite_gen._deps import np
from sprite_gen.frames.cutout import GREEN, KEY_AUTO, KEY_WHITE, MAGENTA, cutout
from sprite_gen.frames.decontam import palette_from_stats
from sprite_gen.frames.extract import _border_key_candidate_field, _key_channel_split, _painted_key_leans
from sprite_gen.frames.extract import _SPILL_FULL_MIN_TINT, DEFAULT_UNMIX_REACH, SpillKeep
from sprite_gen.frames.extract import BORDER_MIN_FRACTION, FRAME_SIDES, own_border
from sprite_gen.spec.runio import atomic_write_text, new_stage, refuse_overlap
from sprite_gen.util.console import utf8_streams
from sprite_gen.video import prop_plate as plate_mod

EDGE_ROWS = 4  # rows/cols inspected at each edge
# Spill (key colour the video model painted INTO the subject — a reflection on
# metal, a tint on skin near the edge). The chroma engine treats a large key-tinted
# cluster as the subject's own key-coloured material and leaves it alone; a video
# model paints reflections that are exactly that large. The still the clip was made
# from is the evidence: if the still carries (almost) no key-coloured material, every
# key tint in the clip was painted by the model and is spill.
# `reference` is chosen, never judged (2026-12-18): a cast a video model laid over the whole subject (a white
# shirt and grey trousers come back pink) can not be told from the subject's own pale key-ward colour (a pastel
# dress, a pink cloak the still did not show, a coloured light) by pixels alone, so `auto` never picks it; an
# agent or a person that sees a cast on the result asks for it (docs/video-pipeline.md 3a). It is `full` that
# takes off no more than the cast's tint (`SpillKeep.amount`), and leaves the still's own key colours that are
# stronger than the cast (`SpillKeep.colours`). The cast's tint is a shift: the median key tint of the clip's
# pale surfaces less the still's (`_pale_tints`), read on SPILL_CLIP_SAMPLES frames spread over the clip.
SPILL_MODES = ("auto", "small", "full", "reference")
KEYS_READ = (GREEN, MAGENTA, KEY_WHITE, "brightness")  # what a clip's frames are keyed on, where `video-chain` compares them (brightness: no key, `--alpha-mode brightness`)
SPILL_FULL_FRACTION = 1.0  # every tinted cluster is spill, whatever its size
SPILL_FULL_MIN_TINT = _SPILL_FULL_MIN_TINT  # ... and whatever its strength (see extract.py)
SPILL_REFERENCE_MAX = 0.005  # the still's own key material ≤ the engine's small-cluster share → full
SPILL_CLIP_SAMPLES = 8
SPILL_CAST_MAX_FRACTION = 0.35  # a pale surface: key tint at most this share of the key's own
# `reference` keeps the still's key colours at least SPILL_KEEP_OVER_CAST times the cast's tint, in every shade
# SPILL_KEEP_SHADES of them (a clip lights a colour a little darker or brighter than the still): a weaker or
# paler one can not be told from the cast laid over a plain surface, and goes with it.
SPILL_KEEP_OVER_CAST = 1.5
SPILL_KEEP_SHADES = tuple(round(0.8 + 0.05 * i, 2) for i in range(9))  # 0.8 .. 1.2
RESOLVED_SPILL = ("small", "full", "reference")  # what `key_frames` keys with (`auto` resolves to small or full)
# The reference is keyed on its subject window only (`extract.subject_window`). A canvas padded
# for motion room is mostly key, and the matte's memory grows with every pixel it keys, so keying
# the whole canvas made the judgment grow with the padding. One keyed ring around the window is
# enough for the window to give the whole still's counts (see `subject_window`). A window over the
# pixel budget is keyed on every n-th pixel each way instead, reported as `reference_stride`, so
# no still costs more than the budget to judge.
SPILL_REFERENCE_MARGIN = 1
SPILL_REFERENCE_MAX_PIXELS = 6_000_000
EDGE_MAX_PIXELS = 0  # any opaque pixel on the top/left/right edge band = contact
SIDES = FRAME_SIDES  # the top/left/right edge bands; the floor edge is expected contact
# The body's rim the matte cut loose: on a border side, a key-only piece is accepted when it lies wholly within
# RIM_REACH px of the frame's body (each way and diagonally) and holds fewer than SPECK_MIN_PX pixels — a few
# pixels of a thin outline the key was blended into, left at the edge between strands. Anything larger or farther
# is leftover background, refused as before.
RIM_REACH = 10
REFUSED_SUFFIX = ".refused"  # keyed/ of a refused run: keyed.refused/
# Specks (`drop_specks`). A component under SPECK_MIN_FRACTION of the frame's largest one, or under
# SPECK_MIN_PX, is small; more than SPECK_APART of the largest one's height from it, far. `video-loop`
# reads the size by the same two numbers when it erases the loose pieces of a cut (`drop_specks` with
# its own reading, see run_loop).
SPECK_MIN_FRACTION = 0.01
SPECK_MIN_PX = 8
SPECK_APART = 0.1
# Edge decontamination (`sprite_gen.frames.decontam`). A decoded frame's chroma is blurred by
# 4:2:0 while its luma is not, so frames use the video fit. One palette serves the whole clip,
# learned on the first frame, so the colours an edge may take cannot change between frames, and
# one history carries each frame's calls to the next (the pass's *Hold*, *Blend* and *Settle*), so
# the codec's noise does not flip an edge pixel between colours from one frame to the next, and a
# call that does change is shown a step a frame.
# `auto` is the default: a thin strand on a chroma key comes out of the codec mixed with the key
# (olive on green), and the pass gives it the subject's colour back. Where it cannot run (a white
# key, a subject with no interior) the frames keep the matte's bytes and the report says why;
# brightness alpha has no key, so `auto` is off there.
from sprite_gen.frames.extract import AUTO, DECONTAM_MODES, OFF, PALETTE  # noqa: E402 — the one declaration, under the name video-set reads
DECONTAM_DEFAULT = AUTO
DECONTAM_FIT = "video"
DECONTAM_STAT_KEYS = ("changed_px", "refit_px", "tint_px", "recovered_px", "unexplained_px", "restored_px", "key_hue_capped_px",
                      "key_part_kept_px", "behind_kept_px", "held_px", "settled_px", "blending_px")
BRIGHTNESS_NO_KEY = "brightness alpha has no key colour to remove"
REPORT_KIND = "sprite-gen-video-frames-report"


def _require(binary: str) -> str:
    path = shutil.which(binary)
    if not path:
        raise SystemExit(f"video-frames: `{binary}` not found on PATH — install ffmpeg (brew install ffmpeg)")
    return path


def probe(clip: Path) -> dict[str, Any]:
    """The clip's moving picture and what else it carries.

    A clip can hold more than the picture: an audio track (a clip from a video MCP such as
    ZCRE always has one, and so does `sprite-gen video` unless `--no-audio`) and a cover image,
    a one-frame mjpeg stream marked `attached_pic`. The frames come from the first video stream
    that is not a cover (`stream_index`); the audio is counted and never extracted."""
    ffprobe = _require("ffprobe")
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "stream=index,codec_type,codec_name,pix_fmt,width,height,r_frame_rate,nb_frames",
         "-show_entries", "stream_disposition=attached_pic", "-show_entries", "format=duration", "-of", "json", str(clip)],
        # ffprobe writes UTF-8 (paths too, on Windows); the fields read are numbers and ASCII names and the error is
        # only quoted, so a byte that is not UTF-8 is replaced
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        raise SystemExit(f"video-frames: ffprobe failed on {clip}: {proc.stderr.strip()[:300]}")
    data = json.loads(proc.stdout)
    streams = data.get("streams") or []
    pictures = [s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    if not pictures:
        raise SystemExit(f"video-frames: {clip} has no video stream (only {', '.join(sorted({str(s.get('codec_type')) for s in streams})) or 'nothing'})")
    stream = pictures[0]
    num, den = (stream.get("r_frame_rate") or "24/1").split("/")
    fps = float(num) / float(den or 1)
    return {"width": stream.get("width"), "height": stream.get("height"), "fps": fps,
            "nb_frames": int(stream["nb_frames"]) if str(stream.get("nb_frames", "")).isdigit() else None,
            "duration": float(data.get("format", {}).get("duration") or 0),
            "stream_index": stream.get("index"), "codec": stream.get("codec_name"), "pix_fmt": stream.get("pix_fmt"),
            "audio_streams": sum(1 for s in streams if s.get("codec_type") == "audio"),
            "cover_streams": sum(1 for s in streams if s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic"))}


def extract(clip: Path, raw_dir: Path, stream_index: int | None = None) -> list[Path]:
    """Every frame of the clip's picture as PNG; `stream_index` names that stream (`probe`)."""
    ffmpeg = _require("ffmpeg")
    raw_dir.mkdir(parents=True, exist_ok=True)
    for old in raw_dir.glob("frame-*.png"):
        old.unlink()
    pick = ["-map", f"0:{stream_index}"] if stream_index is not None else []
    # ffmpeg writes UTF-8; its error is only quoted, so a byte that is not UTF-8 is replaced
    proc = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(clip), *pick, str(raw_dir / "frame-%04d.png")],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise SystemExit(f"video-frames: ffmpeg failed on {clip}: {proc.stderr.strip()[:300]}")
    files = sorted(raw_dir.glob("frame-*.png"))
    if not files:
        raise SystemExit(f"video-frames: ffmpeg wrote no frames for {clip}")
    return files


def _components(solid: np.ndarray, *, diagonal: bool = False) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """The components of a boolean picture, as runs of each row: (row, first column, column past the
    last, component of the run, pixels per component). A run touches a run of the row above when their
    columns overlap (4-connected), or with `diagonal` also when they meet at a corner (8-connected)."""
    reach = 1 if diagonal else 0
    rows, width = solid.shape
    edges = np.diff(np.pad(solid.astype(np.int8), ((0, 0), (1, 1))), axis=1)
    ys, starts = np.nonzero(edges == 1)
    stops = np.nonzero(edges == -1)[1]
    parent = list(range(len(ys)))

    def root(k: int) -> int:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    bounds = np.searchsorted(ys, np.arange(rows + 1))
    for y in range(1, rows):
        a, a_end = int(bounds[y - 1]), int(bounds[y])
        b, b_end = a_end, int(bounds[y + 1])
        while a < a_end and b < b_end:
            if starts[a] < stops[b] + reach and starts[b] < stops[a] + reach:
                ra, rb = root(a), root(b)
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
            if stops[a] < stops[b]:
                a += 1
            else:
                b += 1
    labels = np.array([root(k) for k in range(len(ys))], dtype=np.int64)
    sizes = np.bincount(labels, weights=stops - starts, minlength=len(ys)).astype(np.int64)
    return ys, starts, stops, labels, sizes


def _near(mask: np.ndarray, reach: int) -> np.ndarray:
    """Every pixel within `reach` px of `mask`, each way and diagonally (a square of side 2 reach + 1)."""
    for axis in (0, 1):
        n = mask.shape[axis]
        total = np.cumsum(np.pad(mask.astype(np.int32), [(reach + 1, reach) if a == axis else (0, 0) for a in (0, 1)]), axis=axis)
        mask = (np.take(total, np.arange(2 * reach + 1, 2 * reach + 1 + n), axis=axis)
                - np.take(total, np.arange(n), axis=axis)) > 0
    return mask


def drop_specks(image: Image.Image, *, alpha_over: int = 0, diagonal: bool = True,
                apart: float = SPECK_APART) -> tuple[Image.Image, int]:
    """Erase the specks: (the image, components erased). A component is the pixels over `alpha_over`,
    joined side by side (and at corners with `diagonal`); a speck is one under SPECK_MIN_FRACTION of
    the largest, or under SPECK_MIN_PX, whose every pixel is more than `apart` of the largest one's
    height from it (0: wherever it is). An image with no speck comes back as it was given, the same
    object; otherwise a copy with the specks' pixels set to (0, 0, 0, 0)."""
    rgba = np.asarray(image.convert("RGBA"))
    ys, starts, stops, labels, sizes = _components(rgba[..., 3] > alpha_over, diagonal=diagonal)
    if not len(ys):
        return image, 0
    largest = int(sizes.argmax())
    small = sizes < max(SPECK_MIN_PX, int(sizes[largest]) * SPECK_MIN_FRACTION)
    small[np.setdiff1d(np.arange(len(sizes)), labels)] = False  # only the roots are components
    if small.any() and apart > 0:
        body = labels == largest
        reach = int(apart * (int(ys[body].max()) - int(ys[body].min()) + 1))
        near = np.zeros(rgba.shape[:2], dtype=bool)
        for y, x0, x1 in zip(ys[body], starts[body], stops[body]):
            near[y, x0:x1] = True
        near = _near(near, reach)
        for y, x0, x1, label in zip(ys, starts, stops, labels):
            if small[label] and near[y, x0:x1].any():
                small[label] = False
    if not small.any():
        return image, 0
    out = rgba.copy()
    for y, x0, x1 in zip(ys[small[labels]], starts[small[labels]], stops[small[labels]]):
        out[y, x0:x1] = 0
    return Image.fromarray(out, "RGBA"), int(small.sum())


def edge_contact(image: Image.Image) -> dict[str, int]:
    """Opaque pixels in the top/left/right edge bands (the floor edge is expected contact)."""
    alpha = image.convert("RGBA").getchannel("A")
    w, h = alpha.size
    px = alpha.load()
    top = sum(1 for y in range(min(EDGE_ROWS, h)) for x in range(w) if px[x, y] > 0)
    left = sum(1 for x in range(min(EDGE_ROWS, w)) for y in range(h) if px[x, y] > 0)
    right = sum(1 for x in range(max(0, w - EDGE_ROWS), w) for y in range(h) if px[x, y] > 0)
    return {"top": top, "left": left, "right": right}


def _bands(h: int, w: int) -> dict[str, np.ndarray]:
    """The top/left/right edge bands, EDGE_ROWS deep; a corner pixel is in two."""
    bands = {side: np.zeros((h, w), dtype=bool) for side in SIDES}
    bands["top"][:EDGE_ROWS, :] = True
    bands["left"][:, :EDGE_ROWS] = True
    bands["right"][:, max(0, w - EDGE_ROWS):] = True
    return bands


def _edge_pixels(raw: Image.Image, keyed: Image.Image, chroma_key: tuple[int, int, int] | None,
                 painted_key: tuple[int, int, int] | None = None) -> dict[str, np.ndarray]:
    """`classify_edge_contact`'s pixels: the edge bands (`bands`), the opaque pixels in them (`contact`), the
    `residual` among those and the `rim` among the residual."""
    alpha = np.asarray(keyed.convert("RGBA"))[..., 3]
    h, w = alpha.shape
    bands = _bands(h, w)
    opaque = alpha > 0
    contact = (bands["top"] | bands["left"] | bands["right"]) & opaque
    none = np.zeros((h, w), dtype=bool)
    out = {"bands": bands, "contact": contact, "residual": none, "rim": none}
    keyed_channels, unkeyed_channels = _key_channel_split(chroma_key) if chroma_key is not None else ([], [])
    if not contact.any() or not keyed_channels:
        return out
    lean = painted_key is not None and _painted_key_leans(painted_key, keyed_channels, unkeyed_channels)
    keyish = _border_key_candidate_field(np.asarray(raw.convert("RGB"), dtype=np.int32), keyed_channels, unkeyed_channels,
                                         lean=lean)
    suspect = contact & keyish
    if not suspect.any():
        return out
    ys, starts, stops, labels, sizes = _components(opaque, diagonal=True)
    piece = np.zeros((h, w), dtype=np.int64)
    for y, x0, x1, label in zip(ys, starts, stops, labels):
        piece[y, x0:x1] = label
    owned = np.zeros(len(ys), dtype=bool)  # pieces holding a pixel off the key's signature
    owned[piece[opaque & ~keyish]] = True
    residual = suspect & ~owned[piece]
    out["residual"] = residual
    if residual.any() and owned.any():
        body = opaque & (piece == int(np.where(owned, sizes, -1).argmax()))
        apart = np.zeros(len(ys), dtype=bool)  # pieces with a pixel farther than RIM_REACH from the body
        apart[piece[opaque & ~_near(body, RIM_REACH)]] = True
        out["rim"] = residual & ~apart[piece] & (sizes[piece] < SPECK_MIN_PX)
    return out


def classify_edge_contact(raw: Image.Image, keyed: Image.Image, chroma_key: tuple[int, int, int] | None,
                          painted_key: tuple[int, int, int] | None = None) -> dict[str, int]:
    """Split the opaque edge-band pixels into `subject` and `residual` (leftover key background),
    and count the `rim` among the residual.

    A contact pixel whose *raw* colour carries the declared key's hue signature
    (`is_border_key_candidate`; the leaning greens only when `painted_key`, the background the
    frame was keyed from, leans itself: `extract._painted_key_leans`) is either background the
    matte failed to erase or the subject's own rim: a body reaching the band brings its
    antialiased edge, the key blended into it, there first. It is residual only when the opaque piece of the keyed frame it belongs to — its opaque
    pixels, corners joining them, the pieces `drop_specks` reads — holds no pixel off the key's
    signature: background on its own. Joined to one, it is the subject's. Without a chroma key
    (matte route) every contact is the subject.

    `rim` is the residual in a piece of fewer than SPECK_MIN_PX pixels lying wholly within
    RIM_REACH px of the frame's body — the largest piece holding a pixel off the key's signature,
    as `drop_specks` reads the largest piece as the body: what the border takes of the residual
    (`key_frames`), whatever side it is on.
    """
    pixels = _edge_pixels(raw, keyed, chroma_key, painted_key)
    residual = int(pixels["residual"].sum())
    return {"subject": int(pixels["contact"].sum()) - residual, "residual": residual, "rim": int(pixels["rim"].sum())}


def _border(pixels: dict[str, np.ndarray] | None, frame: str) -> dict[str, Any]:
    """The drawing's own border (`extract.own_border`), read on the first frame's edge pixels that are the subject
    (`_edge_pixels`; None: it touches no edge): `edge_border` in the report."""
    sides, outer = [], {side: 0 for side in SIDES}
    if pixels is not None:
        sides, outer = own_border(pixels["contact"] & ~pixels["residual"])
    return {"frame": frame, "sides": sides, "outer_px": outer, "min_fraction": BORDER_MIN_FRACTION,
            "rim_reach": RIM_REACH, "rim_under_px": SPECK_MIN_PX}


def _taken(pixels: dict[str, np.ndarray], sides: list[str]) -> np.ndarray:
    """The edge pixels the border takes: the subject on a border side, and the rim on a border side the frame's
    subject reaches. A corner pixel is taken only when both its sides take it."""
    bands, subject = pixels["bands"], pixels["contact"] & ~pixels["residual"]
    subject_taken, rim_taken = subject.copy(), pixels["rim"].copy()
    for side in SIDES:
        if side not in sides:
            subject_taken &= ~bands[side]
        if side not in sides or not (subject & bands[side]).any():
            rim_taken &= ~bands[side]
    return subject_taken | rim_taken


def _reference_window(reference: Path, key: str) -> tuple[str, Image.Image | None, tuple[int, int, int] | None, dict[str, Any]]:
    """What `decide_spill` keys: (key kind, subject window or None, painted key, report fields).

    The painted key is read on the whole still, whose borders the window no longer has. The
    still is kept in the mode it was decoded in and read a band of rows at a time; only the
    window is converted to RGBA, and the full-size image is released before it is keyed.
    """
    from sprite_gen.frames.cutout import KEY_TARGETS, _EXTRACT_KEY_THRESHOLD
    from sprite_gen.frames.extract import detect_background_key_rgb, subject_window

    image = Image.open(reference)
    image.load()
    kind = key_kind(image, key)
    if kind not in KEY_TARGETS:
        return kind, None, None, {}
    target = KEY_TARGETS[kind]
    painted = detect_background_key_rgb(image, target, _EXTRACT_KEY_THRESHOLD)
    box = subject_window(image, target, _EXTRACT_KEY_THRESHOLD, SPILL_REFERENCE_MARGIN, painted)
    facts: dict[str, Any] = {"reference_size": list(image.size), "reference_window": list(box) if box else None,
                             "reference_stride": 1}
    if box is None:  # every pixel is within the hard cut of the key: nothing of the still survives
        return kind, None, painted, facts
    window = image.crop(box).convert("RGBA")
    stride = math.ceil(math.sqrt(window.width * window.height / SPILL_REFERENCE_MAX_PIXELS))
    if stride > 1:
        window = Image.fromarray(np.ascontiguousarray(np.asarray(window)[::stride, ::stride]))
        facts["reference_stride"] = stride
    return kind, window, painted, facts


def key_kind(image: Image.Image, key: str) -> str:
    """The key a frame of a clip is keyed on: `key`, or what its corners read as where that is `auto`."""
    from sprite_gen.frames.cutout import _corner_average, _detect_key_kind

    return _detect_key_kind(_corner_average(image)) if key == KEY_AUTO else key


def decide_spill(reference: Path, key: str) -> dict[str, Any]:
    """`auto`: key the reference still with the same matte and measure its own
    key-coloured material. None worth the name → `full`; some → `small`.

    Only the still's subject window is keyed (`reference_window`); a window over
    `SPILL_REFERENCE_MAX_PIXELS` is keyed on every `reference_stride`-th pixel each way."""
    from sprite_gen.frames.cutout import KEY_TARGETS, extract_route
    from sprite_gen.frames.extract import key_material_pixels

    kind, window, painted, facts = _reference_window(reference, key)
    if kind not in KEY_TARGETS:
        return {"mode": "small", "reference": str(reference), "reason": f"key {kind!r} has no spill pass"}
    material = subject = 0
    if window is not None:
        keyed, _ = extract_route(window, kind, background_key=painted)
        # judged at the bar `full` would treat with, so a subject that owns a mild key tint
        # is not first called "no key material" and then scrubbed of it
        material, subject = key_material_pixels(keyed, KEY_TARGETS[kind], SPILL_FULL_MIN_TINT,
                                                require_hue=True, ignore_fringe=DEFAULT_UNMIX_REACH)
    share = material / subject if subject else 0.0
    mode = "full" if share <= SPILL_REFERENCE_MAX else "small"
    return {"mode": mode, "reference": str(reference), "key": kind, "key_material_px": material,
            "subject_px": subject, "key_material_share": round(share, 5), "share_max": SPILL_REFERENCE_MAX,
            "material_metric": "key-channel-excess", "reference_fringe_ignored_px": DEFAULT_UNMIX_REACH,
            "reference_fringe_policy": "dark-only", **facts}


def _subject(keyed: Image.Image, kind: str) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """A keyed picture read for `reference`: its RGB, key tint (never below 0), key material (at the bar `full` keys
    at, without the dark fringe) and inside (the subject past the matte's unmix band, where a pixel is the subject's
    own colour and not a blend with the key)."""
    from sprite_gen.frames.cutout import KEY_TARGETS
    from sprite_gen.frames.extract import _key_tint_field, edge_band, key_material_mask

    material, opaque = key_material_mask(keyed, KEY_TARGETS[kind], SPILL_FULL_MIN_TINT, require_hue=True,
                                         ignore_fringe=DEFAULT_UNMIX_REACH)
    rgb = np.asarray(keyed.convert("RGB")).astype(np.int32)
    tint = np.maximum(_key_tint_field(rgb, *_key_channel_split(KEY_TARGETS[kind])), 0)
    return rgb, tint, material, opaque & ~edge_band(opaque, DEFAULT_UNMIX_REACH)


def _pale_tints(keyed: Image.Image, kind: str, plain: np.ndarray) -> np.ndarray:
    """The key tints of a keyed picture's pale surfaces: pixels inside the subject (`_subject`) at most
    `SPILL_CAST_MAX_FRACTION` of the key's own tint, whose colour with that whole tint taken off as `full` takes it
    (`extract.despill_color`) is one of the still's plain colours (`plain`). On the still, its white, grey and pale
    surfaces with their own tint; on a clip with a cast, the same surfaces with the cast on them."""
    from sprite_gen.frames.cutout import KEY_TARGETS
    from sprite_gen.frames.extract import despill_color, in_material_colours, key_tint_score

    target = KEY_TARGETS[kind]
    key_tint = key_tint_score(target, target)
    rgb, tint, _, inner = _subject(keyed, kind)
    pale = inner & (tint <= SPILL_CAST_MAX_FRACTION * key_tint)
    if pale.any():
        colours, inverse = np.unique(rgb[pale], axis=0, return_inverse=True)
        groups = _key_channel_split(target)
        untinted = np.array([despill_color(tuple(int(v) for v in c), target, key_tint,
                                           max(key_tint_score(tuple(int(v) for v in c), target), 0.0),
                                           chroma_groups=groups)[1] for c in colours], dtype=np.int32)
        pale[pale] = in_material_colours(untinted, plain)[inverse.reshape(-1)]
    return tint[pale]


def reference_spill(reference: Path, key: str, clip_frames: list[Path]) -> tuple[dict[str, Any], SpillKeep | None]:
    """`--spill reference`, asked for: the report, and what the spill pass keeps (`extract.SpillKeep`).

    The cast's tint (`amount`) is the median key tint of the clip's pale surfaces (`_pale_tints`, on
    `SPILL_CLIP_SAMPLES` frames spread over the clip, first and last included; the median of their medians) less the
    median of the still's: a shift, so a pale key-ward colour the still owns (a pastel dress) is on both sides and is
    not read as cast. The still's key colours at least `SPILL_KEEP_OVER_CAST` times the cast are kept, in every shade
    `SPILL_KEEP_SHADES` of them (`SpillKeep.colours`); a weaker one can not be told from the cast and is not. A key
    without a spill pass keys `small`."""
    from sprite_gen.frames.cutout import KEY_TARGETS, extract_route

    kind, window, painted, facts = _reference_window(reference, key)
    if kind in KEY_TARGETS and window is None:
        raise SystemExit(f"video-frames: --spill reference finds no subject in {reference}")

    def keyed_frame(index: int) -> Image.Image:
        with Image.open(clip_frames[index]) as frame:
            return extract_route(frame.convert("RGBA"), kind, measure_unrecognised=False)[0]

    return _cast_keep(reference, kind, window, painted, facts, len(clip_frames), keyed_frame)


def cast_keep(reference: Path, key: str, keyed: list[Image.Image]) -> tuple[dict[str, Any], SpillKeep | None]:
    """`reference_spill` read on pictures keyed already, a finished loop's cells (`video-loop-spill`), in place of a
    clip's raw frames it keys first: the same cast, from the same pale surfaces, and the same colours of the still kept."""
    from sprite_gen.frames.cutout import KEY_TARGETS

    kind, window, painted, facts = _reference_window(reference, key)
    if kind in KEY_TARGETS and window is None:
        raise SystemExit(f"video-loop-spill: --reference finds no subject in {reference}")
    return _cast_keep(reference, kind, window, painted, facts, len(keyed), lambda index: keyed[index])


def _cast_keep(reference: Path, kind: str, window: Image.Image | None, painted: tuple[int, int, int] | None,
               facts: dict[str, Any], frames: int, keyed_frame: Callable[[int], Image.Image]) -> tuple[dict[str, Any], SpillKeep | None]:
    from sprite_gen.frames.cutout import KEY_TARGETS, extract_route
    from sprite_gen.frames.extract import material_colours

    if kind not in KEY_TARGETS:
        return {"mode": "small", "reference": str(reference), "reason": f"key {kind!r} has no spill pass"}, None
    still, _ = extract_route(window, kind, background_key=painted)
    rgb, tint, material, inner = _subject(still, kind)
    plain = material_colours(rgb[~material & inner])
    still_tints = _pale_tints(still, kind, plain)
    count = min(SPILL_CLIP_SAMPLES, frames)
    picks = sorted({round(i * (frames - 1) / max(1, count - 1)) for i in range(count)})
    frame_medians = []
    for index in picks:
        tints = _pale_tints(keyed_frame(index), kind, plain)
        frame_medians.append(float(np.median(tints)) if tints.size else 0.0)
    still_median = float(np.median(still_tints)) if still_tints.size else 0.0
    clip_median = float(np.median(frame_medians)) if frame_medians else 0.0
    amount = round(max(0.0, clip_median - still_median), 2)
    strong = rgb[material & inner & (tint >= SPILL_KEEP_OVER_CAST * amount)]
    owned = material_colours(np.concatenate([np.clip(np.rint(strong * shade), 0, 255) for shade in SPILL_KEEP_SHADES])
                             if strong.size else strong)
    decision = {"mode": "reference", "reason": "explicit", "reference": str(reference), "key": kind,
                "cast_tint": amount, "clip_pale_tint": round(clip_median, 2), "still_pale_tint": round(still_median, 2),
                "frame_pale_tints": [round(m, 2) for m in frame_medians], "frames_read": len(picks),
                "kept_bins": int(owned.sum()), **facts}
    return decision, SpillKeep(colours=owned, amount=amount)


class KeyingRefused(SystemExit):
    """A refused keying (`key_frames`): its message, and the report of the frames it keyed, for `run_frames` to
    write with `status: refused`."""

    def __init__(self, message: str, report: dict[str, Any]) -> None:
        super().__init__(message)
        self.report = report


def refused_dir(keyed_dir: Path) -> Path:
    """Where a refused run keeps the frames it keyed: `keyed.refused/` beside `keyed/`."""
    return keyed_dir.with_name(keyed_dir.name + REFUSED_SUFFIX)


def _withdraw(keyed_dir: Path) -> Path:
    """Take back what an earlier run handed over, and give this run an empty working folder of its own beside it
    (`runio.new_stage`: `.keyed.<pid>-<random>.work`, returned; a folder already there, an input's or another
    run's, is never touched): until this run passes, `keyed_dir` holds nothing."""
    shutil.rmtree(keyed_dir, ignore_errors=True)
    keyed_dir.parent.mkdir(parents=True, exist_ok=True)
    return new_stage(keyed_dir, ".work")


def _refuse_overlap(clip: Path, reference: Path | None, out_dir: Path, target: Path, report_given: bool,
                    receipt: Path | None, plate: Path | None = None) -> None:
    """A run never writes over, moves or deletes what it reads: `--clip`, `--reference` and `--prop-plate`, each with every link or
    folder its path looks up, against what it replaces in `--out-dir` (`raw/`'s frames, `keyed/`, `keyed.refused/`),
    its report and its source manifest (`runio.refuse_overlap`). Refused before anything is made."""
    out = out_dir.expanduser().resolve()
    outputs = {f"{n.name} in --out-dir": n for n in (out / "raw", out / "keyed", refused_dir(out / "keyed"))}
    outputs["--report" if report_given else f"{target.name} in --out-dir"] = target
    if receipt is not None:
        outputs["--source-manifest"] = Path(receipt).expanduser().resolve()
    refuse_overlap({"--clip": clip, "--reference": reference, "--prop-plate": plate}, outputs, verb="video-frames")


def key_frames(
    raw_files: list[Path],
    keyed_dir: Path,
    *,
    key: str = KEY_AUTO,
    check_edges: bool = True,
    spill: str = "small",
    allow_subject: bool = False,
    decontam: str = DECONTAM_DEFAULT,
    alpha_mode: str = "chroma",
    plate: dict[str, Any] | None = None,
    spill_keep: SpillKeep | None = None,
) -> dict[str, Any]:
    """Key `raw_files` into `keyed_dir` and read their edges; the report. The frames are keyed in a working folder
    beside it and handed over as `keyed_dir` when the run passes; a run that does not pass leaves them as
    `refused_dir(keyed_dir)` and no `keyed_dir`. A refusal raises `KeyingRefused`, carrying the report. A `plate`
    (`prop_plate.read`) is found in each frame (`prop_plate.find`), left out of the edge pass's palette, and erased from
    the frames of a run that passed before they are handed over."""
    from . import effect
    if alpha_mode not in effect.ALPHA_MODES:
        raise SystemExit(f"video-frames: unknown --alpha-mode {alpha_mode!r}")
    if alpha_mode == "brightness" and decontam == PALETTE:
        raise SystemExit("video-frames: brightness alpha does not use --decontam")
    if alpha_mode == "chroma" and spill not in RESOLVED_SPILL:
        raise SystemExit(f"video-frames: key_frames takes a resolved spill mode ({'|'.join(RESOLVED_SPILL)}), got {spill!r}")
    if alpha_mode == "chroma" and (spill == "reference") != (spill_keep is not None):
        raise SystemExit("video-frames: spill `reference` keys with what the still keeps (`spill_keep`), and only it")
    if decontam not in DECONTAM_MODES:
        raise SystemExit(f"video-frames: unknown --decontam {decontam!r}; expected one of {', '.join(DECONTAM_MODES)}")
    work = _withdraw(keyed_dir)
    try:
        found = plate_mod.find(raw_files, plate) if plate is not None else None
        not_subject = None
        if found is not None:
            with Image.open(raw_files[0]) as first:
                size = first.size  # one size for every frame of a clip

            def not_subject(k: int) -> np.ndarray | None:
                return plate_mod.not_subject(found[k], size)
        report = (effect.key_frames(raw_files, work) if alpha_mode == "brightness" else
                  _key_chroma(raw_files, work, key=key, check_edges=check_edges, spill=spill, allow_subject=allow_subject,
                              decontam=decontam, not_subject=not_subject, spill_keep=spill_keep))
        if found is not None:
            report["prop_plate"] = plate_mod.erase([work / f.name for f in raw_files], raw_files, found, plate)
    except BaseException:
        shutil.rmtree(refused_dir(keyed_dir), ignore_errors=True)
        work.rename(refused_dir(keyed_dir))
        raise
    if alpha_mode == "brightness" and decontam == AUTO:
        report["decontam"] = {"mode": AUTO, "applied_frames": 0, "reason": BRIGHTNESS_NO_KEY}
    shutil.rmtree(refused_dir(keyed_dir), ignore_errors=True)
    work.rename(keyed_dir)
    return report


def _key_chroma(raw_files: list[Path], keyed_dir: Path, *, key: str, check_edges: bool, spill: str, allow_subject: bool,
                decontam: str, not_subject: Callable[[int], np.ndarray | None] | None = None,
                spill_keep: SpillKeep | None = None) -> dict[str, Any]:
    # `not_subject(k)`: the pixels of frame k that are not the subject's (a prop plate's place), which the edge pass's
    # palette is learned without on the frame it is learned on
    clip_palette: dict[str, Any] | None = None
    clip_history: dict[str, Any] = {}  # the last frame's calls, in clip order
    decontam_first: dict[str, Any] | None = None
    decontam_totals = {name: 0 for name in DECONTAM_STAT_KEYS}
    decontam_applied = 0
    decontam_skipped: list[str] = []  # why `auto` left a frame as the matte keyed it, frame by frame
    # Full correction lowers the tint threshold as well as lifting the size cap.
    # `reference` is `full` with the still's own key colours left alone and no more than the clip's cast taken off
    # any other pixel (`spill_keep`).
    every_tint = spill in ("full", "reference")
    spill_max = SPILL_FULL_FRACTION if every_tint else None
    spill_tint = SPILL_FULL_MIN_TINT if every_tint else None
    policy = "off" if not check_edges else ("subject-allowed" if allow_subject else "border")
    border: dict[str, Any] | None = None
    rows: list[dict[str, Any]] = []
    contacts: list[dict[str, Any]] = []
    # What the border does not take, frame by frame, worded as a contact is (`_edge_contact_message`).
    untaken: list[dict[str, Any]] = []

    def summary() -> dict[str, Any]:
        report = {
            "frames": len(rows),
            "alpha_zero_pct_min": min(r["alpha_zero_pct"] for r in rows),
            "alpha_zero_pct_max": max(r["alpha_zero_pct"] for r in rows),
            "specks": {"dropped": sum(r["specks"] for r in rows), "frames": sum(1 for r in rows if r["specks"]),
                       "min_fraction": SPECK_MIN_FRACTION, "min_px": SPECK_MIN_PX, "apart": SPECK_APART},
            "edge_contacts": contacts,
            "edge_policy": policy,
            **({"edge_border": border} if policy == "border" else {}),
            "rows": rows,
        }
        if decontam != OFF and decontam_first is not None:
            report["decontam"] = {
                "mode": decontam,
                "fit": DECONTAM_FIT,
                "palette_source": f"clip (learned on {decontam_first['frame']})",
                "palette": decontam_first["palette"],
                "palette_keyfree": decontam_first["palette_keyfree"],
                "key_material_share": decontam_first["key_material_share"],
                "material_spread": decontam_first["material_spread"],
                "edge_band": decontam_first["edge_band"],
                "applied_frames": decontam_applied,
                "totals": decontam_totals,
            }
            if decontam_skipped:
                report["decontam"] |= {"skipped_frames": len(decontam_skipped), "reason": decontam_skipped[0]}
        else:
            report["decontam"] = {"mode": decontam, "applied_frames": 0}
            if decontam_skipped:
                report["decontam"]["reason"] = decontam_skipped[0]
        return report

    for k, src in enumerate(raw_files):
        dst = keyed_dir / src.name
        learn_without = not_subject(k) if not_subject is not None and decontam != OFF and clip_palette is None else None
        stats = cutout(src, dst, key=key, spill_max_fraction=spill_max, spill_min_tint=spill_tint,
                       spill_require_hue=every_tint, spill_keep=spill_keep, decontam=decontam, decontam_fit=DECONTAM_FIT,
                       decontam_palette=clip_palette, decontam_edge_band=EDGE_ROWS, decontam_history=clip_history,
                       decontam_not_subject=learn_without,
                       # one exact key for the whole clip: an unrecognised background is refused below and its
                       # still normalized by `video-canvas` (docs/chroma-alpha.md "The measured background")
                       measure_unrecognised=False, refuse_empty=False)
        image = Image.open(dst).convert("RGBA")
        # The specks go before anything reads the frame: the edge band, the coverage, the loop.
        image, specks = drop_specks(image)
        if specks:
            image.save(dst)
        hist = image.getchannel("A").histogram()
        w, h = image.size
        alpha_zero_pct = round(100 * hist[0] / (w * h), 2)
        row = {"frame": src.name, "alpha_zero_pct": alpha_zero_pct, "route": stats.get("route"), "specks": specks}
        if decontam != OFF:
            done = stats["decontam"]
            if done.get("applied"):
                if clip_palette is None:
                    clip_palette = palette_from_stats(done)
                    decontam_first = done | {"frame": src.name}
                row["decontam"] = {name: done[name] for name in DECONTAM_STAT_KEYS}
                for name in DECONTAM_STAT_KEYS:
                    decontam_totals[name] += int(done[name])
                decontam_applied += 1
            else:
                row["decontam"] = {"applied": False, "reason": done.get("reason")}
                decontam_skipped.append(str(done.get("reason")))
        if check_edges:
            contact = edge_contact(image)
            touched = any(v > EDGE_MAX_PIXELS for v in contact.values())
            pixels = None
            if touched:
                chroma = stats.get("chroma_key")
                painted = stats.get("chroma_key_painted")
                pixels = _edge_pixels(Image.open(src), image, tuple(chroma) if chroma else None, tuple(painted) if painted else None)
                residual = int(pixels["residual"].sum())
                contact.update(subject=int(pixels["contact"].sum()) - residual, residual=residual, rim=int(pixels["rim"].sum()))
                contact["key_painted"] = stats.get("chroma_key_painted")
            if policy == "border" and k == 0:
                border = _border(pixels, src.name)
                if border["sides"]:
                    print(f"video-frames: the first frame's subject runs off the {_sides(border['sides'])} — read as the "
                          "drawing's own border, where contact is accepted in every frame (`edge_border` in the report)",
                          file=sys.stderr)
            if touched:
                if policy == "border":
                    taken = _taken(pixels, border["sides"])
                    off = pixels["contact"] & ~taken
                    contact["border"] = int(taken.sum())
                    contact["off"] = {side: int((off & pixels["bands"][side]).sum()) for side in SIDES}
                    if off.any():
                        lone = int((off & pixels["residual"]).sum())
                        untaken.append({"frame": src.name, **contact["off"], "subject": int(off.sum()) - lone, "residual": lone,
                                        "key_painted": contact["key_painted"]})
                contacts.append({"frame": src.name, **contact})
            row["edge"] = contact
        if hist[0] == 0:
            rows.append(row)
            raise KeyingRefused(f"video-frames: {src.name} keyed to 0% transparency — the background is not the chroma key",
                                summary())
        rows.append(row)
    report = summary()
    if untaken:
        raise KeyingRefused(_edge_contact_message(untaken), report)
    if contacts and policy == "subject-allowed":
        # Only a frame where the key alone reaches the edge is leftover background. Where the
        # subject touches it too, the key-tinted pixels beside it are its antialiased fringe or
        # a reflection of the key on it (a silver armour on green) — the same reading
        # `_edge_contact_message` gives a mixed contact.
        residual_only = [c for c in contacts if c["residual"] > 0 and c["subject"] == 0]
        if residual_only:
            raise KeyingRefused(_residual_message(residual_only), report)
    return report


def _sides(sides: list[str]) -> str:
    return (f"{sides[0]} edge" if len(sides) == 1 else
            f"{', '.join(sides[:-1])} and {sides[-1]} edges")


def decontam_warning(decontam: dict[str, Any]) -> str | None:
    """The line to read when the edge pass did less than the default promises, or met the key's
    own colour: `auto` left frames as the matte keyed them, the subject owns key-coloured material,
    or the guard kept the edge beside a small key-coloured part. None when there is nothing to look
    at (the pass off, or brightness alpha)."""
    mode = decontam.get("mode")
    if mode in (None, OFF) or decontam.get("reason") == BRIGHTNESS_NO_KEY:
        return None
    if not decontam.get("applied_frames"):
        return (f"decontam {mode} did not run ({decontam.get('reason')}): the frames are the matte's, "
                "the same as --decontam off")
    notes = []
    if decontam.get("skipped_frames"):
        notes.append(f"it left {decontam['skipped_frames']} frame(s) as the matte keyed them ({decontam['reason']})")
    share = float(decontam.get("key_material_share") or 0.0)
    kept = int((decontam.get("totals") or {}).get("key_part_kept_px") or 0)
    if not decontam.get("palette_keyfree", True):
        notes.append(f"the subject owns key-coloured material ({share:.1%} of its interior), "
                     "so an edge may be repainted in the key's colour too")
    elif kept:
        # a few key-hued interior pixels deep inside (codec noise) guard no edge and are not worth a line
        notes.append(f"the subject has small key-coloured parts: {kept} edge pixel(s) beside them kept as the matte "
                     "keyed them, and a thin detail of that colour farther out may be repainted")
    if not notes:
        return None
    return f"decontam {mode}: {'; '.join(notes)} — look at those edges; --decontam off keeps the matte as it is"


def _worst(contacts: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    worst = max(contacts, key=lambda c: c["top"] + c["left"] + c["right"])
    return worst, f"(worst {worst['frame']}: top {worst['top']} / left {worst['left']} / right {worst['right']} px)"


def _residual_message(contacts: list[dict[str, Any]]) -> str:
    worst, where = _worst(contacts)
    painted = tuple(worst["key_painted"]) if worst.get("key_painted") else None
    return (
        f"video-frames: leftover chroma background reaches the frame edge in {len(contacts)} frame(s) {where} — "
        f"the key survived the matte (painted background {painted}); this is background, not the subject: "
        "normalize the base still with `sprite-gen video-canvas` (repaints the flat background to the exact key) "
        "and regenerate the clip"
    )


def _edge_contact_message(contacts: list[dict[str, Any]]) -> str:
    """Residual background and a clipped subject are different defects with different fixes."""
    worst, where = _worst(contacts)
    subject_frames = [c for c in contacts if c["subject"] > 0]
    residual_frames = [c for c in contacts if c["residual"] > 0]
    if not subject_frames:
        return _residual_message(contacts)
    message = (
        f"video-frames: the subject touches the frame edge in {len(subject_frames)} frame(s) {where} — "
        "the clip was framed too tight; regenerate from a taller/wider canvas (`sprite-gen video-canvas`) "
        "or pass --allow-edge-contact to accept the clipping"
    )
    if residual_frames:
        message += f"; {len(residual_frames)} frame(s) also carry leftover chroma background at the edge (`residual` in the report)"
    return message


def run_frames(clip: Path, out_dir: Path, *, key: str, allow_edge_contact: bool, report_path: Path | None, spill: str = "small", reference: Path | None = None, allow_subject_edge_contact: bool = False, decontam: str = DECONTAM_DEFAULT, source_manifest: Path | None = None, alpha_mode: str = "chroma", prop_plate: Path | None = None) -> dict[str, Any]:
    from . import effect
    if alpha_mode not in effect.ALPHA_MODES:
        raise SystemExit(f"video-frames: unknown --alpha-mode {alpha_mode!r}")
    if alpha_mode == "brightness" and decontam == PALETTE:
        raise SystemExit("video-frames: brightness alpha does not use --decontam")
    if source_manifest is not None and reference is None:
        raise SystemExit("video-frames: --source-manifest needs --reference (the source canvas)")
    target = (report_path or (out_dir / "frames.report.json")).expanduser().resolve()
    if source_manifest is not None:
        # Two of the run's own outputs, new paths both: what an input may be is `_refuse_overlap`'s.
        receipt = Path(source_manifest).expanduser().resolve()
        if (receipt == target or receipt.is_relative_to((out_dir / "keyed").expanduser().resolve())
                or receipt.is_relative_to((out_dir / "raw").expanduser().resolve())):
            raise SystemExit("video-frames: source manifest cannot overwrite source files or report")
    if spill not in SPILL_MODES:
        raise SystemExit(f"video-frames: unknown --spill {spill!r}; expected one of {', '.join(SPILL_MODES)}")
    if alpha_mode == "chroma" and spill in ("auto", "reference") and reference is None:
        raise SystemExit(f"video-frames: --spill {spill} needs --reference (the still the clip was made from)")
    if decontam not in DECONTAM_MODES:
        raise SystemExit(f"video-frames: unknown --decontam {decontam!r}; expected one of {', '.join(DECONTAM_MODES)}")
    given = clip
    clip = clip.expanduser().resolve()
    if not clip.is_file():
        raise SystemExit(f"video-frames: clip not found: {clip}")
    _refuse_overlap(given, reference, out_dir, target, report_path is not None, source_manifest, prop_plate)
    plate = plate_mod.read(prop_plate) if prop_plate is not None else None
    out_dir = out_dir.expanduser().resolve()
    raw_dir = out_dir / "raw"
    keyed_dir = out_dir / "keyed"
    # From here the run reads the clip: an earlier run's keyed frames are no longer handed over (`key_frames`).
    shutil.rmtree(keyed_dir, ignore_errors=True)
    meta = probe(clip)
    files = extract(clip, raw_dir, meta["stream_index"])
    keep = None
    if alpha_mode == "brightness":
        decision: dict[str, Any] = {"mode": "off", "reason": "brightness alpha"}
    elif spill == "auto":
        decision = decide_spill(Path(reference).expanduser().resolve(), key)
    elif spill == "reference":
        decision, keep = reference_spill(Path(reference).expanduser().resolve(), key, files)
    else:
        decision = {"mode": spill, "reason": "explicit"}
    head = {"kind": REPORT_KIND, "clip": str(clip), "out_dir": str(out_dir), "raw_dir": str(raw_dir)}
    try:
        report = key_frames(files, keyed_dir, key=key, check_edges=not allow_edge_contact, spill=decision["mode"], allow_subject=allow_subject_edge_contact, decontam=decontam, alpha_mode=alpha_mode, plate=plate, spill_keep=keep)
    except KeyingRefused as refused:
        # The run's record, written whatever it found: the frames it keyed are in `refused_dir`, and nothing is handed over.
        payload = {**head, "status": "refused", "error": str(refused), "keyed_dir": None, "refused_dir": str(refused_dir(keyed_dir)),
                   "key": key, "spill": decision, **meta, **refused.report}
        atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        raise
    payload = {**head, "status": "passed", "keyed_dir": str(keyed_dir), "key": key, "spill": decision, **meta, **report}
    if alpha_mode != "brightness":
        with Image.open(files[0]) as first:
            payload["key_read"] = key_kind(first, key)  # what it was keyed on, where `key` says only auto (`video-chain`)
    if source_manifest is not None:
        from sprite_gen.video.evidence import engine_identity
        payload["producer"] = engine_identity()
    atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    if source_manifest is not None:
        from sprite_gen.video import source
        Path(source_manifest).parent.mkdir(parents=True, exist_ok=True)
        record = source.manifest(clip=clip, canvas=Path(reference), frames_report=target,
                                 files=sorted(keyed_dir.glob("*.png")),
                                 timestamps=source.timestamps(clip, meta["stream_index"]))
        atomic_write_text(Path(source_manifest), json.dumps(record, indent=2, allow_nan=False) + "\n")
    payload["report"] = str(target)
    return payload


def add_arguments(parser: argparse.ArgumentParser) -> None:
    from . import canvas, effect
    parser.add_argument("--alpha-mode", choices=effect.ALPHA_MODES, default="chroma", help="chroma key (default), or emitted light on black: brightness alpha, unpremultiplied RGB, no speck/edge cleanup; dark smoke becomes faint")
    parser.add_argument("--clip", required=True, type=Path, help="mp4 from `sprite-gen video`, or one made elsewhere from a `video-canvas` still (a video MCP such as ZCRE); an audio track and a cover image are left out")
    parser.add_argument("--out-dir", required=True, type=Path, help="writes raw/ and keyed/ here; a refused run leaves keyed.refused/ and no keyed/")
    parser.add_argument("--key", choices=canvas.KEYS, default=KEY_AUTO, help="background key (auto reads the corners)")
    parser.add_argument("--allow-edge-contact", action="store_true", help="accept any opaque pixel at the top/left/right edge (subject and leftover key background alike)")
    parser.add_argument("--allow-subject-edge-contact", action="store_true", help="accept the subject touching the top/left/right edge (a `video-canvas --fit tight` clip) but still refuse leftover key background there")
    parser.add_argument("--report", type=Path, help="report JSON (default <out-dir>/frames.report.json)")
    parser.add_argument("--source-manifest", type=Path, help="write exact clip/canvas/keyed-file digests and source timestamps (requires --reference)")
    parser.add_argument("--spill", choices=SPILL_MODES, default="small", help="small: correct only small key-tinted clusters (default); full: every key tint in the subject is spill; auto: decide from --reference (full where the still owns no key colour, else small); reference: asked for when the result shows a key-coloured cast over the subject — takes the cast's tint (the clip's pale surfaces against --reference's) off every pixel and keeps the still's key colours stronger than it; a pale key-ward colour of the subject's own fades with the cast (docs/video-pipeline.md 3a)")
    parser.add_argument("--reference", type=Path, help="the still the clip was made from (required by --spill auto and reference)")
    parser.add_argument("--prop-plate", type=Path, help="the `video-canvas --report` of a canvas painted with --prop-plate: the plate is searched for from the box it holds, found in each frame where the camera carried it or the subject turned it, and erased from every keyed frame (the subject crossing in front of it stays); the report's `prop_plate` says where it was and what went, a row a frame")
    parser.add_argument("--decontam", choices=DECONTAM_MODES, default=DECONTAM_DEFAULT, help="auto (default): re-explain key-tinted edges with the subject's own colours (one palette per clip, video fit) where it applies, the reason recorded where not (a white key, a subject with no interior; brightness alpha is off); palette: the same, failing where it cannot run; off: the matte as is")


def run(**kwargs: object) -> int:
    payload = run_frames(Path(str(kwargs["clip"])), Path(str(kwargs["out_dir"])), key=str(kwargs.get("key") or KEY_AUTO),
                         allow_edge_contact=bool(kwargs.get("allow_edge_contact")), report_path=kwargs.get("report"),  # type: ignore[arg-type]
                         spill=str(kwargs.get("spill") or "small"), reference=kwargs.get("reference"),  # type: ignore[arg-type]
                         allow_subject_edge_contact=bool(kwargs.get("allow_subject_edge_contact")),
                         decontam=str(kwargs.get("decontam") or DECONTAM_DEFAULT), source_manifest=kwargs.get("source_manifest"),
                         alpha_mode=str(kwargs.get("alpha_mode") or "chroma"), prop_plate=kwargs.get("prop_plate"))  # type: ignore[arg-type]
    summary = {k: payload[k] for k in ("clip", "keyed_dir", "width", "height", "fps", "frames", "codec", "pix_fmt", "audio_streams", "alpha_zero_pct_min", "alpha_zero_pct_max", "edge_contacts", "edge_policy", "spill", "report") + (("prop_plate",) if "prop_plate" in payload else ())}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    line = decontam_warning(payload["decontam"])
    if line:
        print(f"video-frames: warning: {line}", file=sys.stderr)
    for line in plate_mod.warnings(payload.get("prop_plate") or {}):
        print(f"video-frames: warning: {line}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    utf8_streams()
    parser = argparse.ArgumentParser(prog="sprite-gen video-frames", description=__doc__)
    add_arguments(parser)
    return run(**vars(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
