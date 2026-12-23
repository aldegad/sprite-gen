# SPDX-License-Identifier: Apache-2.0
"""Unified image generation layer for sprite-gen.

Single source of truth for provider-backed image generation: codex (`image_gen`,
the ChatGPT login; an API-key login bills per call and says so), grok (Imagine, the
Grok login; XAI_API_KEY only without one, billed per call and said), openai
(Images REST, OPENAI_API_KEY), higgsfield (the `higgsfield` CLI login; its REST
API key only without one, billed per call and said; `higgsfield_provider`),
antigravity (the `agy` CLI login, nothing else; `antigravity_provider`), gemini
(Nano Banana 3 on the Gemini API, GEMINI_API_KEY, billed per call; `gemini_provider`)
and gflow (Google Flow through the `gflow` CLI login, nothing else; `gflow_provider`).
One call = prompt (+ optional refs) -> one verified raw PNG, with an optional
deterministic transparent chroma post-process. The general `image-gen` skill is a
thin shuttle over `sprite-gen gen`.

codex and openai reach the same family of GPT image models by different routes:
codex needs an interactive ChatGPT login and the `codex` CLI on PATH, openai needs
only an API key, which is what a headless container (Modal worker, CI) can have.

sprite-gen is subscription-first (수홍 2026-09-20). openai exists for servers and
SaaS and is billed per call, so it runs ONLY when the user chose it (수홍 2026-10-16):
`--provider openai` names it, it is the user's answer for a default codex that
cannot run (`codex_unavailable_choice`), or the user made it their own default
(SPRITE_GEN_DEFAULT_PROVIDER=openai, or a saved image provider; 2026-12-18). It is
never the hard default, never offered by the guided flow's question, and never
reached unasked. Having OPENAI_API_KEY in the environment changes no route by itself.
gemini keeps the same rule: named, or put in a default or a provider order by the user.

Transparency is a per-provider strategy (`Provider.transparency`, declared once
in each adapter): codex `image_gen`, openai and gemini (`background: transparent`) return a
genuinely transparent PNG when asked (`native`), grok Imagine cannot and is keyed
out of a chroma background (`chroma`), as are higgsfield, whatever model it runs,
antigravity and gflow, which return RGB/JPEG images.
`--transparent` follows the provider's strategy unless `--alpha-mode` overrides it.

`--provider cloud` is none of those providers and none of this layer: it hands the request to the opt-in SpriteGen
cloud (`sprite_gen.cloud.still`, docs/cloud.md), which draws the still on a chroma background itself on the credits
of a `sprite-gen login` (`--transparent` keys it here, with `chroma.key_transparent`). It runs only when named. It is
not in `PROVIDERS`, so it is never a default, never a provider of `gen-set`, `logo` or a reroll, and a run on any
provider above reads no cloud sign-in and calls no cloud.

CLI:
    sprite-gen gen --provider codex|grok|openai|higgsfield|antigravity|gemini|gflow --prompt "..." --out DEST.png
        [--ref REF.png ...] [--transparent [--alpha-mode auto|native|chroma]
        [--chroma-key magenta|green]] [--white-check CHECK.png] [--model ID]
        [--aspect-ratio 1:1] [--quality low|medium|high|xhigh|max|auto]
        [--resolution 1k|1.5k|2k] [--size WIDTHxHEIGHT (openai)]
        [--mask MASK.png (openai, higgsfield)] [--layout-guide [figure]]
        [--report REPORT.json] [--keep-session]
    sprite-gen gen --provider cloud --prompt "..." --out DEST.png [--character SLUG] [--ref CLOUD_STILL.png]
        [--transparent] [--chroma-key green|magenta] [--direction VIEW] [--aspect-ratio 1:1] [--quality ...]
        [--yes | --dry-run] [--idempotency-key KEY]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from sprite_gen.frames import extract as extract_mod
from sprite_gen.frames.cutout import MAGENTA
from sprite_gen.spec.runio import atomic_write_text
from sprite_gen.util import light_mask
from sprite_gen.util.cli_kwargs import namespace_from_kwargs
from sprite_gen.video import body_plan as body_mod
from sprite_gen.video.body_plan import Body

from . import chroma as chroma_mod
from . import codex_provider
from . import openai_provider
from . import facing as facing_mod
from . import handedness as handed_mod
from . import prompt_parts
from .base import (
    CAUSE_LOGIN,
    CODEX_UNAVAILABLE_EXIT,
    PROVIDER_ANTIGRAVITY,
    PROVIDER_CLOUD,
    PROVIDER_CODEX,
    PROVIDER_GEMINI,
    PROVIDER_GFLOW,
    PROVIDER_GROK,
    PROVIDER_HIGGSFIELD,
    PROVIDER_OPENAI,
    QUALITIES,
    RESOLUTIONS,
    TRANSPARENCY_CHROMA,
    TRANSPARENCY_NATIVE,
    TRANSPARENCY_STRATEGIES,
    GenRequest,
    GenResult,
    PROVIDER_SWITCH_WORDS,
    GenTimeoutError,
    ProviderCannotRun,
    ask_codex_unavailable,
    codex_unavailable_question,
    print_json,
    ratio_sides,
    verify_png,
)
from .antigravity_provider import AntigravityProvider
from .codex_provider import CodexProvider
from .gflow_provider import GflowProvider
from .grok_provider import GrokProvider
from .higgsfield import MASK_MODELS
from .higgsfield_provider import HiggsfieldProvider
from .gemini_provider import GeminiProvider
from .openai_provider import OpenAIProvider
from sprite_gen.util.console import utf8_streams

PROVIDERS = (PROVIDER_CODEX, PROVIDER_GROK, PROVIDER_OPENAI, PROVIDER_HIGGSFIELD, PROVIDER_ANTIGRAVITY,
             PROVIDER_GEMINI, PROVIDER_GFLOW)
# `--alpha-mode`: `auto` reads the provider's declared strategy (the SSoT);
# `native` / `chroma` force one. Forcing `native` on a chroma-only provider fails
# loud — a strategy the backend cannot execute is not a fallback candidate.
ALPHA_MODE_AUTO = "auto"
ALPHA_MODES = (ALPHA_MODE_AUTO, *TRANSPARENCY_STRATEGIES)

# Default-provider policy (maintainer 확정 2026-07-17): the default backend is codex
# (GPT `image_gen`); a user can change the default with SPRITE_GEN_DEFAULT_PROVIDER.
# An EXPLICIT `--provider` is always honored exactly — an explicitly named provider
# that is down fails loud at generation time.
DEFAULT_PROVIDER_ENV = "SPRITE_GEN_DEFAULT_PROVIDER"
HARD_DEFAULT_PROVIDER = PROVIDER_CODEX
# The per-call API-billed backend (openai) is never the hard default: only a choice the user made reaches
# it — naming it, answering a codex that cannot run with it, or making it their own default here
# (2026-12-18, docs/gen.md "Subscription first") — so nothing routes a subscription user onto metered credit
# unasked (구독 우선 불변식 1-2). A default openai without its key fails as a named one does, onto no other provider.
# What a default codex that cannot run here turns into (수홍 2026-10-16, docs/gen.md "When codex cannot run"):
# codex is not signed in (`codex_provider.codex_login`), or `codex exec` said its usage is used up
# (`codex_provider.CodexUsageLimit`). `ask` (the default) ends the call with one question and nothing generated
# (`base.ask_codex_unavailable`); a provider's name runs that provider, said on stderr and kept in the report
# (`provider_fallback`). The choice is SPRITE_GEN_CODEX_UNAVAILABLE, else the saved one (`sprite-gen defaults`,
# key CODEX_UNAVAILABLE_SETTING), else `ask`. Until 2.44.0 it went to grok unasked.
# `--size WIDTHxHEIGHT`, an exact output size: openai's `size` (`openai_provider.check_size` holds its limits, up to
# 3840x2160). Every other provider sizes from --aspect-ratio or --resolution or not at all, so it refuses the flag
# instead of dropping it from a paid call.
EXACT_SIZE_PROVIDERS = (PROVIDER_OPENAI,)
# `--mask`, what of the first `--ref` may change (`edit_mask`): the providers whose service takes one. The others have
# no field for it — codex's built-in `image_gen` (its imagegen skill keeps masks to the API path), Grok Imagine (no
# mask in docs.x.ai's image pages or openapi.json) and agy's `generate_image` (all read 2026-12-21) — so they refuse
# the flag instead of redrawing the whole picture as if it had been heard.
MASK_PROVIDERS = (PROVIDER_OPENAI, PROVIDER_HIGGSFIELD, PROVIDER_GEMINI)
EDIT_MASK_NAME = "edit-mask.png"
# The provider order (docs/gen.md "Default provider selection"): what a call that names no provider runs on, the first
# that can. SPRITE_GEN_PROVIDER_ORDER, else the saved one (`sprite-gen defaults save --provider-order`); without
# either, codex and then the choice above. A provider that bills per call is in it only because the user put it there.
PROVIDER_ORDER_ENV = "SPRITE_GEN_PROVIDER_ORDER"
PROVIDER_ORDER_SETTING = "provider_order"
SAVED_ORDER_SOURCE = "saved-provider-order"
CODEX_UNAVAILABLE_ENV = "SPRITE_GEN_CODEX_UNAVAILABLE"
CODEX_UNAVAILABLE_SETTING = "codex_unavailable"
CODEX_UNAVAILABLE_ASK = "ask"
CODEX_UNAVAILABLE_CHOICES = (CODEX_UNAVAILABLE_ASK, PROVIDER_GROK, PROVIDER_OPENAI, PROVIDER_ANTIGRAVITY)
CODEX_UNAVAILABLE_DEFAULT = CODEX_UNAVAILABLE_ASK

# `--layout-guide`: the one-slot form of the guide `prepare` draws for every row
# (`draw_guide`, the same 9.4 % safe margin), attached after the caller's refs, with
# the anatomy lines of the row guide experiments on it: an orange line where the
# skull's crown goes and a teal line where the soles stand, each one safe margin
# INSIDE the safe box. On the box's own edges the lines read as frame edges: hair and
# hats fill the room above the crown and feet float off a floor taken for a border,
# so both were moved in by a margin. A single still drawn without the guide fills
# its frame top to bottom, and a tall subject then has nothing above the head for an
# in-place motion to bob into; a box alone is read loosely, the lines set the scale.
LAYOUT_GUIDE_LONG_EDGE = 1024
LAYOUT_GUIDE_NAME = "layout-guide.png"
# The bare flag is the figure guide, the one kind there is.
LAYOUT_GUIDE_KINDS = ("figure",)
CROWN_LINE = "#ff7a00"
CROWN_MARK = "#ffb15c"
FLOOR_LINE = "#00a7a7"
FLOOR_MARK = "#63d6d6"
def layout_guide_text(cell: dict[str, Any]) -> str:
    """The prompt's half of the guide: where the two lines are, as shares of the frame height."""
    height = int(cell["height"])
    crown = round(100 * int(cell["crown_y"]) / height)
    floor = round(100 * int(cell["floor_y"]) / height)
    return (
        "Layout: the last attached image is a layout guide, not part of the character. It shows the frame, "
        "its inner safe area (the blue box), the center line, an orange crown line and a teal floor line. "
        f"Place the anatomical top of the skull on the orange line, {crown}% of the frame height from the top, "
        f"and the lowest supporting sole on the teal line, {floor}% from the top, centered on the center line: "
        f"an upright crown-to-floor span of {floor - crown}% of the frame height. Ignore hair tufts, raised "
        "limbs, hats, accessories and props when identifying the crown; they may rise above the orange line "
        "but stay inside the blue box. The teal line sits INSIDE the safe area, above the bottom safe padding: "
        "it is a ground-contact line, not a frame edge. The supporting soles must touch it and may not float "
        "above it, and the space below it stays empty. The colored lines set the character's scale and height "
        "in the frame; they are not artwork. Do not reproduce the layout guide itself: no boxes, guide lines, "
        "center marks, labels, guide colors or the guide's grey background may appear in the output."
    )


