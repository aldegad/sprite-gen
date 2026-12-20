# SPDX-License-Identifier: Apache-2.0
"""One picture through the official Antigravity CLI (`agy`), on the login the binary itself holds
(`antigravity_provider` is the `gen` adapter; docs/gen.md "Antigravity").

The binary runs unmodified in its documented headless mode (`agy -p`) and signs itself in: this module never reads,
stores or forwards its token. What it does, as measured with agy 1.5.20 (2026-12-01):

- `agy models` answers exit 0 with one `<id>\\t<name>` line per model signed in, and exit 1 with "Please sign in"
  without a login. `agy -p` without one opens a browser and waits for it, so it is never run before `models` answers.
- Only the built-in `image-generator` subagent has the picture tool, `generate_image` (`Prompt`, `ImagePaths`: at most
  three, `AspectRatio`); the main agent, the driver, has none. Left to itself the subagent writes its own prompt and
  tries up to three times, so the task asks for one call with the prompt as it is, and the record says what was passed.
- `generate_image` saves a JPEG into the main conversation's own folder, `brain/<conversation id>/`. The subagent's
  session record keeps each call's arguments and, in the step after it, its status and the file's URI. The event that
  names the record names `transcript.jsonl`, where long arguments are cut; `transcript_full.jsonl` beside it is whole.
- A picture that failed still ends exit 0 and `SUCCESS`, the failure told in prose. So the truth is the record and
  the bytes of the file it names, inside this conversation's folder, and never what a model says.
- A run that fails ends non-zero with an `AGY_ERROR: {...}` line on stderr (`status`, `reason`); its own time limit
  is exit 3 and the reason `print_timeout`.
- Without `--dangerously-skip-permissions` print mode denies a shell command, and the picture needs none. Each
  `--new-project` leaves a project file in the person's state, so it is not used.
- `agy conversations clean --yes <id>` removes a conversation and its subagents from the list and leaves their
  `brain/` folders, which `clean` here removes after it.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, NoReturn

from . import refusal
from .base import (
    CAUSE_LOGIN,
    CAUSE_USAGE,
    GEN_TIMEOUT_SECONDS,
    LOGINS_OFF,
    GenTimeoutError,
    ProviderCannotRun,
    logins_on,
    provider_binary,
    provider_subprocess_env,
)

BINARY = "agy"
AUTH_SOURCE_LOGIN = "antigravity-login"
LOGIN_HINT = "run `agy` with no arguments to sign in"
# What the child must not inherit: the Gemini API key and Google Cloud credentials agy can run on instead of the
# login, both billed per use.
CHILD_DROP = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH")

# The driver only hands the task to the subagent, so it is the lightest model `agy models` lists.
DRIVER_MODEL = "gemini-4-hydrogen-low"
SUBAGENT = "image-generator"
TOOL = "generate_image"
# What `generate_image` takes, as agy 1.5.20's own schema and refusal say.
ASPECT_RATIOS = ("1:1", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9")
MAX_REFS = 3

COMMAND_TIMEOUT_SECONDS = 60  # `agy models`, `agy conversations clean`
KILL_GRACE_SECONDS = 15  # past agy's own `--print-timeout`, before it is stopped
TIME_LIMIT_REASON = "print_timeout"
# How a used-up quota reads: the canonical status of an `AGY_ERROR`, and agy 1.5.20's own messages (read from the
# binary and its changelog; no quota was used up to see one).
QUOTA_STATUS = "RESOURCE_EXHAUSTED"
QUOTA_WORDS = (QUOTA_STATUS.lower(), "exhausted your quota", "image generation quota", "individual quota reached")

PROMPT_BEGIN, PROMPT_END = "<<<PROMPT BEGIN>>>", "<<<PROMPT END>>>"
_TASK_BEGIN, _TASK_END = "<<<TASK BEGIN>>>", "<<<TASK END>>>"
_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_ERROR_LINE = "AGY_ERROR: "
_STEP_TIMES = ("Created At:", "Completed At:")  # the lines a step's text opens with


@dataclass(frozen=True)
class Call:
    """One `generate_image` call in the subagent's record: what it was passed and what came of it."""

    args: dict[str, Any]
    done: bool
    said: str
    files: tuple[str, ...]  # the URIs of what it saved


