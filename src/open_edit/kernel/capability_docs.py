"""Working parameters and examples for ``describe``.

Hand-written where a caller needs an example, read from the operation models
where a list of fields is enough, so the reference cannot drift from the code.
"""
from __future__ import annotations

from typing import Any

SPEC = {
    "picture": "What is seen, in order. A film, a still picture (needs out = seconds to show), or an animated .html scene. One name, or a list.",
    "voice": "Narration files, each with its start time.",
    "music": "Music files.",
    "sounds": "Sound effects. Files, names inside sound_dir, or built-in names from list_builtin_sfx.",
    "one entry": 'Either "file", or ["file", start_sec, gain_db], or {"file", "at", "in", "out", "gain_db", "fade_in", "fade_out", "label"}. Times are seconds. '
                 "at is the place on the timeline; in/out cut the source file. A picture without at follows the previous one.",
    "sound_dir": "Folder where bare sound names are looked up (.wav .mp3 .m4a .flac .ogg .opus .aac).",
    "base_dir": "Folder that relative paths start from. Default: the spec file's folder, or the project.",
    "output": "Where to write the finished video.",
    "size": "[width, height], for example [1080, 1920] for vertical. Default: the size of the first film, or 1920x1080 for scenes.",
    "fps": "Frames per second. Default: the first film's speed, or 30.",
}
SCENE = {
    "what": "An .html page that can show any moment on request. Fonts, pictures and scripts may be separate local files.",
    "required": {"window.DURATION": "length in seconds", "window.seek": "function (t): draw moment t. For GSAP: const tl = gsap.timeline({paused:true}); window.seek = t => tl.time(t)"},
    "optional": {"window.SCENES": "[{name, start, dur}] - each becomes a named clip and is redrawn only when it changes",
                 "window.CUES": '[[seconds, "sound name", gain_db]] - sounds that belong to the animation'},
    "also works": "Pages with GSAP timelines in window.__timelines, or with only CSS animations.",
    "rules": ["Draw everything from t. Timers, Date.now and playing animations are not followed.",
              "Do not put <video> in the page; add films to picture instead.", "Look at it first with look(source='page.html')."],
}
_REV = "optional: refuse the edit if the project changed since this revision"

