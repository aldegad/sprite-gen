# SPDX-License-Identifier: Apache-2.0
"""Extract component-row sprite strips into clean RGBA frames."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any

from PIL import Image, ImageChops

from sprite_gen.util.cli_kwargs import namespace_from_kwargs
from sprite_gen._deps import np
from sprite_gen.curate.curation import CURATION_FILENAME, effective_logical_height, pixel_snap_scale
from sprite_gen.spec.layout import frames_dir_rel, raw_rel, take_raw_rel
from sprite_gen.spec.runio import (REQUEST_FILENAME, acquire_run_dir_lock, atomic_save_image,
                              atomic_write_text, load_request, publish_guard, relative_posix,
                              release_run_dir_lock)
from sprite_gen.frames.segment import separate_fused_poses
from sprite_gen.spec.subject import SUBJECT_DEFAULT, default_min_used_pixels, sparse_frame_error, subject_kind
from sprite_gen.util.resample import resize_cell
from sprite_gen.util.console import utf8_streams


def color_distance(left: tuple[int, int, int], right: tuple[int, int, int]) -> float:
    return math.sqrt(sum((left[index] - right[index]) ** 2 for index in range(3)))


def alpha_nonzero_count(image: Image.Image) -> int:
    return sum(image.getchannel("A").histogram()[1:])


def edge_alpha_count(image: Image.Image, margin: int) -> int:
    alpha = image.getchannel("A")
    width, height = image.size
    total = 0
    for box in (
        (0, 0, width, margin),
        (0, height - margin, width, height),
        (0, 0, margin, height),
        (width - margin, 0, width, height),
    ):
        total += sum(alpha.crop(box).histogram()[1:])
    return total


# The sides a subject can leave its frame by — the bottom is the floor it stands on, contact there is expected.
FRAME_SIDES = ("top", "left", "right")
# The drawing's own border (`own_border`): a side the subject covers on its outermost row or column for this share of
# its length. A drawing cut there (a sleeve, hair off the top) covers far more; a strand's tip grazing the edge covers less.
BORDER_MIN_FRACTION = 0.02


def own_border(subject: np.ndarray) -> tuple[list[str], dict[str, int]]:
    """The drawing's own border — (sides, outer_px): the `FRAME_SIDES` whose outermost row or column `subject`, an
    (h, w) bool mask of the subject's pixels, covers for at least BORDER_MIN_FRACTION of the side's length, and the
    pixels it covers on each. `video-frames` accepts subject contact there in every frame of a clip; Breathe's pixel mode
    names it when it refuses a frame pushed off the cell. The rule: docs/video-pipeline.md section 3."""
    h, w = subject.shape
    outer = {"top": int(subject[0].sum()), "left": int(subject[:, 0].sum()), "right": int(subject[:, -1].sum())}
    length = {"top": w, "left": h, "right": h}
    return [s for s in FRAME_SIDES if outer[s] and outer[s] >= BORDER_MIN_FRACTION * length[s]], outer


_KEY_CHANNEL_LIT = 192  # a channel the key saturates
_KEY_CHANNEL_DARK = 64  # a channel the key leaves dark — the one bar `is_key_family` / `is_border_key_candidate` reuse


def _key_channel_split(chroma_key: tuple[int, int, int]) -> tuple[list[int], list[int]]:
    """Which channels the key saturates, and which it leaves dark.

    Depends only on the key, so the whole-image path resolves it once instead of
    per pixel. Degenerate keys — no saturated channel, or no dark one — have no
    tint axis at all and come back as two empty lists; that emptiness is the one
    switch both callers read, and it turns off the unmix and spill passes.
    """
    keyed_channels = [index for index, value in enumerate(chroma_key) if value >= _KEY_CHANNEL_LIT]
    unkeyed_channels = [index for index, value in enumerate(chroma_key) if value < _KEY_CHANNEL_DARK]
    if not keyed_channels or not unkeyed_channels:
        return [], []
    return keyed_channels, unkeyed_channels


def key_tint_score(color: tuple[int, int, int], chroma_key: tuple[int, int, int]) -> float:
    keyed_channels, unkeyed_channels = _key_channel_split(chroma_key)
    if not keyed_channels:
        return 0.0
    keyed_average = sum(color[index] for index in keyed_channels) / len(keyed_channels)
    unkeyed_average = sum(color[index] for index in unkeyed_channels) / len(unkeyed_channels)
    return keyed_average - unkeyed_average



def despill_color(
    color: tuple[int, int, int],
    chroma_key: tuple[int, int, int],
    key_tint: float,
    tint: float,
    *,
    chroma_groups: tuple[list[int], list[int]] | None = None,
) -> tuple[float, tuple[int, int, int]]:
    """Estimate the key fraction of a blend pixel and remove it from the RGB.

    Blend model: observed = (1-k)*subject + k*key. key_tint_score is linear in
    the channels and scores the key itself at `key_tint`, so k = tint/key_tint
    recovers a subject estimate whose own tint score is ~0. Returns the
    subject coverage (1-k) and the despilled color. Opaque full-spill correction
    supplies the declared key's `chroma_groups` to limit chroma gain: recover
    mean brightness but do not magnify channel differences within either group.
    Small colour errors otherwise become strong secondary casts when coverage
    is small. Groups come from the declared key, even if the painted key is dim.
    """
    k = min(tint / key_tint, 1.0)
    coverage = 1.0 - k
    if coverage <= 0:
        return 0.0, (0, 0, 0)
    unmixed = [(color[index] - k * chroma_key[index]) / coverage for index in range(3)]
    if chroma_groups is not None:
        for channels in chroma_groups:
            if not channels:
                continue
            mean = sum(unmixed[index] for index in channels) / len(channels)
            observed_mean = sum(color[index] for index in channels) / len(channels)
            for index in channels:
                # Preserve observed differences, including with a slightly
                # impure painted key; subtracting its channel imbalance here
                # would manufacture another cast in otherwise neutral pixels.
                unmixed[index] = mean + color[index] - observed_mean
    red, green, blue = (min(255, max(0, round(value))) for value in unmixed)
    return coverage, (red, green, blue)


def unmix_key_blend(
    color: tuple[int, int, int],
    alpha: int,
    chroma_key: tuple[int, int, int],
    key_tint: float,
    tint: float,
) -> tuple[int, int, int, int]:
    """Separate a key/subject blend pixel into despilled RGB + partial alpha."""
    coverage, despilled = despill_color(color, chroma_key, key_tint, tint)
    out_alpha = round(alpha * coverage)
    if out_alpha <= 0:
        return (0, 0, 0, 0)
    return (*despilled, out_alpha)


# --- whole-image forms of the two primitives above ---------------------------
# remove_chroma_background asks `color_distance` and `key_tint_score` the same
# question of every pixel, which at 1.5 Mpx a row is where the extraction time
# went. These compute the identical float64 values one array at a time.
#
# "Identical" is the contract, not an aspiration: both quantities start as exact
# integer arithmetic on uint8 channels, and the one float operation in each
# (`math.sqrt`, `int / int`) is IEEE-754 correctly rounded, so the array form
# reproduces the scalar form bit for bit. tests/test_chroma_rcb_byte_identity.py
# holds the scalar side against a frozen pre-vectorization copy.


def _key_distance_field(rgb: np.ndarray, chroma_key: tuple[int, int, int]) -> np.ndarray:
    """`color_distance` for an (H, W, 3) integer array of colors.

    The squared differences accumulate in int64 on purpose. 255**2 * 3 = 195_075
    overflows uint16 as well as uint8, and a wrapped square does not raise — it
    returns a plausible distance for the wrong pixel.
    """
    diff = rgb - np.asarray(chroma_key, dtype=np.int32)
    return np.sqrt((diff * diff).sum(axis=-1, dtype=np.int64).astype(np.float64))


def _key_tint_field(rgb: np.ndarray, keyed_channels: list[int],
                    unkeyed_channels: list[int]) -> np.ndarray:
    """`key_tint_score` for an (H, W, 3) integer array of colors.

    Takes the channel split rather than the key, so the degenerate-key decision
    stays where `_key_channel_split` made it — one answer, read the same way here
    as in the scalar primitive.
    """
    if not keyed_channels:
        return np.zeros(rgb.shape[:2], dtype=np.float64)
    keyed_sum = rgb[..., keyed_channels].sum(axis=-1, dtype=np.int64)
    unkeyed_sum = rgb[..., unkeyed_channels].sum(axis=-1, dtype=np.int64)
    return keyed_sum / len(keyed_channels) - unkeyed_sum / len(unkeyed_channels)


def _key_excess_field(rgb: np.ndarray, keyed_channels: list[int],
                      unkeyed_channels: list[int]) -> np.ndarray:
    """Key hue requires every keyed channel to exceed every other channel.

    Green uses G-max(R,B); magenta uses min(R,B)-G. Unlike the averaged
    tint axis this does not call yellow/cyan green or red/blue magenta.
    """
    return rgb[..., keyed_channels].min(axis=-1) - rgb[..., unkeyed_channels].max(axis=-1)


def _grow_into(seed: np.ndarray, allowed: np.ndarray) -> np.ndarray:
    """Every `allowed` pixel 8-connected to `seed` through `allowed` pixels (seed included)."""
    reached = seed & allowed
    while True:
        grown = _grow_chebyshev(reached) & allowed
        if not (grown & ~reached).any():
            return reached
        reached = grown


def _grow_chebyshev(mask: np.ndarray) -> np.ndarray:
    """One step of 8-connected growth: the 3x3 neighborhood of every set pixel.

    Shifts are explicit slices, not `np.roll`, because roll wraps the far edge
    into the near one and would hand a bottom-row pixel the depth of the top
    row. The two axes are applied in sequence — a 3x3 dilation is separable, and
    Chebyshev distance is exactly what repeating this step counts.
    """
    grown = mask.copy()
    grown[:, 1:] |= mask[:, :-1]
    grown[:, :-1] |= mask[:, 1:]
    spread = grown.copy()
    spread[1:, :] |= grown[:-1, :]
    spread[:-1, :] |= grown[1:, :]
    return spread


# --- background key detection (RGB path) -------------------------------------
# Image models asked for #00FF00 / #FF00FF hand back a slightly different flat
# colour every run (measured 2026-09-11: Grok painted (8, 162, 24) for green).
# Its absolute distance to the pure key was 96.38 — a hair over the 96 hard-cut
# radius — so the whole background survived, while (7, 163, 24) at 95.34 keyed
# out. The rule below reads the *actual* background from the frame borders and,
# when that colour is the declared key's hue family, measures the hard cut from
# it as well. Raising the radius instead would only move the cliff to the next
# darker green; this removes the cliff for any brightness the model picks.
_KEY_FAMILY_MIN_KEYED = _KEY_CHANNEL_DARK  # a keyed channel must at least read as lit (the key split's dark bar)
_KEY_FAMILY_MAX_UNKEYED_RATIO = 0.35  # unkeyed channels stay below this fraction of the dimmest keyed one
_KEY_FAMILY_KEYED_BALANCE = 0.8  # for two-channel keys (magenta) the dimmer keyed channel keeps this share of the brighter
# Border candidate (2026-09-12): Grok paints #FF00FF as (216, 46, 147) / (225, 52, 155) /
# (236, 59, 161) — blue/red ≈ 0.68, under the 0.8 balance — so `is_key_family` said "not
# the key" for a colour that filled the whole border, the detector fell back to the
# declared key, and at ~120 from pure magenta the entire background survived. A flat
# border is already evidence of *background*; the balance rule exists to keep hot pink
# (250, 77, 150) and purple (213, 112, 246) inside the subject alive, and those two fail
# the border rule on a different axis: their unkeyed channel is lit (77, 112 >= 64), the
# painted keys' never is (46..59). So the border rule keeps the hue signature — keyed
# channels lit, unkeyed channels dark and saturated against the *brighter* keyed
# channel — and drops the balance between the keyed channels.
# Leaning green (2026-10-21): the dark bar was set between magentas, whose one unkeyed
# channel is what tells a painted key from hot pink. Green has two, and a green screen
# leans on one of them — the studio chroma-key green #00B140 is (0, 177, 64), blue on the
# bar — so holding every unkeyed channel under the bar refused a whole painted background
# that leans a little further. For a key with two unkeyed channels the darker one keeps
# the bar, and the one the colour leans on only has to stay under half the brightest
# keyed channel: the hue then sits nearer the key than the neighbouring secondary (green
# 120 degrees, cyan 180 and yellow 60, the midpoints 150 and 90). A key with one unkeyed
# channel is unchanged — its darker and leaning channel are the same one, under the bar —
# so hot pink's lit green still refuses it. The lean is evidence about the background that
# leans, so inside the frame it widens only the ball of a painted colour that leans itself
# (`_painted_key_leans`): on a background the rule took before, a leaning-green patch in
# the subject is not the painted colour's and stays. On the border it is read only where
# the rule before it finds no background and the declared key's own cut would leave one
# (`detect_background_key_rgb`): a border that rule took keeps the colour it found there,
# which does not lean, and keys as it did; so does a leaning border the key clears itself.
_BORDER_KEY_MAX_UNKEYED_RATIO = _KEY_FAMILY_MAX_UNKEYED_RATIO  # against the brightest keyed channel, not the dimmest
_BORDER_KEY_MAX_LEAN_RATIO = 0.5  # the unkeyed channel a key leans on stays under half the brightest keyed channel
_KEY_DETECT_CORNER_DIV = 5  # corner patch = width/5 x height/5 (same sampling as the YCbCr path)
_KEY_DETECT_MIN_FRACTION = 0.12  # family share of the samples needed to trust the detection
_KEY_DETECT_BIN_SHIFT = 3  # RGB histogram bin width 8 — the mode bin, never a mean, picks the colour
_KEY_DETECT_LEAN_LEFT_MIN_FRACTION = 0.02  # share of the samples the key's cut must leave by the mode bin to read the lean
_KEY_DETECT_NEIGHBOUR_BINS = 1  # bins either way on each channel that are still the mode bin's background
DEFAULT_KEY_THRESHOLD = 96.0  # `--key-threshold` default; the YCbCr path's decontam geometry reuses it


def is_key_family(color: tuple[int, int, int], chroma_key: tuple[int, int, int]) -> bool:
    """True when `color` is the key's hue at any brightness — a *variant of the key*.

    The *interior* rule: what a pixel with no border evidence has to be before
    it counts as key (the border rule is `is_border_key_candidate`).
    Brightness is free; saturation and hue are not. Every channel the key
    saturates must read as lit (>= 64), the channels the key leaves dark must
    stay under 35% of the dimmest keyed channel, and a two-channel key keeps
    its keyed channels within 20% of each other. (8, 162, 24) and (170, 8, 180)
    are family; hot pink (250, 77, 150), purple (213, 112, 246) and cyan are
    subject colours, not keys. Degenerate keys have no family.
    """
    keyed_channels, unkeyed_channels = _key_channel_split(chroma_key)
    if not keyed_channels:
        return False
    keyed_min = min(color[index] for index in keyed_channels)
    keyed_max = max(color[index] for index in keyed_channels)
    unkeyed_max = max(color[index] for index in unkeyed_channels)
    return (
        keyed_min >= _KEY_FAMILY_MIN_KEYED
        and unkeyed_max <= keyed_min * _KEY_FAMILY_MAX_UNKEYED_RATIO
        and keyed_min >= keyed_max * _KEY_FAMILY_KEYED_BALANCE
    )


def is_border_key_candidate(color: tuple[int, int, int], chroma_key: tuple[int, int, int]) -> bool:
    """True when a colour *found on a flat border* can be the key as the model painted it.

    The border rule — one function for every entry point that classifies the
    border: `detect_background_key_rgb`, `cutout --key auto`, `video-canvas`
    and the `video-frames` edge-contact split. A superset of `is_key_family`:
    everything the interior rule admits, plus colours that carry the key's hue
    *signature* without the keyed channels balancing — every keyed channel lit
    (>= 64), the darkest unkeyed channel dark (< 64, the key split's own bar)
    and under 35% of the *brightest* keyed channel, and the brightest unkeyed
    channel — the one a green screen leans on — under half of it. So Grok's
    (216, 46, 147) magenta is a candidate, and so are greens leaning toward cyan
    or yellow such as (0, 177, 64) and (0, 200, 90); hot pink (250, 77, 150) and
    purple (213, 112, 246) are not (their green channel, magenta's only unkeyed
    one, is lit), nor are ivory and cyan. The interior rule stays
    `is_key_family` — a pixel *inside* the frame has no border evidence.
    """
    keyed_channels, unkeyed_channels = _key_channel_split(chroma_key)
    if not keyed_channels:
        return False
    keyed_min = min(color[index] for index in keyed_channels)
    keyed_max = max(color[index] for index in keyed_channels)
    unkeyed_min = min(color[index] for index in unkeyed_channels)
    unkeyed_max = max(color[index] for index in unkeyed_channels)
    return is_key_family(color, chroma_key) or (
        keyed_min >= _KEY_FAMILY_MIN_KEYED
        and unkeyed_min < _KEY_CHANNEL_DARK
        and unkeyed_min <= keyed_max * _BORDER_KEY_MAX_UNKEYED_RATIO
        and unkeyed_max < keyed_max * _BORDER_KEY_MAX_LEAN_RATIO
    )


def _key_family_field(rgb: np.ndarray, keyed_channels: list[int], unkeyed_channels: list[int]) -> np.ndarray:
    """Vector form of `is_key_family` — same three inequalities, same constants."""
    keyed_min = rgb[..., keyed_channels].min(axis=-1)
    keyed_max = rgb[..., keyed_channels].max(axis=-1)
    unkeyed_max = rgb[..., unkeyed_channels].max(axis=-1)
    return (
        (keyed_min >= _KEY_FAMILY_MIN_KEYED)
        & (unkeyed_max <= keyed_min * _KEY_FAMILY_MAX_UNKEYED_RATIO)
        & (keyed_min >= keyed_max * _KEY_FAMILY_KEYED_BALANCE)
    )


def _border_key_candidate_field(rgb: np.ndarray, keyed_channels: list[int], unkeyed_channels: list[int], *,
                                lean: bool = True) -> np.ndarray:
    """Vector form of `is_border_key_candidate` — same inequalities, same constants.

    `lean=False` holds the brightest unkeyed channel to the darkest one's bars as well (every
    unkeyed channel dark): the signature as a painted colour that does not lean carries it
    (`_painted_key_leans`), which is the border rule as it was before the lean.
    """
    keyed_min = rgb[..., keyed_channels].min(axis=-1)
    keyed_max = rgb[..., keyed_channels].max(axis=-1)
    unkeyed_min = rgb[..., unkeyed_channels].min(axis=-1)
    unkeyed_max = rgb[..., unkeyed_channels].max(axis=-1)
    signature = (
        (keyed_min >= _KEY_FAMILY_MIN_KEYED)
        & (unkeyed_min < _KEY_CHANNEL_DARK)
        & (unkeyed_min <= keyed_max * _BORDER_KEY_MAX_UNKEYED_RATIO)
        & (unkeyed_max < keyed_max * _BORDER_KEY_MAX_LEAN_RATIO)
    )
    if not lean:
        signature &= (unkeyed_max < _KEY_CHANNEL_DARK) & (unkeyed_max <= keyed_max * _BORDER_KEY_MAX_UNKEYED_RATIO)
    return _key_family_field(rgb, keyed_channels, unkeyed_channels) | signature


def _painted_key_leans(painted_key: tuple[int, int, int], keyed_channels: list[int], unkeyed_channels: list[int]) -> bool:
    """Whether the painted colour is the key only through the lean: a green screen leaning toward cyan or yellow.

    The lean is border evidence about *that* background. What its ball claims inside the frame
    (`hard_key_mask`, `subject_window`) and which edge pixels read as leftover background
    (`video-frames`' edge-contact split) lean as far as the painted colour gives them leave to:
    on a background that leans, the colours that lean with it; on one that does not, only the
    signature with every unkeyed channel dark — so a leaning-green patch buried in the subject on
    a background the rule took before the lean stays as it was.

    A colour `detect_background_key_rgb` finds from the candidates before the lean never leans: a
    key with one unkeyed channel has no lean, and with two (green) the floor of a mean of one
    8-wide bin of them is one of them (asserted over every bin of green in
    tests/frames/test_chroma_key_relative.py). So on a border the rule took before the lean, every
    reader of the painted colour reads it as it did.
    """
    rgb = np.asarray([painted_key], dtype=np.int32)
    return bool(_border_key_candidate_field(rgb, keyed_channels, unkeyed_channels)[0]
                and not _border_key_candidate_field(rgb, keyed_channels, unkeyed_channels, lean=False)[0])


def _key_detect_sample_mask(height: int, width: int, top: int = 0, bottom: int | None = None) -> np.ndarray:
    """Corner patches (w/5 x h/5) plus the 1-px border — where the background lives.

    Rows `top` to `bottom` of the (height, width) mask, so an image can be sampled a band
    of rows at a time.
    """
    bottom = height if bottom is None else bottom
    mask = np.zeros((bottom - top, width), dtype=bool)
    if height == 0 or width == 0:
        return mask
    corner_w = width // _KEY_DETECT_CORNER_DIV
    corner_h = height // _KEY_DETECT_CORNER_DIV
    if corner_w < 2:
        corner_w = width
    if corner_h < 2:
        corner_h = height
    rows = np.arange(top, bottom)
    corner_rows = (rows < corner_h) | (rows >= height - corner_h)
    mask[corner_rows, :corner_w] = True
    mask[corner_rows, width - corner_w:] = True
    mask[(rows == 0) | (rows == height - 1), :] = True
    mask[:, 0] = mask[:, -1] = True
    return mask


_KEY_DETECT_BAND_ROWS = 64  # rows sampled at a time: a large still is never one int32 array


def _rgba_rows(image: Image.Image, top: int, bottom: int) -> np.ndarray:
    """Rows `top` to `bottom` of `image` as an RGBA uint8 array, converting only those rows."""
    rows = image.crop((0, top, image.width, bottom))
    return np.asarray(rows if rows.mode == "RGBA" else rows.convert("RGBA"))


def detect_background_key_rgb(
    image: Image.Image, chroma_key: tuple[int, int, int], threshold: float = DEFAULT_KEY_THRESHOLD
) -> tuple[int, int, int]:
    """The flat background colour as the model actually painted it, or the declared key.

    Samples the corner patches and the border, keeps the opaque pixels that
    carry the declared key's hue signature (`is_border_key_candidate` — the
    border rule, which unlike the interior `is_key_family` does not demand the
    keyed channels balance), and — when they make up at
    least 12% of the samples — returns the mean of the most populated 8-wide
    RGB histogram bin among them. The mode, never the mean of everything: a
    handful of antialiased fringe pixels on the border must not drag an
    exact-key background off the key, and a two-cluster border must resolve to
    the dominant cluster, not a midpoint that mattes neither. Otherwise — no
    such background, the subject crowds every border, a degenerate key — the
    declared key comes back unchanged, which keeps `remove_chroma_background`
    byte-identical to its pre-detection behaviour on exact-key backgrounds.

    The lean (`_BORDER_KEY_MAX_LEAN_RATIO`) is read second, and only where it is the
    difference. The candidates the rule admitted before it (`_border_key_candidate_field(...,
    lean=False)`) are counted on their own: when they make up 12% of the samples, the answer
    is their mode bin's mean, byte for byte what the detector returned before the lean (a
    leaning sample in the bin of a background found before would move its mean, and the edge
    of the painted ball with it, past a subject on the radius). Otherwise the samples only the
    lean admits join them, and their mode bin's mean is the answer only where the declared
    key's own cut (`threshold`, the radius the caller keys with) leaves that background: the
    leaning samples farther than `threshold` from the key, in the mode bin or a bin beside it
    (`_KEY_DETECT_NEIGHBOUR_BINS`), make up 2% of the samples
    (`_KEY_DETECT_LEAN_LEFT_MIN_FRACTION`), and the candidates outside those bins stay under
    12%. A leaning border the key clears by itself keeps the key: the leaning colour's ball
    would reach no more of the background, only further into a subject near that colour. So
    does a border with a second key-coloured colour, which may be the subject's (a leaf on the
    edge, another green). The 2% keeps the soft rim where a subject meets an edge of the frame,
    its blend with the background crossing the cut there, from being read as background the
    cut left; a background whose tail past the cut is under 2% of the border keys as before the
    lean, the few pixels past the cut included. Every answer is the one the rule before the lean
    gives or the one it gives with the lean's samples read together.

    The image is read a band of rows at a time (any mode, each band converted to RGBA
    on its own) into a count and a channel sum per bin, so the corners of a large
    still cost a histogram, not an array of samples.
    """
    keyed_channels, unkeyed_channels = _key_channel_split(chroma_key)
    if not keyed_channels:
        return tuple(chroma_key)  # type: ignore[return-value]
    width, height = image.size
    bits = 8 - _KEY_DETECT_BIN_SHIFT
    # one slot per bin, ordered by (R, G, B) bin: the lowest slot is the lowest bin; row 0 holds
    # the candidates the rule admitted before the lean, row 1 the ones only the lean admits, row 2
    # those of row 1 the declared key's cut leaves
    counts = np.zeros((3, 1 << (3 * bits)), dtype=np.int64)
    sums = np.zeros((2, 3, 1 << (3 * bits)), dtype=np.float64)  # integers far below 2**53: exact
    sampled = 0
    for top in range(0, height, _KEY_DETECT_BAND_ROWS):
        bottom = min(height, top + _KEY_DETECT_BAND_ROWS)
        band = _rgba_rows(image, top, bottom)
        sample = _key_detect_sample_mask(height, width, top, bottom) & (band[..., 3] != 0)
        rgb = band[sample][:, :3].astype(np.int32)
        sampled += len(rgb)
        before = _border_key_candidate_field(rgb, keyed_channels, unkeyed_channels, lean=False)
        lean = _border_key_candidate_field(rgb, keyed_channels, unkeyed_channels) & ~before
        left = lean & (_key_distance_field(rgb, chroma_key) > threshold)
        for row, family in enumerate((before, lean, left)):
            colors = rgb[family]
            bins = colors >> _KEY_DETECT_BIN_SHIFT
            slots = (bins[:, 0] << (2 * bits)) | (bins[:, 1] << bits) | bins[:, 2]
            counts[row] += np.bincount(slots, minlength=counts.shape[1])
            if row < 2:  # the samples the cut leaves are only counted
                for channel in range(3):
                    sums[row, channel] += np.bincount(slots, weights=colors[:, channel], minlength=counts.shape[1])
    bar = sampled * _KEY_DETECT_MIN_FRACTION
    if not sampled or counts[:2].sum() < bar:
        return tuple(chroma_key)  # type: ignore[return-value]
    rows = 1 if counts[0].sum() >= bar else 2  # the candidates from before the lean, else with the lean's
    family_counts = counts[:rows].sum(axis=0)
    mode = int(np.argmax(family_counts))  # first max = lowest slot on a tie: deterministic
    if rows == 2:
        # the mode bin and the bins beside it on every channel: the one background the lean may name
        mask = (1 << bits) - 1
        slots = np.arange(counts.shape[1])
        near = np.ones(counts.shape[1], dtype=bool)
        for shift in (2 * bits, bits, 0):
            near &= np.abs(((slots >> shift) & mask) - ((mode >> shift) & mask)) <= _KEY_DETECT_NEIGHBOUR_BINS
        if counts[2][near].sum() < sampled * _KEY_DETECT_LEAN_LEFT_MIN_FRACTION or family_counts[~near].sum() >= bar:
            return tuple(chroma_key)  # type: ignore[return-value]
    members = int(family_counts[mode])
    return tuple(int(sums[:rows, channel, mode].sum()) // members for channel in range(3))  # type: ignore[return-value]


# remove_chroma_background pixel classes, decided once on the source colors.
_KEYED = 0  # erased: transparent input or hard key cut
_SUBJECT = 1  # not key-tinted — never touched
_BLEND_IN_BAND = 2  # key-tinted, within fringe_threshold of the key
_BLEND_OUT_OF_BAND = 3  # key-tinted, farther than fringe_threshold
_IN_BAND_UNMIX_KEY_DEPTH = 2

# A trapped-spill cluster must contain at least one strongly key-tinted pixel
# to be treated. This is the plan's visible-residue detector (every keyed
# channel clears every unkeyed channel by >40): warm subject colors (skin)
# score a marginal tint just above fringe_delta and must not be "corrected".
_SPILL_MIN_TINT = 40.0
# Full correction also admits faint key tints. Auto mode must inspect the
# reference at this same threshold before choosing full correction.
_SPILL_FULL_MIN_TINT = 8.0
DEFAULT_UNMIX_REACH = 4
# The edge decontamination pass after the matte (`sprite_gen.frames.decontam`): "palette" runs the pass and fails loud
# when it cannot; "auto" runs it wherever it applies (a chroma key, a subject interior to learn from) and otherwise
# reports why it did not; "off" leaves the matte as it is.
OFF, AUTO, PALETTE = DECONTAM_MODES = ("off", "auto", "palette")
# The background matting path (`--chroma-mode`, the request's chroma.mode): the RGB engine or chrominance-plane matting.
CHROMA_RGB, CHROMA_YCBCR = CHROMA_MODES = ("rgb", "ycbcr")


def hard_key_mask(source_rgb: np.ndarray, alpha: np.ndarray, chroma_key: tuple[int, int, int],
                  painted_key: tuple[int, int, int], threshold: float) -> tuple[np.ndarray, np.ndarray]:
    """The hard cut: (keyed_mask, key_distance) for an (H, W, 3) int32 source.

    `key_distance` is the distance to the declared key, lowered to the distance to the
    painted colour for the pixels that colour may claim; `keyed_mask` is transparent
    input plus everything within `threshold` of it. One definition for the RGB matte and
    for the decontam pass that runs after either matte.
    """
    keyed_channels, unkeyed_channels = _key_channel_split(chroma_key)
    key_distance = _key_distance_field(source_rgb, chroma_key)
    if painted_key != tuple(chroma_key):
        # The painted colour's authority is border evidence, and a pixel deep
        # inside the frame has none. So its ball erases the *background*: the
        # pixels that carry the key's hue signature themselves, plus whatever
        # else inside the ball touches that keyed region (the antialiased rim
        # of the subject, whose blend with a lit subject colour lifts the
        # unkeyed channel over the signature bar). An isolated patch inside
        # the subject that merely resembles the painted colour is left alone:
        # hot pink (250, 77, 150) sits 46 from Grok's (216, 46, 147) magenta
        # and would otherwise be cut out of the subject. The signature is the
        # one the painted colour carries: the leaning greens only when it leans
        # itself (`_painted_key_leans`). The declared key's ball stays what it
        # always was — a colour ball, position-blind.
        painted_distance = _key_distance_field(source_rgb, painted_key)
        in_ball = painted_distance <= threshold
        lean = _painted_key_leans(painted_key, keyed_channels, unkeyed_channels)
        painted_keyed = in_ball & _border_key_candidate_field(source_rgb, keyed_channels, unkeyed_channels, lean=lean)
        painted_keyed |= in_ball & (key_distance <= threshold)
        painted_keyed = _grow_into(painted_keyed, in_ball)
        key_distance = np.where(painted_keyed, np.minimum(key_distance, painted_distance), key_distance)
    return (alpha == 0) | (key_distance <= threshold), key_distance


_WINDOW_BAND_ROWS = 64  # rows `subject_window` widens to int32 at a time


def subject_window(image: Image.Image, chroma_key: tuple[int, int, int], threshold: float, margin: int,
                   painted_key: tuple[int, int, int] | None = None) -> tuple[int, int, int, int] | None:
    """The box outside which `remove_chroma_background` erases every pixel, grown by `margin`.

    `hard_key_mask` keys, whatever their alpha, every pixel within `threshold` of the
    declared key and, when the painted colour differs, every pixel within `threshold` of
    the painted colour that carries the key's border signature (`is_border_key_candidate`,
    leaning only when the painted colour leans: `_painted_key_leans`).
    Only the other pixels can stay opaque. Returns their bounding box grown by `margin`
    and clipped to the image, as (left, top, right, bottom), or None when there are none
    (the whole image keys out). Pass the painted colour the engine will use.

    Keying the crop instead of the image changes no pixel inside it, provided `margin` is
    at least 1 and the same painted colour, detected on the whole image, is passed as
    `background_key`. Every pixel of the margin is keyed and would seed the painted ball,
    so from any pixel inside, a keyed pixel beyond the crop is never nearer than the
    margin pixel on the way to it: the unmix depth, a fringe band counted on the result,
    and a painted-ball path all come out the same. Spill clusters and the subject count
    lie inside the box. A still that is mostly key, such as a canvas padded for motion
    room, is then keyed at the size of its subject.

    Scanned in bands of rows, each converted to RGBA on its own, so a large image is never
    converted or widened to int32 as a whole.
    """
    keyed_channels, unkeyed_channels = _key_channel_split(chroma_key)
    ball = painted_key is not None and tuple(painted_key) != tuple(chroma_key) and bool(keyed_channels)
    lean = ball and _painted_key_leans(painted_key, keyed_channels, unkeyed_channels)  # type: ignore[arg-type]
    width, height = image.size
    rows = np.zeros(height, dtype=bool)
    cols = np.zeros(width, dtype=bool)
    for top in range(0, height, _WINDOW_BAND_ROWS):
        rgb = _rgba_rows(image, top, min(height, top + _WINDOW_BAND_ROWS))[..., :3].astype(np.int32)
        erased = _key_distance_field(rgb, chroma_key) <= threshold
        if ball:
            erased |= ((_key_distance_field(rgb, painted_key) <= threshold)
                       & _border_key_candidate_field(rgb, keyed_channels, unkeyed_channels, lean=lean))
        rows[top:top + len(rgb)] = ~erased.all(axis=1)
        cols |= ~erased.all(axis=0)
    if not rows.any():
        return None
    ys = np.flatnonzero(rows)
    xs = np.flatnonzero(cols)
    return (max(0, int(xs[0]) - margin), max(0, int(ys[0]) - margin),
            min(width, int(xs[-1]) + 1 + margin), min(height, int(ys[-1]) + 1 + margin))


def key_material_pixels(image: Image.Image, chroma_key: tuple[int, int, int],
                        min_tint: float = _SPILL_MIN_TINT, *, require_hue: bool = False,
                        ignore_fringe: int = 0) -> tuple[int, int]:
    """Opaque pixels that are key-tinted past `min_tint` (the trapped-spill bar), and all
    opaque pixels, of an already keyed RGBA image. A still that has almost none carries no
    key-coloured material of its own.

    The bar is a parameter because the decision and the treatment have to read the same
    one: judging a reference at 40 and then despilling it down to 8 would call a subject
    with a mild green of its own "no key material" and then scrub that green away.
    `require_hue` uses channel excess rather than the mean-channel tint axis;
    `ignore_fringe` discounts dark pixels in that band beside transparency;
    bright key-coloured accents remain material evidence. The denominator stays
    total subject area."""
    material, opaque = key_material_mask(image, chroma_key, min_tint, require_hue=require_hue,
                                         ignore_fringe=ignore_fringe)
    return int(material.sum()), int(opaque.sum())


def key_material_mask(image: Image.Image, chroma_key: tuple[int, int, int],
                      min_tint: float = _SPILL_MIN_TINT, *, require_hue: bool = False,
                      ignore_fringe: int = 0) -> tuple[np.ndarray, np.ndarray]:
    """The pixels `key_material_pixels` counts, and the opaque pixels, as (H, W) masks: the one
    reading of key material, which `video-frames --spill auto` also takes the still's own
    key-coloured colours from (`material_colours`)."""
    keyed_channels, unkeyed_channels = _key_channel_split(chroma_key)
    data = np.asarray(image.convert("RGBA")).astype(np.int32)
    opaque = data[..., 3] > 0
    if not keyed_channels:
        return np.zeros_like(opaque), opaque
    field = _key_excess_field if require_hue else _key_tint_field
    tint = field(data[..., :3], keyed_channels, unkeyed_channels)
    # Discount only dark outline contamination in the matte's unmix band.
    # A bright green/magenta accent is material even when it is thin or on an edge.
    dark_fringe = edge_band(opaque, ignore_fringe) & (data[..., :3].max(axis=-1) < _KEY_CHANNEL_DARK)
    return opaque & ~dark_fringe & (tint > min_tint), opaque


def edge_band(opaque: np.ndarray, reach: int) -> np.ndarray:
    """The pixels within `reach` (Chebyshev) of a pixel that is not opaque, transparency itself included: the band
    the matte's unmix reaches, where a pixel is a blend of the key with the subject."""
    band = ~opaque
    for _ in range(reach):
        band = _grow_chebyshev(band)
    return band