@dataclass(frozen=True)
class Drawing:
    data: bytes  # the picture as agy saved it (a JPEG)
    conversation: str
    folders: tuple[Path, ...]  # the `brain/` folders of this conversation and its subagent
    calls: int
    prompt: str | None  # what `generate_image` was passed


def _spawn(argv: list[str], *, env: Mapping[str, str], timeout: float, cwd: Path | None = None,
           stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """The one place the binary runs. With nothing to send, its stdin is closed: it must never wait on a terminal."""
    given: dict[str, Any] = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    return subprocess.run(argv, env=dict(env), cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, **given)


def child_env() -> dict[str, str]:
    return {key: value for key, value in provider_subprocess_env().items() if key not in CHILD_DROP}


def _masked(text: str) -> str:
    """What agy said, on one line: keys, URL queries, email addresses and the home folder's path masked."""
    text = refusal.redact(text).replace(str(Path.home()), "~")
    return " ".join(_EMAIL.sub(refusal.REDACTED, text).split())[:400] or "nothing said"


def models(*, who: str) -> tuple[str, ...]:
    """The model ids the signed-in account may run. Refused without a login, and where the answer does not say
    whether one is here: `agy -p` would open a browser."""
    if not logins_on():
        raise ProviderCannotRun(f"{who}: {LOGINS_OFF}; Antigravity runs on its own login only — name --provider openai "
                                "or grok, which run on an API key", cause=CAUSE_LOGIN, said=LOGINS_OFF)
    try:
        done = _spawn([provider_binary(BINARY), "models"], env=child_env(), timeout=COMMAND_TIMEOUT_SECONDS)
    except FileNotFoundError:
        raise ProviderCannotRun(f"{who}: agy CLI not found on PATH; install the Antigravity CLI "
                                f"(https://antigravity.google), then {LOGIN_HINT}", cause=CAUSE_LOGIN,
                                said="agy CLI not found on PATH") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"{who}: `agy models` did not answer ({type(exc).__name__}); refusing to guess whether "
                         "Antigravity is signed in") from None
    listed = tuple(line.split("\t")[0].strip() for line in done.stdout.splitlines() if "\t" in line)
    if done.returncode == 0 and listed:
        return listed
    said = done.stderr + done.stdout
    if done.returncode != 0 and "sign in" in said.lower():
        raise ProviderCannotRun(f"{who}: agy is not signed in; {LOGIN_HINT}", cause=CAUSE_LOGIN,
                                said="agy is not signed in")
    raise SystemExit(f"{who}: `agy models` answered exit {done.returncode} and no model list; refusing to guess "
                     f"whether Antigravity is signed in: {_masked(said)}")


def _task(prompt: str, refs: list[Path], aspect_ratio: str | None) -> str:
    images = (f"Pass ImagePaths {json.dumps([str(ref) for ref in refs], ensure_ascii=False)}, in that order."
              if refs else "Do not pass ImagePaths.")
    ratio = f'Pass AspectRatio "{aspect_ratio}".' if aspect_ratio else "Do not pass AspectRatio."
    return (
        f"Call the invoke_subagent tool exactly once, with TypeName {SUBAGENT}. Its Prompt is the text between "
        f"{_TASK_BEGIN} and {_TASK_END}, exactly as it is, adding and removing nothing.\n"
        f"{_TASK_BEGIN}\n"
        f"Call {TOOL} exactly once, and never again, even when it fails or the picture could be better; when it "
        f"fails, report the error. Pass as Prompt the text between {PROMPT_BEGIN} and {PROMPT_END} exactly as it "
        f"is, adding and removing nothing, its last line included. {images} {ratio}\n"
        f"{PROMPT_BEGIN}\n{prompt}\n{PROMPT_END}\n"
        f"{_TASK_END}\n"
        "Run no command, write no file and open no file yourself. When the subagent has finished, stop."
    )