DOCS: dict[str, dict[str, Any]] = {
    "make_video": {
        "spec": SPEC, "animated_scene": SCENE,
        "examples": [
            {"spec": {"picture": "scene.html", "voice": [["voice/01.wav", 0.4], ["voice/02.wav", 12.0]], "sound_dir": "sfx",
                      "sounds": [["whoosh", 1.2, -8]], "music": {"file": "bed.mp3", "gain_db": -20, "fade_out": 2}}, "output": "lesson.mp4"},
            {"spec": {"picture": ["intro.mp4", {"file": "photo.jpg", "out": 4}, {"file": "talk.mp4", "in": 3, "out": 20}]}, "output": "cut.mp4"},
            {"spec_path": "video.json", "render": False}],
        "returns": "output, check {passed, problems [{check, what, at, fix}], notes, sound {lufs, peak_db}}, scenes {drawn_frames, reused_frames}, "
                   "timeline {added, removed, replaced, unchanged}, warnings, took_sec",
        "good_to_know": ["Every mistake in the spec is reported at once, before any slow work.",
                         "Only tracks named auto-... are managed. Clips you placed on other tracks stay.",
                         "One undo reverses the whole timeline change.",
                         "A film that is already the right size is copied, not re-encoded: seconds, and no quality loss."],
    },
    "look": {"examples": [{}, {"source": "scene.html"}, {"source": "scene.html", "scene": 3, "frames": 9}, {"at": [4.5, 12]},
                          {"source": "scene.html", "at": 52, "crop": [1100, 60, 700, 500]}, {"source": "render", "start": 0, "end": 60, "sound": True}],
             "returns": "one image (labelled with time and scene number), shown times, scenes [[number, start, length, name]], sounds [[time, name, gain_db]]"},
    "status": {"examples": [{}], "returns": "revision, duration, tracks, running [{job_id, stage, percent, left_sec}], last_export {file, up_to_date, problems}, next"},
    "trigger_render": {"examples": [{"mode": "final", "output_path": "out.mp4", "wait_sec": 50}, {"mode": "final", "scale": "1080x1920"}]},
    "get_render_job": {"examples": [{"job_id": "<id>", "wait_sec": 60}]},
    "add_clip": {
        "params": {"path": "a media file; imported by itself (or asset_hash of an imported one)", "position_sec": "place on the timeline, default 0",
                   "in_point_sec": "source start, default 0", "out_point_sec": "source end; default the whole file; required for a still picture",
                   "gain_db": "volume change", "track_id": "default: video on the first video track, sound on a free sound track", "label": "a name to show",
                   "expected_revision": _REV},
        "examples": [{"path": "/media/click.wav", "position_sec": 12.5, "gain_db": -8}, {"path": "/media/talk.mp4", "in_point_sec": 3, "out_point_sec": 20}],
        "returns": "clip_id, track_id, graph_revision",
        "good_to_know": "For more than a few clips use make_video(render=false) or apply_studio_changes: one call instead of many."},
    "ingest_local": {"params": {"paths": "list of files", "transcribe": "find spoken words, default true; false is faster for sound effects"},
                     "examples": [{"paths": ["/media/a.mp4"], "transcribe": False}], "returns": "ingested [{hash, filename, duration_s, type, has_audio, words}], errors"},
    "import_asset": {"params": {"result_id": "from search_assets", "source_url": "or a direct https address", "license": "text", "attribution": "text"},
                     "examples": [{"result_id": "<from search_assets>"}]},
    "trim_clip": {"params": {"clip_id": "required", "in_point_sec": "new source start, default 0", "out_point_sec": "new source end, required", "expected_revision": _REV},
                  "examples": [{"clip_id": "<clip>", "in_point_sec": 1, "out_point_sec": 4}]},
    "replace_clip_source": {"params": {"clip_id": "required", "new_asset_hash": "required", "expected_revision": _REV},
                            "examples": [{"clip_id": "<clip>", "new_asset_hash": "<hash>"}], "good_to_know": "Position, trims and effects stay."},
    "change_clip_speed": {"params": {"clip_id": "required", "rate": "2 = twice as fast, 0.5 = half", "expected_revision": _REV}, "examples": [{"clip_id": "<clip>", "rate": 1.25}]},
    "remove_clip": {"params": {"clip_id": "required", "expected_revision": _REV}, "examples": [{"clip_id": "<clip>"}]},
    "set_audio_gain": {"params": {"clip_id": "required", "gain_db": "-6 halves the level", "gain": "or linear; 0 mutes", "expected_revision": _REV},
                       "examples": [{"clip_id": "<clip>", "gain_db": -6}], "good_to_know": "Adds to an earlier gain on the same clip."},
    "add_marker": {"params": {"t_start": "required", "t_end": "optional", "text": "note"}, "examples": [{"t_start": 12, "text": "fix this cut"}]},
    "apply_studio_changes": {
        "params": {"expected_revision": "required; status gives it", "ops": "up to 1000 timeline operations", "changes": "studio objects: [{kind: caption | document | annotation, object_id, data}], data null removes", "label": "name of the undo step"},
        "examples": [{"expected_revision": 7, "label": "Move title", "ops": [{"kind": "move_clip", "clip_id": "<clip>", "new_track_id": "v1", "new_position_sec": 4},
                                                                             {"kind": "set_audio_gain", "clip_id": "<clip>", "gain_db": -3},
                                                                             {"kind": "set_caption", "caption_id": "title", "cue": {"text": "Hello", "start_sec": 1, "end_sec": 4}}]}],
        "good_to_know": "describe(name='ops') lists every operation with its fields; describe(name='effects') lists the effects."},
    "undo": {"params": {"expected_revision": "required; status gives it"}, "examples": [{"expected_revision": 7}]},
    "redo": {"params": {"expected_revision": "required; status gives it"}, "examples": [{"expected_revision": 7}]},
    "get_silence_gaps": {"params": {"asset_hash": "required", "threshold_ms": 400, "min_segment_s": 2.0, "keep_breath_ms": 600, "include_fillers": True}},
    "get_transcript_packed": {"params": {"asset_hash": "required", "pause_threshold_sec": 0.5}},
    "get_timeline_view": {"params": {"asset_hash": "or path", "start_sec": 0, "end_sec": "default 10 s", "n_frames": 10}, "good_to_know": "look is simpler and also shows the edited timeline."},
    "search_assets": {"params": {"query": "required", "kind": "video, photo or audio", "limit": "number", "license": "any, cc0, by"}, "examples": [{"query": "city night", "kind": "video", "limit": 5}]},
}


# Kinds that exist in history but are written as studio objects in ``changes``.
_AS_OBJECTS = {"set_graphics_source": "document", "remove_graphics_source": "document", "set_object_track": "object_track", "remove_object_track": "object_track"}


