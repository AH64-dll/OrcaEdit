---
name: orca-minimal-design
description: >-
  Authentic Orca Editor "Minimal" (Native Rune) design language: flat midnight
  surfaces, floating rounded panels on 8px gutters, Orca silhouette mark, calm
  seafoam mint and muted lilac accents, zero gradients, zero glows, zero AI slop.
---

# Orca Editor — Minimal (Native Rune) Design Language

Source of truth: `native/src/ui.rs`.

> **Rule:** Quiet, flat, zero-gradient studio clarity. Zero gradients, zero bevels,
> zero shadows, zero blur — hierarchy comes purely from dark surface steps,
> `1px` hairlines, `8px` gutters, and two calm accents.

## Exact Tokens

- **Surfaces (100% flat):** stage `#090b10`, canvas `#0d1016`, track lane `#11151d`,
  panel `#181c25` (`10px` radius), control `#252b37` (`7px` radius, hover `#3a4352`),
  disabled fill `#1e232c`, hairline `#303642`.
- **Ink & Accents:** ink `#f3f6fb`, faint `#a4afc2`, disabled `#788295`,
  primary/playhead/audio mint `#68e8cf` (hover `#9df5df`, text on mint `#0d1016`),
  video lilac `#b7acff`, alert `#ff9a84`.
- **Clips (`5px` radius):** Video `#484780` (border `#6361aa`, meta `#d7d5ff`);
  Audio `#20564f` (border `#34796c`); selected border `2px solid #68e8cf`.

## Brand, Controls & Anti-Slop Rules

- **Brand:** Flat geometric Orca silhouette (`viewBox="0 0 64 64"`, `#68e8cf` with `#101620` cutout) + **Orca** / **Orca Editor** (`600`, `#f3f6fb`).
- **Buttons (`7px`):** Primary flat `#68e8cf` with `#0d1016` text; Secondary flat `#252b37` with `#f3f6fb` text. Segmented switcher: `#252b37` + `1px solid #303642`, active `#68e8cf` (`5px`).
- **Typography:** Clean sans (`Inter, "Segoe UI", system-ui`) + tabular mono (`MM:SS.mmm` in `#68e8cf` / `#a4afc2`), tracked uppercase eyebrows (`SEQUENCE`, `AT PLAYHEAD`, `REVIEW INBOX`).
- **Forbidden:** any gradient, any glow or drop shadow, glassmorphism/blur, neon colors, pill buttons, busy motion.
