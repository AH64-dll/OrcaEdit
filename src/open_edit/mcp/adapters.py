"""Map MCP tool calls onto Open Edit pillar dispatch.

``project_path`` is injected server-side — never accepted from the model.
"""
from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
from typing import Any

from open_edit.kernel.tool_executor import execute_tool, execute_trigger_render
from open_edit.kernel.tool_registry import TOOL_REGISTRY, build_tool_schemas

HELPER_TOOL_NAMES = frozenset({"get_render_job", "cancel_render_job"})

_MCP_DESCRIPTION_OVERRIDES: dict[str, str] = {
    "make_video": (
        "The quickest way to a finished video. One spec: picture (film, still or animated .html scene; a list plays in order), voice, music, sounds, "
        "output. Orca draws only changed scenes, updates the timeline in one undo step, exports, checks, and writes the file. "
        "Run it again after any edit. Waits wait_sec, then gives a job_id; work continues without you. draft=true for a quick half-size copy."
    ),
    "look": (
        "See pictures now, no rendering. source: .html scene, media file, 'render' (last export) or empty for the timeline. "
        "Choose moments with at, scene, or start/end/frames; none = one per scene. crop enlarges a detail; sound=true adds a level strip."
    ),
    "status": "What the project holds, running work with percent and time left, whether the last export is current, and the next step.",
    "edit_project": (
        "Provide exactly one of operation or generate. "
        "propose_studio_changes stages for review; apply_studio_changes commits atomically at expected_revision. "
        "Call query_project(query='describe', params={'name': ...}) for parameters."
    ),
    "trigger_render": (
        "Preview or export (mode: preview-chunks, proxy, final, overlay, graphics). "
        "wait_sec waits for the result; otherwise returns job_id and continues even if you disconnect. output_path writes the file there. Check qc_report. "
        "Use expected_revision for a pinned render (required for graphics)."
    ),
    "get_render_job": (
        "Progress, result and qc_report of a make_video or render job. wait_sec waits for it, so do not poll. "
        "include_details=true adds diagnostics and logs."
    ),
}


def mcp_tool_schemas() -> list[dict[str, Any]]:
    """Anthropic/MCP-shaped schemas for pillars + render helpers."""
    schemas: list[dict[str, Any]] = []
    for entry in build_tool_schemas():
        name = entry["name"]
        desc = _MCP_DESCRIPTION_OVERRIDES.get(name, entry.get("description") or "")
        schemas.append({
            **entry,
            "description": desc,
        })
    return schemas


def result_to_json(result: Any) -> str:
    """Serialize a tool result for MCP TextContent."""
    return json.dumps(result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


async def dispatch_mcp_tool(
    name: str,
    arguments: dict[str, Any] | None,
    project_path: Path,
) -> dict[str, Any]:
    """Execute one MCP tool against the pinned project.

    Returns a JSON-serializable dict (success or structured error).
    """
    if arguments is not None and not isinstance(arguments, dict):
        return {
            "ok": False,
            "status": "error",
            "error": "arguments must be an object",
            "error_code": "schema_validation_failed",
        }
    args = dict(arguments or {})
    if not (project_path / ".open_edit" / "edit_graph.db").is_file():
        # A plain folder becomes a project at the first change, not before.
        if name in ("edit_project", "run_script"):
            from open_edit.kernel.edit_graph_service import initialise_project

            await asyncio.to_thread(initialise_project, project_path)
        elif name == "trigger_render" or (name == "look" and not args.get("source")) or (
                name == "query_project" and args.get("query") not in ("describe", "list_builtin_sfx")):
            return {"ok": False, "status": "error", "error_code": "empty_project",
                    "error": "This folder has no project yet. make_video creates one and builds the video; edit_project also starts one."}

    if name == "trigger_render":
        try:
            return await execute_trigger_render(args, project_path)
        except Exception as exc:
            return {
                "ok": False,
                "status": "error",
                "error": str(exc),
                "error_code": "render_failed",
            }

    if name in TOOL_REGISTRY:
        try:
            result = (
                execute_tool(name, args, project_path)
                if name == "cancel_render_job"
                else await asyncio.to_thread(execute_tool, name, args, project_path)
            )
            return await result if inspect.isawaitable(result) else result
        except Exception as exc:
            return {
                "ok": False,
                "status": "error",
                "error": str(exc),
                "error_code": "tool_failed",
            }

    return {
        "ok": False,
        "status": "error",
        "error": f"Unknown tool: {name!r}",
        "error_code": "unknown_tool",
        "available_tools": sorted(TOOL_REGISTRY),
    }
