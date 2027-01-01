"""One answer to: what is in this project, what is running, and what is next?"""
from __future__ import annotations

import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from open_edit.kernel import jobs, progress

SHORT = 25


def _plain(seconds: float) -> str:
    return f"{int(seconds // 60)}:{seconds % 60:04.1f}"


def running_jobs(project: Path) -> list[dict[str, Any]]:
    """Everything that is working now, with percent and time left."""
    from open_edit.kernel.render_jobs import DEFAULT_RENDER_JOB_SERVICE

    out, inner = [], set()
    for job in jobs.recent(project, 10):
        if job["status"] in jobs.DONE:
            continue
        inner.add(job.get("render_job_id"))
        out.append({"job_id": job["job_id"], "kind": {"make": "make_video"}.get(job["kind"], job["kind"]), "status": job["status"],
                    **job.get("progress", {})})
    with suppress(Exception):
        for row in DEFAULT_RENDER_JOB_SERVICE.list_jobs(project)[:20]:
            if row.status in ("queued", "running", "cancelling") and row.job_id not in inner:
                now = progress.read(project, row.job_id) or {}
                if row.status == "running" and progress.worker_alive(now) is False:
                    continue
                out.append({"job_id": row.job_id, "kind": f"render {row.mode}", "status": row.status,
                            **{k: v for k, v in now.items() if not k.startswith("_")}})
    return out


def status(project_path: str | Path) -> dict[str, Any]:
    from open_edit.agent.tools._helpers import load_project
    from open_edit.ir.derive import derive_timeline
    from open_edit.kernel.render_jobs import DEFAULT_RENDER_JOB_SERVICE
    from open_edit.storage.assets import AssetStore

    project = Path(project_path).resolve()
    if not (project / ".open_edit" / "edit_graph.db").is_file():
        return {"status": "ok", "ok": True, "project": str(project), "empty": True,
                "next": "This folder is not a project yet. make_video creates one and builds the video."}
    timeline = derive_timeline(load_project(project))
    revision, graph_hash, _valid = DEFAULT_RENDER_JOB_SERVICE._graph_fingerprint(project)
    store = AssetStore(project / ".open_edit" / "assets")
    missing, tracks, clips = [], [], []
    for track in timeline.tracks:
        for clip in track.clips:
            clips.append({"clip_id": clip.clip_id, "track_id": track.track_id, "name": clip.label or clip.clip_id,
                          "start_sec": round(clip.position_sec, 3), "end_sec": round(clip.position_sec + clip.out_point_sec - clip.in_point_sec, 3),
                          **({"effects": [e.effect_type for e in clip.effects]} if clip.effects else {})})
            if clip.asset_hash and not clip.document_id:
                path = store.path(clip.asset_hash)
                if path is None or not path.is_file():
                    missing.append(clip.label or clip.clip_id)
        if track.clips:
            tracks.append(f"{track.label or track.track_id} ({track.kind}, {len(track.clips)} clip{'s' if len(track.clips) != 1 else ''}"
                          + (", hidden" if track.hidden else "") + (", muted" if track.muted else "") + ")")
    out: dict[str, Any] = {"status": "ok", "ok": True, "project": str(project), "revision": revision,
                           "duration_sec": round(timeline.duration_sec, 3), "duration": _plain(timeline.duration_sec), "tracks": tracks}
    if len(clips) <= SHORT:
        out["clips"] = clips  # enough to edit one without another question
    if missing:
        out["missing_media"] = missing[:20]
    working = running_jobs(project)
    if working:
        out["running"] = working
    last = DEFAULT_RENDER_JOB_SERVICE.latest_succeeded(project, "final")
    current = False
    history = jobs.recent(project, 50)
    owner = next((j for j in history if last and j.get("render_job_id") == last.job_id), None)
    if owner and owner["status"] != "succeeded":
        # A successful internal render is not a delivered export.
        last = None
    if last is not None and last.output_path:
        delivered = (owner or {}).get("result", {}).get("output") or last.output_path
        exists = Path(delivered).is_file()
        current = exists and last.edit_graph_hash == graph_hash
        out["last_export"] = {
            "file": delivered, "job_id": owner["job_id"] if owner else last.job_id, "up_to_date": current,
            "check_passed": (last.qc_report or {}).get("passed"),
            "minutes_ago": round((time.time() - last.updated_at) / 60, 1),
            "problems": (last.qc_report or {}).get("problems", []), **({} if exists else {"file_missing": True})}
    recent = [j for j in history[:3] if j["status"] == "failed" and time.time() - j["updated"] < 3600]
    if recent and (last is None or recent[0]["updated"] > last.updated_at):
        out["last_failure"] = {"job_id": recent[0]["job_id"], "error": recent[0].get("error"), "problems": recent[0].get("problems", [])}
    if working:
        out["next"] = f"Wait with get_render_job(job_id={working[0]['job_id']!r}, wait_sec=60)."
    elif missing:
        out["next"] = "Some media files are gone. Run make_video again with the original files, or replace those clips."
    elif not timeline.duration_sec:
        out["next"] = "The timeline is empty. Describe the video to make_video."
    elif "last_failure" in out:
        out["next"] = "The last job failed. Check last_failure before retrying."
    elif "last_export" not in out:
        out["next"] = "Nothing is exported yet. Check it with look, then make_video or trigger_render(mode='final')."
    elif out["last_export"].get("file_missing"):
        out["next"] = "The exported file is missing. Export again to restore it."
    elif not current:
        out["next"] = "The timeline changed after the last export. Export again when you are happy with it."
    elif out["last_export"]["problems"]:
        out["next"] = "The last export has problems; each one says where it is and how to fix it."
    elif out["last_export"]["check_passed"] is not True:
        out["next"] = "The export matches the timeline. Review the file before sharing it."
    else:
        out["next"] = "The last export is up to date and passed its check."
    return out