# The colours a still owns as key material, as a set of RGB bins `MATERIAL_BIN` wide each way
# (`material_colours`). A clip renders the same material a little differently from the still
# (its light, the codec's chroma), so the set also holds every bin beside one the still filled.
MATERIAL_BIN = 8
_MATERIAL_BINS = 256 // MATERIAL_BIN


def material_colours(rgb: np.ndarray) -> np.ndarray:
    """The colour set of `rgb` (N, 3): a (32, 32, 32) bool table of the bins they fall in, and
    the bins beside those (one bin each way on every channel, corners included)."""
    filled = np.zeros((_MATERIAL_BINS + 2,) * 3, dtype=bool)
    bins = np.asarray(rgb, dtype=np.int32).reshape(-1, 3) // MATERIAL_BIN + 1
    filled[bins[:, 0], bins[:, 1], bins[:, 2]] = True
    near = np.zeros((_MATERIAL_BINS,) * 3, dtype=bool)
    for dr in (0, 1, 2):
        for dg in (0, 1, 2):
            for db in (0, 1, 2):
                near |= filled[dr:dr + _MATERIAL_BINS, dg:dg + _MATERIAL_BINS, db:db + _MATERIAL_BINS]
    return near


def in_material_colours(rgb: np.ndarray, colours: np.ndarray) -> np.ndarray:
    """Which pixels of `rgb` (..., 3) fall in the colour set `colours` (`material_colours`)."""
    bins = np.asarray(rgb, dtype=np.int32) // MATERIAL_BIN
    return colours[bins[..., 0], bins[..., 1], bins[..., 2]]


@dataclass(frozen=True)
class SpillKeep:
    """What the spill pass keeps under `video-frames --spill reference`: the key colours of the reference still it
    leaves alone (`colours`, a `material_colours` set), and of every other key-tinted pixel's tint all but `amount`,
    the cast the video model laid over the subject (`key_tint_score` units). A colour of the subject's that the cast
    tinted with the rest gets its own colour back; a plain surface it tinted, whose tint is the cast, comes back
    plain."""

    colours: np.ndarray
    amount: float


def trapped_spill(data: np.ndarray, keyed_mask: np.ndarray, chroma_key: tuple[int, int, int],
                  painted_key: tuple[int, int, int], *, fringe_delta: float, spill_max_fraction: float,
                  spill_min_tint: float, spill_require_hue: bool = False, spill_keep: "SpillKeep | None" = None) -> None:
    """The trapped-spill pass of `remove_chroma_background`, on `data` (an (H, W, 4) uint8 RGBA array, changed in
    place) whose `keyed_mask` pixels are the keyed-out background: the one pass a keyed picture's colours go through,
    whether the matte runs before it or the picture was keyed already (`video-loop-spill`, a finished loop's cells,
    whose keyed-out pixels are its transparent ones).

    Trapped-spill despill — generators paint key-colored spill *inside* the
    subject (a green streak buried in crimson hair, key reflections between
    strands) too far from any keyed pixel for depth-based treatment to
    reach. Among the still-tinted pixels left after the passes above, a
    small connected cluster is spill; a large one is intentional key-tinted
    material (the hot-pink seed packet) and stays untouched. Spill keeps its
    alpha — it sits inside opaque subject, so this is color correction, not
    coverage: partial alpha here would punch pinholes through the sprite.
    """
    height, width = data.shape[:2]
    keyed_channels, unkeyed_channels = _key_channel_split(chroma_key)
    key_tint = key_tint_score(painted_key, chroma_key)
    if not (key_tint > 0 and keyed_mask.any() and spill_max_fraction > 0):
        return
    subject_count = int(np.count_nonzero(~keyed_mask))
    spill_limit = max(32, round(subject_count * spill_max_fraction))
    # Re-scored on the *current* colors: the unmix pass above rewrote part of
    # the image, and a pixel it despilled is no longer a spill candidate.
    spill_field = _key_excess_field if spill_require_hue else _key_tint_field
    current_tint = spill_field(data[..., :3].astype(np.int32), keyed_channels, unkeyed_channels)
    # Candidacy and acceptance read the same bar: a cluster can never be accepted
    # below `spill_min_tint`, so admitting only pixels at or above `fringe_delta`
    # would silently keep the lowered bar from reaching anything when it is the
    # smaller of the two.
    candidate_tint = min(fringe_delta, spill_min_tint)
    candidate_mask = (data[..., 3] != 0) & (current_tint >= candidate_tint)
    if spill_keep is not None:
        # A colour the still owns as key material is the subject's, not spill (`material_colours`).
        candidate_mask &= ~in_material_colours(data[..., :3], spill_keep.colours)
    candidates = np.flatnonzero(candidate_mask.reshape(-1))
    tints_left: dict[int, float] = dict(
        zip(candidates.tolist(), current_tint.reshape(-1)[candidates].tolist())
    )
    visited: set[int] = set()
    for start in tints_left:
        if start in visited:
            continue
        stack = [start]
        visited.add(start)
        cluster = []
        while stack:
            index = stack.pop()
            cluster.append(index)
            x = index % width
            y = index // width
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    if 0 <= x + dx < width and 0 <= y + dy < height:
                        neighbor = (y + dy) * width + (x + dx)
                        if neighbor in tints_left and neighbor not in visited:
                            visited.add(neighbor)
                            stack.append(neighbor)
        if len(cluster) > spill_limit:
            continue
        if max(tints_left[index] for index in cluster) <= spill_min_tint:
            continue
        for index in cluster:
            x = index % width
            y = index // width
            red, green, blue, alpha = (int(value) for value in data[y, x])
            color = (red, green, blue)
            # Hue excess decides *whether* this is spill. It is nonlinear
            # and cannot estimate a blend fraction: G-max(R,B) drives G
            # to the larger channel, turning a slight blue bias into cyan.
            # Use the linear tint axis for unmixing and bound the gain on
            # the remaining chroma when treating opaque full-spill pixels.
            tint = key_tint_score(color, chroma_key) if spill_require_hue else tints_left[index]
            if spill_keep is not None:
                tint = min(tint, spill_keep.amount)  # the cast, and no more: what is left is the subject's
            coverage, despilled = despill_color(
                color, painted_key, key_tint, tint,
                chroma_groups=(keyed_channels, unkeyed_channels) if spill_require_hue else None,
            )
            if coverage > 0:
                data[y, x] = (*despilled, alpha)


def remove_chroma_background(
    image: Image.Image,
    chroma_key: tuple[int, int, int],
    threshold: float,
    fringe_threshold: float,
    fringe_delta: float,
    *,
    unmix_reach: int = DEFAULT_UNMIX_REACH,
    spill_max_fraction: float = 0.005,
    spill_min_tint: float = _SPILL_MIN_TINT,
    spill_require_hue: bool = False,
    spill_keep: SpillKeep | None = None,
    background_key: tuple[int, int, int] | None = None,
    decontam: str = OFF,
    decontam_fit: str = "still",
    decontam_palette: dict[str, Any] | None = None,
    decontam_stats: dict[str, Any] | None = None,
    decontam_edge_band: int = 0,
    decontam_history: dict[str, Any] | None = None,
    decontam_not_subject: np.ndarray | None = None,
) -> Image.Image:
    """Key `chroma_key` out of `image` (hard cut + soft-alpha fringe unmix + trapped-spill despill).

    `spill_keep` (`SpillKeep`): the colours the spill pass leaves alone, and the most tint it takes off any other
    pixel; None (the default) leaves every tinted pixel a candidate, its whole tint taken off.

    `background_key`: the background colour as actually painted. None (the
    default) detects it from the borders with `detect_background_key_rgb`, at this
    call's `threshold`;
    passing `chroma_key` itself pins the single-key behaviour (the frozen
    byte-identity gate does that).

    `decontam="palette"` re-explains the edge afterwards with the subject's own
    colours (`sprite_gen.frames.decontam`; "auto" does so where it applies and reports
    why not elsewhere); "off" (the default) returns exactly what the passes above produce. `decontam_stats`, when given, receives what
    that pass did; `decontam_palette` reuses a palette learned elsewhere,
    `decontam_edge_band` keeps the frame edge as the matte left it (`decontaminate`'s `edge_band`),
    `decontam_history` is a clip's record of its last frame for the video fit (`decontaminate`'s `history`),
    and `decontam_not_subject` the pixels a palette is learned without (`decontaminate`'s `not_subject`).
    """
    if decontam != OFF:
        from sprite_gen.frames import decontam as decontam_module
        decontam_module.validate(decontam, decontam_fit)
    rgba = image.convert("RGBA")
    width, height = rgba.size
    data = np.array(rgba, dtype=np.uint8)  # (H, W, 4); written back at the end
    source_rgb = data[..., :3].astype(np.int32)
    source_alpha = data[..., 3].copy() if decontam != OFF else None  # coverage decontam may give back
    keyed_channels, unkeyed_channels = _key_channel_split(chroma_key)
    unseen = 255

    # The background as painted. Distances are taken to the declared key *and*
    # to the detected family colour and the smaller one wins, so an exact-key
    # background reproduces the single-key result bit for bit while a darker or
    # paler key of the same hue is cut from where it actually sits. The blend
    # model (despill / unmix) also mixes against the painted colour — that is
    # the colour the antialiased fringe was actually blended with. Which
    # channels count as "keyed" stays a property of the declared key.
    painted_key = (
        detect_background_key_rgb(rgba, chroma_key, threshold)
        if background_key is None
        else (int(background_key[0]), int(background_key[1]), int(background_key[2]))
    )

    # Classification, decided on the source colors before anything is erased.
    # np.select takes the first condition that holds, so the condlist order below
    # *is* the if/elif order it replaces — swapping the subject and in-band rows
    # changes the output wherever both hold at once (a wide --fringe-key-threshold
    # makes that reachable, and the gate has a case for it).
    keyed_mask, key_distance = hard_key_mask(source_rgb, data[..., 3], chroma_key, painted_key, threshold)
    source_tint = _key_tint_field(source_rgb, keyed_channels, unkeyed_channels)
    classes = np.select(
        [keyed_mask, source_tint < fringe_delta, key_distance <= fringe_threshold],
        [_KEYED, _SUBJECT, _BLEND_IN_BAND],
        default=_BLEND_OUT_OF_BAND,
    ).astype(np.uint8)
    data[keyed_mask] = 0

    depths = np.full((height, width), unseen, dtype=np.uint8)  # chebyshev distance to keyed region
    depths[keyed_mask] = 0

    key_tint = key_tint_score(painted_key, chroma_key)
    max_reach = min(unseen - 1, unmix_reach if key_tint > 0 else 0)

    # Geometric distance to the nearest keyed-out pixel — outer background
    # *and* interior holes (hair gaps) alike. This walk is not blocked by
    # subject pixels, so an isolated key blend locked inside subject material
    # still gets a depth. Growing the keyed set one ring at a time numbers the
    # rings in the order a breadth-first walk would reach them.
    frontier = keyed_mask
    reached = keyed_mask
    depth = 0
    while frontier.any() and depth < max_reach:
        depth += 1
        frontier = _grow_chebyshev(frontier) & ~reached
        depths[frontier] = depth
        reached = reached | frontier

    # Soft-alpha unmix — binary erase cannot represent antialiased coverage.
    # Any key-tinted pixel within unmix_reach of the keyed region is separated
    # into despilled RGB + partial alpha instead:
    #   - out-of-band blends always (they are too subject-heavy to erase);
    #   - in-band blends only within the AA band nearest the key. Deeper
    #     key-tinted material stays byte-identical (v1.10.1 guardrail).
    # Only the selection is vectorized. The pixels that survive it are the AA
    # fringe — a thin minority — so the blend itself stays on the scalar
    # primitives that despill_color and unmix_key_blend already own.
    if key_tint > 0 and unmix_reach > 0:
        in_reach = (depths > 0) & (depths <= min(unmix_reach, unseen))
        unmixable = in_reach & (
            ((classes == _BLEND_IN_BAND) & (depths <= _IN_BAND_UNMIX_KEY_DEPTH))
            | (classes == _BLEND_OUT_OF_BAND)
        )
        rows, cols = np.nonzero(unmixable)
        for y, x in zip(rows.tolist(), cols.tolist()):
            red, green, blue, alpha = (int(value) for value in data[y, x])
            color = (red, green, blue)
            out_red, out_green, out_blue, out_alpha = unmix_key_blend(
                color, alpha, painted_key, key_tint, key_tint_score(color, chroma_key)
            )
            # The scalar path wrote this through `pixels[x, y] = (...)`, and PIL
            # clamped every channel to 0..255 on the way in. A uint8 array does
            # not — it raises — so the clamp has to be restored here or the
            # rewrite changes behavior instead of just its speed.
            #
            # Exactly one channel needs it. The three color channels leave
            # `despill_color` already squeezed by its own `min(255, max(0, …))`,
            # and re-clamping them here would put that bound in two places; the
            # alpha is the one value nothing bounds, because `coverage` exceeds
            # 1 whenever `tint` is negative (reachable with `--fringe-delta < 0`)
            # and `round(alpha * coverage)` then lands above `alpha`. It cannot
            # go the other way: `unmix_key_blend` returns a fully transparent
            # pixel for `out_alpha <= 0`, so the only unbounded direction is up.
            # Both premises are asserted in tests/test_chroma_rcb_byte_identity.py.
            data[y, x] = (out_red, out_green, out_blue, min(255, out_alpha))

    trapped_spill(data, keyed_mask, chroma_key, painted_key, fringe_delta=fringe_delta, spill_max_fraction=spill_max_fraction,
                  spill_min_tint=spill_min_tint, spill_require_hue=spill_require_hue, spill_keep=spill_keep)
    if decontam != OFF:
        data, stats = decontam_module.decontaminate(source_rgb, data, keyed_mask, chroma_key, fit=decontam_fit,
                                                    alpha_depth=unmix_reach, palette=decontam_palette, mode=decontam,
                                                    source_alpha=source_alpha, edge_band=decontam_edge_band,
                                                    history=decontam_history, not_subject=decontam_not_subject)
        if decontam_stats is not None:
            decontam_stats.update(stats)
    # Back into the converted copy rather than a fresh Image.fromarray, so the
    # returned image keeps the mode, size and `info` (icc profile, dpi) that
    # `convert` carried over from the caller's image.
    rgba.frombytes(data.tobytes())
    return rgba


# --- YCbCr chrominance matting (opt-in) --------------------------------------
# Port of the chrominance-plane matting from perfectpixel-studio
# (https://github.com/gykim80/perfectpixel-studio, internal/sprite/chroma.go),
# Copyright Andrew Kim (gykim80), MIT License. See NOTICE.
#
# The default path above classifies pixels by RGB distance to the key, so
# background shading and JPEG 4:2:0 chroma subsampling can push background
# pixels past the erase radius and leave fringe. This path drops luma entirely
# and separates on the CbCr plane: shading moves Y, not CbCr, so the key stays
# one tight chroma cluster. Selected with request `chroma.mode: "ycbcr"` or
# `--chroma-mode ycbcr`; the default "rgb" path stays byte-identical.

_YCC_CHROMA_IN = 24.0  # CbCr distance at/below → fully transparent (key)
_YCC_CHROMA_OUT = 72.0  # CbCr distance at/above → fully opaque (subject)
_YCC_DESPILL_BAND = 100.0  # despill pixels whose CbCr distance is inside this
_YCC_DESPILL_SCALE = 0.92  # despill strength (key-direction chroma suppression)
_YCC_FLOOD_TOL = 88.0  # border flood fill background tolerance (CbCr, lenient)
_YCC_ALPHA_EMPTY = 10  # alpha at/below counts as an empty pixel
_YCC_KEY_RESIDUE_DIST = 55.0  # residue metric radius around the declared key
_YCC_KEY_BIAS_FRACTION = 0.12  # declared-key border share that overrides the mode
_YCC_REMATTE_OPAQUE_FRAC = 0.60  # opaque-ratio spike → key likely mis-detected
_YCC_REMATTE_RESIDUE_FRAC = 0.025  # declared-key residue spike → matting incomplete


def achromatic_key(colour: tuple[int, int, int]) -> bool:
    """Whether `colour` has no chroma the CbCr matte can key: it sits within `_YCC_CHROMA_IN` of the
    neutral point (Cb = Cr = 128), where every white, grey and black pixel sits, so a matte against it
    erases the subject's own whites, greys and outlines outright and the border flood takes the rest.
    One judgment: the matte never keys on such a reading of the borders
    (`remove_chroma_background_ycbcr`), and `gen.chroma.key_transparent` refuses a background read so."""
    _, cb, cr = rgb_to_ycc(*colour)
    return math.hypot(cb - 128.0, cr - 128.0) <= _YCC_CHROMA_IN


def rgb_to_ycc(red: int, green: int, blue: int) -> tuple[float, float, float]:
    """BT.601 YCbCr, 8-bit range, chroma centered on 128."""
    luma = 0.299 * red + 0.587 * green + 0.114 * blue
    return luma, (blue - luma) * 0.564 + 128.0, (red - luma) * 0.713 + 128.0


def _u8(value: float) -> int:
    if value <= 0:
        return 0
    if value >= 255:
        return 255
    return int(value + 0.5)


def ycc_to_rgb(luma: float, cb: float, cr: float) -> tuple[int, int, int]:
    return (
        _u8(luma + 1.402 * (cr - 128.0)),
        _u8(luma - 0.344136 * (cb - 128.0) - 0.714136 * (cr - 128.0)),
        _u8(luma + 1.772 * (cb - 128.0)),
    )


def smoothstep(edge0: float, edge1: float, x: float) -> float:
    """Hermite 0→1 transition (soft matte edge feathering)."""
    if edge1 <= edge0:
        return 0.0
    t = (x - edge0) / (edge1 - edge0)
    t = 0.0 if t < 0.0 else 1.0 if t > 1.0 else t
    return t * t * (3.0 - 2.0 * t)


