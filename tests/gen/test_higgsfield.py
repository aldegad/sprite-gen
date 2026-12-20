# SPDX-License-Identifier: Apache-2.0
"""The `higgsfield` image and video provider (docs/gen.md "Higgsfield", docs/video.md), offline.

Two routes in a fixed order: the official `higgsfield` CLI signed in to the person's own subscription, and only
without one the official REST API on `HF_API_KEY_ID` + `HF_API_KEY_SECRET` (or `HF_CREDENTIALS`), said on stderr
before anything is sent. Every flag is checked against the model's own declaration before anything is bought: a
flag the model does not take is refused, never dropped. The CLI is a fake standing in for the binary (`_spawn`),
the REST API a fake `urlopen`: nothing here runs the real binary or reaches the network."""
from __future__ import annotations

import io
import json
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
from PIL import Image

from http_answer import Answer
from sprite_gen import cli, gen
from sprite_gen.gen import address, higgsfield, retry, video
from sprite_gen.gen import logo as logo_mod
from sprite_gen.gen.base import API_CHARGE_WORDS, PROVIDER_HIGGSFIELD, LOGINS_ENV
from sprite_gen.gen.higgsfield_provider import HiggsfieldProvider
from sprite_gen.video import batch as batch_mod
from sprite_gen.workflow import capabilities

MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64
CDN = "https://cdn.example.test/user_abc/hf_job.png"
CLIP_URL = "https://cdn.example.test/user_abc/hf_job.mp4"
KEY_ID, KEY_SECRET = "key-id-0001", "key-secret-synthetic-0002"
JOB = "5b0014b2-13b6-4aa7-b6ca-7442b0320a90"
MASK_ID = "0b3f6a52-7c1d-4e0a-9d55-2f7a1c9e4b10"

# What `higgsfield model get <job_type> --json` answered for these models (CLI 1.1.20, 2026-12-01), trimmed to the
# parameters the tests touch.
SPECS = {
    "gpt_image_2_6": {"job_type": "gpt_image_2_6", "type": "image", "rules": [], "params": [
        {"name": "aspect_ratio", "type": "string", "default": "1:1", "required": False,
         "enum": ["auto", "1:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16", "21:9"]},
        {"name": "background", "type": "string|null", "default": None, "required": False,
         "enum": ["auto", "opaque", "transparent"]},
        {"name": "image_references", "type": "array", "default": None, "required": False},
        {"name": "prompt", "type": "string", "default": None, "required": True},
        {"name": "quality", "type": "string", "default": "low", "required": False,
         "enum": ["auto", "low", "medium", "high", "xhigh", "max"]},
        {"name": "resolution", "type": "string", "default": "1k", "required": False, "enum": ["1k", "2k", "4k"]}]},
    "z_image": {"job_type": "z_image", "type": "image", "rules": [], "params": [
        {"name": "aspect_ratio", "type": "string", "default": "1:1", "required": False,
         "enum": ["1:1", "4:3", "3:4", "16:9", "9:16"]},
        {"name": "prompt", "type": "string", "default": None, "required": True}]},
    "seedance_2_0_mini": {"job_type": "seedance_2_0_mini", "type": "video", "rules": [], "params": [
        {"name": "aspect_ratio", "type": "string", "default": "16:9", "required": False,
         "enum": ["auto", "16:9", "9:16", "4:3", "3:4", "1:1", "21:9"]},
        {"name": "duration", "type": "integer", "default": 5, "required": False},
        {"name": "end_image", "type": "object|null", "default": None, "required": False},
        {"name": "generate_audio", "type": "boolean", "default": True, "required": False},
        {"name": "image_references", "type": "array", "default": None, "required": False},
        {"name": "prompt", "type": "string", "default": None, "required": True},
        {"name": "resolution", "type": "string", "default": "720p", "required": False, "enum": ["480p", "720p"]},
        {"name": "start_image", "type": "object|null", "default": None, "required": False}]},
    "grok_video_v15_lite": {"job_type": "grok_video_v15_lite", "type": "video", "rules": [], "params": [
        {"name": "aspect_ratio", "type": "string", "default": "16:9", "required": False,
         "enum": ["auto", "16:9", "9:16", "4:3", "3:4", "1:1", "3:2", "2:3"]},
        {"name": "duration", "type": "integer", "default": 5, "required": False},
        {"name": "prompt", "type": "string", "default": None, "required": True},
        {"name": "resolution", "type": "string", "default": "720p", "required": False,
         "enum": ["480p", "720p", "1080p"]},
        {"name": "start_image", "type": "object|null", "default": None, "required": False}]},
    # Two that declare a mask (2026-12-21): the one whose maker documents it, and one that does not say its side.
    "nano_banana_3": {"job_type": "nano_banana_3", "type": "image", "rules": [], "params": [
        {"name": "aspect_ratio", "type": "string", "default": "auto", "required": False, "enum": ["auto", "1:1"]},
        {"name": "image_references", "type": "array", "default": None, "required": False},
        {"name": "mask", "type": "object|null", "default": None, "required": False},
        {"name": "prompt", "type": "string", "default": None, "required": True},
        {"name": "resolution", "type": "string", "default": "1k", "required": False, "enum": ["1k", "2k", "4k", "8k"]}]},
    "flux_3_1_image": {"job_type": "flux_3_1_image", "type": "image", "rules": [], "params": [
        {"name": "image_references", "type": "array", "default": None, "required": False},
        {"name": "mask", "type": "object|null", "default": None, "required": False},
        {"name": "prompt", "type": "string", "default": None, "required": True}]},
    # MAGI-2 as the CLI declares it (2026-12-02): a duration with no bounds, as every CLI model's.
    "magi_2": {"job_type": "magi_2", "type": "video", "rules": [], "params": [
        {"name": "aspect_ratio", "type": "string", "default": "16:9", "required": False,
         "enum": ["21:9", "16:9", "4:3", "1:1", "3:4", "9:16"]},
        {"name": "duration", "type": "integer", "default": 5, "required": False},
        {"name": "end_image", "type": "object|null", "default": None, "required": False},
        {"name": "generate_audio", "type": "boolean", "default": True, "required": False},
        {"name": "image_references", "type": "array", "default": None, "required": False},
        {"name": "prompt", "type": "string", "default": None, "required": True},
        {"name": "resolution", "type": "string", "default": "1080p", "required": False, "enum": ["1080p"]},
        {"name": "seed", "type": "integer|null", "default": None, "required": False},
        {"name": "start_image", "type": "object|null", "default": None, "required": False}]},
}
MAGI_2 = "sand/magi-2/image-to-video"  # its REST endpoint, as its page names it


