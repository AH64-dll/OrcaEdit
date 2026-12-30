"""stdio MCP entry point for Open Edit.

Usage:
  open-edit-mcp --project /path/to/proj
  open_edit mcp --project /path/to/proj
  OPEN_EDIT_PROJECT=/path/to/proj open-edit-mcp
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
from pathlib import Path
from typing import Any

from open_edit.mcp.adapters import dispatch_mcp_tool, mcp_tool_schemas, result_to_json
from open_edit.mcp.context import ProjectPathError, resolve_project_path
from open_edit.mcp.skills import (
    MCP_SKILL_STEMS,
    list_skill_stems,
    load_skill,
    mcp_instructions,
    resource_uri,
    stem_from_uri,
)


def _require_mcp():
    try:
        import mcp as _mcp_pkg

        mcp_file = Path(getattr(_mcp_pkg, "__file__", "") or "").resolve()
        # Editable installs rooted at open_edit/ put this package on sys.path as
        # top-level ``mcp``, shadowing the real MCP SDK.
        if mcp_file.parent.resolve() == Path(__file__).resolve().parent:
            raise ImportError(
                "import 'mcp' resolved to open_edit.mcp (self-shadow). "
                "Install the MCP SDK (pip install 'mcp>=1.30,<2') with the "
                "editable install rooted at the repo (packages=['open_edit'])."
            )
        from mcp.server import Server
        from mcp.server.lowlevel.helper_types import ReadResourceContents
        from mcp.server.stdio import stdio_server
        from mcp.types import (
            CallToolResult,
            GetPromptResult,
            Prompt,
            PromptMessage,
            Resource,
            TextContent,
            Tool,
        )
    except ImportError as exc:
        raise SystemExit(
            "MCP SDK not installed. From the repo root run:\n"
            '  pip install -e ".[mcp]"\n'
            f"({exc})"
        ) from exc
    return (
        Server,
        stdio_server,
        TextContent,
        Tool,
        Resource,
        ReadResourceContents,
        Prompt,
        GetPromptResult,
        PromptMessage,
        CallToolResult,
    )


def _progress_ticker(server: Any, project_path: Path) -> asyncio.Task | None:
    """Tell clients that asked for it how far a long call is, about once a second."""
    try:
        context = server.request_context
        token = context.meta.progressToken if context.meta else None
    except LookupError:
        return None
    if token is None:
        return None

    async def tick() -> None:
        from open_edit.kernel.status import running_jobs

        last = -1.0
        while True:
            await asyncio.sleep(1)
            with contextlib.suppress(Exception):
                working = await asyncio.to_thread(running_jobs, project_path)
                if working:
                    now = working[0]
                    # Stages start again at zero; the protocol wants a number that only grows.
                    last = max(last + 0.01, float(now.get("elapsed_sec") or 0))
                    left = f", about {now['left_sec']} s left" if now.get("left_sec") else ""
                    done = f" {now['percent']:.0f}%" if now.get("percent") is not None else ""
                    await context.session.send_progress_notification(token, last, message=f"{now.get('stage', 'working')}{done}{left}")

    return asyncio.create_task(tick())


def build_server(project_path: Path, *, review_first: bool = False, session_token: str | None = None):
    """Construct an MCP ``server`` bound to ``project_path``."""
    (
        server_class,
        _stdio_server,
        text_content,
        tool,
        resource,
        read_resource_contents,
        prompt,
        get_prompt_result,
        prompt_message,
        call_tool_result,
    ) = _require_mcp()

    from open_edit.mcp import review_profile

    from open_edit.mcp.scoped import Profile
    profile = Profile(project_path, session_token) if session_token else None
    server = server_class(
        "open-edit",
        instructions=profile.instructions if profile else review_profile.INSTRUCTIONS if review_first else mcp_instructions(),
    )

    server.orca_profile = profile

    def guide(stem: str) -> str:
        body = load_skill(stem)
        if profile:
            return profile.instructions + "\n\n" + body
        if review_first:
            # Guides are shared with full-access connections. Mark examples
            # as reference rather than implying unavailable tool permissions.
            return ("Review-first connection: only local inspection and staged proposals are available. "
                    "Direct edits, scripts and render commands in this reference are unavailable; "
                    "use query_project/describe for this connection's supported choices.\n\n" + body)
        return body

    @server.list_tools()
    async def list_tools() -> list[Any]:
        tools: list[Any] = []
        for schema in (profile.schemas() if profile else review_profile.schemas() if review_first else mcp_tool_schemas()):
            tools.append(
                tool(
                    name=schema["name"],
                    description=schema.get("description") or "",
                    inputSchema=schema.get("input_schema") or {"type": "object"},
                )
            )
        return tools

    @server.call_tool()
    async def call_tool(name: str, arguments: dict | None) -> Any:
        dispatch = profile.dispatch if profile else review_profile.dispatch if review_first else dispatch_mcp_tool
        ticker = None
        if dispatch is dispatch_mcp_tool and name in ("make_video", "trigger_render", "get_render_job"):
            ticker = _progress_ticker(server, project_path)
        try:
            result = await dispatch(name, arguments, project_path)
        finally:
            if ticker is not None:
                ticker.cancel()
        if not isinstance(result, dict):
            result = {
                "ok": False,
                "status": "error",
                "error_code": "invalid_tool_result",
                "error": f"Tool {name!r} returned non-object result ({type(result).__name__})",
            }
        failed = (
            result.get("ok") is False
            or result.get("status") in {"error", "retry"}
            or bool(result.get("error"))
        )
        blob = result.pop("_monitor_blob", None) if profile else None
        content = [text_content(type="text", text=result_to_json(result))]
        if blob and not failed:
            from mcp.types import ImageContent, EmbeddedResource, BlobResourceContents
            if result["mime"] == "audio/wav":
                from mcp.types import AudioContent
                content.append(AudioContent(type="audio",data=blob,mimeType="audio/wav"))
            elif result["mime"] == "image/png":
                content.append(ImageContent(type="image",data=blob,mimeType="image/png"))
            else:
                content.append(EmbeddedResource(type="resource", resource=BlobResourceContents(
                    uri=f'orca-preview://clip/{result["sha256"]}.mp4', mimeType="video/mp4",blob=blob)))
        # Only explicit visual queries attach images; arbitrary script output
        # cannot cause the server to read a file selected by the caller.
        if (
            not failed
            and name == 'query_project'
            and isinstance(arguments, dict)
            and arguments.get('query') in {'inspect_media', 'get_timeline_view'}
            and result.get('image_path')
        ):
            from mcp.types import ImageContent

            from open_edit.kernel.media_context import query_image
            attachment = query_image(result, arguments, project_path)
            if attachment:
                content.append(ImageContent(**attachment))
        if not failed and name == "look" and result.get("image_path"):
            import base64

            from mcp.types import ImageContent

            shown = Path(result["image_path"])
            content.append(ImageContent(type="image", data=base64.b64encode(shown.read_bytes()).decode(), mimeType="image/jpeg"))
        return call_tool_result(
            content=content,
            isError=failed,
        )

    @server.list_resources()
    async def list_resources() -> list[Any]:
        resources: list[Any] = []
        available = set(list_skill_stems())
        for stem in MCP_SKILL_STEMS:
            if stem not in available:
                continue
            resources.append(
                resource(
                    uri=resource_uri(stem),
                    name=stem,
                    description=f"Open Edit harness skill: {stem}",
                    mimeType="text/markdown",
                )
            )
        return resources

    @server.read_resource()
    async def read_resource(uri: Any) -> list[Any]:
        uri_str = str(uri)
        stem = stem_from_uri(uri_str)
        if stem is None:
            raise ValueError(f"Unknown resource URI: {uri_str}")
        try:
            text = guide(stem)
        except FileNotFoundError as exc:
            raise ValueError(f"Resource not available: {stem}") from exc
        return [
            read_resource_contents(
                content=text,
                mime_type="text/markdown",
            )
        ]

    @server.list_prompts()
    async def list_prompts() -> list[Any]:
        tool_surface_desc = (
            "Review-first tool reference (local query_project and propose_studio_changes only)."
            if review_first
            else "4-pillar tool surface reference (query/edit/run_script/render)."
        )
        return [
            prompt(
                name="open-edit-playbook",
                description=(
                    "Load the Orca Editor MCP playbook (profiles, token-saving loop, "
                    "GPU fast path). Prefer this over exploring source code."
                ),
            ),
            prompt(
                name="open-edit-reference",
                description=(
                    "Load Orca Editor IR / run_script recipes (reference only in review-first)."
                    if review_first
                    else "Load Orca Editor IR / run_script recipes for timeline construction."
                ),
            ),
            prompt(
                name="open-edit-style-memory",
                description=(
                    "Orca Editor style memory: read, confirm, and pin user taste "
                    "(get_style_profile, capture_style_hint, pins)."
                ),
            ),
            prompt(
                name="open-edit-review-notes",
                description=(
                    "Read and act on Orca Editor timeline review notes "
                    "(get_pending_notes / Mark for AI)."
                ),
            ),
            prompt(
                name="open-edit-tool-surface",
                description=tool_surface_desc,
            ),
            prompt(
                name="open-edit-edit-planning",
                description=(
                    "Orca Editor edit planning: transcript-first cuts, pacing, grading."
                ),
            ),
        ]

    @server.get_prompt()
    async def get_prompt(name: str, arguments: dict | None = None) -> Any:
        del arguments  # no prompt args yet
        stem_map = {
            "open-edit-playbook": "open-edit-mcp",
            "orca-editor-playbook": "open-edit-mcp",
            "open-edit-reference": "open-edit-mcp-reference",
            "orca-editor-reference": "open-edit-mcp-reference",
            "open-edit-style-memory": "style-memory",
            "orca-editor-style-memory": "style-memory",
            "open-edit-review-notes": "review-notes",
            "orca-editor-review-notes": "review-notes",
            "open-edit-tool-surface": "tool_surface",
            "orca-editor-tool-surface": "tool_surface",
            "open-edit-edit-planning": "edit-planning",
            "orca-editor-edit-planning": "edit-planning",
        }
        stem = stem_map.get(name)
        if stem is None:
            raise ValueError(f"Unknown prompt: {name}")
        try:
            text = guide(stem)
        except FileNotFoundError as exc:
            raise ValueError(f"Prompt resource not available: {name}") from exc
        return get_prompt_result(
            description=f"Orca Editor skill: {stem}",
            messages=[
                prompt_message(
                    role="user",
                    content=text_content(type="text", text=text),
                )
            ],
        )

    return server


async def run_stdio(project_path: Path, *, review_first: bool = False, session_token: str | None = None) -> None:
    """Serve MCP over stdin/stdout for the pinned project."""
    _server_cls, stdio_server, *_rest = _require_mcp()
    server = build_server(project_path, review_first=review_first, session_token=session_token)
    import anyio

    from open_edit.mcp.stdio_guard import isolate_stdio

    stdin, stdout = isolate_stdio()
    try:
        async with stdio_server(anyio.wrap_file(stdin), anyio.wrap_file(stdout)) as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        from open_edit.kernel.render_jobs import DEFAULT_RENDER_JOB_SERVICE
        if server.orca_profile:
            server.orca_profile.close()
        await DEFAULT_RENDER_JOB_SERVICE.shutdown()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="open-edit-mcp",
        description=(
            "Local stdio MCP server for Open Edit. "
            "Pin a project with --project or OPEN_EDIT_PROJECT."
        ),
    )
    parser.add_argument(
        "--project",
        default=None,
        help="Absolute path to an Open Edit project (contains .open_edit/). "
             "Defaults to OPEN_EDIT_PROJECT.",
    )
    parser.add_argument('--review-first', action='store_true', help='Allow only inspection and proposals for human review')
    parser.add_argument("--session", help="Editor-issued project session")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    from open_edit.runtime import activate

    activate()
    args = parse_args(argv)
    try:
        project_path = resolve_project_path(args.project, allow_new=not (args.review_first or args.session))
    except ProjectPathError as exc:
        print(f"open-edit-mcp: {exc}", file=sys.stderr)
        return 2

    if not args.session:
        # Agents work on original files. Preview copies are made when the editor
        # needs them, not in the background of every import.
        os.environ.setdefault("OPEN_EDIT_SOURCE_PROXY_AUTO", "0")
    try:
        asyncio.run(run_stdio(project_path, review_first=args.review_first, session_token=args.session))
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
