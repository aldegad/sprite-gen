# SPDX-License-Identifier: Apache-2.0
"""`sprite-gen gen --provider cloud` (docs/cloud.md): no silent spend, the quote before the buy, one
`Idempotency-Key` per still however often it is sent, the still delivered on its chroma background and keyed here
with `--transparent`, the published PNG and its receipt. Against the stand-in cloud on 127.0.0.1
(tests/cloud_service.py); nothing reaches the network and nothing is bought."""
from __future__ import annotations

import hashlib
import io
import json
import re
import sys
from pathlib import Path

import pytest
from PIL import Image

from cloud_service import cloud, png, run_cli, sign_in  # noqa: F401  (cloud is a fixture)
from sprite_gen import gen
from sprite_gen.cloud import spend

KEY = re.compile(r"[A-Za-z0-9_-]{8,128}")
FIGURE = (12, 16)  # a pixel inside the stand-in's figure (`cloud_service.png`), at its default size


def _routes(cloud) -> list[str]:
    return [a.route for a in cloud.api()]


def _gen(out: Path, *more: str) -> list[str]:
    return ["gen", "--provider", "cloud", "--prompt", "a red knight", "--out", str(out), *more]


def _pixels(path: Path) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """A corner's pixel and one of the figure's, as RGBA."""
    with Image.open(path) as picture:
        rgba = picture.convert("RGBA")
        return rgba.getpixel((0, 0)), rgba.getpixel(FIGURE)


def test_without_yes_and_nobody_to_ask_it_exits_2_having_sent_nothing(cloud, tmp_path, capsys) -> None:
    sign_in(cloud)
    out = tmp_path / "knight.png"
    assert run_cli(_gen(out)) == 2
    assert cloud.requests == [] and not out.exists()
    err = capsys.readouterr().err
    assert "--yes" in err and "--dry-run" in err


def test_dry_run_asks_the_price_and_buys_nothing(cloud, tmp_path, capsys) -> None:
    sign_in(cloud)
    out = tmp_path / "knight.png"
    assert run_cli(_gen(out, "--quality", "medium", "--dry-run", "--json")) == 0
    assert _routes(cloud) == ["/api/cli/quote"] and cloud.charged == [] and not out.exists()
    said = json.loads(capsys.readouterr().out)
    assert said["kind"] == "sprite-gen-cloud-quote" and said["bought"] is False
    assert (said["credits"], said["balance"], said["enough"]) == (6, 800, True)


def test_yes_quotes_buys_once_waits_keys_the_chroma_background_and_publishes_with_its_receipt(cloud, tmp_path, capsys) -> None:
    """The cloud draws the still on a chroma key and delivers it as drawn (`chroma_key`): `--transparent` keys it
    here, by the engine's matte, and publishes the cut-out."""
    sign_in(cloud)
    out = tmp_path / "concept" / "caryl.png"
    assert run_cli(_gen(out, "--character", "caryl", "--quality", "medium", "--aspect-ratio", "1:1",
                        "--transparent", "--yes", "--json")) == 0
    printed = capsys.readouterr()

    assert _routes(cloud) == ["/api/cli/quote", "/api/cli/stills", "/api/cli/jobs/job-0003", "/api/cli/jobs/job-0003"]
    quote, still = cloud.api()[:2]
    assert quote.body == {"kind": "still", "quality": "medium", "count": 1}
    assert "idempotency-key" not in quote.headers
    assert still.body == {"character_slug": "caryl", "prompt": "a red knight", "quality": "medium",
                          "aspect_ratio": "1:1", "transparent": True}
    key = still.headers["idempotency-key"]
    assert KEY.fullmatch(key)
    assert cloud.charged == [6]

    # delivered on green, published with the green taken out and the figure as it was drawn
    delivered = cloud.picture("green")
    with Image.open(io.BytesIO(delivered)) as picture:
        drawn = picture.convert("RGBA").getpixel(FIGURE)
        assert picture.convert("RGBA").getpixel((0, 0)) == (0, 255, 0, 255)
    corner, figure = _pixels(out)
    assert corner == (0, 0, 0, 0) and figure == drawn
    assert out.read_bytes() != delivered

    receipt = json.loads(Path(str(out) + ".cloud.json").read_text(encoding="utf-8"))
    assert receipt == {"kind": "sprite-gen-cloud-still", "origin": cloud.origin, "job_id": "job-0003",
                       "character_id": "char-1", "character": "caryl", "chroma_key": "green", "keyed": True,
                       "sha256": hashlib.sha256(out.read_bytes()).hexdigest()}
    said = json.loads(printed.out)
    assert said["kind"] == "sprite-gen-cloud-still-report" and said["provider"] == "cloud"
    assert said["out"] == str(out.resolve()) and said["job_id"] == "job-0003" and said["charged_credits"] == 6
    assert said["quote"] == {"credits": 6, "balance": 800, "enough": True} and said["idempotency_key"] == key
    assert said["transparent"] is True and said["alpha"]["verdict"] == "real-alpha"
    assert (said["chroma_key"], said["keyed"]) == ("green", True)
    assert said["board_url"] == f"{cloud.origin}/animator/char-1"
    # the price is said before the buy, on stderr: stdout is the one JSON object
    assert "6 credits" in printed.err and "800" in printed.err