def _json_lines(text: str) -> list[dict[str, Any]]:
    """The JSON objects of `text`, one a line. Only a line feed ends a line: `str.splitlines` also ends one at
    characters a JSON string may hold as they are (U+0085, U+2028), and would lose that record."""
    found = []
    for line in text.split("\n"):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def _local(uri: str) -> Path:
    return Path(urllib.request.url2pathname(urllib.parse.urlsplit(uri).path))


def _refused(who: str, said: str, *, quota: bool, otherwise: str) -> NoReturn:
    if quota or any(words in said.lower() for words in QUOTA_WORDS):
        raise ProviderCannotRun(f"{who}: Antigravity's quota refused it: {said}; wait for it to reset (`/usage` in "
                                "`agy` shows when) or name another provider", cause=CAUSE_USAGE, said=said)
    raise SystemExit(f"{who}: {otherwise}: {said}")


def _run_failed(done: subprocess.CompletedProcess[str], events: list[dict[str, Any]], *, who: str) -> NoReturn:
    error = next(iter(_json_lines("\n".join(line.removeprefix(_ERROR_LINE) for line in done.stderr.splitlines()
                                            if line.startswith(_ERROR_LINE)))), {})
    result = next((event["result"] for event in events if isinstance(event.get("result"), dict)), {})
    if TIME_LIMIT_REASON in (error.get("reason"), result.get("finished_reason")):
        raise GenTimeoutError(f"{who}: no picture within {GEN_TIMEOUT_SECONDS}s; agy stopped (gen-timeout)")
    _refused(who, _masked(str(error.get("short_error") or result.get("error") or done.stderr)),
             quota=error.get("status") == QUOTA_STATUS, otherwise=f"agy exited {done.returncode}")


