# SPDX-License-Identifier: Apache-2.0
"""Google Flow images (`gen --provider gflow`), on the `gflow` CLI's own Google session login and nothing else.

The session check (`gflow auth list --json` + `gflow auth status`), model catalog (`gflow models list --json`) and
generation call (`gflow image t2i` / `gflow image i2i`) live in `sprite_gen.gen.gflow`, shared with
`sprite-gen video --provider gflow`. `--model` names any image model or alias `gflow models list` declares
(default `nano2`), `--aspect-ratio` one of Flow's declared image ratios (`1:1`, `16:9`, `9:16`, `4:3`, `3:4`), and
`--ref` up to the model's declared `ref_cap` (10 on `nano2` / `nano-pro`, 14 on `nano3`, 3 on `nano2-lite` / `image4`).
Flow has no billed `--quality` or `--resolution` tier flags on `gflow image`, so both are refused before running.

Transparency is `chroma`: Flow saves JPEG/RGB images without an alpha channel, so `publish_png` re-encodes losslessly to
PNG and `--transparent` keys out the chroma background downstream (`chroma.key_transparent`). `gflow` has no vision call
to read an image back (`vision = False`).
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import gflow
from .base import (
    GEN_TIMEOUT_SECONDS,
    PROVIDER_GFLOW,
    TRANSPARENCY_CHROMA,
    GenRequest,
    ProviderRun,
    publish_png,
)

WHO = "gflow-gen"
NO_VISION = ("gflow-gen: the gflow provider generates media through Google Flow and has no vision call to read an "
             "image back ({what}); use codex, grok or openai for it")


class GflowProvider:
    name = PROVIDER_GFLOW
    transparency = TRANSPARENCY_CHROMA
    vision = False

    def inspect_facing(self, path: Path, workdir: Path) -> tuple[str, dict[str, Any]]:
        raise SystemExit(NO_VISION.format(what="the facing check"))

    def inspect_image(self, path: Path, workdir: Path, prompt: str, *,
                      label: str = "vision check") -> tuple[str, dict[str, Any]]:
        raise SystemExit(NO_VISION.format(what=label))

    def generate(self, request: GenRequest, workdir: Path) -> ProviderRun:
        if not request.prompt.strip():
            raise SystemExit(f"{WHO}: empty prompt")
        if request.native_alpha:
            raise SystemExit(f"{WHO}: Google Flow returns RGB/JPEG images with no alpha channel; generate on a chroma "
                             "key instead")
        for flag, value in (("--quality", request.quality), ("--resolution", request.resolution)):
            if value is not None:
                raise SystemExit(f"{WHO}: {flag} is not a setting `gflow image` takes; drop it or name another "
                                 "provider — nothing was sent")

        cat = gflow.catalog(who=WHO)
        spec = gflow.model_spec(cat, request.model, gflow.KIND_IMAGE, who=WHO)
        aspect, aspect_source = gflow.resolve_image_aspect(request.aspect_ratio, list(request.refs), spec.aspects,
                                                           who=WHO)
        profile = gflow.verify_login(who=WHO)

        started = time.monotonic()
        made = gflow.draw_image(
            request.prompt,
            spec=spec,
            profile=profile,
            refs=list(request.refs),
            aspect_ratio=aspect,
            aspect_ratio_source=aspect_source,
            workdir=workdir,
            timeout=GEN_TIMEOUT_SECONDS,
            who=WHO,
        )
        elapsed = time.monotonic() - started
        publish_png(made.data, request.raw, label=WHO)

        extra: dict[str, Any] = {
            "auth_source": gflow.AUTH_SOURCE_LOGIN,
            "transport": gflow.TRANSPORT_CLI,
            "profile": made.profile,
            "aspect_ratio": made.aspect_ratio,
            "aspect_ratio_source": made.aspect_ratio_source,
        }
        if made.media_id:
            extra["media_id"] = made.media_id
        if made.project_id:
            extra["project_id"] = made.project_id
        if made.route:
            extra["route"] = made.route
        if made.warnings:
            extra["warnings"] = made.warnings
        return ProviderRun(provider=self.name, elapsed_seconds=elapsed, model=made.model, extra=extra)
