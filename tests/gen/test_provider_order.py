# SPDX-License-Identifier: Apache-2.0
"""A call that names no provider runs on the first provider of the saved order (`sprite-gen defaults save
--provider-order`, SPRITE_GEN_PROVIDER_ORDER) that can run here: one that is not signed in, or whose usage is used up,
hands the call to the next, and after the last the call asks (exit 75). Any other failure ends the call where it is. A
named `--provider` reads no order, and with no order saved a call runs on codex and asks, as before
(test_codex_unavailable.py).

Nothing is generated or billed here: the providers are painters that can or cannot run, the transports are fake."""
from __future__ import annotations

import json
import subprocess
import urllib.error
from types import SimpleNamespace

import pytest
from PIL import Image

from http_answer import Answer
from sprite_gen import gen
from sprite_gen.cli import main
from sprite_gen.gen import antigravity, base, codex_provider, higgsfield, openai_provider, xai
from sprite_gen.workflow import guide, preferences

NOT_SIGNED_IN = "codex not logged in (codex login status exit 1)"


def _save(**general: str) -> dict:
    return preferences.save_settings(None, {}, general=general, expected_revision=preferences.read_settings()["revision"])


@pytest.fixture
def providers(monkeypatch):
    """Every provider a painter that runs, until `down[name]` is the exception it ends on: the calls in order in
    `made`. codex is signed in until `login` says why not."""
    state = SimpleNamespace(made=[], down={}, login="")

    class Painter:
        transparency = base.TRANSPARENCY_CHROMA

        def __init__(self, name):
            self.name = name

        def generate(self, request, workdir):
            if self.name in state.down:
                raise state.down[self.name]
            Image.new("RGB", (8, 8), (200, 40, 40)).save(request.raw)
            return base.ProviderRun(provider=self.name, elapsed_seconds=0.1, model=request.model)

    def make(name, *, keep_session):
        state.made.append(name)
        return Painter(name)

    monkeypatch.setattr(gen, "_make_provider", make)
    monkeypatch.setattr(gen, "_codex_available", lambda: (not state.login, state.login))
    return state


def _spent(said: str = "used up") -> base.ProviderCannotRun:
    return base.ProviderCannotRun(f"refused: {said}", cause=base.CAUSE_USAGE, said=said)


def _signed_out(said: str) -> base.ProviderCannotRun:
    return base.ProviderCannotRun(f"refused: {said}", cause=base.CAUSE_LOGIN, said=said)


def _run(tmp_path, **kwargs) -> dict:
    report = tmp_path / "out.json"
    assert gen.run(prompt="a red apple", out=tmp_path / "out.png", report=report, **kwargs) == 0
    return json.loads(report.read_text(encoding="utf-8"))


def test_the_first_of_the_saved_order_runs_and_nothing_is_switched(tmp_path, providers, capsys):
    _save(provider_order="antigravity,codex")
    report = _run(tmp_path)
    assert providers.made == ["antigravity"] and report["provider"] == "antigravity"
    assert report["provider_resolved_from"] == "saved-provider-order" and "provider_fallback" not in report
    assert base.PROVIDER_SWITCH_WORDS not in capsys.readouterr().err


def test_each_provider_that_cannot_run_hands_the_call_to_the_next_and_says_so(tmp_path, providers, capsys):
    _save(provider_order="codex,antigravity,grok")
    providers.login = NOT_SIGNED_IN
    providers.down["antigravity"] = _spent("quota reached")
    report = _run(tmp_path)
    assert providers.made == ["antigravity", "grok"] and report["provider"] == "grok"
    assert report["provider_resolved_from"] == "fallback-from-codex"
    assert report["provider_fallback"] == {
        "from": "codex", "to": "grok", "cause": "login", "reason": NOT_SIGNED_IN,
        "default_source": "saved-provider-order", "chosen_by": "saved",
        "tried": [{"provider": "codex", "cause": "login", "reason": NOT_SIGNED_IN},
                  {"provider": "antigravity", "cause": "usage-limit", "reason": "quota reached"}]}
    switches = [line for line in capsys.readouterr().err.splitlines() if base.PROVIDER_SWITCH_WORDS in line]
    assert len(switches) == 2
    assert "'codex'" in switches[0] and "'antigravity'" in switches[0] and NOT_SIGNED_IN in switches[0]
    assert "'antigravity'" in switches[1] and "'grok'" in switches[1] and "quota reached" in switches[1]
    assert all("--provider-order" in line and "saved" in line for line in switches)


