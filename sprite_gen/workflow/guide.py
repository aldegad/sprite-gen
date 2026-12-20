# SPDX-License-Identifier: Apache-2.0
"""Read-only conversation guide. It never generates, opens a view or saves choices."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from sprite_gen.gen import (CODEX_UNAVAILABLE_ASK, CODEX_UNAVAILABLE_SETTING, PROVIDER_ORDER_SETTING, PROVIDERS,
                            codex_unavailable_choice, provider_order)
from sprite_gen.gen.base import PROVIDER_CODEX

from .access import BILLING_API_CREDIT, LOGIN_UNAVAILABLE, probe_access
from .catalog import (CURATION, FIELDS, FLOWS, GENERAL_FIELDS, IMAGE_PROVIDER, MOTION_METHOD, MOTION_METHODS,
                      PROVIDER_ORDER_CHOICE, SPRITE, validate_choices)
from .preferences import read_settings


def _question(field: str) -> dict:
    """The question for `field`, offering what the catalog says it offers (`offered`), all its options without one."""
    spec = {key: value for key, value in FIELDS[field].items() if key != "offered"}
    offered = FIELDS[field].get("offered")
    if offered is not None:
        spec["options"] = {key: label for key, label in spec["options"].items() if key in offered}
    return {"field": field, **spec}


def guide(kind: str, *, stage: str = "start", base_image: Path | None = None, result: Path | None = None,
          choices: dict | None = None, confirmed_access: tuple[str, ...] = (), confirm_api_billing: bool = False) -> dict:
    explicit = validate_choices(kind, choices or {})
    if stage not in ("start", "finish"):
        raise ValueError("stage must be start or finish")
    if base_image is not None and (kind != SPRITE or not Path(base_image).is_file()):
        raise ValueError("--base-image must name an existing sprite reference image")
    if stage == "finish" and (result is None or not Path(result).exists()):
        raise ValueError("finish requires an existing --result file or run directory, after generation and QA")
    snapshot = read_settings()
    stored = snapshot["profiles"].get(kind, {})
    selected = {**stored, **explicit}
    sources = {key: "request" if key in explicit else "saved" for key in selected}
    active_fields = [key for key in FLOWS[kind]["fields"] if key != CURATION]
    if base_image is not None:
        active_fields.remove(IMAGE_PROVIDER)
    questions, blocked, access = [], [], []
    # Asked once, before the first generation, and saved: what a call that names no provider does when codex cannot
    # run. The environment answers it as well; it is never asked over a saved or given answer.
    # A given order says it too.
    order = provider_order()
    if order.listed:
        after = order.providers[order.providers.index(PROVIDER_CODEX) + 1:] if PROVIDER_CODEX in order.providers else ()
        codex_choice, codex_choice_source = (after or (CODEX_UNAVAILABLE_ASK,))[0], order.chosen_by
    else:
        codex_choice, codex_choice_source = codex_unavailable_choice()
    if stage == "start":
        for field in active_fields:
            if field not in selected:
                questions.append(_question(field))
        if codex_choice_source == "default":
            questions.append({"field": CODEX_UNAVAILABLE_SETTING, **GENERAL_FIELDS[CODEX_UNAVAILABLE_SETTING],
                              "save": "general"})
        # Report every candidate while choosing, then only the services actually
        # used. One probe per provider: its images and videos share one credential.
        required, probed = set(), {}
        if IMAGE_PROVIDER in active_fields and selected.get(IMAGE_PROVIDER) == PROVIDER_ORDER_CHOICE:
            # The call names none: what it needs is the first of the order that can run here.
            for provider in order.providers:
                probed[provider] = probe_access(provider)
                if probed[provider]["login"] != LOGIN_UNAVAILABLE:
                    required.add(provider)
                    break
            else:
                blocked.append({"provider": PROVIDER_ORDER_CHOICE, "reason": "; ".join(
                    f"{provider}: {state['reason']}" for provider, state in probed.items())})
        elif IMAGE_PROVIDER in active_fields and selected.get(IMAGE_PROVIDER):
            required.add(selected[IMAGE_PROVIDER])
        motion = MOTION_METHODS.get(selected.get(MOTION_METHOD, ""))
        if motion:
            required.add(motion["provider"])
        candidates = required | set(probed) or set(_question(IMAGE_PROVIDER)["options"])
        for provider in sorted(candidates):
            state = probed.get(provider) or probe_access(provider)
            access.append(state)
            if provider not in required:
                continue
            label = FIELDS[IMAGE_PROVIDER]["options"].get(provider, provider)
            if state["login"] == LOGIN_UNAVAILABLE:
                blocked.append({"provider": provider, "reason": state["reason"]})
            elif state["billing"] == BILLING_API_CREDIT:
                if not confirm_api_billing and not any(q["field"] == "confirm_api_billing" for q in questions):
                    questions.append({"field": "confirm_api_billing", "question": f"{label} 호출에 별도 API 크레딧을 사용할까요?",
                                      "options": {"yes": "사용", "no": "구독 로그인으로 변경"}})
            elif provider not in confirmed_access and not any(q["field"] == f"access_{provider}" for q in questions):
                questions.append({"field": f"access_{provider}", "question": f"{label} 계정의 구독과 이미지/영상 이용 가능 여부를 확인해 주세요.",
                                  "options": {"yes": "사용 가능", "no": "사용 불가"}})
    else:
        missing = [field for field in active_fields if field not in selected]
        if missing:
            raise ValueError("finish requires the actual generation choices: " + ", ".join(missing))
        if CURATION not in selected:
            questions.append(_question(CURATION))
        elif not stored:
            questions.append({"field": "save_defaults", "question": "이번 선택을 다음 작업에도 기본으로 사용할까요?",
                              "options": {"yes": "기본 설정으로 저장", "no": "이번에만 사용"}})
    pipeline = None
    if not any(field not in selected for field in active_fields):
        motion = MOTION_METHODS.get(selected.get(MOTION_METHOD, ""))
        pipeline = {"base_image": str(base_image) if base_image else None,
                    IMAGE_PROVIDER: selected.get(IMAGE_PROVIDER) if IMAGE_PROVIDER in active_fields else None,
                    "generation_provider": motion["provider"] if motion else selected.get(IMAGE_PROVIDER),
                    "steps": motion["steps"] if motion else ["gen"],
                    "doc": motion["doc"] if motion else "docs/gen.md"}
    labels = [FIELDS[key]["options"][selected[key]] for key in active_fields if key in selected]
    return {"kind": kind, "stage": stage, "status": "blocked" if blocked else "needs-input" if questions else "ready",
            "notice": " / ".join(labels), "selected": selected, "sources": sources,
            "settings_revision": snapshot["revision"], "settings_path": snapshot["path"],
            CODEX_UNAVAILABLE_SETTING: {"choice": codex_choice, "source": codex_choice_source},
            PROVIDER_ORDER_SETTING: {"providers": list(order.providers), "source": order.chosen_by},
            "access": access, "blocked": blocked, "questions": questions, "pipeline": pipeline,
            CURATION: selected.get(CURATION, "ask") if stage == "finish" else "after-result",
            "save_candidate": selected if stage == "finish" and CURATION in selected else None}


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--kind", required=True, choices=FLOWS)
    parser.add_argument("--stage", choices=("start", "finish"), default="start")
    parser.add_argument("--base-image", type=Path)
    parser.add_argument("--result", type=Path)
    parser.add_argument("--confirmed-access", action="append", choices=PROVIDERS, default=[])
    parser.add_argument("--confirm-api-billing", action="store_true")
    for key, field in FIELDS.items():
        parser.add_argument("--" + key.replace("_", "-"), choices=field["options"])


def run(**kwargs) -> int:
    choices = {key: kwargs.pop(key) for key in FIELDS if kwargs.get(key) is not None}
    for key in FIELDS:
        kwargs.pop(key, None)
    try:
        result = guide(choices=choices, **kwargs)
    except (ValueError, OSError) as exc:
        raise SystemExit(f"workflow: {exc}") from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "ready" else 2