def test_what_was_not_asked_for_is_not_sent_and_the_still_is_published_as_delivered(cloud, tmp_path, capsys) -> None:
    sign_in(cloud)
    out = tmp_path / "plain.png"
    assert run_cli(_gen(out, "--yes")) == 0
    quote, still = cloud.api()[:2]
    assert quote.body == {"kind": "still", "count": 1}
    assert still.body == {"prompt": "a red knight", "transparent": False}
    # no --transparent: the chroma background the cloud drew it on is kept, and the receipt says which
    assert out.read_bytes() == cloud.picture("green")
    receipt = json.loads(Path(str(out) + ".cloud.json").read_text(encoding="utf-8"))
    assert (receipt["chroma_key"], receipt["keyed"]) == ("green", False)
    said = json.loads(capsys.readouterr().out)
    assert (said["chroma_key"], said["keyed"], said["alpha"]) == ("green", False, None)


def test_a_chroma_key_and_a_direction_are_sent_and_the_prompt_is_the_callers_words(cloud, tmp_path) -> None:
    """The cloud writes the view sentence for `direction` itself: a second one in the prompt would contradict it."""
    sign_in(cloud)
    out = tmp_path / "front.png"
    assert run_cli(_gen(out, "--chroma-key", "magenta", "--direction", "front", "--transparent", "--yes")) == 0
    (still,) = cloud.asked("/api/cli/stills")
    assert still.body == {"prompt": "a red knight", "direction": "front", "chroma_key": "magenta",
                          "transparent": True}
    assert still.body["prompt"] != gen.still_prompt("a red knight", view="front").text
    corner, _figure = _pixels(out)
    assert corner == (0, 0, 0, 0)  # delivered on magenta, keyed on magenta
    receipt = json.loads(Path(str(out) + ".cloud.json").read_text(encoding="utf-8"))
    assert (receipt["chroma_key"], receipt["keyed"]) == ("magenta", True)


def test_a_picture_that_comes_back_transparent_already_is_not_keyed_again(cloud, tmp_path, capsys) -> None:
    """Keying a real cut-out again reads the colour left under its clear pixels as the background and mattes the
    figure's own edges away (docs/gen.md): one that has its alpha is published as it came."""
    sign_in(cloud)
    cloud.still = png()
    out = tmp_path / "knight.png"
    assert run_cli(_gen(out, "--transparent", "--yes", "--json")) == 0
    assert out.read_bytes() == cloud.still
    said = json.loads(capsys.readouterr().out)
    assert said["keyed"] is False and said["alpha"]["verdict"] == "real-alpha"