def _image_bytes(fmt: str = "PNG", field=(255, 0, 255)) -> bytes:
    image = Image.new("RGB", (16, 12), field)
    for x in range(5, 11):
        for y in range(3, 9):
            image.putpixel((x, y), (20, 90, 200))
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def _still(tmp_path: Path, name: str = "still.png") -> Path:
    path = tmp_path / name
    Image.new("RGB", (16, 12), (0, 200, 0)).save(path)
    return path


class FakeCli:
    """The `higgsfield` binary as `_spawn` runs it: what it was asked, and the answers CLI 1.1.20 gave."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.signed_in: int | str = 0  # `account status` exit code, or "missing" for no binary
        self.job = {"id": JOB, "status": "completed", "result_url": CDN, "job_type": "gpt_image_2_6", "params": {}}
        self.wait_rc = 0
        self.wait_status = "completed"
        self.uploaded: list[bytes] = []  # each picture `upload create` was given, as it was on disk then
        self.upload_out = json.dumps({"id": MASK_ID, "type": "image", "url": CDN})
        self.create_rc = 0
        self.create_err = ""

    def __call__(self, argv: list[str], *, env, timeout):
        assert argv[0].endswith("higgsfield"), argv
        args = argv[1:]
        self.calls.append(args)
        if self.signed_in == "missing":
            raise FileNotFoundError(argv[0])
        if args[:2] == ["account", "status"]:
            if self.signed_in == 0:
                return self._done(0, json.dumps({"credits": 10.5, "email": "person@example.test",
                                                 "subscription_plan_type": "ultra"}))
            return self._done(int(self.signed_in), "", "Error: higgsfield: request failed (no response received)\n"
                                                         "Hint: Run: hf auth login")
        if args[:2] == ["model", "get"]:
            spec = SPECS.get(args[2])
            if spec is None:
                return self._done(4, "", f'Error: No model with job_type "{args[2]}".')
            return self._done(0, json.dumps(spec))
        if args[:2] == ["upload", "create"]:
            self.uploaded.append(Path(args[2]).read_bytes())
            return self._done(0, self.upload_out)
        if args[:2] == ["generate", "create"]:
            if self.create_rc:
                return self._done(self.create_rc, "", self.create_err)
            return self._done(0, json.dumps([JOB]))
        if args[:2] == ["generate", "wait"]:
            if self.wait_rc:
                return self._done(self.wait_rc, "", f'Error: timed out waiting for job {args[2]} (last status "queued")')
            return self._done(0, json.dumps({**self.job, "id": args[2], "status": self.wait_status}))
        if args[:2] == ["generate", "get"]:
            return self._done(0, json.dumps({**self.job, "id": args[2], "status": self.wait_status}))
        pytest.fail(f"unexpected higgsfield call: {args}")

    @staticmethod
    def _done(rc: int, out: str, err: str = ""):
        return subprocess.CompletedProcess([], rc, out, err)

    def created(self) -> list[str]:
        return next(call for call in self.calls if call[:2] == ["generate", "create"])


@pytest.fixture
def hf(monkeypatch):
    """The CLI route: a signed-in fake binary, a fake CDN, no key in the environment."""
    for name in (higgsfield.KEY_ID_ENV, higgsfield.KEY_SECRET_ENV, higgsfield.CREDENTIALS_ENV, LOGINS_ENV,
                 address.PROVIDERS[address.HIGGSFIELD].env):
        monkeypatch.delenv(name, raising=False)
    fake = FakeCli()
    monkeypatch.setattr(higgsfield, "_spawn", fake)
    fake.downloads = []
    fake.body = _image_bytes("JPEG")

    def fetch(url, *, deadline):
        fake.downloads.append(url)
        return fake.body

    monkeypatch.setattr(higgsfield, "_fetch", fetch)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("the CLI route sends no HTTP request"))
    return fake


class FakeApi:
    """The REST API as `urlopen` meets it: one answer per request, in order, and what was sent."""

    def __init__(self) -> None:
        self.sent: list[urllib.request.Request] = []
        self.script: list[tuple[int, object]] = []

    def __call__(self, request, *, timeout):
        self.sent.append(request)
        status, body = self.script.pop(0)
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "refused", {}, Answer(body, status=status))
        return Answer(body, status=status)



@pytest.fixture
def api(monkeypatch):
    """The REST route: subscription logins off, the key pair set, a fake API behind `urlopen`."""
    monkeypatch.setenv(LOGINS_ENV, "off")
    monkeypatch.setenv(higgsfield.KEY_ID_ENV, KEY_ID)
    monkeypatch.setenv(higgsfield.KEY_SECRET_ENV, KEY_SECRET)
    monkeypatch.delenv(higgsfield.CREDENTIALS_ENV, raising=False)
    monkeypatch.delenv(address.PROVIDERS[address.HIGGSFIELD].env, raising=False)
    monkeypatch.setattr(higgsfield, "_spawn", lambda *a, **k: pytest.fail("logins off asks the binary nothing"))
    monkeypatch.setattr(retry, "_sleep", lambda seconds: None)
    fake = FakeApi()
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return fake


# --- credentials: the subscription first, the key only without one --------------------------------------------


def test_the_signed_in_cli_is_the_route_and_bills_nothing_per_call(hf, capsys):
    credential = higgsfield.resolve_credential()
    assert credential.source == higgsfield.AUTH_SOURCE_LOGIN and credential.token is None
    assert hf.calls == [["account", "status", "--json"]]
    assert API_CHARGE_WORDS not in capsys.readouterr().err


def test_with_a_login_the_key_in_the_environment_is_not_used(hf, monkeypatch):
    monkeypatch.setenv(higgsfield.KEY_ID_ENV, KEY_ID)
    monkeypatch.setenv(higgsfield.KEY_SECRET_ENV, KEY_SECRET)
    assert higgsfield.resolve_credential().source == higgsfield.AUTH_SOURCE_LOGIN


@pytest.mark.parametrize("signed_in", ["missing", 2])
def test_without_a_login_the_key_pair_is_the_route(hf, monkeypatch, signed_in):
    hf.signed_in = signed_in
    monkeypatch.setenv(higgsfield.KEY_ID_ENV, KEY_ID)
    monkeypatch.setenv(higgsfield.KEY_SECRET_ENV, KEY_SECRET)
    credential = higgsfield.resolve_credential()
    assert credential.source == higgsfield.AUTH_SOURCE_API_KEY
    assert credential.token == f"{KEY_ID}:{KEY_SECRET}"
    assert KEY_SECRET not in repr(credential)


def test_hf_credentials_is_the_pair_in_one_variable(hf, monkeypatch):
    hf.signed_in = "missing"
    monkeypatch.setenv(higgsfield.CREDENTIALS_ENV, f"{KEY_ID}:{KEY_SECRET}")
    credential = higgsfield.resolve_credential()
    assert credential.token == f"{KEY_ID}:{KEY_SECRET}" and credential.key_env == higgsfield.CREDENTIALS_ENV


def test_logins_off_never_asks_the_binary_and_runs_on_the_key(api):
    assert higgsfield.resolve_credential().source == higgsfield.AUTH_SOURCE_API_KEY


def test_no_login_and_no_key_names_both_fixes(hf):
    hf.signed_in = "missing"
    with pytest.raises(SystemExit) as refused:
        higgsfield.resolve_credential()
    said = str(refused.value)
    assert "higgsfield auth login" in said
    assert all(name in said for name in ("HF_API_KEY_ID", "HF_API_KEY_SECRET", "HF_CREDENTIALS"))


def test_a_login_answer_that_cannot_be_read_is_refused_not_switched_to_the_key(hf, monkeypatch):
    hf.signed_in = 4  # `No workspace selected.`: signed in or not is not known
    monkeypatch.setenv(higgsfield.KEY_ID_ENV, KEY_ID)
    monkeypatch.setenv(higgsfield.KEY_SECRET_ENV, KEY_SECRET)
    with pytest.raises(SystemExit, match="refusing to guess"):
        higgsfield.resolve_credential()


@pytest.mark.parametrize("env, word", [
    ({"HF_API_KEY_ID": KEY_ID}, "HF_API_KEY_SECRET"),
    ({"HF_API_KEY_SECRET": KEY_SECRET}, "HF_API_KEY_ID"),
    ({"HF_CREDENTIALS": "no-colon"}, "HF_CREDENTIALS"),
    ({"HF_CREDENTIALS": ""}, "set but empty"),
    ({"HF_CREDENTIALS": "a:b", "HF_API_KEY_ID": "c", "HF_API_KEY_SECRET": "d"}, "two different"),
])
def test_a_key_that_is_half_given_or_malformed_is_refused(monkeypatch, env, word):
    with pytest.raises(SystemExit, match=word):
        higgsfield.resolve_credential(env={LOGINS_ENV: "off", **env})


# --- images on the CLI route -----------------------------------------------------------------------------------


def test_gen_runs_the_default_model_through_the_cli_and_publishes_a_png(hf, tmp_path):
    refs = [_still(tmp_path, "a.png"), _still(tmp_path, "b.png")]
    result = gen.generate_image("higgsfield", "-a knight", tmp_path / "out.png", refs=refs, aspect_ratio="16:9",
                                quality="medium", resolution="2k")
    created = hf.created()
    assert created[:3] == ["generate", "create", higgsfield.DEFAULT_IMAGE_MODEL]
    assert "--prompt=-a knight" in created  # `=` keeps a prompt that starts with `-` a value
    assert {"--aspect_ratio=16:9", "--quality=medium", "--resolution=2k", "--json"} <= set(created)
    assert [word for word in created if word.startswith("--image-references=")] == [
        f"--image-references={p.resolve()}" for p in refs]
    assert hf.calls[-1][:3] == ["generate", "wait", JOB]
    with Image.open(result.out) as image:
        assert image.format == "PNG" and image.size == (16, 12)
    report = json.dumps(result.to_dict())
    extra = result.to_dict()["extra"]
    assert extra["auth_source"] == higgsfield.AUTH_SOURCE_LOGIN and extra["transport"] == higgsfield.TRANSPORT_CLI
    assert extra["job_id"] == JOB and extra["host"] == "cdn.example.test"
    assert CDN not in report and "person@example.test" not in report


def test_an_omitted_knob_is_not_sent(hf, tmp_path):
    gen.generate_image("higgsfield", "a knight", tmp_path / "out.png")
    created = hf.created()
    assert not any(word.startswith(("--quality", "--resolution", "--aspect_ratio", "--image-references"))
                   for word in created)


@pytest.mark.parametrize("model, kwargs, flag", [
    ("z_image", {"quality": "low"}, "--quality"),
    ("z_image", {"resolution": "1k"}, "--resolution"),
    ("gpt_image_2_6", {"resolution": "1.5k"}, "--resolution 1.5k"),
    ("z_image", {"aspect_ratio": "21:9"}, "--aspect-ratio 21:9"),
    ("z_image", {"refs": "one"}, "--ref"),
])
def test_a_flag_the_model_does_not_take_is_refused_before_anything_is_bought(hf, tmp_path, model, kwargs, flag):
    if kwargs.get("refs"):
        kwargs = {"refs": [_still(tmp_path)]}
    with pytest.raises(SystemExit) as refused:
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png", model=model, **kwargs)
    assert flag in str(refused.value) and model in str(refused.value)
    assert not any(call[:2] == ["generate", "create"] for call in hf.calls)


def _mask(tmp_path: Path) -> Path:
    """A mask of `_still`'s size: the left half may change. 127 and 128 are the two sides of the line."""
    path = tmp_path / "mask.png"
    image = Image.new("L", (16, 12), 127)
    image.paste(128, (0, 0, 8, 12))
    image.save(path)
    return path


