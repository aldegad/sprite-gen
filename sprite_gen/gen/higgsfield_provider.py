# SPDX-License-Identifier: Apache-2.0
"""Higgsfield images (`gen --provider higgsfield`), on the `higgsfield` CLI login or, without one, the API key.

The credential, the model's declaration and the job are `higgsfield`'s. `--model` names a CLI job type
(`higgsfield model list --image`) on the login and a documented endpoint on the key; `--aspect-ratio`, `--quality`
and `--resolution` are sent as the model's own parameters of those names, only when asked for, and a model that
does not declare one, or not that value, refuses the flag before anything is bought. `--ref` goes as the model's
reference images, `--mask` to a model in `higgsfield.MASK_MODELS`.

Transparency is `chroma`: the provider asks no model for an alpha channel. GPT Image 2.6 declares
`background: transparent` and others do not, so one provider-wide answer is the one every model keeps — the
picture is drawn on a key and keyed out (`chroma.key_transparent`); a prompt for `--transparent` names the key
background, as for grok. Higgsfield has no vision call, so the facing check and `logo`'s text check, which read a
picture back, have nothing to ask (`vision`).
"""
from __future__ import annotations

from pathlib import Path

from . import higgsfield
from .base import (
    GEN_TIMEOUT_SECONDS,
    PROVIDER_HIGGSFIELD,
    TRANSPARENCY_CHROMA,
    GenRequest,
    ProviderRun,
    publish_png,
)

WHO = "higgsfield-gen"
NO_VISION = ("higgsfield-gen: Higgsfield generates pictures and has no vision call to read one back ({what}); "
             "use codex, grok or openai for it")


class HiggsfieldProvider:
    name = PROVIDER_HIGGSFIELD
    transparency = TRANSPARENCY_CHROMA
    vision = False  # no call that reads a picture back: the facing check and logo's text check have none to ask

    def inspect_facing(self, path: Path, workdir: Path) -> tuple[str, dict]:
        raise SystemExit(NO_VISION.format(what="the facing check"))

    def inspect_image(self, path: Path, workdir: Path, prompt: str, *, label: str = "vision check") -> tuple[str, dict]:
        raise SystemExit(NO_VISION.format(what=label))

    def generate(self, request: GenRequest, workdir: Path) -> ProviderRun:
        if request.native_alpha:
            raise SystemExit(f"{WHO}: the higgsfield provider asks no model for an alpha channel; generate on a "
                             "chroma key instead")
        credential = higgsfield.resolve_credential(who=WHO)
        model = request.model or higgsfield.default_model(credential, higgsfield.KIND_IMAGE)
        spec = higgsfield.model_spec(credential, model, higgsfield.KIND_IMAGE, who=WHO)
        params = higgsfield.params_for(spec, [("aspect_ratio", "--aspect-ratio", request.aspect_ratio),
                                              ("quality", "--quality", request.quality),
                                              ("resolution", "--resolution", request.resolution)], who=WHO)
        media = {higgsfield.ROLE_REFS: list(request.refs)}
        if request.mask is not None:
            if higgsfield.ROLE_MASK not in spec.media:
                raise SystemExit(f"{WHO}: --mask is not sent to {spec.name}: sprite-gen sends one only to a Higgsfield "
                                 "model whose documents say which side of a mask is redrawn (on the CLI login, --model "
                                 f"{', '.join(higgsfield.MASK_MODELS)}) — nothing was bought")
            media[higgsfield.ROLE_MASK] = [request.mask]
        higgsfield.check_media(spec, media, {higgsfield.ROLE_REFS: "--ref"}, who=WHO)
        higgsfield.announce(credential, WHO, spec, params)
        job = higgsfield.run_job(credential, spec, request.prompt, params, media, timeout=GEN_TIMEOUT_SECONDS, who=WHO)
        publish_png(job.data, request.raw, label=WHO)
        return ProviderRun(provider=self.name, elapsed_seconds=job.elapsed_seconds, model=spec.name,
                           extra={"auth_source": credential.source, "transport": job.transport, "job_id": job.id,
                                  "host": job.host, **params})
