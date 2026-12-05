# SPDX-License-Identifier: Apache-2.0
"""`sprite-gen login` / `logout` / `whoami` (docs/cloud.md): the loopback PKCE sign-in, the token file, the rolling
refresh. Against the stand-in cloud on 127.0.0.1 (tests/cloud_service.py); nothing reaches the network."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import stat
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from cloud_service import cloud, run_cli, sign_in  # noqa: F401  (cloud is a fixture)
from sprite_gen.cloud import login, session


def _visit(url: str) -> None:
    """What a browser does with the address: asks for it and follows the redirect into the CLI's listener."""
    try:
        urllib.request.urlopen(url, timeout=10).read()
    except OSError:
        pass  # the listener may answer a refused sign-in with an error status


@pytest.fixture
def browser(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    opened: list[str] = []

    def open_(url: str) -> bool:
        opened.append(url)
        threading.Thread(target=_visit, args=(url,), daemon=True).start()
        return True

    monkeypatch.setattr(login.webbrowser, "open", open_)
    return opened


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def test_login_trades_a_pkce_s256_code_for_tokens_kept_for_the_owner_alone(cloud, browser, capsys) -> None:
    assert run_cli(["login", "--origin", cloud.origin]) == 0
    printed = capsys.readouterr()

    (authorize,) = cloud.asked("/oauth/cli/authorize")
    query = authorize.query
    assert set(query) == {"code_challenge", "code_challenge_method", "redirect_uri", "state"}
    assert query["code_challenge_method"] == "S256"
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/callback", query["redirect_uri"])  # RFC 8252: the loopback address
    assert browser == [f"{cloud.origin}{authorize.path}"]

    (trade,) = cloud.asked("/api/cli/token")
    assert trade.method == "POST" and "authorization" not in trade.headers
    assert set(trade.body) == {"grant_type", "code", "code_verifier", "redirect_uri"}
    assert trade.body["grant_type"] == "authorization_code" and trade.body["redirect_uri"] == query["redirect_uri"]
    verifier = trade.body["code_verifier"]
    assert re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)  # RFC 7636 4.1
    assert _challenge(verifier) == query["code_challenge"]

    path = session.auth_path()
    assert path == Path(os.environ["SPRITE_GEN_CONFIG_DIR"]) / "cloud-auth.json"
    kept = json.loads(path.read_text(encoding="utf-8"))
    assert kept["origin"] == cloud.origin and kept["user"] == {"id": "user-1", "email": cloud.email}
    assert kept["access_token"] in cloud.access and kept["refresh_token"] in cloud.refresh
    assert abs(kept["expires_at"] - (time.time() + cloud.expires_in)) < 30
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert cloud.email in printed.out and "800" in printed.out
    for secret in (kept["access_token"], kept["refresh_token"], verifier):
        assert secret not in printed.out and secret not in printed.err


def test_login_with_a_coupon_sends_it_to_the_authorize_page_and_says_what_it_added(cloud, browser, capsys) -> None:
    assert run_cli(["login", "--origin", cloud.origin, "--coupon", "COP-8K2M-9X4P"]) == 0
    (authorize,) = cloud.asked("/oauth/cli/authorize")
    assert authorize.query["coupon"] == "COP-8K2M-9X4P" and cloud.coupons == ["COP-8K2M-9X4P"]
    out = capsys.readouterr().out
    assert "COP-8K2M-9X4P" in out and "800 credits added" in out and "credits: 1600" in out


@pytest.mark.parametrize("code, meaning", [("coupon_not_found", "no such coupon"),
                                           ("coupon_expired", "expired"),
                                           ("coupon_exhausted", "another account"),
                                           ("coupon_already_redeemed", "this account redeemed it already"),
                                           ("coupon_rate_limited", "later")])
def test_a_coupon_the_cloud_refuses_is_said_and_the_sign_in_goes_through(cloud, browser, capsys, code, meaning) -> None:
    """A coupon is refused in the token answer's `coupon_result`, not by an HTTP refusal: the sign-in is kept."""
    cloud.coupon_error = code
    assert run_cli(["login", "--origin", cloud.origin, "--coupon", "COP-8K2M-9X4P"]) == 0
    out = capsys.readouterr().out
    assert "COP-8K2M-9X4P" in out and code in out and meaning in out and "credits: 800" in out
    assert session.read()["origin"] == cloud.origin and cloud.coupons == []


