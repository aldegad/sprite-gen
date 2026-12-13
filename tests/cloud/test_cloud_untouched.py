# SPDX-License-Identifier: Apache-2.0
"""What the opt-in cloud leaves alone (docs/cloud.md): the local providers and their defaults are as they were, no
verb but the cloud's own and `--provider cloud` reads the sign-in or calls its origin, and the cloud verbs need
none of the local pipeline's programs (ffmpeg, img2webp, rife-ncnn-vulkan)."""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

from cloud_service import Service, cloud, run_cli, sign_in  # noqa: F401  (cloud is a fixture)
from sprite_gen import gen
from sprite_gen.cloud import session
from sprite_gen.gen.base import ProviderRun

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "sprite_gen"


def _outside_the_cloud() -> list[Path]:
    return [p for p in sorted(PACKAGE.rglob("*.py")) if PACKAGE / "cloud" not in p.parents]


def test_no_module_outside_the_cloud_package_names_its_origin() -> None:
    host = session.DEFAULT_ORIGIN.split("//")[1]
    assert [p.relative_to(ROOT).as_posix() for p in _outside_the_cloud() if host in p.read_text(encoding="utf-8")] == []


def _cloud_imports(tree: ast.AST) -> list[ast.AST]:
    return [node for node in ast.walk(tree)
            if (isinstance(node, ast.ImportFrom) and (node.module or "").startswith("sprite_gen.cloud"))
            or (isinstance(node, ast.Import) and any(a.name.startswith("sprite_gen.cloud") for a in node.names))]


def test_only_the_verb_table_its_listing_and_gen_reach_the_cloud_package_and_gen_only_when_asked() -> None:
    reaching = {p.relative_to(ROOT).as_posix(): ast.parse(p.read_text(encoding="utf-8")) for p in _outside_the_cloud()}
    reaching = {name: tree for name, tree in reaching.items() if _cloud_imports(tree)}
    # the CLI registers the verbs, `capabilities` lists what they call, and `gen` hands `--provider cloud` over
    assert set(reaching) == {"sprite_gen/cli.py", "sprite_gen/gen/__init__.py", "sprite_gen/workflow/capabilities.py"}
    # `gen` imports it inside the branch that `--provider cloud` takes, never when the module loads
    at_load = [node for statement in reaching["sprite_gen/gen/__init__.py"].body
               if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
               for node in _cloud_imports(statement)]
    assert at_load == []


def test_the_local_providers_and_their_default_are_as_they_were() -> None:
    assert gen.PROVIDERS == ("codex", "grok", "openai", "higgsfield", "antigravity", "gflow")
    assert gen.HARD_DEFAULT_PROVIDER == "codex" and gen.EXPLICIT_ONLY_PROVIDERS == ("openai",)


def test_cloud_is_never_a_default_provider(monkeypatch) -> None:
    monkeypatch.setenv("SPRITE_GEN_DEFAULT_PROVIDER", "cloud")
    with pytest.raises(SystemExit, match="not a known provider"):
        gen.resolve_default_provider()


@pytest.mark.parametrize("argv", [["gen-set", "--run-dir", "run", "--provider", "cloud"],
                                  ["logo", "--text", "T", "--out-dir", "out", "--provider", "cloud"],
                                  ["video", "--provider", "cloud", "--image", "a.png", "--prompt", "p", "--out", "a.mp4"],
                                  # and no saved default names it
                                  ["defaults", "save", "--kind", "image", "--image-provider", "cloud"],
                                  ["defaults", "save", "--codex-unavailable", "cloud"]])
def test_no_other_generation_verb_takes_the_cloud(argv, capsys) -> None:
    assert run_cli(argv) == 2
    assert "cloud" in capsys.readouterr().err


class _Local:
    """A local provider that draws its picture itself."""

    name = "grok"
    transparency = "chroma"

    def generate(self, request, workdir):
        from PIL import Image
        Image.new("RGB", (16, 16), (20, 90, 200)).save(request.raw)
        return ProviderRun(provider=self.name, elapsed_seconds=0.0, model="local")


