# SPDX-License-Identifier: Apache-2.0
"""`gen --provider gemini`: Nano Banana 3 on the Gemini API's `POST /v1beta/interactions`, with the request and the
answers as its documentation writes them (aistudio.google.com/docs/image-generation, /docs/api-errors, read 2026-12-21).
The transport is fake: nothing leaves and nothing is billed."""
from __future__ import annotations

import base64
import io
import json
import urllib.error

import pytest
from PIL import Image

from http_answer import Answer
from sprite_gen import gen
from sprite_gen.gen import base, gemini_provider, refusal, retry, xai

KEY = "synthetic-gemini-key"


def _png(colour=(30, 90, 200), size=(8, 8), mode="RGB") -> str:
    data = io.BytesIO()
    Image.new(mode, size, colour).save(data, format="PNG")
    return base64.b64encode(data.getvalue()).decode()


def _answer(*pictures: str, status: str = "completed") -> dict:
    """An interaction as the API answers it: a thought's interim picture, then the model's output."""
    return {"id": "v1_x", "status": status, "usage": {"total_output_tokens": 1120},
            "steps": [{"type": "thought", "summary": [{"type": "image", "data": _png((1, 2, 3))}]},
                      {"type": "model_output", "content": [{"type": "text", "text": "Here it is."},
                                                           *({"type": "image", "data": data} for data in pictures)]}]}


@pytest.fixture
def api(monkeypatch):
    """GEMINI_API_KEY set and the endpoint answered offline with `replies`, the last one again when they run out."""
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.setattr(retry, "_sleep", lambda seconds: None)
    state = {"replies": [(200, _answer(_png()))], "requests": []}

    def answer(request, *, timeout):
        state["requests"].append(request)
        status, body = state["replies"][min(len(state["requests"]), len(state["replies"])) - 1]
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "error", {}, Answer(body, status=status))
        return Answer(body)

    monkeypatch.setattr(xai.urllib.request, "urlopen", answer)
    return state


def _refs(tmp_path, *sizes) -> list:
    paths = []
    for index, size in enumerate(sizes):
        paths.append(tmp_path / f"ref-{index}.png")
        Image.new("RGB", size, (40 * index, 80, 120)).save(paths[-1])
    return paths


def _mask(tmp_path, size, box=(0, 0, 100, 100)):
    image = Image.new("L", size, 0)
    image.paste(255, box)
    image.save(tmp_path / "mask.png")
    return tmp_path / "mask.png"


def _sent(api) -> dict:
    return json.loads(api["requests"][-1].data)


def _run(tmp_path, **kwargs) -> dict:
    report = tmp_path / "out.json"
    assert gen.run(provider="gemini", prompt="a red apple", out=tmp_path / "out.png", report=report, **kwargs) == 0
    return json.loads(report.read_text(encoding="utf-8"))


def test_a_picture_is_one_documented_request_and_its_charge_is_said_first(tmp_path, api, capsys):
    report = _run(tmp_path, aspect_ratio="16:9", resolution="2k")
    request, = api["requests"]
    assert request.full_url == "https://generativelanguage.googleapis.com/v1beta/interactions"
    headers = {name.lower(): value for name, value in request.header_items()}
    assert headers["x-goog-api-key"] == KEY and headers["api-revision"] == "2026-05-20" and "authorization" not in headers
    assert _sent(api) == {
        "model": "gemini-nano-banana-3", "input": [{"type": "text", "text": "a red apple"}], "store": False,
        "response_format": {"type": "image", "mime_type": "image/png", "background": "opaque", "aspect_ratio": "16:9",
                            "image_size": "2K"}}
    assert Image.open(tmp_path / "out.png").getpixel((0, 0)) == (30, 90, 200)  # not the picture of its thinking
    assert report["provider"] == "gemini" and report["model"] == "gemini-nano-banana-3"
    assert report["extra"]["auth_source"] == "GEMINI_API_KEY" and report["extra"]["usage"] == {"total_output_tokens": 1120}
    err = capsys.readouterr().err
    assert len([line for line in err.splitlines() if base.API_CHARGE_WORDS in line and "GEMINI_API_KEY" in line]) == 1
    assert KEY not in err + json.dumps(report)


def test_with_nothing_asked_the_shape_and_size_are_left_to_the_api(tmp_path, api):
    _run(tmp_path)
    assert set(_sent(api)["response_format"]) == {"type", "mime_type", "background"}


def test_references_go_in_order_and_the_mask_after_them_tagged_as_documented(tmp_path, api):
    refs = _refs(tmp_path, (600, 600), (64, 32))
    report = _run(tmp_path, ref=refs, mask=_mask(tmp_path, (600, 600)))
    first, second, mask, text = _sent(api)["input"]
    assert [part["type"] for part in (first, second, mask, text)] == ["image", "image", "image", "text"]
    assert first["annotations"] == [{"type": "image_metadata", "reference_type": "base_image"}]
    assert mask["annotations"] == [{"type": "image_metadata", "reference_type": "mask"}] and "annotations" not in second
    assert base64.b64decode(first["data"]) == refs[0].read_bytes()
    assert base64.b64decode(second["data"]) == refs[1].read_bytes()
    sent = Image.open(io.BytesIO(base64.b64decode(mask["data"])))
    assert mask["mime_type"] == "image/png" and sent.format == "PNG" and sent.size == (600, 600)
    assert sent.convert("L").getpixel((50, 50)) == 255 and sent.convert("L").getpixel((300, 300)) == 0  # white changes
    assert report["extra"]["mask"]["editable_pct"] == pytest.approx(2.78, abs=0.01)
    _run(tmp_path, ref=refs)
    assert all("annotations" not in part for part in _sent(api)["input"])


