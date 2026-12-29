---
name: orca-editor-remotion-migration
description: >-
  Migration-only checklist for porting legacy Remotion compositions in Orca Editor
  to native HyperFrames HTML/CSS/JS.
---

# Orca Editor — Legacy Remotion Migration

Remotion is compatibility/migration-only. Author new motion graphics using
[`hyperframes_native.md`](hyperframes_native.md) (`add_hyperframes_overlay`) or Orca’s editable
JSX graphics worker (`mode=graphics`). Never emit new `AddRemotionCompositionOp` entries.

## Migration Checklist

1. Inspect legacy timing, props, assets, and alpha intent.
2. Recreate as seek-safe HTML/CSS/JS in project-managed HyperFrames files preserving position and duration.
3. Lint, render, and verify frame + A/V parity against legacy output.
4. Retain the legacy graph op until parity passes. Never invoke Remotion or HyperFrames inside `run_script`.
