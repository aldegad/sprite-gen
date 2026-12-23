# SPDX-License-Identifier: Apache-2.0
"""Google Flow image and video generation through the `gflow` CLI (`gflow-cli`), on the login the binary itself holds.

`gflow_provider` (for `sprite-gen gen --provider gflow`) and `sprite-gen video --provider gflow` /
`video-resume --provider gflow` both run through here (docs/gen.md "Google Flow", docs/video.md "Google Flow").

One credential route, following `base.logins_on`:
- The `gflow` CLI (`uv tool install gflow-cli`) signed in once to the user's own Google Flow account
  (`gflow auth login`). The binary manages its own browser profile and session cookies; this module never reads,
  stores or forwards cookies, tokens or signed download URLs.
- `gflow auth list --json` lists configured profiles (`is_default`, `cookies_present`), and
  `gflow auth status --profile <name>` verifies the live session against Flow without opening a browser or spending
  credits. `GFLOW_CLI_PROFILE` selects a named profile when set.
- `SPRITE_GEN_LOGINS=off` asks the binary nothing and refuses the call, naming the API-key providers (`openai`, `grok`).

What a model takes comes from `gflow models list --json` (read-only, offline snapshot, zero credits), checked before
any generation runs so unsupported flags, aspect ratios, durations or reference counts are refused up front
(No Silent Fallback).

Concurrency: `gflow` drives one browser profile directory per profile (`ProfileLockedError` if parallel processes race
without waiting on its lease). An in-process lock serializes threads in one Python process, and
`GFLOW_CLI_LEASE_WAIT_SECONDS` lets child processes (`gen-set`, `video-set`) queue cleanly on `gflow`'s lease.

Truth is the decoded PNG (`base.publish_png`, converting Flow's JPEG output losslessly when needed) or `ftyp`-checked
MP4 bytes on disk, never a status string alone. Emails, local home paths and signed `fife_url` links are never printed
or written to reports.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, NoReturn

from PIL import Image, UnidentifiedImageError

from . import refusal
from .base import (
    CAUSE_LOGIN,
    CAUSE_USAGE,
    GEN_TIMEOUT_SECONDS,
    LOGINS_OFF,
    GenTimeoutError,
    ProviderCannotRun,
    env_api_key,
    logins_on,
    provider_binary,
    provider_subprocess_env,
)

BINARY = "gflow"
AUTH_SOURCE_LOGIN = "gflow-login"
TRANSPORT_CLI = "gflow-cli"
LOGIN_COMMAND = "gflow auth login"
LOGIN_HINT = f"run `{LOGIN_COMMAND}` to sign your Google Flow session in"

PROFILE_ENV = "GFLOW_CLI_PROFILE"
PROJECT_ENV = "SPRITE_GEN_GFLOW_PROJECT"
LEASE_WAIT_ENV = "GFLOW_CLI_LEASE_WAIT_SECONDS"
# Never inherit an external OpenAI-compatible prompt-rewriting key that could spend metered tokens behind a call.
CHILD_DROP = ("GFLOW_CLI_LLM_API_KEY",)

KIND_IMAGE, KIND_VIDEO = "image", "video"
DEFAULT_IMAGE_MODEL = "nano2"
# omni-1.2-flash supports start frame, end frame, up to 7 references, 720p, and 3..15 s durations (matching video-set).
DEFAULT_VIDEO_MODEL = "omni-1.2-flash"
DEFAULT_IMAGE_ASPECT = "1:1"
VIDEO_ASPECTS_FALLBACK = ("9:16", "16:9")
IMAGE_ASPECTS_FALLBACK = ("9:16", "16:9", "1:1", "4:3", "3:4")
VIDEO_RESOLUTIONS = ("720p",)
END_FRAME_DURATION_CAP = {"omni_1_2_flash": 10, "omni-1.2-flash": 10, "omni-1.2": 10}
MEDIA_TYPES = ("image/png", "image/jpeg", "image/webp")

COMMAND_TIMEOUT_SECONDS = 60
KILL_GRACE_SECONDS = 15
DONE = "succeeded"

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_POLICY_WORDS = ("policy", "safety", "unsafe", "violat", "prohibited", "prominent_people", "minor", "nsfw")
_QUOTA_WORDS = ("quota", "credit", "insufficient", "rate_limit", "rate-limit", "exhausted", "unusual_activity", "waf")
_PROFILE_LOCK = threading.Lock()


@dataclass(frozen=True)
class ModelSpec:
    name: str  # canonical Flow model name (e.g. "NARWHAL", "omni_1_2_flash")
    alias: str  # CLI spelling sent to `--model` (e.g. "nano2", "omni-1.2-flash")
    kind: str
    aliases: tuple[str, ...]
    ref_cap: int
    aspects: tuple[str, ...]
    durations: tuple[int, ...] = ()
    max_duration: int | None = None


@dataclass(frozen=True)
class Catalog:
    image_models: tuple[ModelSpec, ...]
    video_models: tuple[ModelSpec, ...]
    image_aspects: tuple[str, ...]
    video_aspects: tuple[str, ...]


@dataclass(frozen=True)
class ImageRun:
    data: bytes
    model: str
    profile: str
    aspect_ratio: str
    aspect_ratio_source: str
    media_id: str | None = None
    project_id: str | None = None
    route: str | None = None
    warnings: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class VideoJob:
    id: str
    model: str
    transport: str
    data: bytes
    profile: str
    aspect_ratio: str
    polls: int
    elapsed_seconds: float
    route: str | None = None


class JobUnfinished(SystemExit):
    """Flow accepted (or may have accepted) a billed video generation and this run ended before its MP4 bytes landed.

    Carries the Flow `media_id` / `operation_id` as `job_id` so `sprite-gen video-resume --provider gflow --request-id`
    recovers it via `gflow download` at zero credits instead of submitting a duplicate generation.
    """

    def __init__(self, line: str, *, job_id: str, status: Any, transport: str, polls: int, elapsed_seconds: float,
                 made: bool = False, error: str | None = None, said: str = "") -> None:
        super().__init__(line)
        self.said = said
        self.job_id = job_id
        self.status = status
        self.transport = transport
        self.polls = polls
        self.elapsed_seconds = elapsed_seconds
        self.made = made
        self.error = error


def _spawn(argv: list[str], *, env: Mapping[str, str], timeout: float,
           cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """The one place the `gflow` binary runs. Stdin is closed so it never blocks on an interactive prompt."""
    return subprocess.run(argv, env=dict(env), cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def child_env(env: Mapping[str, str] | None = None, *, lease_wait_seconds: int = 600) -> dict[str, str]:
    clean = {key: value for key, value in provider_subprocess_env(env).items() if key not in CHILD_DROP}
    if not (clean.get(LEASE_WAIT_ENV) or "").strip():
        clean[LEASE_WAIT_ENV] = str(max(60, lease_wait_seconds))
    return clean


def _masked(text: str) -> str:
    """One compact diagnostic line with tokens, URL queries, email addresses and home paths redacted."""
    text = refusal.redact(text).replace(str(Path.home()), "~")
    return " ".join(_EMAIL.sub(refusal.REDACTED, text).split())[:400] or "nothing said"


def _parse_json_stdout(stdout: str) -> Any:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        # Fallback if a wrapper emitted lines around a final JSON object.
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith(("{", "[")):
                try:
                    return json.loads(line)
                except ValueError:
                    continue
        return None


def _optional_env(name: str, *, who: str, env: Mapping[str, str] | None = None) -> str | None:
    """Read an optional non-secret selector env var; set-but-empty is refused loud (`base.env_api_key` rule)."""
    return env_api_key(name, env, who=who)


def verify_login(*, who: str, env: Mapping[str, str] | None = None) -> str:
    """Verify `gflow` is installed, has a usable profile with cookies, and passes `gflow auth status`.

    Returns the verified profile name. Refuses immediately when `SPRITE_GEN_LOGINS=off`.
    """
    if not logins_on(env):
        raise ProviderCannotRun(f"{who}: {LOGINS_OFF}; Google Flow (`gflow`) runs on its own session login only — "
                                "name --provider openai or grok, which run on an API key",
                                cause=CAUSE_LOGIN, said=LOGINS_OFF)
    wanted_profile = _optional_env(PROFILE_ENV, who=who, env=env)
    cenv = child_env(env)
    binary = provider_binary(BINARY)
    try:
        listed = _spawn([binary, "auth", "list", "--json"], env=cenv, timeout=COMMAND_TIMEOUT_SECONDS)
    except FileNotFoundError:
        raise ProviderCannotRun(f"{who}: `{BINARY}` CLI not found on PATH; install gflow-cli (`uv tool install gflow-cli`), "
                                f"then {LOGIN_HINT}", cause=CAUSE_LOGIN, said="gflow CLI not found on PATH") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"{who}: `gflow auth list --json` did not answer ({type(exc).__name__}); refusing to guess "
                         "whether Google Flow is signed in") from None

    payload = _parse_json_stdout(listed.stdout)
    if listed.returncode != 0 or not isinstance(payload, list):
        said = _masked(listed.stderr + "\n" + listed.stdout)
        raise SystemExit(f"{who}: `gflow auth list --json` answered exit {listed.returncode} without a profile list: "
                         f"{said}")
    profiles = [entry for entry in payload if isinstance(entry, dict) and isinstance(entry.get("name"), str)]
    if not profiles:
        raise ProviderCannotRun(f"{who}: gflow has no signed-in profile; {LOGIN_HINT}",
                                cause=CAUSE_LOGIN, said="gflow has no signed-in profile")

    chosen: dict[str, Any] | None = None
    if wanted_profile is not None:
        chosen = next((p for p in profiles if p["name"] == wanted_profile), None)
        if chosen is None:
            known = ", ".join(p["name"] for p in profiles)
            raise SystemExit(f"{who}: {PROFILE_ENV}={wanted_profile!r} is not in `gflow auth list` ({known}); "
                             f"run `gflow auth login --profile {wanted_profile}` or unset {PROFILE_ENV}")
    else:
        defaults = [p for p in profiles if p.get("is_default")]
        if len(defaults) == 1:
            chosen = defaults[0]
        elif len(profiles) == 1:
            chosen = profiles[0]
        else:
            known = ", ".join(p["name"] for p in profiles)
            raise SystemExit(f"{who}: gflow has multiple profiles ({known}) and no default; "
                             f"run `gflow auth use <profile>` or set {PROFILE_ENV}")

    profile_name = str(chosen["name"])
    if not chosen.get("cookies_present", True):
        raise ProviderCannotRun(f"{who}: gflow profile {profile_name!r} has no saved session; "
                                f"run `gflow auth login --profile {profile_name}`",
                                cause=CAUSE_LOGIN, said=f"gflow profile {profile_name!r} has no saved session")

    try:
        status = _spawn([binary, "auth", "status", "--profile", profile_name], env=cenv,
                        timeout=COMMAND_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"{who}: `gflow auth status --profile {profile_name}` did not answer "
                         f"({type(exc).__name__}); refusing to guess session state") from None
    status_text = status.stderr + "\n" + status.stdout
    if status.returncode != 0 or (
        "not to the flow app" in status_text.lower() and "verified as" not in status_text.lower()
    ):
        said = _masked(status_text)
        raise ProviderCannotRun(f"{who}: gflow session for profile {profile_name!r} is not active (exit {status.returncode}: "
                                f"{said}); run `gflow auth renew --profile {profile_name}` or "
                                f"`gflow auth login --profile {profile_name}`",
                                cause=CAUSE_LOGIN, said=f"gflow session for profile {profile_name!r} is not active")
    return profile_name


def catalog(*, who: str, env: Mapping[str, str] | None = None) -> Catalog:
    """Read `gflow models list --json` (offline catalog, zero credits) into typed model specs."""
    if not logins_on(env):
        raise ProviderCannotRun(f"{who}: {LOGINS_OFF}; Google Flow (`gflow`) runs on its own session login only — "
                                "name --provider openai or grok, which run on an API key",
                                cause=CAUSE_LOGIN, said=LOGINS_OFF)
    cenv = child_env(env)
    try:
        done = _spawn([provider_binary(BINARY), "models", "list", "--json"], env=cenv, timeout=COMMAND_TIMEOUT_SECONDS)
    except FileNotFoundError:
        raise ProviderCannotRun(f"{who}: `{BINARY}` CLI not found on PATH; install gflow-cli (`uv tool install gflow-cli`), "
                                f"then {LOGIN_HINT}", cause=CAUSE_LOGIN, said="gflow CLI not found on PATH") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"{who}: `gflow models list --json` did not answer ({type(exc).__name__})") from None

    raw = _parse_json_stdout(done.stdout)
    if done.returncode != 0 or not isinstance(raw, dict):
        said = _masked(done.stderr + "\n" + done.stdout)
        raise SystemExit(f"{who}: `gflow models list --json` refused (exit {done.returncode}): {said}")

    img_sec = raw.get("image") if isinstance(raw.get("image"), dict) else {}
    vid_sec = raw.get("video") if isinstance(raw.get("video"), dict) else {}

    img_aspects = tuple(str(a["ratio"]) for a in (img_sec.get("aspects") or [])
                        if isinstance(a, dict) and a.get("ratio")) or IMAGE_ASPECTS_FALLBACK
    vid_aspects = tuple(str(a["ratio"]) for a in (vid_sec.get("aspects") or [])
                        if isinstance(a, dict) and a.get("ratio")) or VIDEO_ASPECTS_FALLBACK

    image_models: list[ModelSpec] = []
    for entry in img_sec.get("models") or ():
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        aliases = tuple(str(a) for a in (entry.get("aliases") or ()) if isinstance(a, str) and a)
        primary = aliases[0] if aliases else entry["name"]
        image_models.append(ModelSpec(
            name=entry["name"],
            alias=primary,
            kind=KIND_IMAGE,
            aliases=aliases,
            ref_cap=int(entry.get("ref_cap") or 0),
            aspects=img_aspects,
        ))

    video_models: list[ModelSpec] = []
    for entry in vid_sec.get("models") or ():
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        aliases = tuple(str(a) for a in (entry.get("aliases") or ()) if isinstance(a, str) and a)
        primary = aliases[0] if aliases else entry["name"]
        durations = tuple(int(d) for d in (entry.get("durations") or ()) if isinstance(d, int))
        max_dur = int(entry["max_duration"]) if isinstance(entry.get("max_duration"), int) else None
        video_models.append(ModelSpec(
            name=entry["name"],
            alias=primary,
            kind=KIND_VIDEO,
            aliases=aliases,
            ref_cap=int(entry.get("ref_cap") or 0),
            aspects=vid_aspects,
            durations=durations,
            max_duration=max_dur,
        ))

    if not image_models or not video_models:
        raise SystemExit(f"{who}: `gflow models list --json` returned an incomplete model catalog; nothing was sent")
    return Catalog(tuple(image_models), tuple(video_models), img_aspects, vid_aspects)


def _matches(spec: ModelSpec, asked: str) -> bool:
    needle = asked.strip().lower()
    return needle == spec.name.lower() or any(needle == alias.lower() for alias in spec.aliases)


def model_spec(cat: Catalog, model: str | None, kind: str, *, who: str) -> ModelSpec:
    own = cat.image_models if kind == KIND_IMAGE else cat.video_models
    other = cat.video_models if kind == KIND_IMAGE else cat.image_models
    asked = (model or (DEFAULT_IMAGE_MODEL if kind == KIND_IMAGE else DEFAULT_VIDEO_MODEL)).strip()
    for spec in own:
        if _matches(spec, asked):
            chosen_alias = next((a for a in spec.aliases if a.lower() == asked.lower()), spec.alias)
            return ModelSpec(spec.name, chosen_alias, spec.kind, spec.aliases, spec.ref_cap, spec.aspects,
                             spec.durations, spec.max_duration)
    for wrong in other:
        if _matches(wrong, asked):
            other_kind = KIND_VIDEO if kind == KIND_IMAGE else KIND_IMAGE
            raise SystemExit(f"{who}: {asked!r} is a {other_kind} model, not a{'n' if kind == KIND_IMAGE else ''} "
                             f"{kind} model; name one from `gflow models list` — nothing was sent")
    choices = ", ".join(spec.alias for spec in own)
    raise SystemExit(f"{who}: unknown Flow {kind} --model {asked!r}; expected one of {choices} (`gflow models list`) "
                     "— nothing was sent")


def check_still_mime(path: Path, *, flag: str, who: str) -> tuple[int, int]:
    """Verify `path` is a readable PNG, JPEG or WebP still and return its `(width, height)`."""
    try:
        with Image.open(path) as image:
            mime = Image.MIME.get(image.format or "")
            width, height = image.size
    except (OSError, UnidentifiedImageError) as exc:
        raise SystemExit(f"{who}: {flag} {path} is not a readable image (PNG, JPEG or WebP)") from exc
    if mime not in MEDIA_TYPES or width <= 0 or height <= 0:
        raise SystemExit(f"{who}: {flag} {path} is {mime or 'an unknown format'}; expected PNG, JPEG or WebP")
    return width, height


def resolve_image_aspect(asked: str | None, refs: list[Path], allowed: tuple[str, ...], *,
                         who: str) -> tuple[str, str]:
    """Determine `(aspect_ratio, aspect_ratio_source)` for `gflow image`.

    `gflow image` defaults `--aspect` to `9:16` when omitted. Without `--aspect-ratio`, sprite-gen matches the final
    reference image's shape (in `gen-set` / `--layout-guide`, the layout guide is last; in single-ref edits, the source
    still) or defaults to `1:1` square on text-to-image, matching `layout_guide_size(None)`.
    """
    if asked is not None:
        if asked not in allowed:
            raise SystemExit(f"{who}: unsupported --aspect-ratio {asked!r}; Flow images take {', '.join(allowed)} "
                             "— nothing was sent")
        return asked, "request"
    if refs:
        width, height = check_still_mime(refs[-1], flag="--ref", who=who)
        ratio = width / height
        if ratio >= 1.55 and "16:9" in allowed:
            return "16:9", "reference"
        if ratio >= 1.15 and "4:3" in allowed:
            return "4:3", "reference"
        if ratio <= 1 / 1.55 and "9:16" in allowed:
            return "9:16", "reference"
        if ratio <= 1 / 1.15 and "3:4" in allowed:
            return "3:4", "reference"
        if "1:1" in allowed:
            return "1:1", "reference"
    return (DEFAULT_IMAGE_ASPECT if DEFAULT_IMAGE_ASPECT in allowed else allowed[0]), "default"


def resolve_video_aspect(asked: str | None, image: Path | None, allowed: tuple[str, ...], *, who: str) -> str:
    """Determine `--aspect` for `gflow video` (`16:9` or `9:16` only; refuses non-matching stills instead of cropping)."""
    if asked is not None:
        if asked not in allowed:
            raise SystemExit(f"{who}: --aspect-ratio {asked!r} is not a value Flow video takes "
                             f"({', '.join(allowed)}) — nothing was sent")
        return asked
    if image is not None:
        width, height = check_still_mime(image, flag="--image", who=who)
        ratio = width / height
        for candidate, target in (("16:9", 16 / 9), ("9:16", 9 / 16)):
            if candidate in allowed and abs(ratio - target) / target <= 0.06:
                return candidate
        raise SystemExit(
            f"{who}: Flow video takes {', '.join(allowed)} stills only, and {image.name} is {width}x{height}; "
            "frame it with `sprite-gen video-canvas --shape wide` (or `--shape tall`, or `video-set --shape wide`) "
            f"or pass --aspect-ratio {'|'.join(allowed)} — nothing was sent"
        )
    return "16:9" if "16:9" in allowed else allowed[0]


def _error_detail(payload: Any, fallback: str) -> tuple[str, str | None, str | None, str | None]:
    """Extract `(masked_reason, charged, next_action, job_id)` from a gflow RFC 9457 error or failed VideoResult."""
    if not isinstance(payload, dict):
        return _masked(fallback), None, None, None
    charged = str(payload["charged"]) if isinstance(payload.get("charged"), str) else None
    next_action = str(payload["next_action"]) if isinstance(payload.get("next_action"), str) else None

    job_id: str | None = None
    for key in ("media_id", "operation_id"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            job_id = val.strip()
            break
    if job_id is None and isinstance(payload.get("completed_media_ids"), list):
        for item in payload["completed_media_ids"]:
            if isinstance(item, str) and item.strip():
                job_id = item.strip()
                break

    pieces: list[str] = []
    for key in ("title", "detail", "error_message"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip() and val.strip() not in pieces:
            pieces.append(val.strip())
    reasons = payload.get("failure_reasons")
    if isinstance(reasons, list) and reasons:
        joined = ", ".join(str(r) for r in reasons if r)
        if joined:
            pieces.append(f"reasons=[{joined}]")
    raw_msg = " — ".join(pieces) if pieces else fallback
    lowered = (raw_msg + " " + str(payload.get("type") or "") + " " + str(payload.get("class") or "")).lower()
    if any(word in lowered for word in _POLICY_WORDS):
        return f"{refusal.CONTENT_POLICY} ({_masked(raw_msg)})", charged, next_action, job_id
    return _masked(raw_msg), charged, next_action, job_id


def _fail_gflow(who: str, rc: int, stdout: str, stderr: str) -> NoReturn:
    payload = _parse_json_stdout(stdout)
    reason, charged, next_action, _job_id = _error_detail(payload, stderr + "\n" + stdout)
    hint = ""
    cause: str | None = None
    if next_action == "reauth":
        hint = f"; {LOGIN_HINT}"
        cause = CAUSE_LOGIN
    elif next_action == "consent":
        hint = "; ask the account owner to accept Flow's one-time upload terms in Flow (`gflow auth accept-upload-terms`)"
    elif next_action == "wait" or any(w in reason.lower() for w in _QUOTA_WORDS):
        hint = "; wait for the Flow cooldown/credits or check `gflow credits list`"
        cause = CAUSE_USAGE
    line = f"{who}: gflow exited {rc}: {reason}{hint}"
    if cause is not None and charged not in ("yes", "maybe"):
        raise ProviderCannotRun(line, cause=cause, said=reason)
    raise SystemExit(line)


def _locate_saved_file(payload: dict[str, Any], staged: Path, scratch: Path, suffixes: tuple[str, ...]) -> Path | None:
    local = payload.get("local_path")
    if isinstance(local, str) and local.strip():
        candidate = Path(local.strip())
        if candidate.is_file():
            return candidate
    if staged.is_file():
        return staged
    for ext in suffixes:
        alt = staged.with_suffix(ext)
        if alt.is_file():
            return alt
    matches = sorted(p for p in scratch.iterdir() if p.is_file() and p.suffix.lower() in suffixes)
    return matches[0] if len(matches) == 1 else None


def draw_image(
    prompt: str,
    *,
    spec: ModelSpec,
    profile: str,
    refs: list[Path],
    aspect_ratio: str,
    aspect_ratio_source: str,
    workdir: Path,
    timeout: float = GEN_TIMEOUT_SECONDS,
    who: str,
    env: Mapping[str, str] | None = None,
) -> ImageRun:
    """Run one `gflow image t2i` or `gflow image i2i` generation and return its raw image bytes."""
    if len(refs) > spec.ref_cap:
        raise SystemExit(f"{who}: {spec.alias} takes at most {spec.ref_cap} --ref image(s), the layout guide included "
                         f"({len(refs)} given) — nothing was sent")
    for ref in refs:
        check_still_mime(ref, flag="--ref", who=who)

    project = _optional_env(PROJECT_ENV, who=who, env=env)
    cenv = child_env(env, lease_wait_seconds=max(600, int(timeout) * 2))
    binary = provider_binary(BINARY)

    with tempfile.TemporaryDirectory(prefix="gflow-img-", dir=workdir) as made:
        scratch = Path(made).resolve()
        staged = scratch / "out.png"
        sub = "i2i" if refs else "t2i"
        argv = [binary, "image", sub, prompt, "--model", spec.alias, "--aspect", aspect_ratio, "--count", "1",
                "--out-file", str(staged), "--profile", profile, "--json"]
        for ref in refs:
            argv += ["--ref", str(ref)]
        if project:
            argv += ["--project", project]

        with _PROFILE_LOCK:
            try:
                done = _spawn(argv, env=cenv, timeout=timeout + KILL_GRACE_SECONDS, cwd=scratch)
            except subprocess.TimeoutExpired:
                raise GenTimeoutError(f"{who}: no picture within {int(timeout)}s; gflow stopped (gen-timeout)") from None
            except OSError as exc:
                raise SystemExit(f"{who}: failed to run `{BINARY}` ({type(exc).__name__})") from None

        if done.returncode != 0:
            _fail_gflow(who, done.returncode, done.stdout, done.stderr)

        payload = _parse_json_stdout(done.stdout)
        if not isinstance(payload, dict):
            raise SystemExit(f"{who}: `gflow image {sub} --json` returned non-JSON stdout; nothing published")

        saved = _locate_saved_file(payload, staged, scratch, (".png", ".jpg", ".jpeg", ".webp"))
        if saved is None:
            raise SystemExit(f"{who}: `gflow image {sub}` exited 0 but wrote no image file; nothing published")
        data = saved.read_bytes()

    raw_warnings = payload.get("warnings")
    warnings = [w for w in raw_warnings if isinstance(w, dict)] if isinstance(raw_warnings, list) else []
    reported_model = payload.get("model_name_type")
    model_used = str(reported_model) if isinstance(reported_model, str) and reported_model.strip() else spec.alias
    media_id = str(payload["media_name"]) if isinstance(payload.get("media_name"), str) and payload["media_name"] else None
    project_id = str(payload["project_id"]) if isinstance(payload.get("project_id"), str) and payload["project_id"] else project
    route = str(payload["route"]) if isinstance(payload.get("route"), str) and payload["route"] else None
    return ImageRun(
        data=data,
        model=model_used,
        profile=profile,
        aspect_ratio=aspect_ratio,
        aspect_ratio_source=aspect_ratio_source,
        media_id=media_id,
        project_id=project_id,
        route=route,
        warnings=warnings,
    )


def validate_video_params(
    spec: ModelSpec,
    *,
    duration: int | None,
    resolution: str | None,
    generate_audio: bool | None,
    image: Path | None,
    last_frame: Path | None,
    references: list[Path],
    who: str,
) -> None:
    """Validate every video option and media combination against `spec` before touching Flow."""
    if generate_audio is not None:
        flag = "--audio" if generate_audio else "--no-audio"
        raise SystemExit(f"{who}: {flag} is not a setting `gflow video` takes; drop it — nothing was sent")
    if resolution is not None and resolution not in VIDEO_RESOLUTIONS:
        raise SystemExit(f"{who}: --resolution {resolution} is not a value Flow video takes "
                         f"({', '.join(VIDEO_RESOLUTIONS)}, or omit --resolution) — nothing was sent")
    if duration is not None:
        if spec.durations and duration not in spec.durations:
            allowed = ", ".join(str(d) for d in spec.durations)
            raise SystemExit(f"{who}: --duration {duration} is not a value {spec.alias} takes ({allowed}) "
                             "— nothing was sent")
        if spec.max_duration is not None and duration > spec.max_duration:
            raise SystemExit(f"{who}: --duration {duration} exceeds {spec.alias}'s maximum ({spec.max_duration}s) "
                             "— nothing was sent")
        cap = END_FRAME_DURATION_CAP.get(spec.name) or END_FRAME_DURATION_CAP.get(spec.alias)
        if last_frame is not None and cap is not None and duration > cap:
            raise SystemExit(f"{who}: {spec.alias} with --last-frame takes --duration at most {cap}s (got {duration}s) "
                             "— nothing was sent")

    if last_frame is not None and image is None:
        raise SystemExit(f"{who}: `gflow video` requires --image when --last-frame is given (`i2v --initial-frame` + "
                         "`--end-frame`) — nothing was sent")
    if references and (image is not None or last_frame is not None):
        raise SystemExit(f"{who}: `gflow video` takes either --image (with optional --last-frame) for `i2v`, or "
                         "--reference alone for `r2v`, not both together — nothing was sent")
    if references:
        if spec.ref_cap <= 0:
            raise SystemExit(f"{who}: {spec.alias} does not support --reference (`r2v`); choose another --model "
                             "(e.g. omni-1.2-flash or veo-lite) — nothing was sent")
        if len(references) > spec.ref_cap:
            raise SystemExit(f"{who}: {spec.alias} takes at most {spec.ref_cap} --reference image(s), "
                             f"got {len(references)} — nothing was sent")
        for ref in references:
            check_still_mime(ref, flag="--reference", who=who)
    if image is not None:
        check_still_mime(image, flag="--image", who=who)
    if last_frame is not None:
        check_still_mime(last_frame, flag="--last-frame", who=who)


def run_video(
    prompt: str,
    *,
    spec: ModelSpec,
    profile: str,
    aspect_ratio: str,
    duration: int | None,
    resolution: str | None,
    image: Path | None,
    last_frame: Path | None,
    references: list[Path],
    timeout: float,
    who: str,
    workdir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> VideoJob:
    """Run one `gflow video i2v` or `gflow video r2v` generation and return the MP4 bytes."""
    project = _optional_env(PROJECT_ENV, who=who, env=env)
    cenv = child_env(env, lease_wait_seconds=max(600, int(timeout)))
    binary = provider_binary(BINARY)
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="gflow-vid-", dir=workdir) as made:
        scratch = Path(made).resolve()
        staged = scratch / "clip.mp4"
        if references:
            argv = [binary, "video", "r2v", prompt]
            for ref in references:
                argv += ["--ref", str(ref)]
        else:
            assert image is not None
            argv = [binary, "video", "i2v", prompt, "--initial-frame", str(image)]
            if last_frame is not None:
                argv += ["--end-frame", str(last_frame)]

        argv += ["--model", spec.alias, "--aspect", aspect_ratio, "--out-file", str(staged), "--profile", profile,
                 "--json"]
        if duration is not None:
            argv += ["--duration", str(duration)]
        if resolution is not None:
            argv += ["--resolution", resolution]
        if project:
            argv += ["--project", project]

        with _PROFILE_LOCK:
            try:
                done = _spawn(argv, env=cenv, timeout=timeout + KILL_GRACE_SECONDS, cwd=scratch)
            except subprocess.TimeoutExpired:
                raise SystemExit(
                    f"{who}: `gflow video` timed out after {int(timeout)}s; Flow may still finish and bill the "
                    "submitted generation — check `gflow data list videos` before re-running"
                ) from None
            except OSError as exc:
                raise SystemExit(f"{who}: failed to run `{BINARY}` ({type(exc).__name__})") from None

        elapsed = time.monotonic() - started
        payload = _parse_json_stdout(done.stdout)

        failed_result = (isinstance(payload, dict)
                         and (payload.get("status") == "fail" or payload.get("succeeded") is False))
        if done.returncode != 0 or failed_result:
            reason, charged, next_action, job_id = _error_detail(payload, done.stderr + "\n" + done.stdout)
            if job_id and (charged in ("yes", "maybe") or next_action == "reconcile"):
                status = (payload.get("generation_status") or payload.get("status") or "unfinished"
                          if isinstance(payload, dict) else "unfinished")
                raise JobUnfinished(
                    f"{who}: Flow video {job_id} did not finish ({reason})",
                    job_id=job_id,
                    status=status,
                    transport=TRANSPORT_CLI,
                    polls=1,
                    elapsed_seconds=elapsed,
                    made=charged == "yes",
                    error=reason,
                    said=f"did not finish ({reason})",
                )
            if done.returncode != 0:
                _fail_gflow(who, done.returncode, done.stdout, done.stderr)
            raise SystemExit(f"{who}: Flow video generation failed: {reason}")

        if not isinstance(payload, dict):
            raise SystemExit(f"{who}: `gflow video --json` returned non-JSON stdout; nothing published")

        job_id = str(payload.get("media_id") or payload.get("operation_id") or "").strip() or "unknown"
        saved = _locate_saved_file(payload, staged, scratch, (".mp4",))
        if saved is None:
            if job_id != "unknown":
                raise JobUnfinished(
                    f"{who}: Flow video {job_id} finished without a local mp4 file",
                    job_id=job_id,
                    status=DONE,
                    transport=TRANSPORT_CLI,
                    polls=1,
                    elapsed_seconds=elapsed,
                    made=True,
                    error="local_path missing after completion",
                    said="finished without a local mp4 file",
                )
            raise SystemExit(f"{who}: `gflow video` exited 0 without writing an mp4 file; nothing published")
        data = saved.read_bytes()

    reported_model = payload.get("model")
    model_used = str(reported_model) if isinstance(reported_model, str) and reported_model.strip() else spec.alias
    route = str(payload["route"]) if isinstance(payload.get("route"), str) and payload["route"] else None
    return VideoJob(
        id=job_id,
        model=model_used,
        transport=TRANSPORT_CLI,
        data=data,
        profile=profile,
        aspect_ratio=aspect_ratio,
        polls=1,
        elapsed_seconds=elapsed,
        route=route,
    )


def resume_video(
    request_id: str,
    *,
    profile: str,
    timeout: float,
    who: str,
    workdir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> VideoJob:
    """Recover an already-generated Flow video clip by its `media_id` via `gflow download` (zero credits)."""
    cenv = child_env(env, lease_wait_seconds=max(600, int(timeout)))
    binary = provider_binary(BINARY)
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="gflow-dl-", dir=workdir) as made:
        scratch = Path(made).resolve()
        argv = [binary, "download", "--out", str(scratch), "--profile", profile, "--json", request_id]
        with _PROFILE_LOCK:
            try:
                done = _spawn(argv, env=cenv, timeout=timeout + KILL_GRACE_SECONDS, cwd=scratch)
            except subprocess.TimeoutExpired:
                raise JobUnfinished(
                    f"{who}: `gflow download {request_id}` timed out after {int(timeout)}s",
                    job_id=request_id,
                    status="download_timeout",
                    transport=TRANSPORT_CLI,
                    polls=1,
                    elapsed_seconds=time.monotonic() - started,
                    made=True,
                    error="download timed out",
                    said=f"timed out while downloading ({int(timeout)}s)",
                ) from None
            except OSError as exc:
                raise SystemExit(f"{who}: failed to run `{BINARY}` ({type(exc).__name__})") from None

        elapsed = time.monotonic() - started
        payload = _parse_json_stdout(done.stdout)
        if done.returncode != 0:
            reason, charged, next_action, _ = _error_detail(payload, done.stderr + "\n" + done.stdout)
            if next_action in ("retry", "retry_after", "wait", "reconcile") or charged in ("yes", "maybe"):
                raise JobUnfinished(
                    f"{who}: `gflow download {request_id}` did not finish ({reason})",
                    job_id=request_id,
                    status="download_failed",
                    transport=TRANSPORT_CLI,
                    polls=1,
                    elapsed_seconds=elapsed,
                    made=True,
                    error=reason,
                    said=f" could not be downloaded yet ({reason})",
                )
            _fail_gflow(who, done.returncode, done.stdout, done.stderr)

        payload_dict = payload if isinstance(payload, dict) else {}
        saved = _locate_saved_file(payload_dict, scratch / f"{request_id}.mp4", scratch, (".mp4",))
        if saved is None:
            raise JobUnfinished(
                f"{who}: `gflow download {request_id}` exited 0 without writing an mp4 file",
                job_id=request_id,
                status="download_missing",
                transport=TRANSPORT_CLI,
                polls=1,
                elapsed_seconds=elapsed,
                made=True,
                error="downloaded mp4 missing",
                said="finished without writing an mp4 file",
            )
        data = saved.read_bytes()

    reported_model = payload_dict.get("model")
    model_used = str(reported_model) if isinstance(reported_model, str) and reported_model.strip() else None
    return VideoJob(
        id=request_id,
        model=model_used or "",
        transport=TRANSPORT_CLI,
        data=data,
        profile=profile,
        aspect_ratio="",
        polls=1,
        elapsed_seconds=elapsed,
    )