def test_a_mask_is_uploaded_black_and_white_and_sent_as_the_models_mask(hf, tmp_path):
    result = gen.generate_image("higgsfield", "a knight", tmp_path / "out.png", model="nano_banana_3",
                                refs=[_still(tmp_path)], mask=_mask(tmp_path))
    sent = [word for word in hf.created() if word.startswith("--mask=")]
    assert [json.loads(word.removeprefix("--mask=")) for word in sent] == [{"id": MASK_ID, "type": "media_input"}]
    with Image.open(io.BytesIO(hf.uploaded[0])) as image:  # white may change, black is kept, nothing between
        assert image.format == "PNG" and image.size == (16, 12)
        assert (image.convert("L").getpixel((7, 0)), image.convert("L").getpixel((8, 0))) == (255, 0)
    assert result.to_dict()["extra"]["mask"]["editable_pct"] == 50.0


@pytest.mark.parametrize("model", [None, "flux_3_1_image"])  # declares no mask; declares one, its side not documented
def test_a_mask_for_another_model_is_refused_before_anything_is_bought(hf, tmp_path, model):
    with pytest.raises(SystemExit, match="--mask is not sent to .*nano_banana_3.*nothing was bought"):
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png", model=model, refs=[_still(tmp_path)],
                           mask=_mask(tmp_path))
    assert hf.uploaded == [] and not any(call[:2] == ["generate", "create"] for call in hf.calls)