def detect_background_key_ycc(
    image: Image.Image, declared_key: tuple[int, int, int]
) -> tuple[int, int, int]:
    """Estimate the background key from corner patches + thin borders.

    Mode of a quantized CbCr histogram — never a mean: a mean drifts on
    gradient/compression noise, the mode locks onto the dominant chroma
    cluster. Wide poses (walk cycles) touch the borders and can crowd the
    histogram with subject colors, so when a sufficient share of the samples
    sits in the declared key's chroma family, that cluster wins outright
    (the original biases toward its always-magenta key the same way).
    """
    rgba = image if image.mode == "RGBA" else image.convert("RGBA")
    width, height = rgba.size
    if width == 0 or height == 0:
        return declared_key
    pixels = rgba.load()
    _, declared_cb, declared_cr = rgb_to_ycc(*declared_key)
    bins: dict[int, list[int]] = {}
    total = 0
    key_family = [0, 0, 0, 0]  # count, sum r, sum g, sum b

    def visit(x: int, y: int) -> None:
        nonlocal total
        red, green, blue = pixels[x, y][:3]
        total += 1
        _, cb, cr = rgb_to_ycc(red, green, blue)
        if math.hypot(cb - declared_cb, cr - declared_cr) < _YCC_KEY_RESIDUE_DIST:
            key_family[0] += 1
            key_family[1] += red
            key_family[2] += green
            key_family[3] += blue
        slot = (int(cb) >> 3 << 6) | (int(cr) >> 3)
        acc = bins.get(slot)
        if acc is None:
            acc = [0, 0, 0, 0]
            bins[slot] = acc
        acc[0] += 1
        acc[1] += red
        acc[2] += green
        acc[3] += blue

    corner_w, corner_h = width // 5, height // 5
    if corner_w < 2:
        corner_w = width
    if corner_h < 2:
        corner_h = height
    for x0, y0, x1, y1 in (
        (0, 0, corner_w, corner_h),
        (width - corner_w, 0, width, corner_h),
        (0, height - corner_h, corner_w, height),
        (width - corner_w, height - corner_h, width, height),
    ):
        for y in range(y0, y1):
            for x in range(x0, x1):
                visit(x, y)
    for x in range(width):
        visit(x, 0)
        visit(x, height - 1)
    for y in range(height):
        visit(0, y)
        visit(width - 1, y)

    if total > 0 and key_family[0] * 100 >= total * int(_YCC_KEY_BIAS_FRACTION * 100):
        count = key_family[0]
        return (key_family[1] // count, key_family[2] // count, key_family[3] // count)
    best = max(bins.values(), key=lambda acc: acc[0], default=None)
    if best is None or best[0] == 0:
        return declared_key
    return (best[1] // best[0], best[2] // best[0], best[3] // best[0])


def _flood_clear_background_ycc(out: Image.Image, source: Image.Image, key_cb: float, key_cr: float) -> None:
    """4-connected flood fill from the borders clearing key-chroma pixels.

    Connectivity is what preserves the subject: an interior pixel whose chroma
    happens to sit near the key (isolated highlight, gem) never connects to
    the border and survives; a gradient/noisy background the soft matte could
    not fully erase is border-connected and gets cleared.
    """
    width, height = source.size
    if width < 3 or height < 3:
        return
    src_pixels = source.load()
    visited = bytearray(width * height)
    stack: list[int] = []
    # floodable(rgb) 는 픽셀값의 순수 함수 (키·톨은 고정) — 색값으로 메모이즈하면
    # 지배적인 단색 배경의 float 판정(rgb→ycc, hypot)을 색당 한 번만 돈다. 판정
    # 결과가 동일하므로 방문 집합·클리어 결과가 **바이트 동일**하다.
    flood_cache: dict[tuple[int, int, int], bool] = {}

    def push(x: int, y: int) -> None:
        position = y * width + x
        if visited[position]:
            return
        rgb = src_pixels[x, y][:3]
        ok = flood_cache.get(rgb)
        if ok is None:
            _, cb, cr = rgb_to_ycc(rgb[0], rgb[1], rgb[2])
            ok = math.hypot(cb - key_cb, cr - key_cr) <= _YCC_FLOOD_TOL
            flood_cache[rgb] = ok
        if ok:
            visited[position] = 1
            stack.append(position)

    for x in range(width):
        push(x, 0)
        push(x, height - 1)
    for y in range(height):
        push(0, y)
        push(width - 1, y)
    # 클리어 대상 = 방문 집합과 정확히 동일 (모든 방문 픽셀이 정확히 한 번 pop 되어
    # 알파 0 이 된다). 그래서 루프에서 픽셀별로 지우지 않고 방문 집합만 확정한 뒤
    # 마지막에 PIL 마스크로 한 번에 지운다 — RGB 불변, ~90만 PixelAccess 왕복 제거.
    while stack:
        position = stack.pop()
        x, y = position % width, position // width
        if x > 0:
            push(x - 1, y)
        if x < width - 1:
            push(x + 1, y)
        if y > 0:
            push(x, y - 1)
        if y < height - 1:
            push(x, y + 1)
    # 방문 집합을 마스크로 알파만 0 으로 (RGB 불변). 원본의 픽셀별 클리어와 동일 결과.
    # visited 는 0/1 → 하드 마스크로 쓰려면 0/255 로 (paste 마스크는 알파 블렌드).
    clear_mask = Image.frombuffer("L", (width, height), bytes(visited), "raw", "L", 0, 1)
    clear_mask = clear_mask.point(lambda v: 255 if v else 0)
    alpha = out.getchannel("A")
    alpha.paste(0, mask=clear_mask)
    out.putalpha(alpha)


def _matte_ycc(source: Image.Image, key: tuple[int, int, int]) -> tuple[Image.Image, float]:
    """Soft-matte `source` against `key` on the CbCr plane.

    Returns the matted RGBA image and its opaque-pixel fraction (the
    self-diagnostic input: a mis-detected key erases the subject instead of
    the background and the fraction spikes).
    """
    width, height = source.size
    out = Image.new("RGBA", source.size, (0, 0, 0, 0))
    _, key_cb, key_cr = rgb_to_ycc(*key)
    key_vb, key_vr = key_cb - 128.0, key_cr - 128.0
    key_len = math.hypot(key_vb, key_vr)
    # 핫스팟 (상태당 추출의 ~1/3, 1280×720 전 픽셀). 매트 출력은 픽셀값 (r,g,b) 의
    # 순수 함수(키는 고정) — 크로마 배경 스프라이트는 고유색이 적어 색값으로
    # 메모이즈하면 같은 float 연산을 색당 한 번만 돈다. 산술은 **바이트 동일**.
    # 캐시값: (despill 후 r, g, b, coverage). coverage<=0 이면 원본과 같이 건너뛴다.
    cache: dict[tuple[int, int, int], tuple[int, int, int, float]] = {}
    out_data = [(0, 0, 0, 0)] * (width * height)
    src = list(source.getdata())
    for i, px in enumerate(src):
        alpha = px[3]
        if alpha == 0:
            continue
        rgb = (px[0], px[1], px[2])
        hit = cache.get(rgb)
        if hit is None:
            red, green, blue = rgb
            luma, cb, cr = rgb_to_ycc(red, green, blue)
            dist = math.hypot(cb - key_cb, cr - key_cr)
            coverage = smoothstep(_YCC_CHROMA_IN, _YCC_CHROMA_OUT, dist)
            if coverage <= 0:
                hit = (0, 0, 0, coverage)
            else:
                if key_len > 1 and dist < _YCC_DESPILL_BAND:
                    # Despill: subtract only the key-direction chroma component —
                    # colors orthogonal to the key keep their saturation.
                    pixel_vb, pixel_vr = cb - 128.0, cr - 128.0
                    proj = (pixel_vb * key_vb + pixel_vr * key_vr) / key_len
                    if proj > 0:
                        weight = smoothstep(0.0, 1.0, (_YCC_DESPILL_BAND - dist) / _YCC_DESPILL_BAND) * _YCC_DESPILL_SCALE
                        cb = 128.0 + (pixel_vb - key_vb / key_len * proj * weight)
                        cr = 128.0 + (pixel_vr - key_vr / key_len * proj * weight)
                        red, green, blue = ycc_to_rgb(luma, cb, cr)
                hit = (red, green, blue, coverage)
            cache[rgb] = hit
        cov = hit[3]
        if cov <= 0:
            continue
        out_data[i] = (hit[0], hit[1], hit[2], int(alpha * cov))
    out.putdata(out_data)
    _flood_clear_background_ycc(out, source, key_cb, key_cr)
    opaque = sum(out.getchannel("A").histogram()[_YCC_ALPHA_EMPTY + 1 :])
    frac = opaque / (width * height) if width and height else 0.0
    return out, frac


def key_residue_fraction_ycc(image: Image.Image, key: tuple[int, int, int]) -> float:
    """Fraction of pixels still opaque within the key's chroma family.

    Symptom metric for "the matte did not finish removing the background".
    """
    width, height = image.size
    if not width or not height:
        return 0.0
    _, key_cb, key_cr = rgb_to_ycc(*key)
    pixels = image.load()
    count = 0
    for y in range(height):
        for x in range(width):
            red, green, blue, alpha = pixels[x, y]
            if alpha <= _YCC_ALPHA_EMPTY:
                continue
            _, cb, cr = rgb_to_ycc(red, green, blue)
            if math.hypot(cb - key_cb, cr - key_cr) < _YCC_KEY_RESIDUE_DIST:
                count += 1
    return count / (width * height)


def _neighbour_code(op: Image.Image) -> Image.Image:
    """`op` (1 where opaque, 0 elsewhere) as one code per pixel: op*16 plus how many of its eight
    neighbours are opaque (outside the image counts as clear)."""
    width, height = op.size
    # PIL 네이티브 스텐실 — 8이웃 불투명 카운트를 시프트-합으로 벡터화한다 (핫스팟:
    # 상태당 추출의 ~17%, 1280×720 전체 순회). 정수 논리(임계 비교·이웃 카운트)라
    # 픽셀 루프와 **바이트 동일**하며, numpy 없이 pillow 만으로 된다.
    # 1px zero-pad 후 8방향 크롭으로 이웃을 꺼내 합산 (경계 밖 = 0, 정수 덧셈은 순서 무관).
    padded = Image.new("L", (width + 2, height + 2), 0)
    padded.paste(op, (1, 1))
    neighbors = None
    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1),
                   (-1, -1), (1, -1), (-1, 1), (1, 1)):
        shifted = padded.crop((1 + dx, 1 + dy, 1 + dx + width, 1 + dy + height))
        neighbors = shifted if neighbors is None else ImageChops.add(neighbors, shifted)
    # combined = op*16 + neighbors (둘 다 작아 24 이하) → 단일 LUT 로 마스크를 분리한다.
    return ImageChops.add(op.point(lambda v: v * 16), neighbors)


def _dots(code: Image.Image) -> Image.Image:
    return code.point(lambda v: 255 if (v >> 4) == 1 and (v & 15) == 0 else 0)


def isolated_dots(op: Image.Image) -> Image.Image:
    """The lone pixels of `op` (an L mask, 1 where opaque): 255 where a pixel is opaque and none of
    its eight neighbours is — one touching another only at a corner is joined to it. One judgment:
    the YCbCr matte's cleanup erases a matte's dots by it (`_cleanup_alpha_ycc`), and `pixel-draw`'s
    G5 counts a grid's stray pixels by it."""
    return _dots(_neighbour_code(op))


def _cleanup_alpha_ycc(image: Image.Image) -> None:
    """Remove fully isolated opaque dots and fill nearly-enclosed pinholes.

    Decisions are made on an alpha snapshot so the pass cannot cascade; soft
    matte edges are untouched (only 0-neighbor dots — `isolated_dots` — and
    ≥7-neighbor holes).
    """
    width, height = image.size
    if width < 3 or height < 3:
        return
    alpha = image.getchannel("A")
    # op: 불투명 마스크 (0/1) — before 스냅샷과 같은 기준 (> EMPTY).
    op = alpha.point(lambda a: 1 if a > _YCC_ALPHA_EMPTY else 0)
    combined = _neighbour_code(op)
    clear_mask = _dots(combined)
    fill_mask = combined.point(lambda v: 255 if (v >> 4) == 0 and (v & 15) >= 7 else 0)
    # 원본은 알파만 바꾼다 (RGB 불변) — 스냅샷에서 시작해 두 disjoint 마스크만 덮어쓴다.
    new_alpha = alpha.copy()
    new_alpha.paste(0, mask=clear_mask)
    new_alpha.paste(255, mask=fill_mask)
    image.putalpha(new_alpha)


def remove_chroma_background_ycbcr(
    image: Image.Image,
    chroma_key: tuple[int, int, int],
    warnings: list[str] | None = None,
    *,
    decontam: str = OFF,
    decontam_fit: str = "still",
    decontam_palette: dict[str, Any] | None = None,
    decontam_stats: dict[str, Any] | None = None,
) -> Image.Image:
    """Chrominance-plane matting with self-diagnostic pure-key rematte.

    Pipeline: detect the background key from the borders (CbCr histogram
    mode), soft-matte + despill + border flood fill, then check the two
    mis-detection symptoms — opaque-fraction spike (subject erased instead of
    background) and declared-key residue spike (background survived). Either
    symptom triggers a rematte with the declared pure key; the better result
    wins and the fallback is reported through `warnings` (observable, never
    silent).

    `decontam="palette"` then re-explains the edge exactly as the RGB path does,
    over this matte's output; its geometry is the RGB path's hard cut at the
    default `--key-threshold`, so both mattes share one definition of the edge.
    """
    if decontam != OFF:
        from sprite_gen.frames import decontam as decontam_module
        decontam_module.validate(decontam, decontam_fit)

    def note(message: str) -> None:
        if warnings is not None:
            warnings.append(message)
        print(f"[chroma-ycbcr] {message}", file=sys.stderr)

    rgba = image.convert("RGBA")
    detected = detect_background_key_ycc(rgba, chroma_key)
    out, opaque_frac = _matte_ycc(rgba, detected)
    residue = key_residue_fraction_ycc(out, chroma_key)
    used_declared = detected == tuple(chroma_key)

    if not used_declared and (
        opaque_frac > _YCC_REMATTE_OPAQUE_FRAC or residue > _YCC_REMATTE_RESIDUE_FRAC
    ):
        retry, retry_frac = _matte_ycc(rgba, chroma_key)
        retry_residue = key_residue_fraction_ycc(retry, chroma_key)
        better_frac = retry_frac < opaque_frac - 0.03 and retry_frac > 0.02
        less_residue = retry_residue < residue
        if (better_frac or less_residue) and retry_frac > 0.02:
            note(
                f"detected key {detected} rejected (opaque {opaque_frac:.3f}, "
                f"residue {residue:.4f}) — rematted with declared key {tuple(chroma_key)}"
            )
            out, opaque_frac, residue = retry, retry_frac, retry_residue
            used_declared = True

    if not used_declared and achromatic_key(detected):
        # A white, grey or black border reading is no key on the CbCr plane: keyed
        # on, it erases every neutral pixel of the subject, and its residue against
        # the declared key reads as clean as any — so it never wins: the declared key.
        note(f"detected key {detected} has no chroma — rematted with declared key {tuple(chroma_key)}")
        out, _ = _matte_ycc(rgba, chroma_key)
        used_declared = True

    if not used_declared:
        # Detected key outside the declared key's chroma family (a dark or
        # off-hue border mis-read): also try the declared pure key, keep the cleaner.
        _, detected_cb, detected_cr = rgb_to_ycc(*detected)
        _, declared_cb, declared_cr = rgb_to_ycc(*chroma_key)
        if math.hypot(detected_cb - declared_cb, detected_cr - declared_cr) > _YCC_KEY_RESIDUE_DIST:
            retry, retry_frac = _matte_ycc(rgba, chroma_key)
            if retry_frac > 0.02 and key_residue_fraction_ycc(retry, chroma_key) < residue:
                note(
                    f"detected key {detected} outside declared key family — "
                    f"rematted with declared key {tuple(chroma_key)}"
                )
                out = retry

    _cleanup_alpha_ycc(out)
    if decontam != OFF:
        source = np.array(rgba, dtype=np.uint8)
        source_rgb = source[..., :3].astype(np.int32)
        painted = detect_background_key_rgb(rgba, chroma_key, DEFAULT_KEY_THRESHOLD)
        keyed_mask, _ = hard_key_mask(source_rgb, source[..., 3], chroma_key, painted, DEFAULT_KEY_THRESHOLD)
        data, stats = decontam_module.decontaminate(source_rgb, np.array(out, dtype=np.uint8), keyed_mask, chroma_key,
                                                    fit=decontam_fit, alpha_depth=DEFAULT_UNMIX_REACH,
                                                    palette=decontam_palette, mode=decontam,
                                                    source_alpha=source[..., 3])
        if decontam_stats is not None:
            decontam_stats.update(stats)
        out.frombytes(data.tobytes())
    return out


def connected_components(image: Image.Image) -> list[dict[str, Any]]:
    alpha = image.getchannel("A")
    width, height = image.size
    data = alpha.tobytes()
    visited = bytearray(width * height)
    components: list[dict[str, Any]] = []

    for start, alpha_value in enumerate(data):
        if alpha_value <= 16 or visited[start]:
            continue
        stack = [start]
        visited[start] = 1
        pixels: list[int] = []
        min_x = width
        min_y = height
        max_x = 0
        max_y = 0

        while stack:
            current = stack.pop()
            pixels.append(current)
            x = current % width
            y = current // width
            min_x = min(min_x, x)
            min_y = min(min_y, y)
            max_x = max(max_x, x)
            max_y = max(max_y, y)

            for neighbor in (current - 1, current + 1, current - width, current + width):
                if neighbor < 0 or neighbor >= len(data) or visited[neighbor]:
                    continue
                nx = neighbor % width
                if abs(nx - x) > 1:
                    continue
                if data[neighbor] > 16:
                    visited[neighbor] = 1
                    stack.append(neighbor)

        components.append(
            {
                "pixels": pixels,
                "area": len(pixels),
                "bbox": (min_x, min_y, max_x + 1, max_y + 1),
                "center_x": (min_x + max_x + 1) / 2,
            }
        )
    return components


def component_group_image(source: Image.Image, components: list[dict[str, Any]], padding: int = 4) -> Image.Image:
    width, height = source.size
    min_x = max(0, min(component["bbox"][0] for component in components) - padding)
    min_y = max(0, min(component["bbox"][1] for component in components) - padding)
    max_x = min(width, max(component["bbox"][2] for component in components) + padding)
    max_y = min(height, max(component["bbox"][3] for component in components) + padding)
    output = Image.new("RGBA", (max_x - min_x, max_y - min_y), (0, 0, 0, 0))
    source_pixels = source.load()
    output_pixels = output.load()
    for component in components:
        for pixel_index in component["pixels"]:
            x = pixel_index % width
            y = pixel_index // width
            output_pixels[x - min_x, y - min_y] = source_pixels[x, y]
    return output


def cell_geometry(cell: dict[str, Any]) -> tuple[int, int, int, int]:
    width = int(cell.get("width", cell.get("size", 0)))
    height = int(cell.get("height", cell.get("size", 0)))
    safe_margin_x = int(cell.get("safe_margin_x", cell.get("safe_margin", 0)))
    safe_margin_y = int(cell.get("safe_margin_y", cell.get("safe_margin", 0)))
    if width <= 0 or height <= 0:
        raise SystemExit("cell width/height must be positive in sprite-request.json")
    return width, height, safe_margin_x, safe_margin_y