class _Reader(io.TextIOBase):
    """A person reading stderr who opens the address it prints, with no browser opened for them."""

    def __init__(self) -> None:
        self.text = ""

    def writable(self) -> bool:
        return True

    def write(self, said: str) -> int:
        self.text += said
        found = re.search(r"https?://\S+/oauth/cli/authorize\S+", said)
        if found:
            threading.Thread(target=_visit, args=(found.group(0),), daemon=True).start()
        return len(said)


def test_no_browser_opens_none_and_the_address_printed_signs_in(cloud, monkeypatch) -> None:
    monkeypatch.setattr(login.webbrowser, "open", lambda _url: pytest.fail("a browser was opened"))
    reader = _Reader()
    monkeypatch.setattr(sys, "stderr", reader)
    assert run_cli(["login", "--origin", cloud.origin, "--no-browser"]) == 0
    assert "/oauth/cli/authorize?" in reader.text and session.read()["origin"] == cloud.origin


def test_an_answer_with_another_state_is_refused_and_no_code_is_traded(cloud, browser, capsys) -> None:
    cloud.answer_state = "not-this-login"
    assert run_cli(["login", "--origin", cloud.origin]) == 1
    assert cloud.asked("/api/cli/token") == [] and session.read() is None
    assert "state" in capsys.readouterr().err


def test_a_sign_in_the_person_refuses_is_said_and_nothing_is_kept(cloud, browser, capsys) -> None:
    cloud.deny = True
    assert run_cli(["login", "--origin", cloud.origin]) == 1
    assert cloud.asked("/api/cli/token") == [] and session.read() is None
    assert "access_denied" in capsys.readouterr().err


def test_a_sign_in_nobody_finishes_ends_when_the_wait_does(cloud, monkeypatch, capsys) -> None:
    monkeypatch.setattr(login, "LOGIN_WAIT_SECONDS", 0.3)
    assert run_cli(["login", "--origin", cloud.origin, "--no-browser"]) == 1
    assert cloud.requests == [] and session.read() is None
    assert "sprite-gen login" in capsys.readouterr().err


@pytest.mark.parametrize("origin", ["http://example.test", "https://example.test/app", "ftp://example.test",
                                    "https://user:pw@example.test", "example.test", "https://example.test?x=1"])
def test_an_origin_tokens_should_not_go_to_is_refused_before_anything_opens(origin, monkeypatch, capsys) -> None:
    """Plain http is this machine's alone: a token is never sent in the clear to another host."""
    monkeypatch.setattr(login.webbrowser, "open", lambda _url: pytest.fail("a browser was opened"))
    assert run_cli(["login", "--origin", origin]) == 1
    assert "--origin" in capsys.readouterr().err and session.read() is None


def test_logout_removes_the_file_and_calls_nothing(cloud, capsys) -> None:
    sign_in(cloud)
    asked = len(cloud.requests)
    assert run_cli(["logout"]) == 0
    assert not session.auth_path().exists() and len(cloud.requests) == asked
    assert run_cli(["logout"]) == 0  # signed out already: said, not an error
    assert "not signed in" in capsys.readouterr().out


def test_whoami_prints_the_account_as_one_json_object(cloud, capsys) -> None:
    kept = sign_in(cloud)
    cloud.character("caryl")
    assert run_cli(["whoami", "--json"]) == 0
    said = json.loads(capsys.readouterr().out)
    # the answer's `ok` is the wire's word that it is an answer, not part of the account
    assert said == {"kind": "sprite-gen-cloud-whoami", "signed_in": True, "origin": cloud.origin, "user_id": "user-1",
                    "email": cloud.email, "credits": 800, "credits_seq": 7,
                    "active_characters": [{"id": "char-1", "slug": "caryl", "name": "caryl", "export_revision": 12,
                                           "has_base_still": False, "updated_at": "2026-12-02T03:20:31.000Z",
                                           "board_url": f"{cloud.origin}/animator/char-1"}]}
    (me,) = cloud.requests
    assert (me.method, me.route) == ("GET", "/api/cli/me")
    assert me.headers["authorization"] == f"Bearer {kept['access_token']}"


def test_whoami_for_a_person_reads_as_lines(cloud, capsys) -> None:
    sign_in(cloud)
    cloud.character("caryl")
    assert run_cli(["whoami"]) == 0
    out = capsys.readouterr().out
    assert cloud.email in out and "800" in out and "caryl" in out and not out.lstrip().startswith("{")


