---
name: orca-editor-style-memory
description: >-
  Read, confirm, and persist user editing preferences in Orca Editor via
  get_style_profile, capture_style_hint, and set_pinned_value.
---

# Orca Editor — Style Memory

Reuse confirmed user taste so later turns need less prompting and fewer tokens.

## Read Before Planning

1. Call `query_project({"query": "get_style_profile", "params": {"op_type": "<AddClip|AddTransition|AddEffect>"}})`.
2. Honor `<pinned>` values and high-confidence entries. Read saved project notes/skills via `get_editing_context(view="guidance")` (editorial reference only, never execution permission).

## Capture Confirmed Preferences

Only save after an unambiguous statement or user confirmation:

```json
{
  "operation": "capture_style_hint",
  "params": {
    "category": "pacing|transitions|fades|color|audio|text_captions|visual_treatment|export|corrections|other",
    "hint": "Concise preference",
    "key": "optional.dot.path",
    "value": "optional pin",
    "confirmed": true
  }
}
```

- Use `set_pinned_value` for hard overrides (e.g. `aspect_ratio`, target duration).
- Use `capture_style_hint` for soft taste rules and recurring corrections.
- Never silently learn casual chat, never invent a missing profile, never overwrite pins unasked, and never dump the full profile into replies (just note e.g. `"using your 9:16 pin"`).
