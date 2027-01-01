"""Describe the whole video once; Orca makes the timeline match.

Instead of one call per clip, the caller hands over a plain description with
file names, times and volumes. Orca imports what is new, finds free tracks for
sounds that overlap, changes only what differs from the current timeline, and
commits everything as a single step that one undo reverses. Running the same
description twice changes nothing.

Only tracks named ``auto-...`` are managed. Clips someone placed by hand on
other tracks are never touched.
"""
from __future__ import annotations

import difflib
import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any

from open_edit.ir.types import (
    AddClipOp,
    AddEffectOp,
    Asset,
    RemoveClipOp,
    RemoveEffectOp,
    ReplaceClipSourceOp,
    SetAudioGainOp,
    SetClipPropertiesOp,
    SetTrackPropertiesOp,
    Timeline,
    new_id,
)
from open_edit.kernel import small_files
from open_edit.storage.assets import AssetStore

ROLES = {"voice": "Voice", "music": "Music", "sounds": "Sound"}
MEDIA = {".mp4", ".mkv", ".mov", ".webm", ".m4v", ".mp3", ".wav", ".aac", ".flac", ".m4a", ".ogg", ".opus",
         ".jpg", ".jpeg", ".png", ".webp"}
AUDIO_EXTENSIONS = (".wav", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aac")
SPEC_KEYS = {"picture", "voice", "music", "sounds", "sound_dir", "base_dir", "output", "fps", "size"}
ITEM_KEYS = {"file", "at", "in", "out", "gain_db", "fade_in", "fade_out", "label"}
AUDIO_KEYS = ("gain_db", "fade_in", "fade_out")
_EPS = 5e-4
MAX_OPS = 20000


class SpecError(ValueError):
    """The description cannot be built. ``problems`` says where and how to fix it."""

    def __init__(self, problems: list[dict[str, str]]):
        self.problems = problems
        super().__init__("; ".join(f"{p['where']}: {p['error']}" for p in problems[:8]))


def load_spec(spec: dict[str, Any] | None, spec_path: str | None, project_path: Path) -> tuple[dict[str, Any], Path]:
    """Return the description and the folder its relative paths start from."""
    if (spec is None) == (spec_path is None):
        raise SpecError([{"where": "arguments", "error": "give exactly one of spec or spec_path"}])
    if spec_path is not None:
        path = Path(spec_path).expanduser()
        path = path if path.is_absolute() else project_path / path
        try:
            spec = json.loads(path.read_text(encoding="utf-8"))
        except OSError:
            raise SpecError([{"where": "spec_path", "error": f"file not found: {path}"}]) from None
        except ValueError as exc:
            raise SpecError([{"where": "spec_path", "error": f"{path.name} is not valid JSON: {exc}"}]) from None
        base = path.resolve().parent
    else:
        base = project_path
    if not isinstance(spec, dict):
        raise SpecError([{"where": "spec", "error": "must be an object, for example {\"picture\": \"clip.mp4\"}"}])
    unknown = sorted(set(spec) - SPEC_KEYS)
    if unknown:
        raise SpecError([{"where": key, "error": f"unknown key; use {', '.join(sorted(SPEC_KEYS))}"
                          + _close(key, SPEC_KEYS)} for key in unknown])
    for key in ("base_dir", "sound_dir", "output"):
        if spec.get(key) is not None and not isinstance(spec[key], str):
            raise SpecError([{"where": key, "error": "must be a path string"}])
    if spec.get("base_dir"):
        folder = Path(spec["base_dir"]).expanduser()
        base = folder if folder.is_absolute() else base / folder
    return dict(spec), base


def _close(word: str, options) -> str:
    match = difflib.get_close_matches(str(word), [str(o) for o in options], 1, 0.6)
    return f" (did you mean {match[0]!r}?)" if match else ""


def _number(item: dict, key: str, default: float | None, where: str, problems: list) -> float | None:
    value = item.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        problems.append({"where": f"{where}.{key}", "error": f"must be a number, got {value!r}"})
        return default
    return float(value)


def _items(raw: Any, role: str, problems: list) -> list[dict[str, Any]]:
    """Accept ``"a.mp4"``, ``["a.mp3", 1.2, -6]`` (file, time, dB) and full objects."""
    if raw is None:
        return []
    single = isinstance(raw, (str, dict)) or (isinstance(raw, list) and raw and isinstance(raw[0], str)
                                              and len(raw) > 1 and isinstance(raw[1], (int, float)))
    rows = [raw] if single else raw
    if not isinstance(rows, list):
        problems.append({"where": role, "error": "must be a list"})
        return []
    out = []
    for i, row in enumerate(rows):
        where = f"{role}[{i}]"
        if isinstance(row, str):
            row = {"file": row}
        elif isinstance(row, list):
            if not 1 <= len(row) <= 3 or not isinstance(row[0], str):
                problems.append({"where": where, "error": 'the short form is ["file", start_sec, gain_db]'})
                continue
            row = dict(zip(("file", "at", "gain_db"), row, strict=False))
        elif not isinstance(row, dict):
            problems.append({"where": where, "error": "must be a file name, a short list or an object"})
            continue
        unknown = sorted(set(row) - ITEM_KEYS)
        for key in unknown:
            problems.append({"where": f"{where}.{key}", "error": f"unknown key; use {', '.join(sorted(ITEM_KEYS))}"
                             + _close(key, ITEM_KEYS)})
        if not isinstance(row.get("file"), str) or not row["file"].strip():
            problems.append({"where": where, "error": "file is missing"})
            continue
        item = {"where": where, "file": row["file"], "label": str(row.get("label") or "")[:256]}
        item["audio_keys"] = tuple(k for k in AUDIO_KEYS if row.get(k) is not None)
        item["at"] = _number(row, "at", None if role == "picture" else 0.0, where, problems)
        for key, default in (("in", 0.0), ("out", None), ("gain_db", 0.0), ("fade_in", 0.0), ("fade_out", 0.0)):
            item[key] = _number(row, key, default, where, problems)
        if (item["at"] or 0) < 0 or (item["in"] or 0) < 0:
            problems.append({"where": where, "error": "times cannot be negative"})
        for key in ("fade_in", "fade_out"):
            if item[key] < 0:
                problems.append({"where": f"{where}.{key}", "error": "a fade cannot be negative"})
        out.append(item)
    return out


def _find(name: str, base: Path, sound_dir: Path | None, audio: bool) -> tuple[Path | None, str]:
    """Resolve a file, a bare sound name in ``sound_dir``, or a built-in sound."""
    given = Path(name).expanduser()
    first = given if given.is_absolute() else base / given
    if first.is_file():
        return first.resolve(), ""
    folders = [f for f in (sound_dir if audio else None, first.parent) if f and f.is_dir()]
    if audio:
        for folder in folders:
            for extension in AUDIO_EXTENSIONS:
                if (folder / (given.name + extension)).is_file():
                    return (folder / (given.name + extension)).resolve(), ""
        from open_edit.sfx_library import list_builtin_sfx, resolve_sfx_path

        built_in = resolve_sfx_path(name)
        if built_in:
            return built_in.resolve(), ""
        known = [s["sfx_id"] for s in list_builtin_sfx()]
    else:
        known = []
    known += [p.name for folder in folders for p in list(folder.iterdir())[:2000] if p.is_file()]
    return None, f"file not found: {name} (looked in {first.parent})" + _close(given.name, known)


def resolve_items(spec: dict[str, Any], base: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]]]:
    """Parse every list, resolve the files, and collect all problems at once."""
    problems: list[dict[str, str]] = []
    folder = spec.get("sound_dir")
    sound_dir = None
    if folder:
        sound_dir = Path(folder).expanduser()
        sound_dir = sound_dir if sound_dir.is_absolute() else base / sound_dir
        if not sound_dir.is_dir():
            problems.append({"where": "sound_dir", "error": f"folder not found: {sound_dir}"})
    out: dict[str, list[dict[str, Any]]] = {}
    for role in ("picture", *ROLES):
        rows = _items(spec.get(role), role, problems)
        for item in rows:
            path, error = _find(item["file"], base, sound_dir, role != "picture")
            if path is None:
                problems.append({"where": item["where"], "error": error})
            elif path.suffix.lower() not in MEDIA and not (role == "picture" and path.suffix.lower() in (".html", ".htm")):
                problems.append({"where": item["where"], "error": f"{path.suffix or 'this'} files are not supported"})
            item["path"] = path
        out[role] = rows
    return out, problems


