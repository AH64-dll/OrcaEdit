---
name: orca-editor-tool-surface
description: >-
  Compact reference for all Orca Editor MCP queries, mutations, tracking, graphics,
  and render modes. Use query_project(query="describe") for live schemas.
---

# Orca Editor Tool Surface

Start with [`open-edit-mcp.md`](open-edit-mcp.md). Priority order:
**`make_video` / `look` / `status` → `query_project` → `edit_project` → `run_script` → `trigger_render`**.
Review-first connections expose local `query_project` reads and `propose_studio_changes` only.

## 0. Whole Videos (direct connections)

| Tool | Use it for | Main arguments |
|---|---|---|
| `make_video` | Everything from one description to a finished, checked file. Safe to repeat | `spec` or `spec_path`, `output`, `render`, `draft`, `wait_sec` |
| `look` | Pictures now, without rendering | `source` (`.html`, media file, `render`, or empty = timeline), `at` / `scene` / `start`+`end`+`frames`, `crop`, `sound` |
| `status` | Contents, running work, last export, next step | none |

## 1. `query_project` (read-only)

| Query | Key params | Returns |
|---|---|---|
| `get_editing_context` | `view` (`brief`), optional selection/region/playhead/paging | Compact revision, selection, timed marks, region clips, counts (defaults 20 items / 32 KiB) |
| `describe` | Optional `name`: any tool, operation or effect; also `"ops"`, `"effects"`, `"ir"` | Parameters, examples and results |
| `list_assets` | Optional `detail`, `include_derivatives` | Asset hashes, paths, durations, alignment status |
| `inspect_media` | `asset_hash`, optional `start_sec`, `end_sec`, `frames` | Cached contact sheet + range transcript (`frames=0` for text only) |
| `get_transcript_packed` | `asset_hash`, optional `pause_threshold_sec`, `offset`, `limit` | Compact phrase-packed words + silence markers |
| `get_silence_gaps` | `asset_hash`, optional `include_fillers` | Structured silence tiers + optional filler-word spans |
| `get_timeline_view` | `asset_hash` or `path`, `start_sec`, `end_sec`, `n_frames` | Filmstrip + waveform + word-label PNG |
| `get_pending_notes` | None (server injects `project_id`), optional paging | User review notes (`t_start`, `t_end`, `track_kind`, `text`) |
| `get_style_profile` | `op_type` | Pinned & learned preferences for that op type |
| `analyze_narrative` | `asset_hash` | Sentence-aligned narrative segments + `gap_after_s` |
| `search_assets` | `query`, `kind` (`video`/`photo`/`audio`) | Stock search cascade (Pexels/Freesound → Openverse → Wikimedia) |
| `get_history` | None | Graph revision, recent actions, next Undo/Redo |
| `get_studio` | `kind`, `object_id`, optional `include_source` | Full studio object (pass `include_source=true` only when needed) |
| `get_graphics_view` / `get_authoring_view` | Optional `clip_id`, `include_source` (default false) | Revision, worker status, compact summary; JSX only on request |
| `get_tracking_job` | `job_id` | Local tracking status + compact motion summary |

**Rule:** Never conclude a query is broken on a missing-param error — read the error or call `describe`, then retry.

## 2. `edit_project` (mutations & generation)

- **Atomic / guarded:** `apply_studio_changes` (direct) or `propose_studio_changes` (review-first) with `expected_revision`, `label`, `changes`, `ops`. `undo` / `redo` take `expected_revision`.
- **Media & clips:** `ingest_local`, `import_asset`, `add_clip`, `trim_clip`, `replace_clip_source`, `change_clip_speed`, `remove_clip`, `set_audio_gain`, `apply_silence_gaps`, `retime_asset`.
- **Grading & metadata:** `auto_color_grade`, `add_marker`, `set_pinned_value`, `capture_style_hint`, `apply_generated_ops`.
- **Editable graphics (default):** `apply_graphics_edits` (`{expected_revision, document_id, edits, request_id, label}` using `index.tsx:<id>`), `rewrite_graphics_source` (draft only), `trigger_render(mode="graphics")` → `commit_graphics`. Diffusion media authoring: `apply_authoring_edit` (requires optional Node worker).
- **HTML overlays:** `add_hyperframes_overlay` (native HTML/CSS/JS templates + JSON `variables`).
- **Object tracking:** `start_tracking` (`{expected_revision, clip_id, region, direction:"both", target_mode:"foreground"|"region"}`, up to 300 s at 1–30 fps) → poll `get_tracking_job` → `apply_tracking_job` (`cancel_tracking` stops). Mutate tracks via `edit_object_track` (`properties`, `set_frame`, `remove_frame`, `add_effect`/`update_effect`/`remove_effect` for `highlight`/`label`/`cover`/`blur`/`pixelate`; normalized 0–1 coords in source seconds).
- **Generate modes:** `silence_cuts` (prefer over `ffmpeg silencedetect`), `visual`, `sfx`, `music`, plus legacy `init_remotion`/`write_remotion`/`remotion` (migration only). Search stock via `search_assets` + `import_asset` before generating.

## 3. `run_script` (trusted Python escape hatch)

Use only when `edit_project` cannot express the change (e.g., `RawMltXmlOp` for zoom/denoise/compression, `FreeFormCodeOp`, or bulk custom rebuilds). Runs as the host user (not sandboxed); test risky scripts on a disposable project copy.

## 4. `trigger_render` (+ `get_render_job`, `cancel_render_job`)

| Mode | Purpose |
|---|---|
| `preview-chunks` | Dirty-range background cache (`ranges`, `media`: `video`/`audio`/`both`, `priority`: `interactive`/`background`); manifest returns `green`/`yellow`/`red` chunks |
| `proxy` | Complete-timeline review MP4 (fast 640×360 profile; uses canonical originals unless `proxy-edit`) |
| `final` | Full-quality delivery export from canonical originals with full parallel QC |
| `overlay` | Burns HyperFrames HTML overlays into proxy review |
| `graphics` | Renders editable JSX graphics draft to CAS before `commit_graphics` |

`wait_sec` waits for the result; otherwise it returns `job_id` for `get_render_job(job_id, wait_sec=60)`. `output_path` also writes the file where you want it.

## Anti-Patterns (Zero-Waste Checklist)

- Never guess asset hashes/paths — read `list_assets`.
- Never run `ffmpeg silencedetect` — use `generate=silence_cuts`.
- On `{"status": "retry"}`, wait briefly and retry (background transcription is still running).
- Never invent phantom tools (`save_edl`, `qc_check`, `state.json`). Live authority: `query_project(query="describe")`.
