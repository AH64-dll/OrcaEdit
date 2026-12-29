---
name: orca-editor-hyperframes
description: >-
  Native HyperFrames HTML/CSS/JS motion graphics contract and render routing for Orca Editor.
---

# Orca Editor — HyperFrames Native Graphics

Use native HyperFrames HTML/CSS/JS overlays (`add_hyperframes_overlay`) or the editable JSX
graphics worker (`mode=graphics` + `commit_graphics`) for new motion graphics. Do not create new
Remotion compositions.

## Composition Contract

Root element declares: `data-composition-id`, `data-start`, `data-duration`, `data-width`,
`data-height`, `data-fps`. Timed children use `class="clip"`, stable `id`, `data-start`,
`data-duration`, `data-track-index`.

- Register seekable motion in `window.__timelines` (or `data-no-timeline` for static cards).
- Use seek-safe CSS/WAAPI/GSAP with non-linear easing (never wall-clock `setInterval`/`Date.now`).
- Pass structured JSON `variables` to `add_hyperframes_overlay` (injected as `window.__open_edit_vars_<overlayId>`).
- Keep local media inside project-managed composition assets and run HyperFrames lint before render.

## Render & Token Rules

- Preview dirty ranges with `preview-chunks`; full review with `proxy` (or `overlay` for HTML burn-in); deliver with `final`.
- All graphics capture, Chromium, FFmpeg, and GPU encoding run in the host render worker — never inside `run_script`.
- **Token rule:** do not search the codebase for HyperFrames internals; load only this guide and files named by the active operation.
