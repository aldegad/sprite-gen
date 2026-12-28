# SPDX-License-Identifier: Apache-2.0
"""Which account a codex or grok call runs on (docs/gen.md "Accounts from an account pool").

`CODEX_HOME` or `GROK_HOME` set is the user's choice: used as it is, never moved. Without it, an account pool on PATH
(the Kuma Studio CLI) is asked which account a call runs on, and answers the account and its home; an account the pool
already reads as spent is moved off before it answers. A call the pool's account refused for its usage limit is handed
back to the pool once and runs again where the pool moves it. With no other account with room, the call ends as one
whose usage is used up always did: for codex the question and exit 75. Without a pool, the engine's own default home,
as before.

Nothing runs here: the pool, codex and xAI are stand-ins that answer as each does (the pool's JSON lines are the ones
`kuma engine-account call-home` and `call-refused` print), and every account home is a temporary directory.
"""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from sprite_gen import gen
from sprite_gen.gen import account_pool, base, codex_provider, facing_vision, grok_provider, retry, video, xai
from sprite_gen.gen.base import GenRequest, verify_png

POOL = "/opt/account-pool/bin/kuma"
SAID = "You've hit your usage limit. Try again later."
SPENT = {"source": "usage", "window": "sevenDay", "model": None, "resetsAt": "2026-12-10T07:28:24.000Z",
         "observedAt": "2026-12-05T08:56:10.359Z"}


def _png_base64() -> str:
    buffer = io.BytesIO()
    Image.new("RGBA", (4, 4), (255, 0, 255, 255)).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


class Fleet:
    """The pool and codex as a call meets them: `homes` names each account's home ("default" is codex's own,
    `~/.codex`); `spent` the accounts whose codex refuses for its usage limit; `call_home` and `call_refused` the
    pool's answers. `calls` keeps what ran, in order: ("pool", argv after the binary) and ("exec", account)."""

    def __init__(self, tmp_path: Path) -> None:
        self.user_home = tmp_path / "user"
        self.homes = {"default": self.user_home / ".codex", "account-b": tmp_path / "accounts" / "account-b",
                      "account-c": tmp_path / "accounts" / "account-c"}
        for home in self.homes.values():
            home.mkdir(parents=True)
        self.spent: set[str] = set()
        self.call_home: dict | None = self.answer_home("default")
        self.call_refused: dict | None = {"engine": "codex", "moved": False, "reason": "no-room"}
        self.pool_exit = 0
        self.calls: list[tuple[str, object]] = []
        self._sessions = 0

    def answer_home(self, account: str, **more) -> dict:
        return {"engine": "codex", "account": account, "home": self.home_value(account), "moved": False,
                "spent": None, **more}

    def home_value(self, account: str) -> str | None:
        return None if account == "default" else str(self.homes[account])

    def account_of(self, env: dict[str, str]) -> str:
        home = env.get("CODEX_HOME")
        if home is None:
            return "default"
        return next(name for name, path in self.homes.items() if str(path.resolve()) == str(Path(home).resolve()))

    def run(self, cmd, **kwargs):
        if cmd[0] == POOL:
            self.calls.append(("pool", list(cmd[1:])))
            answer = self.call_home if cmd[2] == "call-home" else self.call_refused
            return SimpleNamespace(returncode=self.pool_exit, stdout=json.dumps(answer) + "\n" if answer else "",
                                   stderr="kuma engine-account: STUDIO did not answer: fetch failed\n"
                                   if self.pool_exit else "")
        if list(cmd[1:3]) == ["login", "status"]:
            return SimpleNamespace(returncode=0, stdout="Logged in using ChatGPT", stderr="")
        assert cmd[1] == "exec", cmd
        account = self.account_of(kwargs["env"])
        self.calls.append(("exec", account))
        if account in self.spent:
            said = json.dumps(SAID)
            stdout = "\n".join(['{"type":"thread.started","thread_id":"t-spent"}',
                                f'{{"type":"error","message":{said}}}',
                                f'{{"type":"turn.failed","error":{{"message":{said}}}}}'])
            return SimpleNamespace(returncode=1, stdout=stdout, stderr="")
        self._sessions += 1
        session = f"018f0000-0000-7000-8000-{self._sessions:012d}"
        rollout = self.homes[account] / "sessions" / "2026" / "12" / "05" / f"rollout-2026-12-05T09-00-00-{session}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text(json.dumps({"payload": {"type": "image_generation_end", "status": "completed",
                                                   "result": _png_base64()}}) + "\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"type": "thread.started", "thread_id": session}) + "\n",
                               stderr="")

    def pool_calls(self) -> list[list[str]]:
        return [argv for kind, argv in self.calls if kind == "pool"]

    def execs(self) -> list[str]:
        return [account for kind, account in self.calls if kind == "exec"]