def test_a_mask_on_the_api_key_is_refused_before_anything_is_sent(api, tmp_path):
    with pytest.raises(SystemExit, match="--mask is not sent to"):
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png", refs=[_still(tmp_path)],
                           mask=_mask(tmp_path))
    assert api.sent == []


def test_a_mask_upload_that_gives_no_id_buys_nothing(hf, tmp_path):
    hf.upload_out = "{}"
    with pytest.raises(SystemExit, match="gave no media id.*nothing was bought"):
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png", model="nano_banana_3",
                           refs=[_still(tmp_path)], mask=_mask(tmp_path))
    assert not any(call[:2] == ["generate", "create"] for call in hf.calls)


def test_a_video_model_is_not_an_image_model(hf, tmp_path):
    with pytest.raises(SystemExit, match="video model"):
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png", model="seedance_2_0_mini")


def test_an_unknown_model_is_the_clis_own_refusal(hf, tmp_path):
    with pytest.raises(SystemExit, match="No model with job_type"):
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png", model="no_such_model")


def test_transparent_is_keyed_out_of_a_chroma_background_and_native_alpha_is_refused(hf, tmp_path):
    hf.body = _image_bytes("PNG", field=(255, 0, 255))
    result = gen.generate_image("higgsfield", "a blue block", tmp_path / "out.png", transparent=True)
    assert result.alpha["strategy"] == "chroma"
    with Image.open(result.out) as image:
        assert image.mode == "RGBA" and image.getpixel((0, 0))[3] == 0 and image.getpixel((7, 5))[3] == 255
    with pytest.raises(SystemExit, match="native"):
        gen.generate_image("higgsfield", "a blue block", tmp_path / "n.png", transparent=True, alpha_mode="native")


def test_a_create_the_cli_refuses_says_what_it_said(hf, tmp_path):
    hf.create_rc, hf.create_err = 4, "Error: duration: Input should be greater than or equal to 4"
    with pytest.raises(SystemExit, match="greater than or equal to 4"):
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png")


def test_a_job_that_did_not_finish_in_time_names_it_and_buys_nothing_again(hf, tmp_path):
    hf.wait_rc, hf.wait_status = 3, "queued"
    with pytest.raises(SystemExit) as stopped:
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png")
    assert JOB in str(stopped.value) and f"higgsfield generate wait {JOB}" in str(stopped.value)
    assert sum(call[:2] == ["generate", "create"] for call in hf.calls) == 1
    assert not (tmp_path / "out.png").exists()


@pytest.mark.parametrize("status, word", [("nsfw", "content policy"), ("failed", "failed")])
def test_a_job_that_ended_without_a_picture_is_refused(hf, tmp_path, status, word):
    hf.wait_status = status
    with pytest.raises(SystemExit, match=word):
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png")


def test_the_facing_check_needs_a_vision_call_higgsfield_does_not_have(hf, tmp_path):
    with pytest.raises(SystemExit, match="vision"):
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png", refs=[_still(tmp_path)], facing="right")
    assert not any(call[:2] == ["generate", "create"] for call in hf.calls)