def ingest_files(project_path: Path, paths: list[Path], *, provider: str = "") -> dict[Path, Asset]:
    """Import files, skipping any that have not changed since the last import."""
    store = AssetStore(project_path / ".open_edit" / "assets")
    index_path = project_path / ".open_edit" / "import_index.json"
    index: dict[str, Any] = {}
    with suppress(OSError, ValueError):
        index = json.loads(index_path.read_text(encoding="utf-8"))

    def one(path: Path) -> tuple[Path, Asset, list]:
        stat = path.stat()
        stamp = [stat.st_size, stat.st_mtime_ns, stat.st_ino]
        known = index.get(str(path))
        if known and known[:3] == stamp and store.path(known[3]):
            asset = store.get(known[3])
            if asset is not None:
                return path, asset, known
        asset = store.ingest(str(path), transcribe=False, provider=provider)
        return path, asset, [*stamp, asset.asset_hash]

    unique = sorted(set(paths))
    with ThreadPoolExecutor(min(8, max(1, len(unique)))) as pool:
        done = list(pool.map(one, unique))
    fresh = {str(path): entry for path, _asset, entry in done}
    if any(index.get(k) != v for k, v in fresh.items()):
        with suppress(OSError):
            pending = index_path.with_suffix(f".{os.getpid()}.tmp")
            pending.write_text(json.dumps({**index, **fresh}), encoding="utf-8")
            small_files.replace(pending, index_path)
    return {path: asset for path, asset, _entry in done}


