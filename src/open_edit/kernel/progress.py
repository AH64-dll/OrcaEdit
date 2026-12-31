"""What a running job is doing right now: stage, percent, speed, time left.

A worker writes a small JSON file next to the project; whoever asks reads it.
Encoders report through FFmpeg's own ``-progress`` file, so no thread has to
babysit them and a crashed reader can never disturb a render.
"""
from __future__ import annotations

import json
import os
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from open_edit.kernel import small_files

ENV = "ORCA_PROGRESS_FILE"


def progress_file(project_path: str | Path, job_id: str) -> Path:
    return Path(project_path) / ".open_edit" / "progress" / f"{job_id}.json"


def _write(path: Path, data: dict[str, Any]) -> None:
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        pending.write_text(json.dumps(data), encoding="utf-8")
        small_files.replace(pending, path, seconds=0.5)


def _target(path: str | Path | None) -> Path | None:
    chosen = path or os.environ.get(ENV)
    return Path(chosen) if chosen else None


def report(stage: str, *, done: float | None = None, total: float | None = None,
           detail: str = "", path: str | Path | None = None) -> None:
    """Publish the current stage. Never raises: progress must not break work."""
    target = _target(path)
    if target is None:
        return
    now, previous = time.time(), {}
    with suppress(OSError, ValueError):
        previous = json.loads(small_files.read_text(target))
    same = previous.get("stage") == stage
    _write(target, {
        "stage": stage, "detail": detail, "done": done, "total": total, "pid": os.getpid(),
        "stage_started": previous.get("stage_started", now) if same else now,
        "started": previous.get("started", now), "updated": now,
    })


def ffmpeg_args(stage: str, total_sec: float, *, detail: str = "", path: str | Path | None = None) -> list[str]:
    """Global FFmpeg options that make an encode report its position for this job."""
    target = _target(path)
    if target is None:
        return []
    log = target.with_suffix(".ffmpeg")
    with suppress(OSError):
        target.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
    report(stage, done=0, total=total_sec, detail=detail, path=target)
    # Not a file:// address: FFmpeg would take "///C:" and "%20" for real parts of the name.
    return ["-stats_period", "0.5", "-progress", f"file:{log.as_posix()}"]


def _ffmpeg_position(target: Path) -> tuple[float | None, str]:
    position, speed = None, ""
    with suppress(OSError, ValueError):
        with target.with_suffix(".ffmpeg").open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 2048))
            tail = handle.read().decode("utf-8", "replace")
        for line in tail.splitlines():
            key, _, value = line.partition("=")
            if key == "out_time_us" and value.strip().lstrip("-").isdigit():
                position = max(0.0, int(value) / 1e6)
            elif key == "speed":
                speed = value.strip()
    return position, speed


def read(project_path: str | Path, job_id: str) -> dict[str, Any] | None:
    """Human-ready snapshot: ``{stage, percent, elapsed_sec, left_sec, detail}``."""
    target = progress_file(project_path, job_id)
    try:
        data = json.loads(small_files.read_text(target))
    except (OSError, ValueError):
        return None
    now = time.time()
    out: dict[str, Any] = {"stage": data.get("stage", ""), "elapsed_sec": round(now - data.get("started", now), 1)}
    if data.get("detail"):
        out["detail"] = data["detail"]
    done, total = data.get("done"), data.get("total")
    position, speed = _ffmpeg_position(target)
    if position is not None and total and target.with_suffix(".ffmpeg").stat().st_mtime >= data.get("stage_started", 0):
        done = position
        if speed and speed != "N/A":
            out["speed"] = speed
    if done is not None and total:
        fraction = min(1.0, max(0.0, done / total))
        out["percent"] = round(100 * fraction, 1)
        spent = now - data.get("stage_started", now)
        if 0.02 <= fraction < 1 and spent > 1:
            out["left_sec"] = round(spent * (1 - fraction) / fraction)
    out["_pid"] = data.get("pid")
    return out


def worker_alive(snapshot: dict[str, Any] | None) -> bool | None:
    """False only when the reporting process is known to be gone."""
    pid = (snapshot or {}).get("_pid")
    if not pid or os.name != "posix":
        return None
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except OSError:
        return None
    return True


def clear(project_path: str | Path, job_id: str) -> None:
    target = progress_file(project_path, job_id)
    for member in (target, target.with_suffix(".ffmpeg")):
        with suppress(OSError):
            member.unlink(missing_ok=True)