def test_the_cli_gen_flag_takes_higgsfield(hf, tmp_path, capsys):
    assert cli.main(["gen", "--provider", "higgsfield", "--prompt", "a knight", "--out", str(tmp_path / "o.png")]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["provider"] == PROVIDER_HIGGSFIELD and payload["provider_resolved_from"] == "explicit"


# --- images on the REST route ------------------------------------------------------------------------------------


def _upload_script(api, count: int) -> None:
    for i in range(count):
        api.script += [(200, {"public_url": f"https://cdn.example.test/input/{i}.png",
                              "upload_url": f"https://storage.example.test/put/{i}?X-Amz-Signature=sig{i}",
                              "content_type": "image/png", "upload_headers": {"Content-Type": "image/png",
                                                                              "x-amz-tagging": "retention=temporary"}}),
                       (200, b"")]


def test_the_key_route_says_its_charge_uploads_refs_and_posts_the_documented_body(api, tmp_path, capsys):
    refs = [_still(tmp_path, "a.png"), _still(tmp_path, "b.png")]
    _upload_script(api, 2)
    api.script += [(200, {"status": "queued", "request_id": "req-1",
                          "status_url": "https://elsewhere.example.test/requests/req-1/status"}),
                   (200, {"status": "in_progress", "request_id": "req-1"}),
                   (200, {"status": "completed", "request_id": "req-1", "images": [{"url": CDN + "?sig=1"}]}),
                   (200, _image_bytes("JPEG"))]
    result = gen.generate_image("higgsfield", "a knight", tmp_path / "out.png", refs=refs, quality="low",
                                resolution="2k", aspect_ratio="3:4")
    sent = api.sent
    assert [(r.get_method(), r.full_url.split("?")[0]) for r in sent] == [
        ("POST", "https://api.higgsfield.ai/files/generate-upload-url"), ("PUT", "https://storage.example.test/put/0"),
        ("POST", "https://api.higgsfield.ai/files/generate-upload-url"), ("PUT", "https://storage.example.test/put/1"),
        ("POST", f"https://api.higgsfield.ai/{higgsfield.API_DEFAULT_IMAGE_MODEL}"),
        ("GET", "https://api.higgsfield.ai/requests/req-1/status"),
        ("GET", "https://api.higgsfield.ai/requests/req-1/status"),
        ("GET", "https://cdn.example.test/user_abc/hf_job.png")]
    for request in sent:
        is_api = request.full_url.startswith("https://api.higgsfield.ai/")
        assert (request.get_header("Authorization") == f"Key {KEY_ID}:{KEY_SECRET}") == is_api
    assert sent[1].get_header("X-amz-tagging") == "retention=temporary"
    assert json.loads(sent[4].data) == {"prompt": "a knight", "aspect_ratio": "3:4", "quality": "low",
                                        "resolution": "2k", "image_urls": ["https://cdn.example.test/input/0.png",
                                                                           "https://cdn.example.test/input/1.png"]}
    assert sent[4].get_header("Idempotency-key")
    err = capsys.readouterr().err
    assert API_CHARGE_WORDS in err and "higgsfield auth login" in err
    extra = result.to_dict()["extra"]
    assert extra["auth_source"] == higgsfield.AUTH_SOURCE_API_KEY and extra["transport"] == higgsfield.TRANSPORT_API
    report = json.dumps(result.to_dict())
    assert KEY_SECRET not in report and "sig" not in report and "X-Amz" not in report


def test_the_base_url_variable_moves_every_api_call_and_the_result_fetch(api, tmp_path, monkeypatch):
    monkeypatch.setenv("SPRITE_GEN_HIGGSFIELD_BASE_URL", "http://relay.example.test/hf/")
    api.script += [(200, {"status": "queued", "request_id": "req-1"}),
                   (200, {"status": "completed", "request_id": "req-1", "images": [{"url": CDN}]}),
                   (200, _image_bytes())]
    gen.generate_image("higgsfield", "a knight", tmp_path / "out.png")
    assert [r.full_url for r in api.sent] == [
        f"http://relay.example.test/hf/{higgsfield.API_DEFAULT_IMAGE_MODEL}",
        "http://relay.example.test/hf/requests/req-1/status",
        "http://relay.example.test/hf/sprite-gen/fetch?url=" + urllib.parse.quote(CDN, safe="")]


def test_a_rejected_key_is_said_with_the_secret_masked(api, tmp_path):
    api.script += [(401, {"detail": f"Invalid credentials {KEY_ID}:{KEY_SECRET}"})]
    with pytest.raises(SystemExit) as refused:
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png")
    said = str(refused.value)
    assert "(HTTP 401)" in said and KEY_SECRET not in said and "HF_API_KEY_ID" in said


def test_an_api_model_outside_the_documented_table_is_refused(api, tmp_path):
    with pytest.raises(SystemExit, match="documented"):
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png", model="nano_banana_flash")
    assert api.sent == []


def test_a_queue_full_refusal_is_sent_again_and_nothing_else_is(api, tmp_path):
    api.script += [(429, {"detail": {"code": "account_queue_full", "retryable": True}}),
                   (200, {"status": "queued", "request_id": "req-1"}),
                   (200, {"status": "completed", "request_id": "req-1", "images": [{"url": CDN}]}),
                   (200, _image_bytes())]
    gen.generate_image("higgsfield", "a knight", tmp_path / "out.png")
    posts = [r for r in api.sent if r.get_method() == "POST"]
    assert len(posts) == 2 and posts[0].get_header("Idempotency-key") == posts[1].get_header("Idempotency-key")
    assert retry.UNTAKEN[address.HIGGSFIELD] == frozenset({429})


# --- video -------------------------------------------------------------------------------------------------------


def test_video_on_higgsfield_runs_the_default_model_with_both_frames_and_publishes_a_checked_mp4(hf, tmp_path):
    hf.job = {**hf.job, "result_url": CLIP_URL, "job_type": higgsfield.DEFAULT_VIDEO_MODEL}
    hf.body = MP4
    first, last = _still(tmp_path, "first.png"), _still(tmp_path, "last.png")
    request = video.VideoRequest(image=first, last_frame=last, prompt="it waves", out=tmp_path / "clip.mp4",
                                 provider=PROVIDER_HIGGSFIELD, model=None, duration=4, resolution="480p",
                                 generate_audio=False)
    result = video.generate_video(request)
    created = hf.created()
    assert created[:3] == ["generate", "create", higgsfield.DEFAULT_VIDEO_MODEL]
    assert {"--duration=4", "--resolution=480p", "--generate_audio=false", f"--start-image={first}",
            f"--end-image={last}"} <= set(created)
    assert (tmp_path / "clip.mp4").read_bytes() == MP4
    report = result.to_dict()
    assert report["provider"] == "higgsfield" and report["request_id"] == JOB and report["mode"] == "first-last"
    assert report["auth_source"] == higgsfield.AUTH_SOURCE_LOGIN and report["host"] == "cdn.example.test"
    assert CLIP_URL not in json.dumps(report)


class _Stop(Exception):
    pass


def test_the_grok_default_is_untouched(monkeypatch, tmp_path):
    seen = {}

    def stop(request):
        seen["request"] = request
        raise _Stop

    monkeypatch.setattr(video, "generate_video", stop)
    with pytest.raises(_Stop):
        video.main(["--image", str(_still(tmp_path)), "--prompt", "sway", "--out", str(tmp_path / "c.mp4")])
    request = seen["request"]
    assert (request.provider, request.model, request.duration, request.resolution) == (
        "grok", video.DEFAULT_MODEL, 6, "720p")


def test_a_clip_flag_the_model_does_not_take_is_refused_before_anything_is_bought(hf, tmp_path):
    request = video.VideoRequest(image=_still(tmp_path), prompt="it waves", out=tmp_path / "clip.mp4",
                                 provider=PROVIDER_HIGGSFIELD, model="grok_video_v15_lite", duration=None,
                                 resolution=None, last_frame=_still(tmp_path, "last.png"))
    with pytest.raises(SystemExit, match="--last-frame"):
        video.generate_video(request)
    request.last_frame, request.generate_audio = None, False
    with pytest.raises(SystemExit, match="--no-audio"):
        video.generate_video(request)
    assert not any(call[:2] == ["generate", "create"] for call in hf.calls)


def test_side_view_facing_is_a_grok_check_and_is_refused_on_higgsfield(hf, tmp_path):
    request = video.VideoRequest(image=_still(tmp_path), prompt="walk", out=tmp_path / "clip.mp4",
                                 provider=PROVIDER_HIGGSFIELD, model=None, duration=None, resolution=None,
                                 direction="side")
    with pytest.raises(SystemExit, match="--direction side"):
        video.generate_video(request)


def test_a_clip_that_did_not_finish_is_unfinished_and_resumed_by_its_job(hf, tmp_path, capsys):
    hf.job = {**hf.job, "result_url": CLIP_URL}
    hf.body = MP4
    hf.wait_rc, hf.wait_status = 3, "in_progress"
    request = video.VideoRequest(image=_still(tmp_path), prompt="it waves", out=tmp_path / "clip.mp4",
                                 provider=PROVIDER_HIGGSFIELD, model=None, duration=None, resolution=None)
    with pytest.raises(video.GenerationUnfinished) as unfinished:
        video.generate_video(request)
    assert f"request_id={JOB}" in str(unfinished.value) and "--provider higgsfield" in str(unfinished.value)
    assert unfinished.value.to_dict()["provider"] == "higgsfield"
    hf.wait_rc, hf.wait_status = 0, "completed"
    result = video.resume_video(video.ResumeRequest(request_id=JOB, out=tmp_path / "clip.mp4",
                                                    provider=PROVIDER_HIGGSFIELD))
    assert (tmp_path / "clip.mp4").read_bytes() == MP4 and result.to_dict()["provider"] == "higgsfield"
    assert sum(call[:2] == ["generate", "create"] for call in hf.calls) == 1


def test_bytes_that_are_not_an_mp4_are_never_published(hf, tmp_path):
    hf.job = {**hf.job, "result_url": CLIP_URL}
    hf.body = b"<html>not a clip</html>"
    request = video.VideoRequest(image=_still(tmp_path), prompt="it waves", out=tmp_path / "clip.mp4",
                                 provider=PROVIDER_HIGGSFIELD, model=None, duration=None, resolution=None)
    with pytest.raises(video.GenerationUnfinished, match="not an mp4"):
        video.generate_video(request)
    assert not (tmp_path / "clip.mp4").exists()


def test_video_on_the_key_uploads_the_frames_and_picks_the_documented_endpoint(api, tmp_path):
    _upload_script(api, 1)
    api.script += [(200, {"status": "queued", "request_id": "req-v"}),
                   (200, {"status": "completed", "request_id": "req-v", "video": {"url": CLIP_URL}}),
                   (200, MP4)]
    request = video.VideoRequest(image=_still(tmp_path), prompt="it waves", out=tmp_path / "clip.mp4",
                                 provider=PROVIDER_HIGGSFIELD, model=None, duration=4, resolution="480p")
    result = video.generate_video(request)
    post = api.sent[2]
    assert post.full_url == "https://api.higgsfield.ai/bytedance/seedance-2.0/image-to-video"
    assert json.loads(post.data) == {"prompt": "it waves", "duration": 4, "resolution": "480p",
                                     "image_url": "https://cdn.example.test/input/0.png"}
    assert result.to_dict()["request_id"] == "req-v" and (tmp_path / "clip.mp4").read_bytes() == MP4


def test_a_last_frame_alone_has_no_documented_endpoint_on_the_key(api, tmp_path):
    request = video.VideoRequest(image=None, last_frame=_still(tmp_path), prompt="it waves",
                                 out=tmp_path / "clip.mp4", provider=PROVIDER_HIGGSFIELD, model=None,
                                 duration=None, resolution=None)
    with pytest.raises(SystemExit, match="--image"):
        video.generate_video(request)
    assert api.sent == []


# --- MAGI-2 on the key: `sand/magi-2/image-to-video`, a start frame alone or with a pinned end frame -----------------


def _magi(tmp_path: Path, **asked) -> video.VideoRequest:
    """A MAGI-2 clip asked for with nothing but its start frame; `asked` adds or changes what the test is about."""
    return video.VideoRequest(**{"image": _still(tmp_path), "prompt": "it waves", "out": tmp_path / "clip.mp4",
                                 "provider": PROVIDER_HIGGSFIELD, "model": MAGI_2, "duration": None,
                                 "resolution": None, **asked})


def _clip_script(api, uploads: int = 1) -> None:
    """The answers one clip takes: each frame's upload, the request taken, its poll, the mp4."""
    _upload_script(api, uploads)
    api.script += [(200, {"status": "queued", "request_id": "req-m"}),
                   (200, {"status": "completed", "request_id": "req-m", "video": {"url": CLIP_URL}}),
                   (200, MP4)]


def _posted(api) -> urllib.request.Request:
    """The generation request: the one POST that is not an upload's."""
    return next(r for r in api.sent if r.get_method() == "POST" and not r.full_url.endswith("/generate-upload-url"))


def test_magi_2_on_the_key_animates_a_start_frame_alone_and_says_what_it_is_priced_on(api, tmp_path, capsys):
    _clip_script(api)
    result = video.generate_video(_magi(tmp_path, duration=4, resolution="1080p", aspect_ratio="1:1",
                                        generate_audio=False))
    post = _posted(api)
    assert post.full_url == "https://api.higgsfield.ai/sand/magi-2/image-to-video"
    assert post.get_header("Authorization") == f"Key {KEY_ID}:{KEY_SECRET}" and post.get_header("Idempotency-key")
    assert json.loads(post.data) == {"prompt": "it waves", "duration": 4, "resolution": "1080p", "aspect_ratio": "1:1",
                                     "generate_audio": False, "image_url": "https://cdn.example.test/input/0.png"}
    err = capsys.readouterr().err
    assert API_CHARGE_WORDS in err and f"model={MAGI_2}" in err and "duration=4s" in err
    report = result.to_dict()
    assert (report["provider"], report["model"], report["mode"]) == ("higgsfield", MAGI_2, video.MODE_IMAGE_TO_VIDEO)
    assert report["request_id"] == "req-m" and report["auth_source"] == higgsfield.AUTH_SOURCE_API_KEY
    assert report["extra"] == {"transport": higgsfield.TRANSPORT_API, "params": {
        "duration": 4, "resolution": "1080p", "aspect_ratio": "1:1", "generate_audio": False}}
    assert (tmp_path / "clip.mp4").read_bytes() == MP4


def test_magi_2_on_the_key_bridges_a_start_frame_to_a_pinned_end_frame(api, tmp_path):
    """The transition bridge: the end frame goes as `end_image_url`, Seedance's name for it and not Kling's."""
    first, last = _still(tmp_path, "first.png"), tmp_path / "last.png"
    Image.new("RGB", (16, 12), (200, 0, 0)).save(last)
    _clip_script(api, uploads=2)
    result = video.generate_video(_magi(tmp_path, image=first, last_frame=last, duration=4, generate_audio=False))
    puts = [r for r in api.sent if r.get_method() == "PUT"]
    assert [r.data for r in puts] == [first.read_bytes(), last.read_bytes()]  # the start frame is uploaded first
    assert json.loads(_posted(api).data) == {
        "prompt": "it waves", "duration": 4, "generate_audio": False,
        "image_url": "https://cdn.example.test/input/0.png", "end_image_url": "https://cdn.example.test/input/1.png"}
    report = result.to_dict()
    assert report["mode"] == video.MODE_FIRST_LAST
    assert report["inputs"] == {"image": str(first), "last_frame": str(last)}


@pytest.mark.parametrize("asked, sent", [(False, {"generate_audio": False}), (True, {"generate_audio": True}),
                                         (None, {})])
def test_magi_2_audio_goes_only_when_asked_and_a_silent_clip_is_a_json_false(api, tmp_path, asked, sent):
    """MAGI-2 makes sound unless told not to (`generate_audio` defaults to true): `--no-audio` has to arrive."""
    _clip_script(api)
    video.generate_video(_magi(tmp_path, generate_audio=asked))
    post = _posted(api)
    assert json.loads(post.data) == {"prompt": "it waves", "image_url": "https://cdn.example.test/input/0.png", **sent}
    assert (b'"generate_audio": false' in post.data) == (asked is False)


@pytest.mark.parametrize("asked", [{"duration": 4}, {"duration": 30}, *({"aspect_ratio": ratio} for ratio in (
    "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"))])
def test_magi_2_takes_its_whole_documented_range(api, tmp_path, asked):
    _clip_script(api)
    video.generate_video(_magi(tmp_path, **asked))
    assert json.loads(_posted(api).data) == {"prompt": "it waves", "image_url": "https://cdn.example.test/input/0.png",
                                             **asked}


@pytest.mark.parametrize("asked, said", [
    ({"duration": 3}, f"--duration 3 is outside what {MAGI_2} takes (4..30)"),
    ({"duration": 31}, f"--duration 31 is outside what {MAGI_2} takes (4..30)"),
    ({"aspect_ratio": "3:2"}, f"--aspect-ratio 3:2 is not a value {MAGI_2} takes (21:9, 16:9, 4:3, 1:1, 3:4, 9:16)"),
    ({"aspect_ratio": "2:3"}, f"--aspect-ratio 2:3 is not a value {MAGI_2} takes"),
    ({"resolution": "720p"}, f"--resolution 720p is not a value {MAGI_2} takes (1080p)"),
    ({"reference_images": "one"}, f"--reference is not taken by {MAGI_2}"),
    ({"image": None, "last_frame": "one"}, f"{MAGI_2} needs --image"),
])
def test_magi_2_refuses_what_its_page_does_not_take_before_anything_is_sent(api, tmp_path, asked, said):
    if "reference_images" in asked:
        asked = {"reference_images": [_still(tmp_path, "ref.png")]}
    if "last_frame" in asked:
        asked = {**asked, "last_frame": _still(tmp_path, "last.png")}
    with pytest.raises(SystemExit) as refused:
        video.generate_video(_magi(tmp_path, **asked))
    assert said in str(refused.value) and "nothing was bought" in str(refused.value)
    assert api.sent == []


def test_logins_off_runs_the_job_type_magi_2_on_its_rest_endpoint_and_asks_the_binary_nothing(api, tmp_path, capsys):
    """`api` is SPRITE_GEN_LOGINS=off with a `higgsfield` that fails the test when it is run. The name the CLI gives
    MAGI-2 is its REST endpoint there, and the charge line and the report say which endpoint ran."""
    _clip_script(api)
    result = video.generate_video(_magi(tmp_path, model="magi_2", duration=4, generate_audio=False))
    assert _posted(api).full_url == f"https://api.higgsfield.ai/{MAGI_2}"
    assert f"model={MAGI_2}" in capsys.readouterr().err
    report = result.to_dict()
    assert report["model"] == MAGI_2 and report["extra"]["transport"] == higgsfield.TRANSPORT_API


def test_logins_off_without_a_key_refuses_magi_2_and_reaches_for_no_login(api, tmp_path, monkeypatch):
    monkeypatch.delenv(higgsfield.KEY_ID_ENV)
    monkeypatch.delenv(higgsfield.KEY_SECRET_ENV)
    with pytest.raises(SystemExit, match="no Higgsfield credential") as refused:
        video.generate_video(_magi(tmp_path, model="magi_2"))
    assert f"{LOGINS_ENV}=off" in str(refused.value) and api.sent == []


def test_the_video_verb_takes_magi_2_with_both_frames_and_no_audio_on_the_key(api, tmp_path, capsys):
    """The command line a server runs: `video --provider higgsfield --model … --no-audio`, logins off."""
    first, last = _still(tmp_path, "first.png"), _still(tmp_path, "last.png")
    _clip_script(api, uploads=2)
    assert cli.main(["video", "--provider", "higgsfield", "--model", MAGI_2, "--image", str(first), "--last-frame",
                     str(last), "--prompt", "it waves", "--duration", "4", "--aspect-ratio", "1:1", "--no-audio",
                     "--out", str(tmp_path / "clip.mp4")]) == 0
    assert json.loads(_posted(api).data) == {
        "prompt": "it waves", "duration": 4, "aspect_ratio": "1:1", "generate_audio": False,
        "image_url": "https://cdn.example.test/input/0.png", "end_image_url": "https://cdn.example.test/input/1.png"}
    payload = json.loads(capsys.readouterr().out)
    assert (payload["provider"], payload["model"], payload["generate_audio"]) == ("higgsfield", MAGI_2, False)
    assert CLIP_URL not in json.dumps(payload) and KEY_SECRET not in json.dumps(payload)


def test_magi_2_is_a_clip_model_and_is_named_among_the_documented_endpoints(api, tmp_path):
    with pytest.raises(SystemExit, match="is a video model, not an image model"):
        gen.generate_image("higgsfield", "a knight", tmp_path / "out.png", model="magi_2")
    with pytest.raises(SystemExit, match="documented") as refused:
        video.generate_video(_magi(tmp_path, model="magi_3"))
    assert MAGI_2 in str(refused.value) and api.sent == []


def test_magi_2_on_the_login_stays_the_clis_job_type_and_sends_no_http(hf, tmp_path, monkeypatch):
    """The subscription route is as it was: `hf` fails the test on any HTTP request, and a key that is set too
    changes nothing while a login is here."""
    monkeypatch.setenv(higgsfield.KEY_ID_ENV, KEY_ID)
    monkeypatch.setenv(higgsfield.KEY_SECRET_ENV, KEY_SECRET)
    hf.job = {**hf.job, "result_url": CLIP_URL, "job_type": "magi_2"}
    hf.body = MP4
    first, last = _still(tmp_path, "first.png"), _still(tmp_path, "last.png")
    result = video.generate_video(_magi(tmp_path, model="magi_2", image=first, last_frame=last, duration=4,
                                        aspect_ratio="1:1", generate_audio=False))
    created = hf.created()
    assert created[:3] == ["generate", "create", "magi_2"] and ["model", "get", "magi_2", "--json"] in hf.calls
    assert {"--duration=4", "--aspect_ratio=1:1", "--generate_audio=false", f"--start-image={first}",
            f"--end-image={last}"} <= set(created)
    report = result.to_dict()
    assert report["model"] == "magi_2" and report["auth_source"] == higgsfield.AUTH_SOURCE_LOGIN
    assert report["extra"]["transport"] == higgsfield.TRANSPORT_CLI


def test_the_rest_endpoint_named_on_the_login_is_asked_of_the_cli_as_it_is(hf, tmp_path):
    """No name is turned into another on the subscription route: the CLI answers for the name it was given."""
    with pytest.raises(SystemExit, match="No model with job_type"):
        video.generate_video(_magi(tmp_path))
    assert ["model", "get", MAGI_2, "--json"] in hf.calls
    assert not any(call[:2] == ["generate", "create"] for call in hf.calls)


@pytest.mark.parametrize("verb", ["video-extend", "video-edit"])
def test_extend_and_edit_are_grok_only_and_say_so(tmp_path, verb):
    clip = tmp_path / "in.mp4"
    clip.write_bytes(MP4)
    with pytest.raises(SystemExit, match="Grok"):
        cli.main([verb, "--provider", "higgsfield", "--video", str(clip), "--prompt", "more",
                  "--out", str(tmp_path / "out.mp4")])


def test_video_set_hands_the_clip_provider_and_model_to_every_clip(monkeypatch, tmp_path):
    seen: list[list[str]] = []
    monkeypatch.setattr(batch_mod, "run_logged", lambda cmd, log: seen.append(cmd) or 0)
    still = _still(tmp_path)
    batch_mod.run_video_cli(still, "walk", tmp_path / "c.mp4", tmp_path / "r.json", duration=4, resolution="480p",
                            log=tmp_path / "l.log", provider=PROVIDER_HIGGSFIELD, model="seedance_2_0_mini")
    batch_mod.run_video_cli(still, "walk", tmp_path / "c.mp4", tmp_path / "r.json", duration=4, resolution="480p",
                            log=tmp_path / "l.log")
    assert seen[0][-4:] == ["--provider", "higgsfield", "--model", "seedance_2_0_mini"]
    assert "--provider" not in seen[1] and "--model" not in seen[1]


# --- the surfaces that name providers ----------------------------------------------------------------------------


def test_capabilities_name_the_higgsfield_address_its_keys_and_the_verbs_that_call_it():
    document = capabilities.document()
    assert document["providers"]["higgsfield"] == {
        "base_url_env": "SPRITE_GEN_HIGGSFIELD_BASE_URL", "base_url": "https://api.higgsfield.ai",
        "key_env": "HF_CREDENTIALS", "key_env_pair": ["HF_API_KEY_ID", "HF_API_KEY_SECRET"]}
    for verb in ("gen", "gen-set", "logo", "video", "video-resume", "video-set"):
        assert "higgsfield" in document["verbs"][verb]["providers"], verb
    assert "higgsfield" not in document["verbs"]["video-extend"]["providers"]
    gen_provider = next(a for a in document["verbs"]["gen"]["args"] if a["name"] == "--provider")
    assert "higgsfield" in gen_provider["choices"]


def test_a_logo_call_on_higgsfield_is_routed_by_its_credential():
    assert logo_mod.route_of(higgsfield.AUTH_SOURCE_LOGIN) == "subscription"
    assert logo_mod.route_of(higgsfield.AUTH_SOURCE_API_KEY) == "per-call"


def test_the_provider_declares_chroma_and_no_vision():
    provider = HiggsfieldProvider()
    assert provider.name == PROVIDER_HIGGSFIELD and provider.transparency == "chroma" and provider.vision is False
    with pytest.raises(SystemExit, match="vision"):
        provider.inspect_image(Path("x.png"), Path("."), "what does it say?")


def test_higgsfield_is_a_default_only_when_the_user_names_it(monkeypatch):
    """Not the hard default, never offered by the guided flow; `SPRITE_GEN_DEFAULT_PROVIDER=higgsfield` makes it the
    user's own default, as grok — a login-first route; openai, billed per call, is one only the same way."""
    from sprite_gen.workflow.catalog import GUIDED_PROVIDERS

    assert gen.HARD_DEFAULT_PROVIDER == "codex"
    assert PROVIDER_HIGGSFIELD not in GUIDED_PROVIDERS
    monkeypatch.setenv(gen.DEFAULT_PROVIDER_ENV, "higgsfield")
    assert gen.resolve_default_provider() == ("higgsfield", None)
