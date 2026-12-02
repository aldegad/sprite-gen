# SPDX-License-Identifier: Apache-2.0
"""`sprite-gen anim --provider cloud` (docs/cloud.md): a state clip, a bridge between two states' frames, a spec of
several, all on MAGI-2; no silent spend, one `Idempotency-Key` per clip. Against the stand-in cloud on 127.0.0.1
(tests/cloud_service.py); nothing reaches the network and nothing is bought."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from cloud_service import cloud, png, run_cli, sign_in  # noqa: F401  (cloud is a fixture)
from sprite_gen import cli

STATES = "/api/cli/characters/caryl/states"
BRIDGES = "/api/cli/characters/caryl/transitions"


@pytest.fixture
def still(cloud, tmp_path, capsys) -> Path:
    """A still the cloud made, with its receipt, and the stand-in's log emptied of making it."""
    sign_in(cloud)
    path = tmp_path / "caryl.png"
    assert run_cli(["gen", "--provider", "cloud", "--character", "caryl", "--prompt", "caryl", "--out", str(path),
                    "--yes"]) == 0
    capsys.readouterr()
    cloud.requests.clear()
    cloud.charged.clear()
    return path


def _anim(*more: str) -> list[str]:
    return ["anim", "--provider", "cloud", "--character", "caryl", *more]


def _routes(cloud) -> list[str]:
    return [a.route for a in cloud.api()]


def test_the_defaults_are_magi_2_for_four_seconds_and_no_other_model_is_a_choice() -> None:
    parser = next(a for a in cli._build_parser()._actions if getattr(a, "choices", None) and "anim" in a.choices
                  ).choices["anim"]
    by_flag = {a.option_strings[0]: a for a in parser._actions if a.option_strings}
    assert by_flag["--model"].default == "magi_2" and list(by_flag["--model"].choices) == ["magi_2"]
    assert by_flag["--duration"].default == 4
    assert list(by_flag["--provider"].choices) == ["cloud"] and by_flag["--provider"].required


@pytest.mark.parametrize("argv", [["anim", "--character", "caryl", "--state", "Run"],
                                  _anim("--state", "Run", "--model", "seedance_2_0_mini", "--yes"),
                                  ["anim", "--provider", "grok", "--character", "caryl", "--state", "Run"]])
def test_anim_runs_on_the_cloud_alone_and_on_magi_2_alone(cloud, still, argv) -> None:
    assert run_cli(argv) == 2
    assert cloud.requests == []


def test_a_state_clip_is_quoted_bought_once_and_waited_for(cloud, still, capsys) -> None:
    assert run_cli(_anim("--state", "Run", "--still", str(still), "--prompt", "a jogging run cycle", "--yes",
                         "--json")) == 0
    printed = capsys.readouterr()
    assert _routes(cloud) == ["/api/cli/quote", STATES, "/api/cli/jobs/job-0004", "/api/cli/jobs/job-0004"]
    quote, state = cloud.api()[:2]
    assert quote.body == {"kind": "state_clip", "model": "magi_2", "duration": 4, "count": 1}
    assert state.body == {"state_name": "Run", "kind": "loop", "still_job_id": "job-0003",
                          "prompt": "a jogging run cycle", "model": "magi_2", "duration": 4, "loop": True}
    assert cloud.charged == [70]
    said = json.loads(printed.out)
    assert said["kind"] == "sprite-gen-cloud-anim-report" and said["character"] == "caryl"
    assert said["quote"] == {"credits": 70, "balance": 794, "enough": True}
    assert said["items"] == [{"type": "state", "name": "Run", "kind": "loop", "model": "magi_2", "duration": 4,
                              "idempotency_key": state.headers["idempotency-key"], "state_id": "state-Run",
                              "job_id": "job-0004", "board_url": f"{cloud.origin}/animator/caryl?state=Run",
                              "status": "succeeded"}]
    assert "70 credits" in printed.err and "794" in printed.err


def test_a_one_shot_state_is_not_a_loop_and_a_prompt_left_out_is_not_sent(cloud, still) -> None:
    assert run_cli(_anim("--state", "Attack1", "--still", str(still), "--kind", "oneshot", "--duration", "6",
                         "--yes")) == 0
    assert cloud.asked(STATES)[0].body == {"state_name": "Attack1", "kind": "oneshot", "still_job_id": "job-0003",
                                           "model": "magi_2", "duration": 6, "loop": False}


