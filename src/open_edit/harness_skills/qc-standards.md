---
name: orca-editor-qc-standards
description: >-
  How to interpret trigger_render modes, qc_report results, and fix render or
  verification failures in Orca Editor.
---

# Orca Editor — QC Standards

Every server-side render runs `open_edit.qc.gate.run_qc_gate` automatically (parallelized across
4 workers for black-frame, freeze, silence, and thumbnail checks) and attaches `qc_report` to
`get_render_job` (pass `include_details=true` for full logs). There is no separate `qc_check` tool.

## Render Modes & Source Policy

| Mode | Output | Source media | QC policy |
|---|---|---|---|
| `preview-chunks` | Dirty-range interactive chunk cache (manifest) | Ready source proxy or canonical fallback | Range cache |
| `proxy` | Complete-timeline 640×360 review MP4 | Canonical originals (`review-artifact` profile) | `light` cold / `skip` warm cache hit |
| `final` | Full-quality delivery MP4 | Canonical originals only | Always `full` |
| `overlay` | Proxy with burned HyperFrames HTML overlays | Canonical originals | Always `full` |
| `graphics` | Rendered editable JSX graphic in CAS | Graphics worker | Required before `commit_graphics` |

**Check completeness:** read `qc_report.policy`, `qc_report.complete`, and `qc_report.passed`.
A warm-cache `policy=skip` or detector timeout (`complete=false`) is NOT proof of full decode QC.

## QC Checks & Exact Fixes

| Check | Pass rule | Common cause & fix |
|---|---|---|
| `streams` | ≥1 video and ≥1 audio stream | Silent B-roll or bad hash → add `music_bed`/audio or verify hash in `list_assets` |
| `duration` | Within ±1.0 s of brief target | Uncompensated `dissolve` overlap or trailing gap → adjust `in_point_sec`/`out_point_sec` |
| `audio_sync` | Video and audio lengths within ±200 ms | Mismatched source or `RawMltXmlOp` audio filter → inspect source or fix filter duration |
| `black_frames` | No interval ≥0.5 s near-black | Clip trimmed past source end or trailing black → tighten `out_point_sec` |
| `frozen_frames` | No static interval ≥1.0 s | Held static frame/screen recording → shorten, drop, or add subtle `affine` motion |
| `overlays_burned` | Informational (gate cannot OCR) | Verify visually with `get_timeline_view` / `inspect_media`; burn HTML via `mode=overlay` |

## Real-World Failure Modes

- **Unknown asset hash:** never guess paths like `demo/1.mp4`; always copy hashes from `list_assets`.
- **Untranscribed asset (`{"status": "retry"}`):** background transcription is still running — wait
  briefly and retry. Do not fall back to `ffmpeg silencedetect`.
- **Choppy <2 s cuts:** re-run `generate=silence_cuts` with default `keep_breath_ms=600`, `min_segment_s=2.0`.
- **Schema mismatch:** restart the Orca Editor MCP server if tool output disagrees with `describe`.

## Recovery Loop & Budgets

1. Read the failing check and span in `qc_report`.
2. Patch only the offending op via `edit_project` (or `run_script` for free-form) — never rebuild from scratch.
3. Re-verify with `mode=proxy` (fast), then deliver with `mode=final`.

Operator env budgets (defaults): `OPEN_EDIT_PROXY_QC_MODE=light`, `OPEN_EDIT_PROXY_WARM_QC_MODE=skip`,
`OPEN_EDIT_FINAL_QC_BUDGET_SEC=900`, `OPEN_EDIT_QC_BLACKDETECT_MAX_SEC=900`,
`OPEN_EDIT_RENDER_CACHE_MAX_BYTES=1073741824`, `OPEN_EDIT_SOURCE_PROXY_MAX_BYTES=1073741824`.
Canonical CAS sources, active jobs, and newest deliverables are protected from cache eviction.
