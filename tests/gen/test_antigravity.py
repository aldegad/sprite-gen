# SPDX-License-Identifier: Apache-2.0
"""The `antigravity` image provider (docs/gen.md "Antigravity"), offline.

`agy -p` hands the picture to its built-in `image-generator` subagent, which saves a JPEG into the conversation's own
folder. The truth is the subagent's session record and the bytes it names, never what a model says: `agy` ends exit 0
and SUCCESS on a picture that was not made. The binary is a fake standing in for it (`_spawn`), answering with the
events and records agy 1.5.20 wrote (2026-12-01): nothing here runs the real binary or reaches the network."""
from __future__ import annotations

import argparse
import io
import json
import shutil
import subprocess
import urllib.request
from pathlib import Path

import pytest
from PIL import Image

from sprite_gen import cli, gen
from sprite_gen.gen import antigravity, video
from sprite_gen.gen import logo as logo_mod
from sprite_gen.gen.antigravity_provider import AntigravityProvider
from sprite_gen.gen.base import LOGINS_ENV, PROVIDER_ANTIGRAVITY, GenTimeoutError
from sprite_gen.video import batch
from sprite_gen.workflow import capabilities
from sprite_gen.workflow.access import probe_access
from sprite_gen.workflow.catalog import GUIDED_PROVIDERS, PROVIDER_LABELS

MAIN = "0b7c1d52-5f0e-4c55-9a53-0d4f7f1c0001"
SUB = "0b7c1d52-5f0e-4c55-9a53-0d4f7f1c0002"
EMAIL = "person@example.test"
MODELS = ("Fetching available models...",
          "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\ngemini-4-neon-low\tGemini 4 Neon (Low)\n")
SIGNED_OUT = "Error: Please sign in to view available models. Launch the CLI without arguments to sign in."


def _picture(fmt: str = "JPEG") -> bytes:
    image = Image.new("RGB", (64, 48), (255, 0, 255))
    image.paste((20, 90, 200), (20, 12, 44, 36))
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **({"quality": 95, "subsampling": 0} if fmt == "JPEG" else {}))
    return buffer.getvalue()


def _still(tmp_path: Path, name: str = "still.png") -> Path:
    path = tmp_path / name
    Image.new("RGB", (16, 12), (0, 200, 0)).save(path)
    return path