def _type(schema: dict[str, Any], defs: dict[str, Any] | None = None, depth: int = 0) -> str:
    """One readable line for a field; objects show their own fields, ``?`` marks the ones you may leave out."""
    defs = defs or {}
    if "$ref" in schema:
        schema = defs.get(schema["$ref"].rsplit("/", 1)[-1], {})
    if len(schema.get("allOf", [])) == 1:
        return _type(schema["allOf"][0], defs, depth)
    if schema.get("properties") and depth < 3:
        needed = schema.get("required", [])
        return "{" + ", ".join(f"{k}{'' if k in needed else '?'}: {_type(v, defs, depth + 1)}" for k, v in schema["properties"].items()) + "}"
    if "const" in schema:
        return repr(schema["const"])
    if "enum" in schema:
        return " | ".join(map(str, schema["enum"]))
    if "anyOf" in schema:
        return " or ".join(_type(s, defs, depth) for s in schema["anyOf"])
    if schema.get("type") == "array":
        return f"list of {_type(schema.get('items', {}), defs, depth)}"
    return {"number": "number", "integer": "whole number", "string": "text", "boolean": "true/false", "object": "object", "null": "nothing"}.get(schema.get("type", ""), "object")


def _fields(model) -> dict[str, str]:
    schema = model.model_json_schema()
    needed = set(schema.get("required", []))
    skip = {"edit_id", "parent_id", "author", "timestamp", "status", "kind", "sequence_num", "created_at", "source", "prompt_id", "originating_note_id"}
    out = {}
    for name, field in schema["properties"].items():
        if name in skip:
            continue
        default = field.get("default")
        out[name] = _type(field, schema.get("$defs")) + (", required" if name in needed else f", default {default!r}" if default not in (None, "", {}, []) else ", optional")
    return out


def operations() -> dict[str, dict[str, str]]:
    from open_edit.ir import types

    found = {}
    for value in vars(types).values():
        if isinstance(value, type) and issubclass(value, types.Operation) and value is not types.Operation and "kind" in value.model_fields:
            kind = value.model_fields["kind"].default
            if isinstance(kind, str) and kind not in _AS_OBJECTS:
                found[kind] = _fields(value)
    return found


def effects() -> dict[str, dict[str, Any]]:
    from open_edit.ir.validate import _get_default_catalog

    catalog = _get_default_catalog()
    return {name: catalog.get(name).model_dump(mode="json", exclude_none=True, exclude_defaults=True) for name in sorted(catalog.known_names())}


def lookup(name: str) -> dict[str, Any] | None:
    """Extra reference for ``name``, or None when there is nothing to add."""
    if name == "ops":
        return {"status": "ok", "name": name, "documentation": "Timeline operations for apply_studio_changes and propose_studio_changes. Give kind and these fields.",
                "operations": operations(), "examples": DOCS["apply_studio_changes"]["examples"]}
    if name == "effects":
        return {"status": "ok", "name": name, "documentation": "Effects for {kind: add_effect, target_kind: clip or track, target_id, effect_type, params}. describe(name=<effect>) shows its parameters.",
                "effects": {k: str(v.get("description") or v.get("label") or "") for k, v in effects().items()}}
    if name in DOCS:
        return DOCS[name]
    kinds = operations()
    if name in kinds:
        return {"status": "ok", "name": name, "documentation": "Timeline operation for apply_studio_changes: put it in ops with this kind.", "parameters": kinds[name],
                "examples": [{"expected_revision": 7, "ops": [{"kind": name, **{f: f"<{f}>" for f, d in kinds[name].items() if d.endswith("required")}}]}]}
    if name in _AS_OBJECTS:
        return {"status": "ok", "name": name, "documentation": f"Not an operation you send. Put {{kind: '{_AS_OBJECTS[name]}', object_id, data}} in the changes of apply_studio_changes; "
                "data null removes it. For graphics use commit_graphics, for tracking the object tracking operations."}
    known = effects()
    if name in known:
        return {"status": "ok", "name": name, "documentation": "Effect for the add_effect operation.", "effect": known[name],
                "examples": [{"expected_revision": 7, "ops": [{"kind": "add_effect", "target_kind": "clip", "target_id": "<clip>", "effect_type": name, "params": {}}]}]}
    return None


def names() -> set[str]:
    return set(DOCS) | {"ops", "effects", "ir"} | set(_AS_OBJECTS) | set(operations()) | set(effects())