def test_after_the_last_of_the_order_the_call_asks_and_offers_only_what_was_not_tried(tmp_path, providers, capsys):
    _save(provider_order="codex,antigravity")
    providers.login = NOT_SIGNED_IN
    providers.down["antigravity"] = _signed_out("agy is not signed in")
    with pytest.raises(base.CodexUnavailableAsk) as asked:
        gen.run(prompt="a red apple", out=tmp_path / "out.png")
    assert asked.value.code == base.CODEX_UNAVAILABLE_EXIT
    question = base.asked_codex_unavailable(capsys.readouterr().err)
    assert question["cause"] == "login" and question["tried"] == ["codex", "antigravity"]
    assert NOT_SIGNED_IN in question["reason"] and "agy is not signed in" in question["reason"]
    assert question["choices"] == {"openai": "--provider openai", "grok": "--provider grok", "stop": None}
    assert not (tmp_path / "out.png").exists()
    # a batch verb asks it again with its own flag, and loses none of it
    again = base.asked_again(question, flag="--still-provider")
    assert again["tried"] == question["tried"] and again["choices"]["grok"] == "--still-provider grok"
    assert "no provider of the order" in base.asked_why(question)


def test_a_saved_answer_for_codex_is_read_as_codex_then_that_provider_then_the_question(tmp_path, providers):
    _save(codex_unavailable="antigravity")
    assert gen.provider_order().providers == ("codex", "antigravity")
    providers.down.update(codex=codex_provider.CodexUsageLimit("refused", "used up"), antigravity=_spent())
    with pytest.raises(base.CodexUnavailableAsk) as asked:
        gen.run(prompt="a red apple", out=tmp_path / "out.png")
    assert providers.made == ["codex", "antigravity"] and asked.value.question["tried"] == ["codex", "antigravity"]


@pytest.mark.parametrize("saved", [{}, {"codex_unavailable": "ask"}], ids=["nothing", "ask"])
def test_with_nothing_or_ask_saved_the_order_is_codex_alone_and_the_question_is_the_one_it_was(providers, saved):
    if saved:
        _save(**saved)
    assert gen.provider_order().providers == ("codex",)
    providers.login = NOT_SIGNED_IN
    with pytest.raises(base.CodexUnavailableAsk) as asked:
        gen.resolve_default_provider()
    assert asked.value.question == base.codex_unavailable_question("login", NOT_SIGNED_IN)
    assert "tried" not in asked.value.question


def test_a_failure_that_is_not_about_the_login_or_the_usage_ends_the_call(tmp_path, providers):
    _save(provider_order="antigravity,grok")
    providers.down["antigravity"] = SystemExit("the picture was refused")
    with pytest.raises(SystemExit, match="the picture was refused"):
        gen.run(prompt="a red apple", out=tmp_path / "out.png")
    assert providers.made == ["antigravity"]


def test_a_named_provider_reads_no_order(tmp_path, providers):
    _save(provider_order="codex,grok")
    providers.down["antigravity"] = _spent()
    with pytest.raises(base.ProviderCannotRun, match="used up"):
        gen.run(provider="antigravity", prompt="a red apple", out=tmp_path / "out.png")
    assert providers.made == ["antigravity"]


def test_the_environment_wins_over_the_saved_order(tmp_path, providers, monkeypatch):
    _save(provider_order="codex,grok")
    monkeypatch.setenv(gen.PROVIDER_ORDER_ENV, " grok , antigravity ")
    assert gen.provider_order() == gen.ProviderOrder(("grok", "antigravity"), gen.PROVIDER_ORDER_ENV,
                                                     gen.PROVIDER_ORDER_ENV, listed=True)
    monkeypatch.setenv(gen.DEFAULT_PROVIDER_ENV, "grok")
    with pytest.raises(SystemExit, match="unset one of them"):
        gen.provider_order()
    monkeypatch.delenv(gen.PROVIDER_ORDER_ENV)
    providers.down["grok"] = _signed_out("no grok login")
    with pytest.raises(base.ProviderCannotRun, match="no grok login"):  # one named by the variable stands alone
        gen.run(prompt="a red apple", out=tmp_path / "out.png")
    assert providers.made == ["grok"]
    monkeypatch.delenv(gen.DEFAULT_PROVIDER_ENV)
    monkeypatch.setenv(gen.CODEX_UNAVAILABLE_ENV, "antigravity")  # so does the variable for a codex that cannot run
    assert gen.provider_order().providers == ("codex", "antigravity")


@pytest.mark.parametrize("bad, why", [("codex,cloud", "cloud cannot be in a provider order"), ("codex,imagen", "imagen"),
                                      ("codex,codex", "twice"), ("codex,", "not a provider"), ("", "not a provider")])
def test_an_order_takes_each_known_provider_once_and_never_the_cloud(monkeypatch, bad, why):
    with pytest.raises(ValueError, match=why):
        _save(provider_order=bad)
    if bad:
        monkeypatch.setenv(gen.PROVIDER_ORDER_ENV, bad)
        with pytest.raises(SystemExit, match=why):
            gen.provider_order()


