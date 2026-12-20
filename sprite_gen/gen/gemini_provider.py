# SPDX-License-Identifier: Apache-2.0
"""Nano Banana 3 on the Gemini API: pictures, edits of reference images, and edits held to a mask.

One `POST /v1beta/interactions` with `GEMINI_API_KEY`, as Google documents it (aistudio.google.com/docs/image-generation
and /api-reference/interactions-api, read 2026-12-21): the images then the text in `input`, the output's shape in
`response_format`, the picture as base64 in the last `model_output` step. With `--mask` the first `--ref` is tagged
`base_image` and the mask `mask`: its white pixels (over 127) may change, the rest is kept. That is sprite-gen's own mask
(`gen.edit_mask`), sent as it is.

Billed per call and with no free tier for this model, so it runs only when the user chose it: named by `--provider gemini`,
or put in a provider order or SPRITE_GEN_DEFAULT_PROVIDER by them (docs/gen.md "Gemini API"). Every call says the charge
on stderr before it leaves. `store: false`: Google keeps no copy for later retrieval, which it does by default. It has no
fallback to another key or provider; `retry` says which refusals are sent again.
"""
from __future__ import annotations

import base64
import binascii
import time
from pathlib import Path
from typing import Any

from PIL import Image

from . import address, refusal, retry, xai
from .base import (
    CAUSE_LOGIN,
    CAUSE_USAGE,
    GEN_TIMEOUT_SECONDS,
    PROVIDER_GEMINI,
    TRANSPARENCY_NATIVE,
    GenRequest,
    ProviderCannotRun,
    ProviderRun,
    announce_api_billing,
    env_api_key,
    publish_png,
    read_reference,
)

WHO = "gemini-gen"
AUTH_ENV = "GEMINI_API_KEY"
AUTH_SOURCE_API_KEY = AUTH_ENV
MODEL = "gemini-nano-banana-3"
API_REVISION = "2026-05-20"  # the `Api-Revision` every documented REST call carries
MAX_REFS = 14  # "Use up to 14 reference images"
ASPECT_RATIOS = ("1:1", "1:4", "1:8", "2:3", "3:2", "3:4", "4:1", "4:3", "4:5", "5:4", "8:1", "9:16", "16:9", "21:9")
# `--resolution` as `image_size` names it; with none the API's own, 1K. Its list price: $0.0336 a 1K picture, $0.0504 a
# 2K one, and the input and thinking tokens ($1.50 and $7.50 a million; pricing page, 2026-12-21).
IMAGE_SIZES = {"1k": "1K", "2k": "2K"}
# What `base_image` may be beside a mask. Its upper bound, "the 2K patch budget", has no number in the docs: the API says.
MASK_BASE_MIN_SIDE = 512
MASK_BASE_MAX_RATIO = 8
NO_VISION = f"{WHO}: sprite-gen makes pictures with the Gemini API and asks it to read none, so {{what}} cannot run on it"


def resolve_credential() -> str:
    """The Gemini API key (`base.env_api_key`), or a refusal naming the variable that is missing."""
    key = env_api_key(AUTH_ENV, who=WHO)
    if key:
        return key
    raise ProviderCannotRun(f"{WHO}: no Gemini credential — {AUTH_ENV} is not set.\n"
                            f"  export {AUTH_ENV}=<your Gemini API key> (aistudio.google.com/apikey), of a project with "
                            "billing: this model has no free tier.", cause=CAUSE_LOGIN, said=f"{AUTH_ENV} is not set")


def _image(path: Path, role: str | None = None) -> dict[str, Any]:
    mime, data = read_reference(path, label=WHO)
    return {"type": "image", "mime_type": mime, "data": base64.b64encode(data).decode("ascii"),
            **({"annotations": [{"type": "image_metadata", "reference_type": role}]} if role else {})}


def _check_mask_base(path: Path) -> None:
    with Image.open(path) as image:
        short, long = sorted(image.size)
    if short < MASK_BASE_MIN_SIDE or long > MASK_BASE_MAX_RATIO * short:
        raise SystemExit(f"{WHO}: the picture --mask edits must be at least {MASK_BASE_MIN_SIDE} px on each side and no "
                         f"longer than {MASK_BASE_MAX_RATIO}:1; {path} is {image.size[0]}x{image.size[1]}")


def request_body(request: GenRequest) -> dict[str, Any]:
    """The request, with everything that can be refused for nothing refused here, before a key is read."""
    if not request.prompt.strip():
        raise SystemExit(f"{WHO}: empty prompt")
    if (request.model or MODEL) != MODEL:
        raise SystemExit(f"{WHO}: --model {request.model!r} is not sent; this provider runs {MODEL}")
    if request.quality is not None:
        raise SystemExit(f"{WHO}: {MODEL} has no --quality; its size comes from --resolution")
    if request.resolution is not None and request.resolution not in IMAGE_SIZES:
        raise SystemExit(f"{WHO}: unsupported resolution {request.resolution!r}; expected one of {', '.join(IMAGE_SIZES)}")
    if request.aspect_ratio is not None and request.aspect_ratio not in ASPECT_RATIOS:
        raise SystemExit(f"{WHO}: unsupported aspect ratio {request.aspect_ratio!r}; expected one of "
                         f"{', '.join(ASPECT_RATIOS)}")
    if len(request.refs) > MAX_REFS:
        raise SystemExit(f"{WHO}: at most {MAX_REFS} reference images are supported")
    refs = [Path(ref) for ref in request.refs]
    if request.mask is not None:
        _check_mask_base(refs[0])
    # The mask goes after every reference, so "the second image" in a prompt stays the second --ref.
    images = [_image(ref, "base_image" if request.mask is not None and index == 0 else None)
              for index, ref in enumerate(refs)]
    if request.mask is not None:
        images.append(_image(request.mask, "mask"))
    return {
        "model": MODEL,
        "input": [*images, {"type": "text", "text": request.prompt}],
        "response_format": {
            "type": "image",
            "mime_type": "image/png",
            "background": "transparent" if request.native_alpha else "opaque",
            **({"aspect_ratio": request.aspect_ratio} if request.aspect_ratio else {}),
            **({"image_size": IMAGE_SIZES[request.resolution]} if request.resolution else {}),
        },
        "store": False,
    }


