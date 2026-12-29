---
name: orca-editor-mcp
description: >-
  Core Orca Editor MCP playbook: profile detection (review-first vs direct),
  token-saving read/edit/render loop, GPU fast-path rules, and atomic revisions.
---

# Orca Editor MCP Playbook

You make editorial decisions; **Orca Editor** handles media decoding, timeline state,
GPU compositing, and verified export. Each server is pinned to one project and needs no API key.

## 1. Check Connection Profile First

Inspect advertised tools before planning:

- **Review-first** (default copied from Orca Editor’s *Guide & review* / *Agent* panel): only
  `query_project` and `edit_project(operation="propose_studio_changes")` are available. Stage
  labeled proposals; the human approves or rejects in Orca. Direct edits, `run_script`, and
  `trigger_render` are unavailable.
- **Direct** (trusted local): 6 tools — `query_project`, `edit_project`, `run_script`,
  `trigger_render`, `get_render_job`, `cancel_render_job`.

## 2. Token-Saving Workflow (Minimal Calls)

1. **One cheap snapshot:** call `query_project(query="get_editing_context", params={"view": "brief"})`
   for current `revision`, selection, timed marks, and counts. Call `list_assets` only when you need
   asset hashes/durations; call `get_pending_notes` when acting on user notes.
2. **Schema on demand:** call `query_project(query="describe", params={"name": "<op>"})` (or omit
   `name` to list capabilities; `name="ir"` for Python IR API). Never read source files to guess params.
3. **Narrow visual reads:** use `inspect_media` on the exact `[start_sec, end_sec]` window; pass
   `frames=0` when transcript text alone answers the question.
4. **Batch mutations:** prefer one atomic `apply_studio_changes` (or `propose_studio_changes`) with
   `expected_revision`, `label`, `changes`, and `ops` over many single-op calls. On `stale_revision`,
   re-read `get_editing_context` before retrying — never replay stale batches unchanged.
5. **Avoid redundant renders:** Orca’s native UI streams live 1080p NV12 preview for standard cuts,
   multitrack overlays, captions, and GPU effects. Only call `trigger_render` when you need a
   review artifact (`preview-chunks` for dirty ranges, `proxy` for full timeline) or delivery (`final`).

## 3. Fast Render & Verification Rules

- `trigger_render` defaults to `wait=false` and returns `job_id`. Poll `get_render_job` and check
  `qc_report.passed` and `qc_report.complete` before reporting success.
- **GPU fast path:** `brightness`, `contrast`, `saturation`, `color_grade`, `curves`, `colorbalance`,
  captions, multitrack overlays, and `volume`/`gain`/`afade` run on Orca’s direct GPU/FFmpeg path.
  MLT-only ops (`eq`, `panner`, `delay`, `RawMltXmlOp`) fall back cleanly to MLT.
- **Graphics:** use the editable JSX graphics worker (`mode=graphics` + `commit_graphics`) or native
  HyperFrames (`add_hyperframes_overlay`). Treat Remotion as legacy migration only.
- **Retry vs error:** `{"status": "retry"}` means background transcription/analysis is running — wait
  briefly and retry; never hand-roll `ffmpeg silencedetect`.
