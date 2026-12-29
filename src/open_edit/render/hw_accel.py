"""Hardware acceleration capability detection and persistent probe cache.

Render jobs in Orca Editor execute in fresh subprocesses (CLI workers, export
workers, MCP render jobs). Probing NVENC, CUDA decode, and GPU filters on every
subprocess wastes 1.5-4.0 seconds before encoding even begins.

This module probes capabilities once per binary (keyed by path, size, mtime)
and persists the result in a small JSON cache under %LOCALAPPDATA%/OrcaEditor.
It also discovers a full-featured GPU FFmpeg (with scale_cuda / overlay_cuda)
when available alongside the bundled Shotcut FFmpeg, while always keeping the
bundled binary as an automatic fallback.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_CACHE_VERSION = 3
_MEM_CACHE: dict[str, dict[str, Any]] | None = None
_BEST_FFMPEG_MEM: dict[str, tuple[str, dict[str, Any]]] = {}


def _cache_disabled() -> bool:
    return os.environ.get("OPEN_EDIT_NO_HW_CACHE", "").strip().lower() in {"1", "true", "yes"}


def _cache_file() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "OrcaEditor" / "hw_caps_v3.json"
    return Path(tempfile.gettempdir()) / "orca-editor-hw-caps-v3.json"


def _binary_sig(path: str | Path) -> str | None:
    try:
        p = Path(path).resolve()
        st = p.stat()
        return f"{p}|{st.st_size}|{st.st_mtime_ns}"
    except OSError:
        return None


def _load_cache() -> dict[str, dict[str, Any]]:
    global _MEM_CACHE
    if _cache_disabled():
        return {}
    if _MEM_CACHE is not None:
        return _MEM_CACHE
    try:
        raw = json.loads(_cache_file().read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("version") == _CACHE_VERSION and isinstance(raw.get("entries"), dict):
            _MEM_CACHE = raw["entries"]
            return _MEM_CACHE
    except (OSError, ValueError, TypeError):
        pass
    _MEM_CACHE = {}
    return _MEM_CACHE


def _save_cache(entries: dict[str, dict[str, Any]]) -> None:
    if _cache_disabled():
        return
    path = _cache_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".hwcaps-", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": _CACHE_VERSION, "entries": entries}, handle, sort_keys=True)
            os.replace(tmp, path)
        finally:
            with contextlib.suppress(OSError):
                Path(tmp).unlink(missing_ok=True)
    except OSError:
        pass


def get_cached_probe(binary_path: str, key: str) -> Any:
    """Read a cached probe value for ``binary_path``, or None if uncached."""
    sig = _binary_sig(binary_path)
    if not sig:
        return None
    entry = _load_cache().get(sig)
    if not isinstance(entry, dict):
        return None
    return entry.get(key)


def set_cached_probe(binary_path: str, key: str, value: Any) -> None:
    """Store a probe value for ``binary_path`` in memory and on disk."""
    sig = _binary_sig(binary_path)
    if not sig:
        return
    entries = _load_cache()
    entry = entries.setdefault(sig, {})
    if entry.get(key) == value:
        return
    entry[key] = value
    _save_cache(entries)


def _run_hidden(cmd: list[str], *, timeout: float = 10.0) -> subprocess.CompletedProcess:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(cmd, **kwargs)


def inspect_ffmpeg_caps(ffmpeg_path: str) -> dict[str, Any]:
    """Return probed GPU & filter capabilities for ``ffmpeg_path`` (cached)."""
    cached = get_cached_probe(ffmpeg_path, "caps")
    if isinstance(cached, dict):
        return cached

    caps: dict[str, Any] = {
        "path": str(Path(ffmpeg_path).resolve()),
        "cuda_hwaccel": False,
        "cuda_decode": False,
        "scale_cuda": False,
        "overlay_cuda": False,
        "colorspace_cuda": False,
        "nvenc_h264": False,
        "nvenc_hevc": False,
        "nvenc_av1": False,
        "xfade": False,
        "lutyuv": False,
        "eq": False,
        "libplacebo": False,
    }
    try:
        hw = _run_hidden([ffmpeg_path, "-hide_banner", "-hwaccels"], timeout=8.0)
        if hw.returncode == 0 and "cuda" in hw.stdout.lower().split():
            caps["cuda_hwaccel"] = True

        flt = _run_hidden([ffmpeg_path, "-hide_banner", "-filters"], timeout=8.0)
        if flt.returncode == 0:
            names = set()
            for line in flt.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 2:
                    names.add(parts[1])
            caps["scale_cuda"] = "scale_cuda" in names
            caps["overlay_cuda"] = "overlay_cuda" in names
            caps["colorspace_cuda"] = "colorspace_cuda" in names
            caps["xfade"] = "xfade" in names
            caps["lutyuv"] = "lutyuv" in names
            caps["eq"] = "eq" in names
            caps["libplacebo"] = "libplacebo" in names

        enc = _run_hidden([ffmpeg_path, "-hide_banner", "-encoders"], timeout=8.0)
        if enc.returncode == 0:
            enc_text = enc.stdout
            for key, codec in (
                ("nvenc_h264", "h264_nvenc"),
                ("nvenc_hevc", "hevc_nvenc"),
                ("nvenc_av1", "av1_nvenc"),
            ):
                if codec in enc_text:
                    # Verify real GPU availability on h264_nvenc once.
                    if codec == "h264_nvenc":
                        probe = _run_hidden(
                            [
                                ffmpeg_path, "-hide_banner", "-loglevel", "error",
                                "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.04",
                                "-frames:v", "1", "-c:v", "h264_nvenc", "-preset", "p4",
                                "-f", "null", "-",
                            ],
                            timeout=12.0,
                        )
                        caps[key] = probe.returncode == 0
                    else:
                        caps[key] = caps["nvenc_h264"]

        # Verify actual NVDEC decode + optional scale_cuda once.
        if caps["cuda_hwaccel"] and caps["nvenc_h264"]:
            with tempfile.TemporaryDirectory(prefix="orca-cap-") as td:
                clip = Path(td) / "probe.mp4"
                gen = _run_hidden(
                    [
                        ffmpeg_path, "-nostdin", "-v", "error", "-y",
                        "-f", "lavfi", "-i", "color=black:s=256x256:r=30:d=0.1",
                        "-frames:v", "2", "-an", "-c:v", "h264_nvenc", "-preset", "p1",
                        str(clip),
                    ],
                    timeout=10.0,
                )
                if gen.returncode == 0 and clip.is_file():
                    dec = _run_hidden(
                        [
                            ffmpeg_path, "-nostdin", "-v", "error",
                            "-hwaccel", "cuda", "-i", str(clip),
                            "-frames:v", "1", "-f", "null", "-",
                        ],
                        timeout=10.0,
                    )
                    caps["cuda_decode"] = dec.returncode == 0
                    if caps["cuda_decode"] and caps["scale_cuda"]:
                        sc = _run_hidden(
                            [
                                ffmpeg_path, "-nostdin", "-v", "error",
                                "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
                                "-i", str(clip), "-vf", "scale_cuda=256:256",
                                "-frames:v", "1", "-c:v", "h264_nvenc", "-preset", "p1",
                                "-f", "null", "-",
                            ],
                            timeout=10.0,
                        )
                        caps["scale_cuda"] = sc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        pass

    set_cached_probe(ffmpeg_path, "caps", caps)
    return caps


def _candidate_ffmpegs() -> list[str]:
    seen: set[str] = set()
    candidates: list[str] = []

    def add(p: str | Path | None) -> None:
        if not p:
            return
        try:
            resolved = str(Path(p).resolve())
        except OSError:
            return
        key = resolved.lower() if os.name == "nt" else resolved
        if key not in seen and Path(resolved).is_file():
            seen.add(key)
            candidates.append(resolved)

    add(shutil.which("ffmpeg"))
    if os.environ.get("ORCA_SYSTEM_FFMPEG", "1").strip().lower() not in {"0", "false", "no"}:
        # Inspect all PATH entries for a fuller FFmpeg build (e.g. gyan.dev full
        # build with scale_cuda + overlay_cuda) beyond the bundled Shotcut copy.
        for folder in os.environ.get("PATH", "").split(os.pathsep):
            if not folder:
                continue
            exe = Path(folder) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            add(exe)
        if os.name == "nt":
            local_app = os.environ.get("LOCALAPPDATA")
            if local_app:
                add(Path(local_app) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe")
            for extra in (
                Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
                Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
                Path(r"C:\Tools\ffmpeg\bin\ffmpeg.exe"),
            ):
                add(extra)
    return candidates


def resolve_gpu_ffmpeg() -> tuple[str | None, dict[str, Any]]:
    """Return ``(ffmpeg_path, caps)`` preferring CUDA filter support when present.

    Always falls back cleanly to the default PATH ``ffmpeg`` (bundled Shotcut).
    """
    env_key = os.environ.get("ORCA_SYSTEM_FFMPEG", "1") + "|" + os.environ.get("PATH", "")
    if env_key in _BEST_FFMPEG_MEM:
        return _BEST_FFMPEG_MEM[env_key]

    candidates = _candidate_ffmpegs()
    if not candidates:
        return None, {}

    best_path = candidates[0]
    best_caps = inspect_ffmpeg_caps(best_path)

    def _score(c: dict[str, Any]) -> int:
        return (
            (100 if c.get("cuda_decode") else 0)
            + (50 if c.get("nvenc_h264") else 0)
            + (40 if c.get("scale_cuda") else 0)
            + (40 if c.get("overlay_cuda") else 0)
            + (10 if c.get("xfade") else 0)
            + (10 if c.get("lutyuv") else 0)
        )

    best_score = _score(best_caps)
    for cand in candidates[1:]:
        caps = inspect_ffmpeg_caps(cand)
        sc = _score(caps)
        if sc > best_score:
            best_path, best_caps, best_score = cand, caps, sc

    _BEST_FFMPEG_MEM[env_key] = (best_path, best_caps)
    return best_path, best_caps


def clear_memory_cache() -> None:
    """Clear in-process caches (primarily for unit tests)."""
    global _MEM_CACHE
    _MEM_CACHE = None
    _BEST_FFMPEG_MEM.clear()