def test_transparent_asked_and_a_picture_not_on_its_chroma_key_is_not_published(cloud, tmp_path, capsys) -> None:
    """A picture on another ground than the key the cloud named is not keyed into a cut-out: the matte would take
    the figure with the ground."""
    sign_in(cloud)
    cloud.still = png(transparent=False)
    out = tmp_path / "knight.png"
    assert run_cli(_gen(out, "--transparent", "--yes")) == 1
    err = capsys.readouterr().err
    assert not out.exists() and not Path(str(out) + ".cloud.json").exists()
    assert "job-0003" in err and "green" in err


def test_not_enough_credits_buys_nothing(cloud, tmp_path, capsys) -> None:
    sign_in(cloud)
    cloud.credits = 3
    assert run_cli(_gen(tmp_path / "knight.png", "--yes")) == 1
    assert _routes(cloud) == ["/api/cli/quote"] and cloud.charged == []
    err = capsys.readouterr().err
    assert "6 credits" in err and "3" in err


@pytest.mark.parametrize("reply, code, routes", [("n\n", 2, ["/api/cli/quote"]), ("\n", 2, ["/api/cli/quote"]),
                                                  ("y\n", 0, None)])
def test_a_person_at_the_terminal_is_asked_after_the_price(cloud, tmp_path, monkeypatch, capsys, reply, code, routes) -> None:
    sign_in(cloud)
    monkeypatch.setattr(spend, "interactive", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO(reply))
    out = tmp_path / "knight.png"
    assert run_cli(_gen(out)) == code
    assert "[y/N]" in capsys.readouterr().err
    if routes is None:
        assert out.exists() and cloud.charged == [6]
    else:
        assert _routes(cloud) == routes and cloud.charged == [] and not out.exists()


def test_an_answer_lost_after_the_cloud_took_the_request_is_asked_again_on_one_key_and_charged_once(cloud, tmp_path) -> None:
    sign_in(cloud)
    cloud.lose_answers = 1
    out = tmp_path / "knight.png"
    assert run_cli(_gen(out, "--yes")) == 0
    first, again = cloud.asked("/api/cli/stills")
    assert first.headers["idempotency-key"] == again.headers["idempotency-key"] and first.body == again.body
    assert cloud.charged == [6] and out.read_bytes() == cloud.picture("green")
    assert cloud.waits  # it waited before asking again


def test_the_same_key_given_again_buys_nothing_again(cloud, tmp_path, capsys) -> None:
    sign_in(cloud)
    for name in ("one.png", "again.png"):
        assert run_cli(_gen(tmp_path / name, "--yes", "--idempotency-key", "retake_2026-12-02_a")) == 0
    assert [a.headers["idempotency-key"] for a in cloud.asked("/api/cli/stills")] == ["retake_2026-12-02_a"] * 2
    assert cloud.charged == [6] and (tmp_path / "again.png").read_bytes() == cloud.picture("green")


def test_a_key_given_to_another_still_is_refused_as_reused_and_buys_nothing(cloud, tmp_path, capsys) -> None:
    """One key is one request: the cloud answers another prompt under it with 409 idempotency_key_reused, never
    with the first one's job."""
    sign_in(cloud)
    assert run_cli(_gen(tmp_path / "one.png", "--yes", "--idempotency-key", "retake_2026-12-02_c")) == 0
    capsys.readouterr()
    assert run_cli(["gen", "--provider", "cloud", "--prompt", "a blue knight", "--out", str(tmp_path / "two.png"),
                    "--yes", "--idempotency-key", "retake_2026-12-02_c"]) == 1
    err = capsys.readouterr().err
    assert "409 idempotency_key_reused" in err and "--idempotency-key" in err and "another request" in err
    assert cloud.charged == [6] and not (tmp_path / "two.png").exists()


@pytest.mark.parametrize("key", ["short", "has:colon-12345", "x" * 129, "white space"])
def test_a_key_the_cloud_would_refuse_is_refused_before_anything_is_sent(cloud, tmp_path, key, capsys) -> None:
    sign_in(cloud)
    assert run_cli(_gen(tmp_path / "knight.png", "--yes", "--idempotency-key", key)) == 1
    assert cloud.requests == [] and "--idempotency-key" in capsys.readouterr().err


