"""`--spill reference`, asked for: the cast a video model laid over a subject, taken off; `auto` as it was.

A video model on a key can lay the key over a whole subject (a cast: a white shirt and grey trousers come back pink).
Pixels alone can not tell that from a pale key-ward colour of the subject's own (a pastel dress, a pink cloak the
still did not show, a coloured light), so `auto` never picks `reference`: it is asked for by whoever sees the cast
on the result. Then the cast's tint is read as a shift (the clip's pale surfaces against the still's,
`frames.reference_spill`) and taken off every pixel, and the still's key colours well over it are kept in every shade.

Synthetic characters only, drawn at three times their size and boxed down so their edges blend with the key, the
clips through H.264 as a video model's are.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from sprite_gen.frames.extract import SpillKeep
from sprite_gen.video import frames as frames_mod

SIZE, SS = 160, 3
KEYS = {"magenta": (255, 0, 255), "green": (0, 255, 0)}
BADGE = {"magenta": (240, 90, 170), "green": (70, 200, 90)}
PASTEL = {"magenta": (246, 214, 232), "green": (214, 244, 222)}
PURPLE = (150, 70, 170)
SHIRT, PANTS, BOOTS, HAIR, SKIN, OUTLINE = (232, 232, 232), (80, 80, 86), (62, 46, 36), (60, 45, 40), (230, 190, 160), (30, 25, 30)


def _noise(seed: int) -> np.ndarray:
    small = np.random.default_rng(seed).random((SIZE * SS // 24 + 2,) * 2)
    big = Image.fromarray((small * 255).astype(np.uint8)).resize((SIZE * SS + 24,) * 2, Image.BICUBIC)
    return np.asarray(big, np.float32)[:SIZE * SS, :SIZE * SS] / 255.0


def _render(key: str, *, dx: int = 0, hair=HAIR, shirt=SHIRT, skin=SKIN, pants=PANTS, boots_from: float = 124, arms_colour=None, badge=None, spell: float = 0.0, cape: float | None = None,
            folds: float = 0.0, robe: bool = False, tint: float = 0.0, flat_tint: bool = False, tinted_rows=None,
            ring=None, clean_badge: bool = False, seed: int = 0) -> tuple[Image.Image, np.ndarray]:
    """A character on the key and its part labels (1 skin, 2 hair, 3 shirt, 4 pants, 5 boots, 7 badge, 8 cape/robe,
    9 spell)."""
    ys, xs = np.mgrid[0:SIZE * SS, 0:SIZE * SS].astype(np.float32) / SS
    rgb = np.zeros((SIZE * SS, SIZE * SS, 3), np.float32)
    rgb[:] = KEYS[key]
    lab = np.zeros((SIZE * SS, SIZE * SS), np.uint8)
    cx = 80 + dx

    def put(mask, colour, label):
        rgb[mask] = colour
        lab[mask] = label

    if cape is not None:  # a purple cape behind the body, 0 folded .. 1 unfurled, its folds light and shade
        half = 14 + 38 * cape * np.clip((ys - 38) / 82, 0, 1)
        m = (ys >= 38) & (ys <= 120) & (np.abs(xs - cx) <= half)
        put(m, (130, 80, 150), 8)
        rgb[m] *= (1.0 + folds * np.sin((xs - cx) / 4.0))[m][:, None]
    if spell:  # a spell's glow beside the body, a bright core going out to pink
        r = np.hypot(xs - (cx + 35), ys - 70)
        m = r <= spell
        f = np.clip(r / spell, 0, 1)[m][:, None]
        rgb[m] = np.array((250, 235, 250), np.float32) * (1 - f) + np.array((220, 60, 200), np.float32) * f
        lab[m] = 9

    def body(o):
        return (np.hypot(xs - cx, ys - 28) <= 14 + o,
                (np.abs(xs - cx) <= 17 + o) & (ys >= 42 - o) & (ys <= 86 + o),
                ((np.abs(xs - (cx - 8)) <= 7 + o) | (np.abs(xs - (cx + 8)) <= 7 + o)) & (ys >= 86 - o) & (ys <= 136 + o),
                ((np.abs(xs - (cx - 23)) <= 5 + o) | (np.abs(xs - (cx + 23)) <= 5 + o)) & (ys >= 44 - o) & (ys <= 90 + o))

    outline = ring if ring is not None else OUTLINE
    put(np.logical_or.reduce(body(1.5)), outline, 6)
    head, torso, legs, arms = body(0)
    put(head, skin, 1)
    put(head & (ys <= 24), hair, 2)
    put(torso | arms, shirt, 3)
    if arms_colour is not None:
        put(arms, arms_colour, 3)
    put(legs & (ys <= boots_from), pants, 4)
    put(legs & (ys > boots_from), BOOTS, 5)
    if robe:  # a robe the still does not show, over the torso and the legs
        put((torso | legs) & (ys >= 48) & (ys <= 120), (140, 110, 170) if key == "magenta" else (110, 160, 120), 8)
    subject = lab > 0
    badge_at = (np.abs(xs - (cx - 6)) <= 6) & (np.abs(ys - 58) <= 6)
    if badge is not None and not clean_badge:
        put(badge_at, badge, 7)
    if tint:  # the cast: every part of the subject blended toward the key, the badge and the hair with the rest
        amount = np.full(lab.shape, tint, np.float32) if flat_tint else tint * (0.4 + 0.6 * _noise(seed))
        if tinted_rows is not None:
            amount = amount * ((ys >= tinted_rows[0]) & (ys < tinted_rows[1]))
        m = subject & (amount > 0)
        rgb[m] = rgb[m] * (1 - amount[m, None]) + np.array(KEYS[key], np.float32) * amount[m, None]
    if badge is not None and clean_badge:  # drawn over the cast, untouched by it
        put(badge_at, badge, 7)
    image = Image.fromarray(np.clip(rgb, 0, 255).astype(np.uint8)).resize((SIZE, SIZE), Image.BOX)
    return image, lab[SS // 2::SS, SS // 2::SS]


def _scene(tmp_path: Path, key: str, still: dict, clip, *, n: int = 12, crf: int | None = 16) -> dict:
    """The still, the clip's raw frames (through H.264 where `crf` is given, as `video-frames` extracts them) and their
    labels."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    image, still_labels = _render(key, **still)
    image.save(tmp_path / "still.png")
    made = tmp_path / "made"
    made.mkdir(exist_ok=True)
    labels = []
    for t in range(n):
        image, lab = _render(key, seed=t, **clip(t))
        image.save(made / f"frame-{t + 1:04d}.png")
        labels.append(lab)
    if crf is None:
        files = sorted(made.glob("frame-*.png"))
    else:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-framerate", "24", "-i", str(made / "frame-%04d.png"), "-c:v",
                        "libx264", "-pix_fmt", "yuv420p", "-crf", str(crf), str(tmp_path / "clip.mp4")], check=True)
        raw = tmp_path / "raw"
        raw.mkdir(exist_ok=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(tmp_path / "clip.mp4"), str(raw / "frame-%04d.png")],
                       check=True)
        files = sorted(raw.glob("frame-*.png"))
    return {"key": key, "still": tmp_path / "still.png", "still_labels": still_labels, "files": files, "labels": labels,
            "dir": tmp_path}