def safe_area_fit(sizes: list[tuple[int, int]], cell_width: int, cell_height: int, safe_margin_x: int,
                  safe_margin_y: int, scale: int = 1) -> dict[str, Any]:
    """셀에 들어갈 프레임 크기(논리 픽셀 `(w, h)`, `scale` = 논리 1칸의 셀 픽셀 수)의 안전영역 판정.

    물리캡 = 가로는 칸 너비, 세로는 칸 높이에서 바닥 여백 하나를 뺀 것(바닥 줄에 선 프레임이 가진
    줄들). 넘으면 `over` — 경고, 리롤 후보. 안전영역(사방 여백 안)은 넘었지만 물리캡 이내면 `soft` —
    여백 침범, 리롤 대상 아님, 정보성 알림만 (maintainer 확정 2026-07-14). 실패는 없다.
    `over`/`soft` 는 `sizes` 의 인덱스. 판정은 여기 하나다 — 픽셀 스냅(아래 `_snap_strip`)과
    `pixel-draw` 의 G8(`sprite_gen/gen/pixel_gates.py`)이 같이 부른다."""
    cap_w = max(1, cell_width // scale)
    cap_h = max(1, (cell_height - safe_margin_y) // scale)
    safe_w = max(1, (cell_width - safe_margin_x * 2) // scale)
    safe_h = max(1, (cell_height - safe_margin_y * 2) // scale)
    over = [i for i, (w, h) in enumerate(sizes) if w > cap_w or h > cap_h]
    soft = [i for i, (w, h) in enumerate(sizes) if (w > safe_w or h > safe_h) and w <= cap_w and h <= cap_h]
    return {"cap": [cap_w, cap_h], "safe": [safe_w, safe_h], "over": over, "soft": soft}


# align_x "alpha-centroid" 는 perfectpixel-studio internal/sprite/extract.go 이식
# (github.com/gykim80/perfectpixel-studio, MIT). bbox 중심 정렬은 팔/무기가 뻗은
# 프레임에서 면적이 큰 몸통을 반대로 밀어 재생 시 좌우 지터를 만들고, 알파 가중
# 무게중심 cx=Σ(x·α)/Σα 는 몸통이 지배해 축이 안정된다. α ≤ 10 은 소프트 매팅
# 프린지로 보고 무게에서 제외한다 (원본 alphaThreshold 와 동일).
ALPHA_CENTROID_MIN_ALPHA = 10


def _alpha_centroid_x(sprite: Image.Image, bottom_fraction: float = 1.0, min_alpha: int = 0) -> float:
    alpha = sprite.getchannel("A")
    width, height = sprite.size
    pixels = alpha.load()
    y_start = max(0, height - max(2, round(height * bottom_fraction)))
    total = 0
    weighted = 0.0
    for y in range(y_start, height):
        for x in range(width):
            value = pixels[x, y]
            if value > min_alpha:
                total += value
                weighted += value * (x + 0.5)
    if total == 0 and bottom_fraction < 1.0:
        return _alpha_centroid_x(sprite, 1.0, min_alpha)
    return (weighted / total) if total else width / 2.0


def _anchor_x(sprite: Image.Image, align_x: str) -> float:
    """The x of `sprite` (cropped to its bbox) that `fit_to_cell` puts on the cell's centre line."""
    if align_x == "foot-centroid":
        return _alpha_centroid_x(sprite, 0.2)
    if align_x == "centroid":
        return _alpha_centroid_x(sprite)
    if align_x == "alpha-centroid":
        return _alpha_centroid_x(sprite, 1.0, ALPHA_CENTROID_MIN_ALPHA)
    return sprite.width / 2.0


def fit_scale(sprites: list[Image.Image], cell_width: int, cell_height: int, safe_margin_x: int,
              safe_margin_y: int, align_x: str) -> float:
    """The one scale (at most 1) at which every sprite, cropped to its bbox and placed with its anchor
    (`_anchor_x`) on the cell's centre line, stays inside the safe area: the reach on either side of the
    anchor within half the safe width, the height within the safe height. A frame alone is a row of one.
    With `bbox-center` the reach is half the width, so this is the safe width over the widest frame."""
    half = max(0.5, cell_width / 2.0 - safe_margin_x)
    max_height = max(1, cell_height - safe_margin_y * 2)
    scale = 1.0
    for sprite in sprites:
        anchor = _anchor_x(sprite, align_x)
        scale = min(scale, half / max(anchor, sprite.width - anchor, 0.5), max_height / sprite.height)
    return scale


def _alpha_centroid_row_left(frame: Image.Image, cell_width: int, scale: int) -> int:
    # 픽셀 언페이크 행 경로의 프레임별 가로 배치 (align_x: alpha-centroid 전용).
    # 행 union 공동 left 는 register_row_frames 의 정합 잔차가 그대로 지터로
    # 남는다 — perfectpixel 방식대로 프레임마다 무게중심을 셀 중앙에 앉힌다.
    # NEAREST xN 업스케일은 논리 픽셀 중심 (x+0.5) 을 scale·(x+0.5) 로 보내므로
    # 논리 해상도에서 잰 무게중심에 scale 을 곱하면 리샘플 없이 정확하다.
    left = round(cell_width / 2.0 - scale * _alpha_centroid_x(frame, 1.0, ALPHA_CENTROID_MIN_ALPHA))
    left = max(0, min(cell_width - frame.width * scale, left))
    return left - left % scale  # 논리 픽셀 격자 스냅 (flip 대칭 보존)


def _kcentroid_downscale(sprite: Image.Image, target_width: int, target_height: int, detail_bias: bool = False) -> Image.Image:
    # Astropulse kCentroid-style pixel-art downscale: each output pixel takes the
    # centroid of the dominant 2-means color cluster of its source block, so dark
    # outlines survive instead of being averaged away (LANCZOS) or arbitrarily
    # sampled (NEAREST when the target grid does not match the art's pixel grid).
    source = sprite.convert("RGBA")
    source_width, source_height = source.size
    src = source.load()
    output = Image.new("RGBA", (target_width, target_height), (0, 0, 0, 0))
    out = output.load()
    for oy in range(target_height):
        y0 = oy * source_height // target_height
        y1 = max(y0 + 1, (oy + 1) * source_height // target_height)
        for ox in range(target_width):
            x0 = ox * source_width // target_width
            x1 = max(x0 + 1, (ox + 1) * source_width // target_width)
            block = [src[x, y] for y in range(y0, y1) for x in range(x0, x1)]
            opaque = [p for p in block if p[3] >= 128]
            if len(opaque) * 2 < len(block):
                continue
            if len(opaque) == 1:
                out[ox, oy] = opaque[0]
                continue
            color = _dominant_block_color(opaque, detail_bias)
            alpha_value = sum(p[3] for p in opaque) // len(opaque)
            out[ox, oy] = (color[0], color[1], color[2], alpha_value)
    return output


def fit_to_cell(
    image: Image.Image,
    cell_width: int,
    cell_height: int,
    safe_margin_x: int,
    safe_margin_y: int,
    fit: dict[str, Any] | None = None,
    *,
    scale: float | None = None,
) -> Image.Image:
    # `fit` comes from sprite-request.json ("fit" object):
    #   resample: "lanczos" (default) | "nearest" | "kcentroid" — kcentroid is the
    #             pixel-art downscale that keeps 1px dark outlines readable
    #   align_x:  "foot-centroid" (default) | "centroid" | "alpha-centroid" |
    #             "bbox-center" —
    #             foot-centroid anchors on the bottom 20% alpha (the legs), so
    #             trailing hair/capes do not pull the body off the cell axis
    #             (critical for runtime horizontal flip); alpha-centroid is the
    #             perfectpixel-studio port — full alpha-weighted centroid that
    #             ignores soft-matte fringe (α ≤ 10), and in the pixel unfake
    #             row path it is applied per frame instead of the row union
    #   align_y:  "bottom" (default) | "center" — bottom pins feet to a shared baseline
    # 2026-07-04 (maintainer): 기본값을 foot-centroid/bottom 으로 승격 — 프레임 간
    # "무게감"(발밑 기준선)이 기본으로 잡혀야 한다. pixel_unfake 경로와 동일 기본.
    fit = fit or {}
    resample_name = str(fit.get("resample", "lanczos")).lower()
    align_x = str(fit.get("align_x", "foot-centroid")).lower()
    align_y = str(fit.get("align_y", "bottom")).lower()
    bbox = image.getbbox()
    target = Image.new("RGBA", (cell_width, cell_height), (0, 0, 0, 0))
    if bbox is None:
        return target
    sprite = image.crop(bbox)
    if scale is None:
        scale = fit_scale([sprite], cell_width, cell_height, safe_margin_x, safe_margin_y, align_x)
    if scale != 1.0:
        new_size = (max(1, round(sprite.width * scale)), max(1, round(sprite.height * scale)))
        if resample_name == "kcentroid":
            sprite = _kcentroid_downscale(sprite, new_size[0], new_size[1])
        elif resample_name == "nearest":
            sprite = sprite.resize(new_size, Image.Resampling.NEAREST)
        else:
            # "lanczos" names the smooth shrink: LANCZOS coverage, colour mixed apart from it
            # (resize_cell). LANCZOS over the keyed RGBA itself drew a light rim and key tint
            # at the edge that the frame did not have.
            sprite = resize_cell(sprite, new_size)
        cropped = sprite.getbbox()
        if cropped is not None:
            sprite = sprite.crop(cropped)
    if align_x in ("foot-centroid", "centroid", "alpha-centroid"):
        left = round(cell_width / 2.0 - _anchor_x(sprite, align_x))
        left = max(0, min(cell_width - sprite.width, left))
    else:
        left = (cell_width - sprite.width) // 2
    if align_y == "bottom":
        top = max(0, cell_height - safe_margin_y - sprite.height)
    else:
        top = (cell_height - sprite.height) // 2
    target.alpha_composite(sprite, (left, top))
    return target


# --- pixel unfake pipeline (fit.pixel_unfake) -----------------------------
# unfake.js/pixeldetector 계열 접근: ① runs 기반으로 생성물의 논리 픽셀 pitch 검출
# ② 에지 히스토그램으로 격자 위상(offset) 정렬 ③ 격자 단위 dominant-color 스냅
# 다운스케일(진짜 해상도 복원) ④ 런 전체 공유 팔레트 양자화 + 알파 이진화
# ⑤ 정수배 NEAREST 업스케일로 셀 배치. 비정수 리샘플이 전혀 없어 픽셀이 깨지지 않는다.


def _edge_histograms(image: Image.Image) -> tuple[list[int], list[int], int, int]:
    """Color-transition edge counts indexed by x (vertical edges) and y
    (horizontal edges). AA ramps register near the true block boundary, so the
    boundary position signal survives anti-aliasing."""
    pixels = image.convert("RGBA").load()
    width, height = image.size
    col_edges = [0] * width
    row_edges = [0] * height
    for y in range(0, height, 2):
        for x in range(1, width):
            a = pixels[x, y]
            b = pixels[x - 1, y]
            if abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2]) + abs(a[3] - b[3]) > 96:
                col_edges[x] += 1
    for x in range(0, width, 2):
        for y in range(1, height):
            a = pixels[x, y]
            b = pixels[x, y - 1]
            if abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2]) + abs(a[3] - b[3]) > 96:
                row_edges[y] += 1
    return col_edges, row_edges, width, height


def detect_pixel_pitch(strip: Image.Image, max_pitch: int = 48) -> int:
    """True pixel-block pitch via edge-to-gridline alignment scoring.

    이전 구현(같은 색 런 길이 최빈값)은 AA 가장자리·블록 내부 질감이 만드는
    2px 런에 지배당해 큰 블록(~16px)을 놓치고 항상 2 를 내놨다 — 그 결과
    그리드 비정렬 축소로 이웃 픽셀이 섞여 뭉개졌다 (2026-07-05 사고).
    새 방식: 후보 피치 p 와 위상마다 "색 경계가 그리드선 ±w 안에 모이는
    비율"에서 우연 기대치 (그 창이 덮는 잉여류 수)/p 를 뺀 점수의 argmax.
    작은 p 가 공짜로 이기는 문제를 우연 보정이 막는다. 확신 없으면 1(스냅 안 함)로
    관측 가능하게 떨어진다.

    창 폭 w 는 모든 p 에 동일하다. 예전에는 `w = 1 if p >= 8 else 0` 이라
    p>=8 에서만 창이 열렸고, 그 결과 참 피치(>=8)의 우연 기대치가 3/p 로
    부풀어 창 없는 약수(p<8)에게 졌다 — k=8,10,12,14 에서 정확히 k/2 를
    반환하던 원인 (합성 정답 테스트 test_pitch_ground_truth 로 고정).
    창이 p 를 넘어 잉여류를 중복 합산하지 않도록 잉여류는 집합으로 센다."""
    image = strip.convert("RGBA")
    col_edges, row_edges, width, height = _edge_histograms(image)

    # 단순 argmax — 진짜 피치의 약수(p=7 vs 14)는 우연 기대치 |잉여류|/p 가
    # 커서 자동으로 밀린다. 최고점이 문턱(0.2) 미만이면 그리드 확신 없음 →
    # 1(스냅 안 함)로 관측 가능하게 폴백.
    best_pitch, best_score = 1, 0.2
    for p in range(2, max_pitch + 1):
        score = _axis_int_score(col_edges, p) + _axis_int_score(row_edges, p)
        if score > best_score:
            best_pitch, best_score = p, score
    return best_pitch


def _axis_int_score(edges: list[int], p: int, w: int = 1) -> float:
    """정수 피치 p 의 축별 점수 = (그리드선 ±w 에 모인 엣지 비율) − 우연 기대치.

    창 폭 w 는 모든 p 에 동일하고, 창이 덮는 잉여류는 집합으로 세어 중복 합산하지 않는다.
    """
    total = sum(edges) or 1
    best = 0.0
    for phase in range(p):
        residues = {(phase + offset) % p for offset in range(-w, w + 1)}
        hit = sum(sum(edges[r::p]) for r in residues)
        score = hit / total - len(residues) / p
        if score > best:
            best = score
    return best


def _axis_int_seed(edges: list[int], max_pitch: int = 48) -> int:
    """한 축만 보고 고른 정수 피치 씨앗. 확신 없으면 1."""
    best_pitch, best_score = 1, 0.1
    for p in range(2, max_pitch + 1):
        score = _axis_int_score(edges, p)
        if score > best_score:
            best_pitch, best_score = p, score
    return best_pitch


def _axis_refine(edges: list[int], pitch: float, w: float = 1.0, bin_step: float = 0.25) -> tuple[float, float]:
    """소수 피치 p 에서 최적 위상과 그 점수. 잉여류를 히스토그램으로 접어 O(nnz + p/step).

    정수 격자만 볼 수 있던 예전에는 참 피치 17.24 를 17 로 반올림했고, 그 0.24 가
    스프라이트 폭을 가로지르며 누적돼(23칸이면 5.5px) 셀 경계가 블록 한가운데를
    지났다. 작은 디테일은 두 셀에 반씩 걸려 평균에 먹혔다.
    """
    total = sum(edges) or 1
    bins = max(4, int(round(pitch / bin_step)))
    hist = [0] * bins
    for x, count in enumerate(edges):
        if count:
            hist[int((x % pitch) / pitch * bins) % bins] += count
    span = min(bins, max(1, int(round((2 * w) / pitch * bins)) + 1))
    chance = min(1.0, span / bins)
    doubled = hist + hist
    window = sum(doubled[:span])
    best_score, best_bin = window / total - chance, 0
    for start in range(1, bins):
        window += doubled[start + span - 1] - doubled[start - 1]
        score = window / total - chance
        if score > best_score:
            best_score, best_bin = score, start
    # 창의 기하학적 중심이 아니라 창 안 엣지의 가중 무게중심을 쓴다. 중심을 쓰면
    # 엣지가 한 bin 에 몰린 완전 정렬 격자에서도 위상이 반창(=w) 만큼 밀렸다.
    weight = sum(doubled[best_bin : best_bin + span])
    if weight:
        centre = sum((best_bin + k) * doubled[best_bin + k] for k in range(span)) / weight
    else:
        centre = best_bin + (span - 1) / 2.0
    return best_score, (centre % bins) / bins * pitch


def detect_pixel_grid(
    strip: Image.Image, max_pitch: int = 48
) -> tuple[tuple[float, float], tuple[float, float]]:
    """참 픽셀 격자 = ((가로 피치, 세로 피치), (가로 위상, 세로 위상)). 전부 소수.

    AI 가 그린 도트는 블록 폭이 정수로 떨어지지 않는다 (주인공 base = 17.24px).
    측정은 소수로 하고, 스냅 결과(논리 픽셀 수)는 정수로 떨어진다.

    **피치는 축마다 다를 수 있다.** 생성물이 비균등 비율로 리스케일되면 가로 블록과 세로 블록의
    크기가 어긋난다 (주인공 chibi 베이스: 가로 30.38 / 세로 30.92). 한 피치를 두 축에
    강제하면 한 축이 통째로 미끄러진다 — 실측 가로 정렬률 11.7% (축별로 재면 75.7%).

    격자 확신이 없으면 ((1.0, 1.0), (0,0)) — 스냅하지 않는다.
    """
    image = strip.convert("RGBA")
    combined = detect_pixel_pitch(image, max_pitch)
    if combined <= 1:
        return (1.0, 1.0), (0.0, 0.0)
    col_edges, row_edges, _, _ = _edge_histograms(image)

    half_span, step = 0.75, 0.02
    span = int(round(half_span / step))

    def refine(edges: list[int]) -> tuple[float, float]:
        # 씨앗 후보 = 축별 씨앗 + 두 축 합산 씨앗.
        # - 축별만 쓰면: 한 축의 정수 검출이 노이즈에 흔들려 약수(참 17.24 -> 씨앗 9)로 빠진다.
        # - 합산만 쓰면: 가로 24 / 세로 30 처럼 축마다 블록이 다른 그림에서 한 축의 참값이
        #   ±0.75 정밀화 창 밖에 놓인다.
        # 둘 다 후보로 두고 점수로 고르면 두 실패가 모두 막힌다.
        axis_seed = _axis_int_seed(edges, max_pitch)
        candidates = {float(s) for s in (axis_seed, combined) if s >= 2}
        if not candidates:
            return 1.0, 0.0
        # 정수 씨앗은 참 피치의 정수배를 집을 수 있다 (참 16.5 -> 씨앗 33: 33 간격선은
        # 엣지의 절반만 물지만, 정수만 보면 16 도 17 도 어긋나서 33 이 이긴다).
        # 그래서 씨앗의 약수들도 후보로 함께 정밀화하고 점수로 고른다.
        seeds = sorted(candidates | {s / d for s in candidates for d in (2, 3) if s / d >= 2.0})
        best = (-1.0, float(max(candidates)), 0.0)
        for centre in seeds:
            # centre 자체가 반드시 샘플에 들어가도록 대칭으로 훑는다 (예전엔 15.99/16.01 만 봐서
            # 정확히 정수인 격자에서도 소수로 빗나갔다).
            for i in range(-span, span + 1):
                pitch = centre + i * step
                if pitch < 2.0 or pitch > max_pitch:
                    continue
                score, phase = _axis_refine(edges, pitch)
                if score > best[0] + 1e-9:
                    best = (score, pitch, phase)
        return best[1], best[2]

    pitch_x, phase_x = refine(col_edges)
    pitch_y, phase_y = refine(row_edges)

    # 축별 피치는 서로 크게 다를 수 없다. 비균등 리스케일이어도 실측 차이는 2% 수준이다
    # (chibi 베이스: 30.38 / 30.92). 한 축이 다른 축의 1.5배를 넘게 벗어나면 그 축의
    # 검출이 무너진 것이다 — 엣지가 적은 축(균일한 세로 막대가 화면을 채우는 carry 포즈 등)에서
    # 참 피치의 약수가 이겨 3.00 같은 값이 나왔다 (down_carry_walk, 참값 9).
    # 엣지 총량이 많은 축을 신뢰해 양쪽에 쓴다. 조용히 고치지 않고 축 하나를 버렸음을 남긴다.
    lo, hi = sorted((pitch_x, pitch_y))
    if lo >= 2.0 and hi / lo > 1.5:
        if sum(col_edges) >= sum(row_edges):
            pitch_y = pitch_x
        else:
            pitch_x = pitch_y

    return (pitch_x, pitch_y), (phase_x, phase_y)


# --- run-length pitch estimator (perfectpixel-studio unfake 이식) ------------
# detect_pixel_grid(경계 히스토그램)의 세컨드 오피니언. 추정 전용 — 스냅 경로는
# 이 값을 절대 쓰지 않는다. 두 추정기가 벌어지면 경고로만 표면화한다.

RUNLEN_ALPHA_THRESHOLD = 10  # perfectpixel alphaThreshold — 소프트 매팅 프린지 제외
RUNLEN_RGB_TOLERANCE = 12  # perfectpixel nearRGB tol — AA 미세 노이즈는 같은 색
RUNLEN_MIN_RUNS = 32  # 축 전체 런이 이보다 적으면 추정 포기 (사진/노이즈)
RUNLEN_MODE_SHARE = 0.5  # 최빈값 ±1 창이 가중 질량의 절반 미만이면 확신 없음


def _runlen_axis_estimate(pixels, outer: int, inner: int, horizontal: bool, cap: int) -> float:
    """한 축의 동일색 런 길이 히스토그램 → 가중 최빈값의 소수 추정. 확신 없으면 1.0.

    짧은 런(AA 잔재·질감)이 개수로는 항상 많으므로 원본과 같이 run 길이로 가중한다
    (hist[s]·s). AI 도트의 블록 폭은 정수로 안 떨어지므로 최빈값 하나가 아니라
    ±1 창의 가중 무게중심을 쓴다 — 참 피치 30.56 이면 30/31 런이 44:56 으로 섞여
    나오고, 그 무게중심이 소수 피치를 복원한다.
    """
    hist = [0] * (cap + 2)
    for o in range(0, outer, 2):
        prev = pixels[0, o] if horizontal else pixels[o, 0]
        run = 1
        for i in range(1, inner):
            cur = pixels[i, o] if horizontal else pixels[o, i]
            if (cur[3] <= RUNLEN_ALPHA_THRESHOLD and prev[3] <= RUNLEN_ALPHA_THRESHOLD) or (
                cur[3] > RUNLEN_ALPHA_THRESHOLD
                and prev[3] > RUNLEN_ALPHA_THRESHOLD
                and abs(cur[0] - prev[0]) <= RUNLEN_RGB_TOLERANCE
                and abs(cur[1] - prev[1]) <= RUNLEN_RGB_TOLERANCE
                and abs(cur[2] - prev[2]) <= RUNLEN_RGB_TOLERANCE
            ):
                run += 1
            else:
                if 2 <= run <= cap:
                    hist[run] += 1
                run = 1
            prev = cur
        if 2 <= run <= cap:
            hist[run] += 1
    if sum(hist) < RUNLEN_MIN_RUNS:
        return 1.0
    weighted = [count * length for length, count in enumerate(hist)]
    mode = max(range(2, cap + 1), key=weighted.__getitem__)
    lo, hi = max(2, mode - 1), min(cap, mode + 1)
    window = sum(weighted[lo : hi + 1])
    if not weighted[mode]:
        return 1.0
    # 확신 게이트: 최빈값의 고조파 패밀리(k·mode ±1)가 가중 질량의 절반은 차지해야
    # 한다. 인접 논리 픽셀이 같은 색이면 런이 2·mode, 3·mode 로 늘어나므로 고조파는
    # 최빈값을 반박하는 게 아니라 지지하는 증거다 (실측: synthetic_fixture_a down_idle 은
    # 11 과 함께 22~23, 34~35 에 질량이 실린다). 패밀리 밖에 질량 절반이 흩어져
    # 있으면 블록 구조 확신이 없는 것 — 1.0 으로 관측 가능하게 포기한다.
    family = 0
    for k in range(1, cap // mode + 2):
        centre = k * mode
        family += sum(weighted[max(2, centre - k) : min(cap, centre + k) + 1])
    if family < sum(weighted) * RUNLEN_MODE_SHARE:
        return 1.0
    return sum(length * weighted[length] for length in range(lo, hi + 1)) / window


def estimate_pixel_grid_runlen(strip: Image.Image, max_pitch: int = 48) -> tuple[float, float]:
    """동일색 런 길이 최빈값으로 축별 피치를 추정한다 — 추정 전용 세컨드 오피니언.

    perfectpixel-studio internal/sprite/pixelize.go 의 unfake(DetectPixelScale)
    이식 (MIT — NOTICE 표기). 원본은 수평/수직 런을 한 히스토그램에 합치지만,
    우리 목적은 detect_pixel_grid 의 축 붕괴 방어라 축별로 분리해 센다 — 회귀:
    주인공 컴포넌트에서 y 피치가 x 값(29.52)으로 붕괴, 실측 30.56. 붕괴
    메커니즘은 정수 씨앗 로터리 실패(참 소수 피치가 어떤 씨앗의 ±0.75 정밀화 창에도
    안 들어감)라 경계 히스토그램 안에서는 자기 진단이 안 된다. 런 길이는 완전히
    다른 신호(경계 위치가 아니라 경계 사이 거리)라 세컨드 오피니언이 된다.

    확신 없는 축은 1.0 — 런 수 부족(RUNLEN_MIN_RUNS), 최빈값 창 질량 미달
    (RUNLEN_MODE_SHARE), 32px 미만 이미지 전부 관측 가능하게 포기한다.
    """
    image = strip.convert("RGBA")
    width, height = image.size
    if width < 32 or height < 32:
        return (1.0, 1.0)
    cap = min(max_pitch, min(width, height) // 8)
    if cap < 2:
        return (1.0, 1.0)
    pixels = image.load()
    return (
        _runlen_axis_estimate(pixels, height, width, True, cap),
        _runlen_axis_estimate(pixels, width, height, False, cap),
    )


def crosscheck_pitch_runlen(
    grid_pitch: tuple[float, float],
    runlen_pitch: tuple[float, float],
    axis_tolerance: float = 0.12,
    ratio_tolerance: float = 0.02,
) -> list[str]:
    """detect_pixel_grid vs 런길이 추정의 교차검증. 이견은 경고 문자열 목록으로.

    추정 전용 — 어느 값도 바꾸지 않는다. 자동 교체 금지: 어느 쪽이 맞는지는
    사람이/상위 게이트가 판단한다 (No Silent Fallback).

    runlen 의 오차 모델이 규칙 모양을 정한다: AA 가 런 양끝을 갉아먹으므로 runlen 은
    참 피치를 **한쪽(하향)으로만** 빗나간다 — 픽셀 단위 절대 바이어스라 작은 피치일수록
    상대 오차가 커진다 (실측: 피치 30 에서 −0.8px≈3%, 피치 9 에서 −2px≈20%).

    - 약수 오검출 (runlen 이 grid 보다 훨씬 큼): grid 가 참 피치의 약수로 떨어진 것
      (참 29.5 를 14.73 으로). runlen 은 과대추정하지 않으므로 슬랙 2px 만 두면 된다.
    - 배수/고조파 오검출 (grid 가 runlen 보다 훨씬 큼): grid 가 참 피치의 배수·고조파에
      낚인 것. runlen 하향 바이어스(≤3px) 를 슬랙으로 흡수한 뒤에도 크게 남으면 경고.
    - 축비(y/x) 불일치: 축 붕괴 (y 가 x 값으로). 회귀의 축차는 3.5%(29.52 vs 30.56)라
      축별 오차로는 임계 밑에 숨는다. AA 하향 바이어스의 공통 성분은 비율에서
      상쇄되지만(실측: 붕괴 신호 2.8%, 건강한 검출의 비 오차 0.7%), 축별 편차는
      남는다 — 편차는 절대량(서브픽셀, 축당 ~±0.35px)이라 비율 노이즈가 ~0.7/피치 로
      작은 피치에서 커진다 (synthetic_fixture_a 실측: 8~15px 대역에서 3~9% 드리프트가 흔함,
      진위 판별 불가). 그래서 0.7/피치 를 하한 슬랙으로 둔다: 히어로 스케일(30px)의
      실붕괴 신호(2.8%)는 임계(2.4%) 위, 소피치 대역의 판별 불가 드리프트는 밑.
    """
    notes: list[str] = []
    for name, grid, runlen in (
        ("x", grid_pitch[0], runlen_pitch[0]),
        ("y", grid_pitch[1], runlen_pitch[1]),
    ):
        if grid < 2.0 or runlen < 2.0:
            continue
        if runlen - grid > max(axis_tolerance * grid, 2.0):
            notes.append(
                f"pitch crosscheck: run-length mode estimates {name}={runlen:.2f} but grid "
                f"detection returned {name}={grid:.2f} — likely a divisor misdetection"
            )
        elif grid - runlen > axis_tolerance * grid + 3.0:
            notes.append(
                f"pitch crosscheck: run-length mode estimates {name}={runlen:.2f} but grid "
                f"detection returned {name}={grid:.2f} — likely a multiple/harmonic misdetection"
            )
    if min(*grid_pitch, *runlen_pitch) >= 2.0:
        grid_ratio = grid_pitch[1] / grid_pitch[0]
        runlen_ratio = runlen_pitch[1] / runlen_pitch[0]
        drift = abs(runlen_ratio / grid_ratio - 1.0)
        if drift > max(ratio_tolerance, 0.7 / min(grid_pitch)):
            notes.append(
                f"pitch crosscheck: axis ratio y/x disagrees — run-length {runlen_ratio:.3f} vs "
                f"grid {grid_ratio:.3f} ({drift:.1%}); one axis may have collapsed to the other"
            )
    return notes



# 임계값 t = ⌊평균⌋ 별 바이트 변환표. `_LE_KEEP[t]` 는 `v ≤ t` 를 그대로 두고 그 위를
# 0 으로 접어 `sum()` 이 곧 `S_lo` 가 되게 하고, `_LE_ONES[t]` 는 같은 조건을 1/0 으로
# 접어 `sum()` 이 `C_lo` 가 되게 한다 (`_grid_score_edges` 의 정수 정식화).
_LE_KEEP: list[bytes] = [bytes(range(t + 1)) + bytes(255 - t) for t in range(256)]
_LE_ONES: list[bytes] = [b"\x01" * (t + 1) + b"\x00" * (255 - t) for t in range(256)]


def _grid_rows(component: Image.Image) -> tuple[list[list[int]], list[bytes]]:
    """행별 불투명 픽셀 색인 — (행별 x 좌표 오름차순, 그 픽셀들의 RGB 를 이어붙인 bytes).

    채점은 셀 안의 불투명 픽셀만 본다. 격자 위상이 바뀌어도 이 색인은 그대로이므로
    컴포넌트당 한 번만 만들어 `_best_phase` 의 위상 스캔 전체가 공유한다. 압축해 두면
    셀 픽셀 수집이 파이썬 픽셀 루프가 아니라 **bytes 슬라이스**가 된다.
    """
    if component.mode != "RGBA":
        # 알파로 걸러 낸다 — 채널 수가 다르면 `row[3::4]` 가 조용히 엉뚱한 바이트를 읽는다.
        raise ValueError(f"_grid_rows expects an RGBA component, got {component.mode!r}")
    w, h = component.width, component.height
    data = component.tobytes()  # RGBA, 행 우선
    row_pos: list[list[int]] = []
    row_rgb: list[bytes] = []
    for y in range(h):
        base = y * w * 4
        row = data[base:base + w * 4]
        alpha = row[3::4]
        # 알파 128 = 이 모듈 전역의 불투명 판정 관례다 (extract.py 안 15곳이 같은 리터럴을
        # 쓴다). 이 함수만 이름 붙인 상수로 빼면 SSoT 가 반쯤만 옮겨져 더 나빠지므로,
        # 통일은 모듈 전체를 한 번에 바꾸는 별도 작업으로 둔다 (plan Notes).
        pos = [x for x in range(w) if alpha[x] >= 128]
        row_pos.append(pos)
        row_rgb.append(b"".join(row[4 * x:4 * x + 3] for x in pos))
    return row_pos, row_rgb


def _grid_row_splits(row_pos: list[list[int]], xs: tuple[int, ...] | list[int],
                     w: int) -> list[list[int]]:
    """행마다 x 절단선이 압축 색인의 어느 인덱스에 떨어지는지 (셀 픽셀 슬라이스 경계).

    x 분할은 6종 정도만 나오는데 격자는 36종이라, 분할별로 한 번 구해 두면 셀마다
    `bisect` 를 다시 돌리지 않는다.
    """
    cuts = [min(e, w) for e in xs]
    out: list[list[int]] = []
    for pos in row_pos:
        lo = 0
        idx = []
        for cut in cuts:
            lo = bisect_left(pos, cut, lo)
            idx.append(lo)
        out.append(idx)
    return out


def _grid_uniformity(component: Image.Image, pitch: tuple[float, float],
                     phase: tuple[float, float]) -> float:
    """격자 가설의 셀 내부 색 분산 (낮을수록 진짜 격자). 불투명 픽셀만, 셀 크기 가중.

    위상 스캔은 이 함수를 거치지 않는다 — `_best_phase` 는 행 색인을 한 번 만들어
    `_grid_score_edges` 를 직접 부른다. 여기는 단발 채점(`arbitrate_pitch` 의 진단)
    전용이라 색인을 주입받을 자리가 없다.
    """
    w, h = component.width, component.height
    rows = _grid_rows(component)
    xs = _grid_edges(w, pitch[0], phase[0])
    ys = _grid_edges(h, pitch[1], phase[1])
    return _grid_score_edges(rows, w, h, xs, ys)


def _grid_score_edges(rows: tuple[list[list[int]], list[bytes]], w: int, h: int,
                      xs: tuple[int, ...] | list[int], ys: tuple[int, ...] | list[int],
                      splits: list[list[int]] | None = None) -> float:
    """`_grid_uniformity` 의 채점 코어 — 격자 경계가 이미 정해진 뒤의 순수 계산.

    핫스팟이다 (실측 2026-07-25: `synthetic_fixture_b down_idle` 추출 35.5s 중 `_best_phase` 가
    23.9s = 67%, 컴포넌트당 유니크 격자 36 × 셀 1344 ≈ 48k 셀 · 픽셀 방문 6.6M 회).

    **정수 정확 산술** — 셀 편차를 float 로 누적하지 않는다. 셀의 한 채널 값 `v` 와
    평균 `m = s/n` 에 대해 `Σ(v − m) = 0` 이므로 평균 아래/위의 절대편차 합이 같고,

        Σ|v − m| = 2·(m·C_lo − S_lo)        (C_lo, S_lo = v ≤ ⌊m⌋ 의 개수·합)

    양변에 `n` 을 곱하면 `n·Σ|v − m| = 2·(s·C_lo − n·S_lo)` 로 **전부 정수**다. 셀의
    기여분 `dev·n` 은 `T/n` 이고(`dev = T/n²`), `T` 는 세 채널의 정확한 정수합이다.
    부동소수는 셀당 나눗셈 한 번과 누적에만 남는다.

    이 정식화 이전에는 원본 float 축약식(`sum(sum(abs(...)))`)을 글자 그대로 재현해
    바이트 동일을 계약으로 삼았다. 계약을 **정확한 유리수 값**으로 교체했다 (plan
    `sprite-gen/best-phase-hotspot`): 새 값은 같은 양의 정확판이라 옛 float 누적과
    마지막 ULP 에서 갈리지만(실측 최대 상대차 1.8e-16), 파이프라인이 실제로 쓰는
    출력인 `_best_phase` 의 argmin 은 전수 동일하다(synthetic_fixture_b 8 컴포넌트 × 64 위상).

    **argmin 불변은 정리가 아니라 측정이다** — argmin 은 점수의 불연속 함수라 "점수가
    ULP 만큼 바뀌면 argmin 이 안 바뀐다"를 보장하는 정리는 없다. 뒤집히려면 서로 다른
    두 위상의 점수가 유효숫자 15자리까지 붙어야 하는데, 관측된 distinct 점수 최소 간격은
    ~1e-5 다 (validator 독립 측정 2026-07-25: 저대비 팔레트를 포함한 무작위·적대 컴포넌트
    160개에서 최소 간격 1.15e-5 vs 신·구 최대 상대차 8.39e-15 = 여유 1.4e9 배, 별도
    300 컴포넌트 argmin 불일치 0건). 점수가 수천 개 정수 유래 셀 기여분의 합이라 그렇게
    붙기 어렵다. 자기 자산에서 다시 재려면 이 두 수(점수 간격 / 상대차)를 재라.

    **"뒤집히면 새 값이 맞다" 라고는 못 쓴다** — 정확한 건 **셀 단위까지**다. `total_dev` 는
    여전히 셀 기여분을 naive float 로 누적하므로 전체 점수의 정확도 우위는 평균적 경향이지
    보장이 아니다 (maintainer 실측 2026-07-25, 격자 840개를 `Fraction` 참값과 대조: 신 값이 더
    가까움 12.6% / **구 값이 더 가까움 7.0%** / 동률 80.4%, 차이 크기는 상대 4.0e-16 이하라
    행동 영향 0). 이 문단은 한때 "뒤집혀도 새 값이 정답 쪽" 이라고 단정했는데, 그게 바로 위
    문단이 경계하라고 적은 "측정 안 한 성질을 불변식으로 박기" 였다.
    정확 동점은 양쪽 다 안전하다: 순회 순서(`for i / for j`)와 strict `<` 동점 처리가
    구 코드와 동일해 동점은 양쪽 다 첫 위상으로 간다.

    `C_lo`/`S_lo` 는 `bytes.translate` + `sum` 으로 C 레벨에서 뽑는다 — 임계값별 변환표는
    256개뿐이라 모듈 상수로 굽는다.

    `_best_phase` 가 이 코어를 (xs, ys) 로 메모이즈한다: 8단계 위상 스캔은 `_grid_edges`
    의 정수 스냅 때문에 서로 다른 위상이 **같은 정수 경계**로 자주 붕괴한다 (offset 이
    피치의 1/4 미만이면 lead=0 등). 같은 경계 → 같은 계산 → 같은 값이므로 캐시는
    정확하며, 64회 격자 순회가 고유 경계 수(실측 36)만큼으로 줄어든다.
    """
    row_pos, row_rgb = rows
    if splits is None:
        splits = _grid_row_splits(row_pos, xs, w)
    total_dev = 0.0
    total_n = 0
    ncol = len(xs) - 1
    for yi in range(len(ys) - 1):
        band = range(ys[yi], min(ys[yi + 1], h))
        for xi in range(ncol):
            parts = []
            add = parts.append
            for y in band:
                idx = splits[y]
                lo, hi = idx[xi], idx[xi + 1]
                if hi > lo:
                    add(row_rgb[y][3 * lo:3 * hi])
            cell = b"".join(parts)
            n = len(cell) // 3
            if n < 2:
                continue
            t = 0
            for k in range(3):
                vals = cell[k::3]
                s = sum(vals)
                floor_mean = s // n
                t += (s * sum(vals.translate(_LE_ONES[floor_mean]))
                      - n * sum(vals.translate(_LE_KEEP[floor_mean])))
            # `2 *` 는 위 대칭성(평균 아래 합 = 위 합)의 계수다.
            total_dev += 2 * t / n
            total_n += n
    return (total_dev / total_n) if total_n else 1e9


def _best_phase(component: Image.Image, pitch: tuple[float, float]) -> tuple[float, float]:
    """주어진 피치에서 셀 균일도가 최선인 위상 (축별 8단계 탐색 — 결정론)."""
    best = (0.0, 0.0)
    best_score = None
    steps = 8
    # 불투명 픽셀 색인을 한 번만 만들어 모든 위상이 공유한다 (재로딩 제거).
    rows = _grid_rows(component)
    w, h = component.width, component.height
    # (xs, ys) 정수 경계로 채점을 메모이즈 — 위상 스캔은 같은 경계로 자주 붕괴한다.
    cache: dict[tuple, float] = {}
    split_cache: dict[tuple, list[list[int]]] = {}
    for i in range(steps):
        for j in range(steps):
            phase = (pitch[0] * i / steps, pitch[1] * j / steps)
            xs = tuple(_grid_edges(w, pitch[0], phase[0]))
            ys = tuple(_grid_edges(h, pitch[1], phase[1]))
            key = (xs, ys)
            score = cache.get(key)
            if score is None:
                splits = split_cache.get(xs)
                if splits is None:
                    splits = split_cache[xs] = _grid_row_splits(rows[0], xs, w)
                score = _grid_score_edges(rows, w, h, xs, ys, splits)
                cache[key] = score
            if best_score is None or score < best_score:
                best_score = score
                best = phase
    return best


def arbitrate_pitch(images: list, detect_pitch: tuple[float, float],
                    runlen_pitch: tuple[float, float],
                    tag: str, warnings_out: list) -> tuple[tuple[float, float], str]:
    """detect 합의와 runlen 세컨드 오피니언이 크게 다를 때 실측 채점으로 승자 채택.

    하모닉 오검출 (회귀 2026-07-18 side_idle: detect 가 참 피치 9.5 의 하모닉
    6.5 를 잡아 45×83 과분할 → 물리캡 강제 리사이즈 = 이중 리샘플 찌그러짐) 방어.
    자동 폴백이 아니라 두 가설을 셀 균일도로 결정론 채점해 채택하고, 결과를
    경고로 관측 가능하게 남긴다.

    위상은 받지 않는다 — 채점은 가설마다 `_best_phase` 로 실측 위상을 직접 잡고,
    스냅 경로도 위상을 따로 재계산한다 (plan `frame-pitch-consensus-eats-a-row`).
    예전에는 프레임별 검출 위상을 받아 그대로 되돌려주기만 했다 (읽지 않는 인자).

    반환: (채택 피치, 채택 근거 라벨)."""
    dx, dy = detect_pitch
    rx, ry = runlen_pitch
    if rx < 2.0 or ry < 2.0:
        return detect_pitch, "detect"
    if abs(dx - rx) <= max(1.0, dx * 0.15) and abs(dy - ry) <= max(1.0, dy * 0.15):
        return detect_pitch, "detect"
    # 채택은 하지 않는다 (회귀 2026-07-18: 균일도 지표는 세밀 격자에 자명하게
    # 유리한 편향이 있어 up_idle 을 잘못 뒤집었다). 관측 로그만 남긴다 — 큰 불일치의
    # 실제 의미는 대개 '생성 해상도가 셀 계약보다 세밀' (해법 = 굵기 강제 리롤).
    # 두 가설을 같은 조건으로 채점한다 — 양쪽 다 위상을 실측(`_best_phase`)으로 잡는다.
    # 예전에는 detect 만 프레임 검출 위상으로 채점했는데, 그 위상은
    # 참 위상에서 pitch/2 까지 밀릴 수 있어(plan `frame-pitch-consensus-eats-a-row`:
    # 피치 13.00 에서 2.02 vs 실측 8.12) detect 쪽 균일도만 부당하게 낮게 나왔다.
    # 채택 로직은 그대로 detect 고정이고 이 점수는 경고 문구에만 쓰이지만, 사람이 읽고
    # 판단하는 숫자라 편향을 남겨두지 않는다.
    sample = images[0]
    detect_score = _grid_uniformity(sample, detect_pitch, _best_phase(sample, detect_pitch))
    runlen_phase0 = _best_phase(sample, runlen_pitch)
    runlen_score = _grid_uniformity(sample, runlen_pitch, runlen_phase0)
    warnings_out.append(
        f"{tag}: pitch disagreement — detect {dx:.2f}x{dy:.2f} (uniformity {detect_score:.1f}) "
        f"vs runlen {rx:.2f}x{ry:.2f} ({runlen_score:.1f}); detect kept. "
        f"large gap usually means the raw was drawn finer than the cell contract — reroll with a "
        f"block-count hint")
    return detect_pitch, "detect"


PITCH_FAMILY_RATIO = 1.1


def resolve_frame_pitch(own: tuple[float, float], consensus: tuple[float, float]) -> tuple[tuple[float, float], bool]:
    """프레임 자체 검출 피치의 채택 판정 — 합의 '피치 패밀리' 밖이면 오검출 가드.

    같은 스트립(한 번의 생성) 안에서 참 피치의 프레임 간 편차는 측정 노이즈
    수준(수 %)이다 — down_jump frame-0 회귀(합의 13.00 vs 자체 12.50, 4%)는
    own 이 진실이었고 합의 강제가 눈을 반쪽 냈다 (plan per-frame-pixel-grid).
    반면 하모닉/붕괴 오검출은 ×2/×3(또는 ÷2/÷3) 급으로 벗어난다 — up_run
    frame-2 회귀(합의 7.00x8.86 vs 자체 3.00x3.00, 2026-07-22)는 native
    87x162 를 만들었고, 행 일관 축소(conform_row_logical)가 그 캡 배율을 행
    전체에 적용해 나머지 프레임을 0.36배 콩알로 붕괴시켰다. 두 회귀 사이
    어디에도 참값이 없는 10%(비율 1.1)를 경계로 가른다 — 같은 스트립의 실제
    프레임 간 편차는 실측 0.4~2%, 눈반쪽 회귀도 4%였고, 10% 이탈(up_run
    frame-3 own y 8.00 vs 합의 8.86)조차 native 캡 초과로 행 전체 5% 축소를
    유발했다. 이내 = own 채택(측정 진실, 합의 강제 누적오차 없음), 밖 = 합의
    채택. 폴백은 호출부가
    프레임별 경고로 관측 가능하게 남긴다 (No Silent Fallback).

    반환: (채택 피치, 패밀리-밖 outlier 여부)."""
    own_x, own_y = own
    consensus_x, consensus_y = consensus
    if min(consensus_x, consensus_y) < 2.0:
        return own, False
    ratio = max(own_x / consensus_x, consensus_x / own_x,
                own_y / consensus_y, consensus_y / own_y)
    if ratio > PITCH_FAMILY_RATIO:
        return consensus, True
    return own, False


def _grid_edges(length: int, pitch: float, offset: float) -> list[int]:
    """소수 피치를 정수 픽셀 경계로 확정한다.

    두 경우를 가른다. 판정 기준은 body 가 피치의 정수배에 얼마나 가까운가다.

    1) 정수배에 가까우면(잔차 <= 블록의 1/4) body 를 셀 개수로 **등분**한다. 피치 측정의 미세오차
       (16.00 을 15.96 으로 재는 것 같은)를 흡수해 격자가 딱 떨어진다.
    2) 정수배가 아니면 `lead + i*pitch` 를 직접 곱해 놓고, 남는 자투리는 마지막 셀이 흡수한다.
       스프라이트 bbox 는 AA 프린지 때문에 블록의 정수배가 아닐 수 있다 (회귀: 849px =
       27.46 블록). 이때 등분하면 셀 폭이 31.44px 로 늘어나 참 블록 30.92px 와 칸마다 0.52px
       어긋나고, 오른쪽 끝에서 반 블록이 밀려 스냅 결과의 얼굴이 부서졌다 (v1.56.2 회귀).

    어느 쪽이든 피치를 누적 덧셈하지 않으므로 부동소수 오차가 쌓이지 않는다.
    """
    if pitch <= 1.0:
        return [0, length]
    # 선행 부분셀은 스프라이트가 블록 중간에서 시작할 때만 의미가 있다. 컴포넌트는 bbox 로
    # 잘려 블록 경계에서 시작하므로, 서브픽셀 오프셋(위상 추정 노이즈)은 0 으로 스냅한다.
    raw_lead = offset % pitch
    lead = 0 if (raw_lead < pitch * 0.25 or raw_lead > pitch * 0.75) else int(round(raw_lead))
    body = length - lead
    if body <= 0:
        return [0, length]
    ratio = body / pitch
    cells = max(1, int(round(ratio)))
    integral = abs(ratio - cells) <= 0.25
    edges = [0] if lead == 0 else [0, lead]
    for i in range(1, cells):
        e = lead + int(round(body * i / cells if integral else i * pitch))
        if edges[-1] < e < length:
            edges.append(e)
    if edges[-1] != length:
        edges.append(length)
    return edges


def _grid_phase(image: Image.Image, pitch: int) -> tuple[int, int]:
    pixels = image.convert("RGBA").load()
    width, height = image.size
    col_hits = [0] * pitch
    row_hits = [0] * pitch
    for y in range(0, height, 2):
        for x in range(1, width):
            a = pixels[x, y]
            b = pixels[x - 1, y]
            if abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2]) + abs(a[3] - b[3]) > 96:
                col_hits[x % pitch] += 1
    for x in range(0, width, 2):
        for y in range(1, height):
            a = pixels[x, y]
            b = pixels[x, y - 1]
            if abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2]) + abs(a[3] - b[3]) > 96:
                row_hits[y % pitch] += 1
    offset_x = max(range(pitch), key=lambda i: col_hits[i])
    offset_y = max(range(pitch), key=lambda i: row_hits[i])
    return offset_x, offset_y


