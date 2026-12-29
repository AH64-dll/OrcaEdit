---
name: orca-editor-asset-catalog
description: >-
  Orca Editor asset taxonomy, natural-language SFX/VFX trigger map, LUFS audio targets,
  blend modes, and AssetResolver lookup.
---

# Orca Editor — Asset Catalog & Layering

Use `search_assets` (stock) or `open_edit.asset_resolver.AssetResolver` (local `assets/` indexed
by `open_edit/assets_manifest.json`) instead of scanning folders manually.

## Naming & Layout

`[type]_[category]_[descriptor]_[variant].[ext]` under `assets/audio/{sfx,ambience,music}` and
`assets/video/{overlays,transitions,motion_graphics,elements,backgrounds}`.

## Intent → Asset Trigger Map

| Intent | SFX / Audio | Visual Asset | Blend |
|---|---|---|---|
| Impact / collision | `sfx_impact_heavy_explosion`, `sfx_impact_sub_boom` | `vfx_element_fire` / `explosion` | `Screen` / `Add` |
| Fast cut / move | `sfx_whoosh_fast_air`, `sfx_whoosh_cinematic` | `vfx_transition_zoom` / `whip_pan` | Cut / Alpha |
| Suspense / reveal | `sfx_riser_tension_3s`, `sfx_riser_reverse` | `vfx_overlay_light_leak` | `Screen` |
| Tech error / glitch | `sfx_glitch_digital`, `sfx_glitch_static` | `vfx_overlay_glitch` / `transition` | `Screen` / `Overlay` |
| UI interaction | `sfx_ui_click_soft`, `sfx_ui_popup_bright` | `gfx_callout`, `gfx_subscribe_badge` | Alpha |
| Vintage / film | `ambience_vinyl_crackle`, `sfx_foley_projector` | `vfx_overlay_film_grain_35mm` | `Overlay` / `Soft Light` |

## Track Loudness & Specs

- **A1 Dialogue:** −16 to −18 LUFS | **A2 SFX:** −12 to −18 LUFS (UI clicks −22 LUFS) | **A3 Music:** −24 LUFS (duck −6 to −10 dB under dialogue) | **A4 Ambience:** −28 to −32 LUFS. Peak ceiling: **−1.0 dBFS**.
- **Format:** 48 kHz audio; 1080p/4K video at 24/29.97/30/60 fps; alpha via `yuva420p`/`rgba`/`bgra` or VP9 WebM.

## Programmatic Lookup

```python
from open_edit.asset_resolver import AssetResolver
resolver = AssetResolver()
whoosh = resolver.resolve_by_trigger("scene_transition")
hit = resolver.resolve(category="sfx", tags=["impact", "explosion"])
```
