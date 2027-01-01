"""Long work in its own process, so it finishes even if the connection closes.

A job is one small file in ``.open_edit/jobs``. Any process can start one, ask
how far it is, wait a while, or stop it. Nothing has to stay connected.
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from open_edit.kernel import progress, small_files

DONE = frozenset({"succeeded", "failed", "cancelled"})
INTERRUPTED = "The work was interrupted, for example by a restart of the computer. Run it again; finished parts are kept."


def _folder(project_path: Path) -> Path:
    return Path(project_path) / ".open_edit" / "jobs"


def _file(project_path: Path, job_id: str) -> Path:
    if not job_id.replace("-", "").isalnum():
        raise ValueError(f"not a job id: {job_id!r}")
    return _folder(project_path) / f"{job_id}.json"


def write(project_path: Path, job_id: str, /, **changes: Any) -> dict[str, Any]:
    path = _file(project_path, job_id)
    data: dict[str, Any] = {"job_id": job_id}
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(small_files.read_text(path))
    if data.get("status") in DONE and changes.get("status") != data["status"]:
        return data  # a finished job never changes its result
    data.update(changes, updated=time.time())
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(f".{os.getpid()}.tmp")
    pending.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
    small_files.replace(pending, path)
    return data


def start(project_path: Path, kind: str, args: dict[str, Any]) -> str:
    """Start a job and return at once. ``kind`` is ``make`` or ``render``."""
    project_path = Path(project_path).resolve()
    job_id = f"{kind}-{uuid.uuid4().hex[:12]}"
    write(project_path, job_id, kind=kind, args=args, status="queued", created=time.time())
    options: dict[str, Any] = {}
    if os.name == "posix":
        options["start_new_session"] = True
    else:
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    with (_folder(project_path) / f"{job_id}.log").open("wb") as log:
        process = subprocess.Popen(
            [sys.executable, "-I", "-m", "open_edit.kernel.job_worker", str(project_path), job_id],
            cwd=project_path, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True,
            env={**os.environ, progress.ENV: str(progress.progress_file(project_path, job_id))}, **options)
    _CHILDREN[job_id] = process
    # The final status is written before the process exits. A client that
    # sees it has no reason to poll again, and a disconnected client may
    # never poll at all. Reap independently without holding up host exit.
    def collect() -> None:
        process.wait()
        _CHILDREN.pop(job_id, None)

    threading.Thread(target=collect, name=f"orca-{job_id}", daemon=True).start()
    return job_id


_CHILDREN: dict[str, subprocess.Popen] = {}  # so finished children are collected, not left as zombies


def _windows_start(pid: int) -> float | None:
    """When the running program ``pid`` started, or None if there is no such program."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4]
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        code, times = wintypes.DWORD(), [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return None
        if not kernel.GetProcessTimes(handle, *map(ctypes.byref, times)):
            return None
        return ((times[0].dwHighDateTime << 32) + times[0].dwLowDateTime) / 1e7 - 11644473600
    finally:
        kernel.CloseHandle(handle)


def _alive(job_id: str, pid: int | None, created: float) -> bool:
    child = _CHILDREN.get(job_id)
    if child is not None:
        if child.poll() is None:
            return True
        _CHILDREN.pop(job_id, None)
        return False
    if not pid:
        return time.time() - created < 30  # just started by another process
    if os.name != "posix":
        started = _windows_start(pid)
        # After a restart, another program can have the same number. The worker starts right after its job.
        return started is not None and created - 5 < started < created + 120
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    with contextlib.suppress(OSError, IndexError):
        if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
            return False  # finished, but not collected by its parent yet
        words = Path(f"/proc/{pid}/cmdline").read_bytes()  # empty for a moment while it starts
        return not words or job_id.encode() in words  # after a restart, another program can have the same number
    return True


def read(project_path: Path, job_id: str) -> dict[str, Any] | None:
    """The job as it is now, including its progress."""
    try:
        data = json.loads(small_files.read_text(_file(project_path, job_id)))
    except (OSError, ValueError):
        return None
    if data["status"] not in DONE and not _alive(job_id, data.get("pid"), data["created"]):
        time.sleep(0.05)
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(small_files.read_text(_file(project_path, job_id)))
        if data["status"] not in DONE:
            tail = ""
            with contextlib.suppress(OSError):
                tail = (_folder(project_path) / f"{job_id}.log").read_text(encoding="utf-8", errors="replace")[-600:].strip()
            data = write(project_path, job_id, status="failed", error=INTERRUPTED
                         + (f" Last output: {tail}" if tail else ""))
    if data["status"] not in DONE:
        now = progress.read(project_path, job_id)
        inner = data.get("render_job_id")
        if inner:
            now = progress.read(project_path, inner) or now
        if now:
            data["progress"] = {k: v for k, v in now.items() if not k.startswith("_")}
    return data


def wait(project_path: Path, job_id: str, seconds: float) -> dict[str, Any] | None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        data = read(project_path, job_id)
        if data is None or data["status"] in DONE or time.monotonic() >= deadline:
            return data
        time.sleep(0.1)


def cancel(project_path: Path, job_id: str) -> dict[str, Any] | None:
    data = read(project_path, job_id)
    if data is None or data["status"] in DONE:
        return data
    child = _CHILDREN.get(job_id)
    pid = data.get("pid") or (child.pid if child else None)
    data = write(project_path, job_id, status="cancelled", error="cancelled by user")
    if pid and data["status"] == "cancelled":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            if os.name == "posix":
                os.killpg(pid, signal.SIGTERM)
                deadline = time.monotonic() + 8
                while _alive(job_id, pid, 0) and time.monotonic() < deadline:
                    time.sleep(0.05)
                if _alive(job_id, pid, 0):
                    os.killpg(pid, signal.SIGKILL)
            else:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    return data


def recent(project_path: Path, limit: int = 5) -> list[dict[str, Any]]:
    """Newest first. Older records than the last 50 are removed."""
    files = sorted(_folder(project_path).glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if _folder(project_path).is_dir() else []
    for old in files[50:]:
        with contextlib.suppress(OSError):
            if json.loads(old.read_text(encoding="utf-8")).get("status") in DONE:
                old.unlink()
                old.with_suffix(".log").unlink(missing_ok=True)
    found = [read(project_path, p.stem) for p in files[:limit]]
    return [j for j in found if j]
