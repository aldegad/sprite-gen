# SPDX-License-Identifier: Apache-2.0
"""A background that is no chroma key is refused, never keyed into an empty picture.

Asked for a key background, an image model sometimes draws on white instead. The YCbCr matte reads
its key off the borders and works on the CbCr plane alone, where white, grey and black share one
point: keyed on a white reading, it erased every neutral pixel of the figure (a grey mannequin, its
outlines) and the border flood took the rest, so `gen --transparent` published a fully transparent
picture with exit 0. `extract.achromatic_key` is the one judgment of such a reading: the matte never
keys on it (it rematted with the declared key), and `chroma.key_transparent` refuses it before
keying. A keyed result with nothing of the picture left is refused too. A key background, the other
key and a pale textured key are keyed as before. Every sheet here is synthetic.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from sprite_gen import gen
from sprite_gen.frames import extract
from sprite_gen.gen import base as gen_base
from sprite_gen.gen import chroma as chroma_mod
from sprite_gen.gen.base import GenRequest

GREEN = (0, 255, 0)
MAGENTA = (255, 0, 255)


def mannequin(background, size=(160, 120)) -> np.ndarray:
    """A grey figure with a dark outline and a white highlight, away from the edges."""
    width, height = size
    rgb = np.empty((height, width, 3), dtype=np.uint8)
    rgb[:] = background
    rgb[28:96, 58:102] = (24, 24, 28)  # outline
    rgb[30:94, 60:100] = (150, 150, 156)  # body
    rgb[40:46, 70:80] = (250, 250, 250)  # highlight
    return rgb


def save(rgb: np.ndarray, path: Path) -> Path:
    Image.fromarray(np.ascontiguousarray(rgb), "RGB").save(path)
    return path


@pytest.mark.parametrize(("colour", "achromatic"), [
    ((253, 253, 253), True), ((128, 128, 128), True), ((8, 8, 8), True), ((240, 236, 226), True),
    (GREEN, False), (MAGENTA, False), ((216, 46, 147), False), ((0, 177, 64), False),
    ((140, 235, 131), False),  # the pale textured green `gen` keys (test_gen's gradient background)
])
def test_achromatic_key_is_a_colour_without_chroma(colour, achromatic):
    assert extract.achromatic_key(colour) is achromatic


@pytest.mark.parametrize("key", ["green", "magenta"])
@pytest.mark.parametrize(("background", "hex_code"), [
    ((253, 253, 253), "#FDFDFD"), ((128, 128, 128), "#808080"), ((10, 10, 10), "#0A0A0A"),
])
def test_key_transparent_refuses_a_background_without_chroma_before_keying(tmp_path, monkeypatch, key, background,
                                                                            hex_code):
    src = save(mannequin(background), tmp_path / "raw.png")
    out = tmp_path / "out.png"

    def no_matte(*args, **kwargs):
        raise AssertionError("a background without chroma must be refused before the matte runs")

    monkeypatch.setattr(chroma_mod, "remove_chroma_background_ycbcr", no_matte)
    with pytest.raises(SystemExit) as refused:
        chroma_mod.key_transparent(src, out, key=key)
    assert str(refused.value) == (
        f"chroma: the background is {hex_code}, a colour with no chroma (white, grey or black), not the {key} key "
        "the image was asked for; keying it would erase the image or leave the background — generate it again")
    assert not out.exists()


def test_the_matte_never_keys_on_a_white_reading_of_the_borders():
    """Before: the white reading keyed the grey figure, its outline and highlight away (nothing opaque)."""
    source = Image.fromarray(mannequin((253, 253, 253)), "RGB")
    warnings: list[str] = []
    matted = np.asarray(extract.remove_chroma_background_ycbcr(source, GREEN, warnings))
    assert (matted[..., 3] == 255).all()  # keyed on the declared green, the white background is no key either
    assert warnings == ["detected key (253, 253, 253) has no chroma — rematted with declared key (0, 255, 0)"]


@pytest.mark.parametrize(("key", "background"), [("green", GREEN), ("magenta", MAGENTA), ("green", MAGENTA)])
def test_a_key_background_still_keys_the_figure_out(tmp_path, key, background):
    """The declared key, and the other key drawn instead of it (gen.md: the matte reads the key off the borders)."""
    src = save(mannequin(background), tmp_path / "raw.png")
    stats = chroma_mod.key_transparent(src, tmp_path / "out.png", key=key)
    keyed = np.asarray(Image.open(tmp_path / "out.png").convert("RGBA"))
    assert keyed[0, 0, 3] == 0 and keyed[60, 80, 3] == 255 and keyed[42, 74, 3] == 255
    assert 80 < stats["alpha_zero_pct"] < 90


@pytest.mark.parametrize("key", ["green", "magenta"])
def test_an_already_transparent_background_is_not_read_as_black(tmp_path, key):
    """The black under alpha 0 is no painted background: not refused, and the figure's neutrals stay."""
    rgb = mannequin((0, 0, 0))
    alpha = np.zeros(rgb.shape[:2], dtype=np.uint8)
    alpha[28:96, 58:102] = 255
    Image.fromarray(np.dstack([rgb, alpha]), "RGBA").save(tmp_path / "raw.png")
    chroma_mod.key_transparent(tmp_path / "raw.png", tmp_path / "out.png", key=key)
    keyed = np.asarray(Image.open(tmp_path / "out.png").convert("RGBA"))
    assert (keyed[..., 3] == alpha).all()


