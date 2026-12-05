# SPDX-License-Identifier: Apache-2.0
"""`sprite-gen pull` (docs/cloud.md): a character's frames from the cloud into a game project's folder.

The cloud zips what the board approved as the tree Unity's importer reads: `anim.json` and each state's frames,
with the effects manifest, the base still and its `pivots.json` beside them. The pull, in order:

1. asks for the bundle (`GET /api/cli/characters/:slug/bundle`: the character as an object, the revision, the
   zip's sha256 and signed address, and the base still), downloads the zip and checks it against the sha256 the
   cloud named. The address is the bundle as it was asked for: a character edited since answers 409
   `bundle_changed`, and the bundle is asked for again once;
2. reads the zip in memory and holds it to the contract before anything is written: no entry that leaves the
   folder, an `anim.json` that Unity's JsonUtility can read (flat arrays only, every field of the type the
   importer's classes declare), every frame it names present and a PNG, and the base still `base_still` names;
3. builds the new folder beside `--out`: the bundle's files, a normal map beside each frame with
   `--with-normals` (`normals`, drawn here), the record of what it wrote (`.spritegen-sync.json`), and every
   file of the old folder the pull did not write (Unity's `.meta` files and the clips and controllers it built),
   less the `.meta` of a frame or state that is gone;
4. swaps the folder in whole, so the project never holds half of an export;
5. with `--sprites-out`, lays the base still there and merges the bundle's pivots into the `pivots.json` already
   there, keeping every key it has. The frames come with their background out, the base still on the chroma key
   it was drawn on (`base_still.keyed: false`): it is keyed here first (`still.key_background`), so it is laid
   as a cut-out and its normal map has a silhouette to bend (on the opaque still it would be flat).

`--dry-run` does 1 and 2 and says what 3 to 5 would change. A failure at any step leaves the project as it was.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import stat
import sys
import urllib.parse
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from PIL import Image, UnidentifiedImageError

from sprite_gen.gen import chroma
from sprite_gen.gen.base import PNG_MAGIC
from sprite_gen.spec.runio import atomic_write_set, inside_folder, new_stage, same_folder

from . import client, names, normals, session, still as cloud_still

WHO = "pull"
KIND_REPORT = "sprite-gen-cloud-pull-report"
KIND_SYNC = "sprite-gen-cloud-sync"
SYNC_FILE = ".spritegen-sync.json"
SYNC_VERSION = 1
ANIM_FILE = "anim.json"
EFFECTS_FILE = "effects_manifest.json"
PIVOTS_FILE = "pivots.json"
META = ".meta"  # Unity keeps one beside every asset and folder
SHA256 = re.compile(r"[0-9a-f]{64}")
MAX_ENTRIES = 100_000
MAX_UNPACKED_BYTES = 4 * 1024 ** 3


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--character", required=True, metavar="SLUG", help="the character to pull")
    parser.add_argument("--out", required=True, type=Path, metavar="DIR", help="the character's animation folder in "
                        "the project (Unity: Assets/.../Anim/<character>). It is replaced whole; what the pull did "
                        "not write there (.meta files, Unity's own clips) is kept")
    parser.add_argument("--sprites-out", type=Path, metavar="DIR", help="the project's stills folder: the base "
                        "still is laid here and pivots.json merged, keeping every key already in it. Without it "
                        "neither is written")
    parser.add_argument("--only-approved", action="store_true", help="only the states approved on the board")
    parser.add_argument("--with-normals", action="store_true", help="draw a normal map (<name>_n.png) beside every "
                        "frame and the still, on this machine: no cloud credit, Pillow and NumPy alone")
    parser.add_argument("--dry-run", action="store_true", help="download and check the bundle, say what would "
                        "change, write nothing")
    parser.add_argument("--json", action="store_true", help="print one JSON object")


# ---- the bundle, read in memory and held to the contract ----


def _refuse(why: str) -> SystemExit:
    return SystemExit(f"pull: {why}; nothing was changed")


def safe_name(name: str) -> str | None:
    """`name` as a path inside the folder (forward slashes), or None where it would leave it."""
    if not name or "\\" in name or "\x00" in name or name.startswith("/") or re.match(r"[A-Za-z]:", name):
        return None
    parts = PurePosixPath(name).parts
    if not parts or any(part in ("..", ".") for part in parts):
        return None
    return "/".join(parts)


def _unzip(data: bytes) -> dict[str, bytes]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as exc:
        raise _refuse(f"the bundle is not a zip ({exc})") from exc
    with archive:
        entries = [info for info in archive.infolist() if not info.is_dir()]
        if len(entries) > MAX_ENTRIES or sum(info.file_size for info in entries) > MAX_UNPACKED_BYTES:
            raise _refuse("the bundle unpacks to more than a character's export could be")
        files: dict[str, bytes] = {}
        for info in entries:
            name = safe_name(info.filename)
            if name is None or stat.S_ISLNK(info.external_attr >> 16):
                raise _refuse(f"the bundle holds an entry that leaves the folder or is a link ({info.filename!r})")
            if name in files:
                raise _refuse(f"the bundle holds {name} twice")
            try:
                files[name] = archive.read(info)
            except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
                raise _refuse(f"the bundle's {name} cannot be read ({exc})") from exc
    return files


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _flat(value: Any, each) -> bool:
    return isinstance(value, list) and all(each(item) for item in value)


def _text(value: Any) -> bool:
    return isinstance(value, str)


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def check_anim(document: Any, character: str, present: set[str]) -> list[dict[str, Any]]:
    """Hold `anim.json` to the flat contract Unity's JsonUtility reads into the importer's classes: its states.

    JsonUtility reads no nested array and no dictionary, takes a field of another type as its default without a
    word, and skips a field its class does not declare. So every declared field is checked for its type (a state
    with a `pivot` of the wrong shape would import at the default pivot, silently), and a field the classes do not
    declare is let through."""
    def bad(why: str) -> SystemExit:
        return _refuse(f"the bundle's {ANIM_FILE} is not the export contract: {why}")

    if not isinstance(document, dict):
        raise bad("it is not an object")
    if document.get("character") != character:
        raise bad(f"it is {document.get('character')!r}'s, not {character!r}'s")
    for key in ("height", "ppu"):
        if not _number(document.get(key)) or document[key] <= 0:
            raise bad(f"{key} is not a positive number")
    if not isinstance(document.get("pure_motion"), bool):
        raise bad("pure_motion is not true or false")
    states = document.get("states")
    if not isinstance(states, list):
        raise bad("states is not a list of states (JsonUtility reads no dictionary)")
    if not states:
        raise bad("it holds no state, so there is nothing to lay (with --only-approved: approve a state on the "
                  "board first, `sprite-gen open`)")
    seen: set[str] = set()
    for index, state in enumerate(states):
        if not isinstance(state, dict):
            raise bad(f"states[{index}] is not an object")
        name = state.get("name")
        if not isinstance(name, str) or not name:
            raise bad(f"states[{index}] has no name")
        where = f"state {name}"
        if name in seen:
            raise bad(f"{where} is there twice")
        seen.add(name)
        if not isinstance(state.get("clip"), str):
            raise bad(f"{where}: clip is not text")
        files = state.get("files")
        if not _flat(files, _text) or not files:
            raise bad(f"{where}: files is not a list of frame paths")
        for path in files:
            if safe_name(path) != path or not normals.is_sprite(path):
                raise bad(f"{where}: {path!r} is not a frame's path inside the folder")
            if path not in present:
                raise bad(f"{where}: the bundle holds no {path}")
        if not isinstance(state.get("loop"), bool):
            raise bad(f"{where}: loop is not true or false")
        pivot = state.get("pivot")
        if not _flat(pivot, _number) or len(pivot) != 2:
            raise bad(f"{where}: pivot is not two numbers (JsonUtility reads no nested array)")
        if not _number(state.get("fps")) or state["fps"] <= 0:
            raise bad(f"{where}: fps is not a positive number")
        for key, each, what in (("phase_marks", _number, "numbers"), ("foot_speeds", _number, "numbers"),
                                ("footfalls", _whole, "whole numbers"), ("after", _text, "state names")):
            if key in state and state[key] is not None and not _flat(state[key], each):
                raise bad(f"{where}: {key} is not a flat list of {what}")
        if "ground_speed" in state and state["ground_speed"] is not None and not _number(state["ground_speed"]):
            raise bad(f"{where}: ground_speed is not a number")
    return states


def base_still(info: dict[str, Any]) -> dict[str, Any] | None:
    """The base still the bundle's answer names (`base_still`: its file in the zip, the chroma key it was drawn on,
    whether that is out), checked, or None where it names none."""
    named = info.get("base_still")
    if named is None:
        return None
    file = named.get("file") if isinstance(named, dict) else None
    if not isinstance(file, str) or "/" in file or safe_name(file) != file or not normals.is_sprite(file):
        raise _refuse(f"the bundle names a base still that is not a PNG at the zip's root ({named!r})")
    keyed = named.get("keyed") is True
    if not keyed and named.get("chroma_key") not in chroma.KEYS:
        raise _refuse(f"the bundle's base still {file} is on a chroma key this pull does not know "
                      f"({named.get('chroma_key')!r}, not one of {', '.join(sorted(chroma.KEYS))})")
    return {"file": file, "chroma_key": named.get("chroma_key"), "keyed": keyed}


def read_bundle(data: bytes, character: str, still_name: str | None = None) -> dict[str, Any]:
    """The bundle's parts, checked: `anim` (bytes as delivered), `states`, `frames`, and what it carries beside
    them (`effects`, `pivots`, `still`: the base still at `still_name`, which the zip must hold, or else at
    `<slug>.png` where it has one), with the names of entries the contract does not name (`ignored`)."""
    files = _unzip(data)
    if ANIM_FILE not in files:
        raise _refuse(f"the bundle holds no {ANIM_FILE}")
    try:
        document = json.loads(files[ANIM_FILE].decode("utf-8"))
    except ValueError as exc:
        raise _refuse(f"the bundle's {ANIM_FILE} is not JSON ({exc})") from exc
    states = check_anim(document, character, set(files))
    frames = {path: files[path] for state in states for path in state["files"]}
    for path, frame in frames.items():
        if frame[:8] != PNG_MAGIC:
            raise _refuse(f"the bundle's {path} is not a PNG")
    pivots = None
    if PIVOTS_FILE in files:
        try:
            pivots = json.loads(files[PIVOTS_FILE].decode("utf-8"))
        except ValueError as exc:
            raise _refuse(f"the bundle's {PIVOTS_FILE} is not JSON ({exc})") from exc
        if not isinstance(pivots, dict) or not all(_flat(v, _number) and len(v) == 2 for v in pivots.values()):
            raise _refuse(f"the bundle's {PIVOTS_FILE} is not an object of name: [x, y]")
    if still_name is not None and still_name not in files:
        raise _refuse(f"the bundle names its base still {still_name} and holds none")
    still_name = still_name or f"{character}.png"
    still = files.get(still_name)
    if still is not None and still[:8] != PNG_MAGIC:
        raise _refuse(f"the bundle's {still_name} is not a PNG")
    named = {ANIM_FILE, EFFECTS_FILE, PIVOTS_FILE, still_name, *frames}
    return {"anim": files[ANIM_FILE], "document": document, "states": states, "frames": frames,
            "effects": files.get(EFFECTS_FILE), "pivots": pivots, "still": still, "still_name": still_name,
            "ignored": sorted(set(files) - named)}


# ---- the folder already there: what the last pull wrote, and what it did not ----


def _old_entries(out: Path) -> tuple[list[str], list[str]]:
    """What `out` holds: its files (links among them) and its empty folders, as paths inside it."""
    files, empty = [], []
    for folder, dirnames, filenames in os.walk(out):
        base = Path(folder)
        links = [name for name in dirnames if (base / name).is_symlink()]
        dirnames[:] = [name for name in dirnames if name not in links]
        files += [(base / name).relative_to(out).as_posix() for name in (*filenames, *links)]
        if not dirnames and not filenames and not links and base != out:
            empty.append(base.relative_to(out).as_posix())
    return sorted(files), sorted(empty)


def _owned_before(out: Path, old_files: list[str], character: str) -> set[str]:
    """The files of `out` an export wrote: the last pull's record, or for a folder exported another way the
    frames its `anim.json` names. A frame's normal map is the export's too, whoever drew it: it is that frame's
    shape and stale without it."""
    owned: set[str] = set()
    sync = out / SYNC_FILE
    exported = None
    for path, read in ((sync, lambda d: d.get("files") if d.get("kind") == KIND_SYNC else None),
                       (out / ANIM_FILE, lambda d: [f for s in d.get("states") or [] if isinstance(s, dict)
                                                    for f in s.get("files") or []])):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            listed = read(document) if isinstance(document, dict) else None
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        if not isinstance(listed, list):
            continue
        if isinstance(document.get("character"), str) and document["character"] != character:
            raise _refuse(f"--out {out} holds {document['character']!r}'s export ({path.name}); pulling "
                          f"{character!r} into it would replace it")
        exported = [name for name in listed if isinstance(name, str) and safe_name(name) == name]
        break
    if exported is None:
        if old_files:
            raise _refuse(f"--out {out} is not empty and holds neither {SYNC_FILE} nor {ANIM_FILE}: it is not a "
                          "character's export folder, and the pull replaces the folder it is given. Name the "
                          "character's own folder, or a new one")
        return owned
    owned.update((ANIM_FILE, EFFECTS_FILE, SYNC_FILE, *exported))
    owned.update(normals.normal_name(name) for name in exported if normals.is_sprite(name))
    return owned


def survey(out: Path, character: str) -> dict[str, Any]:
    """What `out` holds now, read with nothing asked and nothing touched: its `files`, its `empty` folders, and
    which of the files an export wrote (`owned`). A folder that is another character's export, or no export at
    all, is refused here."""
    if not out.is_dir():
        return {"files": [], "empty": [], "owned": set()}
    files, empty = _old_entries(out)
    return {"files": files, "empty": empty, "owned": _owned_before(out, files, character)}


def plan(there: dict[str, Any], new_files: set[str]) -> dict[str, Any]:
    """What the swap does to the folder `survey` read, with nothing touched: the files `added`, `updated`,
    `removed` and `kept`, and the empty folders carried over (`folders`)."""
    old_files, old_empty, owned = there["files"], there["empty"], there["owned"]
    old = set(old_files)
    gone = (owned & old) - new_files
    foreign = old - owned - new_files
    # the .meta of an exported file that is gone goes with it
    stale = {name for name in foreign if name.endswith(META) and name[:-len(META)] in gone}
    kept = foreign - stale
    # and so does the .meta of a folder that is gone: one the old tree had and the new one has no file under
    old_folders = {parent.as_posix() for name in old for parent in PurePosixPath(name).parents} | set(old_empty)
    while True:
        folders = {parent.as_posix() for name in (new_files | kept) for parent in PurePosixPath(name).parents}
        folders |= set(old_empty)
        orphaned = {name for name in kept if name.endswith(META) and name[:-len(META)] in old_folders
                    and name[:-len(META)] not in folders}
        if not orphaned:
            break
        kept -= orphaned
        stale |= orphaned
    listed = lambda names_: sorted(name for name in names_ if name != SYNC_FILE)  # noqa: E731
    return {"added": listed(new_files - old), "updated": listed(new_files & old), "removed": listed(gone | stale),
            "kept": listed(kept), "folders": sorted(old_empty)}


def _carry(old: Path, stage: Path, kept: list[str], folders: list[str]) -> None:
    """Bring the files the pull did not write from the old folder into the new one: a hard link where the
    filesystem makes one (the same file, at once), else a copy. A link is made again as the link it was."""
    for name in folders:
        (stage / name).mkdir(parents=True, exist_ok=True)
    for name in kept:
        source, target = old / name, stage / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            os.symlink(os.readlink(source), target)
            continue
        try:
            os.link(source, target)
        except OSError:
            shutil.copy2(source, target)


def _swap(stage: Path, out: Path) -> None:
    """Put `stage` where `out` is, whole: the old folder steps aside, the new one takes its name, and the old one
    is removed. Where the new one cannot take the name, the old one is put back."""
    aside = None
    if out.exists():
        aside = out.parent / f".{out.name}.{os.getpid()}-{secrets.token_hex(4)}.old"
        os.rename(out, aside)
    try:
        os.rename(stage, out)
    except BaseException:
        if aside is not None:
            os.rename(aside, out)
        raise
    if aside is not None:
        shutil.rmtree(aside, ignore_errors=True)
        if aside.exists():
            print(f"pull: the old folder could not be removed whole; what is left of it is at {aside}", file=sys.stderr)


# ---- the stills folder: the base still and the merged pivots ----


def _existing_pivots(sprites: Path) -> dict[str, Any]:
    path = sprites / PIVOTS_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise _refuse(f"cannot read {path}: {exc}") from exc
    try:
        pivots = json.loads(raw)
    except ValueError as exc:
        raise _refuse(f"{path} is not JSON ({exc}), so the bundle's pivots cannot be merged into it") from exc
    if not isinstance(pivots, dict):
        raise _refuse(f"{path} is not an object of name: [x, y], so the bundle's pivots cannot be merged into it")
    return pivots


def _still_normal(still: bytes, name: str) -> bytes:
    try:
        with Image.open(io.BytesIO(still)) as source:
            rgba = source.convert("RGBA")
    except (OSError, ValueError, UnidentifiedImageError) as exc:
        raise _refuse(f"the bundle's {name} is not a picture ({exc})") from exc
    return normals.encode(rgba, scale=normals.still_scale(rgba.height))


# ---- the run ----


def run(**kwargs: object) -> int:
    args = client.parsed("sprite-gen pull", add_arguments, kwargs)
    character = names.slug(args.character, who=WHO)
    out = Path(args.out).expanduser().resolve()
    sprites = Path(args.sprites_out).expanduser().resolve() if args.sprites_out else None
    if out.exists() and not out.is_dir():
        raise _refuse(f"--out {out} is a file, not a folder")
    if sprites is not None:
        if sprites.exists() and not sprites.is_dir():
            raise _refuse(f"--sprites-out {sprites} is a file, not a folder")
        if same_folder(sprites, out) or inside_folder(sprites, out) or inside_folder(out, sprites):
            raise _refuse(f"--sprites-out {sprites} and --out {out} lie inside one another; the animation folder "
                          "is replaced whole, so the stills folder is another one")
    pivots_there = _existing_pivots(sprites) if sprites is not None else {}
    there = survey(out, character)  # a folder the pull must not replace is refused before anything is asked

    origin = session.signed_in(WHO)["origin"]
    info, data, sha256 = _download(character, only_approved=bool(args.only_approved))
    named_still = base_still(info)
    character_id = info["character"].get("id") if isinstance(info.get("character"), dict) else None
    bundle = read_bundle(data, character, named_still["file"] if named_still else None)

    tree: dict[str, bytes] = {ANIM_FILE: bundle["anim"], **bundle["frames"]}
    if bundle["effects"] is not None:
        tree[EFFECTS_FILE] = bundle["effects"]
    drawn = sorted(normals.normal_name(name) for name in bundle["frames"]) if args.with_normals else []
    exported = sorted({*tree, *drawn})
    changes = plan(there, {*exported, SYNC_FILE})

    still_bytes, keyed_here = bundle["still"], False
    if sprites is not None and still_bytes is not None and named_still and not named_still["keyed"] and not args.dry_run:
        # the base still is delivered on its chroma key: keyed here before it is laid and its normal map drawn
        still_bytes = cloud_still.key_background(still_bytes, named_still["chroma_key"],
                                                 label=f"pull: the bundle's {bundle['still_name']}",
                                                 then="nothing was changed")
        keyed_here = True
    beside = {name: data_ for name, data_ in ((bundle["still_name"], still_bytes),) if data_ is not None}
    merged = None
    if bundle["pivots"] is not None:
        merged = {**pivots_there, **bundle["pivots"]}
    sprite_files: dict[str, bytes | str] = {}
    if sprites is not None:
        sprite_files.update(beside)
        if args.with_normals and still_bytes is not None:
            sprite_files[normals.normal_name(bundle["still_name"])] = (
                b"" if args.dry_run else _still_normal(still_bytes, bundle["still_name"]))
        if merged is not None:
            sprite_files[PIVOTS_FILE] = json.dumps(merged, ensure_ascii=False, indent=2) + "\n"
    skipped = [] if sprites is not None else sorted([*beside, *([PIVOTS_FILE] if merged is not None else [])])

    warnings = []
    if out.name != character:
        warnings.append(f"the folder is named {out.name} and the export is {character}'s: Unity's importer reads a "
                        f"character's frames from the folder of its name (Anim/{character})")
    if bundle["ignored"]:
        warnings.append("the bundle holds entries the export contract does not name; they were not laid: "
                        + ", ".join(bundle["ignored"][:8]) + (" …" if len(bundle["ignored"]) > 8 else ""))

    if not args.dry_run:
        changes = _lay(
            out, character, tree, drawn,
            scale=normals.frame_scale(bundle["document"]["ppu"], bundle["document"]["height"]),
            sync={"kind": KIND_SYNC, "version": SYNC_VERSION, "character": character,
                  "character_id": character_id, "origin": origin, "revision": info.get("revision"),
                  "sha256": sha256, "only_approved": bool(args.only_approved),
                  "with_normals": bool(args.with_normals),
                  "pulled_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "files": exported,
                  "sprites": sorted(sprite_files)})
        if sprites is not None and sprite_files:
            try:
                sprites.mkdir(parents=True, exist_ok=True)
                atomic_write_set({sprites / name: payload for name, payload in sprite_files.items()})
            except OSError as exc:
                raise SystemExit(f"pull: the frames are laid at {out}, and the still and pivots could not be "
                                 f"written to {sprites}: {exc}") from exc

    normal_count = len(drawn) + sum(1 for name in sprite_files if name.endswith(normals.SUFFIX + ".png"))
    payload = {
        "kind": KIND_REPORT, "character": character, "character_id": character_id, "origin": origin,
        "revision": info.get("revision"), "sha256": sha256, "only_approved": bool(args.only_approved),
        "with_normals": bool(args.with_normals), "dry_run": bool(args.dry_run), "out": str(out),
        "base_still": ({"file": named_still["file"], "chroma_key": named_still["chroma_key"], "keyed_here": keyed_here}
                       if named_still else None),
        "states": [{"name": state["name"], "frames": len(state["files"])} for state in bundle["states"]],
        "files": {key: changes[key] for key in ("added", "updated", "removed", "kept")}, "normals": normal_count,
        "sprites": {"dir": str(sprites), "files": sorted(sprite_files)} if sprites is not None else None,
        "skipped": skipped, "warnings": warnings}
    verb = "would lay" if args.dry_run else "laid"
    lines = [f"{character} revision {info.get('revision')}: {verb} {len(bundle['states'])} states, "
             f"{len(bundle['frames'])} frames" + (f", {normal_count} normal maps" if normal_count else "")
             + f" at {out}",
             f"  {len(changes['added'])} added, {len(changes['updated'])} updated, {len(changes['removed'])} removed, "
             f"{len(changes['kept'])} kept (not the pull's)"]
    if sprites is not None and sprite_files:
        lines.append(f"  {verb} {', '.join(sorted(sprite_files))} at {sprites}")
    if skipped:
        lines.append(f"  not written without --sprites-out: {', '.join(skipped)}")
    lines += [f"  warning: {warning}" for warning in warnings]
    client.say(payload, lines, as_json=args.json)
    return 0


def _download(character: str, *, only_approved: bool) -> tuple[dict[str, Any], bytes, str]:
    """The bundle's answer, the zip's bytes and their sha256, checked against the sha256 the answer named. A
    download the cloud answers 409 `bundle_changed` (the character was edited after the address was handed out)
    asks for the bundle again, once."""
    query = urllib.parse.urlencode({"only_approved": "true" if only_approved else "false", "format": "unity"})
    path = f"/api/cli/characters/{urllib.parse.quote(character, safe='')}/bundle?{query}"
    asked_again = False
    while True:
        info = client.call("GET", path, who=WHO)
        address, named_sha = info.get("bundle_zip_url"), info.get("sha256")
        if not isinstance(address, str) or not address:
            raise _refuse("the cloud named no bundle (bundle_zip_url)")
        if not isinstance(named_sha, str) or not SHA256.fullmatch(named_sha.lower()):
            raise _refuse("the cloud named no sha256 to check the bundle against")
        try:
            data = client.fetch(address, who=WHO, what=f"{character}'s bundle")
        except client.FetchRefused as refused:
            if (refused.status, refused.error) != (409, client.BUNDLE_CHANGED):
                raise
            if asked_again:
                raise SystemExit(f"{refused}. The character was edited again while the bundle was asked for; run the "
                                 "pull again once the board is left as it is") from refused
            print(f"pull: {character} changed after its bundle was asked for (409 {client.BUNDLE_CHANGED}); asking "
                  "for it again", file=sys.stderr)
            asked_again = True
            continue
        sha256 = hashlib.sha256(data).hexdigest()
        if sha256 != named_sha.lower():
            raise _refuse(f"the bundle downloaded is not the one the cloud named: its sha256 is {sha256}, not "
                          f"{named_sha}")
        return info, data, sha256


def _lay(out: Path, character: str, tree: dict[str, bytes], drawn: list[str], *, scale: float,
         sync: dict[str, Any]) -> dict[str, Any]:
    """Build the new folder beside `out` and swap it in: what the swap did (`plan`). Anything that fails before
    the swap removes what was built and leaves `out` as it was. The old folder is read again just before its
    files are carried over, so a file the game engine wrote while the bundle came down is kept too."""
    out.parent.mkdir(parents=True, exist_ok=True)
    stage = new_stage(out, ".pull")
    try:
        for name, data in tree.items():
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        for index, name in enumerate(drawn, start=1):
            frame = stage / (name[:-len(normals.SUFFIX + ".png")] + ".png")
            try:
                normals.write_normal(frame, scale=scale, out=stage / name)
            except (OSError, ValueError, UnidentifiedImageError) as exc:
                raise _refuse(f"the normal map of {frame.relative_to(stage).as_posix()} could not be drawn ({exc})") from exc
            if index % 50 == 0 or index == len(drawn):
                print(f"pull: {index}/{len(drawn)} normal maps drawn", file=sys.stderr)
        (stage / SYNC_FILE).write_text(json.dumps(sync, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        changes = plan(survey(out, character), {*tree, *drawn, SYNC_FILE})
        if out.is_dir():
            _carry(out, stage, changes["kept"], changes["folders"])
        _swap(stage, out)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return changes
