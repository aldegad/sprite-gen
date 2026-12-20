"""`video-loop-spill`: the cast taken off a finished loop, its colours alone.

The synthetic characters of tests/video/test_spill_clip_over_still.py, through H.264, keyed as `auto` keys a still
that owns a badge (`small`, the cast left on) and cut into a loop; the verb then takes the cast off the loop's cells.
What it must keep is everything but colour: each cell's alpha and place, the strip's size, the GIF's and WebP's cells,
order, delay and loop count. What it must give is the colour `video-frames --spill reference` gives the same cut.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from sprite_gen.video import frames as frames_mod
from sprite_gen.video import loop as loop_mod
from sprite_gen.video import loop_spill
from tests.video.test_spill_clip_over_still import BADGE, _excess, _scene

N = 12


def _cut(scene: dict, spill: str, name: str) -> Path:
    """The scene's frames keyed with `spill` and cut into a fixed loop of all of them."""
    keyed = scene["dir"] / f"keyed-{name}"
    keep = None
    if spill == "auto":  # the still owns a badge: `auto` judges it `small`, the cast left on
        spill = frames_mod.decide_spill(scene["still"], scene["key"])["mode"]
        assert spill == "small"
    if spill == "reference":
        keep = frames_mod.reference_spill(scene["still"], scene["key"], scene["files"])[1]
    frames_mod.key_frames(scene["files"], keyed, key=scene["key"], check_edges=False, spill=spill, spill_keep=keep,
                          decontam="off")
    out = scene["dir"] / f"loop-{name}"
    loop_mod.run_loop(keyed, out, fps=24.0, state="walk", min_len=None, max_len=None, n_out=None, seam_max=1000.0,
                      name="walk", report_path=None, cycle_mode="fixed", start=0, length=N, anchor="none", repair="off")
    return out


def _cells(loop_dir: Path) -> list[np.ndarray]:
    meta = json.loads((loop_dir / "walk.strip.json").read_text())
    strip = np.asarray(Image.open(loop_dir / "walk.strip.png").convert("RGBA")).astype(int)
    return [strip[:, k * meta["w"]:(k + 1) * meta["w"]] for k in range(meta["frames"])]


def _played(path: Path) -> tuple[list[bytes], list[int], object]:
    frames, durations = [], []
    with Image.open(path) as im:
        loop = im.info.get("loop")
        for k in range(im.n_frames):
            im.seek(k)
            frames.append(im.convert("RGBA").tobytes())
            durations.append(im.info.get("duration"))
    return frames, durations, loop


@pytest.fixture(scope="module")
def cast(tmp_path_factory):
    root = tmp_path_factory.mktemp("loop-spill")
    scene = _scene(root / "cast", "magenta", dict(badge=BADGE["magenta"]),
                   lambda t: dict(badge=BADGE["magenta"], dx=t % 3, tint=0.25), n=N)
    delivered = _cut(scene, "auto", "auto")
    report = loop_spill.run_loop_spill(delivered, "walk", root / "recoloured", reference=scene["still"], key="magenta",
                                       report_path=root / "recoloured.json")
    return scene, delivered, root / "recoloured", report


def test_only_colours_change(cast):
    """Every cell keeps its alpha and its place; the strip its size; the sidecar every key it had, its cell record
    bound to the new strip."""
    _, delivered, out, report = cast
    before, after = _cells(delivered), _cells(out)
    assert len(before) == len(after) == N
    for a, b in zip(before, after):
        assert a.shape == b.shape
        assert (a[..., 3] == b[..., 3]).all()
        assert (b[a[..., 3] == 0] == a[a[..., 3] == 0]).all()
    assert report["changed_px"] > 0 and report["spill"]["mode"] == "reference"
    meta_before = json.loads((delivered / "walk.strip.json").read_text())
    meta_after = json.loads((out / "walk.strip.json").read_text())
    record = meta_after[loop_mod.CELL_RECORD]
    assert record["strip_sha256"] == report["strip_sha256"]["after"] != report["strip_sha256"]["before"]
    assert {**record, "strip_sha256": None} == {**meta_before[loop_mod.CELL_RECORD], "strip_sha256": None}
    assert meta_after[loop_spill.SPILL_RECORD]["from_strip_sha256"] == report["strip_sha256"]["before"]
    assert {k: v for k, v in meta_after.items() if k not in (loop_mod.CELL_RECORD, loop_spill.SPILL_RECORD)} == \
        {k: v for k, v in meta_before.items() if k != loop_mod.CELL_RECORD}


def test_the_gif_and_webp_play_the_same_cells_in_the_same_time(cast):
    """The WebP shows the new cells where the old one showed the old (lossless and exact), with the same delays and
    loop; the GIF has as many frames, the same delays and loop."""
    _, delivered, out, _ = cast
    old_cells = [c.astype(np.uint8).tobytes() for c in _cells(delivered)]
    new_cells = [c.astype(np.uint8).tobytes() for c in _cells(out)]
    old, old_d, old_loop = _played(delivered / "walk.webp")
    new, new_d, new_loop = _played(out / "walk.webp")
    assert [old_cells.index(f) for f in old] == [new_cells.index(f) for f in new]
    assert (old_d, old_loop) == (new_d, new_loop)
    gif_old, gif_old_d, gif_old_loop = _played(delivered / "walk.gif")
    gif_new, gif_new_d, gif_new_loop = _played(out / "walk.gif")
    assert (len(gif_old), gif_old_d, gif_old_loop) == (len(gif_new), gif_new_d, gif_new_loop)


