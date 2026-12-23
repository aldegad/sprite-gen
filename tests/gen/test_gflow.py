# SPDX-License-Identifier: Apache-2.0
"""The `gflow` image and video provider (docs/gen.md "Google Flow", docs/video.md "Google Flow"), offline.

`gflow` (`gflow-cli`) runs on the person's own Google Flow session (`gflow auth list --json` + `gflow auth status`),
validates models, aspect ratios, durations and reference caps against `gflow models list --json` before submitting
anything, publishes JPEG/PNG image results as verified PNGs (`base.publish_png`) and `ftyp`-checked MP4 clips, and
recovers billed-but-undownloaded clips via `gflow download` (`video-resume --provider gflow`).

Nothing here runs the real `gflow` binary or reaches the network.
"""
from __future__ import annotations

import io
import json
import subprocess
import urllib.request
from pathlib import Path
from typing import Any, Mapping

import pytest
from PIL import Image

from sprite_gen import cli, gen
from sprite_gen.gen import gen_set, gflow, video
from sprite_gen.gen import logo as logo_mod
from sprite_gen.gen.base import CAUSE_LOGIN, CAUSE_USAGE, LOGINS_ENV, PROVIDER_GFLOW, GenTimeoutError, ProviderCannotRun
from sprite_gen.gen.gflow_provider import GflowProvider
from sprite_gen.video import batch as batch_mod
from sprite_gen.workflow import capabilities
from sprite_gen.workflow.access import probe_access
from sprite_gen.workflow.catalog import GUIDED_PROVIDERS, PROVIDER_LABELS

EMAIL = "person@example.test"
SIGNED_URL = "https://storage.googleapis.com/flow-private/media.jpg?X-Goog-Signature=secret123"
MEDIA_IMG = "840446e9-ddc8-4656-ad36-207361869c7b"
MEDIA_VID = "9f1ac4a7-af99-4adc-96c0-95e56f204907"
PROJECT_ID = "b5375d21-b0bf-4fba-848b-3b7b921c7f74"
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64

