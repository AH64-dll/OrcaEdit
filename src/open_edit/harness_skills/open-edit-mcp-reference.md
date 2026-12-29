---
name: orca-editor-mcp-reference
description: >-
  Compact JSON payloads, IR op reference, render modes, and env knobs for Orca Editor MCP.
  Load only when applying timeline ops, run_script, or preview-chunks.
---

# Orca Editor MCP Reference

Companion to `open-edit-mcp.md`. Direct edits, `run_script`, and `trigger_render` require a
trusted **direct** connection; **review-first** connections expose local `query_project` reads and
`edit_project(operation="propose_studio_changes")` only. Verify live schemas via
`query_project(query="describe")`.

## Core Tool Payloads

**Atomic batch / review-first proposal** (`apply_studio_changes` on direct, `propose_studio_changes` on review-first)
```json
{"operation": "propose_studio_changes", "params": {"expected_revision": 3, "label": "Trim intro pause", "changes": [], "ops": []}}
```
On `error_code: "stale_revision"`, re-read `get_editing_context` or `get_history` — never replay unchanged.

**Ingest & list assets**
```json
{"operation": "ingest_local", "params": {"paths": ["/abs/path/clip.mp4"], "transcribe": true}}
{"query": "list_assets", "params": {}}
```

**Everyday timeline ops (prefer over `run_script`)**
```json
{"operation": "add_clip", "params": {"asset_hash": "<hash>", "track_id": "v1", "position_sec": 0.0, "in_point_sec": 0.0, "out_point_sec": 12.5}}
{"operation": "trim_clip", "params": {"clip_id": "<id>", "out_point_sec": 10.0}}
{"operation": "remove_clip", "params": {"clip_id": "<id>"}}
{"operation": "set_audio_gain", "params": {"clip_id": "<id>", "gain": 0.0}}
```

**Silence cuts (server alignment, breath-filtered)**
```json
{"generate": "silence_cuts", "generate_params": {"asset_hash": "<hash>", "threshold_ms": 400}}
{"operation": "apply_silence_gaps", "params": {"clip_id": "<id>", "gaps": [{"t_start": 1.2, "t_end": 2.0}]}}
```

**Render & poll (`wait=false` default)**
```json
{"mode": "preview-chunks", "ranges": [{"start_sec": 12.0, "end_sec": 20.0}], "media": "both", "priority": "interactive", "wait": false}
{"mode": "proxy"}
{"mode": "final"}
```
Poll `get_render_job({"job_id": "<id>"})`. For `preview-chunks`, `result` reports chunk manifest
states (`green` current, `yellow` same-range prior fallback while baking, `red` unavailable);
`media` (`video`|`audio`|`both`) keeps planes independent. Omit `ranges` to process all dirty chunks.
`run_script` never renders media or writes preview files.

## When to Use `run_script`

Exhaust `edit_project` (`add_clip`, `trim_clip`, `replace_clip_source`, `change_clip_speed`,
`remove_clip`, `set_audio_gain`, `apply_silence_gaps`, `apply_studio_changes`) first. Use
`run_script` only for bulk dynamic rebuilds, `RawMltXmlOp`, or ops not exposed as pillar actions
(move, ripple, transitions, keyframed effects). IR version headers are auto-injected.

## IR Op Kinds

- **Clips:** `add_clip`, `remove_clip`, `move_clip`, `trim_clip`, `slip_clip`, `ripple_delete_clip`,
  `change_clip_speed`, `split_clip`, `replace_clip_source`, `set_clip_speed_ramp`
- **Transitions:** `add_transition`, `remove_transition`, `set_transition_property`
- **Effects:** `add_effect`, `remove_effect`, `set_effect_param`, `set_keyframe`, `remove_keyframe`
- **Audio:** `set_audio_gain`, `normalize_audio`
- **Overlays:** `add_html_overlay`, `remove_html_overlay`, `add_remotion_composition`, `remove_remotion_composition`
- **Escape / history:** `raw_mlt_xml`, `free_form_code`, `undo` (append-only graph)

## Key Environment Knobs

| Variable | Effect |
|---|---|
| `ORCA_LIVE=0` / `ORCA_LIVE_MAX_EDGE` | Disable live NV12 preview / cap max preview edge (default 1080p ≤35 fps, 720p 60 fps) |
| `ORCA_DIRECT_VIDEO=0` / `ORCA_SYSTEM_FFMPEG=0` | Force MLT export / restrict FFmpeg to bundled Shotcut copy |
| `OPEN_EDIT_PREVIEW_CHUNKS=0` | Disable background `preview-chunks` (keeps `proxy` & `final`) |
| `OPEN_EDIT_WHISPER_LANGUAGE` / `OPEN_EDIT_WHISPER_MODEL` | Override transcription language (e.g. `ar`) / Whisper model |
| `OPEN_EDIT_SKILLS_DIR` | Override bundled harness skill directory |