@pytest.fixture
def fleet(tmp_path, monkeypatch) -> Fleet:
    """An account pool on PATH and asked (the suite turns it off everywhere else), no CODEX_HOME, and codex."""
    fleet = Fleet(tmp_path)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv(account_pool.POOL_ENV, "on")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fleet.user_home))
    monkeypatch.setattr(account_pool, "_pool_binary", lambda: POOL)
    monkeypatch.setattr(codex_provider.subprocess, "run", fleet.run)
    return fleet


def _generate(tmp_path: Path):
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    raw = workdir / "raw.png"
    run = codex_provider.CodexProvider().generate(GenRequest(prompt="a mushroom", raw=raw), workdir)
    assert verify_png(raw) > 0
    return run


# --- the account a call runs on ---------------------------------------------------------------------------------


def test_the_pools_account_and_home_are_where_the_call_runs(tmp_path, fleet):
    fleet.call_home = fleet.answer_home("account-b")
    run = _generate(tmp_path)
    assert fleet.execs() == ["account-b"]
    assert fleet.pool_calls() == [["engine-account", "call-home", "codex", "--json"]]
    assert run.extra["account"] == "account-b" and "account_moves" not in run.extra


def test_a_spent_default_account_the_pool_moved_off_runs_the_call_on_the_account_with_room(tmp_path, fleet, capsys):
    fleet.spent = {"default"}
    fleet.call_home = fleet.answer_home("account-c", moved=True, **{"from": "default"},
                                        spent={"account": "default", **SPENT})
    run = _generate(tmp_path)
    # No call is spent on the refusal the pool already knew of: the one exec runs where the pool moved it.
    assert fleet.execs() == ["account-c"]
    assert fleet.pool_calls() == [["engine-account", "call-home", "codex", "--json"]]
    assert run.extra["account"] == "account-c"
    assert run.extra["account_moves"] == [{"from": "default", "to": "account-c", "cause": "spent",
                                           "window": "sevenDay", "resets_at": SPENT["resetsAt"]}]
    err = capsys.readouterr().err
    assert "account default is spent" in err and "account account-c" in err
    assert str(fleet.homes["account-c"]) not in err  # the line names accounts, never their homes


def test_a_call_refused_for_its_usage_limit_moves_once_and_runs_again_where_the_pool_moved_it(tmp_path, fleet,
                                                                                               capsys):
    fleet.spent = {"default"}
    fleet.call_refused = {"engine": "codex", "moved": True, "account": "account-b",
                          "home": fleet.home_value("account-b"), "from": "default"}
    run = _generate(tmp_path)
    assert fleet.execs() == ["default", "account-b"]
    refused = fleet.pool_calls()[1]
    assert refused[:6] == ["engine-account", "call-refused", "codex", "--account", "default", "--started-at"]
    assert refused[6].isdigit() and refused[7:] == ["--json"]
    assert run.extra["account"] == "account-b"
    assert run.extra["account_moves"] == [{"from": "default", "to": "account-b", "cause": "usage-limit"}]
    assert "account default hit its usage limit" in capsys.readouterr().err


def test_a_second_refusal_is_not_moved_again(tmp_path, fleet):
    fleet.spent = {"default", "account-b"}
    fleet.call_refused = {"engine": "codex", "moved": True, "account": "account-b",
                          "home": fleet.home_value("account-b"), "from": "default"}
    with pytest.raises(codex_provider.CodexUsageLimit):
        _generate(tmp_path)
    assert fleet.execs() == ["default", "account-b"]
    assert [argv[1] for argv in fleet.pool_calls()] == ["call-home", "call-refused"]


# --- every account spent: the question, exit 75 ------------------------------------------------------------------


def test_no_other_account_with_room_ends_a_named_codex_with_the_question(tmp_path, fleet, capsys):
    fleet.spent = {"default"}
    with pytest.raises(base.CodexUnavailableAsk) as asked:
        gen.run(provider="codex", prompt="a red apple", out=tmp_path / "out.png")
    assert asked.value.code == base.CODEX_UNAVAILABLE_EXIT == 75
    assert asked.value.question["cause"] == "usage-limit" and asked.value.question["reason"] == SAID
    assert fleet.execs() == ["default"]
    err = capsys.readouterr().err
    assert "no other account with room" in err and "no-room" in err
    assert not (tmp_path / "out.png").exists()