def test_a_job_that_fails_publishes_nothing_and_names_the_job_and_why(cloud, tmp_path, capsys) -> None:
    sign_in(cloud)
    cloud.job_ends = "failed"
    out = tmp_path / "knight.png"
    assert run_cli(_gen(out, "--yes")) == 1
    err = capsys.readouterr().err
    assert not out.exists() and not Path(str(out) + ".cloud.json").exists()
    assert "job-0003" in err and "provider_refused" in err and "the provider refused to make it" in err


def test_a_job_whose_result_is_gone_says_until_when_it_was_kept(cloud, tmp_path, capsys) -> None:
    sign_in(cloud)
    cloud.job_expired_at = "2026-12-09T03:10:31.000Z"
    assert run_cli(_gen(tmp_path / "knight.png", "--yes")) == 1
    err = capsys.readouterr().err
    assert "410 result_expired" in err and "2026-12-09T03:10:31.000Z" in err


def test_a_still_not_done_when_the_wait_ends_names_the_key_that_fetches_it(cloud, tmp_path, monkeypatch, capsys) -> None:
    from sprite_gen.cloud import still

    sign_in(cloud)
    cloud.polls = 50
    monkeypatch.setattr(still, "WAIT_SECONDS", 0)
    out = tmp_path / "knight.png"
    assert run_cli(_gen(out, "--yes", "--idempotency-key", "retake_2026-12-02_b")) == 1
    err = capsys.readouterr().err
    assert "job-0003" in err and "--idempotency-key retake_2026-12-02_b" in err and not out.exists()
    cloud.polls = 1  # done by now: the same key fetches the still it bought
    assert run_cli(_gen(out, "--yes", "--idempotency-key", "retake_2026-12-02_b")) == 0
    assert cloud.charged == [6] and out.read_bytes() == cloud.picture("green")


@pytest.mark.parametrize("flags", [["--model", "gpt-image-2"], ["--resolution", "1k"], ["--alpha-mode", "chroma"],
                                   ["--decontam", "auto"], ["--facing-fix", "mirror"], ["--trim-alpha"],
                                   ["--layout-guide"], ["--white-check", "check.png"], ["--keep-session"],
                                   ["--workdir", "work"], ["--size", "3840x2160"], ["--mask", "mask.png"]])
def test_a_flag_of_the_local_pipeline_is_refused_by_name_before_anything_is_sent(cloud, tmp_path, flags, capsys) -> None:
    sign_in(cloud)
    assert run_cli(_gen(tmp_path / "knight.png", "--yes", *flags)) == 1
    assert cloud.requests == [] and flags[0] in capsys.readouterr().err


@pytest.mark.parametrize("flags", [["--direction", "side", "--facing", "right"], ["--facing", "left"],
                                   ["--direction", "side", "--handed", "the black smartwatch=left wrist"],
                                   ["--direction", "side", "--body-plan", "quadruped"]])
def test_a_prompt_piece_the_still_request_has_no_field_for_is_refused_before_anything_is_sent(cloud, tmp_path, flags, capsys) -> None:
    sign_in(cloud)
    assert run_cli(_gen(tmp_path / "knight.png", "--yes", *flags)) == 1
    err = capsys.readouterr().err
    assert cloud.requests == [] and flags[-2] in err and "--direction" in err


@pytest.mark.parametrize("flags, word", [(["--aspect-ratio", "16:9"], "--aspect-ratio"),
                                         (["--quality", "auto"], "--quality"),
                                         (["--prompt", "x" * 2001], "2000")])
def test_a_still_the_cloud_does_not_draw_is_refused_before_anything_is_sent(cloud, tmp_path, flags, word, capsys) -> None:
    """Square stills alone, five qualities, a prompt of 1 to 2000 characters: refused here, with nothing asked."""
    sign_in(cloud)
    assert run_cli(_gen(tmp_path / "knight.png", "--yes", *flags)) == 1
    assert cloud.requests == [] and word in capsys.readouterr().err