def layout_guide_size(aspect_ratio: str | None) -> tuple[int, int]:
    """The guide's pixels for the requested ratio, long edge {LAYOUT_GUIDE_LONG_EDGE}; square without one.

    Only the proportions matter to the model, so the size is the ratio's own and not a
    provider's output size (codex has none to ask for).
    """
    try:
        sides = ratio_sides(aspect_ratio)
    except ValueError as exc:
        raise SystemExit(f"gen: --layout-guide cannot read aspect ratio {aspect_ratio!r}") from exc
    if sides is None:
        return LAYOUT_GUIDE_LONG_EDGE, LAYOUT_GUIDE_LONG_EDGE
    width, height = sides
    scale = LAYOUT_GUIDE_LONG_EDGE / max(width, height)
    return round(width * scale), round(height * scale)


def layout_guide_cell(aspect_ratio: str | None) -> dict[str, Any]:
    """The one-slot guide's cell for the requested ratio: its size, safe margins and the two anatomy lines,
    one margin inside the safe box's top and bottom edges. What `layout_guide_text` says and
    `draw_layout_guide` draws."""
    # Imported here: `prepare` owns the row guide and pulls in the row machinery.
    from .prepare import normalize_cell

    width, height = layout_guide_size(aspect_ratio)
    cell = normalize_cell({"width": width, "height": height}, width, None)
    margin_y = int(cell["safe_margin_y"])
    return {**cell, "crown_y": 2 * margin_y, "floor_y": height - 1 - 2 * margin_y}


def draw_layout_guide(path: Path, aspect_ratio: str | None) -> dict[str, Any]:
    """Draws the one-slot guide at `path` and answers its cell (`layout_guide_cell`)."""
    from .prepare import draw_guide

    from PIL import Image, ImageDraw

    cell = layout_guide_cell(aspect_ratio)
    width, height = int(cell["width"]), int(cell["height"])
    draw_guide(path, 1, {key: value for key, value in cell.items() if key not in ("crown_y", "floor_y")})
    # The anatomy lines as the row experiments drew them on a 256 px cell (5 px lines, 16 px x 7 px
    # centre marks), scaled to this guide.
    scale = height / 256
    margin_x = int(cell["safe_margin_x"])
    crown_y, floor_y = int(cell["crown_y"]), int(cell["floor_y"])
    center = width // 2
    line, mark, half = max(1, round(5 * scale)), max(1, round(7 * scale)), round(8 * scale)
    image = Image.open(path).convert("RGB")
    draw = ImageDraw.Draw(image)
    for y, colour, accent in ((crown_y, CROWN_LINE, CROWN_MARK), (floor_y, FLOOR_LINE, FLOOR_MARK)):
        draw.line((margin_x, y, width - 1 - margin_x, y), fill=colour, width=line)
        draw.line((center - half, y, center + half, y), fill=accent, width=mark)
    image.save(path)
    return cell