def test_the_cast_comes_off_as_video_frames_takes_it_off(cast):
    """The same cut keyed from the clip with `--spill reference`: the same alpha, and colours within a few levels of
    the recoloured loop's, both far from the delivered loop's cast."""
    scene, delivered, out, report = cast
    rekeyed = _cut(scene, "reference", "reference")
    ref, got, was = _cells(rekeyed), _cells(out), _cells(delivered)
    tint = frames_mod.reference_spill(scene["still"], "magenta", scene["files"])[0]["cast_tint"]
    assert abs(report["spill"]["cast_tint"] - tint) < 3
    diffs, cast_left, cast_was = [], [], []
    for r, g, w in zip(ref, got, was):
        assert (r[..., 3] == g[..., 3]).all()
        inner = g[..., 3] == 255
        diffs.append(np.abs(r[..., :3] - g[..., :3]).max(-1)[inner])
        cast_left.append(_excess(g[..., :3], "magenta")[inner])
        cast_was.append(_excess(w[..., :3], "magenta")[inner])
    assert np.percentile(np.concatenate(diffs), 95) <= 8
    assert (np.concatenate(cast_was) > 20).mean() > 0.5
    assert (np.concatenate(cast_left) > 20).mean() < 0.08


def test_a_loop_with_no_cast_is_left_nearly_as_it_was(tmp_path):
    """Asked for where there is no cast (a wrong call): the read cast is small, and every colour stays within a few
    levels."""
    scene = _scene(tmp_path, "magenta", dict(badge=BADGE["magenta"]), lambda t: dict(badge=BADGE["magenta"], dx=t % 3),
                   n=N)
    delivered = _cut(scene, "auto", "auto")
    report = loop_spill.run_loop_spill(delivered, "walk", tmp_path / "out", reference=scene["still"], key="magenta")
    assert report["spill"]["cast_tint"] < 5
    diffs = [np.abs(a[..., :3] - b[..., :3]).max(-1)[a[..., 3] == 255]
             for a, b in zip(_cells(delivered), _cells(tmp_path / "out"))]
    assert np.percentile(np.concatenate(diffs), 99) <= 8


def test_a_loop_the_pass_leaves_as_it_was_is_published_byte_for_byte(cast, tmp_path, monkeypatch):
    """Nothing to take off (no pixel the pass would change): the strip, its sidecar, the GIF and the WebP are published
    as they were, byte for byte, and the report says no pixel changed."""
    scene, delivered, _, _ = cast
    monkeypatch.setattr(loop_spill, "recolour_cells",
                        lambda cells, reference, key: ([c.copy() for c in cells], {"mode": "reference", "cast_tint": 0.0}))
    report = loop_spill.run_loop_spill(delivered, "walk", tmp_path / "out", reference=scene["still"], key="magenta")
    assert report["changed_px"] == 0
    assert report["strip_sha256"]["before"] == report["strip_sha256"]["after"]
    for suffix in (".strip.png", ".strip.json", ".gif", ".webp"):
        assert (tmp_path / "out" / f"walk{suffix}").read_bytes() == (delivered / f"walk{suffix}").read_bytes(), suffix


def test_it_never_writes_over_the_loop_it_reads(cast):
    scene, delivered, _, _ = cast
    with pytest.raises(SystemExit, match="video-loop-spill"):
        loop_spill.run_loop_spill(delivered, "walk", delivered, reference=scene["still"], key="magenta")


def test_a_webp_that_is_not_the_strips_cells_is_refused(cast, tmp_path):
    scene, delivered, _, _ = cast
    copy = tmp_path / "loop"
    copy.mkdir()
    for suffix in (".strip.png", ".strip.json", ".gif"):
        (copy / f"walk{suffix}").write_bytes((delivered / f"walk{suffix}").read_bytes())
    other = Image.new("RGBA", Image.open(delivered / "walk.webp").size, (10, 20, 30, 255))
    loop_mod.write_webp([other, other.rotate(90)], copy / "walk.webp", delay_ms=40)
    with pytest.raises(SystemExit, match="none of the strip's cells"):
        loop_spill.run_loop_spill(copy, "walk", tmp_path / "out", reference=scene["still"], key="magenta")


def test_a_key_with_no_spill_pass_is_refused(cast, tmp_path):
    scene, delivered, _, _ = cast
    with pytest.raises(SystemExit, match="--key is magenta or green"):
        loop_spill.run_loop_spill(delivered, "walk", tmp_path / "out", reference=scene["still"], key="white")