def _keyed(scene: dict, spill: str, keep: SpillKeep | None = None) -> list[np.ndarray]:
    out = scene["dir"] / f"keyed-{spill}"
    frames_mod.key_frames(scene["files"], out, key=scene["key"], check_edges=False, spill=spill, spill_keep=keep,
                          decontam="off")
    return [np.asarray(Image.open(out / f.name).convert("RGBA")).astype(int) for f in scene["files"]]


def _excess(rgb: np.ndarray, key: str) -> np.ndarray:
    rgb = rgb.astype(int)
    if key == "magenta":
        return np.minimum(rgb[..., 0], rgb[..., 2]) - rgb[..., 1]
    return rgb[..., 1] - np.maximum(rgb[..., 0], rgb[..., 2])


def _inside(mask: np.ndarray, reach: int = 2) -> np.ndarray:
    for _ in range(reach):
        p = np.pad(mask, 1)
        mask = p[1:-1, 1:-1] & p[:-2, 1:-1] & p[2:, 1:-1] & p[1:-1, :-2] & p[1:-1, 2:]
    return mask


def _part(frames: list[np.ndarray], labels: list[np.ndarray], label: int, key: str) -> np.ndarray:
    """The key excess of a part's inner pixels over every frame."""
    return np.concatenate([_excess(f[..., :3], key)[_inside(lab == label)] for f, lab in zip(frames, labels)])


def _scaled(colour, light):
    return tuple(int(round(c * light)) for c in colour)