@pytest.mark.parametrize("slug", ["caryl-", "a" * 41, "Caryl"])
def test_a_slug_the_cloud_would_refuse_is_refused_before_anything_is_sent(cloud, tmp_path, slug, capsys) -> None:
    sign_in(cloud)
    assert run_cli(_gen(tmp_path / "knight.png", "--yes", "--character", slug)) == 1
    assert cloud.requests == [] and "--character" in capsys.readouterr().err


def test_a_reference_is_a_still_the_cloud_made_named_by_its_receipt(cloud, tmp_path, capsys) -> None:
    sign_in(cloud)
    base = tmp_path / "base.png"
    assert run_cli(_gen(base, "--yes")) == 0
    assert run_cli(_gen(tmp_path / "variant.png", "--ref", str(base), "--yes")) == 0
    assert cloud.asked("/api/cli/stills")[-1].body["ref_base_id"] == "job-0003"

    asked = len(cloud.requests)
    local = tmp_path / "mine.png"
    local.write_bytes(png())
    assert run_cli(_gen(tmp_path / "x.png", "--ref", str(local), "--yes")) == 1
    assert "receipt" in capsys.readouterr().err
    base.write_bytes(png(colour=(1, 2, 3, 255)))  # changed since the cloud made it
    assert run_cli(_gen(tmp_path / "y.png", "--ref", str(base), "--yes")) == 1
    assert run_cli(_gen(tmp_path / "z.png", "--ref", str(local), "--ref", str(local), "--yes")) == 1
    assert len(cloud.requests) == asked


def test_a_receipt_naming_a_job_the_cloud_does_not_take_says_so_of_the_reference(cloud, tmp_path, capsys) -> None:
    """`invalid_base_id` on the stills route is the reference's id; on the states route it is a clip with no still
    to film from, and the line says which."""
    sign_in(cloud)
    base = tmp_path / "base.png"
    assert run_cli(_gen(base, "--yes")) == 0
    receipt = base.with_name(base.name + ".cloud.json")
    receipt.write_text(json.dumps({**json.loads(receipt.read_text(encoding="utf-8")), "job_id": "not a job"}),
                       encoding="utf-8")
    capsys.readouterr()
    assert run_cli(_gen(tmp_path / "variant.png", "--ref", str(base), "--yes")) == 1
    err = capsys.readouterr().err
    assert "400 invalid_base_id" in err and "--ref" in err and "--still" not in err


def test_bytes_that_are_no_picture_are_not_published(cloud, tmp_path) -> None:
    sign_in(cloud)
    cloud.still = b"<html>not a picture</html>"
    out = tmp_path / "knight.png"
    assert run_cli(_gen(out, "--yes")) == 1
    assert not out.exists()


def test_a_report_file_holds_what_stdout_printed(cloud, tmp_path, capsys) -> None:
    sign_in(cloud)
    report = tmp_path / "report.json"
    assert run_cli(_gen(tmp_path / "knight.png", "--yes", "--report", str(report))) == 0
    said = json.loads(capsys.readouterr().out)
    assert said["report"] == str(report.resolve())
    assert json.loads(report.read_text(encoding="utf-8")) == {k: v for k, v in said.items() if k != "report"}


def test_signed_out_it_names_the_login_and_sends_nothing(cloud, tmp_path, capsys) -> None:
    assert run_cli(_gen(tmp_path / "knight.png", "--yes")) == 1
    assert cloud.requests == [] and "sprite-gen login" in capsys.readouterr().err


@pytest.mark.parametrize("flags", [["--character", "caryl"], ["--yes"], ["--dry-run"],
                                   ["--idempotency-key", "retake-number-one"]])
def test_a_cloud_flag_on_a_local_provider_is_refused_before_the_provider_runs(tmp_path, monkeypatch, flags, capsys) -> None:
    monkeypatch.setattr(gen, "_make_provider", lambda *_a, **_k: pytest.fail("the provider was built"))
    assert run_cli(["gen", "--provider", "grok", "--prompt", "x", "--out", str(tmp_path / "x.png"), *flags]) == 1
    err = capsys.readouterr().err
    assert flags[0] in err and "--provider cloud" in err