def test_a_bridge_names_its_two_ends_by_state_and_anchor_one_of_them_mirrored(cloud, still, capsys) -> None:
    assert run_cli(_anim("--bridge", "Turn", "--from", "Idle:first", "--to", "Idle:mirror:first", "--yes",
                         "--json")) == 0
    quote, bridge = cloud.api()[:2]
    assert quote.body == {"kind": "bridge_clip", "model": "magi_2", "duration": 4, "count": 1}
    assert bridge.route == BRIDGES
    assert bridge.body == {"name": "Turn", "from_state": "Idle", "from_anchor": "first", "to_state": "Idle",
                           "to_anchor": "mirror:first", "model": "magi_2", "duration": 4}
    (item,) = json.loads(capsys.readouterr().out)["items"]
    assert (item["type"], item["transition_id"], item["status"]) == ("bridge", "transition-Turn", "succeeded")


def test_a_bridge_end_with_no_anchor_leaves_its_state_at_the_end_and_enters_the_next_at_the_start(cloud, still) -> None:
    assert run_cli(_anim("--bridge", "IdleToRun", "--from", "Idle", "--to", "Run:frame:12", "--prompt", "push off",
                         "--yes")) == 0
    body = cloud.asked(BRIDGES)[0].body
    assert (body["from_anchor"], body["to_anchor"], body["prompt"]) == ("last", "frame:12", "push off")


@pytest.mark.parametrize("more", [
    ["--bridge", "Turn", "--from", "Idle:middle", "--to", "Run"],  # no such anchor
    ["--bridge", "Turn", "--from", "Idle"],  # one end
    ["--bridge", "Turn", "--from", "Idle", "--to", "Run", "--still", "STILL"],  # a bridge starts from frames
    ["--state", "Run"],  # a state needs its still
    ["--state", "Run", "--still", "STILL", "--from", "Idle"],
    ["--state", "run cycle", "--still", "STILL"],  # a state's name is a folder and a Unity state
    ["--state", "Run", "--still", "STILL", "--duration", "3"],  # MAGI-2 clips are four seconds or longer
    ["--state", "Run", "--still", "STILL", "--idempotency-key", "bad:key:12345"],
])
def test_a_request_that_cannot_be_made_is_refused_before_anything_is_sent(cloud, still, more, capsys) -> None:
    assert run_cli(_anim(*[str(still) if word == "STILL" else word for word in more], "--yes")) in (1, 2)
    assert cloud.requests == []


def test_without_yes_and_nobody_to_ask_it_exits_2_having_sent_nothing(cloud, still, capsys) -> None:
    assert run_cli(_anim("--state", "Run", "--still", str(still))) == 2
    assert cloud.requests == [] and "--yes" in capsys.readouterr().err


def test_dry_run_asks_the_price_and_buys_nothing(cloud, still, capsys) -> None:
    assert run_cli(_anim("--state", "Run", "--still", str(still), "--dry-run", "--json")) == 0
    assert _routes(cloud) == ["/api/cli/quote"] and cloud.charged == []
    said = json.loads(capsys.readouterr().out)
    assert (said["kind"], said["bought"], said["credits"]) == ("sprite-gen-cloud-quote", False, 70)


def test_no_wait_returns_once_the_clip_is_queued(cloud, still, capsys) -> None:
    assert run_cli(_anim("--state", "Run", "--still", str(still), "--yes", "--no-wait", "--json")) == 0
    assert _routes(cloud) == ["/api/cli/quote", STATES]
    (item,) = json.loads(capsys.readouterr().out)["items"]
    assert item["status"] == "queued" and item["job_id"] == "job-0004"


@pytest.mark.parametrize("said, code", [("running", 0), ("succeeded", 0), ("failed", 1)])
def test_no_wait_takes_a_clip_the_cloud_already_started_and_not_one_it_ended(cloud, still, capsys, said, code) -> None:
    cloud.clip_status = said
    assert run_cli(_anim("--state", "Run", "--still", str(still), "--yes", "--no-wait", "--json")) == code
    printed = capsys.readouterr()
    (item,) = json.loads(printed.out)["items"]
    assert item["status"] == said and "--idempotency-key" not in printed.err


def test_a_clip_that_failed_is_not_said_to_be_fetched_by_its_key(cloud, still, capsys) -> None:
    """The same key answers with the same failed job: running the command again under it makes nothing."""
    cloud.job_ends = "failed"
    assert run_cli(_anim("--state", "Run", "--still", str(still), "--yes", "--json")) == 1
    printed = capsys.readouterr()
    (item,) = json.loads(printed.out)["items"]
    assert item["status"] == "failed" and "--idempotency-key" not in printed.err


def test_a_wait_that_runs_out_names_the_job_still_running(cloud, still, capsys) -> None:
    cloud.polls = 50
    assert run_cli(_anim("--state", "Run", "--still", str(still), "--yes", "--timeout", "0", "--json")) == 1
    printed = capsys.readouterr()
    (item,) = json.loads(printed.out)["items"]
    assert item["status"] in ("queued", "running") and "job-0004" in printed.err
    assert cloud.charged == [70]
    # the run names the key that asks for the clip again, and that run buys nothing
    key = item["idempotency_key"]
    assert f"--idempotency-key {key}" in printed.err
    cloud.polls = 1
    assert run_cli(_anim("--state", "Run", "--still", str(still), "--yes", "--idempotency-key", key)) == 0
    assert cloud.charged == [70]


