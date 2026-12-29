---
name: orca-editor-review-notes
description: >-
  Read and act on Orca Editor timeline review notes ("Mark for AI" / audio notes)
  via get_pending_notes without exploring source code.
---

# Orca Editor — Review Notes

Timeline notes are the human → agent feedback channel created in Orca Editor’s
**Guide & review** (Aero) or **Agent** (Minimal) desk (`Mark for AI` / audio notes).

## Workflow

1. Read pending notes: `query_project({"query": "get_pending_notes", "params": {}})` (server injects `project_id`).
2. Each note gives `text`, `anchor.t_start`, `anchor.t_end`, `anchor.track_kind` (`video`|`audio`|`any`), and optional `anchor.track_id`.
3. Apply the smallest targeted edit at `t_start` using `edit_project` (`propose_studio_changes` on review-first, `apply_studio_changes` or pillar ops on direct). Prefer audio ops when `track_kind=audio` and the note is about sound, but follow the text if it spans picture and audio.
4. On direct connections, refresh only the dirty range via `preview-chunks` (or `proxy`) if visual review is needed.

## Rules

- Do not read `notes.db` or source files — use `get_pending_notes`.
- Act only on pending notes unless the user explicitly asks otherwise.
- Never silently delete or dismiss notes; if a note looks obsolete, flag it for the user to remove in Orca.
