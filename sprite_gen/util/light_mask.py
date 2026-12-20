# SPDX-License-Identifier: Apache-2.0
"""A mask drawn as a picture, read: its light, opaque pixels are the mask's. The one reading of it, for every verb that
takes such a mask (`breathe --hold-mask` / `--props-mask`, `gen --mask`); what is refused, and in which words, is the
caller's."""
from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from sprite_gen._deps import np

LIGHT = 128  # a pixel is the mask's at this lightness and this alpha, or more


@dataclass(frozen=True, eq=False)
class LightMask:
    cells: np.ndarray  # bool, rows x columns
    rgb: np.ndarray
    alpha: np.ndarray
    sha256: str  # of the file's bytes

    @property
    def size(self) -> tuple[int, int]:
        return self.cells.shape[1], self.cells.shape[0]


def read(path: Path) -> LightMask:
    """The mask at `path`; OSError when it is not a picture that can be read."""
    data = Path(path).read_bytes()
    with Image.open(io.BytesIO(data)) as image:
        la = np.asarray(image.convert("LA"))
        rgb = np.asarray(image.convert("RGB"))
    return LightMask((la[..., 0] >= LIGHT) & (la[..., 1] >= LIGHT), rgb, la[..., 1], hashlib.sha256(data).hexdigest())
