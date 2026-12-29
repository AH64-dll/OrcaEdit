"""Private, newline-delimited stdio bridge for the Rune process.

One session owns one selected project. Mutations, proposals and exports use
the same transactions and worker processes as MCP. No HTTP server is started.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from open_edit.agent.tools.pyagent_ingest_local import ingest_local
from open_edit.kernel.edit_graph_service import (
    initialise_project as _initialise_project,
    open_store,
)
from open_edit.kernel.edit_proposals import decide_proposal, get_edit_proposals
from open_edit.kernel.export_service import (
    ExportSettings,
    _project_snapshot,
    capture_export,
    export_defaults,
)
from open_edit.kernel.project_guidance import Guidance, read_guidance, save_guidance
from open_edit.kernel.render_jobs import RenderJobService
from open_edit.kernel.studio_service import commit_studio, save_editing_selection
from open_edit.mcp.config import host_config
from open_edit.mcp import connection
from open_edit.kernel import review_threads
from open_edit.voice import Voice
from open_edit.kernel import project_guidance as guidance
from open_edit.kernel.request_history import revert_request
from open_edit.storage.edit_graph import GraphRevisionConflict


def project_state(root: Path) -> dict:
    store = open_store(root)
    try:
        revision, timeline, assets = _project_snapshot(root)
    except ValueError as exc:
        # An earlier client may have committed an invalid timeline. Keep Undo
        # and the review inbox available without presenting a partial edit.
        from open_edit.ir.types import Timeline
        from open_edit.storage.assets import list_assets_from_disk

        revision = store.graph_revision()
        timeline, assets = (
            Timeline(),
            {a.asset_hash: a for a in list_assets_from_disk(root)},
        )
        problem = str(exc)
    else:
        problem = ""
    history = store.history()
    media = [
        {
            "id": a.asset_hash,
            "name": Path(a.original_path).name,
            "kind": a.type,
            "length": a.duration_sec,
            "width": a.width,
            "height": a.height,
            "fps": a.fps,
            "linked": a.linked,
            "online": bool(a.stored_path and Path(a.stored_path).is_file()),
            "proxy": a.proxy_status,
        }
        for a in assets.values()
    ]
    tracks = []
    for t in timeline.tracks:
        clips = []
        for c in sorted(t.clips, key=lambda clip: clip.position_sec):
            asset = assets.get(c.asset_hash)
            clips.append(
                {
                    "id": c.clip_id,
                    "name": c.label or (Path(asset.original_path).name if asset else "Graphics"),
                    "start": c.position_sec,
                    "length": c.out_point_sec - c.in_point_sec,
                    "source": c.in_point_sec,
                    "hash": c.asset_hash,
                    "locked": c.locked or t.locked,
                    "muted": c.muted,
                    "hidden": c.hidden,
                    "effects": len(c.effects),
                }
            )
        tracks.append({"id": t.track_id, "kind": t.kind, "clips": clips})
    video = next(
        (
            assets.get(c.asset_hash)
            for t in timeline.tracks
            if t.kind == "video"
            for c in t.clips
            if c.asset_hash in assets
        ),
        None,
    )
    return {
        "path": str(root),
        "name": root.name,
        "revision": revision,
        "problem": problem,
        "duration": timeline.duration_sec,
        "fps": (video and video.fps) or 30,
        "assets": sorted(media, key=lambda a: a["name"].casefold()),
        "tracks": tracks,
        "undo": bool(history["undo"]),
        "redo": bool(history["redo"]),
        "history": history["actions"][-100:],
        "proposals": get_edit_proposals(root)["proposals"],
        "guidance": read_guidance(root).model_dump(mode="json"),
        "defaults": guidance.read_defaults().model_dump(mode="json"),
        "context_version": guidance.compiled(root)["context_version"],
        "agent": connection.status(root),
        "notes": review_threads.threads(root, timeline=timeline, project_id=store.project_id),
        "objects": sorted(timeline.object_tracks),
        "canvas": [(video and video.width) or 1920, (video and video.height) or 1080],
    }


def edit(root: Path, req: dict) -> None:
    rev, timeline, assets = _project_snapshot(root)
    if rev != req["revision"]:
        raise GraphRevisionConflict(req["revision"], rev)
    action = req["action"]
    if action == "append":
        asset = assets.get(req["id"])
        if asset is None:
            raise ValueError("Media unavailable. Refresh the project and import the file again.")
        kind = "audio" if asset.type == "audio" else "video"
        track = next(
            (t for t in timeline.tracks if t.kind == kind and t.track_id != "video_graphics"),
            None,
        )
        end = (
            max(
                (c.position_sec + c.out_point_sec - c.in_point_sec for c in track.clips),
                default=0,
            )
            if track
            else 0
        )
        op = {
            "kind": "add_clip",
            "asset_hash": asset.asset_hash,
            "position_sec": end,
            "out_point_sec": 5.0 if asset.type == "image" else asset.duration_sec,
            "track_kind": kind,
            "track_id": track.track_id if track else ("A1" if kind == "audio" else "V1"),
        }
    else:
        clip = next(
            (c for t in timeline.tracks for c in t.clips if c.clip_id == req["id"]),
            None,
        )
        if not clip:
            raise ValueError("Select a clip on the timeline first.")
        op = {"clip_id": clip.clip_id}
        if action in ("split", "trim in", "trim out"):
            at = req["time"]
            point = clip.in_point_sec + (at - clip.position_sec)
            if not clip.in_point_sec < point < clip.out_point_sec:
                raise ValueError("Move the playhead inside the selected clip.")
            if action == "split":
                op.update(kind="split_clip", at_sec=at)
            else:
                op.update(
                    kind="trim_clip",
                    new_in_point_sec=point if action == "trim in" else clip.in_point_sec,
                    new_out_point_sec=point if action == "trim out" else clip.out_point_sec,
                )
        elif action == "move":
            op.update(
                kind="move_clip",
                new_track_id=clip.track_id,
                new_position_sec=req["time"],
            )
        elif action == "mute":
            op.update(kind="set_clip_properties", muted=not clip.muted)
        elif action in ("remove", "ripple"):
            op.update(kind="remove_clip" if action == "remove" else "ripple_delete_clip")
        else:
            raise ValueError("Unknown timeline command")
    commit_studio(
        root,
        expected_revision=rev,
        changes=[],
        ops=[op],
        label=action.capitalize() + " clip",
    )


class Session:
    def __init__(self):
        self.root = None
        self.service = RenderJobService()
        self.job = None
        self._play_dir = None
        self._last_preview = None
        self._range_frame = 0
        self.voice = Voice()
        self._reader = None
        self._token = None
        self.inbox = None
        self.chat_host = None
        self._links = {}
        self._next_check = 0
        self._last_focus = None
        self._next_focus = 0

    def remember_links(self, state):
        self._links = {a["id"]: a["online"] for a in state["assets"] if a["linked"]}

    def close_inbox(self):
        if self.chat_host:
            self.chat_host.stop()
            self.chat_host = None
        if self.inbox:
            self.inbox.profile.close()
            self.inbox = None

    @staticmethod
    def _range_reply(item, revision, n, d):
        path, first, end = item
        return dict(
            preview=str(path),
            preview_revision=revision,
            preview_start=first * d / n,
            preview_end=end * d / n,
            message="Playing cached range",
        )

    async def _poll_project(self, root, req, rev):
        if self.chat_host and self.chat_host.poll():
            self.chat_host = None
        if self.inbox:
            try:
                await self.inbox.tick()
            except Exception:
                self.close_inbox()
                raise
        # A held WAL reader avoids opening the graph and running migrations
        # on every display tick. Read the committed revision, never mtimes.
        if self._links:
            import time

            if time.monotonic() >= self._next_check:
                self._next_check = time.monotonic() + 0.75
                from open_edit.storage.assets import linked_source

                if any(
                    bool(linked_source(root / ".open_edit/assets", k)) != v for k, v in self._links.items()
                ):
                    self._last_preview = None
                    state = project_state(root)
                    self.remember_links(state)
                    return {
                        "project": state,
                        "offline": not all(self._links.values()),
                        "message": "Linked media changed. Check the media panel.",
                    }
        if "serial" in req:
            meta = dict(
                self._reader.execute(
                    "SELECT key,value FROM project_meta WHERE key IN ('graph_revision',?)", (connection.KEY,)
                )
            )
            agent = json.loads(meta.get(connection.KEY, "{}"))
            if agent.get("mode") and rev == int(meta.get("graph_revision", 0)) and "time" in req:
                import time

                now = time.monotonic()
                focus = (root, rev, req.get("id"), req["time"])
                if self._last_focus != focus and now >= self._next_focus:
                    try:
                        save_editing_selection(
                            root,
                            expected_revision=rev,
                            selected_ids=[req["id"]] if req.get("id") else [],
                            annotation_ids=[],
                            document_id=None,
                            playhead_sec=req["time"],
                        )
                        if self.inbox:
                            from open_edit.mcp.inbox import publish

                            publish(
                                self.inbox.folder / "focus.json",
                                dict(graph_revision=rev, playhead_sec=req["time"], clip_id=req.get("id")),
                            )
                        self._last_focus = focus
                        self._next_focus = now + 0.12
                    except GraphRevisionConflict:
                        return {"project": project_state(root)}

            pending = [
                p[0]
                for p in self._reader.execute(
                    "SELECT proposal_id FROM edit_proposals WHERE state='pending' ORDER BY rowid DESC"
                )
            ]
            if (
                rev == int(meta.get("graph_revision", 0))
                and req.get("pending") == pending
                and req["serial"] == agent.get("serial")
            ):
                return {}
            return {"project": project_state(root), "message": "Project updated"}
        inbox = get_edit_proposals(root)
        if inbox["graph_revision"] == rev and req.get("pending") == [
            p["proposal_id"] for p in inbox["proposals"]
        ]:
            return {}
        return {"project": project_state(root), "message": "Project updated"}

    async def request(self, req: dict) -> dict:
        action = req["action"]
        if (
            self.job
            and self.job.mode == "preview-chunks"
            and action not in ("poll", "cancel", "disconnect", "stop")
        ):
            await self.service.cancel(self.root, self.job.job_id)
            self.job = None
        if (
            self.job
            and (self.job.mode != "final" or action in ("open", "new", "export"))
            and action not in ("poll", "cancel", "disconnect", "stop")
        ):
            raise ValueError("Finish or cancel the render first.")
        if action in ("open", "new"):
            path = Path(req["path"]).expanduser().resolve()
            if action == "new":
                if path.exists() and (not path.is_dir() or any(path.iterdir())):
                    raise ValueError("Choose a new name or an empty project folder.")
                path.mkdir(exist_ok=True)
                _initialise_project(path)
            if (path / "edit_graph.db").exists():
                raise ValueError("Legacy or ambiguous project. Open a migrated copy instead.")
            if not (path / ".open_edit/edit_graph.db").is_file():
                raise ValueError("Choose the project folder containing .open_edit/edit_graph.db.")
            state = project_state(path)
            if self.root and self.root != path:
                self.voice.finish(discard=True)
                connection.disconnect(self.root)
                self._token = None
                self.close_inbox()
                self._last_preview = None
            if self._reader is not None:
                self._reader.close()
            import sqlite3

            self._reader = sqlite3.connect(path / ".open_edit/edit_graph.db", isolation_level=None)
            self.root = path
            self._last_preview = None
            self.remember_links(state)
            if (
                not self._token
                and state["agent"].get("host") in ("files", "codex-chat")
                and state["agent"].get("mode")
            ):
                state["agent"]["mode"] = None
                state["agent"]["reconnect"] = True
            return {"project": state, "choices": guidance.choices(), "message": "Project opened"}
        root = self.root
        if root is None:
            raise ValueError("Open a project first.")
        rev = req.get("revision")
        if action in ("preview", "export"):
            snapshot = _project_snapshot(root)
            defaults = export_defaults(root, snapshot=snapshot)
            if rev != defaults["graph_revision"]:
                raise GraphRevisionConflict(rev, defaults["graph_revision"])
            settings = defaults["settings"]
            if action == "preview":
                _, timeline, assets = snapshot
                if any(
                    c.asset_hash in assets
                    and assets[c.asset_hash].linked
                    and not assets[c.asset_hash].stored_path
                    for track in timeline.tracks
                    for c in track.clips
                ):
                    self._last_preview = None
                    raise ValueError(
                        "An original used by this timeline is offline or changed. Relink it first."
                    )
                if req.get("live") and os.environ.get("ORCA_LIVE", "1") == "1":
                    from open_edit.render.live_monitor import prepare_monitor

                    if self._play_dir is None:
                        self._play_dir = tempfile.TemporaryDirectory(
                            prefix="orca-play-", ignore_cleanup_errors=True
                        )
                    current, timeline, assets = snapshot
                    if current != rev:
                        raise GraphRevisionConflict(rev, current)
                    # A monitor-only resource failure should leave the full
                    # compositor available for the same validated revision.
                    try:
                        live = prepare_monitor(
                            root,
                            timeline,
                            assets,
                            Path(self._play_dir.name),
                            settings,
                            force_live=bool(req.get("interactive")),
                        )
                    except (OSError, ValueError, KeyError, RuntimeError):
                        live = None
                    if live and open_store(root).graph_revision() == current:
                        return {"live": live, "preview_revision": current, "message": "Live preview"}
                    if open_store(root).graph_revision() != current:
                        return {"project": project_state(root), "superseded": True}
                if self._last_preview is not None:
                    key, path, stamp = self._last_preview
                    if key == (root, rev) and path.is_file() and path.stat().st_mtime_ns == stamp:
                        return {"preview": str(path), "message": "Preview ready (cached)"}
                if os.environ.get("ORCA_SOURCE_PREVIEW", "1") == "1":
                    from open_edit.render.direct_video import source_preview

                    if self._play_dir is None:
                        self._play_dir = tempfile.TemporaryDirectory(
                            prefix="orca-play-", ignore_cleanup_errors=True
                        )
                    current, timeline, assets = snapshot
                    if current != rev:
                        raise GraphRevisionConflict(rev, current)
                    path = source_preview(root, timeline, assets, Path(self._play_dir.name))
                    if path is not None and open_store(root).graph_revision() == rev:
                        self._last_preview = ((root, rev), path, path.stat().st_mtime_ns)
                        return {"preview": str(path), "message": "Playing original clip"}
                if req.get("interactive"):
                    from open_edit.render.range_review import parameters, artifacts

                    n, d = settings["fps_num"], settings["fps_den"]
                    last = round(timeline.duration_sec * n / d) - 1
                    if last < 0:
                        raise ValueError("Add media to the timeline first")
                    frame = min(last, max(0, round(float(req.get("time", 0)) * n / d)))
                    w, h = settings["width"], settings["height"]
                    ratio = min(1, 640 / max(w, h))
                    plan = dict(
                        num=n,
                        den=d,
                        width=max(16, 2 * round(w * ratio / 2)),
                        height=max(16, 2 * round(h * ratio / 2)),
                    )
                    params = parameters(plan, [frame])
                    params["chunk_frames"] = max(1, round(3 * n / d))
                    available = artifacts(root, rev, params, [frame])
                    if available:
                        return self._range_reply(available[frame], rev, n, d)
                    if self.job:
                        raise ValueError("Range preview waiting for active export")
                    self._range_frame = frame
                    self.job = self.service.enqueue(
                        root.name, root, "preview-chunks", expected_revision=rev, params=params
                    )
                    return {"rendering": "preview", "message": "Preparing the visible range…"}
                # Keep the sequence's aspect ratio and exact frame timebase.
                # Prefer GPU encoding (with automatic CPU fallback) for fast HD previews.
                width, height = settings["width"], settings["height"]
                scale = min(1.0, 1280 / max(width, height))
                size = [max(16, 2 * round(d * scale / 2)) for d in (width, height)]
                params = {
                    "encoder_backend": "gpu",
                    "scale": f"{size[0]}x{size[1]}",
                    "frame_rate_num": settings["fps_num"],
                    "frame_rate_den": settings["fps_den"],
                }
            else:
                path = Path(req["path"])
                settings.update(
                    filename=path.name,
                    folder=str(path.parent),
                    encoder="cpu" if req.get("cpu") else "auto",
                    quality=req.get("quality", "standard"),
                )
                if os.name == "nt" and req.get("cpu") and settings["quality"] == "standard":
                    settings["speed"] = "fast"
                params = {"export": capture_export(root, rev, ExportSettings(**settings))}
            try:
                if self.job:
                    raise ValueError("A rendered preview will be available after export")
                self.job = self.service.enqueue(
                    root.name,
                    root,
                    "proxy" if action == "preview" else "final",
                    expected_revision=rev,
                    params=params,
                )
            except Exception:
                if "export" in params:
                    shutil.rmtree(
                        root / ".open_edit/exports" / params["export"]["snapshot"],
                        ignore_errors=True,
                    )
                raise
            return {"rendering": action}
        if action in ("poll", "cancel") and self.job:
            job_id = self.job.job_id
            changes = {}
            if self.job.mode == "preview-chunks" and action == "poll" and "revision" in req:
                changes = await self._poll_project(root, req, rev)
                if open_store(root).graph_revision() != self.job.graph_revision or changes.get("offline"):
                    await self.service.cancel(root, job_id)
                    self.job = None
                    return {"superseded": True, "project": project_state(root), **changes}
            if action == "cancel":
                await self.service.cancel(root, job_id)
            job = self.service.get(root, job_id)
            if job and job.status in ("running", "queued", "cancelling"):
                changes = (
                    await self._poll_project(root, req, rev)
                    if action == "poll" and job.mode == "final"
                    else changes
                )
                return {"rendering": "export" if job.mode == "final" else "preview", **changes}
            self.job = None
            if job and job.status == "cancelled":
                return {"message": "Render cancelled"}
            if (
                not job
                or job.status != "succeeded"
                or not job.output_path
                or not Path(job.output_path).is_file()
            ):
                raise ValueError((job and job.error) or "Render did not produce a playable file.")
            if job.mode == "final":
                if not (job.result or {}).get("export_verification", {}).get("passed"):
                    raise ValueError("Export verification failed.")
                return {
                    "export": job.output_path,
                    "message": f"Verified export ({job.result.get('encoder', 'H.264')}) saved to "
                    + job.output_path,
                }
            if open_store(root).graph_revision() != job.graph_revision:
                raise ValueError("Timeline changed during preview. Refresh and render again.")
            if job.mode == "preview-chunks":
                from open_edit.render.range_review import artifacts

                params = job.params
                available = artifacts(root, job.graph_revision, params, [self._range_frame])
                if not available:
                    raise ValueError("Could not compose the requested range")
                return self._range_reply(
                    available[self._range_frame], job.graph_revision, params["fps_num"], params["fps_den"]
                )
            path = Path(job.output_path)
            self._last_preview = ((root, job.graph_revision), path, path.stat().st_mtime_ns)
            return {"preview": job.output_path, "message": "Preview ready"}
        if action == "poll":
            return await self._poll_project(root, req, rev)
        if action.startswith("studio_"):
            from open_edit.desktop_studio import studio_request

            result = studio_request(root, req)
            if action == "studio_read":
                return {"studio": result}
            return {"project": project_state(root), "message": result["message"]}
        if action in ("record_voice", "stop_voice", "attach_voice", "discard_voice", "play_voice", "dictate"):
            if action == "record_voice":
                self.voice.start()
            elif action == "stop_voice":
                self.voice.finish()
            elif action == "attach_voice":
                self.voice.attach(req["path"])
            elif action == "discard_voice":
                self.voice.finish(discard=True)
            elif action == "play_voice":
                self.voice.play(
                    review_threads.attachment(root, req["id"]) if req.get("id") else self.voice.data
                )
            elif action == "dictate":
                return {
                    "transcript": self.voice.transcript(),
                    "message": "Review the transcript before saving",
                }
            return {
                "voice": bool(self.voice.data),
                "recording": self.voice.recording,
                "message": "Recording · up to 60 seconds" if self.voice.recording else "Voice note updated",
            }
        if action in ("note", "reply_note", "resolve", "reopen", "delete_note", "assign", "transcript"):
            if action == "note":
                if self.voice.recording:
                    raise ValueError("Stop recording before saving")
                review_threads.save(root, req, self.voice.data)
                self.voice.data = None
            else:
                review_threads.change(root, req)
            if self.inbox:
                self.inbox.snapshot()
            return {
                "project": project_state(root),
                "message": "Frame comments updated",
                "voice": bool(self.voice.data),
            }
        if action == "connect":
            if req["format"] == "codex-chat":
                from open_edit.mcp.chat_host import executable

                executable()
            self.close_inbox()
            self._token = connection.connect(root, req["mode"], req["format"], media=req.get("media", False))
            if req["format"] == "codex-chat":
                return {
                    "project": project_state(root),
                    "message": "Codex ready. Send shares your request and project context.",
                }
            if req["format"] == "files":
                from open_edit.mcp.inbox import Inbox

                self.inbox = Inbox(root, self._token)
                return {"project": project_state(root), "config": str(self.inbox.folder)}
            config = host_config(root, req["format"], bundled_skills=True, session_token=self._token)
            return {"project": project_state(root), "config": config}
        if action in ("disconnect", "stop"):
            self.close_inbox()
            connection.disconnect(root, stop=action == "stop")
            self._token = None
            return {"project": project_state(root), "message": "Agent access revoked"}
        if action == "message":
            if self.chat_host:
                raise ValueError("Wait for the current reply or stop the agent first")
            state = connection.status(root)
            if state.get("host") == "codex-chat" and not self._token:
                raise ValueError("Reconnect Codex before sending")
            save_editing_selection(
                root,
                expected_revision=rev,
                selected_ids=[req["id"]] if req.get("id") else [],
                annotation_ids=[],
                document_id=None,
                playhead_sec=req["time"],
            )
            connection.post(
                root,
                req["text"],
                time_sec=req["time"],
                context_version=guidance.compiled(root)["context_version"],
            )
            if self.inbox:
                self.inbox.snapshot()
            if state.get("host") == "codex-chat":
                from open_edit.mcp.chat_host import ChatHost

                self.chat_host = ChatHost(root, self._token, req["text"])
            return {"project": project_state(root), "message": "Request saved for connected agent"}
        if action in ("check_revert", "revert"):
            result = revert_request(
                root, expected_revision=rev, request_id=req["id"], preview=action == "check_revert"
            )
            if action == "check_revert" or not result["can_revert"]:
                return {"inverse": result, "message": "Review the inverse before applying"}
            return {"project": project_state(root), "message": "Agent request undone"}
        if action == "config":
            return {"config": host_config(root, req["format"], review_first=True, bundled_skills=True)}
        if action == "detail":
            return get_edit_proposals(root, proposal_id=req["id"])
        if action == "focus":
            save_editing_selection(
                root,
                expected_revision=rev,
                selected_ids=[req["id"]] if req.get("id") else [],
                annotation_ids=[],
                document_id=None,
                playhead_sec=req["time"],
            )
            return {"message": "Selection and playhead shared with the project agent"}
        message = "Saved"
        if action in ("link", "relink", "collect", "replace"):
            self._last_preview = None
            from open_edit.storage.assets import AssetStore

            media = AssetStore(root / ".open_edit/assets")
            if action == "collect":
                media.collect(req["id"])
                message = "Original copied into project"
            elif action == "relink":
                media.link(req["path"], expected_hash=req["id"])
                message = "Original reconnected"
            elif action == "replace":
                item = media.link(req["path"])
                current, timeline, assets = _project_snapshot(root)
                clip = next(c for t in timeline.tracks for c in t.clips if c.clip_id == req["id"])
                if item.type != assets[clip.asset_hash].type or (
                    item.type != "image" and item.duration_sec < clip.out_point_sec
                ):
                    raise ValueError("Choose matching media long enough to cover the trim")
                commit_studio(
                    root,
                    expected_revision=rev,
                    changes=[],
                    label="Replace selected source",
                    ops=[dict(kind="replace_clip_source", clip_id=req["id"], new_asset_hash=item.asset_hash)],
                )
                message = "Replaced selected clip. The previous source is preserved."
            else:
                for file in req["paths"]:
                    media.link(file)
                message = "Linked originals"
        elif action == "import":
            result = ingest_local({"paths": req["paths"], "transcribe": False}, str(root))
            if result["status"] != "ok":
                message = f"Imported {result.get('count', 0)}. " + str(
                    result.get("errors") or result.get("error")
                )
            else:
                message = f"Imported {result['count']} files"
        elif action in ("approve", "reject"):
            decide_proposal(root, proposal_id=req["id"], decision=action, expected_revision=rev)
            message = "Proposal approved" if action == "approve" else "Proposal rejected"
        elif action in ("undo", "redo"):
            open_store(root).history_step(action, rev)
        elif action == "defaults":
            guidance.save_defaults(req["defaults_revision"], req["memory"], req["skills"])
        elif action == "guidance":
            saved = read_guidance(root).guidance.model_dump()
            saved.update(memory=req["memory"], remember=bool(req["memory"].strip()))
            if not saved["remember"]:
                saved["memory"] = ""
            if "skills" in req:
                saved.update(
                    skills=req["skills"],
                    disabled_skills=req.get("disabled_skills", []),
                    exclude_global=req.get("private", False),
                )
                if saved["skill"] != "custom" or req.get("clear_custom"):
                    saved.update(skill="none", markdown="", filename="")
                if req.get("markdown"):
                    saved.update(skill="custom", markdown=req["markdown"], filename=req["filename"])
            elif req.get("skill") and req["skill"] != "custom":
                saved.update(skill=req["skill"], markdown="", filename="")
            save_guidance(root, req["guidance_revision"], Guidance(**saved))
        elif action != "refresh":
            edit(root, req)
        if self.inbox and action in ("defaults", "guidance", "import", "link", "relink"):
            self.inbox.snapshot()
        state = project_state(root)
        self.remember_links(state)
        return {"project": state, "message": message}


async def serve():
    from open_edit.runtime import activate

    activate()
    session = Session()
    output = sys.stdout
    sys.stdout = sys.stderr
    try:
        while line := await asyncio.to_thread(sys.stdin.readline):
            try:
                response = await session.request(json.loads(line))
                data = json.dumps(response, allow_nan=False)
            except Exception as exc:  # noqa: BLE001 - isolate malformed bridge requests
                data = json.dumps({"error": str(exc)[:2000] or type(exc).__name__})
            print(data, file=output, flush=True)
    finally:
        if session.root and (session.chat_host or session.inbox):
            connection.disconnect(session.root)
        session.voice.finish(discard=True)
        session.close_inbox()
        await session.service.shutdown()


if __name__ == "__main__":
    asyncio.run(serve())