def test_an_answer_without_ok_true_is_not_taken_for_the_clouds(cloud, monkeypatch, capsys) -> None:
    """Every answer of the cloud's carries `"ok": true`: a 200 without it is no answer of the contract's (another
    service at the origin, a proxy's page) and is not read as an account."""
    sign_in(cloud)
    answer = cloud.answer

    def without_ok(asked):
        status, headers, data = answer(asked)
        return status, headers, {k: v for k, v in data.items() if k != "ok"} if isinstance(data, dict) else data

    monkeypatch.setattr(cloud, "answer", without_ok)
    assert run_cli(["whoami", "--json"]) == 1
    printed = capsys.readouterr()
    assert '"ok": true' in printed.err and cloud.email not in printed.out


def test_whoami_signed_out_calls_nothing_and_exits_1(cloud, capsys) -> None:
    assert run_cli(["whoami", "--json"]) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out) == {"kind": "sprite-gen-cloud-whoami", "signed_in": False,
                                       "login": "sprite-gen login"}
    assert "sprite-gen login" in printed.err and cloud.requests == []


def test_an_access_token_about_to_end_is_traded_before_the_call_and_the_pair_rolls(cloud, capsys) -> None:
    old = sign_in(cloud, expires_in=10)
    assert run_cli(["whoami", "--json"]) == 0
    trade, me = cloud.requests
    assert trade.route == "/api/cli/token" and "authorization" not in trade.headers
    assert trade.body == {"grant_type": "refresh_token", "refresh_token": old["refresh_token"]}
    new = session.read()
    assert new["access_token"] != old["access_token"] and new["refresh_token"] != old["refresh_token"]
    assert new["refresh_token"] in cloud.refresh and old["refresh_token"] not in cloud.refresh
    assert me.headers["authorization"] == f"Bearer {new['access_token']}"
    assert new["user"] == old["user"] and new["origin"] == cloud.origin
    if sys.platform != "win32":
        assert stat.S_IMODE(session.auth_path().stat().st_mode) == 0o600


def test_a_401_is_answered_by_one_trade_and_the_call_made_again(cloud, capsys) -> None:
    old = sign_in(cloud)
    cloud.access.clear()  # the cloud ended the access token early
    assert run_cli(["whoami", "--json"]) == 0
    assert [a.route for a in cloud.requests] == ["/api/cli/me", "/api/cli/token", "/api/cli/me"]
    assert session.read()["refresh_token"] != old["refresh_token"]


def test_the_token_is_not_carried_to_a_host_the_origin_redirects_to(cloud, capsys) -> None:
    """urllib follows a redirect with the request's headers, to whatever host it names. The token is the
    origin's: a call the origin redirects elsewhere arrives there without it (and is refused as signed out)."""
    kept = sign_in(cloud)
    port = urllib.parse.urlsplit(cloud.origin).port
    cloud.moved_to = f"localhost:{port}"
    assert run_cli(["whoami", "--json"]) == 1
    elsewhere = [a for a in cloud.requests if a.headers.get("host") == cloud.moved_to]
    assert elsewhere and all("authorization" not in a.headers for a in elsewhere)
    home = [a for a in cloud.asked("/api/cli/me") if a.headers.get("host") != cloud.moved_to]
    assert home and all(a.headers["authorization"].startswith("Bearer ") for a in home)
    assert kept["access_token"] not in capsys.readouterr().err


def test_a_refresh_the_cloud_refuses_asks_for_a_new_login(cloud, capsys) -> None:
    sign_in(cloud, expires_in=1)
    cloud.refresh.clear()
    assert run_cli(["whoami", "--json"]) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out)["signed_in"] is False
    assert "invalid_grant" in printed.err and "sprite-gen login" in printed.err
    assert [a.route for a in cloud.requests] == ["/api/cli/token"]


def test_a_refresh_token_another_process_already_spent_is_not_spent_again(cloud) -> None:
    """The token rolls and is single-use: the second of two processes that read the same pair takes the pair the
    first one wrote, under the file's lock, instead of trading the ended token."""
    stale = sign_in(cloud, expires_in=1)
    first = session.refresh(stale)
    second = session.refresh(stale)
    assert second == first and len(cloud.asked("/api/cli/token")) == 1


def test_an_empty_config_directory_variable_is_refused(monkeypatch) -> None:
    monkeypatch.setenv("SPRITE_GEN_CONFIG_DIR", " ")
    with pytest.raises(SystemExit, match="SPRITE_GEN_CONFIG_DIR"):
        session.auth_path()


def test_a_sign_in_file_this_version_did_not_write_is_refused_naming_the_way_out(cloud, capsys) -> None:
    session.auth_path().parent.mkdir(parents=True, exist_ok=True)
    session.auth_path().write_text('{"version": 1, "origin": "http://example.test"}', encoding="utf-8")
    assert run_cli(["whoami"]) == 1
    err = capsys.readouterr().err
    assert "sprite-gen logout" in err and cloud.requests == []