def layout_guide_kind(value: bool | str | None) -> str | None:
    """Which guide `--layout-guide` asks for: True (the bare flag, a Python caller's bool) is the figure guide."""
    if value is True:
        return "figure"
    if value in (None, False):
        return None
    if value not in LAYOUT_GUIDE_KINDS:
        raise SystemExit(f"gen: unknown --layout-guide {value!r}; expected one of {', '.join(LAYOUT_GUIDE_KINDS)}")
    return str(value)


def _make_provider(name: str, *, keep_session: bool):
    if name == PROVIDER_CODEX:
        return CodexProvider(keep_session=keep_session)
    if name == PROVIDER_GROK:
        return GrokProvider()
    if name == PROVIDER_OPENAI:
        return OpenAIProvider()
    if name == PROVIDER_GEMINI:
        return GeminiProvider()
    if name == PROVIDER_HIGGSFIELD:
        return HiggsfieldProvider()
    if name == PROVIDER_ANTIGRAVITY:
        return AntigravityProvider(keep_session=keep_session)
    if name == PROVIDER_GFLOW:
        return GflowProvider()
    raise SystemExit(f"gen: unknown provider {name!r}; expected one of {', '.join(PROVIDERS)}")


# Why `auto` steps down to chroma when reference images are attached (2026-09-08
# 실측, plan sprite-gen/parts-rig): codex image_gen with `--ref` returned real
# alpha in 1/6 runs and drew a checkerboard (RGB) in 5/6, while the same prompts
# on a #00FF00 key + chroma keying succeeded 6/6. The edit path is not a reliable
# alpha source, so `auto` does not gamble on it — the decision is made before the
# model runs, printed, and recorded in the report (`alpha.strategy_source`).
# An explicit `--alpha-mode native` still forces it (and fails loud on RGB).
# The key planned this way is applied only to a raw that needs it: a raw that came
# back with a real transparent background anyway (`chroma.classify_raw_alpha`,
# 2026-10-04: a transparent `--ref` is answered with alpha) is published on its own
# alpha, measured as a native one (STRATEGY_SOURCE_REFS_RAW_ALPHA), because keying
# it again mattes the outline away. A checkerboard or key background is still keyed.
# Because the key is the engine's plan, the engine asks for it: a prompt that names no
# key background gets the chosen key's line (`chroma.KEY_BACKGROUND_TEXT`), since a ref
# prompt without one came back on white and keying white takes the outline with it.
STRATEGY_SOURCE_PROVIDER = "provider-default"
STRATEGY_SOURCE_REFS = "refs-attached"
STRATEGY_SOURCE_REFS_RAW_ALPHA = "refs-attached-raw-alpha"
STRATEGY_SOURCE_EXPLICIT = "explicit"


def resolve_transparency_strategy(backend, alpha_mode: str, *, refs: list[Path] | None = None) -> tuple[str, str]:
    """Decide which transparency strategy this generation runs.

    Returns (strategy, source). The provider's declared `transparency` is the
    only source of what it can do; `alpha_mode` may pick `chroma` on a native
    provider (the prompt already carries a key background) but can never pick
    `native` on a chroma-only provider. `auto` on a native provider steps down to
    `chroma` when reference images are attached (see STRATEGY_SOURCE_REFS).
    """
    if alpha_mode not in ALPHA_MODES:
        raise SystemExit(f"gen: unknown --alpha-mode {alpha_mode!r}; expected one of {', '.join(ALPHA_MODES)}")
    declared = getattr(backend, "transparency", None)
    if declared not in TRANSPARENCY_STRATEGIES:
        raise SystemExit(
            f"gen: provider {getattr(backend, 'name', backend)!r} declares no transparency "
            f"strategy (got {declared!r}); expected one of {', '.join(TRANSPARENCY_STRATEGIES)}"
        )
    if alpha_mode == ALPHA_MODE_AUTO:
        if declared == TRANSPARENCY_NATIVE and refs:
            return TRANSPARENCY_CHROMA, STRATEGY_SOURCE_REFS
        return declared, STRATEGY_SOURCE_PROVIDER
    if alpha_mode == TRANSPARENCY_NATIVE and declared != TRANSPARENCY_NATIVE:
        raise SystemExit(
            f"gen: --alpha-mode native is not a capability of provider {backend.name!r} "
            f"(its transparency strategy is {declared!r}); use --alpha-mode chroma or another provider"
        )
    return alpha_mode, STRATEGY_SOURCE_EXPLICIT


def _codex_available() -> tuple[bool, str]:
    """Is codex usable here? Returns (ok, reason_if_not), by `codex_provider.codex_login` —
    the one reading of how codex is signed in. Monkeypatchable in tests."""
    login = codex_provider.codex_login()
    return login.source is not None, login.reason


@dataclass(frozen=True)
class ProviderOrder:
    """The providers a call that names none runs on, the first that can: `source` is the report's
    `provider_resolved_from` when the first one runs, `chosen_by` who chose what comes after it (a variable's name |
    `saved` | `default`)."""

    providers: tuple[str, ...]
    source: str
    chosen_by: str
    listed: bool = False  # given as an order, not as codex and the choice for when it cannot run
    alone: bool = False  # one provider the environment names: its failure is the call's, as when --provider names it


@dataclass(frozen=True)
class Tried:
    """A provider of the order that could not run here."""

    provider: str
    cause: str
    reason: str


def parse_provider_order(text: str) -> str:
    """A provider order as it is saved, `codex,antigravity`: providers of `PROVIDERS`, each once, first to last.
    ValueError says what is wrong with it."""
    names = [name.strip() for name in text.split(",")]
    if PROVIDER_CLOUD in names:
        raise ValueError(f"{PROVIDER_CLOUD} cannot be in a provider order: each still's price is asked and confirmed, so "
                         f"it runs only when --provider {PROVIDER_CLOUD} names it")
    unknown = [name for name in names if name not in PROVIDERS]
    if unknown:
        raise ValueError(f"{unknown[0]!r} is not a provider; an order is a comma list of {', '.join(PROVIDERS)}")
    if len(set(names)) != len(names):
        raise ValueError(f"{text!r} names a provider twice")
    return ",".join(names)


def provider_order() -> ProviderOrder:
    """The order a call that names no provider runs on. The environment first — one provider (DEFAULT_PROVIDER_ENV) or
    an order (PROVIDER_ORDER_ENV), not both — then the saved order, then codex and, after it, the choice for when it
    cannot run (`codex_unavailable_choice`: a provider, or none for `ask`).

    openai, and every other provider that bills per call, is in it only as the user's own choice."""
    configured = os.environ.get(DEFAULT_PROVIDER_ENV, "").strip()
    listed = os.environ.get(PROVIDER_ORDER_ENV, "").strip()
    if configured and listed:
        raise SystemExit(f"gen: {DEFAULT_PROVIDER_ENV} names one provider and {PROVIDER_ORDER_ENV} an order; "
                         "unset one of them")
    if configured and configured not in PROVIDERS:
        raise SystemExit(f"gen: {DEFAULT_PROVIDER_ENV}={configured!r} is not a known provider; "
                         f"expected one of {', '.join(PROVIDERS)}")
    # Only a codex default has a next provider. A grok default that is down fails loud at generation time rather
    # than reverse-falling back to codex.
    if configured and configured != PROVIDER_CODEX:
        return ProviderOrder((configured,), DEFAULT_PROVIDER_ENV, DEFAULT_PROVIDER_ENV, alone=True)
    if listed:
        try:
            names = parse_provider_order(listed)
        except ValueError as exc:
            raise SystemExit(f"gen: {PROVIDER_ORDER_ENV}: {exc}") from exc
        return ProviderOrder(tuple(names.split(",")), PROVIDER_ORDER_ENV, PROVIDER_ORDER_ENV, listed=True)
    choice, chosen_by = codex_unavailable_choice()
    if not configured and chosen_by != CODEX_UNAVAILABLE_ENV:
        saved = _saved_general().get(PROVIDER_ORDER_SETTING)
        if saved:
            return ProviderOrder(tuple(saved.split(",")), SAVED_ORDER_SOURCE, "saved", listed=True)
    after = () if choice == CODEX_UNAVAILABLE_ASK else (choice,)
    return ProviderOrder((PROVIDER_CODEX, *after), DEFAULT_PROVIDER_ENV if configured else "hard-default", chosen_by)