def _ask(body: dict[str, Any], token: str) -> tuple[int, Any, int]:
    """POST one request, sent again as `retry` says, within SPRITE_GEN_GEN_TIMEOUT_SECONDS of the first send."""
    deadline = time.monotonic() + GEN_TIMEOUT_SECONDS
    url = address.url(address.GEMINI, "/interactions")
    headers = {"x-goog-api-key": token, "Api-Revision": API_REVISION}

    def send() -> tuple[int, Any, None]:
        return (*xai.http_json("POST", url, None, body, timeout=GEN_TIMEOUT_SECONDS, deadline=deadline, headers=headers),
                None)

    try:
        status, reply, _headers, asks = retry.ask(send, provider=address.GEMINI, who="gemini", label="gen",
                                                  kind=refusal.provider_code, deadline=deadline)
    except xai.TransportError as exc:
        raise SystemExit(f"{WHO}: request failed ({exc}); no automatic retry (the server may have accepted it)") from exc
    return status, reply, asks


def _pictures(reply: Any) -> list[str]:
    """The base64 of every picture the model put out, in order; the ones it drew while thinking are in other steps."""
    steps = reply.get("steps") if isinstance(reply, dict) else None
    return [block["data"] for step in steps or [] if isinstance(step, dict) and step.get("type") == "model_output"
            for block in step.get("content") or []
            if isinstance(block, dict) and block.get("type") == "image" and isinstance(block.get("data"), str)]


class GeminiProvider:
    name = PROVIDER_GEMINI
    # `response_format.background: transparent` "Forces a transparent RGBA PNG background".
    transparency = TRANSPARENCY_NATIVE
    vision = False

    def inspect_facing(self, path: Path, workdir: Path) -> tuple[str, dict]:
        raise SystemExit(NO_VISION.format(what="the facing check"))

    def inspect_image(self, path: Path, workdir: Path, prompt: str, *, label: str = "vision check") -> tuple[str, dict]:
        raise SystemExit(NO_VISION.format(what=label))

    def generate(self, request: GenRequest, workdir: Path) -> ProviderRun:
        body = request_body(request)
        token = resolve_credential()
        shape = {key: value for key, value in body["response_format"].items() if key not in ("type", "mime_type")}
        announce_api_billing(self.name, AUTH_ENV,
                             f" (model={MODEL}, image_size={shape.get('image_size', '1K (the default)')}).")
        started = time.monotonic()
        status, reply, asks = _ask(body, token)
        refused = refusal.read(PROVIDER_GEMINI, reply)
        if status in (401, 403):
            raise SystemExit(f"{WHO}: credential {AUTH_SOURCE_API_KEY} rejected (HTTP {status}){refused.suffix()}; check "
                             f"the key and that its project has billing and may call {MODEL}{refusal.said(reply, token)}")
        if status != 200:
            line = (f"{WHO}: {refused.reason('image request failed')} (HTTP {status}){refused.suffix()}; "
                    f"{retry.tail(asks)}{refusal.said(reply, token)}")
            if retry.act_first(address.GEMINI, reply):  # the prepaid credit or the day's quota is used up
                raise ProviderCannotRun(line, cause=CAUSE_USAGE, said=f"HTTP {status}{refused.suffix()}")
            raise SystemExit(line)
        pictures = _pictures(reply)
        state = refusal.identifier(reply.get("status")) if isinstance(reply, dict) else None
        if state != "completed" or not pictures:
            raise SystemExit(f"{WHO}: {refused.reason('the answer holds no finished picture')} (HTTP {status})"
                             f"{refused.suffix()} status={state}; nothing published, and the call may have been billed")
        try:
            data = base64.b64decode(pictures[-1], validate=True)
        except (ValueError, binascii.Error) as exc:
            raise SystemExit(f"{WHO}: response image is invalid; nothing published") from exc
        publish_png(data, request.raw, label=WHO)
        usage = reply.get("usage")
        return ProviderRun(provider=self.name, elapsed_seconds=time.monotonic() - started, model=MODEL,
                           extra={"auth_source": AUTH_SOURCE_API_KEY, "transport": "gemini-api", **shape,
                                  # More than one picture: the last is published, as Google's SDKs read it.
                                  **({"pictures": len(pictures)} if len(pictures) > 1 else {}),
                                  **({"usage": usage} if isinstance(usage, dict) else {})})