def test_a_local_generation_reads_no_sign_in_and_calls_nothing(cloud, tmp_path, monkeypatch, capsys) -> None:
    """Signed in to the cloud or not, a local provider's run is the run it was."""
    sign_in(cloud)
    cloud.requests.clear()

    def untouched(*_args, **_kwargs):
        raise AssertionError("a local run reached the cloud")

    monkeypatch.setattr(session, "read", untouched)
    monkeypatch.setattr(session, "auth_path", untouched)
    monkeypatch.setattr(urllib.request, "urlopen", untouched)
    monkeypatch.setattr(gen, "_make_provider", lambda name, *, keep_session: _Local())
    out = tmp_path / "local.png"
    assert run_cli(["gen", "--provider", "grok", "--prompt", "a knight", "--out", str(out)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["kind"] == "sprite-gen-image-report" and report["provider"] == "grok" and out.is_file()
    assert run_cli(["defaults", "show"]) == 0 and run_cli(["capabilities"]) == 0
    assert cloud.requests == []


@pytest.mark.parametrize("flags, key", [([], "magenta"), (["--chroma-key", "green"], "green"),
                                        (["--chroma-key", "magenta"], "magenta")])
def test_a_local_run_keys_on_the_key_it_did_before(monkeypatch, tmp_path, flags, key, capsys) -> None:
    """`--chroma-key` names the cloud's key too, and left out the cloud keeps its own (green): on a local provider
    it is magenta unless named, as it was."""
    asked: dict = {}

    class _Result:
        def to_dict(self) -> dict:
            return {"kind": "sprite-gen-image-report", "provider": "grok"}

    def generate_image(provider, prompt, out, **kwargs):
        asked.update(kwargs, provider=provider)
        return _Result()

    monkeypatch.setattr(gen, "generate_image", generate_image)
    assert run_cli(["gen", "--provider", "grok", "--prompt", "a knight", "--out", str(tmp_path / "x.png"),
                    "--transparent", *flags]) == 0
    assert asked["provider"] == "grok" and asked["chroma_key"] == key


def test_gen_still_says_its_chroma_key_is_magenta_unless_named(capsys) -> None:
    """What `capabilities` tells an agent about `gen --chroma-key` is what it told before the cloud took the flag."""
    assert run_cli(["capabilities"]) == 0
    listed = json.loads(capsys.readouterr().out)
    (chroma_key,) = [arg for arg in listed["verbs"]["gen"]["args"] if arg["name"] == "--chroma-key"]
    assert chroma_key == {"name": "--chroma-key", "default": "magenta", "choices": ["green", "magenta"]}


def test_the_default_provider_of_gen_is_resolved_as_it_was(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setenv("SPRITE_GEN_DEFAULT_PROVIDER", "grok")
    monkeypatch.setattr(gen, "_make_provider", lambda name, *, keep_session: _Local())
    assert run_cli(["gen", "--prompt", "a knight", "--out", str(tmp_path / "x.png")]) == 0
    assert json.loads(capsys.readouterr().out)["provider_resolved_from"] == "SPRITE_GEN_DEFAULT_PROVIDER"


# ---- the five commands as a person runs them, in an environment with none of the local pipeline's programs ----

TOOLS = ("ffmpeg", "img2webp", "rife-ncnn-vulkan", "codex", "grok", "higgsfield", "agy", "gflow", "node")


@pytest.mark.slow
def test_the_five_commands_run_end_to_end_with_no_ffmpeg_img2webp_or_rife_on_path(tmp_path) -> None:
    service = Service()
    origin = service.start()
    bare = tmp_path / "bin"
    bare.mkdir()
    env = {**os.environ, "PATH": str(bare), "SPRITE_GEN_CONFIG_DIR": str(tmp_path / "config"),
           "PYTHONPATH": str(ROOT), "PYTHON_COLORS": "0", "PYTHONIOENCODING": "utf-8"}
    for name in ("SPRITE_GEN_RIFE", "SPRITE_GEN_DEFAULT_PROVIDER"):
        env.pop(name, None)
    assert all(shutil.which(tool, path=env["PATH"]) is None for tool in TOOLS)
    cli = [sys.executable, "-m", "sprite_gen.cli"]

    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        done = subprocess.run([*cli, *argv], cwd=tmp_path, env=env, capture_output=True, encoding="utf-8",
                              stdin=subprocess.DEVNULL, timeout=90)
        assert done.returncode == 0, f"{argv}: {done.stderr}"
        return done

    try:
        # 1) login: the address it prints, opened by the person (here: asked for, the redirect followed)
        signing = subprocess.Popen([*cli, "login", "--origin", origin, "--no-browser", "--coupon", "COP-8K2M-9X4P"],
                                   cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL, encoding="utf-8")
        address = None
        for line in signing.stderr:
            found = re.search(r"https?://\S+/oauth/cli/authorize\S+", line)
            if found:
                address = found.group(0)
                break
        assert address, "login printed no address"
        urllib.request.urlopen(address, timeout=30).read()
        out, err = signing.communicate(timeout=60)
        assert signing.returncode == 0, err
        assert service.email in out and service.coupons == ["COP-8K2M-9X4P"]

        who = json.loads(run("whoami", "--json").stdout)
        assert who["signed_in"] is True and who["credits"] == 1600

        # 2) a still: refused with nothing sent until --yes says so
        still = tmp_path / "concept" / "caryl.png"
        asked = len(service.requests)
        refused = subprocess.run([*cli, "gen", "--provider", "cloud", "--prompt", "caryl", "--out", str(still)],
                                 cwd=tmp_path, env=env, capture_output=True, encoding="utf-8",
                                 stdin=subprocess.DEVNULL, timeout=90)
        assert refused.returncode == 2 and len(service.requests) == asked and not still.exists()
        made = json.loads(run("gen", "--provider", "cloud", "--character", "caryl", "--prompt", "caryl",
                              "--transparent", "--out", str(still), "--yes", "--json").stdout)
        # delivered on its green ground and keyed here
        assert made["charged_credits"] == 6 and (made["chroma_key"], made["keyed"]) == ("green", True)
        assert made["alpha"]["verdict"] == "real-alpha"

        # 3) a state clip and a mirrored bridge over it, on MAGI-2
        state = json.loads(run("anim", "--provider", "cloud", "--character", "caryl", "--state", "Run", "--still",
                               str(still), "--prompt", "a jogging run cycle", "--yes", "--json").stdout)
        bridge = json.loads(run("anim", "--provider", "cloud", "--character", "caryl", "--bridge", "Turn", "--from",
                                "Run:first", "--to", "Run:mirror:first", "--prompt", "turns around", "--yes",
                                "--json").stdout)
        assert [state["items"][0]["status"], bridge["items"][0]["status"]] == ["succeeded", "succeeded"]
        assert service.charged == [6, 70, 70]
        assert {a.body["model"] for a in service.requests if a.route.endswith(("/states", "/transitions"))} == {"magi_2"}

        # 4) the board's address
        assert run("open", "--character", "caryl", "--state", "Run", "--print-url").stdout == (
            f"{origin}/animator/caryl?state=Run\n")

        # 5) the pull, with normal maps drawn here
        anim_dir, sprites = tmp_path / "Assets" / "Anim" / "caryl", tmp_path / "Assets" / "Sprites"
        pulled = json.loads(run("pull", "--character", "caryl", "--out", str(anim_dir), "--sprites-out", str(sprites),
                                "--only-approved", "--with-normals", "--json").stdout)
        assert pulled["normals"] == 6 and (anim_dir / "Idle" / "idle_00_n.png").is_file()
        assert pulled["base_still"] == {"file": "caryl.png", "chroma_key": "green", "keyed_here": True}
        assert json.loads((sprites / "pivots.json").read_text(encoding="utf-8")) == {"caryl": [0.4632, 0.0]}

        run("logout")
        assert not (tmp_path / "config" / "cloud-auth.json").exists()
    finally:
        service.stop()
