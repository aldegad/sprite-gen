# SPDX-License-Identifier: Apache-2.0
"""`sprite-gen open` (docs/cloud.md): the animator board's address, printed or opened in the browser. It calls
nothing: the browser is where the person is signed in."""
from __future__ import annotations

import pytest

from cloud_service import cloud, run_cli, sign_in  # noqa: F401  (cloud is a fixture)
from sprite_gen.cloud import board, session


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    urls: list[str] = []
    monkeypatch.setattr(board.webbrowser, "open", lambda url: urls.append(url) or True)
    return urls


def test_print_url_prints_the_board_and_opens_nothing(opened, capsys) -> None:
    assert run_cli(["open", "--print-url"]) == 0
    assert capsys.readouterr().out == f"{session.DEFAULT_ORIGIN}/animator\n" and opened == []


def test_a_character_and_a_state_are_in_the_address(opened, capsys) -> None:
    assert run_cli(["open", "--character", "caryl", "--state", "Attack1", "--print-url"]) == 0
    assert capsys.readouterr().out == f"{session.DEFAULT_ORIGIN}/animator/caryl?state=Attack1\n"


def test_signed_in_it_is_the_board_of_the_origin_signed_in_at_and_no_request_is_made(cloud, opened, capsys) -> None:
    sign_in(cloud)
    assert run_cli(["open", "--character", "caryl"]) == 0
    assert opened == [f"{cloud.origin}/animator/caryl"] and cloud.requests == []
    assert capsys.readouterr().out == f"{cloud.origin}/animator/caryl\n"


def test_a_browser_that_does_not_open_is_said_and_the_address_still_printed(monkeypatch, capsys) -> None:
    monkeypatch.setattr(board.webbrowser, "open", lambda _url: False)
    assert run_cli(["open", "--character", "caryl"]) == 1
    printed = capsys.readouterr()
    assert printed.out == f"{session.DEFAULT_ORIGIN}/animator/caryl\n" and "--print-url" in printed.err


@pytest.mark.parametrize("argv", [["open", "--state", "Run", "--print-url"],
                                  ["open", "--character", "Caryl Vale", "--print-url"],
                                  ["open", "--character", "caryl", "--state", "run cycle", "--print-url"]])
def test_a_board_that_cannot_be_named_is_refused(opened, argv) -> None:
    assert run_cli(argv) == 1 and opened == []