@pytest.mark.parametrize("broken, words", [
    ("no still", "no still to read the cast against"),
    ("still", "is not a picture"),
    ("sidecar", "is not a strip sidecar"),
    ("sidecar keys", "is not a strip sidecar"),
    ("strip", "is not a picture"),
    ("still checksum", "is not a picture"),
    ("webp", "is not a picture"),
])
def test_inputs_it_cannot_read_are_refused_in_its_own_words(cast, tmp_path, broken, words):
    scene, delivered, _, _ = cast
    copy = tmp_path / "loop"
    copy.mkdir()
    for suffix in (".strip.png", ".strip.json", ".gif", ".webp"):
        (copy / f"walk{suffix}").write_bytes((delivered / f"walk{suffix}").read_bytes())
    still = tmp_path / "still.png"
    still.write_bytes(Path(scene["still"]).read_bytes())
    if broken == "no still":
        still.unlink()
    elif broken == "still":
        still.write_bytes(b"not a picture")
    elif broken == "sidecar":
        (copy / "walk.strip.json").write_text("not json", encoding="utf-8")
    elif broken == "sidecar keys":
        (copy / "walk.strip.json").write_text("[]", encoding="utf-8")
    elif broken == "still checksum":
        # One byte of the first IDAT's data turned: its chunk's CRC no longer holds.
        data = bytearray(still.read_bytes())
        at = data.index(b"IDAT") + 4
        data[at] ^= 0xFF
        still.write_bytes(bytes(data))
    elif broken == "webp":
        (copy / "walk.webp").write_bytes(b"not a picture")
    else:
        (copy / "walk.strip.png").write_bytes(b"not a picture")
    with pytest.raises(SystemExit, match=f"^video-loop-spill: .*{words}"):
        loop_spill.run_loop_spill(copy, "walk", tmp_path / "out", reference=still, key="magenta")


def test_a_cell_shown_twice_in_a_row_is_shown_twice_again(cast, tmp_path):
    """A loop whose WebP shows a cell twice in a row (one frame of twice the delay, as a ghost given way or `--between
    nearest` makes it): the recoloured WebP shows the new cell for as long, and the GIF too."""
    scene, delivered, _, _ = cast
    copy = tmp_path / "loop"
    copy.mkdir()
    for suffix in (".strip.png", ".strip.json"):
        (copy / f"walk{suffix}").write_bytes((delivered / f"walk{suffix}").read_bytes())
    cells = [Image.fromarray(c.astype(np.uint8), "RGBA") for c in _cells(delivered)]
    pick = [cells[0], cells[1], cells[1], cells[2], cells[3], cells[3], cells[3]]
    loop_mod.write_webp(pick, copy / "walk.webp", delay_ms=40)
    loop_mod.save_clean_gif(pick, copy / "walk.gif", duration_ms=40, loop=0, alpha_threshold=128)
    loop_spill.run_loop_spill(copy, "walk", tmp_path / "out", reference=scene["still"], key="magenta")
    new_cells = [c.astype(np.uint8).tobytes() for c in _cells(tmp_path / "out")]
    frames, durations, _ = _played(tmp_path / "out" / "walk.webp")
    assert [new_cells.index(f) for f in frames] == [0, 1, 2, 3]
    assert durations == [40, 80, 40, 120]
    assert _played(tmp_path / "out" / "walk.gif")[1] == [40, 80, 40, 120]


@pytest.mark.parametrize("runs", [(2, 3, 2, 3), (3, 2, 4, 3), (2, 2, 2, 2)])
def test_a_loop_whose_every_cell_is_held_keeps_each_cells_time(cast, tmp_path, runs):
    """A loop whose WebP holds every cell two times or more (no frame of the loop's own delay to read it from): the
    recoloured WebP and GIF show each new cell for as long as the old one was shown, not rounded to the shortest."""
    scene, delivered, _, _ = cast
    copy = tmp_path / "loop"
    copy.mkdir()
    for suffix in (".strip.png", ".strip.json"):
        (copy / f"walk{suffix}").write_bytes((delivered / f"walk{suffix}").read_bytes())
    cells = [Image.fromarray(c.astype(np.uint8), "RGBA") for c in _cells(delivered)]
    pick = [cells[k] for k, run in enumerate(runs) for _ in range(run)]
    loop_mod.write_webp(pick, copy / "walk.webp", delay_ms=40)
    loop_mod.save_clean_gif(pick, copy / "walk.gif", duration_ms=40, loop=0, alpha_threshold=128)
    want = [40 * run for run in runs]
    assert _played(copy / "walk.webp")[1] == want
    loop_spill.run_loop_spill(copy, "walk", tmp_path / "out", reference=scene["still"], key="magenta")
    new_cells = [c.astype(np.uint8).tobytes() for c in _cells(tmp_path / "out")]
    frames, durations, _ = _played(tmp_path / "out" / "walk.webp")
    assert [new_cells.index(f) for f in frames] == list(range(len(runs)))
    assert durations == want
    assert _played(tmp_path / "out" / "walk.gif")[1] == want