def _saved_general() -> dict[str, str]:
    """The saved settings every profile shares (`workflow.preferences`). A file that cannot be read is refused."""
    # The settings owner imports this package (its catalog names the choices), so it is imported here.
    from sprite_gen.workflow.preferences import read_settings

    try:
        return read_settings()["general"]
    except (ValueError, OSError) as exc:
        raise SystemExit(f"gen: {exc}") from exc


def codex_unavailable_choice() -> tuple[str, str]:
    """What comes after a codex that cannot run where no order is given, and who said so: (choice,
    `CODEX_UNAVAILABLE_ENV` | `saved` | `default`). The environment first, then the saved preference, then `ask`."""
    configured = os.environ.get(CODEX_UNAVAILABLE_ENV, "").strip()
    if configured:
        if configured not in CODEX_UNAVAILABLE_CHOICES:
            raise SystemExit(f"gen: {CODEX_UNAVAILABLE_ENV}={configured!r} is not a choice; "
                             f"expected one of {', '.join(CODEX_UNAVAILABLE_CHOICES)}")
        return configured, CODEX_UNAVAILABLE_ENV
    saved = _saved_general().get(CODEX_UNAVAILABLE_SETTING)
    if saved:
        return saved, "saved"
    return CODEX_UNAVAILABLE_DEFAULT, "default"


def _next_provider(order: ProviderOrder, tried: list[Tried]) -> str:
    """The next provider of `order` after the `tried` ones, a codex that is not signed in added to them on the way
    (the one login read before its provider is called; the others' is read by the call itself). With none left, the
    question is asked (`CodexUnavailableAsk`)."""
    for provider in order.providers[len(tried):]:
        ok, reason = _codex_available() if provider == PROVIDER_CODEX and not order.alone else (True, "")
        if ok:
            return provider
        tried.append(Tried(provider, CAUSE_LOGIN, reason))
    if len(tried) == 1:
        reason = tried[0].reason
    else:
        reason = "; ".join(f"{one.provider}: {one.reason}" for one in tried)
    raise ask_codex_unavailable(codex_unavailable_question(tried[0].cause, reason,
                                                           tried=tuple(one.provider for one in tried)))


def _switch(order: ProviderOrder, tried: list[Tried], provider: str) -> dict[str, Any] | None:
    """The switch the report keeps as `provider_fallback`: from the order's first provider, why that one could not run,
    and, where more than one could not, each of them (`tried`). None when the first one runs."""
    if not tried:
        return None
    return {"from": tried[0].provider, "to": provider, "cause": tried[0].cause, "reason": tried[0].reason,
            "default_source": order.source, "chosen_by": order.chosen_by,
            **({"tried": [vars(one) for one in tried]} if len(tried) > 1 else {})}


def resolve_default_provider() -> tuple[str, dict[str, Any] | None]:
    """The provider a call that names none starts on, and the switch that led there or None: the first of
    `provider_order` but for a codex that is not signed in here."""
    order, tried = provider_order(), []
    provider = _next_provider(order, tried)
    return provider, _switch(order, tried, provider)


def _announce_switch(verb: str, order: ProviderOrder, last: Tried, provider: str) -> None:
    why, flag = (("the next in the provider order", "--provider-order") if order.listed
                 else ("the choice for when codex cannot run", "--codex-unavailable"))
    print(f"sprite-gen {verb}: default provider '{last.provider}' cannot run ({last.reason}) "
          f"{PROVIDER_SWITCH_WORDS} '{provider}', {why} "
          f"({'saved with sprite-gen defaults' if order.chosen_by == 'saved' else order.chosen_by}). "
          f"Pass --provider to name one, or change it with `sprite-gen defaults save {flag}`.",
          file=sys.stderr, flush=True)


def run_on_default(verb: str, provider: str | None, call: Callable[[str, str, dict[str, Any] | None], Any],
                   ) -> tuple[Any, str, dict[str, Any] | None]:
    """`call(provider, resolved_from, switch)` on the provider `--provider` named, else on the first of the provider
    order that can run: returns (its result, how the provider was chosen — `provider_resolved_from` — and the switch
    or None).

    The one place a call that names no provider is resolved (`gen`, `logo`). A provider that cannot run here
    (`base.ProviderCannotRun`: not signed in, or its usage used up) hands the call to the next, said on stderr; after
    the last, the question. Every other failure ends the call where it is. A named provider runs as named: no order is
    read for it, and a named codex whose usage is used up wherever it may run (`codex_accounts`) ends with the
    question."""
    if provider is not None:
        try:
            return call(provider, "explicit", None), "explicit", None
        except codex_provider.CodexUsageLimit as exc:
            if provider != PROVIDER_CODEX:
                raise
            raise ask_codex_unavailable(codex_unavailable_question(exc.cause, exc.said)) from exc
    order = provider_order()
    tried: list[Tried] = []
    while True:
        provider = _next_provider(order, tried)
        switch = _switch(order, tried, provider)
        if tried:
            _announce_switch(verb, order, tried[-1], provider)
        resolved_from = f"fallback-from-{tried[0].provider}" if tried else order.source
        try:
            return call(provider, resolved_from, switch), resolved_from, switch
        except ProviderCannotRun as exc:
            if order.alone:
                raise
            tried.append(Tried(provider, exc.cause, exc.said))


def trim_to_alpha(path: Path, *, threshold: int = 8) -> dict[str, Any]:
    """Crop a transparent PNG in place to the bbox of its opaque pixels.

    A generated still carries an unpredictable band of empty alpha below the feet
    (and around the sides); two stills placed on the same floor line then stand at
    different heights. Trimming makes the image's bottom edge the ground-contact
    line, which is what every placement (scene, strip, runtime) anchors on. The
    subject is never cut — only fully transparent margin goes."""
    from PIL import Image

    with Image.open(path) as im:
        rgba = im.convert("RGBA")
        before = rgba.size
        box = rgba.getchannel("A").point(lambda v: 255 if v >= threshold else 0).getbbox()
        if box is None:
            raise SystemExit(f"gen: --trim-alpha: {path} is fully transparent; nothing to keep")
        cropped = rgba.crop(box)
        cropped.save(path)
    return {
        "bbox": list(box),
        "before": list(before),
        "after": list(cropped.size),
        "margin_px": {"left": box[0], "top": box[1], "right": before[0] - box[2], "bottom": before[1] - box[3]},
    }