@pytest.mark.parametrize("key", ["green", "magenta"])
def test_key_transparent_refuses_a_picture_with_nothing_left(tmp_path, key):
    """A figure of 16 px on 200x200 (0.04%) is under the engine's bar of a subject left (99.9% keyed)."""
    rgb = np.empty((200, 200, 3), dtype=np.uint8)
    rgb[:] = chroma_mod.KEYS[key]["target"]
    rgb[98:102, 98:102] = (150, 150, 156)
    src = save(rgb, tmp_path / "raw.png")
    out = tmp_path / "out.png"
    with pytest.raises(SystemExit) as refused:
        chroma_mod.key_transparent(src, out, key=key)
    hex_code = "#00FF00" if key == "green" else "#FF00FF"
    assert str(refused.value) == (
        f"chroma: keying left nothing of the picture (99.96% transparent, the borders read {hex_code}): it is not a "
        f"picture on the {key} key background it was asked for, or it was drawn in the key — generate it again")
    assert not out.exists()


def test_a_small_figure_over_the_bar_is_kept(tmp_path):
    rgb = np.empty((200, 200, 3), dtype=np.uint8)
    rgb[:] = GREEN
    rgb[95:105, 95:105] = (150, 150, 156)  # 100 px, 0.25%
    stats = chroma_mod.key_transparent(save(rgb, tmp_path / "raw.png"), tmp_path / "out.png", key="green")
    assert stats["alpha_zero_pct"] == 99.75


class _WhiteBackgroundProvider:
    """A provider that answers the request for a key background with a white one."""

    name = "fake"
    transparency = gen_base.TRANSPARENCY_CHROMA

    def generate(self, request: GenRequest, workdir: Path):
        save(mannequin((253, 253, 253)), request.raw)
        return gen_base.ProviderRun(provider=self.name, elapsed_seconds=0.1, model=request.model)


def test_gen_transparent_on_a_white_background_fails_without_publishing(tmp_path, monkeypatch):
    monkeypatch.setattr(gen, "_make_provider", lambda name, *, keep_session: _WhiteBackgroundProvider())
    out, report = tmp_path / "asset.png", tmp_path / "report.json"
    with pytest.raises(SystemExit, match=r"the background is #FDFDFD, a colour with no chroma .* not the green key"):
        gen.run(provider="fake", prompt="a mannequin", out=out, ref=[], model=None, aspect_ratio=None,
                transparent=True, chroma_key="green", white_check=None, keep_session=False, report=report,
                prompt_file=None, workdir=None)
    assert not out.exists()
    assert not report.exists()