def test_the_defaults_command_saves_one_of_the_order_and_the_answer_for_codex(capsys):
    def defaults(*args: str) -> dict:
        assert main(["defaults", *args]) == 0
        return json.loads(capsys.readouterr().out)

    first = defaults("save", "--codex-unavailable", "antigravity", "--expected-revision", "missing")
    second = defaults("save", "--provider-order", "codex, antigravity,grok", "--expected-revision", first["revision"])
    assert second["general"] == {"provider_order": "codex,antigravity,grok"}
    third = defaults("save", "--codex-unavailable", "ask", "--expected-revision", second["revision"])
    assert third["general"] == {"codex_unavailable": "ask"}
    with pytest.raises(ValueError, match="give one"):
        _save(codex_unavailable="ask", provider_order="codex")
    fourth = defaults("save", "--provider-order", "grok", "--expected-revision", third["revision"])
    cleared = defaults("clear", "--setting", "provider_order", "--expected-revision", fourth["revision"])
    assert cleared["general"] == {}


# --- what each provider calls "cannot run here" -----------------------------------------------------------------


def _cause(call) -> str:
    with pytest.raises(base.ProviderCannotRun) as refused:
        call()
    assert refused.value.said
    return refused.value.cause


def test_a_missing_login_or_key_is_cause_login_on_every_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "no-grok"))
    for name in ("XAI_API_KEY", "OPENAI_API_KEY", "HF_API_KEY_ID", "HF_API_KEY_SECRET", "HF_CREDENTIALS"):
        monkeypatch.delenv(name, raising=False)
    calls = [lambda: antigravity.models(who="t"), xai.resolve_credential, openai_provider.resolve_credential,
             lambda: higgsfield.resolve_credential(who="t")]
    assert [_cause(call) for call in calls] == ["login"] * 4
    monkeypatch.setenv("SPRITE_GEN_LOGINS", "off")
    assert [_cause(call) for call in calls] == ["login"] * 4


def test_an_antigravity_that_is_signed_out_or_out_of_quota_cannot_run_but_one_that_failed_can(monkeypatch):
    monkeypatch.setattr(antigravity, "_spawn",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "Please sign in to continue"))
    assert _cause(lambda: antigravity.models(who="t")) == "login"
    assert _cause(lambda: antigravity._refused("t", "x", quota=True, otherwise="failed")) == "usage-limit"
    with pytest.raises(SystemExit) as failed:
        antigravity._refused("t", "the tool broke", quota=False, otherwise="failed")
    assert not isinstance(failed.value, base.ProviderCannotRun)


@pytest.mark.parametrize("code, cannot_run", [("insufficient_quota", True), ("invalid_prompt", False)])
def test_an_openai_key_whose_credit_is_spent_cannot_run(tmp_path, monkeypatch, code, cannot_run):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    status = 429 if cannot_run else 400

    def answer(request, *, timeout):
        raise urllib.error.HTTPError(request.full_url, status, "error", {},
                                     Answer({"error": {"code": code, "message": "no"}}, status=status))

    monkeypatch.setattr(openai_provider.urllib.request, "urlopen", answer)
    with pytest.raises(SystemExit) as refused:
        gen.run(provider="openai", prompt="a red apple", out=tmp_path / "out.png")
    assert isinstance(refused.value, base.ProviderCannotRun) is cannot_run


# --- the guided request -----------------------------------------------------------------------------------------


def _probe(monkeypatch, **logins: str) -> None:
    monkeypatch.setattr(guide, "probe_access", lambda provider: {
        "provider": provider, "login": logins.get(provider, "ready"), "subscription": "unknown", "quota": "unknown",
        "billing": "api-credit" if provider == "openai" else "subscription", "reason": f"{provider} reading"})


def test_the_guide_takes_the_order_as_an_image_provider_and_needs_the_first_that_can_run(monkeypatch):
    _probe(monkeypatch, codex="unavailable")
    saved = _save(provider_order="codex,antigravity,openai")
    preferences.save_settings("image", {"image_provider": "order"}, expected_revision=saved["revision"])
    view = guide.guide("image")
    assert view["blocked"] == [] and [q["field"] for q in view["questions"]] == ["access_antigravity"]
    assert view["provider_order"] == {"providers": ["codex", "antigravity", "openai"], "source": "saved"}
    view = guide.guide("image", confirmed_access=("antigravity",))
    assert view["status"] == "ready" and view["pipeline"]["image_provider"] == "order"
    _probe(monkeypatch, codex="unavailable", antigravity="unavailable", openai="unavailable")
    view = guide.guide("image")
    assert view["status"] == "blocked" and "antigravity reading" in view["blocked"][0]["reason"]


def test_the_question_never_offers_the_order_and_a_saved_order_answers_the_codex_one(monkeypatch):
    _probe(monkeypatch)
    _save(provider_order="codex,grok")
    view = guide.guide("image")
    assert [q["field"] for q in view["questions"]] == ["image_provider"]
    assert "order" not in view["questions"][0]["options"]
    assert view["codex_unavailable"] == {"choice": "grok", "source": "saved"}
