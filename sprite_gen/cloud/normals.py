# SPDX-License-Identifier: Apache-2.0
"""The normal map `pull --with-normals` draws beside a sprite (`<name>_n.png`, docs/cloud.md), on this machine.

A painted sprite is flat, so a 2D light has nothing to light. Two heights are added up:

- volume: the distance from the silhouette's edge (a distance field of the alpha), bent into a quarter circle.
  Arms, legs and cloth become round, and past 30 pixels the body is flat, so the middle of the figure keeps
  facing the camera;
- emboss: the painting's own luminance, band-passed. Plate edges, folds and hair strands stand out a little. Wide
  shading (a painted shadow side) is taken out, because it is light that was already painted, not shape.

The output is what Unity calls a normal map: x right, y up, z toward the camera, packed to 0..255. Colour under
full transparency is the flat normal, so filtering never pulls a hard edge in. Frames are drawn with the same
numbers and no randomness, so a pose that does not change gives a normal map that does not change, and nothing
shimmers.

The numbers are those of the game project the cloud's export contract was written against (its `gen_normals.py`):
a frame whose standing body is 380 px tall is drawn at scale 1, and the lengths (the 30 px the body rounds over,
the blurs) scale with a larger or smaller drawing (`frame_scale`, `still_scale`). Only NumPy and Pillow are used:
the maps cost no cloud credit and no other program.
"""
from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

from sprite_gen._deps import np

SUFFIX = "_n"
FLAT = (128, 128, 255)
# The height in pixels of the standing body the lengths below were chosen at.
REFERENCE_HEIGHT = 380.0


def blur(img, sigma):
    """Separable Gaussian with the edge repeated."""
    r = max(1, int(round(sigma * 3)))
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    k /= k.sum()
    for axis in (0, 1):
        pad = [(0, 0), (0, 0)]
        pad[axis] = (r, r)
        p = np.pad(img, pad, mode="edge")
        out = np.zeros_like(img)
        n = img.shape[axis]
        for i, w in enumerate(k):
            out += w * (p[i:i + n] if axis == 0 else p[:, i:i + n])
        img = out
    return img


def inside_distance(solid, limit):
    """Euclidean distance in pixels from each solid pixel to the nearest empty one, up to limit."""
    h, w = solid.shape
    # the sprite's border counts as empty
    s = np.pad(solid, 1)
    big = float(limit + 1)
    row = np.where(s, big, 0.0)
    for x in range(1, w + 2):
        row[:, x] = np.minimum(row[:, x], row[:, x - 1] + 1)
    for x in range(w, -1, -1):
        row[:, x] = np.minimum(row[:, x], row[:, x + 1] + 1)
    sq = np.minimum(row, big) ** 2
    best = sq.copy()
    for dy in range(1, int(limit) + 2):
        best[dy:] = np.minimum(best[dy:], sq[:-dy] + dy * dy)
        best[:-dy] = np.minimum(best[:-dy], sq[dy:] + dy * dy)
    return np.minimum(np.sqrt(best), limit)[1:-1, 1:-1]


def normal_map(rgba, radius=30.0, volume=1.35, emboss=1.3, scale=1.0):
    """The normal map of one RGBA picture as a uint8 RGB array."""
    px = np.asarray(rgba.convert("RGBA") if isinstance(rgba, Image.Image) else rgba).astype(np.float64) / 255.0
    alpha = px[..., 3]
    solid = alpha > 0.5
    if not solid.any():
        return np.full(px.shape[:2] + (3,), FLAT, np.uint8)
    r = radius * scale

    # volume: a quarter circle of the edge distance, r pixels wide and r pixels high
    d = inside_distance(solid, max(1, int(round(r))))
    t = np.clip(d / r, 0.0, 1.0)
    round_height = r * np.sqrt(np.maximum(0.0, 1.0 - (1.0 - t) ** 2))
    # the distance field has creases along the middle of thin parts
    round_height = blur(round_height, 2.6 * scale)

    # emboss: luminance between a fine and a wide blur, weighted by alpha so the empty
    # background never counts as a dark edge
    luma = (px[..., :3] @ np.array([0.299, 0.587, 0.114]))

    def masked(sigma):
        return blur(luma * alpha, sigma) / np.maximum(blur(alpha, sigma), 1e-3)

    detail = masked(1.1 * scale) - masked(7.0 * scale)
    detail = np.tanh(detail * 3.0) / 3.0  # the black line art is not a canyon
    detail *= np.clip(d / (4.0 * scale), 0.0, 1.0)  # nor is the outline

    height = 0.62 * volume * round_height + 9.0 * scale * emboss * detail
    # one row or one column has no slope across it
    gy = np.gradient(height, axis=0) if height.shape[0] > 1 else np.zeros_like(height)
    gx = np.gradient(height, axis=1) if height.shape[1] > 1 else np.zeros_like(height)
    # height rises to the right: the surface leans left. Image rows go down, y goes up.
    n = np.stack([-gx, gy, np.ones_like(gx)], axis=-1)
    n /= np.linalg.norm(n, axis=-1, keepdims=True)
    # x and y in steps of two (the GPU format keeps no more), z from them: smaller files
    xy = 128 + 2 * np.round(n[..., :2] * 127.5 / 2)
    xy = np.clip(xy, 0, 255)
    z = np.sqrt(np.maximum(0.0, 1.0 - ((xy / 127.5 - 1.0) ** 2).sum(axis=-1)))
    out = np.dstack([xy, np.round((z * 0.5 + 0.5) * 255.0)]).astype(np.uint8)
    out[alpha <= 0.0] = FLAT
    return out


def frame_scale(ppu: float, height: float) -> float:
    """The scale of an animation frame's lengths: its standing body (`ppu` pixels per unit times the character's
    `height` in units, both from anim.json) over the 380 px the numbers were chosen at."""
    return round(ppu * height / REFERENCE_HEIGHT, 3)


def still_scale(pixels_high: int) -> float:
    """The scale of a still's lengths: a still fills its own picture, so its height stands for the body's."""
    return pixels_high / REFERENCE_HEIGHT


def normal_name(name: str) -> str:
    """The name of a sprite's normal map: `idle_00.png` gives `idle_00_n.png`, in the same folder."""
    stem, dot, suffix = name.rpartition(".")
    return f"{stem}{SUFFIX}{dot}{suffix}" if dot else name + SUFFIX


def normal_path(path: Path) -> Path:
    path = Path(path)
    return path.with_name(normal_name(path.name))


def is_sprite(name: str) -> bool:
    """Whether a file name is a sprite to draw a map for: a PNG that is not itself a map."""
    return name.endswith(".png") and not name.endswith(SUFFIX + ".png")


def encode(rgba: Image.Image, *, scale: float = 1.0) -> bytes:
    """The normal map of one picture as the bytes of its PNG."""
    buffer = io.BytesIO()
    Image.fromarray(normal_map(rgba, scale=scale if scale > 0 else 1.0)).save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def write_normal(path: Path, *, scale: float = 1.0, out: Path | None = None) -> Path:
    """Write the normal map of one sprite file beside it (or at `out`): the path written."""
    with Image.open(path) as source:
        rgba = source.convert("RGBA")
    target = normal_path(path) if out is None else Path(out)
    target.write_bytes(encode(rgba, scale=scale))
    return target