def test_no_other_account_with_room_asks_a_call_that_named_no_provider_too(tmp_path, fleet):
    fleet.spent = {"default"}
    with pytest.raises(base.CodexUnavailableAsk) as asked:
        gen.run(prompt="a red apple", out=tmp_path / "out.png")
    assert asked.value.code == 75 and fleet.execs() == ["default"]


# --- what is never moved, and no pool -----------------------------------------------------------------------------


def test_a_codex_home_the_user_named_is_used_as_it_is_and_never_moved(tmp_path, fleet, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(fleet.homes["account-c"]))
    fleet.spent = {"account-c"}
    with pytest.raises(base.CodexUnavailableAsk):
        gen.run(provider="codex", prompt="a red apple", out=tmp_path / "out.png")
    assert fleet.execs() == ["account-c"] and fleet.pool_calls() == []


def test_without_a_pool_on_path_the_call_runs_on_codexs_own_home_as_before(tmp_path, fleet, monkeypatch):
    monkeypatch.setattr(account_pool, "_pool_binary", lambda: None)
    run = _generate(tmp_path)
    assert fleet.execs() == ["default"] and fleet.pool_calls() == []
    assert "account" not in run.extra and "account_moves" not in run.extra
    fleet.spent = {"default"}
    with pytest.raises(codex_provider.CodexUsageLimit):
        _generate(tmp_path)
    assert fleet.pool_calls() == []


def test_the_pool_turned_off_is_not_asked_and_an_unknown_value_is_refused(tmp_path, fleet, monkeypatch):
    monkeypatch.setenv(account_pool.POOL_ENV, "off")
    _generate(tmp_path)
    assert fleet.execs() == ["default"] and fleet.pool_calls() == []
    monkeypatch.setenv(account_pool.POOL_ENV, "maybe")
    with pytest.raises(SystemExit, match=account_pool.POOL_ENV):
        _generate(tmp_path)


def test_a_pool_that_does_not_answer_is_said_and_the_call_runs_on_codexs_own_home_unmoved(tmp_path, fleet, capsys):
    fleet.pool_exit = 1
    fleet.call_home = None
    run = _generate(tmp_path)
    assert fleet.execs() == ["default"] and "account" not in run.extra
    err = capsys.readouterr().err
    assert "the account pool did not answer" in err and "exit 1" in err
    fleet.spent = {"default"}
    with pytest.raises(codex_provider.CodexUsageLimit):
        _generate(tmp_path)
    assert [argv[1] for argv in fleet.pool_calls()] == ["call-home", "call-home"]  # a refusal is not handed back


@pytest.mark.parametrize("answer", [{"engine": "codex", "account": "account-b", "home": "relative/home", "moved": False},
                                    {"engine": "grok", "account": "default", "home": None, "moved": False},
                                    {"engine": "codex", "home": None, "moved": False}, ["not", "an", "object"]],
                         ids=["relative-home", "other-engine", "no-account", "not-an-object"])
def test_an_answer_that_is_not_the_pools_is_not_taken(tmp_path, fleet, answer, capsys):
    fleet.call_home = answer
    _generate(tmp_path)
    assert fleet.execs() == ["default"]
    assert "the account pool did not answer" in capsys.readouterr().err