def edit_mask(mask: Path, base: Path, sent: Path) -> dict[str, Any]:
    """Read `--mask` (`util.light_mask`: its white pixels may change, its black ones are kept) for the picture `base`
    and write it at `sent` as `GenRequest.mask`; answers the report's record of it. One meaning of a mask on every
    provider: an adapter whose service marks the change another way converts it. A mask with transparent pixels is
    refused, because OpenAI's own masks mark the change by transparency and could be read here as their opposite."""
    from PIL import Image, ImageOps

    try:
        read = light_mask.read(mask)
    except OSError as exc:
        raise SystemExit(f"gen: --mask {mask} is not a picture that can be read ({exc})") from exc
    try:
        with Image.open(base) as image:
            size = ImageOps.exif_transpose(image).size
    except OSError as exc:
        raise SystemExit(f"gen: the first --ref {base} is not a picture that can be read ({exc})") from exc
    if int(read.alpha.min()) < 255:
        raise SystemExit(f"gen: --mask {mask} has transparent pixels; a mask here is opaque black and white, white where "
                         "the first --ref may change (the engine makes OpenAI's transparent form itself)")
    if read.size != size:
        raise SystemExit(f"gen: --mask {mask} is {read.size[0]}x{read.size[1]} and the first --ref is "
                         f"{size[0]}x{size[1]}; they must be the same size")
    if not read.cells.any():
        raise SystemExit(f"gen: --mask {mask} has no white pixel, so nothing of the first --ref may change")
    Image.fromarray((read.cells * 255).astype("uint8")).save(sent)
    return {"path": str(mask), "sha256": read.sha256, "editable_pct": round(100 * float(read.cells.mean()), 2)}