def _calls(record: Path, *, who: str) -> list[Call]:
    """The `generate_image` calls in a subagent's record: a model turn lists its tool calls, and the steps after it
    are their results, in order."""
    try:
        steps = _json_lines(record.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise SystemExit(f"{who}: cannot read the {SUBAGENT} session record ({type(exc).__name__}); "
                         "nothing published") from None
    calls: list[Call] = []
    waiting: list[dict[str, Any]] = []
    for step in steps:
        if step.get("source") != "MODEL":
            continue
        if step.get("type") == "PLANNER_RESPONSE":
            waiting = list(step.get("tool_calls") or [])
        elif waiting:
            asked = waiting.pop(0)
            if asked.get("name") == TOOL:
                said = "\n".join(line for line in str(step.get("content") or "").splitlines()
                                 if not line.startswith(_STEP_TIMES))
                calls.append(Call(asked.get("args") or {}, step.get("status") == "DONE", said,
                                  tuple(str(media.get("uri")) for media in step.get("media") or [])))
    return calls


def draw(prompt: str, *, model: str, refs: list[Path], aspect_ratio: str | None, cwd: Path, who: str) -> Drawing:
    """One picture. `cwd` is an empty folder but for `refs`, the only files the agent's workspace holds."""
    message = {"event": "user", "message": {"role": "user", "content": _task(prompt, refs, aspect_ratio)}}
    argv = [provider_binary(BINARY), "-p=", "--input-format", "stream-json", "--output-format", "stream-json",
            "--sandbox", "--disable-slash-commands", "--model", model, "--print-timeout", f"{GEN_TIMEOUT_SECONDS}s"]
    try:
        done = _spawn(argv, env=child_env(), timeout=GEN_TIMEOUT_SECONDS + KILL_GRACE_SECONDS, cwd=cwd,
                      stdin=json.dumps(message) + "\n")
    except subprocess.TimeoutExpired:
        raise GenTimeoutError(f"{who}: no end within {GEN_TIMEOUT_SECONDS + KILL_GRACE_SECONDS}s; child killed "
                              "(gen-timeout)") from None
    events = _json_lines(done.stdout)
    if done.returncode != 0:
        _run_failed(done, events, who=who)

    conversation = next((str(event.get("conversation_id")) for event in events if event.get("event") == "init"), "")
    if not _ID.fullmatch(conversation):
        raise SystemExit(f"{who}: agy named no conversation to read the picture from; nothing published")
    records: dict[str, Path] = {}
    for event in events:
        for agent in ((event.get("step_update") or {}).get("subagent_info") or {}).get("subagents") or []:
            if agent.get("type_name") == SUBAGENT and agent.get("log_uri"):
                records[str(agent.get("conversation_id"))] = _local(agent["log_uri"]).with_name("transcript_full.jsonl")
    # brain/<subagent id>/.system_generated/logs/transcript_full.jsonl
    folders = {agent: record.parent.parent.parent for agent, record in records.items()}
    if not all(_ID.fullmatch(agent) and folder.name == agent for agent, folder in folders.items()):
        raise SystemExit(f"{who}: agy named a session record that is not its {SUBAGENT}'s; nothing published")
    if not records:
        raise SystemExit(f"{who}: the driver {model!r} never started the {SUBAGENT} subagent, the one agent with the "
                         "picture tool; nothing was drawn. Try again, or name another driver with --model")
    calls = [call for record in records.values() for call in _calls(record, who=who)]
    if not calls:
        raise SystemExit(f"{who}: the {SUBAGENT} subagent never called {TOOL}; nothing was drawn")
    made = [call for call in calls if call.done and call.files]
    if not made:
        _refused(who, _masked(calls[-1].said), quota=False, otherwise=f"{TOOL} failed")
    last = made[-1]
    if [Path(str(path)) for path in last.args.get("ImagePaths") or []] != refs:
        raise SystemExit(f"{who}: the picture was not drawn from the reference images asked for (--ref): {TOOL} was "
                         f"passed {len(last.args.get('ImagePaths') or [])} of its own, {len(refs)} were asked for; "
                         "nothing published")
    if aspect_ratio and last.args.get("AspectRatio") != aspect_ratio:
        raise SystemExit(f"{who}: the picture was not drawn at --aspect-ratio {aspect_ratio}: {TOOL} was passed "
                         f"{last.args.get('AspectRatio')!r}; nothing published")

    brain = next(iter(folders.values())).parent
    picture = _local(last.files[-1]).resolve()
    if picture.parent != (brain / conversation).resolve():
        raise SystemExit(f"{who}: the record names a picture outside this call's own conversation folder; "
                         "nothing published")
    try:
        data = picture.read_bytes()
    except OSError as exc:
        raise SystemExit(f"{who}: cannot read the picture the record names ({type(exc).__name__}); "
                         "nothing published") from None
    passed = last.args.get("Prompt")
    return Drawing(data, conversation, tuple(brain / name for name in (conversation, *records)), len(calls),
                   passed if isinstance(passed, str) else None)


def clean(drawing: Drawing) -> bool:
    """Remove the conversation `drawing` was made in, and nothing else: agy's own command by its id, then the folders
    that command leaves. False when something of it is still there."""
    try:
        done = _spawn([provider_binary(BINARY), "conversations", "clean", "--yes", drawing.conversation],
                      env=child_env(), timeout=COMMAND_TIMEOUT_SECONDS)
        if done.returncode != 0:
            return False
        for folder in drawing.folders:
            if folder.exists():
                shutil.rmtree(folder)
    except (OSError, subprocess.SubprocessError):
        return False
    return True
