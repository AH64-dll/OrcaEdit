---
name: orca-editor-effects-freeform
description: >-
  Orca Editor effect catalog (GPU-fast vs MLT) and when to escape to RawMltXmlOp
  or FreeFormCodeOp.
---

# Orca Editor — Effects & Free-Form Escape Hatch

Prefer structured catalog ops first — they validate parameters, support clean undo, and stay on
Orca Editor’s fast GPU direct render + 1080p NV12 live preview path whenever possible.

## Catalog Effects & Pipeline Speed

- **GPU-fast visual (direct CUDA/FFmpeg + 1080p NV12 live preview):** `brightness`, `contrast`,
  `saturation`, `color_grade` (preferred for grading via `auto_color_grade`), `curves`, `colorbalance`.
- **Direct FFmpeg audio mix:** `volume`, `gain`, `afade` (plus first-class `normalize_audio`).
- **MLT compositor fallback:** `luma`, `eq`, `panner`, `delay`, keyframed audio effects, `dissolve`,
  `music_bed`, `sfx`.

## When to Escape to Free-Form

| Goal (not in catalog) | Required op |
|---|---|
| Dynamic zoom / pan | `RawMltXmlOp` with MLT `affine` (`cx`, `cy`, `scale` keyframes) |
| Audio denoise | `RawMltXmlOp` with `afftdn` |
| Audio compression | `RawMltXmlOp` with `acompressor` |
| Audio fade (if not handled directly) | `RawMltXmlOp` with `afade` |
| Runtime-computed batch of ops | `FreeFormCodeOp` (emits IR ops at apply time) |

**Impossible:** cursor-following zoom (no pointer telemetry exists). Offer a fixed keyframed
`affine` trajectory instead.

## Validation Gap (Test First)

`RawMltXmlOp` and `FreeFormCodeOp` bypass reference validation — malformed MLT XML only fails at
render time. Commit via `apply_generated_ops` (or `run_script`) on a disposable copy and verify
with `trigger_render(mode="proxy")` before trusting it on a real project.