def generate_image(
    provider: str,
    prompt: str,
    out: Path,
    *,
    refs: list[Path] | None = None,
    facing: str | None = None,
    facing_fix: str = "none",
    view: str | None = None,
    handed: list[handed_mod.Handed] | None = None,
    body_plan: list[Body] | None = None,
    model: str | None = None,
    aspect_ratio: str | None = None,
    quality: str | None = None,
    resolution: str | None = None,
    size: str | None = None,
    mask: Path | None = None,
    transparent: bool = False,
    alpha_mode: str = ALPHA_MODE_AUTO,
    chroma_key: str = MAGENTA,
    white_check: Path | None = None,
    trim_alpha: bool = False,
    keep_session: bool = False,
    workdir: Path | None = None,
    decontam: str = extract_mod.OFF,
    layout_guide: bool | str | None = False,
) -> GenResult:
    """Generate one image and return a GenResult. Raises SystemExit on any failure.

    `layout_guide`: "figure" (or True) attaches the one-slot figure guide."""
    guide_kind = layout_guide_kind(layout_guide)
    if decontam not in extract_mod.DECONTAM_MODES:
        raise SystemExit(f"gen: unknown --decontam {decontam!r}; expected off|auto|palette")
    if decontam == extract_mod.PALETTE and not transparent:
        raise SystemExit("gen: --decontam applies to the chroma key of a --transparent image; add --transparent")
    prompt = (prompt or "").strip()
    if not prompt:
        raise SystemExit("gen: empty prompt; pass --prompt or --prompt-file")
    if facing is not None:
        facing_mod.validate(facing, facing_fix)
    _check_view(view, facing, facing_fix, handed, body_plan)
    out = out.expanduser().resolve()
    refs = [Path(r).expanduser().resolve() for r in (refs or [])]
    for ref in refs:
        if not ref.is_file():
            raise SystemExit(f"gen: reference image not found: {ref}")

    backend = _make_provider(provider, keep_session=keep_session)
    if mask is not None:
        if backend.name not in MASK_PROVIDERS:
            raise SystemExit(f"gen: {backend.name} has no way to take a --mask; use --provider "
                             f"{' or '.join(MASK_PROVIDERS)}, or drop it and say in the prompt what to change")
        if not refs:
            raise SystemExit("gen: --mask says what of the first --ref may change; add the --ref it masks")
        mask = Path(mask).expanduser().resolve()
    # The picture's shape, which the layout guide draws: the ratio asked for, else the exact size's own.
    shape = aspect_ratio
    if size is not None:
        if backend.name not in EXACT_SIZE_PROVIDERS:
            raise SystemExit(f"gen: --size is an exact gpt-image size, which {backend.name} cannot be asked for; "
                             f"use --provider {' or '.join(EXACT_SIZE_PROVIDERS)}, or --aspect-ratio")
        width, height = openai_provider.check_size(size, aspect_ratio)
        if ratio_sides(aspect_ratio) is None:  # no ratio, or `auto`: the guide takes the size's shape
            shape = f"{width}:{height}"
    if refs and facing is not None and getattr(backend, "vision", True) is False:
        # before the provider is called: the check reads the result back, and a paid image must not end in this
        raise SystemExit(f"gen: --facing with --ref checks the result's facing with a vision call, and {backend.name} "
                         "has none; drop --facing, or generate with codex, grok or openai")
    # Decided before the model runs: the strategy shapes the transport prompt
    # (native asks for alpha) and the post-process (chroma keys it out).
    strategy: str | None = None
    strategy_source: str | None = None
    if transparent:
        # The layout guide is an attached image as much as a --ref is: the same step down applies.
        attached_for_strategy = [*refs, Path(LAYOUT_GUIDE_NAME)] if guide_kind else refs
        strategy, strategy_source = resolve_transparency_strategy(backend, alpha_mode, refs=attached_for_strategy)
        if decontam == extract_mod.PALETTE and strategy != TRANSPARENCY_CHROMA:
            # before the provider is called: a paid generation must not end in this refusal
            raise SystemExit(f"gen: --decontam removes a chroma key; this image would use {strategy} alpha "
                             "(pass --alpha-mode chroma to key it instead)")
    # The key is the engine's plan when `auto` stepped down for the refs, so the engine asks for it: a
    # ref prompt with no key background is answered on white or another light ground, and keying that
    # takes the outline and light fills with it (2026-10-04). A key the prompt already names stays.
    parts = still_prompt(prompt, view=view, facing=facing, handed=handed, body_plan=body_plan, refs=bool(refs),
                         key=chroma_key if strategy_source == STRATEGY_SOURCE_REFS else None,
                         layout=layout_guide_cell(shape) if guide_kind == "figure" else None)
    prompt = parts.text
    for line in prompt_parts.note_lines(parts):
        print(f"[gen] {line}", file=sys.stderr)
    key_background: dict[str, Any] | None = None
    if (key_piece := parts.piece("key-background")) is not None:
        key_background = {"injected": key_piece.added, "key": key_piece.found or chroma_key}
        print(
            f"[gen] {len(refs)} reference image(s) attached — using chroma keying instead of "
            f"{backend.name}'s native alpha (native output with refs is unstable, 2026-09-08); "
            + (f"added a {chroma_key} key background line to the prompt; " if key_piece.added
               else f"the prompt already asks for a {key_piece.found} key background; ")
            + "a result that already has a transparent background keeps its own alpha. "
            "Pass --alpha-mode native to force it.",
            file=sys.stderr,
        )
    owns_workdir = workdir is None
    workdir = Path(workdir).expanduser().resolve() if workdir else Path(tempfile.mkdtemp(prefix="sprite-gen-gen-"))
    workdir.mkdir(parents=True, exist_ok=True)
    raw = workdir / "raw.png"

    try:
        guide_cell: dict[str, Any] | None = None
        attached = list(refs)
        if guide_kind:
            guide = workdir / LAYOUT_GUIDE_NAME
            guide_cell = draw_layout_guide(guide, shape)
            # Last, so "the last attached image" in the prompt is the guide whatever the caller attached.
            attached.append(guide)
        sent_mask = workdir / EDIT_MASK_NAME if mask is not None else None
        mask_record = edit_mask(mask, refs[0], sent_mask) if mask is not None and sent_mask is not None else None
        request = GenRequest(
            prompt=prompt,
            raw=raw,
            refs=attached,
            model=model,
            aspect_ratio=aspect_ratio,
            quality=quality,
            resolution=resolution,
            size=size,
            mask=sent_mask,
            native_alpha=strategy == TRANSPARENCY_NATIVE,
        )
        # 타임아웃 1회 관측 가능 재시도 — 산발 provider 스톨은 같은 호출 재시도로
        # 대부분 통과한다 (회귀 2026-07-19). 두 번째도 스톨이면 fail loud.
        try:
            run = backend.generate(request, workdir)
        except GenTimeoutError as exc:
            print(f"[gen] {exc} — retrying once", file=sys.stderr)
            run = backend.generate(request, workdir)
        verify_png(raw)
        facing_report = None
        if refs and facing is not None:
            request, run, facing_report = facing_mod.prepare_correction(
                backend, request, run, workdir, facing=facing, fix=facing_fix, mirror_ok=not handed)
            raw = request.raw
        raw_bytes = verify_png(raw)

        # Only the key `auto` planned because of the refs is checked against the raw; an
        # explicit --alpha-mode chroma is the caller's own key and runs as asked.
        raw_alpha: dict[str, Any] | None = None
        decontam_skipped: dict[str, Any] | None = None
        if strategy_source == STRATEGY_SOURCE_REFS:
            raw_alpha = chroma_mod.classify_raw_alpha(raw)
            if raw_alpha["verdict"] == chroma_mod.RAW_ALPHA_REAL:
                if decontam != extract_mod.OFF:
                    # The generation is paid for and its alpha is good: decontam has no key to
                    # remove, so it is skipped and said, not refused (see the refusal before the call).
                    decontam_skipped = {
                        "requested": decontam,
                        "skipped": f"the raw came back with a transparent background "
                                   f"({raw_alpha['alpha_zero_pct']}% alpha 0) and has no key to remove",
                    }
                    print(f"[gen] {'warning: ' if decontam == extract_mod.PALETTE else ''}--decontam {decontam} skipped: "
                          f"{decontam_skipped['skipped']}", file=sys.stderr)
                strategy, strategy_source = TRANSPARENCY_NATIVE, STRATEGY_SOURCE_REFS_RAW_ALPHA
                print(
                    f"[gen] the raw came back with a transparent background ({raw_alpha['alpha_zero_pct']}% "
                    f"alpha 0, {raw_alpha['border_alpha_zero_pct']}% of the border) — publishing its own "
                    "alpha instead of keying it.",
                    file=sys.stderr,
                )
            elif raw_alpha["verdict"] == chroma_mod.RAW_ALPHA_AMBIGUOUS:
                raw_alpha["warning"] = (
                    f"the raw has some transparent pixels ({raw_alpha['alpha_zero_pct']}% alpha 0, "
                    f"{raw_alpha['border_alpha_zero_pct']}% of the border) but not a transparent background "
                    f"(needs {chroma_mod.RAW_ALPHA_MIN_ZERO_PCT}% and {chroma_mod.RAW_ALPHA_MIN_BORDER_ZERO_PCT}% "
                    "of the border); keyed as planned — check the outline, or pass --alpha-mode native"
                )
                print(f"[gen] warning: {raw_alpha['warning']}", file=sys.stderr)
        ref_stats = {
            **({"key_background": key_background} if key_background is not None else {}),
            **({"raw_alpha": raw_alpha} if raw_alpha is not None else {}),
            **({"decontam": decontam_skipped} if decontam_skipped is not None else {}),
        }

        chroma_stats: dict[str, Any] | None = None
        alpha_stats: dict[str, Any] | None = None
        out.parent.mkdir(parents=True, exist_ok=True)
        if strategy == TRANSPARENCY_NATIVE:
            alpha_stats = {
                "strategy": TRANSPARENCY_NATIVE,
                "strategy_source": strategy_source,
                **ref_stats,
                **chroma_mod.verify_native_alpha(raw, out, white_check=white_check),
            }
        elif strategy == TRANSPARENCY_CHROMA:
            chroma_stats = chroma_mod.key_transparent(raw, out, key=chroma_key, white_check=white_check,
                                                      decontam=decontam)
            alpha_stats = {"strategy": TRANSPARENCY_CHROMA, "strategy_source": strategy_source,
                           **ref_stats, **chroma_stats}
        else:
            shutil.copyfile(raw, out)
        verify_png(out)
        if facing_report and (facing_report["action"] == "mirror" or facing_report.get("fallback") == "mirror"):
            facing_mod.mirror(out)
            if white_check is not None and transparent:
                facing_mod.mirror(white_check)
        trim_stats: dict[str, Any] | None = None
        if trim_alpha:
            if not transparent:
                raise SystemExit("gen: --trim-alpha needs --transparent (there is no alpha to trim on an opaque image)")
            trim_stats = trim_to_alpha(out)

        # Preserve the pre-chroma raw next to the destination for auditability.
        raw_keep = out.with_suffix(out.suffix + ".raw.png")
        shutil.copyfile(raw, raw_keep)

        return GenResult(
            provider=run.provider,
            prompt=prompt,
            out=out,
            raw=raw_keep,
            raw_bytes=raw_bytes,
            elapsed_seconds=run.elapsed_seconds,
            model=run.model,
            session_id=run.session_id,
            refs=refs,
            transparent=transparent,
            alpha=alpha_stats,
            chroma=chroma_stats,
            extra={**run.extra, **({"trim_alpha": trim_stats} if trim_stats else {}),
                   **({"facing": facing_report} if facing_report else {}),
                   **({"view": {"direction": view, "facing": facing if view in handed_mod.LATERAL_VIEWS else None,
                                "handed": [vars(h) for h in handed or []],
                                **({"body_plan": [vars(b) for b in body_plan]} if body_plan else {})}} if view else {}),
                   **({"mask": mask_record} if mask_record else {}),
                   **({"layout_guide": guide_cell} if guide_cell else {}),
                   **({"prompt_notes": parts.notes} if parts.notes else {})},
        )
    finally:
        if owns_workdir:
            shutil.rmtree(workdir, ignore_errors=True)


def _check_view(view: str | None, facing: str | None, facing_fix: str, handed: list[handed_mod.Handed] | None,
                body_plan: list[Body] | None = None) -> None:
    """Refuse a `--direction` / `--facing` / `--handed` / `--body-plan` combination that cannot be drawn, before
    anything runs."""
    if view is None:
        if handed:
            raise SystemExit("gen: --handed needs --direction: where an item shows depends on the view")
        if body_plan:
            raise SystemExit("gen: --body-plan needs --direction: it changes the view sentence, which only "
                             "--direction adds")
        return
    handed_mod.validate_view(view, facing)
    if view not in handed_mod.LATERAL_VIEWS and facing is not None:
        raise SystemExit(f"gen: the {view} view is not turned to a side; drop --facing")
    if handed and facing_fix == "mirror":
        raise SystemExit("gen: --facing-fix mirror turns the picture over and moves every --handed item to the other "
                         "side; use regen (it never mirrors with --handed) or none")