def _reference(scene: dict) -> tuple[dict, list[np.ndarray]]:
    decision, keep = frames_mod.reference_spill(scene["still"], scene["key"], scene["files"])
    return decision, _keyed(scene, "reference", keep)


def test_auto_is_what_it_was_and_never_reference(tmp_path):
    """A cast over a still that owns a badge: `auto` judges the still alone (`small`), and keys byte for byte as
    `--spill small` does."""
    scene = _scene(tmp_path, "magenta", dict(badge=BADGE["magenta"]),
                   lambda t: dict(badge=BADGE["magenta"], dx=t % 3, tint=0.3))
    assert frames_mod.decide_spill(scene["still"], "magenta")["mode"] == "small"
    runs = {}
    for spill in ("auto", "small"):
        out = tmp_path / f"run-{spill}"
        report = frames_mod.run_frames(tmp_path / "clip.mp4", out, key="magenta", allow_edge_contact=True,
                                       report_path=out / "report.json", spill=spill, reference=scene["still"])
        assert report["spill"]["mode"] == "small"
        runs[spill] = [p.read_bytes() for p in sorted((out / "keyed").glob("*.png"))]
    assert runs["auto"] == runs["small"] and runs["auto"]
    assert frames_mod.SPILL_MODES == ("auto", "small", "full", "reference")


def test_reference_needs_the_still(tmp_path):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"")
    with pytest.raises(SystemExit, match="--spill reference needs --reference"):
        frames_mod.run_frames(clip, tmp_path / "out", key="magenta", allow_edge_contact=True, report_path=None,
                              spill="reference")


@pytest.mark.parametrize("key", ["magenta", "green"])
def test_reference_takes_the_cast_off_and_the_badge_keeps_its_colour(tmp_path, key):
    """The cast over a white shirt, grey trousers and a badge the still owns: the shirt and trousers come back
    plain, the badge comes back near the same clip's badge drawn without the cast, where `full` greys it."""
    still = dict(badge=BADGE[key])
    cast = _scene(tmp_path / "cast", key, still, lambda t: dict(badge=BADGE[key], dx=t % 3, tint=0.2))
    clean = _scene(tmp_path / "clean", key, still, lambda t: dict(badge=BADGE[key], dx=t % 3))
    decision, frames = _reference(cast)
    assert decision["mode"] == "reference" and decision["cast_tint"] > 15
    plain = _keyed(clean, "small")
    for label in (3, 4):
        assert _part(frames, cast["labels"], label, key).mean() < 8, label
    own = _part(plain, clean["labels"], 7, key).mean()
    assert abs(_part(frames, cast["labels"], 7, key).mean() - own) < 12
    full = _keyed(cast, "full")
    assert _part(full, cast["labels"], 7, key).mean() < own - 40


@pytest.mark.parametrize("key", ["magenta", "green"])
def test_a_pastel_dress_keeps_its_colour_and_its_white_comes_back(tmp_path, key):
    """A pale key-ward dress (most of the subject) with white sleeves, under a cast: the cast is read as a shift from
    the still's pale surfaces, so the dress's own tint is not taken for cast; the dress comes back near itself and the
    sleeves white."""
    dress = dict(shirt=PASTEL[key], pants=_scaled(PASTEL[key], 0.97), arms_colour=SHIRT)
    cast = _scene(tmp_path / "cast", key, dress, lambda t: dict(dx=t % 3, tint=0.2, flat_tint=True, **dress))
    clean = _scene(tmp_path / "clean", key, dress, lambda t: dict(dx=t % 3, **dress))
    decision, frames = _reference(cast)
    assert decision["still_pale_tint"] > 10  # the dress is on the still's side of the shift
    plain = _keyed(clean, "small")
    middle = (np.abs(np.arange(SIZE) - 80) <= 14)[None, :]
    for label in (3, 4):
        got = np.concatenate([_excess(f[..., :3], key)[_inside(lab == label) & middle] for f, lab in zip(frames, cast["labels"])])
        own = np.concatenate([_excess(f[..., :3], key)[_inside(lab == label) & middle] for f, lab in zip(plain, clean["labels"])])
        # its own colour kept (a few levels paler at most), a little cast left at most
        assert -8 < got.mean() - own.mean() < 10, label
    sleeves = np.concatenate([_excess(f[..., :3], key)[_inside(lab == 3) & (np.abs(np.arange(SIZE) - 80) >= 21)[None, :]]
                              for f, lab in zip(frames, cast["labels"])])
    assert sleeves.mean() < 10