def test_a_clip_that_fails_is_said_and_the_exit_is_not_zero(cloud, still, capsys) -> None:
    cloud.job_ends = "failed"
    assert run_cli(_anim("--state", "Run", "--still", str(still), "--yes", "--json")) == 1
    (item,) = json.loads(capsys.readouterr().out)["items"]
    assert (item["status"], item["error"]) == ("failed", "provider_refused")


def _spec(tmp_path: Path, still: Path, **more) -> Path:
    path = tmp_path / "plans" / "anim_plan.json"
    path.parent.mkdir()
    path.write_text(json.dumps({
        "still": str(still),
        "states": [{"name": "Idle", "prompt": "breathing idle"},
                   {"name": "Attack1", "kind": "oneshot", "duration": 6}],
        "bridges": [{"name": "Turn", "from": "Idle:first", "to": "Idle:mirror:first"}],
        **more}), encoding="utf-8")
    return path


def test_a_spec_queues_every_clip_under_one_price_and_one_yes(cloud, still, tmp_path, capsys) -> None:
    assert run_cli(_anim("--spec", str(_spec(tmp_path, still)), "--yes", "--json", "--idempotency-key",
                         "act1_batch_0001")) == 0
    printed = capsys.readouterr()
    quotes = [a.body for a in cloud.asked("/api/cli/quote")]
    assert quotes == [{"kind": "state_clip", "model": "magi_2", "duration": 4, "count": 1},
                      {"kind": "state_clip", "model": "magi_2", "duration": 6, "count": 1},
                      {"kind": "bridge_clip", "model": "magi_2", "duration": 4, "count": 1}]
    # every price is asked before the first clip is bought
    assert _routes(cloud)[:6] == ["/api/cli/quote"] * 3 + [STATES, STATES, BRIDGES]
    bought = cloud.asked(STATES) + cloud.asked(BRIDGES)
    assert [a.headers["idempotency-key"] for a in bought] == ["act1_batch_0001-state-Idle",
                                                              "act1_batch_0001-state-Attack1",
                                                              "act1_batch_0001-bridge-Turn"]
    assert cloud.asked(STATES)[1].body == {"state_name": "Attack1", "kind": "oneshot", "still_job_id": "job-0003",
                                           "model": "magi_2", "duration": 6, "loop": False}
    assert cloud.charged == [70, 70, 70]
    said = json.loads(printed.out)
    assert said["quote"]["credits"] == 210 and [i["status"] for i in said["items"]] == ["succeeded"] * 3
    assert "210 credits" in printed.err


def test_a_spec_run_again_on_its_key_buys_nothing_twice(cloud, still, tmp_path) -> None:
    spec = str(_spec(tmp_path, still))
    for _ in range(2):
        assert run_cli(_anim("--spec", spec, "--yes", "--idempotency-key", "act1_batch_0001")) == 0
    assert cloud.charged == [70, 70, 70]


@pytest.mark.parametrize("more, flags", [
    ({"states": [{"name": "Idle", "frames": 12}]}, []),  # a key the spec does not have
    ({"character": "ash_soldier"}, []),  # another character's plan
    ({"model": "seedance_2_0_mini"}, []),
    ({"states": [], "bridges": []}, []),  # nothing to make
    ({"bridges": [{"name": "Turn", "from": "Idle:first"}]}, []),
    ({"states": [{"name": "Idle"}, {"name": "Idle"}]}, []),  # one name twice
    ({}, ["--prompt", "one clip's prompt"]),  # a flag that describes one clip
    ({}, ["--state", "Run"]),
])
def test_a_spec_that_cannot_be_read_as_a_plan_is_refused_before_anything_is_sent(cloud, still, tmp_path, more, flags) -> None:
    assert run_cli(_anim("--spec", str(_spec(tmp_path, still, **more)), "--yes", *flags)) in (1, 2)
    assert cloud.requests == []


def test_a_still_with_no_receipt_or_from_another_cloud_is_refused(cloud, still, tmp_path, capsys) -> None:
    local = tmp_path / "mine.png"
    local.write_bytes(png())
    assert run_cli(_anim("--state", "Run", "--still", str(local), "--yes")) == 1
    assert "receipt" in capsys.readouterr().err
    receipt = Path(str(still) + ".cloud.json")
    receipt.write_text(json.dumps({**json.loads(receipt.read_text(encoding="utf-8")),
                                   "origin": "https://elsewhere.example"}), encoding="utf-8")
    assert run_cli(_anim("--state", "Run", "--still", str(still), "--yes")) == 1
    assert "elsewhere.example" in capsys.readouterr().err and cloud.requests == []
