# SPDX-License-Identifier: Apache-2.0
"""The normal map `pull --with-normals` draws beside a sprite (`sprite_gen.cloud.normals`, docs/cloud.md): a
tangent-space map from the silhouette's edge distance and the painting's own luminance, on Pillow and NumPy alone."""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

from sprite_gen._deps import np
from sprite_gen.cloud import normals


SIZE = (160, 200)


def _figure() -> Image.Image:
    """A body wider than the 30 px it rounds over, a thin arm and a painted fold, on a clear ground."""
    image = Image.new("RGBA", SIZE, (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((30, 20, 130, 180), fill=(180, 60, 50, 255))
    draw.rectangle((113, 40, 150, 46), fill=(200, 170, 140, 255))
    draw.line((44, 60, 52, 80), fill=(40, 20, 20, 255), width=2)
    return image


def test_it_is_an_rgb_picture_of_the_sprites_size_flat_where_the_sprite_is_clear() -> None:
    figure = _figure()
    drawn = normals.normal_map(figure)
    assert drawn.dtype == np.uint8 and drawn.shape == (200, 160, 3)
    clear = np.asarray(figure)[..., 3] == 0
    assert clear.any() and (drawn[clear] == normals.FLAT).all()
    assert (drawn[~clear] != normals.FLAT).any()


def test_the_edges_of_the_body_lean_out_and_its_middle_faces_the_camera() -> None:
    drawn = normals.normal_map(_figure()).astype(int)
    row = drawn[100]
    assert row[32, 0] < 128 < row[127, 0]  # x: the left edge leans left, the right edge leans right
    column = drawn[:, 80]
    assert column[22, 1] > 128 > column[177, 1]  # y is up: the top edge leans up, the bottom edge down
    assert tuple(drawn[100, 80]) == normals.FLAT  # past 30 px from every edge the body faces the camera
    fold = drawn[60:81, 40:57, :2]
    assert (fold != 128).any()  # the painted fold stands out of a part that would be flat
    # x and y in steps of two (what the GPU format keeps), z worked out from them
    assert (drawn[..., :2] % 2 == 0).all()
    z = np.sqrt(np.maximum(0.0, 1.0 - ((drawn[..., :2] / 127.5 - 1.0) ** 2).sum(axis=-1)))
    assert (np.abs(drawn[..., 2] - np.round((z * 0.5 + 0.5) * 255.0)) <= 1).all()


def test_the_same_sprite_gives_the_same_map_so_a_pose_that_holds_does_not_shimmer() -> None:
    assert (normals.normal_map(_figure()) == normals.normal_map(_figure())).all()


def test_an_empty_sprite_is_flat_everywhere() -> None:
    drawn = normals.normal_map(Image.new("RGBA", (8, 6), (0, 0, 0, 0)))
    assert drawn.shape == (6, 8, 3) and (drawn == normals.FLAT).all()


def test_a_sprite_drawn_larger_is_rounded_over_lengths_scaled_with_it() -> None:
    """A still is about three times an animation frame: the 30 px the body rounds over is 30 px of a frame."""
    big = _figure().resize((SIZE[0] * 3, SIZE[1] * 3), Image.NEAREST)
    plain, scaled = normals.normal_map(big, scale=1.0), normals.normal_map(big, scale=3.0)
    assert (plain != scaled).any()
    # at its own scale the larger drawing rounds over the same share of the body: its middle row leans as the
    # small one's does, where the unscaled one is flat almost to the edge
    small = normals.normal_map(_figure())
    assert abs(int(scaled[300, 150, 0]) - int(small[100, 50, 0])) <= 4 < abs(int(plain[300, 150, 0]) - int(small[100, 50, 0]))
    assert normals.still_scale(380) == 1.0 and normals.still_scale(1140) == 3.0


def test_the_map_is_written_beside_the_sprite_and_is_not_taken_for_one(tmp_path: Path) -> None:
    sprite = tmp_path / "idle_00.png"
    _figure().save(sprite)
    written = normals.write_normal(sprite)
    assert written == tmp_path / "idle_00_n.png" and normals.normal_path(sprite) == written
    with Image.open(written) as drawn:
        assert drawn.mode == "RGB" and drawn.size == SIZE
    assert normals.is_sprite("idle_00.png") and not normals.is_sprite("idle_00_n.png")
    assert not normals.is_sprite("anim.json")
