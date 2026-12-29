---
name: orca-editor-edit-planning
description: >-
  Token-efficient, transcript-first edit planning for Orca Editor: cutting on sense
  boundaries, pacing, transitions, auto color grading, and GPU-fast vs MLT effects.
---

# Orca Editor — Edit Planning

Turn raw project assets into a clean **EditGraph** of IR ops via `edit_project` (or `run_script`
only for escape-hatch ops). There is no separate EDL file or `save_edl` tool.

## 1. Transcript-First Inspection (Low Token Cost)

Edit without dumping full video frames:

1. `get_editing_context(view="brief")` + `list_assets` — get revision, hashes, durations, alignment.
2. `get_pending_notes` (server injects `project_id`) + `get_style_profile(op_type=...)` — honor user notes and pins.
3. `get_transcript_packed(asset_hash=...)` & `get_silence_gaps(asset_hash=..., include_fillers=true)` — read structure, pauses, and filler words as compact text. Use `analyze_narrative` for sentence segments (`gap_after_s`).
4. **Visual drill-down at decision points only:** use `inspect_media` on narrow `[start_sec, end_sec]` windows or `get_timeline_view` (filmstrip + waveform + word labels) for ambiguous retakes or final self-review.

## 2. Cutting & Silence Craft

- **Target duration:** stay within ±10% of the brief; never pad with weak shots.
- **Cut via clip bounds:** `AddClipOp` `in_point_sec`/`out_point_sec` IS the silence cut — audio and video stay locked together with no separate audio `silenceremove`.
- **Use server alignment:** call `edit_project(generate="silence_cuts")` (preserves breaths `< 600 ms` and protects `min_segment_s=2.0`) and commit with `apply_silence_gaps(snap_to_words=true, padding_ms=50..120)`. Never hand-roll `ffmpeg silencedetect`.
- **Silence tiers:** `≥ 400 ms` clean cut; `150–400 ms` check visually; `< 150 ms` avoid (mid-phrase). Review filler words separately before cutting.
- **Pacing & variety:** hook in the first 5 s; peak around 60–70%; mix 2–6 s cuts with occasional 1 s punches and 8–12 s holds. Drop silent or unusable shots unless covered by voiceover/music.

## 3. Transitions, Color & Graphics

- **Transitions:** default `cut`; use `fade` at section breaks and `dissolve` for soft handoffs.
- **Color grading:** prefer `edit_project(operation="auto_color_grade", params={"preset": "auto"|"subtle"|"neutral_punch"|"warm_cinematic"|"none"})` (bounded ±8% contrast/gamma/saturation per clip) instead of stacking manual `brightness`/`contrast`/`saturation`.
- **GPU-fast vs MLT ops:** `brightness`, `contrast`, `saturation`, `color_grade`, `curves`, `colorbalance`, captions, multitrack overlays, and `volume`/`gain`/`afade` stay on Orca’s fast GPU direct render + 1080p NV12 live preview path. Escape to `RawMltXmlOp` only for zoom (`affine`), denoise (`afftdn`), or compression (`acompressor`) — see `freeform_and_effects.md`. Never promise cursor-following zoom (no pointer telemetry exists).
- **Graphics & stock:** search licensed stock (`search_assets` → `import_asset`) before generating. Use editable JSX graphics (`mode=graphics` + `commit_graphics`) or native HyperFrames (`add_hyperframes_overlay` with JSON `variables`, non-linear easing, ≥1 s final hold). Do not create new Remotion ops.

## 4. Pre-Commit Sanity Check

Before calling `apply_studio_changes`, `propose_studio_changes`, or `apply_generated_ops`:
- Every clip has `0 <= in_point_sec < out_point_sec <= asset_duration` and a hash from `list_assets`.
- Every transition/effect/overlay targets existing clips.
- Test any `RawMltXmlOp` / `FreeFormCodeOp` (which bypass reference validation) via `preview-chunks` or `proxy` on a disposable copy first.