def _state(clip) -> tuple[float, float, float]:
    """Volume and fades a clip has now, as ``(gain_db, fade_in, fade_out)``."""
    gain, fade_in, fade_out = 0.0, 0.0, 0.0
    for effect in clip.effects:
        if not effect.enabled:
            continue
        if effect.effect_type == "volume":
            linear = float(effect.params.get("gain", 1.0))
            gain += 20 * math.log10(linear) if linear > 0 else -120.0
        elif effect.effect_type == "gain":
            gain += float(effect.params.get("gain", 0.0))
        elif effect.effect_type == "audio_fade_in":
            fade_in = float(effect.params.get("duration", 0.5))
        elif effect.effect_type == "audio_fade_out":
            fade_out = float(effect.params.get("duration", 0.5))
    return round(gain, 2), round(fade_in, 3), round(fade_out, 3)


def _same(a: float, b: float) -> bool:
    return abs(a - b) < _EPS


def plan_changes(timeline: Timeline, wanted: dict[str, list[dict[str, Any]]]) -> tuple[list[Any], dict[str, Any]]:
    """Compare the timeline with what is wanted. Returns the edits and a short summary."""
    ops: list[Any] = []
    made = {"author": "ai"}
    counts = {"added": 0, "removed": 0, "replaced": 0, "renamed": 0, "audio_updated": 0, "unchanged": 0}
    current = {t.track_id: t for t in timeline.tracks if t.track_id.startswith("auto-")}
    keep: set[str] = set()

    def add_audio(clip_id: str, item: dict[str, Any], keys: tuple[str, ...]) -> None:
        if "gain_db" in keys and abs(item["gain_db"]) > 0.005:
            ops.append(SetAudioGainOp(clip_id=clip_id, gain_db=item["gain_db"], **made))
        for key, effect in (("fade_in", "audio_fade_in"), ("fade_out", "audio_fade_out")):
            if key in keys and item[key] > 0:
                ops.append(AddEffectOp(target_kind="clip", target_id=clip_id, effect_type=effect,
                                       params={"duration": item[key]}, **made))

    def retain(clip, item: dict[str, Any], *, replaced: bool = False) -> None:
        keep.add(clip.clip_id)
        item["done"] = True
        before = len(ops)
        if item["label"] and item["label"] != clip.label:
            ops.append(SetClipPropertiesOp(clip_id=clip.clip_id, label=item["label"], **made))
            counts["renamed"] += 1
        # A picture can carry its own sound. Only touch the controls that
        # were explicitly requested, keeping manual effects and clip IDs.
        if item["audio_keys"]:
            have = dict(zip(AUDIO_KEYS, _state(clip), strict=True))
            change = tuple(k for k in item["audio_keys"] if have[k] != round(item[k], 2 if k == "gain_db" else 3))
            if change:
                controls = {"volume": "gain_db", "gain": "gain_db", "audio_fade_in": "fade_in", "audio_fade_out": "fade_out"}
                for index in reversed(range(len(clip.effects))):
                    effect = clip.effects[index]
                    if effect.enabled and controls.get(effect.effect_type) in change:
                        ops.append(RemoveEffectOp(clip_id=clip.clip_id, effect_index=index, **made))
                add_audio(clip.clip_id, item, change)
                counts["audio_updated"] += 1
        if not replaced and len(ops) == before:
            counts["unchanged"] += 1

    # Picture: one track, clips in order. A new version of the same shot keeps its clip and effects.
    now = [c for t in current.values() if t.kind == "video" for c in t.clips]
    for item in wanted["picture"]:
        exact = next((c for c in now if c.clip_id not in keep and c.asset_hash == item["asset"].asset_hash
                      and _same(c.position_sec, item["at"]) and _same(c.in_point_sec, item["in"])
                      and _same(c.out_point_sec, item["out"])), None)
        if exact:
            retain(exact, item)
    for item in wanted["picture"]:
        if item.get("done"):
            continue
        slot = next((c for c in now if c.clip_id not in keep and _same(c.position_sec, item["at"])
                     and _same(c.in_point_sec, item["in"]) and _same(c.out_point_sec, item["out"])), None)
        if slot:
            counts["replaced"] += 1
            ops.append(ReplaceClipSourceOp(clip_id=slot.clip_id, new_asset_hash=item["asset"].asset_hash, **made))
            retain(slot, item, replaced=True)
        else:
            item["add"] = "auto-picture"

    lanes: dict[str, list[tuple[float, float]]] = {}
    for role in ROLES:
        existing = [c for t in current.values() if t.kind == "audio" and t.track_id.startswith(f"auto-{role}-") for c in t.clips]
        for item in wanted[role]:
            want = (round(item["gain_db"], 2), round(item["fade_in"], 3), round(item["fade_out"], 3))
            match = next((c for c in existing if c.clip_id not in keep and c.asset_hash == item["asset"].asset_hash
                          and _same(c.position_sec, item["at"]) and _same(c.in_point_sec, item["in"])
                          and _same(c.out_point_sec, item["out"]) and _state(c) == want), None)
            if match:
                retain(match, item)
                lanes.setdefault(match.track_id, []).append((item["at"], item["at"] + item["out"] - item["in"]))
        for item in sorted((i for i in wanted[role] if not i.get("done")), key=lambda i: i["at"]):
            start, end = item["at"], item["at"] + item["out"] - item["in"]
            number = 1
            while any(start < e - 1e-6 and end > s + 1e-6 for s, e in lanes.get(f"auto-{role}-{number}", ())):
                number += 1
            item["add"] = f"auto-{role}-{number}"
            lanes.setdefault(item["add"], []).append((start, end))

    for track in current.values():
        for clip in track.clips:
            if clip.clip_id not in keep:
                counts["removed"] += 1
                ops.append(RemoveClipOp(clip_id=clip.clip_id, **made))
    named = set(current)
    for role in ("picture", *ROLES):
        for item in wanted[role]:
            if not item.get("add"):
                continue
            track, kind = item["add"], "video" if role == "picture" else "audio"
            clip_id = new_id()
            counts["added"] += 1
            ops.append(AddClipOp(clip_id=clip_id, asset_hash=item["asset"].asset_hash, track_id=track, track_kind=kind,
                                 position_sec=item["at"], in_point_sec=item["in"], out_point_sec=item["out"], **made))
            if track not in named:
                named.add(track)
                title = "Picture" if role == "picture" else f"{ROLES[role]} {track.rsplit('-', 1)[1]}"
                ops.append(SetTrackPropertiesOp(track_id=track, track_kind=kind, label=title, **made))
            ops.append(SetClipPropertiesOp(clip_id=clip_id, label=item["label"] or item["path"].name, **made))
            add_audio(clip_id, item, AUDIO_KEYS)
    return ops, counts


