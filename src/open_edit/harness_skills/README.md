# Orca Editor Agent Skills

Token-efficient playbooks for any agent host driving **Orca Editor** over MCP.
Prefer these guides and `query_project(query="describe")` over reading `open_edit/**` source.

## Routing (load only what the active task needs)

| Skill | File | Load when |
|---|---|---|
| **MCP Playbook** | [`open-edit-mcp.md`](open-edit-mcp.md) | Start of any editing or render session |
| MCP Reference | [`open-edit-mcp-reference.md`](open-edit-mcp-reference.md) | Exact JSON payloads, IR ops, or `run_script` |
| Tool Surface | [`tool_surface.md`](tool_surface.md) | Unfamiliar query/edit/tracking/graphics ops |
| Edit Planning | [`edit-planning.md`](edit-planning.md) | Transcript-first cutting, pacing, grading |
| Review Notes | [`review-notes.md`](review-notes.md) | Acting on human timeline notes (`Mark for AI`) |
| QC Standards | [`qc-standards.md`](qc-standards.md) | Interpreting `qc_report` or render failures |
| Style Memory | [`style-memory.md`](style-memory.md) | Reading or pinning user taste preferences |
| Effects & Free-Form | [`freeform_and_effects.md`](freeform_and_effects.md) | GPU-fast vs MLT effects or `RawMltXmlOp` |
| HyperFrames Graphics | [`hyperframes_native.md`](hyperframes_native.md) | Native HTML/CSS/JS overlays & animations |
| Legacy Remotion | [`remotion_motion.md`](remotion_motion.md) | Porting existing Remotion clips only |
| Asset Catalog | [`asset_catalog_guide.md`](asset_catalog_guide.md) | Stock/SFX triggers, LUFS targets, blend modes |
| Aero Design Language | [`orca-aero-design.md`](orca-aero-design.md) | Styling UI, web pages, or media in Orca Aero |
| Minimal Design Language | [`orca-minimal-design.md`](orca-minimal-design.md) | Styling UI, web pages, or media in Orca Minimal |

## Loading & Token Discipline

1. Start every session with `query_project(query="get_editing_context", params={"view": "brief"})`.
2. Call `query_project(query="describe", params={"name": "<op>"})` for exact parameter schemas instead of loading long docs or grepping source.
3. Access via MCP resources (`orca-editor://skills/<stem>` or `open-edit://skills/<stem>`), MCP prompts, or `OPEN_EDIT_SKILLS_DIR`.
4. Do not read `open_edit/agent/skills/*.py` — those are runtime libraries, not agent docs.
