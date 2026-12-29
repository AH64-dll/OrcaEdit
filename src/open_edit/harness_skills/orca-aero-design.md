---
name: orca-aero-design
description: >-
  Authentic Orca Editor "Aero" (Iris) design language: dark machined slate-metal
  workstation chrome, SVG specular title band, split-gloss bevel controls, warm
  amber playhead, and zero AI slop. Use when styling Orca Editor UI, web pages,
  or media in the Aero aesthetic.
---

# Orca Editor — Aero ("Iris") Design Language

Source of truth: `native/src/ui/aero.rs`, `src/open_edit/serve/static/iris.css`,
`iris-frame.svg`, `native/assets/iris.svg`.

> **Rule:** Fixed title chrome catches light via locally authored SVG reflection
> (`iris-frame.svg`, zero `backdrop-filter`). Everything below — panels, controls,
> monitor wells, timeline clips — is opaque, machined, and geometrically exact.

## Exact Tokens

- **Surfaces:** base `#1a1c20`, panel `#24272c`, rail/ruler `#25282e`, recessed well `#131518`,
  field `#191e23`, stage surround `#101114`, monitor `#0b1118` / `#0b0c0e`, hover `#353a41`.
- **Borders:** hairline `#41464c`, machined edge `#5c6c79`, title top rim `#9aadbd`, bottom seam `#060c11`.
- **Ink & Accents:** text `#f2f4f6`, muted `#b2bac4`, quiet `#9ca7b1`, disabled `#838b95`,
  ice-blue focus/hover `#a1dbff`, amber playhead/timecode `#ffd184`, alert `#ff9a84`.
- **Clips (opaque, `2px` radius):** Video `#34556c` (`border-color: #82a9be #101820 #17242e #63879d`);
  Audio `#30554c` (`border-color: #86ae9e #12221e #15241f #618779`); selected outline `#d0eeff`;
  label tag `#10181fe0`.

## Chrome & Controls

- **Title band (`50px`):** `iris-frame.svg` (`100% 100%`) over
  `linear-gradient(180deg, #536c80 0%, #425d72 7%, #354b5b 48%, #243545 51%, #233340 92%, #192836 100%)`,
  `inset 0 1px #d3edff52`, top `#9aadbd`, bottom `#060c11`.
- **Rail header (`38px`):** `linear-gradient(180deg, #353b42, #292d33)`, `inset 0 1px #ffffff12`, bottom `1px solid #41464c`.
- **Primary button (`4px`):** `linear-gradient(180deg, #528ab1 0%, #457b9e 48%, #326184 51%, #345e7e 100%)`,
  border `#79abcc`, `inset 0 1px #e3f4ff55`, `text-shadow: 0 1px #183449`.
- **Secondary metal button (`4px`):** `linear-gradient(180deg, #505b66 0%, #424b55 47%, #343c45 51%, #393f47 100%)`,
  border `#5c6c79`, `inset 0 1px #fafcff29`.
- **Segmented tray (`5px`):** `#131518` fill, `#41464c` border; active segment `linear-gradient(#435f74, #2e4d63)` + `#718c9f` border (`3px`).

## Brand, Type & Anti-Slop Rules

- **Brand:** Iris aperture lens (`iris.svg`) + **Orca** (`620`, `#fff`, `-0.045em`) **Editor** (`360`, `#d8eafa`).
- **Fonts:** `"Segoe UI", "Noto Sans", system-ui, sans-serif` + tabular `ui-monospace, Consolas` (`MM:SS.CC`).
- **Forbidden:** neon glows (`0 0 20px ...`), `backdrop-filter: blur`, pill CTA buttons (`999px`), gradient text, floating blobs, bouncy hover lifts.