def sync_timeline(project_path: str | Path, spec: dict[str, Any] | None = None, spec_path: str | None = None, *,
                  dry_run: bool = False, picture: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Make the timeline match ``spec``. See ``describe('make_video')`` for the format.

    ``picture`` replaces the spec's picture with already built scene files.
    """
    from open_edit.agent.tools._helpers import load_project
    from open_edit.ir.derive import derive_timeline
    from open_edit.kernel.edit_graph_service import open_store
    from open_edit.kernel.studio_service import commit_studio

    root = Path(project_path)
    loaded, base = load_spec(spec, spec_path, root)
    if picture is not None:
        loaded["picture"] = picture
    wanted, problems = resolve_items(loaded, base)
    for item in wanted["picture"]:
        if item["path"] and item["path"].suffix.lower() in (".html", ".htm"):
            problems.append({"where": item["where"], "error": "animated scenes are built by make_video, not by sync_timeline"})
    if problems:
        raise SpecError(problems)
    if not any(wanted.values()):
        raise SpecError([{"where": "spec", "error": "nothing to build; add a picture, voice, music or sounds"}])

    assets = ingest_files(root, [i["path"] for rows in wanted.values() for i in rows])
    warnings: list[str] = []
    cursor = 0.0
    for role, rows in wanted.items():
        for item in rows:
            asset = item["asset"] = assets[item["path"]]
            length = asset.duration_sec or 0.0
            if asset.type == "audio" and role == "picture":
                problems.append({"where": item["where"], "error": f"{item['path'].name} has no picture; put it under voice, music or sounds"})
                continue
            if role != "picture" and not asset.has_audio:
                problems.append({"where": item["where"], "error": f"{item['path'].name} has no sound"})
                continue
            if item["out"] is None:
                if not length:
                    problems.append({"where": item["where"], "error": "a still picture needs out: the seconds to show it"})
                    continue
                item["out"] = length
            elif length and item["out"] > length + 1e-3:
                problems.append({"where": f"{item['where']}.out", "error": f"{item['path'].name} is only {length:.2f} s long"})
            elif length:
                item["out"] = min(item["out"], length)
            if item["out"] <= item["in"]:
                problems.append({"where": item["where"], "error": "out must be later than in"})
            if role == "picture":
                if item["at"] is None:
                    item["at"] = cursor
                elif item["at"] < cursor - 1e-3:
                    problems.append({"where": item["where"], "error": f"starts before the previous picture clip ends ({cursor:.2f} s)"})
                elif item["at"] > cursor + 0.02:
                    warnings.append(f"{item['where']}: {item['at'] - cursor:.2f} s of black before {item['path'].name}")
                cursor = item["at"] + item["out"] - item["in"]
    if problems:
        raise SpecError(problems)
    end = cursor
    for role in ROLES:
        for item in wanted[role]:
            if end and item["at"] >= end:
                warnings.append(f"{item['where']}: {item['path'].name} starts at {item['at']:.2f} s, after the picture ends ({end:.2f} s)")
            elif end and item["at"] + item["out"] - item["in"] > end + 0.05:
                if role == "voice":
                    warnings.append(f"{item['where']}: {item['path'].name} runs past the end of the picture")
                else:  # a tail that rings past the last frame would lengthen the video with black
                    item["out"] = item["in"] + end - item["at"]

    store = open_store(root)
    revision = store.graph_revision()
    timeline = derive_timeline(load_project(root))
    ops, counts = plan_changes(timeline, wanted)
    others = [t.label or t.track_id for t in timeline.tracks if t.clips and not t.track_id.startswith("auto-")]
    if others:
        warnings.append(f"Clips on other tracks were left as they are: {', '.join(others[:6])}")
    if ops and not dry_run:
        label = f"Build timeline: {counts['added']} added, {counts['replaced']} replaced, {counts['removed']} removed"
        if counts["renamed"]:
            label += f", {counts['renamed']} renamed"
        if counts["audio_updated"]:
            label += f", {counts['audio_updated']} audio changes"
        receipt = commit_studio(root, expected_revision=revision, changes=[],
                                ops=[op.model_dump(mode="json", exclude={"author"}) for op in ops],
                                author="ai", label=label, _max_ops=MAX_OPS)
        revision = receipt.get("graph_revision", revision)
    return {"status": "ok", "ok": True, "changed": bool(ops) and not dry_run, "revision": revision, **counts,
            "duration_sec": round(end, 3), "tracks": len({i.get("add") for r in wanted.values() for i in r if i.get("add")} | {
                t.track_id for t in timeline.tracks if t.track_id.startswith("auto-")}),
            "warnings": warnings, **({"dry_run": True} if dry_run else {}),
            "undo": "one undo reverses this whole step"}