def test_a_strong_colour_lit_darker_out_of_the_cast_keeps_its_colour(tmp_path):
    """Purple hair the clip lights a little darker, the cast on the body below it only: the hair is a key colour
    well over the cast, kept in its shades, and is not taken down by the cast's tint."""
    still = dict(hair=PURPLE)
    clip = lambda t: dict(hair=_scaled(PURPLE, 0.88), dx=t % 3, tint=0.3, tinted_rows=(42, 140))
    cast = _scene(tmp_path / "cast", "magenta", still, clip)
    clean = _scene(tmp_path / "clean", "magenta", still, lambda t: dict(hair=_scaled(PURPLE, 0.88), dx=t % 3))
    _, frames = _reference(cast)
    own = _part(_keyed(clean, "small"), clean["labels"], 2, "magenta").mean()
    assert abs(_part(frames, cast["labels"], 2, "magenta").mean() - own) < 8
    assert _part(frames, cast["labels"], 3, "magenta").mean() < 8


def test_a_pale_colour_the_still_owns_does_not_shield_the_cast(tmp_path):
    """A pale pink badge the still owns, about as pink as the cast on the white shirt: too weak to tell from the
    cast, it is not kept, so the shirt the cast tinted toward it comes back white."""
    pale = (236, 196, 232)
    cast = _scene(tmp_path, "magenta", dict(badge=pale), lambda t: dict(badge=pale, dx=t % 3, tint=0.3, flat_tint=True))
    decision, frames = _reference(cast)
    assert decision["kept_bins"] == 0
    assert _part(frames, cast["labels"], 3, "magenta").mean() < 8


@pytest.mark.parametrize("still", [dict(shirt=PASTEL["magenta"], arms_colour=SHIRT), dict(hair=PURPLE),
                                   dict(badge=BADGE["magenta"])])
def test_reference_asked_for_where_there_is_no_cast_changes_almost_nothing(tmp_path, still):
    """Asked for on a clip with no cast (a wrong call): the clip's pale surfaces are the still's, the shift is small,
    and every part keys within a few levels of `small`."""
    scene = _scene(tmp_path, "magenta", still, lambda t: dict(dx=t % 3, **still))
    decision, frames = _reference(scene)
    assert decision["cast_tint"] < 16
    small = _keyed(scene, "small")
    for label in (2, 3, 4, 7):
        if any((lab == label).any() for lab in scene["labels"]):
            assert abs(_part(frames, scene["labels"], label, "magenta").mean()
                       - _part(small, scene["labels"], label, "magenta").mean()) < 4, label


def test_the_cast_is_read_over_the_clip(tmp_path):
    """Frames spread over the clip, first and last included: a cast over its second half is read; one on a few frames
    is not the clip's (the median of the frames read)."""
    half = _scene(tmp_path / "half", "magenta", dict(badge=BADGE["magenta"]),
                  lambda t: dict(badge=BADGE["magenta"], tint=0.2 if t >= 6 else 0.0))
    decision, _ = _reference(half)
    assert decision["frames_read"] == frames_mod.SPILL_CLIP_SAMPLES
    assert decision["cast_tint"] > 15
    few = _scene(tmp_path / "few", "magenta", dict(badge=BADGE["magenta"]),
                 lambda t: dict(badge=BADGE["magenta"], tint=0.2 if t >= 10 else 0.0))
    assert _reference(few)[0]["cast_tint"] < 8


@pytest.mark.parametrize("added", [dict(spell=30.0), dict(robe=True)])
def test_key_colour_the_clip_adds_is_not_read_as_cast(tmp_path, added):
    """A spell (a strong key colour) or a robe (a colour that is not the still's with its tint taken off) that the clip
    adds with no cast: neither is one of the still's pale surfaces under a cast, so the shift stays small."""
    scene = _scene(tmp_path, "magenta", dict(), lambda t: dict(dx=t % 3, **added))
    assert _reference(scene)[0]["cast_tint"] < 8


@pytest.mark.parametrize("spill, keep", [
    ("reference", None), ("full", SpillKeep(colours=np.zeros((32, 32, 32), bool), amount=10.0))])
def test_key_frames_takes_a_keep_with_reference_and_only_then(tmp_path, spill, keep):
    with pytest.raises(SystemExit, match="spill `reference`"):
        frames_mod.key_frames([tmp_path / "frame-0001.png"], tmp_path / "keyed", key="magenta", spill=spill,
                              spill_keep=keep)
