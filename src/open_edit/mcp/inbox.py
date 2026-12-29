"""Opt-in, session-specific file transport for file-oriented local agents."""

from __future__ import annotations

import base64
import json
import os
import re
from uuid import uuid4

from open_edit.kernel.edit_graph_service import open_store
from open_edit.mcp import connection
from open_edit.mcp.scoped import Profile, guide
from open_edit.storage.live_events import since


def publish(path, data):
    tmp = path.parent / ("." + uuid4().hex + ".tmp")
    with tmp.open("xb") as f:
        f.write(data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False, indent=2).encode())
    os.replace(tmp, path)


class Inbox:
    def __init__(self, root, token):
        self.root = root
        self.token = token
        self.store = open_store(root)
        self.profile = Profile(root, token)
        self.folder = root / ("Orca Agent " + uuid4().hex[:12])
        self.folder.mkdir()
        for name in ["changes", "receipts", "processed"]:
            (self.folder / name).mkdir()
        self.check()
        publish(self.folder / "capabilities.json", dict(tools=self.profile.schemas(), guide=guide()))
        publish(
            self.folder / "README.md",
            b"""# Orca live editing
Read project.json and timeline.json before editing. If focus.json is available,
it gives the latest monitor playhead and selected clip for that revision.
Write commands only to changes.
Write NAME.tmp, close it, then rename it to NAME.json. Use a new name for each command.
Read receipts/NAME.json before continuing. Retry with the same request_id and payload.
The editor watches this session while the project is open. Never modify the database.
The approved mode and available tools are in capabilities.json.
Each command is an object containing project_id, context_version, tool and arguments.
For example use tool edit_project and arguments containing operation apply_studio_changes
and params with expected_revision, request_id, label, ops and changes in live mode.
Use query_project with query preview_frame and params expected_revision, frame for a PNG.
""",
        )
        self.snapshot()

    def check(self):
        for p in [self.folder, *(self.folder / k for k in ("changes", "receipts", "processed"))]:
            if p.resolve() != p or not p.is_dir() or p.is_symlink() or p.is_junction():
                raise ValueError("Agent inbox moved or redirected")

    def snapshot(self):
        from open_edit.desktop import project_state

        self.check()
        state = project_state(self.root)
        ctx = connection.context(self.root, self.token)
        if state["revision"] != ctx["graph_revision"]:
            return
        publish(
            self.folder / "timeline.json",
            {k: state[k] for k in ("name", "revision", "assets", "tracks", "history")},
        )
        publish(self.folder / "project.json", ctx)
        self.revision = state["revision"]

    async def tick(self):
        self.check()
        if getattr(self, "revision", None) != self.store.graph_revision():
            self.snapshot()
        for path in sorted((self.folder / "changes").glob("*.json"))[:4]:
            if not re.fullmatch("[a-zA-Z0-9_-]{1,64}\\.json", path.name):
                continue
            dst = self.folder / "receipts" / path.name
            processed = self.folder / "processed" / (uuid4().hex + "-" + path.name)
            try:
                if (
                    path.is_symlink()
                    or path.resolve() != path
                    or not path.is_file()
                    or path.stat().st_size > 256 * 1024
                ):
                    raise ValueError("Use a regular file under 256 KiB")
                path.rename(processed)
                if dst.exists():
                    raise ValueError("Use a unique command filename")
                request = json.loads(processed.read_bytes())
                if (
                    not isinstance(request, dict)
                    or set(request) != {"project_id", "context_version", "tool", "arguments"}
                    or request["project_id"] != self.store.project_id
                ):
                    raise ValueError("Command must match this project and schema")
                from open_edit.kernel.project_guidance import compiled

                if request["context_version"] != compiled(self.root)["context_version"]:
                    self.snapshot()
                    raise ValueError("Refresh project.json before editing")
                args = request["arguments"]
                result = await self.profile.dispatch(request["tool"], args, self.root)
                blob = result.pop("_monitor_blob", None)
                if blob:
                    attachment = dst.with_suffix(
                        {"image/png": ".png", "video/mp4": ".mp4", "audio/wav": ".wav"}[result["mime"]]
                    )
                    publish(attachment, base64.b64decode(blob))
                    result["attachment"] = attachment.name
                if result.get("changed") and result.get("graph_revision"):
                    feed = since(self.store, args["params"]["expected_revision"])
                    result["events"] = feed["events"]
                    result["preview"] = dict(
                        query="preview_frame", params=dict(expected_revision=result["graph_revision"])
                    )
                if request["tool"] != "query_project":
                    self.snapshot()
            except OSError as exc:
                if path.exists():
                    continue
                result = dict(status="error", error=str(exc))
            except Exception as exc:
                result = dict(status="error", error=str(exc)[:1024])
            if not dst.exists():
                publish(dst, result)
