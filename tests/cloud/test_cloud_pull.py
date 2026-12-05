# SPDX-License-Identifier: Apache-2.0
"""`sprite-gen pull` (docs/cloud.md): the bundle checked by its sha256 and asked for again once when the character
changed under it, `anim.json` held to the flat contract Unity's JsonUtility reads, the folder swapped in whole with
what the pull did not write kept, the base still keyed off its chroma background, `pivots.json` merged, and normal
maps drawn beside every frame and the still. Against the stand-in cloud on 127.0.0.1 (tests/cloud_service.py)."""
from __future__ import annotations

import hashlib
import io
import json
import urllib.parse
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from cloud_service import bundle, cloud, png, run_cli, sign_in  # noqa: F401  (cloud is a fixture)

BUNDLE = "/api/cli/characters/caryl/bundle"
ZIP = "/api/cli/bundles/rev{}/bundle.zip"


def _unzipped(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _tree(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def _pull(out: Path, *more: str) -> list[str]:
    return ["pull", "--character", "caryl", "--out", str(out), *more]


def _assert_keyed(laid: Path, delivered: bytes) -> None:
    """`laid` is the still `delivered` on its chroma background with that background taken out: clear at the
    corner, the figure as it was drawn."""
    figure = (24, 38)  # inside the stand-in's still (`cloud_service.bundle`, 48 x 76)
    with Image.open(io.BytesIO(delivered)) as source, Image.open(laid) as picture:
        sent, kept = source.convert("RGBA"), picture.convert("RGBA")
        assert sent.getpixel((0, 0))[3] == 255  # delivered on its key, opaque
        assert kept.getpixel((0, 0)) == (0, 0, 0, 0) and kept.getpixel(figure) == sent.getpixel(figure)


@pytest.fixture
def out(cloud, tmp_path) -> Path:
    sign_in(cloud)
    return tmp_path / "Assets" / "Art" / "Anim" / "caryl"


def test_pull_checks_the_bundle_and_lays_the_unity_tree(cloud, out, capsys) -> None:
    assert run_cli(_pull(out, "--json")) == 0
    said = json.loads(capsys.readouterr().out)
    info, fetched = cloud.requests
    assert (info.method, info.route) == ("GET", BUNDLE)
    assert info.query == {"only_approved": "false", "format": "unity"}
    assert fetched.route == ZIP.format(12) and "authorization" in info.headers

    sent = _unzipped(cloud.bundle_zip)
    laid = _tree(out)
    frames = [name for name in sent if "/" in name]
    assert set(laid) == {"anim.json", "effects_manifest.json", ".spritegen-sync.json", *frames}
    assert all(laid[name] == sent[name] for name in ("anim.json", "effects_manifest.json", *frames))
    sync = json.loads(laid[".spritegen-sync.json"])
    assert sync["kind"] == "sprite-gen-cloud-sync" and sync["character"] == "caryl"
    assert (sync["character_id"], sync["revision"], sync["origin"]) == ("char-1", 12, cloud.origin)
    assert sync["sha256"] == hashlib.sha256(cloud.bundle_zip).hexdigest()
    assert sync["files"] == sorted(["anim.json", "effects_manifest.json", *frames]) and sync["pulled_at"].endswith("Z")
    assert (said["kind"], said["revision"], said["dry_run"]) == ("sprite-gen-cloud-pull-report", 12, False)
    # the bundle names its character as an object: its id is what the record keeps
    assert said["character_id"] == "char-1"
    assert said["base_still"] == {"file": "caryl.png", "chroma_key": "green", "keyed_here": False}
    assert said["states"] == [{"name": "Idle", "frames": 2}, {"name": "Run", "frames": 3}]
    # the still and its pivots belong to the Sprites folder: without --sprites-out they are said, not laid here
    assert said["sprites"] is None and sorted(said["skipped"]) == ["caryl.png", "pivots.json"]
    assert [p.name for p in out.parent.iterdir()] == ["caryl"]  # nothing of the swap left beside it


def test_only_approved_is_asked_of_the_cloud(cloud, out) -> None:
    assert run_cli(_pull(out, "--only-approved")) == 0
    assert cloud.asked(BUNDLE)[0].query == {"only_approved": "true", "format": "unity"}


def test_a_bundle_that_is_not_the_one_the_cloud_named_changes_nothing(cloud, out, capsys) -> None:
    assert run_cli(_pull(out)) == 0
    before = _tree(out)
    cloud.bundle_zip = bundle(states={"Idle": 1})
    cloud.bundle_sha256 = "0" * 64
    assert run_cli(_pull(out)) == 1
    assert "sha256" in capsys.readouterr().err
    assert _tree(out) == before and [p.name for p in out.parent.iterdir()] == ["caryl"]


def test_a_new_pull_replaces_what_the_last_one_wrote_and_keeps_what_it_did_not(cloud, out) -> None:
    """Unity keeps its own files in the folder: a .meta beside every asset, the clips it builds. The swap takes
    the frames the last pull wrote and leaves the rest, less the .meta of a frame or state that is gone."""
    assert run_cli(_pull(out)) == 0
    unity = {"Idle.anim": b"clip", "Idle.meta": b"folder", "Idle/idle_00.png.meta": b"guid-0",
             "Idle/idle_01.png.meta": b"guid-1", "Run.meta": b"folder", "Run/run_02.png.meta": b"guid-2",
             "caryl.controller": b"controller", "notes/todo.txt": b"mine"}
    for name, data in unity.items():
        (out / name).parent.mkdir(parents=True, exist_ok=True)
        (out / name).write_bytes(data)

    cloud.bundle_zip = bundle(states={"Idle": 1, "Attack1": 2})
    cloud.revision = 13
    assert run_cli(_pull(out)) == 0
    sent = _unzipped(cloud.bundle_zip)
    laid = _tree(out)
    kept = {"Idle.anim", "Idle.meta", "Idle/idle_00.png.meta", "caryl.controller", "notes/todo.txt"}
    assert set(laid) == {"anim.json", "effects_manifest.json", ".spritegen-sync.json", "Idle/idle_00.png",
                         "Attack1/attack1_00.png", "Attack1/attack1_01.png", *kept}
    assert all(laid[name] == unity[name] for name in kept)
    assert laid["Idle/idle_00.png"] == sent["Idle/idle_00.png"] and laid["anim.json"] == sent["anim.json"]
    assert json.loads(laid[".spritegen-sync.json"])["revision"] == 13
    assert [p.name for p in out.parent.iterdir()] == ["caryl"]


def test_a_first_pull_over_an_export_with_no_sync_file_reads_its_anim_json_for_what_was_exported(cloud, out) -> None:
    old = {"anim.json": json.dumps({"character": "caryl", "states": [{"name": "Old", "files": ["Old/old_00.png"]}]}).encode(),
           "Old/old_00.png": png(), "Old/old_00_n.png": png(), "Old/old_00.png.meta": b"guid", "Old.anim": b"clip"}
    for name, data in old.items():
        (out / name).parent.mkdir(parents=True, exist_ok=True)
        (out / name).write_bytes(data)
    assert run_cli(_pull(out)) == 0
    laid = _tree(out)
    assert "Old.anim" in laid and not any(name.startswith("Old/") for name in laid)
    assert json.loads(laid["anim.json"])["states"][0]["name"] == "Idle"


def test_a_folder_that_is_not_this_characters_export_is_refused_before_anything_is_asked(cloud, out, capsys) -> None:
    """The pull replaces the folder it is given: another character's export, or a folder that is no export at
    all (the project's root, given by mistake), is not taken for this one's."""
    for held, word in (({"anim.json": json.dumps({"character": "ash_soldier", "states": []}).encode()}, "ash_soldier"),
                       ({"Assets.txt": b"mine", "Scenes/Main.unity": b"scene"}, "not empty")):
        for name, data in held.items():
            (out / name).parent.mkdir(parents=True, exist_ok=True)
            (out / name).write_bytes(data)
        before = _tree(out)
        assert run_cli(_pull(out)) == 1
        assert word in capsys.readouterr().err and cloud.requests == [] and _tree(out) == before
        for name in held:
            (out / name).unlink()
    assert run_cli(_pull(out)) == 0  # emptied, the folder is taken: the empty Scenes folder is kept in it
    assert (out / "Scenes").is_dir() and (out / "anim.json").is_file()


def test_a_file_the_engine_wrote_while_the_bundle_came_down_is_kept(cloud, out, monkeypatch) -> None:
    from sprite_gen.cloud import pull

    assert run_cli(_pull(out)) == 0
    drawing = pull.read_bundle

    def late(data, character, *more):
        (out / "Idle.anim").write_bytes(b"clip")  # Unity built it between the folder's first reading and the swap
        return drawing(data, character, *more)

    monkeypatch.setattr(pull, "read_bundle", late)
    assert run_cli(_pull(out)) == 0
    assert (out / "Idle.anim").read_bytes() == b"clip"


def test_dry_run_writes_nothing_and_says_what_would_change(cloud, out, capsys) -> None:
    assert run_cli(_pull(out)) == 0
    (out / "Idle.anim").write_bytes(b"clip")
    before = _tree(out)
    capsys.readouterr()
    cloud.bundle_zip = bundle(states={"Idle": 1, "Attack1": 1})
    assert run_cli(_pull(out, "--dry-run", "--with-normals", "--json")) == 0
    said = json.loads(capsys.readouterr().out)
    assert _tree(out) == before and [p.name for p in out.parent.iterdir()] == ["caryl"]
    assert said["dry_run"] is True
    assert said["files"]["added"] == ["Attack1/attack1_00.png", "Attack1/attack1_00_n.png", "Idle/idle_00_n.png"]
    assert said["files"]["removed"] == ["Idle/idle_01.png", "Run/run_00.png", "Run/run_01.png", "Run/run_02.png"]
    assert said["files"]["kept"] == ["Idle.anim"]


def test_pivots_are_merged_keeping_every_key_already_there_and_the_base_still_is_laid(cloud, out, capsys) -> None:
    sprites = out.parent.parent / "Sprites"
    sprites.mkdir(parents=True)
    (sprites / "pivots.json").write_text(json.dumps({"hero": [0.4632, 0.0], "caryl": [0.1, 0.0],
                                                     "smith": [0.5393, 0.0]}, indent=2), encoding="utf-8")
    (sprites / "hero.png").write_bytes(png())
    cloud.bundle_zip = bundle(pivots={"caryl": [0.5, 0.01]})
    assert run_cli(_pull(out, "--sprites-out", str(sprites), "--json")) == 0
    said = json.loads(capsys.readouterr().out)
    merged = json.loads((sprites / "pivots.json").read_text(encoding="utf-8"))
    assert merged == {"hero": [0.4632, 0.0], "caryl": [0.5, 0.01], "smith": [0.5393, 0.0]}
    assert list(merged) == ["hero", "caryl", "smith"]  # a key already there keeps its place
    _assert_keyed(sprites / "caryl.png", _unzipped(cloud.bundle_zip)["caryl.png"])
    assert sorted(p.name for p in sprites.iterdir()) == ["caryl.png", "hero.png", "pivots.json"]
    assert said["sprites"] == {"dir": str(sprites.resolve()), "files": ["caryl.png", "pivots.json"]}
    assert said["base_still"] == {"file": "caryl.png", "chroma_key": "green", "keyed_here": True}
    assert said["skipped"] == [] and "pivots.json" not in _tree(out) and "caryl.png" not in _tree(out)


def test_a_pivots_file_that_is_not_an_object_stops_the_pull_before_anything_is_written(cloud, out) -> None:
    sprites = out.parent.parent / "Sprites"
    sprites.mkdir(parents=True)
    (sprites / "pivots.json").write_text("[1, 2]", encoding="utf-8")
    assert run_cli(_pull(out, "--sprites-out", str(sprites))) == 1
    assert not out.exists() and (sprites / "pivots.json").read_text(encoding="utf-8") == "[1, 2]"


def test_with_normals_draws_a_normal_map_beside_every_frame_and_the_still(cloud, out, capsys) -> None:
    sprites = out.parent.parent / "Sprites"
    assert run_cli(_pull(out, "--sprites-out", str(sprites), "--with-normals", "--json")) == 0
    said = json.loads(capsys.readouterr().out)
    frames = sorted(p for p in out.rglob("*.png") if not p.stem.endswith("_n"))
    assert len(frames) == 5 and said["normals"] == 6
    for frame in [*frames, sprites / "caryl.png"]:
        normal = frame.with_name(f"{frame.stem}_n.png")
        with Image.open(frame) as picture, Image.open(normal) as drawn:
            assert drawn.mode == "RGB" and drawn.size == picture.size
            clear = picture.convert("RGBA").getpixel((0, 0))
            assert clear[3] == 0 and drawn.getpixel((0, 0)) == (128, 128, 255)  # flat under full transparency
            assert len(drawn.getcolors(maxcolors=1 << 16)) > 1  # and a shape where the figure is
    sync = json.loads((out / ".spritegen-sync.json").read_text(encoding="utf-8"))
    assert "Idle/idle_00_n.png" in sync["files"] and sync["with_normals"] is True
    assert said["sprites"]["files"] == ["caryl.png", "caryl_n.png", "pivots.json"]


def test_a_base_still_on_magenta_is_keyed_on_magenta(cloud, out, capsys) -> None:
    sprites = out.parent.parent / "Sprites"
    cloud.bundle_zip = bundle(still_key="magenta")
    cloud.base_still_key = "magenta"
    assert run_cli(_pull(out, "--sprites-out", str(sprites), "--json")) == 0
    _assert_keyed(sprites / "caryl.png", _unzipped(cloud.bundle_zip)["caryl.png"])
    said = json.loads(capsys.readouterr().out)
    assert said["base_still"] == {"file": "caryl.png", "chroma_key": "magenta", "keyed_here": True}


def test_a_base_still_not_on_the_key_the_bundle_names_changes_nothing(cloud, out, capsys) -> None:
    """Keyed on a colour it is not drawn on, the matte would take the figure with the ground: refused before the
    folder is touched."""
    sprites = out.parent.parent / "Sprites"
    cloud.base_still_key = "magenta"  # the zip's still is on green
    assert run_cli(_pull(out, "--sprites-out", str(sprites))) == 1
    assert "magenta" in capsys.readouterr().err and not out.exists() and not sprites.exists()


def test_a_bundle_with_no_base_still_lays_none(cloud, out, capsys) -> None:
    sprites = out.parent.parent / "Sprites"
    cloud.bundle_zip = bundle(still=False)
    assert run_cli(_pull(out, "--sprites-out", str(sprites), "--with-normals", "--json")) == 0
    said = json.loads(capsys.readouterr().out)
    assert said["base_still"] is None and said["sprites"]["files"] == ["pivots.json"]


def test_a_base_still_the_bundle_names_and_does_not_hold_is_refused(cloud, out, monkeypatch, capsys) -> None:
    answer = cloud.answer

    def naming_another(asked):
        status, headers, data = answer(asked)
        if asked.route == BUNDLE:
            data = {**data, "base_still": {"file": "ghost.png", "chroma_key": "green", "keyed": False}}
        return status, headers, data

    monkeypatch.setattr(cloud, "answer", naming_another)
    assert run_cli(_pull(out)) == 1
    assert "ghost.png" in capsys.readouterr().err and not out.exists()


def test_a_bundle_the_character_changed_under_is_asked_for_again_once(cloud, out, capsys) -> None:
    """The signed address is the bundle as it was asked for: edited since, the download is 409 bundle_changed,
    and the pull asks for the bundle again and lays the new one."""
    cloud.edits = [bundle(states={"Idle": 1, "Attack1": 2})]
    assert run_cli(_pull(out, "--json")) == 0
    printed = capsys.readouterr()
    assert [a.route for a in cloud.requests] == [BUNDLE, ZIP.format(12), BUNDLE, ZIP.format(13)]
    said = json.loads(printed.out)
    assert said["revision"] == 13 and said["states"] == [{"name": "Idle", "frames": 1}, {"name": "Attack1", "frames": 2}]
    assert (out / "Attack1" / "attack1_01.png").is_file()
    assert json.loads((out / ".spritegen-sync.json").read_text(encoding="utf-8"))["revision"] == 13
    assert "changed" in printed.err


def test_a_bundle_changed_again_on_the_second_ask_changes_nothing(cloud, out, capsys) -> None:
    cloud.edits = [bundle(states={"Idle": 1}), bundle(states={"Idle": 2})]
    assert run_cli(_pull(out)) == 1
    assert [a.route for a in cloud.requests] == [BUNDLE, ZIP.format(12), BUNDLE, ZIP.format(13)]
    assert "bundle_changed" in capsys.readouterr().err and not out.exists()


def test_an_empty_bundle_is_said_with_the_way_to_fill_it(cloud, out, capsys) -> None:
    cloud.bundle_empty = True
    assert run_cli(_pull(out, "--only-approved")) == 1
    err = capsys.readouterr().err
    assert "409 bundle_empty" in err and "sprite-gen open" in err and not out.exists()


def _anim(**changes) -> dict:
    state = {"name": "Idle", "clip": "job_idle", "files": ["Idle/idle_00.png"], "loop": True, "pivot": [0.48, 0.0],
             "fps": 25.0}
    document = {"character": "caryl", "height": 2.35, "ppu": 161.7021, "pure_motion": True, "states": [state]}
    for key, value in changes.items():
        target = document if key in document else state
        if value is ...:
            del target[key]
        else:
            target[key] = value
    return document


@pytest.mark.parametrize("anim", [
    _anim(pivot=[[0.48, 0.0]]),  # a nested array: JsonUtility reads none
    _anim(pivot=[0.48]),
    _anim(pivot={"x": 0.48, "y": 0.0}),
    _anim(files="Idle/idle_00.png"),
    _anim(files=[]),
    _anim(files=["Idle/idle_09.png"]),  # a frame the bundle does not hold
    _anim(files=["../idle_00.png"]),
    _anim(fps=...),
    _anim(fps="25"),
    _anim(loop="yes"),
    _anim(name=""),
    _anim(footfalls=[1.5]),
    _anim(phase_marks=[[0.2, 0.4]]),
    _anim(foot_speeds={"a": 1}),
    _anim(after=[1]),
    _anim(states={"Idle": {}}),  # a dictionary of states
    _anim(states=[]),
    _anim(ppu=...),
    _anim(pure_motion=1),
    _anim(character="ash_soldier"),  # another character's bundle
], ids=lambda anim: json.dumps(anim)[:60])
def test_an_anim_json_unity_could_not_read_is_refused_and_the_folder_left_as_it_was(cloud, out, anim, capsys) -> None:
    assert run_cli(_pull(out)) == 0
    before = _tree(out)
    capsys.readouterr()
    cloud.bundle_zip = bundle(states={"Idle": 1}, anim=anim)
    assert run_cli(_pull(out)) == 1
    assert "anim.json" in capsys.readouterr().err
    assert _tree(out) == before and [p.name for p in out.parent.iterdir()] == ["caryl"]


def test_the_fields_unity_does_not_read_are_let_through(cloud, out) -> None:
    """export_anim.py's own anim.json carries more than ProjectSetup's classes name (`cuts`, `source_frames`);
    JsonUtility skips them."""
    cloud.bundle_zip = bundle(states={"Idle": 1}, anim={**_anim(cuts=[[27, 38]], source_frames=[0, 2]), "spec": "x.json"})
    assert run_cli(_pull(out)) == 0


@pytest.mark.parametrize("name", ["../evil.png", "/abs/evil.png", "Idle/../../evil.png"])
def test_a_zip_entry_that_leaves_the_folder_is_refused(cloud, out, name) -> None:
    cloud.bundle_zip = bundle(extra={name: png()})
    assert run_cli(_pull(out)) == 1
    assert not out.exists() and not (out.parent.parent / "evil.png").exists()


def test_a_signed_address_on_another_host_is_fetched_without_the_token(cloud, out) -> None:
    port = urllib.parse.urlsplit(cloud.origin).port
    cloud.signed_host = f"localhost:{port}"
    assert run_cli(_pull(out)) == 0
    info, fetched = cloud.requests
    assert "authorization" in info.headers and "authorization" not in fetched.headers


def test_a_file_named_at_plain_http_on_another_machine_is_not_fetched(cloud, out, capsys) -> None:
    """Refused by its address, before any connection: the name below resolves nowhere and is never looked up."""
    cloud.signed_host = "files.example.invalid"
    assert run_cli(_pull(out)) == 1
    assert "plain http" in capsys.readouterr().err and not out.exists()
    assert [a.path.split("?")[0] for a in cloud.requests] == ["/api/cli/characters/caryl/bundle"]


def test_the_folder_name_unity_reads_the_character_by_is_said_when_it_differs(cloud, tmp_path, capsys) -> None:
    sign_in(cloud)
    assert run_cli(["pull", "--character", "caryl", "--out", str(tmp_path / "hero"), "--json"]) == 0
    (warning,) = json.loads(capsys.readouterr().out)["warnings"]
    assert "hero" in warning and "caryl" in warning


def test_signed_out_it_names_the_login_and_sends_nothing(cloud, tmp_path, capsys) -> None:
    assert run_cli(_pull(tmp_path / "caryl")) == 1
    assert cloud.requests == [] and "sprite-gen login" in capsys.readouterr().err