@pytest.mark.parametrize("size", [(600, 511), (5000, 600)], ids=["under-512", "over-8-to-1"])
def test_a_mask_on_a_picture_the_api_does_not_take_is_refused_before_the_call(tmp_path, api, size):
    ref, = _refs(tmp_path, size)
    with pytest.raises(SystemExit, match="at least 512 px"):
        _run(tmp_path, ref=[ref], mask=_mask(tmp_path, size))
    assert api["requests"] == []


def test_transparent_asks_for_real_alpha_and_publishes_it(tmp_path, api):
    picture = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    picture.paste((200, 40, 40, 255), (8, 8, 24, 24))
    data = io.BytesIO()
    picture.save(data, format="PNG")
    api["replies"] = [(200, _answer(base64.b64encode(data.getvalue()).decode()))]
    report = _run(tmp_path, transparent=True)
    assert _sent(api)["response_format"]["background"] == "transparent" and report["alpha"]["strategy"] == "native"
    assert Image.open(tmp_path / "out.png").getpixel((0, 0))[3] == 0


@pytest.mark.parametrize("flags, why", [
    ({"quality": "high"}, "no --quality"), ({"resolution": "1.5k"}, "unsupported resolution"),
    ({"aspect_ratio": "2:1"}, "unsupported aspect ratio"), ({"model": "gemini-3-pro-image"}, "gemini-nano-banana-3"),
    ({"size": "1024x1024"}, "--size")])
def test_what_it_cannot_send_is_refused_before_the_call(tmp_path, api, flags, why):
    with pytest.raises(SystemExit, match=why):
        _run(tmp_path, **flags)
    assert api["requests"] == []


def test_too_many_references_and_a_facing_check_are_refused_before_the_call(tmp_path, api):
    ref, = _refs(tmp_path, (16, 16))
    with pytest.raises(SystemExit, match="at most 14"):
        _run(tmp_path, ref=[ref] * 15)
    with pytest.raises(SystemExit, match="vision call"):
        _run(tmp_path, ref=[ref], facing="right")
    assert api["requests"] == []


def _error(code: str) -> dict:
    return {"error": {"code": code, "message": f"refused, key {KEY}"}}


@pytest.mark.parametrize("status, code, sends, kind", [
    (429, "rate_limit_exceeded", 3, SystemExit), (429, "quota_exceeded", 1, base.ProviderCannotRun),
    (402, "payment_required", 1, base.ProviderCannotRun), (503, "service_unavailable", 1, SystemExit),
    (400, "invalid_request", 1, SystemExit), (401, "authentication", 1, SystemExit)])
def test_each_refusal_is_sent_again_or_not_as_documented_and_never_shows_the_key(tmp_path, api, capsys, status, code,
                                                                                  sends, kind):
    api["replies"] = [(status, _error(code))]
    with pytest.raises(SystemExit) as refused:
        _run(tmp_path)
    assert type(refused.value) is kind and len(api["requests"]) == sends
    assert f"(HTTP {status}) code={code}" in str(refused.value)
    assert KEY not in str(refused.value) + capsys.readouterr().err
    assert not (tmp_path / "out.png").exists()


def test_a_policy_block_is_said_as_one_and_an_answer_with_no_picture_publishes_nothing(tmp_path, api):
    api["replies"] = [(400, _error("image_safety"))]
    with pytest.raises(SystemExit, match=refusal.CONTENT_POLICY):
        _run(tmp_path)
    for reply in (_answer(), _answer(_png(), status="failed"), {}, _answer("not base64!")):
        api["replies"] = [(200, reply)]
        with pytest.raises(SystemExit, match="nothing published"):
            _run(tmp_path)
    assert not (tmp_path / "out.png").exists()


def test_no_key_is_a_provider_that_cannot_run_and_the_base_address_can_be_moved(tmp_path, api, monkeypatch):
    monkeypatch.setenv("SPRITE_GEN_GEMINI_BASE_URL", "http://127.0.0.1:9/v1beta/")
    _run(tmp_path)
    assert api["requests"][-1].full_url == "http://127.0.0.1:9/v1beta/interactions"
    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(base.ProviderCannotRun, match="GEMINI_API_KEY is not set"):
        _run(tmp_path)


def test_it_runs_unnamed_only_where_the_user_put_it(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.setattr(gen, "_codex_available", lambda: (False, "not signed in"))
    with pytest.raises(base.CodexUnavailableAsk) as asked:
        gen.resolve_default_provider()
    assert "gemini" not in asked.value.question["choices"]
    monkeypatch.setenv(gen.PROVIDER_ORDER_ENV, "codex,gemini")
    assert gen.resolve_default_provider()[0] == "gemini"
    assert gemini_provider.GeminiProvider.name in gen.PROVIDERS