class FakeAgy:
    """`agy` as `_spawn` runs it. What a test changes is a field; each `-p` run writes the record agy writes."""

    def __init__(self, home: Path) -> None:
        self.brain = home / ".gemini" / "antigravity-cli" / "brain"
        self.calls: list[list[str]] = []
        self.env: dict[str, str] = {}
        self.cwd_files: dict[str, bytes] = {}
        self.sent = ""  # the text of the one user message
        self.models: tuple[int, str, str] | Exception = (0, MODELS[1], MODELS[0])
        self.run: tuple[int, str] | Exception = (0, "")  # exit code and stderr of the `-p` run
        self.finished: dict = {}  # over the result event
        self.main = MAIN
        self.subagent: str | None = "image-generator"
        self.args: dict = {}  # over what generate_image was passed
        self.steps: list[tuple[str, str]] = [("DONE", "")]  # (status, words) of each generate_image step
        self.body = _picture()
        self.saved_at: Path | None = None  # instead of the conversation's folder
        self.clean_rc = 0
        self.clean_takes_folders = False
        self.log_uri: str | None = None  # instead of the subagent's own record

    def __call__(self, argv, *, env, timeout, cwd=None, stdin=None):
        assert Path(argv[0]).stem == "agy", argv
        args = argv[1:]
        self.calls.append(args)
        self.env = dict(env)
        if args == ["models"]:
            if isinstance(self.models, Exception):
                raise self.models
            return subprocess.CompletedProcess(argv, *self.models)
        if args[:2] == ["conversations", "clean"]:
            if self.clean_takes_folders:
                shutil.rmtree(self.brain)
            return subprocess.CompletedProcess(argv, self.clean_rc, "", f"Error: {EMAIL}" if self.clean_rc else "")
        assert args[0] == "-p=", args
        if isinstance(self.run, Exception):
            raise self.run
        message = json.loads(stdin)
        assert stdin.count("\n") == 1 and message["event"] == "user" and message["message"]["role"] == "user"
        self.sent = message["message"]["content"]
        self.cwd_files = {p.name: p.read_bytes() for p in Path(cwd).iterdir()}
        return subprocess.CompletedProcess(argv, self.run[0], self._stream(cwd), self.run[1])

    def _asked(self, cwd) -> dict:
        prompt = self.sent.split(antigravity.PROMPT_BEGIN + "\n")[1].split("\n" + antigravity.PROMPT_END)[0]
        asked = {"ImageName": "knight", "Prompt": prompt}
        if self.cwd_files:
            asked["ImagePaths"] = [str(Path(cwd) / name) for name in sorted(self.cwd_files)]
        if "Pass AspectRatio" in self.sent:
            asked["AspectRatio"] = self.sent.split('Pass AspectRatio "')[1].split('"')[0]
        return {key: value for key, value in {**asked, **self.args}.items() if value is not None}

    def _stream(self, cwd) -> str:
        events = [{"event": "init", "conversation_id": self.main, "init": {"model": "x", "cwd": str(cwd)}}]
        if self.subagent:
            logs = self.brain / SUB / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            folder = self.brain / MAIN
            folder.mkdir(parents=True)
            records = [{"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": "the task"}]
            for i, (status, words) in enumerate(self.steps):
                path = self.saved_at or folder / f"knight_{i}.jpg"
                asked = self._asked(cwd)
                records.append({"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                                "tool_calls": [{"name": "generate_image", "args": asked}]})
                step = {"source": "MODEL", "type": "GENERIC", "status": status,
                        "content": f"Created At: now\nCompleted At: now\n{words}"}
                if status == "DONE":
                    path.write_bytes(self.body)
                    step["media"] = [{"mime_type": "image/jpeg", "uri": path.as_uri()}]
                records.append(step)
            records += [{"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                         "tool_calls": [{"name": "send_message", "args": {"Message": "/elsewhere/said.jpg"}}]},
                        {"source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "Message sent."}]
            text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
            (logs / "transcript_full.jsonl").write_text(text, encoding="utf-8")
            # agy cuts long arguments in this one, which is the one its event names
            (logs / "transcript.jsonl").write_text('{"cut": true}\n', encoding="utf-8")
            events.append({"event": "step_update", "step_update": {
                "state": "DONE", "tool_name": "invoke_subagent", "subagent_info": {"subagents": [
                    {"type_name": self.subagent, "conversation_id": SUB,
                     "log_uri": self.log_uri or (logs / "transcript.jsonl").as_uri()}]}}})
        events.append({"event": "result", "result": {"conversation_id": self.main, "status": "SUCCESS",
                                                       "response": f"Saved at /elsewhere/said.jpg for {EMAIL}",
                                                       **self.finished}})
        return "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events)

    def runs(self) -> list[list[str]]:
        return [call for call in self.calls if call[0] == "-p="]

    def cleans(self) -> list[list[str]]:
        return [call for call in self.calls if call[0] == "conversations"]


@pytest.fixture
def agy(monkeypatch, tmp_path):
    monkeypatch.delenv(LOGINS_ENV, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    fake = FakeAgy(tmp_path / "home")
    monkeypatch.setattr(antigravity, "_spawn", fake)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("antigravity sends no HTTP request"))
    return fake


def _gen(tmp_path: Path, prompt: str = "a knight", **kwargs):
    return gen.generate_image("antigravity", prompt, tmp_path / "out.png", **kwargs)


# --- one picture -------------------------------------------------------------------------------------------------


def test_gen_runs_the_light_driver_and_publishes_the_recorded_picture_as_a_png(agy, tmp_path):
    result = _gen(tmp_path)
    assert agy.calls[0] == ["models"]
    assert agy.runs() == [["-p=", "--input-format", "stream-json", "--output-format", "stream-json", "--sandbox",
                           "--disable-slash-commands", "--model", "gemini-4-hydrogen-low",
                           "--print-timeout", f"{gen.base.GEN_TIMEOUT_SECONDS}s"]]
    with Image.open(result.out) as image:
        assert image.format == "PNG" and image.size == (64, 48)
    assert result.provider == PROVIDER_ANTIGRAVITY and result.model == "gemini-4-hydrogen-low"
    assert result.session_id == MAIN
    assert result.extra == {"auth_source": "antigravity-login", "image_calls": 1, "session_cleaned": True,
                            "prompt_passed": {"verdict": "same", "asked_chars": 8, "passed_chars": 8}}


def test_nothing_is_auto_approved_and_no_project_is_made(agy, tmp_path):
    """Without `--dangerously-skip-permissions` agy denies a shell command in print mode; `--new-project` would leave
    one project file in the person's own state for every picture."""
    _gen(tmp_path)
    said = " ".join(agy.runs()[0])
    assert "--dangerously-skip-permissions" not in said and "--new-project" not in said and "--add-dir" not in said
    assert agy.cwd_files == {}


def test_a_key_that_bills_per_call_never_reaches_the_binary(agy, tmp_path, monkeypatch):
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH", "SOME_MEMBER_ID"):
        monkeypatch.setenv(name, "synthetic")
    _gen(tmp_path)
    assert not {"GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH", "SOME_MEMBER_ID"} & set(agy.env)
    assert "PATH" in agy.env


def test_a_long_prompt_is_checked_against_the_whole_record(agy, tmp_path):
    # U+0085 and U+2028 end a line for `str.splitlines`, and a record is one line whatever its text holds
    prompt = "\n".join(f'line {i}: "quoted", 한글도 그대로\x85 and\u2028 on' for i in range(200))
    passed = _gen(tmp_path, prompt).extra["prompt_passed"]
    assert passed["verdict"] == "same" and passed["passed_chars"] == len(prompt)


def test_a_prompt_the_subagent_rewrote_is_kept_and_said(agy, tmp_path, capsys):
    agy.args = {"Prompt": "a much better knight"}
    result = _gen(tmp_path)
    assert result.out.is_file() and result.extra["prompt_passed"]["verdict"] == "differs"
    assert "other text than the prompt" in capsys.readouterr().err


def test_the_last_picture_made_is_the_one_published(agy, tmp_path):
    agy.steps = [("DONE", ""), ("ERROR", "Encountered error in step execution: busy")]
    assert _gen(tmp_path).extra["image_calls"] == 2


# --- references and the ratio ------------------------------------------------------------------------------------


def test_references_are_copied_beside_the_agent_and_named_in_order(agy, tmp_path):
    first, second = _still(tmp_path, "one's.png"), _still(tmp_path, "two.webp")
    _gen(tmp_path, refs=[first, second])
    assert agy.cwd_files == {"ref-1.png": first.read_bytes(), "ref-2.webp": second.read_bytes()}
    assert agy.sent.index("ref-1.png") < agy.sent.index("ref-2.webp") and "one's" not in agy.sent


@pytest.mark.parametrize("passed", [None, [], ["/elsewhere/other.png"]])
def test_a_picture_drawn_without_the_references_is_refused(agy, tmp_path, passed):
    agy.args = {"ImagePaths": passed}
    with pytest.raises(SystemExit, match="reference"):
        _gen(tmp_path, refs=[_still(tmp_path)])
    assert not (tmp_path / "out.png").exists()


def test_more_than_three_references_are_refused_before_anything_runs(agy, tmp_path):
    with pytest.raises(SystemExit, match="at most 3"):
        _gen(tmp_path, refs=[_still(tmp_path, f"{i}.png") for i in range(3)], layout_guide=True)
    assert agy.calls == []


def test_the_ratio_is_passed_only_when_asked_for(agy, tmp_path):
    _gen(tmp_path, aspect_ratio="16:9")
    assert 'Pass AspectRatio "16:9"' in agy.sent


def test_without_a_ratio_none_is_passed(agy, tmp_path):
    _gen(tmp_path)
    assert 'Pass AspectRatio' not in agy.sent and "Do not pass AspectRatio" in agy.sent


def test_a_ratio_that_was_not_passed_on_is_refused(agy, tmp_path):
    agy.args = {"AspectRatio": "1:1"}
    with pytest.raises(SystemExit, match="--aspect-ratio"):
        _gen(tmp_path, aspect_ratio="16:9")


@pytest.mark.parametrize("kwargs, flag", [({"quality": "high"}, "--quality"), ({"resolution": "2k"}, "--resolution"),
                                          ({"aspect_ratio": "21:9"}, "--aspect-ratio")])
def test_a_flag_the_tool_does_not_take_is_refused_before_anything_runs(agy, tmp_path, kwargs, flag):
    with pytest.raises(SystemExit, match=flag):
        _gen(tmp_path, **kwargs)
    assert agy.calls == []


# --- the driver model --------------------------------------------------------------------------------------------


def test_model_names_the_driver(agy, tmp_path):
    assert _gen(tmp_path, model="gemini-4-neon-low").model == "gemini-4-neon-low"
    assert agy.runs()[0][agy.runs()[0].index("--model") + 1] == "gemini-4-neon-low"


@pytest.mark.parametrize("model", ["no-such-model", "--dangerously-skip-permissions"])
def test_a_model_agy_does_not_list_is_refused_before_a_run(agy, tmp_path, model):
    with pytest.raises(SystemExit, match="gemini-4-neon-low"):
        _gen(tmp_path, model=model)
    assert agy.calls == [["models"]]


# --- the login: `agy -p` without one opens a browser, so it is never reached without one --------------------------


@pytest.mark.parametrize("answer, words", [
    (FileNotFoundError("agy"), "not found on PATH"),
    ((1, "", SIGNED_OUT), "not signed in"),
    ((1, "", f"Error: 503 for {EMAIL}"), "refusing to guess"),
    ((0, "", ""), "refusing to guess"),
    (subprocess.TimeoutExpired("agy", 1), "refusing to guess"),
])
def test_without_a_known_login_nothing_is_run(agy, tmp_path, answer, words):
    agy.models = answer
    with pytest.raises(SystemExit, match=words) as refused:
        _gen(tmp_path)
    assert agy.calls == [["models"]] and EMAIL not in str(refused.value)


def test_logins_off_never_runs_the_binary_and_switches_to_nothing(agy, tmp_path, monkeypatch):
    monkeypatch.setenv(LOGINS_ENV, "off")
    with pytest.raises(SystemExit, match="SPRITE_GEN_LOGINS=off"):
        _gen(tmp_path)
    assert agy.calls == []


# --- failures: exit 0 and SUCCESS are not a picture ---------------------------------------------------------------


def _agy_error(**fields) -> str:
    return "AGY_ERROR: " + json.dumps({"short_error": "x", **fields}) + "\n"


def test_agys_own_time_limit_is_a_timeout_retried_once(agy, tmp_path, capsys):
    agy.subagent = None
    agy.run = (3, _agy_error(status="DEADLINE_EXCEEDED", reason="print_timeout"))
    with pytest.raises(GenTimeoutError):
        _gen(tmp_path)
    assert len(agy.runs()) == 2 and "retrying once" in capsys.readouterr().err


def test_a_binary_that_never_ends_is_a_timeout(agy, tmp_path):
    agy.run = subprocess.TimeoutExpired("agy", 1)
    with pytest.raises(GenTimeoutError):
        _gen(tmp_path)


def test_a_used_up_quota_is_said_and_switches_to_nothing(agy, tmp_path):
    agy.subagent = None
    agy.run = (3, _agy_error(status="RESOURCE_EXHAUSTED", short_error="You have exhausted your quota on this model."))
    with pytest.raises(SystemExit, match="quota.*exhausted your quota"):
        _gen(tmp_path)
    assert len(agy.runs()) == 1


def test_a_used_up_image_quota_is_read_off_the_failed_step(agy, tmp_path):
    agy.steps = [("ERROR", "Encountered error in step execution: image generation quota exceeded, try again later")]
    with pytest.raises(SystemExit, match="quota.*image generation quota exceeded"):
        _gen(tmp_path)


def test_a_failed_tool_is_a_failure_though_agy_ends_in_success(agy, tmp_path):
    agy.steps = [("ERROR", "Encountered error in step execution: failed to read image file")]
    with pytest.raises(SystemExit, match="failed to read image file") as refused:
        _gen(tmp_path)
    assert "Created At" not in str(refused.value) and "quota" not in str(refused.value)
    assert not (tmp_path / "out.png").exists() and agy.cleans() == []


@pytest.mark.parametrize("change, words", [
    ({"subagent": None}, "image-generator"),
    ({"subagent": "research"}, "image-generator"),
    ({"steps": []}, "generate_image"),
])
def test_a_run_that_never_drew_is_refused(agy, tmp_path, change, words):
    for name, value in change.items():
        setattr(agy, name, value)
    with pytest.raises(SystemExit, match=words):
        _gen(tmp_path)


def test_a_failure_shows_no_email_home_folder_or_signed_url(agy, tmp_path):
    agy.subagent = None
    agy.run = (1, f"error: {EMAIL} at {tmp_path / 'home'}/.gemini see https://example.test/a?token=secret123\n")
    with pytest.raises(SystemExit, match="agy exited 1") as refused:
        _gen(tmp_path)
    said = str(refused.value)
    assert EMAIL not in said and "secret123" not in said and str(tmp_path / "home") not in said


# --- the record is checked, not believed --------------------------------------------------------------------------


def test_a_picture_outside_the_calls_own_folder_is_refused(agy, tmp_path):
    agy.saved_at = tmp_path / "someone-elses.jpg"
    with pytest.raises(SystemExit, match="outside"):
        _gen(tmp_path)
    assert agy.saved_at.exists()


def test_bytes_that_are_not_a_picture_are_never_published(agy, tmp_path):
    agy.body = b"not a picture"
    with pytest.raises(SystemExit, match="invalid"):
        _gen(tmp_path)
    assert not (tmp_path / "out.png").exists()


@pytest.mark.parametrize("main", ["", "--older-than=0d", "../../etc"])
def test_an_id_that_is_not_one_is_refused_and_cleans_nothing(agy, tmp_path, main):
    """With an empty id, the folder to remove would be `brain/` itself: every conversation the person has."""
    agy.main = main
    agy.saved_at = agy.brain / "knight.jpg"
    with pytest.raises(SystemExit, match="named no conversation"):
        _gen(tmp_path)
    assert agy.cleans() == [] and agy.saved_at.is_file()


@pytest.mark.parametrize("uri", ["file:///transcript.jsonl",
                                 "file:///tmp/other/.system_generated/logs/transcript.jsonl"])
def test_a_record_that_is_not_the_subagents_is_refused(agy, tmp_path, uri):
    agy.log_uri = uri
    with pytest.raises(SystemExit, match="session record"):
        _gen(tmp_path)
    assert agy.cleans() == []


# --- what a picture leaves behind ---------------------------------------------------------------------------------


def test_only_this_calls_conversation_is_removed(agy, tmp_path):
    other = agy.brain / "0b7c1d52-5f0e-4c55-9a53-0d4f7f1c0009"
    other.mkdir(parents=True)
    _gen(tmp_path)
    assert agy.cleans() == [["conversations", "clean", "--yes", MAIN]]
    assert [p.name for p in agy.brain.iterdir()] == [other.name]


def test_an_agy_that_removes_the_folders_itself_is_clean_too(agy, tmp_path):
    agy.clean_takes_folders = True
    assert _gen(tmp_path).extra["session_cleaned"] is True


def test_keep_session_keeps_it(agy, tmp_path):
    result = _gen(tmp_path, keep_session=True)
    assert agy.cleans() == [] and (agy.brain / MAIN).is_dir() and (agy.brain / SUB).is_dir()
    assert result.extra["session_cleaned"] is False


def test_a_conversation_that_cannot_be_removed_keeps_the_picture_and_is_said(agy, tmp_path, capsys):
    agy.clean_rc = 1
    result = _gen(tmp_path)
    assert result.out.is_file() and result.extra["session_cleaned"] is False and (agy.brain / MAIN).is_dir()
    said = capsys.readouterr().err
    assert f"agy conversations clean {MAIN}" in said and EMAIL not in said


def test_the_report_holds_no_email_and_no_agy_path(agy, tmp_path, capsys):
    report = tmp_path / "report.json"
    assert cli.main(["gen", "--provider", "antigravity", "--prompt", "a knight", "--out", str(tmp_path / "o.png"),
                     "--report", str(report)]) == 0
    printed = capsys.readouterr()
    payload = json.loads(printed.out)
    assert payload["provider"] == PROVIDER_ANTIGRAVITY and payload["provider_resolved_from"] == "explicit"
    for text in (report.read_text(encoding="utf-8"), printed.out, printed.err):
        assert EMAIL not in text and ".gemini" not in text and "said.jpg" not in text


# --- transparency and the vision checks ----------------------------------------------------------------------------


def test_transparent_is_keyed_and_native_alpha_is_refused(agy, tmp_path):
    result = _gen(tmp_path, "a knight on a magenta background", transparent=True)
    assert result.alpha["strategy"] == "chroma"
    with Image.open(result.out) as image:
        assert image.mode == "RGBA" and image.getpixel((1, 1))[3] == 0 and image.getpixel((32, 24))[3] == 255
    runs = len(agy.runs())
    with pytest.raises(SystemExit, match="native"):
        _gen(tmp_path, transparent=True, alpha_mode="native")
    assert len(agy.runs()) == runs


def test_the_facing_check_has_no_vision_call_to_make(agy, tmp_path):
    with pytest.raises(SystemExit, match="vision"):
        _gen(tmp_path, refs=[_still(tmp_path)], facing="right")
    assert agy.calls == []
    with pytest.raises(SystemExit, match="vision"):
        AntigravityProvider().inspect_image(Path("x.png"), Path("."), "what does it say?")


# --- clips: agy has no video tool -----------------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [
    ["video", "--provider", "antigravity", "--prompt", "walk", "--out", "c.mp4"],
    ["video-extend", "--provider", "antigravity", "--video", "a.mp4", "--prompt", "more", "--out", "c.mp4"],
    ["video-edit", "--provider", "antigravity", "--video", "a.mp4", "--prompt", "more", "--out", "c.mp4"],
    ["video-resume", "--provider", "antigravity", "--request-id", "abc", "--out", "c.mp4"],
])
def test_a_clip_on_antigravity_is_refused_naming_grok_and_higgsfield(agy, capsys, argv):
    with pytest.raises(SystemExit):
        cli.main(argv)
    said = capsys.readouterr().err
    assert "pictures only" in said and "grok" in said and "higgsfield" in said
    assert agy.calls == []


def test_video_set_and_the_python_call_refuse_it_the_same_way(agy, tmp_path, capsys):
    parser = argparse.ArgumentParser()
    batch.add_arguments(parser)
    with pytest.raises(SystemExit):
        parser.parse_args(["--video-provider", "antigravity"])
    assert "pictures only" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="pictures only"):
        video.generate_video(video.VideoRequest(image=None, prompt="walk", out=tmp_path / "c.mp4",
                                                provider="antigravity"))


@pytest.mark.parametrize("provider, said", [("antigravity", "pictures only"), ("nobody", "unknown --provider")])
def test_a_resume_from_python_never_goes_to_grok_for_another_name(tmp_path, provider, said):
    def never(*args, **kwargs):
        raise AssertionError("grok was asked")

    with pytest.raises(SystemExit, match=said):
        video.resume_video(video.ResumeRequest(request_id="abc", out=tmp_path / "c.mp4", provider=provider),
                           credential=video.Credential("k", "test"), call=never, download=never)


# --- the surfaces that name providers ------------------------------------------------------------------------------


def test_capabilities_offer_it_for_pictures_and_not_for_clips():
    verbs = capabilities.document()["verbs"]
    choices = {verb: next(a for a in verbs[verb]["args"] if a["name"] == flag)
               for verb, flag in (("gen", "--provider"), ("gen-set", "--provider"), ("logo", "--provider"),
                                  ("video", "--provider"), ("video-set", "--video-provider"))}
    assert all("antigravity" in choices[verb]["choices"] for verb in ("gen", "gen-set", "logo"))
    assert all(choices[verb]["choices"] == ["grok", "higgsfield"] and "type" not in choices[verb]
               for verb in ("video", "video-set"))
    assert "antigravity" not in capabilities.document()["providers"]  # its binary's own network, no HTTP of ours


def test_it_runs_on_a_subscription_and_is_a_default_only_when_the_user_names_it(monkeypatch):
    assert logo_mod.route_of(antigravity.AUTH_SOURCE_LOGIN) == "subscription"
    assert PROVIDER_ANTIGRAVITY in PROVIDER_LABELS and PROVIDER_ANTIGRAVITY in GUIDED_PROVIDERS
    assert PROVIDER_ANTIGRAVITY not in gen.EXPLICIT_ONLY_PROVIDERS and gen.HARD_DEFAULT_PROVIDER == "codex"
    monkeypatch.setenv(gen.DEFAULT_PROVIDER_ENV, "antigravity")
    assert gen.resolve_default_provider() == ("antigravity", None)


def test_the_guides_access_check_asks_agy_for_its_models_and_never_runs_a_picture(agy, monkeypatch):
    ready = probe_access("antigravity")
    assert ready["login"] == "ready" and ready["billing"] == "subscription" and ready["subscription"] == "unknown"
    assert agy.calls == [["models"]]
    monkeypatch.setenv(LOGINS_ENV, "off")
    off = probe_access("antigravity")
    assert off["login"] == "unavailable" and "SPRITE_GEN_LOGINS=off" in off["reason"]
    assert agy.calls == [["models"]]  # logins off: agy is not asked


def test_the_guides_access_check_says_agy_is_not_signed_in(monkeypatch):
    monkeypatch.delenv(LOGINS_ENV, raising=False)
    monkeypatch.setattr(antigravity, "_spawn", lambda argv, **kwargs: subprocess.CompletedProcess(
        argv, 1, stdout="", stderr="Error: Please sign in"))
    state = probe_access("antigravity")
    assert state["login"] == "unavailable" and "not signed in" in state["reason"]