CATALOG = {
    "image": {
        "models": [
            {"name": "NARWHAL", "aliases": ["nano2", "nano21"], "ref_cap": 10, "default": True},
            {"name": "GEM_PIX_2", "aliases": ["nano-pro"], "ref_cap": 10, "default": False},
            {"name": "HARBOR_SEAL", "aliases": ["nano2-lite"], "ref_cap": 3, "default": False},
        ],
        "aspects": [
            {"ratio": "9:16", "wire": "IMAGE_ASPECT_RATIO_PORTRAIT"},
            {"ratio": "16:9", "wire": "IMAGE_ASPECT_RATIO_LANDSCAPE"},
            {"ratio": "1:1", "wire": "IMAGE_ASPECT_RATIO_SQUARE"},
            {"ratio": "4:3", "wire": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE"},
            {"ratio": "3:4", "wire": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR"},
        ],
    },
    "video": {
        "models": [
            {"name": "omni_1_2_flash", "aliases": ["omni-1.2-flash", "omni-1.2"], "ref_cap": 7,
             "max_duration": 15, "durations": list(range(3, 16))},
            {"name": "veo_3_1_lite", "aliases": ["veo-lite"], "ref_cap": 3, "max_duration": 8, "durations": [4, 6, 8]},
            {"name": "veo_3_1_quality", "aliases": ["veo-quality"], "ref_cap": 0, "max_duration": 8,
             "durations": [4, 6, 8]},
        ],
        "aspects": [
            {"ratio": "9:16", "wire": "VIDEO_ASPECT_RATIO_PORTRAIT"},
            {"ratio": "16:9", "wire": "VIDEO_ASPECT_RATIO_LANDSCAPE"},
        ],
    },
}


def _picture(fmt: str = "JPEG", size: tuple[int, int] = (64, 64), bg: tuple[int, int, int] = (255, 0, 255)) -> bytes:
    image = Image.new("RGB", size, bg)
    w, h = size
    image.paste((20, 90, 200), (w // 4, h // 4, 3 * w // 4, 3 * h // 4))
    buf = io.BytesIO()
    image.save(buf, format=fmt, **({"quality": 96, "subsampling": 0} if fmt == "JPEG" else {}))
    return buf.getvalue()


def _still(tmp_path: Path, name: str = "still.png", size: tuple[int, int] = (160, 90)) -> Path:
    path = tmp_path / name
    Image.new("RGB", size, (0, 255, 0)).save(path)
    return path


class FakeGflow:
    """Fake `gflow` CLI matching `gflow 0.117.0` `--json` envelopes and exit codes."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.calls: list[list[str]] = []
        self.env: dict[str, str] = {}
        self.missing_binary = False
        self.profiles: list[dict[str, Any]] = [
            {"name": "primary", "google_account": EMAIL, "is_default": True, "cookies_present": True,
             "profile_dir": str(home / "gflow" / "profile_primary")}
        ]
        self.status_rc = 0
        self.status_err = ""
        self.catalog: dict[str, Any] = CATALOG
        self.image_bytes = _picture("JPEG")
        self.image_writes_jpg_extension = True  # gflow writes foo.jpg even when --out-file foo.png is passed
        self.image_rc = 0
        self.image_payload_override: dict[str, Any] | None = None
        self.image_stderr = ""
        self.image_timeout = False
        self.video_bytes = MP4
        self.video_rc = 0
        self.video_payload_override: dict[str, Any] | None = None
        self.video_stderr = ""
        self.download_bytes = MP4
        self.download_rc = 0
        self.download_payload_override: dict[str, Any] | None = None

    def __call__(self, argv: list[str], *, env: Mapping[str, str], timeout: float, cwd: Path | None = None):
        if self.missing_binary:
            raise FileNotFoundError(argv[0])
        assert "gflow" in Path(argv[0]).stem.lower(), argv
        args = argv[1:]
        self.calls.append(args)
        self.env = dict(env)

        if args == ["models", "list", "--json"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.catalog), "")

        if args == ["auth", "list", "--json"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.profiles), "")

        if args[:2] == ["auth", "status"]:
            return subprocess.CompletedProcess(argv, self.status_rc, "",
                                               self.status_err or (f"expired for {EMAIL}" if self.status_rc else ""))

        if args[0] == "image" and args[1] in ("t2i", "i2i"):
            if self.image_timeout:
                raise subprocess.TimeoutExpired(argv, timeout)
            if self.image_rc != 0:
                body = json.dumps(self.image_payload_override) if self.image_payload_override else ""
                return subprocess.CompletedProcess(argv, self.image_rc, body, self.image_stderr)
            out_idx = args.index("--out-file") + 1
            requested = Path(args[out_idx])
            written = requested.with_suffix(".jpg") if self.image_writes_jpg_extension else requested
            written.write_bytes(self.image_bytes)
            payload = self.image_payload_override or {
                "media_name": MEDIA_IMG,
                "prompt": args[2],
                "model_name_type": None,  # flow.google.com returns null here
                "aspect_ratio": args[args.index("--aspect") + 1],
                "fife_url": SIGNED_URL,
                "is_signed_url": True,
                "local_path": str(written),
                "route": "direct",
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

        if args[0] == "video" and args[1] in ("i2v", "r2v", "t2v"):
            if self.video_rc != 0 or (self.video_payload_override and self.video_payload_override.get("status") == "fail"):
                body = json.dumps(self.video_payload_override) if self.video_payload_override else ""
                return subprocess.CompletedProcess(argv, self.video_rc, body, self.video_stderr)
            out_idx = args.index("--out-file") + 1
            written = Path(args[out_idx])
            written.write_bytes(self.video_bytes)
            payload = self.video_payload_override or {
                "status": "ok",
                "command": f"video.{args[1]}",
                "media_id": MEDIA_VID,
                "generation_status": "MEDIA_GENERATION_STATUS_SUCCESSFUL",
                "succeeded": True,
                "local_path": str(written),
                "model": args[args.index("--model") + 1],
                "aspect": args[args.index("--aspect") + 1],
                "route": "direct",
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

        if args[0] == "download":
            if self.download_rc != 0:
                body = json.dumps(self.download_payload_override) if self.download_payload_override else ""
                return subprocess.CompletedProcess(argv, self.download_rc, body, "")
            out_dir = Path(args[args.index("--out") + 1])
            media_id = args[-1]
            written = out_dir / f"{media_id}.mp4"
            written.write_bytes(self.download_bytes)
            payload = self.download_payload_override or {"media_id": media_id, "local_path": str(written)}
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

        pytest.fail(f"unexpected gflow invocation: {args}")


@pytest.fixture
def gf(monkeypatch, tmp_path):
    for var in (LOGINS_ENV, gflow.PROFILE_ENV, gflow.PROJECT_ENV, "GFLOW_CLI_LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    fake = FakeGflow(home)
    monkeypatch.setattr(gflow, "_spawn", fake)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("gflow sends no direct HTTP from sprite-gen"))
    return fake


# --- Image generation (`gen --provider gflow`) ---------------------------------------------------------------------


def test_gen_t2i_converts_gflow_jpeg_to_verified_png_and_strips_signed_urls(gf, tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_CLI_LLM_API_KEY", "sk-should-not-leak")
    result = gen.generate_image("gflow", "a song dynasty spearman", tmp_path / "out.png")
    assert gf.calls[0] == ["models", "list", "--json"]
    assert gf.calls[1] == ["auth", "list", "--json"]
    assert gf.calls[2] == ["auth", "status", "--profile", "primary"]
    img_call = gf.calls[3]
    assert img_call[:3] == ["image", "t2i", "a song dynasty spearman"]
    assert "--model" in img_call and img_call[img_call.index("--model") + 1] == "nano2"
    assert "--aspect" in img_call and img_call[img_call.index("--aspect") + 1] == "1:1"
    assert "GFLOW_CLI_LLM_API_KEY" not in gf.env
    assert int(gf.env[gflow.LEASE_WAIT_ENV]) >= 600

    with Image.open(result.out) as im:
        assert im.format == "PNG" and im.size == (64, 64)
    report = result.to_dict()
    assert report["provider"] == PROVIDER_GFLOW and report["model"] == "nano2"
    assert report["extra"]["auth_source"] == "gflow-login"
    assert report["extra"]["transport"] == "gflow-cli"
    assert report["extra"]["aspect_ratio"] == "1:1" and report["extra"]["aspect_ratio_source"] == "default"
    assert report["extra"]["media_id"] == MEDIA_IMG
    serialized = json.dumps(report)
    assert SIGNED_URL not in serialized and "X-Goog-Signature" not in serialized and EMAIL not in serialized


def test_gen_i2i_infers_wide_aspect_from_row_layout_guide_and_keys_chroma(gf, tmp_path, monkeypatch):
    monkeypatch.setenv(gflow.PROJECT_ENV, PROJECT_ID)
    base_ref = _still(tmp_path, "base.png", (64, 64))
    row_guide = _still(tmp_path, "guide.png", (512, 128))
    gf.image_bytes = _picture("JPEG", (160, 90), bg=(255, 0, 255))
    result = gen.generate_image("gflow", "4-frame walk strip on #FF00FF", tmp_path / "keyed.png",
                                refs=[base_ref, row_guide], model="GEM_PIX_2", transparent=True)
    img_call = gf.calls[3]
    assert img_call[:2] == ["image", "i2i"]
    assert img_call[img_call.index("--model") + 1] == "nano-pro"
    assert img_call[img_call.index("--aspect") + 1] == "16:9"
    assert img_call[img_call.index("--project") + 1] == PROJECT_ID
    refs_passed = [img_call[i + 1] for i, tok in enumerate(img_call) if tok == "--ref"]
    assert refs_passed == [str(base_ref.resolve()), str(row_guide.resolve())]
    assert result.transparent is True and result.alpha["strategy"] == "chroma"
    assert result.extra["aspect_ratio_source"] == "reference"


@pytest.mark.parametrize("kwargs, match", [
    ({"quality": "high"}, "--quality is not a setting"),
    ({"resolution": "2k"}, "--resolution is not a setting"),
    ({"transparent": True, "alpha_mode": "native"}, "not a capability of provider 'gflow'"),
    ({"aspect_ratio": "21:9"}, "unsupported --aspect-ratio '21:9'"),
    ({"model": "omni-1.2-flash"}, "is a video model, not an image model"),
    ({"model": "no-such-model"}, "unknown Flow image --model"),
])
def test_gen_refuses_unsupported_flags_before_touching_flow(gf, tmp_path, kwargs, match):
    with pytest.raises(SystemExit, match=match):
        gen.generate_image("gflow", "a knight", tmp_path / "out.png", **kwargs)
    assert not any(call[0] == "image" for call in gf.calls)


def test_gen_refuses_over_cap_references_and_facing_vision_check(gf, tmp_path):
    refs = [_still(tmp_path, f"r{i}.png") for i in range(4)]
    with pytest.raises(SystemExit, match="nano2-lite takes at most 3 --ref"):
        gen.generate_image("gflow", "edit", tmp_path / "out.png", refs=refs, model="nano2-lite")
    with pytest.raises(SystemExit, match="vision call"):
        gen.generate_image("gflow", "edit", tmp_path / "out.png", refs=refs[:1], facing="right")
    with pytest.raises(SystemExit, match="no vision call"):
        GflowProvider().inspect_facing(refs[0], tmp_path)


def test_gen_timeout_raises_gen_timeout_error(gf, tmp_path):
    gf.image_timeout = True
    with pytest.raises(GenTimeoutError, match="gen-timeout"):
        gen.generate_image("gflow", "slow", tmp_path / "out.png")


# --- Login & credential gates --------------------------------------------------------------------------------------


def test_logins_off_refuses_without_spawning_gflow(gf, tmp_path, monkeypatch):
    monkeypatch.setenv(LOGINS_ENV, "off")
    with pytest.raises(SystemExit, match=r"SPRITE_GEN_LOGINS=off"):
        gen.generate_image("gflow", "a knight", tmp_path / "out.png")
    assert gf.calls == []


def test_missing_binary_and_inactive_sessions_fail_with_actionable_prescriptions(gf, tmp_path, monkeypatch):
    gf.missing_binary = True
    with pytest.raises(SystemExit, match="install gflow-cli"):
        gen.generate_image("gflow", "a knight", tmp_path / "out.png")

    gf.missing_binary = False
    gf.profiles = []
    with pytest.raises(SystemExit, match="no signed-in profile"):
        gen.generate_image("gflow", "a knight", tmp_path / "out.png")

    gf.profiles = [
        {"name": "a", "is_default": False, "cookies_present": True},
        {"name": "b", "is_default": False, "cookies_present": True},
    ]
    with pytest.raises(SystemExit, match="multiple profiles"):
        gen.generate_image("gflow", "a knight", tmp_path / "out.png")

    monkeypatch.setenv(gflow.PROFILE_ENV, "b")
    gf.profiles[1]["cookies_present"] = False
    with pytest.raises(SystemExit, match="no saved session"):
        gen.generate_image("gflow", "a knight", tmp_path / "out.png")

    gf.profiles[1]["cookies_present"] = True
    gf.status_rc = 1
    with pytest.raises(SystemExit) as refused:
        gen.generate_image("gflow", "a knight", tmp_path / "out.png")
    assert "gflow auth renew" in str(refused.value) and EMAIL not in str(refused.value)


# --- Video generation & zero-cost resume (`video` / `video-resume --provider gflow`) -------------------------------


def _vreq(tmp_path: Path, **overrides) -> video.VideoRequest:
    defaults: dict[str, Any] = {
        "image": None,
        "prompt": "walks right",
        "out": tmp_path / "c.mp4",
        "provider": "gflow",
        "model": None,
        "duration": None,
        "resolution": None,
    }
    return video.VideoRequest(**{**defaults, **overrides})


def test_video_i2v_pins_start_and_end_frame_and_publishes_verified_mp4(gf, tmp_path):
    start = _still(tmp_path, "start.png", (160, 90))
    end = _still(tmp_path, "end.png", (160, 90))
    rc = cli.main(["video", "--provider", "gflow", "--image", str(start), "--last-frame", str(end),
                   "--prompt", "swings halberd and returns", "--duration", "4", "--resolution", "720p",
                   "--out", str(tmp_path / "c.mp4"), "--report", str(tmp_path / "c.json")])
    assert rc == 0
    vcall = gf.calls[-1]
    assert vcall[:3] == ["video", "i2v", "swings halberd and returns"]
    assert vcall[vcall.index("--initial-frame") + 1] == str(start.resolve())
    assert vcall[vcall.index("--end-frame") + 1] == str(end.resolve())
    assert vcall[vcall.index("--model") + 1] == "omni-1.2-flash"
    assert vcall[vcall.index("--aspect") + 1] == "16:9"
    assert vcall[vcall.index("--duration") + 1] == "4"
    assert vcall[vcall.index("--resolution") + 1] == "720p"
    assert (tmp_path / "c.mp4").read_bytes() == MP4
    rep = json.loads((tmp_path / "c.json").read_text(encoding="utf-8"))
    assert rep["provider"] == "gflow" and rep["auth_source"] == "gflow-login" and rep["request_id"] == MEDIA_VID


def test_video_r2v_and_pre_submit_refusals(gf, tmp_path):
    ref = _still(tmp_path, "ref.png", (160, 90))
    res = video.generate_video(_vreq(tmp_path, reference_images=[ref], out=tmp_path / "r2v.mp4"))
    assert gf.calls[-1][:2] == ["video", "r2v"] and res.out.is_file()

    square = _still(tmp_path, "sq.png", (128, 128))
    with pytest.raises(SystemExit, match="video-canvas --shape wide"):
        video.generate_video(_vreq(tmp_path, image=square, out=tmp_path / "sq.mp4"))
    with pytest.raises(SystemExit, match="--duration 3 is not a value veo-lite takes"):
        video.generate_video(_vreq(tmp_path, image=ref, out=tmp_path / "d.mp4", model="veo-lite", duration=3))
    with pytest.raises(SystemExit, match="at most 10s"):
        video.generate_video(_vreq(tmp_path, image=ref, last_frame=ref, out=tmp_path / "cap.mp4", duration=12))
    with pytest.raises(SystemExit, match="--resolution 1080p"):
        video.generate_video(_vreq(tmp_path, image=ref, out=tmp_path / "r.mp4", resolution="1080p"))
    with pytest.raises(SystemExit, match="--audio"):
        video.generate_video(_vreq(tmp_path, image=ref, out=tmp_path / "a.mp4", generate_audio=True))
    with pytest.raises(SystemExit, match="does not support --reference"):
        video.generate_video(_vreq(tmp_path, reference_images=[ref], out=tmp_path / "q.mp4", model="veo-quality"))


def test_billed_failure_raises_unfinished_and_video_resume_recovers_via_gflow_download(gf, tmp_path):
    start = _still(tmp_path, "start.png", (160, 90))
    gf.video_rc = 6
    gf.video_payload_override = {
        "title": "MediaDownloadError",
        "detail": "signed download failed after generation completed",
        "charged": "yes",
        "next_action": "reconcile",
        "operation_id": MEDIA_VID,
    }
    with pytest.raises(video.GenerationUnfinished) as unfinished:
        video.generate_video(_vreq(tmp_path, image=start))
    assert unfinished.value.request_id == MEDIA_VID
    assert "--provider gflow" in str(unfinished.value) and MEDIA_VID in str(unfinished.value)

    recovered = video.resume_video(video.ResumeRequest(request_id=MEDIA_VID, out=tmp_path / "c.mp4", provider="gflow"))
    assert gf.calls[-1][:2] == ["download", "--out"] and gf.calls[-1][-1] == MEDIA_VID
    assert recovered.out.read_bytes() == MP4 and recovered.provider == "gflow"


@pytest.mark.parametrize("verb", ["video-extend", "video-edit"])
def test_extend_and_edit_refuse_gflow_naming_video(gf, tmp_path, verb):
    with pytest.raises(SystemExit, match="Grok Imagine only"):
        cli.main([verb, "--provider", "gflow", "--video", str(tmp_path / "in.mp4"), "--prompt", "more",
                  "--out", str(tmp_path / "out.mp4")])
    assert gf.calls == []


# --- Capabilities, batch serialization & subscription invariants ---------------------------------------------------


def test_capabilities_and_subscription_registration(monkeypatch):
    doc = capabilities.document()
    verbs = doc["verbs"]
    for verb in ("gen", "gen-set", "logo", "video", "video-resume"):
        choices = next(a for a in verbs[verb]["args"] if a["name"] == "--provider")["choices"]
        assert "gflow" in choices, verb
    vset_choices = next(a for a in verbs["video-set"]["args"] if a["name"] == "--video-provider")["choices"]
    assert "gflow" in vset_choices
    assert "gflow" not in doc["providers"]  # runs on its own CLI login, no HTTP API key of sprite-gen's
    assert logo_mod.route_of(gflow.AUTH_SOURCE_LOGIN) == "subscription"
    assert PROVIDER_GFLOW in PROVIDER_LABELS and PROVIDER_GFLOW not in GUIDED_PROVIDERS
    assert gen.HARD_DEFAULT_PROVIDER == "codex"
    monkeypatch.setenv(gen.DEFAULT_PROVIDER_ENV, "gflow")
    assert gen.resolve_default_provider() == ("gflow", None)


def test_gen_refuses_size_and_mask_before_calling_gflow(gf, tmp_path):
    ref = _still(tmp_path, "base.png", (64, 64))
    mask = tmp_path / "mask.png"
    Image.new("L", (64, 64), 255).save(mask)
    with pytest.raises(SystemExit, match=r"--size is an exact gpt-image size"):
        gen.generate_image("gflow", "a knight", tmp_path / "sized.png", size="1024x1024")
    with pytest.raises(SystemExit, match=r"gflow has no way to take a --mask"):
        gen.generate_image("gflow", "a knight", tmp_path / "masked.png", refs=[ref], mask=mask)
    assert gf.calls == []


def test_provider_cannot_run_and_plain_system_exit_contract(gf, tmp_path, monkeypatch):
    def _assert_cannot_run(call, expected_cause: str) -> None:
        with pytest.raises(ProviderCannotRun) as refused:
            call()
        assert refused.value.cause == expected_cause and refused.value.said

    monkeypatch.setenv(LOGINS_ENV, "off")
    _assert_cannot_run(lambda: gflow.verify_login(who="gflow"), CAUSE_LOGIN)
    _assert_cannot_run(lambda: gflow.catalog(who="gflow"), CAUSE_LOGIN)
    monkeypatch.delenv(LOGINS_ENV, raising=False)

    gf.missing_binary = True
    _assert_cannot_run(lambda: gflow.verify_login(who="gflow"), CAUSE_LOGIN)
    _assert_cannot_run(lambda: gflow.catalog(who="gflow"), CAUSE_LOGIN)
    gf.missing_binary = False

    gf.profiles = []
    _assert_cannot_run(lambda: gflow.verify_login(who="gflow"), CAUSE_LOGIN)

    gf.profiles = [{"name": "primary", "is_default": True, "cookies_present": False}]
    _assert_cannot_run(lambda: gflow.verify_login(who="gflow"), CAUSE_LOGIN)

    gf.profiles = [{"name": "primary", "is_default": True, "cookies_present": True}]
    gf.status_rc = 1
    _assert_cannot_run(lambda: gflow.verify_login(who="gflow"), CAUSE_LOGIN)

    reauth = json.dumps({"title": "AuthExpired", "detail": "session expired", "next_action": "reauth"})
    _assert_cannot_run(lambda: gflow._fail_gflow("gflow-gen", 3, reauth, ""), CAUSE_LOGIN)

    wait = json.dumps({"title": "Cooldown", "detail": "try later", "next_action": "wait"})
    _assert_cannot_run(lambda: gflow._fail_gflow("gflow-gen", 4, wait, ""), CAUSE_USAGE)

    quota = json.dumps({"title": "QuotaExceeded", "detail": "insufficient credits", "charged": "no"})
    _assert_cannot_run(lambda: gflow._fail_gflow("gflow-gen", 5, quota, ""), CAUSE_USAGE)

    policy = json.dumps({"title": "Safety", "detail": "policy violation"})
    with pytest.raises(SystemExit) as refused_policy:
        gflow._fail_gflow("gflow-gen", 6, policy, "")
    assert not isinstance(refused_policy.value, ProviderCannotRun)

    charged = json.dumps({"title": "QuotaExceeded", "detail": "insufficient credits", "charged": "yes"})
    with pytest.raises(SystemExit) as refused_charged:
        gflow._fail_gflow("gflow-gen", 7, charged, "")
    assert not isinstance(refused_charged.value, ProviderCannotRun)


def test_probe_access_checks_login_without_drawing(gf, monkeypatch):
    ready = probe_access("gflow")
    assert ready["login"] == "ready" and ready["billing"] == "subscription" and ready["subscription"] == "unknown"
    assert gf.calls == [["auth", "list", "--json"], ["auth", "status", "--profile", "primary"]]

    gf.calls.clear()
    monkeypatch.setenv(LOGINS_ENV, "off")
    off = probe_access("gflow")
    assert off["login"] == "unavailable" and "SPRITE_GEN_LOGINS=off" in off["reason"]
    assert gf.calls == []

    monkeypatch.delenv(LOGINS_ENV, raising=False)
    gf.status_rc = 1
    expired = probe_access("gflow")
    assert expired["login"] == "unavailable" and "not active" in expired["reason"]


def test_provider_order_switches_into_and_past_gflow(gf, tmp_path, monkeypatch):
    monkeypatch.delenv(gen.DEFAULT_PROVIDER_ENV, raising=False)
    monkeypatch.delenv(gen.CODEX_UNAVAILABLE_ENV, raising=False)
    monkeypatch.setattr(gen, "_codex_available", lambda: (False, "not signed in"))
    monkeypatch.setenv(gen.PROVIDER_ORDER_ENV, "codex,gflow")

    report_path = tmp_path / "order.json"
    assert gen.run(prompt="a song dynasty spearman", out=tmp_path / "order.png", report=report_path) == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["provider"] == PROVIDER_GFLOW
    assert report["provider_resolved_from"] == "fallback-from-codex"
    assert any(call[:2] == ["image", "t2i"] for call in gf.calls)

    # When gflow itself cannot run, an order advances to the next provider.
    gf.status_rc = 1
    called: list[str] = []

    class GrokPainter:
        name = "grok"
        transparency = "chroma"

        def generate(self, request, workdir):
            called.append(self.name)
            Image.new("RGB", (8, 8), (20, 90, 200)).save(request.raw)
            from sprite_gen.gen.base import ProviderRun
            return ProviderRun(provider=self.name, elapsed_seconds=0.1, model=request.model)

    real_make = gen._make_provider
    monkeypatch.setattr(gen, "_make_provider",
                        lambda name, *, keep_session: GrokPainter() if name == "grok" else real_make(name, keep_session=keep_session))
    monkeypatch.setenv(gen.PROVIDER_ORDER_ENV, "gflow,grok")
    next_report = tmp_path / "next.json"
    assert gen.run(prompt="a knight", out=tmp_path / "next.png", report=next_report) == 0
    assert called == ["grok"]
    parsed_next = json.loads(next_report.read_text(encoding="utf-8"))
    assert parsed_next["provider"] == "grok" and parsed_next["provider_resolved_from"] == "fallback-from-gflow"


def test_gen_set_serializes_gflow_workers_from_provider_order(tmp_path, monkeypatch):
    import threading
    import time as time_mod

    monkeypatch.delenv(gen.DEFAULT_PROVIDER_ENV, raising=False)
    monkeypatch.setenv(gen.PROVIDER_ORDER_ENV, "codex,gflow")
    run_dir = tmp_path / "run-order"
    (run_dir / "prompts").mkdir(parents=True)
    (run_dir / "references" / "layout-guides").mkdir(parents=True)
    Image.new("RGB", (64, 64), (255, 0, 255)).save(run_dir / "base-source.png")
    states = {s: {"frames": 4, "fps": 6, "loop": True, "action": s} for s in ("idle", "walk", "jump")}
    (run_dir / "sprite-request.json").write_text(json.dumps({
        "character_id": "hero",
        "base_image": "base-source.png",
        "states": states,
    }), encoding="utf-8")
    for s in states:
        (run_dir / "prompts" / f"{s}.txt").write_text(f"draw {s}", encoding="utf-8")
        Image.new("RGB", (256, 64), (128, 128, 128)).save(run_dir / "references" / "layout-guides" / f"{s}.png")

    active = 0
    peak = 0
    lock = threading.Lock()

    def runner(prompt_file: Path, out: Path, refs: list[Path], report: Path, *, provider, model, log) -> int:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time_mod.sleep(0.03)
        Image.new("RGB", (256, 64), (255, 0, 255)).save(out)
        report.write_text(json.dumps({"provider": "gflow", "provider_resolved_from": "fallback-from-codex"}),
                          encoding="utf-8")
        log.write_text("ok\n", encoding="utf-8")
        with lock:
            active -= 1
        return 0

    payload = gen_set.run_set(run_dir=run_dir, states=None, provider=None, model=None, concurrency=6, force=False,
                              gen_runner=runner)
    assert payload["ok"] == 3 and peak == 1


def test_gen_set_serializes_gflow_workers(tmp_path):
    import threading
    import time as time_mod

    run_dir = tmp_path / "run"
    (run_dir / "prompts").mkdir(parents=True)
    (run_dir / "references" / "layout-guides").mkdir(parents=True)
    Image.new("RGB", (64, 64), (255, 0, 255)).save(run_dir / "base-source.png")
    states = {s: {"frames": 4, "fps": 6, "loop": True, "action": s} for s in ("idle", "walk", "jump")}
    (run_dir / "sprite-request.json").write_text(json.dumps({
        "character_id": "hero",
        "base_image": "base-source.png",
        "states": states,
    }), encoding="utf-8")
    for s in states:
        (run_dir / "prompts" / f"{s}.txt").write_text(f"draw {s}", encoding="utf-8")
        Image.new("RGB", (256, 64), (128, 128, 128)).save(run_dir / "references" / "layout-guides" / f"{s}.png")

    active = 0
    peak = 0
    lock = threading.Lock()

    def runner(prompt_file: Path, out: Path, refs: list[Path], report: Path, *, provider, model, log) -> int:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time_mod.sleep(0.03)
        Image.new("RGB", (256, 64), (255, 0, 255)).save(out)
        report.write_text(json.dumps({"provider": provider, "provider_resolved_from": "explicit"}), encoding="utf-8")
        log.write_text("ok\n", encoding="utf-8")
        with lock:
            active -= 1
        return 0

    payload = gen_set.run_set(run_dir=run_dir, states=None, provider="gflow", model=None, concurrency=6, force=False,
                              gen_runner=runner)
    assert payload["ok"] == 3 and peak == 1


def test_video_set_hands_gflow_to_clips_and_serializes_workers(monkeypatch, tmp_path):
    import threading
    import time as time_mod
    from sprite_gen.video import batch as batch_mod

    seen_cmds: list[list[str]] = []
    monkeypatch.setattr(batch_mod, "run_logged", lambda cmd, log: seen_cmds.append(cmd) or 0)
    still = _still(tmp_path)
    batch_mod.run_video_cli(still, "walk", tmp_path / "c.mp4", tmp_path / "r.json", duration=4, resolution="720p",
                            log=tmp_path / "l.log", provider=PROVIDER_GFLOW, model="omni-1.2-flash")
    assert seen_cmds[0][-4:] == ["--provider", "gflow", "--model", "omni-1.2-flash"]

    active = 0
    peak = 0
    lock = threading.Lock()

    def fake_run_item(*, item, root, **_kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time_mod.sleep(0.03)
        with lock:
            active -= 1
        return {
            "item": item,
            "state": item.split("-")[-1],
            "direction": item.split("-", 1)[0],
            "ok": True,
            "dir": str(root / item),
            "frames": {"kept": 8},
            "loop": {"cycle": [0, 8], "period": 8, "n_out": 8, "seam_ratio": 0.02, "held_fill": {}, "frames": 8,
                     "fps": 12.0},
        }

    monkeypatch.setattr(batch_mod, "run_item", fake_run_item)
    payload = batch_mod.run_set(
        bases={"front": still, "back": still},
        root=tmp_path / "vset",
        character="hero",
        states=["idle"],
        duration=4,
        resolution="720p",
        key="green",
        force=False,
        gap=0.0,
        concurrency=6,
        align_cycles="off",
        fill_held="off",
        video_provider=PROVIDER_GFLOW,
        video_model="omni-1.2-flash",
    )
    assert payload["ok"] == 2 and peak == 1