def _dominant_block_color(opaque: list, detail_bias: bool = False) -> tuple[int, int, int]:
    if len(opaque) == 1:
        return opaque[0][:3]

    def luma(p):
        return p[0] * 299 + p[1] * 587 + p[2] * 114

    lo = min(opaque, key=luma)
    hi = max(opaque, key=luma)
    centroids = [lo[:3], hi[:3]]
    assign = [0] * len(opaque)
    # 정수 산술만 (제곱거리·정수합//count) — 순서 무관이라 명시 누적으로 바꿔도
    # 원본과 값 동일하다. 제너레이터/`sum()` 호출 오버헤드만 제거.
    for _ in range(3):
        c00, c01, c02 = centroids[0]
        c10, c11, c12 = centroids[1]
        for i, p in enumerate(opaque):
            p0, p1, p2 = p[0], p[1], p[2]
            d0 = (p0 - c00) ** 2 + (p1 - c01) ** 2 + (p2 - c02) ** 2
            d1 = (p0 - c10) ** 2 + (p1 - c11) ** 2 + (p2 - c12) ** 2
            assign[i] = 0 if d0 <= d1 else 1
        for cluster in (0, 1):
            s0 = s1 = s2 = cnt = 0
            for i, p in enumerate(opaque):
                if assign[i] == cluster:
                    s0 += p[0]
                    s1 += p[1]
                    s2 += p[2]
                    cnt += 1
            if cnt:
                centroids[cluster] = (s0 // cnt, s1 // cnt, s2 // cnt)
    dominant = 0 if assign.count(0) >= assign.count(1) else 1
    if detail_bias:
        # 눈/아웃라인 같은 어두운 소수 디테일 보존: 두 클러스터의 명도차가 크고
        # 어두운 쪽 점유율이 1/3 이상이면 다수결 대신 어두운 클러스터를 택한다.
        darker = 0 if luma(centroids[0]) <= luma(centroids[1]) else 1
        share = assign.count(darker) / len(assign)
        if (
            darker != dominant
            and share >= 0.40
            and luma(centroids[darker]) < 70000
            and luma(centroids[1 - darker]) - luma(centroids[darker]) > 50000
        ):
            dominant = darker
    members = [p for i, p in enumerate(opaque) if assign[i] == dominant]
    return tuple(sum(p[c] for p in members) // len(members) for c in range(3))


def _pitch_pair(pitch: float | tuple[float, float]) -> tuple[float, float]:
    """스칼라 피치는 두 축에 같은 값, 쌍이면 (가로, 세로)."""
    if isinstance(pitch, (tuple, list)):
        return float(pitch[0]), float(pitch[1])
    return float(pitch), float(pitch)


def solid_alpha_bbox(image: Image.Image, threshold: int = 128) -> tuple[int, int, int, int] | None:
    """α>=threshold 픽셀만의 bbox — AA 프린지(반투명 가장자리)를 제외한 실 콘텐츠 범위.

    픽셀 언페이크 경로의 불투명 판정(α>=128: `grid_snap_downscale`/`binarize_alpha`/
    `apply_palette`)과 같은 기준이어야 한다. any-alpha `getbbox()` 로 격자를 치면
    프린지가 bbox 를 부풀려 `_grid_edges` 의 셀 개수 반올림이 한 칸 늘고, 내용이
    프린지뿐인 가장자리 셀이 50% 규칙을 통과해 실루엣 밖 부스러기 픽셀로 굳는다
    (회귀 2026-07-17: synthetic_fixture_a 150 프레임 중 141 프레임 폭 +1~4px, maintainer 발견 —
    회귀 테스트 test_pixel_snap.py::test_fringe_does_not_inflate_grid)."""
    return image.convert("RGBA").split()[3].point(lambda a: 255 if a >= threshold else 0).getbbox()


def tighten_components(images: list[Image.Image]) -> list[Image.Image]:
    """픽셀 언페이크 스냅 전에 컴포넌트를 실 콘텐츠(solid alpha) bbox 로 타이트하게 조인다.

    `_grid_edges` 의 lead-스냅(위상 < 피치의 1/4 이면 0 으로)은 컴포넌트가 bbox 로
    잘려 블록 경계에서 시작한다는 전제다. `component_group_image` 는 사방 4px
    패딩을 두르므로, 패딩째 격자를 치면 위상 추정 노이즈가 lead-스냅 문턱 아래로
    떨어지는 순간 격자 전체가 패딩만큼 위로 밀린다 — 꼬리에 자투리 셀이 생기고,
    경계에서 쪼개진 바닥 블록 + 문턱 근처 알파(~134) 프린지가 유령 픽셀 한 줄로
    태어난다 (회귀 2026-07-14: down_idle blink 발밑 1px 돌출, maintainer 발견 —
    회귀 테스트 test_pixel_snap.py::test_padded_component_no_ghost_bottom_row).
    크롭 기준은 `solid_alpha_bbox` — any-alpha bbox 는 프린지째 격자를 쳐서 같은
    유령 픽셀을 사방 가장자리에 만든다 (해당 docstring 참조). 전부 프린지인
    퇴화 컴포넌트만 any-alpha bbox 로 폴백한다 (어차피 binarize 에서 빈 프레임)."""
    return [
        component.crop(box)
        if (box := (solid_alpha_bbox(component) or component.getbbox())) else component
        for component in images
    ]



def _boundary_mass(image: Image.Image) -> tuple[list[int], list[int]]:
    """축별 색/알파 경계 질량 프로파일 — 절단선 스냅의 증거."""
    px = image.load()
    w, h = image.size
    col = [0] * max(1, w)
    row = [0] * max(1, h)
    for y in range(h):
        for x in range(w - 1):
            a, b = px[x, y], px[x + 1, y]
            if (a[3] >= 128) != (b[3] >= 128) or (
                a[3] >= 128 and b[3] >= 128
                and abs(a[0]-b[0]) + abs(a[1]-b[1]) + abs(a[2]-b[2]) > 48
            ):
                col[x + 1] += 1
    for x in range(w):
        for y in range(h - 1):
            a, b = px[x, y], px[x, y + 1]
            if (a[3] >= 128) != (b[3] >= 128) or (
                a[3] >= 128 and b[3] >= 128
                and abs(a[0]-b[0]) + abs(a[1]-b[1]) + abs(a[2]-b[2]) > 48
            ):
                row[y + 1] += 1
    return col, row


def refine_edges_to_boundaries(component: Image.Image, x_edges: list[int], y_edges: list[int],
                               pitch: tuple[float, float]) -> tuple[list[int], list[int]]:
    """등간격 절단선을 실제 블록 경계로 스냅 (maintainer 확정 2026-07-18).

    AI 블록은 국소적으로 흔들려서 등간격 자름은 경계 조각을 옆 칸으로 흘린다
    (회귀: 눈 아래 유령 픽셀, 발밑 1픽셀 — 같은 뿌리). 각 내부 절단선을
    ±pitch/3 창 안의 색경계 질량 최대 위치로 옮긴다. 질량이 무의미하면(평탄 영역)
    등간격 위치 유지. 단조 증가·최소 칸폭 불변식 강제 — 결정론.

    **슬리버 가드 (maintainer 2026-07-24, plan backbone-sliver-guard)**: 최소 칸폭은
    절대 2px 가 아니라 **피치 비례(≥0.6×pitch)** 다. 절대 2px 는 피치 ~13px 소재에서
    0.15셀짜리 슬리버 쌍(0.4/1.6)을 허용했고, ~5px 간격의 경계 쌍이 인접 절단선
    둘을 서로 향해 당기면 출력 두 행이 소스의 거의 같은 밴드를 이중 샘플링했다 —
    v8 down_jump 회귀 두 건이 이 한 기전이다: f2 턱 늘어남(턱 라인 세로 복제),
    f0 눈물점(50/50 걸침 셀의 지배색 플립). 스냅은 창(±pitch/3) 안에서 계속 경계를
    따르되, 이웃과 0.6×pitch 미만으로는 절대 붙지 못한다 — 전역 격자(머리끈
    일관성)는 그대로다."""
    col, row = _boundary_mass(component)

    def snap(edges: list[int], mass: list[int], pitch_axis: float, limit: int) -> list[int]:
        if len(edges) < 3:
            return edges
        out = list(edges)
        window = max(1, int(pitch_axis / 3))
        min_gap = max(2, int(round(pitch_axis * 0.6)))
        for i in range(1, len(out) - 1):
            e = edges[i]
            lo = max(out[i - 1] + min_gap, e - window)
            hi = min(edges[i + 1] - min_gap, e + window, limit - 1)
            if hi < lo:
                continue
            best = max(range(lo, hi + 1), key=lambda pos: (mass[pos] if pos < len(mass) else 0))
            if (mass[best] if best < len(mass) else 0) > 0:
                out[i] = best
        # 단조/최소폭 재확인 (스냅 순서상 위반 불가지만 방어적 단정)
        for i in range(1, len(out)):
            if out[i] <= out[i - 1]:
                return list(edges)  # 위반 시 통째로 등간격 유지 (관측 불필요 — 발생 불가 경로)
        return out

    return (snap(x_edges, col, pitch[0], component.width),
            snap(y_edges, row, pitch[1], component.height))


def snap_by_edges(image: Image.Image, x_edges: list[int], y_edges: list[int],
                  detail_bias: bool = False) -> Image.Image:
    """명시 절단선으로 블록 샘플링 (grid_snap_downscale 의 코어 — 비등간격 지원)."""
    source = image.convert("RGBA")
    pixels = source.load()
    output = Image.new("RGBA", (len(x_edges) - 1, len(y_edges) - 1), (0, 0, 0, 0))
    out = output.load()
    for oy in range(len(y_edges) - 1):
        for ox in range(len(x_edges) - 1):
            block = [
                pixels[x, y]
                for y in range(y_edges[oy], y_edges[oy + 1])
                for x in range(x_edges[ox], x_edges[ox + 1])
            ]
            opaque = [p for p in block if p[3] >= 128]
            if len(opaque) * 2 < len(block):
                continue
            color = _dominant_block_color(opaque, detail_bias)
            out[ox, oy] = (color[0], color[1], color[2], 255)
    return output


def grid_snap_downscale(
    image: Image.Image,
    pitch: float | tuple[float, float],
    detail_bias: bool = False,
    phase: tuple[float, float] | None = None,
) -> Image.Image:
    """pitch/phase 는 소수를 받는다 — 격자선만 정수 픽셀로 확정한다 (`_grid_edges`).

    pitch 는 스칼라 또는 (가로, 세로) 쌍. 축마다 블록 크기가 다른 생성물이 있어서
    `detect_pixel_grid` 가 축별 피치를 낸다. 정수 pitch + 정수 phase 를 주면 예전과 같은
    경계가 나온다 (골든 추출 회귀 없음).
    """
    source = image.convert("RGBA")
    width, height = source.size
    pitch_x, pitch_y = _pitch_pair(pitch)
    if phase is None:
        offset_x, offset_y = _grid_phase(source, max(2, int(round(pitch_x))))
    else:
        offset_x, offset_y = phase
    x_edges = _grid_edges(width, pitch_x, offset_x)
    y_edges = _grid_edges(height, pitch_y, offset_y)
    pixels = source.load()
    output = Image.new("RGBA", (len(x_edges) - 1, len(y_edges) - 1), (0, 0, 0, 0))
    out = output.load()
    for oy in range(len(y_edges) - 1):
        for ox in range(len(x_edges) - 1):
            block = [
                pixels[x, y]
                for y in range(y_edges[oy], y_edges[oy + 1])
                for x in range(x_edges[ox], x_edges[ox + 1])
            ]
            opaque = [p for p in block if p[3] >= 128]
            if len(opaque) * 2 < len(block):
                continue
            color = _dominant_block_color(opaque, detail_bias)
            out[ox, oy] = (color[0], color[1], color[2], 255)
    return output


def binarize_alpha(image: Image.Image) -> Image.Image:
    pixels = image.load()
    for y in range(image.height):
        for x in range(image.width):
            p = pixels[x, y]
            if p[3] < 128:
                pixels[x, y] = (0, 0, 0, 0)
            elif p[3] != 255:
                pixels[x, y] = (p[0], p[1], p[2], 255)
    return image


def conform_row_logical(images: list, logical_width: int, logical_height: int, detail_bias: bool = True) -> list:
    # 행(row) 단위 크기 통일: 축소 배율을 행에서 가장 큰 프레임 기준 하나로 계산해
    # 전 프레임에 동일 적용한다(프레임 간 크기 호흡 제거). 입력은 이미 격자 스냅된
    # 논리 해상도 프레임들이다.
    snapped = []
    for image in images:
        bbox = image.getbbox()
        snapped.append(image.crop(bbox) if bbox else image)
    max_width = max(s.width for s in snapped)
    max_height = max(s.height for s in snapped)
    if max_width > logical_width or max_height > logical_height:
        scale = min(logical_width / max_width, logical_height / max_height)
        conformed = []
        for sprite in snapped:
            resized = _kcentroid_downscale(
                sprite,
                max(1, round(sprite.width * scale)),
                max(1, round(sprite.height * scale)),
                detail_bias,
            )
            bbox = resized.getbbox()
            conformed.append(resized.crop(bbox) if bbox else resized)
        snapped = conformed
    return [binarize_alpha(s) for s in snapped]


def register_row_frames(frames: list, slack_x: int = 8, slack_y: int = 3) -> list:
    # 프레임 간 정합: 로코모션에서 다리는 원래 움직이므로, 안정 부위(상체 65%)의
    # 알파 겹침을 최대화하는 정수 시프트를 프레임마다 찾아 공통 캔버스에 앉힌다.
    # 이후 배치는 행 공통(union) 기준 1회 계산 → 프레임 간 몸통 흔들림 제거.
    cropped = []
    for frame in frames:
        bbox = frame.getbbox()
        cropped.append(frame.crop(bbox) if bbox else frame)
    canvas_width = max(f.width for f in cropped) + slack_x * 2
    canvas_height = max(f.height for f in cropped) + slack_y * 2

    def base_pos(f):
        return ((canvas_width - f.width) // 2, canvas_height - slack_y - f.height)

    reference = cropped[0]
    ref_x, ref_y = base_pos(reference)
    upper_limit = ref_y + int(reference.height * 0.65)
    ref_pixels = reference.load()
    ref_mask = set()
    for y in range(reference.height):
        if ref_y + y >= upper_limit:
            break
        for x in range(reference.width):
            if ref_pixels[x, y][3] >= 128:
                ref_mask.add((ref_x + x, ref_y + y))

    registered = []
    for index, frame in enumerate(cropped):
        base_x, base_y = base_pos(frame)
        best_dx, best_dy = 0, 0
        if index > 0 and ref_mask:
            pixels = frame.load()
            points = [
                (x, y)
                for y in range(frame.height)
                for x in range(frame.width)
                if pixels[x, y][3] >= 128 and base_y + y < upper_limit
            ]
            best_score = -1
            for dy in range(-slack_y, slack_y + 1):
                for dx in range(-slack_x, slack_x + 1):
                    score = sum(1 for (x, y) in points if (base_x + x + dx, base_y + y + dy) in ref_mask)
                    if score > best_score:
                        best_score = score
                        best_dx, best_dy = dx, dy
        canvas = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
        canvas.alpha_composite(frame, (min(max(0, base_x + best_dx), canvas_width - frame.width), min(max(0, base_y + best_dy), canvas_height - frame.height)))
        registered.append(canvas)
    # 공통 union bbox 로 크롭 — 슬랙 여백이 셀보다 커져 배치 시 하단(발)이
    # 잘리는 것을 방지. 동일 박스 크롭이라 프레임 간 정합은 유지된다.
    union = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
    for canvas in registered:
        union.alpha_composite(canvas)
    bbox = union.getbbox()
    if bbox is not None:
        registered = [canvas.crop(bbox) for canvas in registered]
    return registered


def _content_center_top(sprite: Image.Image, cell_height: int) -> int:
    bbox = sprite.getbbox()
    content_top, content_bottom = bbox[1::2] if bbox else (0, sprite.height)
    return round((cell_height - (content_bottom - content_top)) / 2) - content_top


def row_placement(frames: list, cell_width: int, cell_height: int, safe_margin_y: int, scale: int, fit: dict[str, Any]) -> tuple[int, int]:
    # 가로 배치 오프셋은 행 union 기준으로 1회 계산해 전 프레임에 동일 적용한다
    # (플립 대칭·수평 안정). 세로는 place_row_frame 이 프레임별로 접지한다.
    union = Image.new("RGBA", frames[0].size, (0, 0, 0, 0))
    for frame in frames:
        union.alpha_composite(frame)
    sprite = union.resize((union.width * scale, union.height * scale), Image.Resampling.NEAREST)
    align_x = str(fit.get("align_x", "foot-centroid")).lower()
    if align_x == "foot-centroid":
        left = round(cell_width / 2.0 - _alpha_centroid_x(sprite, 0.2))
    elif align_x == "centroid":
        left = round(cell_width / 2.0 - _alpha_centroid_x(sprite))
    elif align_x == "alpha-centroid":
        # union 기준 값 — 실제 배치는 _run 이 프레임별로 _alpha_centroid_row_left
        # 를 쓴다 (per-frame 이 이 모드의 핵심).
        left = round(cell_width / 2.0 - _alpha_centroid_x(sprite, 1.0, ALPHA_CENTROID_MIN_ALPHA))
    else:
        left = (cell_width - sprite.width) // 2
    left = max(0, min(cell_width - sprite.width, left))
    left -= left % scale
    if str(fit.get("align_y", "bottom")).lower() == "center":
        return left, _content_center_top(sprite, cell_height)
    bbox = sprite.getbbox()
    content_bottom = bbox[3] if bbox else sprite.height
    top = max(0, cell_height - safe_margin_y - content_bottom)
    return left, top


def place_row_frame(frame: Image.Image, cell_width: int, cell_height: int, scale: int, left: int, top: int, safe_margin_y: int | None = None, ground: bool = True, align_y: str = "bottom") -> Image.Image:
    # 2026-07-04 (maintainer): 세로는 프레임마다 콘텐츠 바닥을 공유 기준선에 접지한다 —
    # 행 union 공동 top 만 쓰면 소스 스트립의 상하 요동이 이동으로 남아 프레임 간
    # "무게감"(발밑 높이)이 들쭉해진다. perfectpixel-studio 의 프레임별 알파 가중
    # 정렬과 같은 원리의 세로축 버전. 점프 같은 의도적 오프셋은 fit.ground_frames
    # = false 로 끌 수 있다 (row_placement 의 공동 top 사용).
    target = Image.new("RGBA", (cell_width, cell_height), (0, 0, 0, 0))
    if frame.getbbox() is None:
        return target
    sprite = frame.resize((frame.width * scale, frame.height * scale), Image.Resampling.NEAREST)
    frame_top = top
    if ground and str(align_y).lower() == "center":
        frame_top = _content_center_top(sprite, cell_height)
    elif ground and safe_margin_y is not None:
        bbox = sprite.getbbox()
        content_bottom = bbox[3] if bbox else sprite.height
        frame_top = max(0, cell_height - safe_margin_y - content_bottom)
    target.alpha_composite(sprite, (left, frame_top))
    return target



PALETTE_LOCK = "palette.lock.json"


def load_pinned_palette(run_dir: Path) -> list | None:
    """런에 고정된 공유 팔레트 (없으면 None). 팔레트 피닝 (maintainer 확정 2026-07-18):
    공유 팔레트가 추출 배치 구성에 따라 재계산되며 확정 행 픽셀을 흔들던 드리프트
    (회귀 2026-07-17 down_idle, 3회)를 원천 차단한다 — 배치가 어떻게 바뀌어도
    팔레트는 이 파일 하나가 진실이다. 재산출은 `--repalette` 명시 시에만."""
    path = run_dir / PALETTE_LOCK
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        colors = [tuple(int(v) for v in c) for c in data["colors"]]
    except (ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"corrupt {PALETTE_LOCK}: {exc} — fix or delete it explicitly")
    if not colors:
        raise SystemExit(f"{PALETTE_LOCK} has no colors — fix or delete it explicitly")
    return colors


def write_pinned_palette(run_dir: Path, palette: list, source: str) -> None:
    atomic_write_text(run_dir / PALETTE_LOCK, json.dumps({
        "kind": "sprite-gen-palette-lock",
        "source": source,
        "colors": [list(c) for c in palette],
    }, ensure_ascii=False, indent=2) + "\n")


def build_shared_palette(frames: list, size: int) -> list:
    colors: list = []
    for frame in frames:
        pixels = frame.load()
        for y in range(frame.height):
            for x in range(frame.width):
                p = pixels[x, y]
                if p[3] >= 128:
                    colors.append((p[0], p[1], p[2]))
    if not colors:
        return []

    def box_widest(box):
        best_range = -1
        best_channel = 0
        for channel in range(3):
            lo = min(c[channel] for c in box)
            hi = max(c[channel] for c in box)
            if hi - lo > best_range:
                best_range = hi - lo
                best_channel = channel
        return best_range, best_channel

    boxes = [colors]
    while len(boxes) < size:
        best = None
        for index, box in enumerate(boxes):
            if len(box) < 2:
                continue
            spread, channel = box_widest(box)
            if spread > 0 and (best is None or spread > best[0]):
                best = (spread, channel, index)
        if best is None:
            break
        _, channel, index = best
        box = boxes.pop(index)
        box.sort(key=lambda c: c[channel])
        mid = len(box) // 2
        boxes.append(box[:mid])
        boxes.append(box[mid:])
    return [
        tuple(sum(c[channel] for c in box) // len(box) for channel in range(3))
        for box in boxes
        if box
    ]


def apply_palette(image: Image.Image, palette: list) -> Image.Image:
    if not palette:
        return image
    pixels = image.load()
    cache: dict = {}
    for y in range(image.height):
        for x in range(image.width):
            p = pixels[x, y]
            if p[3] < 128:
                pixels[x, y] = (0, 0, 0, 0)
                continue
            key = (p[0], p[1], p[2])
            if key not in cache:
                cache[key] = min(
                    palette,
                    key=lambda c: (c[0] - key[0]) ** 2 + (c[1] - key[1]) ** 2 + (c[2] - key[2]) ** 2,
                )
            color = cache[key]
            pixels[x, y] = (color[0], color[1], color[2], 255)
    return image


def enforce_outline(image: Image.Image, strength: float = 0.62) -> Image.Image:
    # 균일 오토 아웃라인: 실루엣 경계(투명 인접) 픽셀을 자기 색 기준으로 어둡게.
    # 다운스케일에서 얇은 원본 외곽선이 패치워크로 살아남는 문제를 결정론으로 보정 —
    # 모든 프레임/행에서 1 논리픽셀 외곽선이 보장돼 프레임 간 플리커도 줄인다.
    pixels = image.load()
    width, height = image.size
    boundary = []
    for y in range(height):
        for x in range(width):
            if pixels[x, y][3] < 128:
                continue
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if nx < 0 or ny < 0 or nx >= width or ny >= height or pixels[nx, ny][3] < 128:
                    boundary.append((x, y))
                    break
    keep = 1.0 - strength
    for x, y in boundary:
        r, g, b, _a = pixels[x, y]
        pixels[x, y] = (int(r * keep), int(g * keep), int(b * keep), 255)
    return image


def fit_pixel_unfake(logical: Image.Image, cell_width: int, cell_height: int, safe_margin_x: int, safe_margin_y: int, scale: int, fit: dict[str, Any]) -> Image.Image:
    target = Image.new("RGBA", (cell_width, cell_height), (0, 0, 0, 0))
    bbox = logical.getbbox()
    if bbox is None:
        return target
    # 콘텐츠 bbox 로 먼저 크롭 — 로지컬 셀의 투명 패딩째 바닥에 붙이면 패딩만큼
    # 프레임마다 발이 떠서 바닥선("무게감")이 흔들린다 (maintainer 2026-07-04).
    logical = logical.crop(bbox)
    sprite = logical.resize((logical.width * scale, logical.height * scale), Image.Resampling.NEAREST)
    align_x = str(fit.get("align_x", "foot-centroid")).lower()
    align_y = str(fit.get("align_y", "bottom")).lower()
    if align_x == "foot-centroid":
        left = round(cell_width / 2.0 - _alpha_centroid_x(sprite, 0.2))
    elif align_x == "centroid":
        left = round(cell_width / 2.0 - _alpha_centroid_x(sprite))
    elif align_x == "alpha-centroid":
        left = round(cell_width / 2.0 - _alpha_centroid_x(sprite, 1.0, ALPHA_CENTROID_MIN_ALPHA))
    else:
        left = (cell_width - sprite.width) // 2
    left = max(0, min(cell_width - sprite.width, left))
    left -= left % scale  # 논리 픽셀 격자에 스냅(짝수 배치로 flip 대칭 보존)
    if align_y == "bottom":
        top = max(0, cell_height - safe_margin_y - sprite.height)
    else:
        top = (cell_height - sprite.height) // 2
    target.alpha_composite(sprite, (left, top))
    return target


def fit_component_to_bbox(component: Image.Image, cell_width: int, cell_height: int,
                          bbox: tuple[int, int, int, int], scale: int = 1,
                          ) -> tuple[Image.Image, dict[str, float] | None]:
    """원본 컴포넌트를 픽셀 언페이크 프레임의 콘텐츠 bbox(×scale) 풋프린트에 앉힌다.

    plain/orig 쌍둥이용: 픽셀 언페이크 결과와 같은 크기·같은 자리에 원본 화질 스프라이트를
    두어, 큐레이터의 픽셀 언페이크 토글이 크기 변화 없이 픽셀 처리 품질만 비교하게 한다
    (contain 맞춤 + 하단 정렬 + 가로 중앙 — bbox 종횡비와의 오차는 격자 반올림 수준).

    두 번째 반환값은 컴포넌트 좌표 → 쌍둥이 좌표 매핑 {crop_x, crop_y, ratio, left, top}
    (twin = (raw - crop) * ratio + offset) — 검출 격자선을 쌍둥이 위에 겹칠 때 쓴다."""
    target = Image.new("RGBA", (cell_width * scale, cell_height * scale), (0, 0, 0, 0))
    src_bbox = component.getbbox()
    if src_bbox is None:
        return target, None
    src = component.crop(src_bbox)
    x0, y0, x1, y1 = (v * scale for v in bbox)
    box_w, box_h = max(1, x1 - x0), max(1, y1 - y0)
    ratio = min(box_w / src.width, box_h / src.height)
    tw, th = max(1, round(src.width * ratio)), max(1, round(src.height * ratio))
    resized = resize_cell(src, (tw, th))
    left = x0 + (box_w - tw) // 2
    top = y1 - th
    target.alpha_composite(resized, (left, top))
    mapping = {"crop_x": float(src_bbox[0]), "crop_y": float(src_bbox[1]),
               "ratio": ratio, "left": float(left), "top": float(top)}
    return target, mapping


def extract_component_images(strip: Image.Image, frame_count: int) -> list[Image.Image] | None:
    components = connected_components(strip)
    if not components:
        return None
    largest_area = max(component["area"] for component in components)
    seed_threshold = max(120, largest_area * 0.20)
    seeds = [component for component in components if component["area"] >= seed_threshold]
    if len(seeds) < frame_count:
        seeds = sorted(components, key=lambda component: component["area"], reverse=True)[:frame_count]
    if len(seeds) < frame_count:
        return None

    seeds = sorted(
        sorted(seeds, key=lambda component: component["area"], reverse=True)[:frame_count],
        key=lambda component: component["center_x"],
    )
    seed_ids = {id(seed) for seed in seeds}
    groups: list[list[dict[str, Any]]] = [[seed] for seed in seeds]
    noise_threshold = max(12, largest_area * 0.002)

    dropped = 0
    for component in components:
        if id(component) in seed_ids or component["area"] < noise_threshold:
            continue
        nearest_index = min(
            range(len(seeds)),
            key=lambda index: abs(seeds[index]["center_x"] - component["center_x"]),
        )
        # x 거리로만 붙이면 멀리 떨어진 파편(크로마 잔여물·분리된 이펙트)까지
        # 병합돼 bbox 가 늘어나고 프레임 바닥선/크롭이 흔들린다 (maintainer 2026-07-04
        # "이상한 거 딸려나오게 하지 마"). 시드 bbox 를 살짝 넓힌 근접 영역과
        # 겹치는 위성만 병합하고, 나머지는 관측 가능하게 버린다.
        sx0, sy0, sx1, sy1 = seeds[nearest_index]["bbox"]
        pad_x = max(6, round((sx1 - sx0) * 0.15))
        pad_y = max(6, round((sy1 - sy0) * 0.15))
        cx0, cy0, cx1, cy1 = component["bbox"]
        if cx0 < sx1 + pad_x and cx1 > sx0 - pad_x and cy0 < sy1 + pad_y and cy1 > sy0 - pad_y:
            groups[nearest_index].append(component)
        else:
            dropped += 1
    if dropped:
        print(f"[extract] dropped {dropped} stray satellite component(s) outside seed proximity", file=sys.stderr)

    return [component_group_image(strip, group) for group in groups]


def fit_row_to_cells(images: list[Image.Image], cell_width: int, cell_height: int,
                     safe_margin_x: int, safe_margin_y: int,
                     fit: dict[str, Any] | None = None) -> list[Image.Image]:
    # The prop's reach changes a pose's bounds, not the character's physical size. One scale for the
    # complete row (fit_scale) keeps every pose inside the safe area where its anchor puts it, so a
    # weapon held far out neither shrinks its pose alone nor pushes that pose off its anchor.
    align_x = str((fit or {}).get("align_x", "foot-centroid")).lower()
    sprites = [image.crop(bbox) for image in images if (bbox := image.getbbox()) is not None]
    scale = fit_scale(sprites, cell_width, cell_height, safe_margin_x, safe_margin_y, align_x) if sprites else 1.0
    return [fit_to_cell(image, cell_width, cell_height, safe_margin_x, safe_margin_y,
                        fit, scale=scale) for image in images]


def extract_component_frames(strip: Image.Image, frame_count: int, cell_width: int, cell_height: int, safe_margin_x: int, safe_margin_y: int, fit: dict[str, Any] | None = None) -> list[Image.Image] | None:
    images = extract_component_images(strip, frame_count)
    if images is None:
        return None
    return fit_row_to_cells(images, cell_width, cell_height, safe_margin_x, safe_margin_y, fit)


def extract_slot_frames(strip: Image.Image, frame_count: int, cell_width: int, cell_height: int, safe_margin_x: int, safe_margin_y: int, fit: dict[str, Any] | None = None) -> list[Image.Image]:
    slot_width = strip.width / frame_count
    images = []
    for index in range(frame_count):
        left = round(index * slot_width)
        right = round((index + 1) * slot_width)
        images.append(strip.crop((left, 0, right, strip.height)))
    return fit_row_to_cells(images, cell_width, cell_height, safe_margin_x, safe_margin_y, fit)


def chroma_adjacent_count(image: Image.Image, chroma_key: tuple[int, int, int], threshold: float) -> int:
    count = 0
    data = image.convert("RGBA").tobytes()
    for index in range(0, len(data), 4):
        red, green, blue, alpha = data[index : index + 4]
        if alpha > 16 and color_distance((red, green, blue), chroma_key) <= threshold:
            count += 1
    return count


def inspect_frames(frames: list[Image.Image], chroma_key: tuple[int, int, int], args: argparse.Namespace) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    errors: list[str] = []
    warnings: list[str] = []
    records: list[dict[str, Any]] = []
    areas = [alpha_nonzero_count(frame) for frame in frames]
    frame_median = median(areas) if areas else 0
    for index, frame in enumerate(frames):
        nontransparent = areas[index]
        edge = edge_alpha_count(frame, args.edge_margin)
        adjacent = chroma_adjacent_count(frame, chroma_key, args.chroma_adjacent_threshold)
        bbox = frame.getbbox()
        records.append(
            {
                "index": index,
                "nontransparent_pixels": nontransparent,
                "bbox": list(bbox) if bbox else None,
                "edge_pixels": edge,
                "chroma_adjacent_pixels": adjacent,
            }
        )
        if nontransparent < args.min_used_pixels:
            errors.append(sparse_frame_error(index, nontransparent, args.min_used_pixels,
                                             getattr(args, "_subject_kind", SUBJECT_DEFAULT)))
        if edge > args.edge_pixel_threshold:
            warnings.append(f"frame {index:02d} has {edge} non-transparent edge pixels")
        if adjacent > args.chroma_adjacent_pixel_threshold:
            errors.append(f"frame {index:02d} has {adjacent} chroma-adjacent pixels")
        if frame_median and nontransparent < frame_median * args.small_outlier_ratio:
            warnings.append(f"frame {index:02d} is much smaller than median ({nontransparent} vs {frame_median:.0f})")
        if frame_median and nontransparent > frame_median * args.large_outlier_ratio:
            warnings.append(f"frame {index:02d} is much larger than median ({nontransparent} vs {frame_median:.0f})")
    return errors, warnings, records


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--states", default="all")
    parser.add_argument("--key-threshold", type=float, default=96.0)
    parser.add_argument("--fringe-key-threshold", type=float, default=180.0)
    parser.add_argument("--fringe-delta", type=float, default=18.0)
    parser.add_argument(
        "--fringe-unmix-reach",
        type=int,
        default=None,
        help="peel depth for soft-alpha unmix of out-of-band key blends; "
        "default from request chroma.unmix_reach, else 4; 0 disables",
    )
    parser.add_argument(
        "--spill-max-fraction",
        type=float,
        default=None,
        help="max size of a trapped key-spill cluster to despill, as a fraction "
        "of subject pixels; default from request chroma.spill_max_fraction, "
        "else 0.005; 0 disables",
    )
    parser.add_argument(
        "--chroma-mode",
        choices=CHROMA_MODES,
        default=None,
        help="background matting path; overrides request chroma.mode "
        "(ycbcr = chrominance-plane matting with border-mode key detection, "
        "despill and flood fill — perfectpixel-studio port; default rgb)",
    )
    parser.add_argument(
        "--decontam",
        choices=DECONTAM_MODES,
        default=None,
        help="edge decontamination after the matte; overrides request chroma.decontam "
        "(palette = re-explain key-tinted edges with the subject's own colours, auto = where it "
        "applies; default off)",
    )
    parser.add_argument(
        "--segmentation",
        choices=("components", "projection"),
        default=None,
        help="frame separation mode; overrides request fit.segmentation "
        "(projection = projection-profile + DP optimal cut for fused poses, "
        "default components)",
    )
    parser.add_argument("--allow-slot-fallback", action="store_true")
    parser.add_argument("--repalette", action="store_true",
                        help="고정 팔레트(palette.lock.json)를 무시하고 재산출·재고정")
    # Default is None on purpose: the floor's SSoT is the request's subject
    # resolution-aware profile (sprite_gen.spec.subject); the CLI is an
    # explicit override only, same rule as the chroma tunables below.
    parser.add_argument("--min-used-pixels", type=int, default=None)
    parser.add_argument("--edge-margin", type=int, default=2)
    parser.add_argument("--edge-pixel-threshold", type=int, default=24)
    parser.add_argument("--chroma-adjacent-threshold", type=float, default=150.0)
    parser.add_argument("--chroma-adjacent-pixel-threshold", type=int, default=120)
    parser.add_argument("--small-outlier-ratio", type=float, default=0.35)
    parser.add_argument("--large-outlier-ratio", type=float, default=2.75)
    return parser


def _load_validated(path: Path, name: str, require) -> dict:
    """Read a canonical run JSON record, FAILING LOUD on any corruption — unreadable,
    unparseable, or a broken schema — instead of silently treating it as absent/empty. EVERY
    reader (extract's subset seeding + commit, inspect / the correction loop) goes through here:
    silently reading a `{}`, a missing-field, or a wrong-`ok` record as empty would drop a
    still-unresolved failure (extract-failure.json) or a real generation (frames-manifest.json)
    from view, so a corrupt record would read as "all clear" (No Silent Fallback / Consistency).
    Returns {} ONLY when the file is genuinely absent — an existing-but-broken record never reads
    as empty. `require` enforces the kind-specific contract on top of the shared shape."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(
            f"corrupt {name} {path}: {exc}\n"
            f"  refusing to treat a canonical run record as empty; inspect/repair or delete it deliberately."
        )
    if not isinstance(data, dict):
        raise SystemExit(f"corrupt {name} {path}: expected a JSON object, got {type(data).__name__}")
    for key in ("errors", "warnings", "rows"):
        if not isinstance(data.get(key), list):  # required list, not merely list-if-present
            raise SystemExit(f"corrupt {name} {path}: '{key}' must be a list")
    for key in ("errors", "warnings"):
        for item in data[key]:
            if not isinstance(item, str) or not item.strip():  # e.g. null / "" slipping through
                raise SystemExit(f"corrupt {name} {path}: every '{key}' entry must be a non-empty string")
    for row in data["rows"]:
        if not isinstance(row, dict) or not isinstance(row.get("state"), str) or not row.get("state"):
            raise SystemExit(f"corrupt {name} {path}: every 'rows' entry needs a non-empty string 'state'")
    require(data, path, name)
    return data


def _require_complete_manifest(data: dict, path: Path, name: str) -> None:
    if data.get("ok") is not True:
        raise SystemExit(f"corrupt {name} {path}: a published frames manifest must have 'ok': true")


def _require_failure_evidence(data: dict, path: Path, name: str) -> None:
    if data.get("ok") is not False:
        raise SystemExit(f"corrupt {name} {path}: failure evidence must have 'ok': false")
    if not data["errors"]:
        raise SystemExit(f"corrupt {name} {path}: failure evidence must have a non-empty 'errors' list")
    # every diagnostic is a per-state message (`<state>: ...`) — the correction loop keys on the
    # state prefix, so a prefix-less or empty entry is a silently-lost failure (e.g. a `null`
    # entry would be dropped by the per-state merge and delete the whole record on next success).
    for key in ("errors", "warnings"):
        for item in data[key]:
            if ":" not in item or not item.split(":", 1)[0].strip():
                raise SystemExit(f"corrupt {name} {path}: every '{key}' entry must be state-scoped ('<state>: ...'), got {item!r}")


def load_frames_manifest(path: Path) -> dict:
    """Read a published frames-manifest.json (a COMPLETE generation), failing loud on corruption
    or a broken schema (`ok`:true, required `rows`/`errors`/`warnings` lists, rows carry a
    `state`). Returns {} only when genuinely absent (No Silent Fallback — see _load_validated)."""
    return _load_validated(path, "frames manifest", _require_complete_manifest)


def load_failure_evidence(path: Path) -> dict:
    """Read extract-failure.json (the run's unresolved per-state failures), failing loud on
    corruption or a broken schema (`ok`:false, non-empty state-scoped `errors`, `warnings`/`rows`
    lists). Returns {} only when genuinely absent (No Silent Fallback — see _load_validated)."""
    return _load_validated(path, "failure evidence", _require_failure_evidence)


def _require_generation_consistency(run_dir: Path, manifest: dict, name: str,
                                    allow_pending_states: bool = False) -> None:
    """Beyond JSON schema, a published generation must AGREE with the physical frame tree and the
    request. Frames and the manifest are published together as one transaction, so a disagreement
    means corruption/staleness: fail loud rather than let a consumer build output from stale,
    partial, or orphan frames (Consistency / No Silent Fallback). Checks:
      - every request state has exactly one row (no missing state, no duplicate row);
      - no physical frame state dir is an orphan the manifest omits;
      - every row's canonical frames exist on disk.

    `allow_pending_states` (관찰자 전용 — 큐레이션 뷰): 아직 생성되지 않은 요청 상태
    (manifest 행도 없고 물리 프레임도 없음)는 '진행 중'으로 허용한다. 부분 추출이
    정식 흐름(단계별 생성·증분 추출)이 된 뒤 뷰가 미생성 상태 때문에 죽으면 안 된다.
    소비자(compose/export 등)는 기본값(False)으로 완결 세대를 계속 강제한다."""
    frames_root = run_dir / "frames"
    try:
        request = load_request(run_dir)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"cannot read sprite-request.json for {run_dir}: {exc}")
    request_states = set(request.get("states", {}))
    row_states = [row["state"] for row in manifest["rows"]]
    dupes = sorted({s for s in row_states if row_states.count(s) > 1})
    if dupes:
        raise SystemExit(f"corrupt {name} {run_dir}: duplicate manifest rows for state(s) {dupes}")
    row_state_set = set(row_states)
    # request states and manifest row states must match EXACTLY, both directions: a missing row is
    # an incomplete generation, an extra row is a stale/unknown state some consumers would render
    # while serve (request-driven) hides it — a per-consumer divergence.
    missing = sorted(request_states - row_state_set)
    if missing:
        pending_only = [
            m for m in missing
            if not (run_dir / frames_dir_rel(request, m)).is_dir()
        ]
        if not (allow_pending_states and pending_only == missing):
            raise SystemExit(f"corrupt {name} {run_dir}: manifest missing row(s) for request state(s) {missing} — incomplete generation")
    unknown = sorted(row_state_set - request_states)
    if unknown:
        raise SystemExit(f"corrupt {name} {run_dir}: manifest has row(s) for state(s) {unknown} not in the request (stale/unknown state)")
    # 물리 고아 탐지 (경로 기반): 캐노니컬 프레임을 직접 담은 모든 디렉토리가
    # 어떤 row 의 파일 디렉토리이거나 요청 상태의 예약 위치여야 한다.
    row_dirs = set()
    for row in manifest["rows"]:
        for rel in row.get("files") or []:
            if isinstance(rel, str):
                row_dirs.add(str(Path(rel).parent))
    physical_dirs = set()
    if frames_root.is_dir():
        for frame in frames_root.rglob("frame-*.png"):
            if frame.name.endswith(".plain.png") or frame.parent.name == "orig":
                continue
            physical_dirs.add(str(Path("frames") / frame.parent.relative_to(frames_root)))
    orphan = sorted(physical_dirs - row_dirs)
    if orphan:
        raise SystemExit(f"corrupt {name} {run_dir}: physical frames under {orphan} have no manifest row (orphan/stale generation)")
    request_states_spec = request.get("states", {})
    for row in manifest["rows"]:
        state = row["state"]
        files = row.get("files")
        if not isinstance(files, list) or not files:
            raise SystemExit(f"corrupt {name} {run_dir}: manifest row '{state}' has no frame files (empty generation)")
        prefix = frames_dir_rel(request, state) + "/"
        for rel in files:
            if not isinstance(rel, str) or not rel.startswith(prefix):
                raise SystemExit(f"corrupt {name} {run_dir}: row '{state}' file {rel!r} is not under {prefix} (state boundary)")
            if not (run_dir / rel).is_file():
                raise SystemExit(f"corrupt {name} {run_dir}: manifest row '{state}' references missing frame {rel}")
        # the canonical physical frames for this state must EXACTLY equal the row's files — no
        # missing (the `files:[]` / deleted-frames case) and no extra (a stale frame on disk).
        state_dir = run_dir / frames_dir_rel(request, state)
        physical = sorted(
            f"{prefix}{f.name}" for f in state_dir.glob("frame-*.png") if not f.name.endswith(".plain.png")
        ) if state_dir.is_dir() else []
        if physical != sorted(files):
            raise SystemExit(f"corrupt {name} {run_dir}: row '{state}' files {sorted(files)} != physical canonical frames {physical}")
        # a complete generation has exactly the request's frame count for the state —
        # 행 프레임 풀 = primary + 선언된 테이크들 (takes 1급 계약)
        state_spec = request_states_spec.get(state, {})
        expected = int(state_spec.get("frames", len(files)))
        expected += sum(int(take.get("frames", 0)) for take in (state_spec.get("takes") or []))
        if len(files) != expected:
            raise SystemExit(f"corrupt {name} {run_dir}: row '{state}' has {len(files)} frame(s), request expects {expected}")
        if "frames" in row and row["frames"] != len(files):
            raise SystemExit(f"corrupt {name} {run_dir}: row '{state}' row.frames={row['frames']} != {len(files)} files")


def load_consistent_frames_manifest(run_dir: Path, name: str = "frames manifest",
                                     allow_pending_states: bool = False) -> dict:
    """For readers that TOLERATE an ungenerated run (serve scaffold, inspect from raw): return the
    validated + consistent manifest if present; {} only when the run genuinely has NO generation
    (no manifest AND no physical frame dirs); fail loud if the manifest is corrupt/inconsistent, OR
    absent while physical frames exist (an orphan/stale generation — not a fresh scaffold).
    `allow_pending_states=True` (뷰 전용) 는 아직 생성 전인 요청 상태의 행 부재를 허용한다."""
    frames_root = run_dir / "frames"
    manifest = load_frames_manifest(frames_root / "frames-manifest.json")
    if not manifest:
        physical = sorted(d.name for d in frames_root.iterdir() if d.is_dir()) if frames_root.is_dir() else []
        if physical:
            raise SystemExit(
                f"orphan frames in {run_dir}: physical frame dir(s) {physical} exist but "
                f"frames/frames-manifest.json is absent — not a fresh scaffold. Re-extract or remove them."
            )
        return {}
    _require_generation_consistency(run_dir, manifest, name, allow_pending_states=allow_pending_states)
    return manifest


def require_frames_manifest(run_dir: Path) -> dict:
    """Gate for a finished-generation consumer (compose / export / preview / gif / cycle): the
    published frames manifest must be present, schema-valid, AND consistent with the physical frame
    tree + request (No Silent Fallback / Consistency). A consumer of a completed generation must
    call this before reading physical frames, so it never silently produces output from a missing,
    broken, stale, partial, or orphan generation."""
    manifest = load_consistent_frames_manifest(run_dir)
    if not manifest:
        raise SystemExit(
            f"frames/frames-manifest.json not found in {run_dir}; run a successful extract before "
            f"consuming this generation."
        )
    return manifest


def _merged_failure_lists(prior: dict, result: dict, target_states: set, all_states: set):
    """Compute the union of the run's CURRENTLY-UNRESOLVED per-state failures. A subset
    `--states` extract only determines the outcome of the states it targets, so carry forward
    prior failures for untouched states and replace the target states with this attempt's
    outcome (a target state that succeeded drops out). Warnings are scoped to states that still
    have an error, so a resolved state never leaves a stray warning in the failure evidence.
    Returns (errors, warnings); empty errors means every recorded failure is resolved."""
    def _state_of(message: object):
        head = str(message).split(":", 1)[0]
        return head if head in all_states else None

    kept_errors = [e for e in prior.get("errors", []) if _state_of(e) is not None and _state_of(e) not in target_states]
    new_errors = [e for e in result.get("errors", []) if _state_of(e) is not None]
    merged_errors = kept_errors + new_errors
    unresolved = {str(e).split(":", 1)[0] for e in merged_errors}
    kept_warnings = [w for w in prior.get("warnings", []) if _state_of(w) not in target_states and _state_of(w) in unresolved]
    new_warnings = [w for w in result.get("warnings", []) if _state_of(w) in unresolved]
    return merged_errors, kept_warnings + new_warnings


def _commit_generation(run_dir: Path, staging: Path | None, result: dict, target_states: set, all_states: set) -> None:
    """Advance the run's two canonical surfaces — the frames/ generation and the per-state
    failure evidence (extract-failure.json) — as ONE transaction under a single publish_guard.

    `staging` is the new complete frames dir to swap into frames/ on success, or None to leave
    frames/ untouched on failure. The evidence is (re)written from the merged unresolved
    failures, or removed when none remain. Either BOTH surfaces advance or, on any I/O failure,
    both roll back to their pre-commit state (Atomicity/Consistency). Because the whole commit
    holds publish_guard, a reader under read_guard never observes the new frames alongside a
    stale failure record (Isolation) — the old defect where a swapped-in generation and a not-
    yet-merged prior failure were briefly visible together."""
    frames_final = run_dir / "frames"
    evidence = run_dir / "extract-failure.json"
    frames_backup = run_dir / ".frames.sg-backup"
    evidence_backup = run_dir / ".extract-failure.sg-backup"

    def _discard(p: Path) -> None:
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        elif p.exists():
            p.unlink()

    with publish_guard(run_dir):
        prior = load_failure_evidence(evidence)  # fail-loud on a corrupt/broken-schema record
        merged_errors, merged_warnings = _merged_failure_lists(prior, result, target_states, all_states)

        _discard(frames_backup)
        _discard(evidence_backup)
        frames_backed_up = False
        frames_swapped = False
        evidence_backed_up = False
        evidence_written = False
        try:
            if staging is not None:
                if frames_final.exists():
                    frames_final.rename(frames_backup)
                    frames_backed_up = True
                staging.rename(frames_final)
                frames_swapped = True
            if evidence.exists():
                evidence.rename(evidence_backup)
                evidence_backed_up = True
            if merged_errors:
                payload = dict(result)
                payload["ok"] = False
                payload["errors"] = merged_errors
                payload["warnings"] = merged_warnings
                atomic_write_text(evidence, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
                evidence_written = True
            # else: leave evidence absent — every recorded per-state failure is resolved
        except BaseException:
            # roll BOTH surfaces back to their pre-commit state, in reverse order
            if evidence_written:
                _discard(evidence)
            if evidence_backed_up and not evidence.exists():
                evidence_backup.rename(evidence)
            if frames_swapped:
                _discard(frames_final)
                if frames_backed_up:
                    frames_backup.rename(frames_final)
            elif frames_backed_up and not frames_final.exists():
                frames_backup.rename(frames_final)
            raise
        _discard(frames_backup)
        _discard(evidence_backup)


def _run(args: argparse.Namespace):
    if args.fringe_key_threshold < args.key_threshold:
        raise SystemExit("--fringe-key-threshold must be greater than or equal to --key-threshold")
    if args.fringe_unmix_reach is not None and args.fringe_unmix_reach < 0:
        raise SystemExit("--fringe-unmix-reach must be zero or positive")
    if args.spill_max_fraction is not None and args.spill_max_fraction < 0:
        raise SystemExit("--spill-max-fraction must be zero or positive")

    run_dir = args.run_dir.expanduser().resolve()
    acquire_run_dir_lock(run_dir, "extract_sprite_row_frames")
    try:
        return _run_locked(args, run_dir)
    finally:
        # 작업 단위 상호배제 — atexit 까지 쥐고 있으면 장수 프로세스(테스트 러너 등)가
        # in-process 추출 뒤 heal_run 서브프로세스를 자기 락으로 막는다.
        release_run_dir_lock(run_dir)


def _run_locked(args: argparse.Namespace, run_dir: Path):
    request = load_request(run_dir)
    # Sparse-floor SSoT is the request's subject profile; the CLI flag is an
    # explicit override only. Profile-derived values are NOT stamped into
    # extract_args (frames are a derived cache of raw + request + engine, so a
    # later subject change must re-resolve on heal); explicit flags are.
    args._subject_kind = subject_kind(request)
    args._min_used_pixels_explicit = args.min_used_pixels is not None
    if args.min_used_pixels is None:
        args.min_used_pixels = default_min_used_pixels(request)
    # 크로마 튜너블의 SSoT 는 request JSON `chroma` — CLI 는 명시 override 만.
    # 실제 적용값은 request 에 되써서 런이 스스로 재현 가능하게 남긴다.
    chroma_config = dict(request.get("chroma") or {})
    unmix_reach = (
        args.fringe_unmix_reach
        if args.fringe_unmix_reach is not None
        else int(chroma_config.get("unmix_reach", 4))
    )
    if unmix_reach < 0:
        raise SystemExit("chroma.unmix_reach must be zero or positive")
    spill_max_fraction = (
        args.spill_max_fraction
        if args.spill_max_fraction is not None
        else float(chroma_config.get("spill_max_fraction", 0.005))
    )
    if spill_max_fraction < 0:
        raise SystemExit("chroma.spill_max_fraction must be zero or positive")
    chroma_mode = (
        args.chroma_mode
        if args.chroma_mode is not None
        else str(chroma_config.get("mode", CHROMA_RGB))
    )
    if chroma_mode not in CHROMA_MODES:
        raise SystemExit("chroma.mode must be 'rgb' or 'ycbcr'")
    decontam_mode = (
        args.decontam
        if args.decontam is not None
        else str(chroma_config.get("decontam", OFF))
    )
    if decontam_mode not in DECONTAM_MODES:
        raise SystemExit("chroma.decontam must be 'off', 'auto' or 'palette'")
    effective_chroma = {
        **chroma_config,
        "mode": chroma_mode,
        "unmix_reach": unmix_reach,
        "spill_max_fraction": spill_max_fraction,
    }
    # Recorded once it is in play, so a run keyed before decontam existed keeps its request bytes.
    if decontam_mode != OFF or "decontam" in chroma_config:
        effective_chroma["decontam"] = decontam_mode
    decontam_kwargs = {} if decontam_mode == OFF else {"decontam": decontam_mode}
    if effective_chroma != chroma_config:
        request["chroma"] = effective_chroma
        atomic_write_text(
            run_dir / REQUEST_FILENAME,
            json.dumps(request, ensure_ascii=False, indent=2) + "\n",
        )
    states = list(request["states"]) if args.states == "all" else [state.strip() for state in args.states.split(",") if state.strip()]
    cell_width, cell_height, safe_margin_x, safe_margin_y = cell_geometry(request["cell"])
    fit_config = request.get("fit") or {}
    chroma_key = tuple(int(value) for value in request["chroma_key"]["rgb"])
    # Build the new frames in a staging dir, then swap it into place as one generation under
    # publish_guard (below). Extract rewrites many frame files; without this, a live curation
    # reader (serve_curation read_guard) would observe a mix of old/new frame generations
    # mid-extract. The manifest records the FINAL `frames/<state>/...` paths regardless of the
    # staging write location. Writer-writer exclusion stays the separate `.sprite-gen.lock`.
    frames_final = run_dir / "frames"
    frames_root = run_dir / ".frames.sg-staging"
    target = set(states)
    # A subset `--states` re-extract (auto-correction / single-row regeneration) must preserve
    # the states it is NOT rebuilding — the staging generation, which is swapped in whole, is
    # seeded with those states' current frames and carries their prior manifest rows, so the
    # swap replaces only the rebuilt states and never deletes the others (SSoT/Idempotency).
    # Read+validate the prior manifest FIRST, before staging is even created: a corrupt prior
    # generation fails loud here (No Silent Fallback), so the prior generation stays byte-intact
    # and we never publish an incomplete manifest that disagrees with the carried frame tree.
    rows = []
    if frames_final.is_dir():
        prior_manifest = load_frames_manifest(frames_final / "frames-manifest.json")
        rows = [row for row in prior_manifest.get("rows", []) if row.get("state") not in target]
    if frames_root.exists():
        shutil.rmtree(frames_root)
    frames_root.mkdir(parents=True)
    if frames_final.is_dir():
        for state_name in request["states"]:
            if state_name not in target:
                rel = frames_dir_rel(request, state_name).removeprefix("frames/")
                src = frames_final / rel
                if src.is_dir():
                    (frames_root / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(src, frames_root / rel)
    all_errors: list[str] = []
    all_warnings: list[str] = []

    pixel_unfake = bool(fit_config.get("pixel_unfake"))
    # 기본 = 셀과 동일(1:1) — 생성 프롬프트가 "TRUE 셀xN pixel grid" 를 명시하는
    # 현행 레시피에서 원본 그리드를 그대로 따라간다. 청키 2x 룩을 원할 때만
    # 절반 값(예: 셀 64 + 로지컬 32)을 명시한다. (2026-07-05, 이전 기본은 usable//2)
    # 배율·유효 논리 높이의 SSoT 는 `curation.pixel_snap_scale` / `effective_logical_height`
    # 다 — 여기서 식을 손으로 복제하면 소비자(웹뷰·compose)와 조용히 갈린다 (원칙 1).
    pp_scale = pixel_snap_scale(request) or 1
    logical_height = effective_logical_height(request) or cell_height
    logical_width = max(1, cell_width // pp_scale)
    # 정수 격자가 선언을 반올림해 무효로 만들면 관측시킨다 — 아무 일도 안 하는 값이
    # 요청 파일에 남아 라벨과 지문만 오염시키던 조용한 실패다 (원칙 6, maintainer 2026-07-25).
    declared_logical_height = fit_config.get("logical_height")
    if (pixel_unfake and declared_logical_height is not None
            and int(declared_logical_height) != logical_height):
        all_warnings.append(
            f"fit.logical_height={declared_logical_height} is not applied as declared: the "
            f"integer logical grid rounds it to {logical_height} (scale {pp_scale}x). Declare a "
            f"divisor of cell height {cell_height} (e.g. {cell_height}, {max(1, cell_height // 2)}) "
            f"for a chunkier look, or drop the key — as declared it changes nothing.")
    pp_detail_bias = bool(fit_config.get("detail_bias", True))
    # 기본 48 (24 에서 상향, 2026-07-17): run-wide 팔레트는 배치의 모든 행이 나눠 쓴다.
    # 24 는 다상태 배치(hero 36상태×150프레임)에서 희소 포인트 컬러를 굶겼다 —
    # population median-cut 이 금색(머리끈·목걸이) 클러스터를 갈색 박스에 흡수해
    # 디테일이 통째로 사라졌다 (실측: 24색 배치 팔레트에서 금색 최근접 ΔRGB 59,
    # 48색이면 5.5). 레트로 감축이 필요한 런은 request `fit.palette_size` 로 명시한다.
    palette_size = int(fit_config.get("palette_size", 48))
    # 원본 화질 표시 쌍둥이(orig/)의 배율 상한: 배율 자체는 행별 네이티브 비율로
    # 정한다 (_orig_display_scale). 고정 ×4 캡은 raw 피치가 4px 를 넘는 런에서
    # 다운스케일 열화를 만들어 "원본" 뷰가 원본이 아니게 됐다 (synthetic_fixture_b down
    # 피치 ~19px → 4.8× 축소 뭉갬, maintainer 발견 2026-07-23). 상한은 파일/메모리
    # 바운드일 뿐 화질 정책이 아니다.
    plain_display_cap = max(1, 2048 // max(1, cell_width, cell_height))

    def _orig_display_scale(components: list, frames: list) -> int:
        """행별 orig 트윈 배율 = 네이티브 비율의 ceil (다운스케일 금지, cap 바운드).

        ratio = 컴포넌트 crop 크기 / 최종 콘텐츠 bbox 크기 (축별 max). S ≥ ratio 면
        fit_component_to_bbox 의 리샘플이 경미한 업스케일이 돼 raw 블록이 뭉개지지
        않는다. 트윈 = 셀×S 정사각이라는 셀 좌표 계약은 그대로다."""
        ratio = 0.0
        for component, frame in zip(components, frames):
            frame_bbox = frame.getbbox()
            comp_bbox = component.getbbox()
            if frame_bbox is None or comp_bbox is None:
                continue
            ratio = max(
                ratio,
                (comp_bbox[2] - comp_bbox[0]) / max(1, frame_bbox[2] - frame_bbox[0]),
                (comp_bbox[3] - comp_bbox[1]) / max(1, frame_bbox[3] - frame_bbox[1]),
            )
        return min(plain_display_cap, max(1, math.ceil(ratio)))

    pending: list = []

    def finalize_state(state: str, frames: list, frame_count: int, method: str,
                       plain_frames: list | None = None, orig_frames: list | None = None,
                       input_grids: list | None = None, labels: list | None = None,
                       takes: list | None = None) -> None:
        rel_dir = frames_dir_rel(request, state)  # e.g. frames/down/idle (taxonomy) | frames/down_idle (legacy)
        state_dir = frames_root / rel_dir.removeprefix("frames/")
        state_dir.mkdir(parents=True, exist_ok=True)
        output_paths = []
        for index, frame in enumerate(frames):
            output = state_dir / f"frame-{index}.png"
            atomic_save_image(frame, output)
            output_paths.append(f"{rel_dir}/frame-{index}.png")  # final location (staging is swapped in)
        # 픽셀 언페이크 전 원본 변형(.plain.png) — curation.json `pixel_unfake: false`
        # 굽기(compose)가 이 셀 크기 쌍둥이를 읽는다. 아틀라스 슬롯 = 셀 크기라 여긴
        # 셀 해상도로 유지한다 (compose_atlas 가 정확히 셀 크기를 요구, 기하 불변).
        plain_paths = []
        if plain_frames is not None:
            for index, frame in enumerate(plain_frames):
                output = state_dir / f"frame-{index}.plain.png"
                atomic_save_image(frame, output)
                plain_paths.append(f"{rel_dir}/frame-{index}.plain.png")
        # 원본 화질 표시용 고해상 쌍둥이 — 큐레이션뷰 pp 해제 토글이 읽는다. 셀 크기
        # .plain.png 는 확대 시 흐리므로 별도 서브폴더(orig/)에 S×셀로 굽는다. 서브폴더라
        # frame-*.png glob 소비자(inspect/measure/compose)와 충돌하지 않고 순수 표시용이다.
        orig_paths = []
        if orig_frames is not None:
            orig_dir = state_dir / "orig"
            orig_dir.mkdir(parents=True, exist_ok=True)
            for index, frame in enumerate(orig_frames):
                output = orig_dir / f"frame-{index}.png"
                atomic_save_image(frame, output)
                orig_paths.append(f"{rel_dir}/orig/frame-{index}.png")

        errors, warnings, frame_records = inspect_frames(frames, chroma_key, args)
        all_errors.extend(f"{state}: {error}" for error in errors)
        all_warnings.extend(f"{state}: {warning}" for warning in warnings)
        row = {
            "state": state,
            "frames": frame_count,
            "method": method,
            "files": output_paths,
            "frame_records": frame_records,
            "ok": not errors,
            # 파생 캐시 키 — 이 행을 구운 엔진 리비전. heal_run 이 현재 엔진과
            # 비교해 stale 행을 raw 에서 자동 재유도한다 (self-heal).
            "engine_revision": engine_revision(),
        }
        if labels and any(labels):
            row["labels"] = labels
        if takes:
            row["takes"] = takes
        if plain_paths:
            row["plain_files"] = plain_paths
        if orig_paths:
            row["orig_files"] = orig_paths
        if input_grids is not None and any(g is not None for g in input_grids):
            # 프레임별 검출 입력 격자(셀 좌표 절단선) — 큐레이터 원본 뷰 오버레이용
            row["input_grids"] = input_grids
        rows.append(row)

    def _load_strip(state: str, tag: str, rel: str, frame_count: int) -> Image.Image | None:
        raw_path = run_dir / rel
        if not raw_path.is_file():
            all_errors.append(f"{tag}: missing raw strip {raw_path}")
            return None
        with Image.open(raw_path) as opened:
            if chroma_mode == CHROMA_YCBCR:
                ycc_notes: list[str] = []
                strip = remove_chroma_background_ycbcr(opened, chroma_key, ycc_notes, **decontam_kwargs)
                all_warnings.extend(f"{tag}: {note}" for note in ycc_notes)
            else:
                strip = remove_chroma_background(
                    opened,
                    chroma_key,
                    args.key_threshold,
                    args.fringe_key_threshold,
                    args.fringe_delta,
                    unmix_reach=unmix_reach,
                    spill_max_fraction=spill_max_fraction,
                    **decontam_kwargs,
                )
        return separate_fused_poses(strip, frame_count, fit_config, args.segmentation, state)

    def _snap_strip(tag: str, strip: Image.Image, frame_count: int) -> dict[str, Any] | None:
        """한 생성 스트립(primary 또는 take)을 컴포넌트 분리→합의 스냅→캡까지.

        프레임별 픽셀 언페이크 (2026-07-05 재설계, 2026-07-20 per-frame 확정): 포즈
        컴포넌트를 먼저 분리한 뒤 각 프레임마다 피치·위상을 독립 검출해 **자기
        검출값으로** 스냅한다. 스트립 전역 단일 격자는 프레임 간 위상 드리프트로
        미끄러졌고(maintainer 관찰: "격자가 픽셀에 안 맞음"), 합의 피치 강제는 측정차를
        폭 전체에 누적시켰다(maintainer 관찰: "눈이 반쪽", plan per-frame-pixel-grid).
        스트립(=한 번의 생성) 단위 합의는 검출 실패 프레임의 fallback 전용이다
        — 테이크마다 생성이 달라 블록 크기가 다를 수 있어 합의도 스트립 단위다.
        """
        images = extract_component_images(strip, frame_count)
        method = "components"
        if images is None:
            if not args.allow_slot_fallback:
                all_errors.append(f"{tag}: could not extract {frame_count} sprite components")
                return None
            slot_width = strip.width / frame_count
            images = [
                strip.crop((round(i * slot_width), 0, round((i + 1) * slot_width), strip.height))
                for i in range(frame_count)
            ]
            method = "slots-explicit"
        images = tighten_components(images)
        # 프레임 자체 검출 (피치·위상) 이 1순위 진실이다. 프레임별 검출값의
        # 중앙값(합의)은 검출 실패 프레임의 fallback 전용으로만 계산한다 —
        # 합의를 프레임에 강제하면 측정차가 폭 전체에 누적된다 (아래 스냅 루프 주석).
        # 피치는 소수이고 축마다 다를 수 있다 — AI 가 그린 블록은 정수 픽셀로 떨어지지
        # 않고(예: 17.24), 비균등 리스케일된 생성물은 가로/세로 블록 크기가 어긋난다.
        # 정수로 반올림하면 그 오차가 폭 전체에 누적돼 셀 경계가 블록 한가운데를 지난다.
        # 측정은 소수·축별로 하고, 격자선은 `_grid_edges` 가 정수로 확정한다.
        hint = int(fit_config.get("pitch_hint", 0))
        grids = [detect_pixel_grid(component) for component in images]

        def _consensus(axis: int) -> float:
            confident = sorted(g[0][axis] for g in grids if g[0][axis] >= 2.0)
            if confident:
                # 붕괴한 프레임(참 피치의 약수로 떨어진 값)이 중앙값을 오염시킨다 —
                # down_carry_run 은 6 프레임 중 절반이 3.00 으로 무너져 합의가 5.00 이 됐다.
                # 스트립 안에서 참 피치는 거의 같으므로, 최대값의 60% 미만은 붕괴로 보고 버린다.
                ceiling = confident[-1]
                trusted = [p for p in confident if p >= ceiling * 0.6]
                dropped = len(confident) - len(trusted)
                if dropped:
                    all_warnings.append(
                        f"{tag}: dropped {dropped} collapsed per-frame pitch(es) below {ceiling * 0.6:.2f}"
                    )
                return trusted[len(trusted) // 2]
            if hint >= 2:
                all_warnings.append(
                    f"{tag}: pitch from fit.pitch_hint={hint} (all per-frame detections inconclusive)"
                )
                return float(hint)
            strip_pitch, _ = detect_pixel_grid(strip)
            if strip_pitch[axis] >= 2.0:
                all_warnings.append(
                    f"{tag}: pitch from whole-strip detection={strip_pitch[axis]:.2f}"
                )
            return strip_pitch[axis]

        consensus_x, consensus_y = _consensus(0), _consensus(1)
        # 세컨드 오피니언 (perfectpixel unfake 이식): 동일색 런 최빈값으로 축별
        # 피치를 따로 추정해 합의 피치와 교차검증한다. 경고 전용 — 스냅은 아래에서
        # 계속 detect_pixel_grid 합의만 쓴다 (자동 교체 금지, No Silent Fallback).
        runlen_axes = [estimate_pixel_grid_runlen(component) for component in images]

        def _runlen_consensus(axis: int) -> float:
            confident = sorted(e[axis] for e in runlen_axes if e[axis] >= 2.0)
            return confident[len(confident) // 2] if confident else 1.0

        for note in crosscheck_pitch_runlen(
            (consensus_x, consensus_y), (_runlen_consensus(0), _runlen_consensus(1))
        ):
            all_warnings.append(f"{tag}: {note}")
            print(f"[pitch-crosscheck] {tag}: {note}", file=sys.stderr)
        # 피치 중재 (하모닉 오검출 방어): 세컨드 오피니언과 크게 어긋나면 셀 균일도
        # 실측으로 승자 채택 — 채택 결과는 경고로 관측된다 (arbitrate_pitch docstring).
        # 위상은 주고받지 않는다 — 채점도 스냅도 각자 `_best_phase` 로 실측한다
        # (plan `frame-pitch-consensus-eats-a-row`). 프레임 검출 위상을 넘겨 그대로
        # 돌려받던 인자/반환은 읽는 곳이 없어 걷어냈다.
        (consensus_x, consensus_y), _pitch_src = arbitrate_pitch(
            images, (consensus_x, consensus_y),
            (_runlen_consensus(0), _runlen_consensus(1)), tag, all_warnings)
        # 프레임 자체 검출 격자가 1순위 진실이다 (maintainer 2026-07-20, plan
        # sprite-gen/per-frame-pixel-grid): 합의 피치를 프레임에 강제하면 측정차
        # (0.5px/셀 수준)가 폭 전체에 누적돼 경계가 블록 중앙을 지난다 (회귀
        # synthetic_fixture_a down_jump frame-0: 합의 13.00 vs 자체 12.50 → 눈이 반쪽).
        # 단 own 채택은 합의 '피치 패밀리'(비율 1.1) 이내에서만이다 — 하모닉/붕괴
        # 오검출(×2/×3·÷2/÷3)까지 믿으면 한 프레임의 거대 native 가
        # conform_row_logical 의 행 일관 배율을 끌어내려 행 전체가 붕괴한다
        # (회귀 synthetic_fixture_a up_run frame-2, 2026-07-22 — 판정 근거는
        # resolve_frame_pitch docstring). 패밀리 밖 = 합의로 스냅하고 프레임별
        # 경고로 관측한다 (No Silent Fallback). 합의는 자체 검출이 실패한
        # 프레임의 fallback 이기도 하다. 기록(cut_edges)은 실제 샘플링한 그
        # 선이라 표시 격자 = 샘플링 진실 (maintainer 확정 2026-07-18) 유지.
        snapped = []
        cut_edges: list[tuple[list[int], list[int]] | None] = []
        used_pitches: list[tuple[float, float]] = []
        for index, (component, ((own_x, own_y), _own_phase)) in enumerate(zip(images, grids)):
            if min(own_x, own_y) >= 2.0:
                (use_x, use_y), outlier = resolve_frame_pitch(
                    (own_x, own_y), (consensus_x, consensus_y))
                if outlier:
                    all_warnings.append(
                        f"{tag}: frame {index} own pitch {own_x:.2f}x{own_y:.2f} is outside the "
                        f"consensus pitch family {consensus_x:.2f}x{consensus_y:.2f} — "
                        f"harmonic/collapsed misdetection; snapped at consensus")
            elif min(consensus_x, consensus_y) >= 2.0:
                use_x, use_y = consensus_x, consensus_y
                all_warnings.append(
                    f"{tag}: frame {index} pitch detection inconclusive — consensus fallback "
                    f"{consensus_x:.2f}x{consensus_y:.2f}")
            else:
                snapped.append(component)
                cut_edges.append(None)
                used_pitches.append((1.0, 1.0))
                continue
            # 위상은 엣지 히스토그램의 무게중심(`_axis_refine` 반환값)이 아니라 실제
            # 셀 균일도로 다시 고른다 (maintainer 관측 2026-07-25 "눈이 8칸이어야 하는데 7칸",
            # synthetic_fixture_b down_jump frame-0). 히스토그램 위상은 1차원 신호의 근사라
            # 참 위상에서 반 칸까지 밀린다 — 실측: 피치 13.00 에서 검출 위상 y=2.02 vs
            # 실측 최적 8.12 (차이 6.1 ≈ pitch/2). `refine_edges_to_boundaries` 는
            # ±pitch/3 창 안에서만 절단선을 당기므로 이 크기의 위상 오차는 구조적으로
            # 복구되지 않고, 눈 4행이 3행으로 병합됐다. 피치가 고정된 상태에서 위상만
            # 비교하므로 균일도 지표의 '거친 격자 편애' 편향은 개입하지 않는다.
            frame_phase = _best_phase(component, (use_x, use_y))
            xs = _grid_edges(component.width, use_x, frame_phase[0])
            ys = _grid_edges(component.height, use_y, frame_phase[1])
            xs, ys = refine_edges_to_boundaries(component, xs, ys, (use_x, use_y))
            snapped.append(snap_by_edges(component, xs, ys, pp_detail_bias))
            cut_edges.append((xs, ys))
            used_pitches.append((use_x, use_y))
        rounded = [(round(px_, 2), round(py_, 2)) for (px_, py_) in used_pitches]
        def _pitch_repr(pair: tuple[float, float]):
            return pair[0] if abs(pair[0] - pair[1]) < 0.05 else pair
        pitch = (_pitch_repr(rounded[0]) if len(set(rounded)) == 1
                 else [_pitch_repr(pair) for pair in rounded])
        # 눌림 없음 — 스냅된 네이티브 논리 크기를 유지한다 (maintainer 확정 2026-07-14,
        # 옵트인 잔재까지 완전 제거 2026-07-17): 계약(logical_height)으로의 conform
        # 축소는 칸을 병합해 디테일을 갈라먹는다. 과거의 `fit.conform: true` 옵트인은
        # 제거된 결정이 플래그 하나로 되살아나는 회귀 경로였다 (회귀 2026-07-17:
        # 높이 통일 시도가 이 플래그로 재발) — 선언되어 있으면 요란하게 거부한다.
        # 물리 한계(셀에서 바닥 마진만 지킴)만 캡으로 강제하고, 캡에 걸리면 관측
        # 가능하게 경고한다. 캡과 안전영역의 판정은 `safe_area_fit` 하나다.
        if fit_config.get("conform") is not None:
            raise SystemExit(
                "fit.conform was removed (maintainer 2026-07-14/17): native logical size is "
                "the only behavior — squashing to logical_height merges cells and eats "
                "detail. Remove the key from sprite-request.json.")
        fit = safe_area_fit([(s.width, s.height) for s in snapped], cell_width, cell_height,
                            safe_margin_x, safe_margin_y, pp_scale)
        (cap_w, cap_h), (safe_w, safe_h) = fit["cap"], fit["safe"]
        over = [f"{i}:{snapped[i].width}x{snapped[i].height}" for i in fit["over"]]
        if over:
            all_warnings.append(
                f"{tag}: native logical exceeds the physical cap "
                f"{cap_w}x{cap_h} — capped frames (reroll candidates): {', '.join(over)}")
        # 안전영역(사방 여백 준수 상한)은 넘었지만 물리캡 이내 = 여백 침범.
        # 리롤 대상 아님 — 정보성 알림만 (maintainer 확정 2026-07-14).
        soft = [f"{i}:{snapped[i].width}x{snapped[i].height}" for i in fit["soft"]]
        if soft:
            all_warnings.append(
                f"{tag}: frames exceed the safe area {safe_w}x{safe_h} but fit "
                f"within the margin zone (informational, no action): {', '.join(soft)}")
        logical_frames = conform_row_logical(snapped, cap_w, cap_h, pp_detail_bias)
        return {"method": method, "pitch": pitch, "logical": logical_frames,
                "components": images, "cut_edges": cut_edges}

    total_steps = len(states) * 2  # 1패스(컴포넌트/스냅) + 2패스(팔레트/배치)
    progress_step = 0
    for state in states:
        _write_progress(run_dir, "extract", progress_step, total_steps, state, PROGRESS_PHASE_COMPONENTS)
        progress_step += 1
        if state not in request["states"]:
            raise SystemExit(f"unknown state in request: {state}")
        state_cfg = request["states"][state]
        frame_count = int(state_cfg["frames"])
        takes_cfg = state_cfg.get("takes") or []
        if takes_cfg and not pixel_unfake:
            all_errors.append(f"{state}: takes require fit.pixel_unfake")
            continue
        if not pixel_unfake:
            strip = _load_strip(state, state, raw_rel(request, state), frame_count)
            if strip is None:
                continue
            frames = extract_component_frames(strip, frame_count, cell_width, cell_height, safe_margin_x, safe_margin_y, fit_config)
            method = "components"
            if frames is None:
                if not args.allow_slot_fallback:
                    all_errors.append(f"{state}: could not extract {frame_count} sprite components")
                    continue
                frames = extract_slot_frames(strip, frame_count, cell_width, cell_height, safe_margin_x, safe_margin_y, fit_config)
                method = "slots-explicit"
            finalize_state(state, frames, frame_count, method)
            continue
        # 테이크 1급 계약: 한 상태의 프레임 풀 = primary 스트립 + 선언된 테이크들.
        # 각 스트립은 독립 생성이므로 따로 스냅하고(스트립별 합의 피치), 행 정합·
        # 팔레트·배치는 행 단위로 함께 한다. 어느 스트립 하나라도 실패하면 행 전체를
        # 이전 세대로 남긴다 (Atomicity — 부분 풀 게시 금지).
        specs: list[tuple[str, str, int, str]] | None = [
            (state, raw_rel(request, state), frame_count, "")]
        for take in takes_cfg:
            label = str(take.get("label") or "")
            if not label or "/" in label or label.startswith("."):
                all_errors.append(f"{state}: take needs a filesystem-safe label: {take!r}")
                specs = None
                break
            specs.append((f"{state}[{label}]", take_raw_rel(request, state, label),
                          int(take["frames"]), label))
        if specs is None:
            continue
        parts: list[dict[str, Any]] | None = []
        for tag, rel, count, label in specs:
            strip = _load_strip(state, tag, rel, count)
            part = _snap_strip(tag, strip, count) if strip is not None else None
            if part is None:
                parts = None
                break
            part.update({"label": label, "count": count, "raw": rel})
            parts.append(part)
        if parts is None:
            continue
        registered = register_row_frames([f for p in parts for f in p["logical"]])
        labels = None
        takes_summary = None
        if len(parts) > 1:
            labels = [
                f"{p['label']}#{i}" if p["label"] else ""
                for p in parts for i in range(p["count"])
            ]
            starts = [0]
            for p in parts[:-1]:
                starts.append(starts[-1] + p["count"])
            takes_summary = [
                {"label": p["label"] or None, "start": start, "frames": p["count"], "raw": p["raw"]}
                for p, start in zip(parts, starts)
            ]
        # 전/후 비교 쌍둥이(plain/orig)는 픽셀 언페이크 프레임의 최종 콘텐츠 bbox 가
        # 확정된 뒤(아래 pending 루프) 같은 풋프린트에 앉힌다 — 여기서는 원본
        # 컴포넌트만 보관한다. (이전: legacy fit 이 가용영역을 채워 pp 결과보다
        # 크게 앉음 → 토글 순간 크기가 튀어 품질 비교가 안 됐다.)
        pending.append({
            "state": state, "frame_count": len(registered), "method": parts[0]["method"],
            "pitch": parts[0]["pitch"] if len(parts) == 1 else [p["pitch"] for p in parts],
            "frames": registered,
            "components": [c for p in parts for c in p["components"]],
            "cut_edges": [e for p in parts for e in p["cut_edges"]],
            "labels": labels, "takes": takes_summary,
        })

    if pixel_unfake and pending:
        # 팔레트는 런 전체(모든 state 의 논리 프레임)에서 한 번 뽑아 공유한다 —
        # 프레임/행 간 색 흔들림(플리커) 제거 + 아이덴티티 색 고정.
        pinned = None if getattr(args, "repalette", False) else load_pinned_palette(run_dir)
        if pinned is not None:
            palette = pinned
            all_warnings.append(f"palette: pinned ({len(palette)} colors, {PALETTE_LOCK})")
        else:
            palette = build_shared_palette([f for entry in pending for f in entry["frames"]], palette_size)
            write_pinned_palette(run_dir, palette,
                                 f"batch:{','.join(entry['state'] for entry in pending)}")
            all_warnings.append(f"palette: rebuilt+pinned ({len(palette)} colors → {PALETTE_LOCK})")
        total_steps = progress_step + len(pending)  # 스킵된 행 반영 재산정
        outline_cfg = fit_config.get("outline", True)
        for entry in pending:
            _write_progress(run_dir, "extract", progress_step, total_steps, entry["state"], "pixel unfake")
            progress_step += 1
            quantized = [apply_palette(frame, palette) for frame in entry["frames"]]
            if outline_cfg:
                strength = 0.62 if outline_cfg is True else float(outline_cfg)
                quantized = [enforce_outline(frame, strength) for frame in quantized]
            left, top = row_placement(quantized, cell_width, cell_height, safe_margin_y, pp_scale, fit_config)
            ground_frames = bool(fit_config.get("ground_frames", True))
            # alpha-centroid 는 프레임별 가로 배치 — 행 union 공동 left 로는
            # register_row_frames 의 정합 잔차가 지터로 남는다.
            per_frame_centroid = str(fit_config.get("align_x", "foot-centroid")).lower() == "alpha-centroid"
            align_y = str(fit_config.get("align_y", "bottom")).lower()
            frames = [
                place_row_frame(
                    frame, cell_width, cell_height, pp_scale,
                    _alpha_centroid_row_left(frame, cell_width, pp_scale) if per_frame_centroid else left,
                    top, safe_margin_y, ground_frames, align_y)
                for frame in quantized
            ]
            # 전/후 비교 쌍둥이: 픽셀 언페이크 프레임의 최종 콘텐츠 bbox 와 같은 풋프린트에
            # 원본 컴포넌트를 앉힌다 (plain=셀 크기 굽기용, orig=S×셀 표시용). 빈 프레임은
            # 관측 가능하게 스킵 — 조용한 폴백 없음.
            plain_frames = []
            orig_scale = _orig_display_scale(entry["components"], frames)
            orig_frames = [] if orig_scale > 1 else None
            input_grids: list[dict | None] = []
            for index, (component, frame) in enumerate(zip(entry["components"], frames)):
                frame_bbox = frame.getbbox()
                if frame_bbox is None:
                    all_warnings.append(
                        f"{entry['state']}: frame {index} is empty — plain/orig twin skipped")
                    plain_frames.append(Image.new("RGBA", (cell_width, cell_height), (0, 0, 0, 0)))
                    if orig_frames is not None:
                        orig_frames.append(Image.new(
                            "RGBA", (cell_width * orig_scale, cell_height * orig_scale), (0, 0, 0, 0)))
                    input_grids.append(None)
                    continue
                plain, mapping = fit_component_to_bbox(component, cell_width, cell_height, frame_bbox)
                plain_frames.append(plain)
                if orig_frames is not None:
                    orig_frames.append(fit_component_to_bbox(
                        component, cell_width, cell_height, frame_bbox, orig_scale)[0])
                # 검출된 입력 격자(실제 절단선)를 쌍둥이(셀) 좌표로 매핑해 manifest 에 남긴다
                edges = entry["cut_edges"][index] if index < len(entry["cut_edges"]) else None
                if edges is not None and mapping is not None:
                    input_grids.append({
                        "x": [round(mapping["left"] + (e - mapping["crop_x"]) * mapping["ratio"], 1)
                              for e in edges[0]],
                        "y": [round(mapping["top"] + (e - mapping["crop_y"]) * mapping["ratio"], 1)
                              for e in edges[1]],
                    })
                else:
                    input_grids.append(None)
            finalize_state(entry["state"], frames, entry["frame_count"], entry["method"],
                           plain_frames=plain_frames, orig_frames=orig_frames,
                           input_grids=input_grids, labels=entry.get("labels"),
                           takes=entry.get("takes"))
        all_warnings.append(
            "pixel unfake: pitch=%s scale=%dx logical<=%dx%d palette=%d"
            % (",".join(str(entry["pitch"]) for entry in pending), pp_scale, logical_width, logical_height, len(palette))
        )

    result = {
        "ok": not all_errors,
        "engine": "component-row",
        "engine_revision": engine_revision(),
        # 이 생성에 실제로 쓰인 비기본 추출 플래그 — heal_run 재유도가 같은
        # 조건으로 재현하도록 기록한다 (조건 드리프트 = 조용한 결과 변화 금지).
        "extract_args": _nondefault_args(args),
        "run_dir": str(run_dir),
        "cell": request["cell"],
        "chroma_key": request["chroma_key"],
        "rows": rows,
        "errors": all_errors,
        "warnings": all_warnings,
    }
    all_state_names = set(request["states"])
    _clear_progress(run_dir)
    if result["ok"]:
        # Whole-generation atomicity: canonical frames/ only ever holds a COMPLETE generation.
        # Swap in the staging generation AND resolve this attempt's target states in the failure
        # evidence as ONE publish transaction — a subset --states extract does not touch the other
        # states, so their unresolved failures are preserved (file removed only once nothing
        # remains, Consistency), and a reader never sees new frames beside a stale failure record.
        atomic_write_text(frames_root / "frames-manifest.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        _commit_generation(run_dir, frames_root, result, target, all_state_names)
    else:
        # A failed extract — FIRST or re-extract — never publishes a partial/ok:false generation
        # to canonical frames/ (strict Atomicity: the operation fully succeeds or leaves canonical
        # state untouched). The per-state failure signal is recorded OUTSIDE frames/ as
        # extract-failure.json so it stays observable (No Silent Fallback) and still drives the
        # automatic correction loop (inspect._manifest_state_notes reads it → score → hint →
        # regenerate). The evidence merges per state, so one state's failure never overwrites
        # another's still-unresolved failure. A failed re-extract leaves the prior complete
        # generation byte-intact. Exit code 1 + printed errors signal the failure.
        _commit_generation(run_dir, None, result, target, all_state_names)
        shutil.rmtree(frames_root, ignore_errors=True)
    print(json.dumps({k: v for k, v in result.items() if k != "rows"}, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1



def _nondefault_args(args: argparse.Namespace) -> dict[str, Any]:
    """파서 기본값과 다른 플래그만 추린다 (run_dir/states 제외) — manifest 기록용."""
    diff: dict[str, Any] = {}
    for action in _build_parser()._actions:
        dest = action.dest
        if dest in ("help", "run_dir", "states"):
            continue
        if dest == "min_used_pixels" and not getattr(args, "_min_used_pixels_explicit", True):
            continue  # 프로필 유래값 — heal 은 request 의 subject 에서 재해소한다
        value = getattr(args, dest, None)
        if value != action.default:
            diff[dest] = value
    return diff


_ENGINE_REVISION: str | None = None
_ENGINE_REVISION_KEY: tuple | None = None


def engine_revision() -> str:
    """추출 엔진 리비전 = 엔진 소스 해시. 프레임 파일은 (raw + request + 엔진)의
    파생 캐시고 이 값이 캐시 키다 — 행 스탬프와 불일치하면 stale.

    캐시 키 = 소스 파일 mtime. 프로세스-수명 캐시는 장수 프로세스(큐레이션 서버)가
    엔진 갱신 후에도 옛 리비전을 들고 있게 만들어, 새 리비전으로 스탬프하는
    서브프로세스 힐과 서로를 stale 로 보는 **힐 무한 루프**를 만들었다
    (회귀 2026-07-17: 3초 폴링마다 전체 36행 재추출 재점화 — 뷰 빈 화면, maintainer 발견)."""
    global _ENGINE_REVISION, _ENGINE_REVISION_KEY
    # The engine revision hashes this module plus layout.py. They no longer sit in
    # the same folder (extract=frames/, layout=spec/), so resolve layout by its
    # module file, not as a sibling of __file__.
    import sprite_gen.spec.layout as _layout_module
    import sprite_gen.frames.decontam as _decontam_module
    sources = (Path(__file__), Path(_layout_module.__file__), Path(_decontam_module.__file__))
    key = tuple(source.stat().st_mtime_ns for source in sources)
    if _ENGINE_REVISION is None or _ENGINE_REVISION_KEY != key:
        digest = hashlib.sha256()
        for source in sources:
            digest.update(source.read_bytes())
        _ENGINE_REVISION = digest.hexdigest()[:12]
        _ENGINE_REVISION_KEY = key
    return _ENGINE_REVISION


def heal_run(run_dir: Path | str) -> dict[str, Any]:
    """파생 프레임 캐시의 자가치유 — 소비자(큐레이션 뷰/합성/내보내기) 진입점이 부른다.

    큐레이션 뷰에는 '재추출' 이라는 개념이 없다 (maintainer 확정 2026-07-14): 뷰가
    보여주는 것은 항상 (raw + request + 현재 엔진 + 큐레이션)의 실시간 결과다.
    frames/ 는 그 파생 캐시일 뿐이므로, 행의 engine_revision 이 현재 엔진과
    다르면 raw 에서 조용히 다시 굽는다. raw 가 없는 행은 재료가 없어 재유도할
    수 없다 — 지우지도 속이지도 않고 그대로 두되 노트로 관측 가능하게 남긴다.
    재추출은 상태별 독립 서브프로세스로 격리해 돌린다 — 한 행의 검증 실패가
    다른 행의 스왑을 막지 않고(부분 실패의 전체 연좌 금지, 2026-07-22), 실패한
    행은 스테이징+스왑 경로가 이전 세대를 바이트 그대로 남긴다 (Atomicity).
    """
    run_dir = Path(run_dir)
    report: dict[str, Any] = {HEAL_HEALED: [], HEAL_KEPT_STALE: [], HEAL_NOTES: []}
    manifest_path = run_dir / "frames" / "frames-manifest.json"
    request_path = run_dir / REQUEST_FILENAME
    if not manifest_path.is_file() or not request_path.is_file():
        return report
    manifest = load_frames_manifest(manifest_path)
    request = load_request(run_dir)   # 게이트 경유 — heal 도 은퇴 키 런에서 돈다
    current = engine_revision()
    # 확정 행 동결 (maintainer 확정 2026-07-18): curation states.<state>.frozen == true 인
    # 행은 사용자가 승인·편집을 끝낸 확정본 — 엔진이 바뀌어도 자가치유가 절대
    # 재유도하지 않는다 (회귀: 서버 가동 중 엔진 편집 → heal 이 확정 down_idle 을
    # 재양자화해 드리프트). 해제는 사용자가 frozen 을 끄는 것뿐 — 관측 노트로 남긴다.
    frozen: set[str] = set()
    curation_path = run_dir / CURATION_FILENAME
    if curation_path.is_file():
        try:
            cur_states = json.loads(curation_path.read_text(encoding="utf-8")).get("states", {})
            frozen = {s for s, e in cur_states.items() if isinstance(e, dict) and e.get("frozen")}
        except ValueError:
            pass  # 손상 사이드카는 로드 경로가 별도로 보고한다
    frozen_kept = []
    for row in manifest.get("rows", []):
        state = row.get("state")
        if state not in request.get("states", {}) or row.get("engine_revision") == current:
            continue
        if state in frozen:
            frozen_kept.append(state)
            continue
        raws = [raw_rel(request, state)] + [
            take_raw_rel(request, state, str(take.get("label") or ""))
            for take in (request["states"][state].get("takes") or [])
        ]
        if all((run_dir / rel).is_file() for rel in raws):
            report[HEAL_HEALED].append(state)
        else:
            report[HEAL_KEPT_STALE].append(state)
    if frozen_kept:
        report[HEAL_FROZEN] = frozen_kept
        report[HEAL_NOTES].append("frozen rows kept (user-approved, heal skipped): " + ", ".join(frozen_kept))
    if report[HEAL_KEPT_STALE]:
        report[HEAL_NOTES].append(
            "stale rows kept as-is (raw missing, cannot re-derive): "
            + ", ".join(report[HEAL_KEPT_STALE]))
    if report[HEAL_HEALED]:
        # 서브프로세스로 재추출한다: run-dir 락은 atexit 해제라, 장수 프로세스
        # (큐레이션 서버)가 인프로세스로 추출하면 락을 영구 보유해 이후의
        # compose/export 서브프로세스가 전부 죽는다. 자식 프로세스면 락 수명이
        # 그 실행으로 끝나고, 추출의 SystemExit 도 격리된다.
        #
        # 상태별 격리 (2026-07-22): 전체를 한 서브프로세스로 돌리고 exit code
        # 하나로 판정하면 부분 실패가 전체 실패로 연좌된다 (회귀 synthetic_fixture_a
        # heal — 검증 실패 6행이 33행 전체를 "재계산 실패"로 묶고 통과 가능한
        # 27행까지 이전 세대에 남겼다). 상태마다 독립 실행하면 통과 행은 그대로
        # 스왑되고(추출 커밋은 원래 상태 단위 병합) 실패 행만 failed 로 남는다.
        # extract-failure.json 병합/해소는 _commit_generation 이 상태 단위로
        # 처리하므로 durable 재시도 차단 evidence 도 호출 횟수와 무관하게
        # 미해결 상태 전체를 유지한다.
        extract_flags: list[str] = []
        for dest, value in (manifest.get("extract_args") or {}).items():
            flag = "--" + dest.replace("_", "-")
            if isinstance(value, bool):
                if value:
                    extract_flags.append(flag)
            else:
                extract_flags.extend([flag, str(value)])
        # 자식은 부모의 sys.path 조작(스크립트 shim 등)을 상속하지 않는다 —
        # 패키지 루트를 PYTHONPATH 로 명시해 어디서 불러도 -m 이 뜬다.
        env = dict(os.environ)
        env["PYTHONPATH"] = (str(Path(__file__).resolve().parents[1])
                             + os.pathsep + env.get("PYTHONPATH", ""))
        candidates = report[HEAL_HEALED]
        report[HEAL_HEALED] = []
        report[HEAL_FAILED] = []
        for state in candidates:
            cmd = [sys.executable, "-m", "sprite_gen.frames.extract",
                   "--run-dir", str(run_dir), "--states", state, *extract_flags]
            proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
            if proc.returncode == 0:
                report[HEAL_HEALED].append(state)
            else:
                report[HEAL_FAILED].append(state)
                tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
                report[HEAL_NOTES].append(
                    f"heal re-extract failed for {state} — prior generation kept: "
                    + " | ".join(tail))
        if not report[HEAL_FAILED]:
            del report[HEAL_FAILED]
    return report



PROGRESS_REL = ".sprite-gen.progress.json"
# 진행 파일의 키 — 큐레이션 서버가 파일째로 실어 보내고 큐레이터가 읽는다 (progress.js·i18n.js).
PROGRESS_OP = "op"
PROGRESS_DONE = "done"
PROGRESS_TOTAL = "total"
PROGRESS_LABEL = "label"
PROGRESS_PHASE = "phase"
PROGRESS_TS = "ts"
PROGRESS_PHASE_COMPONENTS = "components"  # i18n.js 의 ko 문구가 이 값에 갈린다
# heal_run 보고의 키 — 큐레이션 서버가 같은 모양을 만들고(_run_heal·_durable_failed_heal_report)
# `run.heal` 로 실어 보내면 큐레이터가 읽는다 (boot.js). frozen·failed 는 있을 때만 실린다.
HEAL_HEALED = "healed"
HEAL_KEPT_STALE = "kept_stale"
HEAL_FAILED = "failed"
HEAL_FROZEN = "frozen"
HEAL_NOTES = "notes"


def _write_progress(run_dir: Path, op: str, done: int, total: int, label: str, phase: str) -> None:
    """오래 걸리는 파이프라인의 잘게 쪼갠 진행도 (maintainer 요청 2026-07-18 "잘게잘게").

    한 파일 SSoT — 큐레이터가 폴링해 퍼센트로 표시한다. 완료 시 삭제 (아래
    _clear_progress). 기록 실패는 파이프라인을 막지 않는다 (진행도는 관측용)."""
    import time as _time
    try:
        atomic_write_text(run_dir / PROGRESS_REL, json.dumps({
            PROGRESS_OP: op, PROGRESS_DONE: done, PROGRESS_TOTAL: total, PROGRESS_LABEL: label,
            PROGRESS_PHASE: phase, PROGRESS_TS: _time.time()}, ensure_ascii=False))
    except OSError:
        pass


def _clear_progress(run_dir: Path) -> None:
    try:
        (run_dir / PROGRESS_REL).unlink(missing_ok=True)
    except OSError:
        pass


def run(**kwargs: object):
    return _run(namespace_from_kwargs(_build_parser(), kwargs))

def main() -> int:
    utf8_streams()
    parser = _build_parser()
    args = parser.parse_args()
    return _run(args)


if __name__ == "__main__":
    raise SystemExit(main())
