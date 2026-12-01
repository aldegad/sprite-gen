# SPDX-License-Identifier: Apache-2.0
"""Antigravity pictures (`gen --provider antigravity`), on the official `agy` CLI's own login and nothing else.

The login, the run and the record it is read from are `antigravity`'s. `--model` names the driver, the model of the
`agy` session that hands the task to the picture subagent, as it does for codex; Antigravity chooses the picture
model itself. `--aspect-ratio` and up to three `--ref` are passed on and checked in the record. The tool has no
quality or size, so `--quality` and `--resolution` are refused.

Transparency is `chroma`: the tool saves a JPEG, which has no alpha. A prompt for `--transparent` names the key
background, as for grok. This provider makes pictures only: no call reads one back (`vision`), and Antigravity has
no video tool (`video.clip_provider` refuses it there).
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path

from . import antigravity
from .base import (
    PROVIDER_ANTIGRAVITY,
    TRANSPARENCY_CHROMA,
    GenRequest,
    ProviderRun,
    publish_png,
)
from .codex_provider import PASSED_DIFFERS, passed_prompt

WHO = "antigravity-gen"
NO_VISION = ("antigravity-gen: the antigravity provider makes pictures and has no vision call to read one back "
             "({what}); use codex, grok or openai for it")


class AntigravityProvider:
    name = PROVIDER_ANTIGRAVITY
    transparency = TRANSPARENCY_CHROMA
    vision = False  # no call that reads a picture back: the facing check and logo's text check have none to ask

    def __init__(self, *, keep_session: bool = False) -> None:
        self.keep_session = keep_session

    def inspect_facing(self, path: Path, workdir: Path) -> tuple[str, dict]:
        raise SystemExit(NO_VISION.format(what="the facing check"))

    def inspect_image(self, path: Path, workdir: Path, prompt: str, *, label: str = "vision check") -> tuple[str, dict]:
        raise SystemExit(NO_VISION.format(what=label))

    def generate(self, request: GenRequest, workdir: Path) -> ProviderRun:
        if request.native_alpha:
            raise SystemExit(f"{WHO}: Antigravity saves a JPEG, which has no alpha channel; generate on a chroma key "
                             "instead")
        for flag, value in (("--quality", request.quality), ("--resolution", request.resolution)):
            if value is not None:
                raise SystemExit(f"{WHO}: {flag} is not something {antigravity.TOOL} takes; drop it or name another "
                                 "provider")
        if request.aspect_ratio is not None and request.aspect_ratio not in antigravity.ASPECT_RATIOS:
            raise SystemExit(f"{WHO}: unsupported --aspect-ratio {request.aspect_ratio!r}; expected one of "
                             f"{', '.join(antigravity.ASPECT_RATIOS)}")
        if len(request.refs) > antigravity.MAX_REFS:
            raise SystemExit(f"{WHO}: at most {antigravity.MAX_REFS} reference images are supported, the layout guide "
                             f"included ({len(request.refs)} given)")
        listed = antigravity.models(who=WHO)
        model = request.model or antigravity.DRIVER_MODEL
        if model not in listed:
            raise SystemExit(f"{WHO}: `agy models` does not list the driver model {model!r} for this login; name one "
                             f"it lists with --model: {', '.join(listed)}")

        started = time.monotonic()
        # The agent's workspace: a new folder holding copies of the references and nothing else.
        with tempfile.TemporaryDirectory(prefix="antigravity-", dir=workdir) as made:
            cwd = Path(made).resolve()
            refs = [Path(shutil.copyfile(ref, cwd / f"ref-{i}{Path(ref).suffix.lower()}"))
                    for i, ref in enumerate(request.refs, 1)]
            drawing = antigravity.draw(request.prompt, model=model, refs=refs, aspect_ratio=request.aspect_ratio,
                                       cwd=cwd, who=WHO)
        elapsed = time.monotonic() - started
        publish_png(drawing.data, request.raw, label=WHO)

        passed = passed_prompt(request.prompt, [drawing.prompt], tool=antigravity.TOOL)
        if passed.verdict == PASSED_DIFFERS:
            # The image is kept, as codex's is: it is drawn from what was passed, and the report says so.
            print(f"[gen] antigravity: {antigravity.TOOL} was passed other text than the prompt "
                  f"({passed.asked_chars} characters asked, {passed.passed_chars} passed); the image is kept",
                  file=sys.stderr, flush=True)
        cleaned = not self.keep_session and antigravity.clean(drawing)
        if not cleaned and not self.keep_session:
            print("[gen] antigravity: this picture's agy conversation could not be removed whole; "
                  f"`agy conversations clean {drawing.conversation}` removes what agy still lists",
                  file=sys.stderr, flush=True)
        return ProviderRun(provider=self.name, elapsed_seconds=elapsed, model=model, session_id=drawing.conversation,
                           extra={"auth_source": antigravity.AUTH_SOURCE_LOGIN, "image_calls": drawing.calls,
                                  "prompt_passed": passed.report(), "session_cleaned": cleaned})