def test_the_facing_check_reads_on_the_account_the_pool_answers(tmp_path, fleet, monkeypatch):
    from sprite_gen.gen import facing_vision

    fleet.call_home = fleet.answer_home("account-b")
    seen: dict = {}

    def inspect_run(cmd, **kwargs):
        if cmd[0] == POOL or list(cmd[1:3]) == ["login", "status"]:
            return fleet.run(cmd, **kwargs)
        seen["env"] = kwargs["env"]
        Path(cmd[cmd.index("-o") + 1]).write_text("left", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(codex_provider.subprocess, "run", inspect_run)
    image = tmp_path / "still.png"
    Image.new("RGB", (4, 4), (0, 0, 0)).save(image)
    answer, _ = facing_vision.codex_inspect(image, tmp_path)
    assert answer == "left"
    assert os.path.realpath(seen["env"]["CODEX_HOME"]) == os.path.realpath(fleet.homes["account-b"])


# --- grok: the login a call to xAI is sent with -------------------------------------------------------------------

USED_UP = (402, {"code": "personal-team-blocked:spending-limit",
                 "error": "You have run out of credits or need a Grok subscription. Add credits at "
                          "https://grok.com/?_s=usage or upgrade at https://grok.com/supergrok."})
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64


class GrokFleet:
    """The pool and xAI as a grok call meets them: each account's login is `token-<account>` in its home; `spent` names
    the accounts whose requests xAI refuses because their usage is used up. `asked` keeps the pool's calls (argv after
    the binary), `sent` each request to xAI: (method, account)."""

    def __init__(self, tmp_path: Path) -> None:
        self.user_home = tmp_path / "user"
        self.homes = {"default": self.user_home / ".grok", "account-b": tmp_path / "accounts" / "account-b"}
        for account, home in self.homes.items():
            home.mkdir(parents=True)
            self.sign_in(account)
        self.spent: set[str] = set()
        self.call_home: dict = self.answer("default")
        self.call_refused: dict = {"engine": "grok", "moved": True, **self.where("account-b"), "from": "default"}
        self.poll: tuple[int, dict] = (200, {"status": "done", "video": {"url": "https://vidgen.x.ai/v/1.mp4"}})
        self.pool_exit = 0
        self.asked: list[list[str]] = []
        self.sent: list[tuple[str, str]] = []

    def sign_in(self, account: str, expires_at: str = "2999-01-01T00:00:00Z") -> None:
        entry = {"key": f"token-{account}", "expires_at": expires_at}
        (self.homes[account] / "auth.json").write_text(json.dumps({"https://auth.x.ai::client": entry}),
                                                       encoding="utf-8")

    def where(self, account: str) -> dict:
        return {"account": account, "home": None if account == "default" else str(self.homes[account])}

    def answer(self, account: str, **more) -> dict:
        return {"engine": "grok", **self.where(account), "moved": False, "spent": None, **more}

    def run(self, cmd, **_):
        assert cmd[0] == POOL, f"no grok process is ever started: {cmd}"
        self.asked.append(list(cmd[1:]))
        answer = self.call_home if cmd[2] == "call-home" else self.call_refused
        return SimpleNamespace(returncode=self.pool_exit, stdout="" if self.pool_exit else json.dumps(answer),
                               stderr="kuma engine-account call-home codex [--json]\n" if self.pool_exit else "")

    def http(self, method, url, token, body, **_):
        account = token.removeprefix("token-")
        self.sent.append((method, account))
        if account in self.spent:
            return USED_UP
        if method == "GET":
            return self.poll
        if url.endswith("/responses"):
            return 200, {"model": "grok", "output": [{"type": "message", "content": [
                {"type": "output_text", "text": "right"}]}]}
        return 200, {"request_id": "req-1"} if "/videos/" in url else {"data": [{"b64_json": _png_base64()}]}


@pytest.fixture
def grok(tmp_path, monkeypatch) -> GrokFleet:
    """An account pool on PATH and asked, neither GROK_HOME nor a key, and xAI."""
    fleet = GrokFleet(tmp_path)
    for name in ("GROK_HOME", "XAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(account_pool.POOL_ENV, "on")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fleet.user_home))
    monkeypatch.setattr(account_pool, "_pool_binary", lambda: POOL)
    monkeypatch.setattr(account_pool.subprocess, "run", fleet.run)
    monkeypatch.setattr(xai, "http_json", fleet.http)
    monkeypatch.setattr(video, "http_json", fleet.http)
    monkeypatch.setattr(video, "http_download", lambda url, token, **_: MP4)
    monkeypatch.setattr(retry, "_sleep", lambda _: pytest.fail("a used-up login is never asked again after a wait"))
    return fleet


def _picture(tmp_path: Path):
    return grok_provider.GrokProvider().generate(GenRequest(prompt="a mushroom", raw=tmp_path / "raw.png"), tmp_path)


def _clip(tmp_path: Path, **more):
    still = tmp_path / "still.png"
    Image.new("RGB", (8, 8), (255, 120, 0)).save(still)
    return video.generate_video(video.VideoRequest(image=still, prompt="sway", out=tmp_path / "clip.mp4"), **more)


def test_a_grok_call_is_sent_with_the_login_of_the_account_the_pool_names(tmp_path, grok):
    grok.call_home = grok.answer("account-b", moved=True, **{"from": "default"}, spent={"account": "default", **SPENT})
    run = _picture(tmp_path)
    assert grok.asked == [["engine-account", "call-home", "grok", "--json"]]
    assert grok.sent == [("POST", "account-b")]
    assert run.extra["auth_source"] == "grok-login" and run.extra["account"] == "account-b"
    assert run.extra["account_moves"] == [{"from": "default", "to": "account-b", "cause": "spent",
                                           "window": "sevenDay", "resets_at": SPENT["resetsAt"]}]


def test_a_clip_refused_for_used_up_usage_is_asked_for_and_fetched_on_the_account_the_pool_moved_it_to(tmp_path, grok,
                                                                                                        capsys):
    grok.spent = {"default"}
    result = _clip(tmp_path)
    assert grok.sent == [("POST", "default"), ("POST", "account-b"), ("GET", "account-b")]
    refused = grok.asked[1]
    assert refused[:6] == ["engine-account", "call-refused", "grok", "--account", "default", "--started-at"]
    assert refused[6].isdigit() and refused[7:] == ["--json"]
    assert result.to_dict()["extra"] == {"account": "account-b", "account_moves": [
        {"from": "default", "to": "account-b", "cause": "usage-limit"}]}
    err = capsys.readouterr().err
    assert "[gen] grok: account default hit its usage limit; the account pool runs the call again on account account-b" in err
    assert "token-" not in err


def test_a_vision_check_moves_as_a_picture_does(tmp_path, grok):
    grok.spent = {"default"}
    still = tmp_path / "still.png"
    Image.new("RGB", (8, 8), (255, 120, 0)).save(still)
    text, metadata = facing_vision.grok_inspect(still)
    assert text == "right" and metadata["account"] == "account-b"
    assert grok.sent == [("POST", "default"), ("POST", "account-b")]


def test_with_no_other_account_with_room_a_picture_ends_as_used_up_and_a_provider_order_goes_on(tmp_path, grok):
    grok.spent, grok.call_refused = {"default"}, {"engine": "grok", "moved": False, "reason": "no-room"}
    with pytest.raises(base.ProviderCannotRun) as refused:
        _picture(tmp_path)
    assert refused.value.cause == base.CAUSE_USAGE and "(HTTP 402)" in str(refused.value)
    assert grok.sent == [("POST", "default")] and len(grok.asked) == 2


def test_a_second_grok_refusal_is_not_moved_again(tmp_path, grok):
    grok.spent = {"default", "account-b"}
    with pytest.raises(SystemExit, match=r"\(HTTP 402\) code=personal-team-blocked:spending-limit"):
        _clip(tmp_path)
    assert grok.sent == [("POST", "default"), ("POST", "account-b")]
    assert [argv[1] for argv in grok.asked] == ["call-home", "call-refused"]


def test_a_clip_left_unfinished_names_the_home_of_the_account_it_is_on(tmp_path, grok):
    grok.spent, grok.poll = {"default"}, (200, {"status": "pending"})
    with pytest.raises(video.GenerationUnfinished) as left:
        _clip(tmp_path, poll_timeout=0.01, sleep=lambda _: None)
    assert f"`GROK_HOME={grok.homes['account-b']} sprite-gen video-resume --request-id req-1 " in str(left.value)


def test_a_grok_home_the_user_named_is_used_as_it_is_and_never_moved(tmp_path, grok, monkeypatch):
    monkeypatch.setenv("GROK_HOME", str(grok.homes["account-b"]))
    grok.spent = {"account-b"}
    with pytest.raises(base.ProviderCannotRun):
        _picture(tmp_path)
    assert grok.sent == [("POST", "account-b")] and grok.asked == []


def test_a_pool_that_does_not_answer_for_grok_leaves_groks_own_home(tmp_path, grok, capsys):
    grok.pool_exit = 2  # a Kuma Studio that answers for codex alone says its usage
    run = _picture(tmp_path)
    assert grok.sent == [("POST", "default")] and "account" not in run.extra
    assert "the account pool did not answer (exit 2" in capsys.readouterr().err


def test_an_account_of_the_pool_with_no_login_is_never_a_reason_to_bill_the_key(tmp_path, grok, monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "console-key")
    grok.call_home = grok.answer("account-b")
    (grok.homes["account-b"] / "auth.json").unlink()
    with pytest.raises(base.ProviderCannotRun, match="account account-b, which has no grok login") as refused:
        _picture(tmp_path)
    assert f"`GROK_HOME={grok.homes['account-b']} grok login`" in str(refused.value) and grok.sent == []
    # Grok's own home with no login is a machine that never signed in: the key, as before.
    grok.call_home = grok.answer("default")
    (grok.homes["default"] / "auth.json").unlink()
    assert xai.resolve_credential().source == xai.AUTH_SOURCE_API_KEY


def test_an_expired_login_of_the_pools_account_is_refreshed_in_its_own_home(tmp_path, grok):
    grok.call_home = grok.answer("account-b")
    grok.sign_in("account-b", "2001-01-01T00:00:00Z")
    with pytest.raises(base.ProviderCannotRun, match="expired") as refused:
        _picture(tmp_path)
    assert f"`GROK_HOME={grok.homes['account-b']} {xai.GROK_REFRESH_COMMAND}`" in str(refused.value)