def still_prompt(prompt: str, *, view: str | None = None, facing: str | None = None,
                 handed: list[handed_mod.Handed] | None = None, body_plan: list[Body] | None = None,
                 refs: bool = False, key: str | None = None,
                 layout: dict[str, Any] | None = None) -> prompt_parts.Prompt:
    """The prompt a still is drawn from: the caller's text, then the engine's pieces (`prompt_parts.Prompt.add`;
    without `handed` or `body_plan`, 2.22.0's prompt to the byte). In order:

    - `view` (`--direction`): the sentence for drawing the still at that view, turned to `facing` (the side and
      diagonal views; a `body_plan` that is not one biped gets it without the feet, chest, hips, shoulders and
      shoes and with what it stands on, `still_view_text`), then where each `handed` item is in it
      (`handedness.text`);
    - with `refs` and a `facing`: the turn over the reference (`facing.prompt_suffix`);
    - `key` (green / magenta, a ref run `auto` planned to key): the key background line, unless the prompt
      names a key background already;
    - `layout` (the `--layout-guide` cell): where the guide's lines are.
    """
    figures = body_mod.figures(body_plan)
    parts = prompt_parts.Prompt(prompt, caller=f"{prompt} {figures}" if figures else None)
    if view is not None:
        # The view sentences are the video pipeline's (a still is drawn for the clip that starts from it).
        from sprite_gen.video.batch import still_view_text

        text = still_view_text(view, facing or "right", body_plan)
        parts.add("view", text[0].upper() + text[1:] + ".", facing=facing or prompt_parts.NO_TURN)
        if handed:
            parts.add("handed", handed_mod.text(handed, view, facing), sep=" ", handed=handed)
    if refs and facing is not None:
        parts.add("facing", facing_mod.prompt_suffix(facing), facing=facing)
    if key is not None:
        parts.add("key-background", chroma_mod.KEY_BACKGROUND_TEXT[key], key=key)
    if layout is not None:
        parts.add("layout", layout_guide_text(layout))
    return parts


class _Unnamed(str):
    """A flag's default that says the flag was not named: the same word wherever it is used, told apart from that
    word named (a plain `str`, from the command line or a keyword of `run`) by its type alone."""


# `--chroma-key` left out: magenta, as it always was on a local provider. The cloud's own default is green, so it
# sends the key only when named (`chroma_key_named`).
CHROMA_KEY_UNNAMED = _Unnamed(MAGENTA)


def chroma_key_named(value: object) -> bool:
    return not isinstance(value, _Unnamed)


# The flags `gen` has for `--provider cloud` alone, by their argparse names, each with the value it has when not
# given. A local provider has nothing to do with one, so it is refused by name before the provider is built.
CLOUD_ONLY_FLAGS: dict[str, Any] = {"character": None, "yes": False, "dry_run": False, "idempotency_key": None}


def _refuse_cloud_flags(args: argparse.Namespace) -> None:
    given = ["--" + dest.replace("_", "-") for dest, unset in CLOUD_ONLY_FLAGS.items()
             if getattr(args, dest, unset) != unset]
    if given:
        raise SystemExit(f"gen: {', '.join(given)} {'is' if len(given) == 1 else 'are'} for --provider "
                         f"{PROVIDER_CLOUD} (docs/cloud.md); a local provider has no use for "
                         f"{'it' if len(given) == 1 else 'them'}")


def _run(args: argparse.Namespace) -> int:
    prompt = args.prompt
    if args.prompt_file:
        prompt = Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    if args.provider == PROVIDER_CLOUD:
        # The opt-in cloud, and only when named: imported here so that a run on a local provider loads none of it.
        from sprite_gen.cloud import still as cloud_still

        return cloud_still.run(args, prompt or "", _build_parser())
    _refuse_cloud_flags(args)
    result, resolved_from, fallback = run_on_default("gen", args.provider, lambda provider, *_: generate_image(
        provider,
        prompt or "",
        args.out,
        refs=args.ref,
        facing=None if args.facing == "preserve" else args.facing,
        facing_fix=args.facing_fix,
        view=getattr(args, "direction", None),
        handed=handed_mod.parse_all(list(getattr(args, "handed", None) or [])) or None,
        body_plan=body_mod.parse_all(list(getattr(args, "body_plan", None) or [])) or None,
        model=args.model,
        aspect_ratio=args.aspect_ratio,
        quality=args.quality,
        resolution=args.resolution,
        size=args.size,
        mask=args.mask,
        transparent=args.transparent,
        alpha_mode=args.alpha_mode,
        chroma_key=args.chroma_key,
        white_check=args.white_check,
        trim_alpha=bool(getattr(args, "trim_alpha", False)),
        keep_session=args.keep_session,
        workdir=args.workdir,
        decontam=str(getattr(args, "decontam", None) or extract_mod.OFF),
        layout_guide=getattr(args, "layout_guide", None),
    ))
    payload = result.to_dict()
    # `provider` in the payload is always the backend that actually generated the
    # image; `provider_resolved_from` records HOW it was chosen and
    # `provider_fallback` records the switch from a codex that could not run to the
    # provider the user chose for that (No Silent Fallback — the report names which
    # provider was used and why).
    payload["provider_resolved_from"] = resolved_from
    if fallback:
        payload["provider_fallback"] = fallback
    if args.report:
        report_path = Path(args.report).expanduser().resolve()
        atomic_write_text(report_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        payload["report"] = str(report_path)
    print_json(payload)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sprite-gen gen", description=__doc__)
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--provider",
        choices=(*PROVIDERS, PROVIDER_CLOUD),
        default=None,
        help=(
            f"generation backend; without it {DEFAULT_PROVIDER_ENV} names one, else the provider order runs: the first "
            f"of {PROVIDER_ORDER_ENV} or `sprite-gen defaults save --provider-order` that can, else codex. One that "
            "cannot run (not signed in, or its usage used up) hands the call to the next; after the last, and after "
            f"codex with nothing chosen, the call asks (exit {CODEX_UNAVAILABLE_EXIT}). A provider named here never "
            "switches. "
            "codex and grok run on a subscription login; openai is for servers and SaaS "
            "and is billed per call on OPENAI_API_KEY, so it runs only when chosen; higgsfield runs on "
            "the `higgsfield` CLI login, or without one on HF_API_KEY_ID/HF_API_KEY_SECRET, billed per call; "
            "antigravity runs on the `agy` CLI login only; gemini is Nano Banana 3 on the Gemini API, billed per call on "
            "GEMINI_API_KEY, only when chosen; gflow runs on the `gflow` CLI Google Flow login only. "
            f"{PROVIDER_CLOUD} is none of these: the opt-in SpriteGen cloud draws the still on the credits of "
            "`sprite-gen login` (docs/cloud.md), only when named here and never as a default"
        ),
    )
    parser.add_argument("--prompt")
    parser.add_argument("--prompt-file", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--ref", action="append", type=Path, default=[], help="reference image (repeatable)")
    parser.add_argument("--mask", type=Path, metavar="MASK.png", help=(
        "what of the first --ref may change: an opaque black and white picture of its size, white where it may, black "
        f"where it is kept. Only {', '.join(MASK_PROVIDERS)} take one (higgsfield on its CLI login, with --model "
        f"{', '.join(MASK_MODELS)}); every other provider refuses it. On openai the mask guides the model and does "
        "not bind it"))
    parser.add_argument("--model", help="the provider's model; on higgsfield a CLI job type (`higgsfield model list "
                        "--image`, default gpt_image_2_6) or, on the API key, a documented endpoint; on gflow an image "
                        "model or alias (`gflow models list`, default nano2); on codex and "
                        "antigravity the driver, the model of the session that calls the picture tool "
                        "(antigravity: one `agy models` lists)")
    parser.add_argument("--aspect-ratio", help="every provider but codex, which ignores it, e.g. 1:1 16:9 9:16 (openai maps it to a gpt-image size; higgsfield sends it when the model takes it; antigravity takes 1:1 2:3 3:2 3:4 4:3 9:16 16:9; gemini those and 1:4 1:8 4:1 4:5 5:4 8:1 21:9; gflow takes 1:1 16:9 9:16 4:3 3:4)")
    parser.add_argument(
        "--quality",
        choices=QUALITIES,
        default=None,
        help=(
            "rendering effort billed for this image; openai carries the whole range "
            "(low..max, auto = the model decides) and grok takes low / medium / auto; "
            "higgsfield sends it to a model that declares it (gpt_image_2_6: the whole range); "
            "codex, antigravity, gemini and gflow have none. "
            "Omitted = the provider's own default. A provider that cannot honour the "
            "level fails instead of downgrading it"
        ),
    )
    parser.add_argument(
        "--resolution",
        choices=RESOLUTIONS,
        default=None,
        help=(
            "output size tier, priced together with --quality: grok Imagine's "
            "1k / 1.5k / 2k (tier names, not pixel counts — 1.5k renders 1408px at 1:1). "
            "Omitted = the provider's own default (grok: 1k). higgsfield sends it to a "
            "model that declares that tier; gemini takes 1k and 2k (omitted: 1k). openai sizes from "
            "--aspect-ratio, and codex, antigravity and gflow have no size tier to set, so they "
            "refuse this flag instead of ignoring it"
        ),
    )
    parser.add_argument(
        "--size",
        default=None,
        metavar="WIDTHxHEIGHT",
        help=(
            "an exact output size in pixels, openai only (gpt-image `size`): both sides multiples of 16, "
            "neither over 3840, ratio within 1:3..3:1, 655,360 to 8,294,400 pixels — up to 3840x2160 (4K). "
            "With --aspect-ratio the two must agree. Billed by size and --quality; other providers refuse it"
        ),
    )
    parser.add_argument(
        "--transparent",
        action="store_true",
        help=(
            "publish a transparent RGBA PNG using the provider's transparency strategy: "
            "codex asks image_gen for real alpha, openai and gemini ask for background=transparent (native), "
            "grok, higgsfield, antigravity and gflow are keyed out of a chroma background"
        ),
    )
    parser.add_argument(
        "--alpha-mode",
        choices=ALPHA_MODES,
        default=ALPHA_MODE_AUTO,
        help=(
            "transparency strategy for --transparent: auto = the provider's declared strategy "
            "(native on codex, openai and gemini, but chroma whenever --ref is attached — native alpha with refs is unstable — "
            "with the --chroma-key background line added to a prompt that names no key); "
            "chroma forces chroma keying (e.g. a codex prompt that already carries a key background); "
            "native forces native alpha and is refused on a provider that cannot return alpha"
        ),
    )
    parser.add_argument(
        "--decontam",
        choices=extract_mod.DECONTAM_MODES,
        default=extract_mod.OFF,
        help="chroma keying: re-explain key-tinted edges (hair strands, outlines) with the subject's own "
        "colours after the matte. off (default) publishes the matte as it is; auto runs it where it "
        "applies (chroma strategy, a subject interior); palette demands it",
    )
    parser.add_argument("--chroma-key", choices=sorted(chroma_mod.KEYS), default=CHROMA_KEY_UNNAMED,
                        help=f"the key background a chroma-keyed --transparent image is drawn on (default {MAGENTA}); "
                        f"on --provider {PROVIDER_CLOUD} the cloud's own green unless named")
    parser.add_argument("--facing", choices=(*facing_mod.FACINGS, "preserve"), default="preserve", help="with --ref: required direction; preserve (default) leaves prompt and pixels unchanged")
    parser.add_argument("--facing-fix", choices=facing_mod.FIXES, default="none", help="with --ref and --facing: record only (none, default), or opt into mirror / one regen")
    parser.add_argument("--direction", choices=handed_mod.VIEWS, help="draw the still at this sprite view: the engine's view sentence is added to the prompt (side and diagonal views also take --facing right|left)")
    parser.add_argument("--handed", action="append", default=[], metavar="ITEM=SIDE [PART]", help="with --direction: an asymmetric item on one of the character's own sides, e.g. 'the black smartwatch=left wrist' (repeatable); the prompt says where it is in this view, and the still is never mirrored")
    parser.add_argument("--body-plan", action="append", default=[], metavar="PLAN | FIGURE=PLAN", help="with --direction: what the character stands on, biped (default), quadruped or legless; a scene of several figures names each, e.g. 'the man=biped' 'the horse=quadruped' (repeatable): the view sentence names no part the body lacks, as video-set --body-plan")
    parser.add_argument("--trim-alpha", action="store_true", help="with --transparent: crop the published PNG to its opaque bbox so the bottom edge is the foot line (margins reported)")
    parser.add_argument(
        "--layout-guide",
        nargs="?",
        const="figure",
        choices=LAYOUT_GUIDE_KINDS,
        default=None,
        help=(
            "attach a layout guide after any --ref. Bare or `figure`: a one-slot guide (frame, inner safe "
            "area at the row guide's 9.4 %% margin, center line) asking for the whole subject inside the "
            "safe area, with room above the head and below the feet; drawn for --aspect-ratio, square "
            "without one"
        ),
    )
    parser.add_argument("--white-check", type=Path, help="write a white-composite check image")
    parser.add_argument("--keep-session", action="store_true", help="codex: do not delete the rollout jsonl; antigravity: do not remove the agy conversation")
    parser.add_argument("--report", type=Path, help="write the generation report JSON here")
    parser.add_argument("--workdir", type=Path, help="reuse this working dir instead of a temp dir")
    cloud = parser.add_argument_group(
        f"--provider {PROVIDER_CLOUD}", "the opt-in SpriteGen cloud (docs/cloud.md). It takes --prompt/--prompt-file, "
        "--out, --transparent, --aspect-ratio 1:1, --quality, --direction, --chroma-key, --report and one --ref (a "
        "still the cloud made), and refuses the flags that steer the local pipeline and the prompt pieces its "
        "request has no field for (--facing, --handed, --body-plan)")
    cloud.add_argument("--character", metavar="SLUG", help="the cloud character the still belongs to")
    cloud.add_argument("--yes", action="store_true", help="buy without being asked: the price is still asked and "
                       "said first. Without it, a run with nobody at the terminal exits 2 having sent nothing")
    cloud.add_argument("--dry-run", action="store_true", help="ask the price, say it and buy nothing")
    cloud.add_argument("--idempotency-key", metavar="KEY", help="the key the still is bought under (8 to 128 "
                       "letters, digits, _ and -); the same key again buys nothing again")
    parser.add_argument("--json", action="store_true", help="accepted on every provider: the report on stdout is "
                        "one JSON object already")


def run(**kwargs: object) -> int:
    return _run(namespace_from_kwargs(_build_parser(), kwargs))


def main(argv: list[str] | None = None) -> int:
    utf8_streams()
    return _run(_build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
