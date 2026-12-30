"""Deliver an untouched picture without encoding it again.

When every visible picture clip is played as it is (no effects, captions or
resizing) the export only needs a new sound mix. The compressed picture is then
copied bit for bit: seconds instead of minutes, and no quality loss. Anything
uncertain returns ``None`` and the normal encoder runs.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

from open_edit.kernel import progress
from open_edit.render.melt_runner import PipeResult

_ERRORS = (OSError, ValueError, KeyError, IndexError, TypeError, ZeroDivisionError, subprocess.SubprocessError)
_SAME = ("codec_name", "profile", "level", "width", "height", "pix_fmt", "time_base", "extradata_hash",
         "color_range", "color_space", "color_transfer", "color_primaries")
# A copy keeps the source's size. Above this rate a delivery file should be re-encoded smaller.
MAX_BITS_PER_PIXEL = 0.6


def enabled() -> bool:
    return os.environ.get("ORCA_STREAM_COPY", "1").strip().lower() not in ("0", "false", "no", "off")


def _json(*args: str) -> dict[str, Any]:
    return json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", *args, "-of", "json"],
        stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60))


def _stream(path: str) -> dict[str, Any] | None:
    info = _json("-select_streams", "v:0", "-show_data_hash", "sha256", "-show_streams", "-show_format", path)
    video = (info.get("streams") or [None])[0]
    if video is None or "mp4" not in info.get("format", {}).get("format_name", ""):
        return None
    return {**video, "bit_rate": video.get("bit_rate") or info["format"].get("bit_rate") or 0}


def _why_not(segments, track_filters, fps, profile, streams) -> str:
    if track_filters or any(s["kind"] != "clip" for s in segments):
        return "the picture has gaps or a track effect"
    first = None
    for seg in segments:
        info, stream = seg["info"], streams[seg["path"]]
        if seg["filters"]:
            return "a picture clip has an effect"
        if stream is None or info["codec"] != "h264" or info["pix_fmt"] != "yuv420p" or info["sar"] != "1:1":
            return "the source is not a plain H.264 MP4"
        if stream.get("color_range", "tv") != "tv" or (stream.get("color_space") or "bt709") not in ("bt709", "unknown"):
            return ("the source uses BT.601 or full-range colours, so it is converted to the standard BT.709; "
                    "write BT.709 when making the source to get instant exports")
        if (info["width"], info["height"]) != (profile.width, profile.height) or not seg["exact_fps"]:
            return "the source size or frame rate differs from the export"
        if float(stream.get("start_time") or 0) != 0 or seg["src_first_frame"] != 0 or seg["frames"] != info["nb_frames"]:
            return "a picture clip is trimmed"
        if int(stream["bit_rate"]) > MAX_BITS_PER_PIXEL * profile.width * profile.height * float(fps):
            return "the source file is far larger than a delivery file should be"
        if first is not None and any(first.get(k) != stream.get(k) for k in _SAME):
            return "the picture files were made with different encoder settings"
        first = first or stream
    return ""


def run_stream_copy(plan, profile, cmds, deadline: float, diagnostics: dict[str, Any]):
    """Mix the sound and copy the picture. ``None`` means: use the normal encoder."""
    report = diagnostics["picture_copy"] = {"used": False}
    if not enabled():
        report["reason"] = "turned off"
        return None
    if plan.overlay_clips or plan.frame_overlays or cmds.frame_pipe_fds:
        report["reason"] = "captions or graphics are drawn over the picture"
        return None
    from open_edit.render.direct_video import _plan_direct_audio, _plan_direct_segments, audio_graph

    started = time.monotonic()
    listing = None
    try:
        planned = _plan_direct_segments(plan.melt_timeline, plan.asset_paths, profile, limit=2000)
        if not planned:
            report["reason"] = "the picture is layered or uses an effect"
            return None
        segments, track_filters, fps, frames, _clips = planned
        streams = {path: _stream(path) for path in {s["path"] for s in segments if s["kind"] == "clip"}}
        report["reason"] = _why_not(segments, track_filters, fps, profile, streams)
        if report["reason"]:
            return None
        output = Path(cmds.ffmpeg_cmd[-1])
        total = frames / float(fps)

        command = ["ffmpeg", "-nostdin", "-v", "error", "-y", *progress.ffmpeg_args("mixing sound", total)]
        if len(segments) == 1:
            command += ["-i", segments[0]["path"]]
        else:
            listing = output.with_suffix(".pieces.txt")
            rows = ["ffconcat version 1.0"]
            for seg in segments:
                safe = str(seg["path"]).replace("'", "'\\''")
                rows += [f"file '{safe}'", f"duration {seg['frames'] / float(fps):.9f}"]
            listing.write_text("\n".join(rows) + "\n", encoding="utf-8")
            command += ["-f", "concat", "-safe", "0", "-i", str(listing)]

        audio_start = time.monotonic()
        mix = cmds.melt_audio_cmd
        cached = not mix and cmds.audio_wav.is_file() and cmds.audio_wav.stat().st_size > 0
        sound = None if cached else _plan_direct_audio(plan.melt_timeline, plan.asset_paths, fps, frames)
        filters: list[str] = []
        label = None
        if sound is not None:
            inputs, filters, label, _next = audio_graph(sound, first_input=1)
            command += inputs
        else:
            if mix:  # sound effects only the timeline engine knows: let it write the mix first
                subprocess.run(mix, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=deadline)
            command += ["-i", str(cmds.audio_wav)]
            label = "1:a:0"
        if filters:
            script = ";".join(filters)
            command += ["-filter_complex", script]
        command += ["-map", "0:v:0", "-c:v", "copy"]
        tail = cmds.ffmpeg_cmd
        if label:
            command += ["-map", label, "-c:a", tail[tail.index("-c:a") + 1]]
            if "-b:a" in tail:
                command += ["-b:a", tail[tail.index("-b:a") + 1]]
        command += ["-map_metadata", "-1", "-map_chapters", "-1", "-movflags", "+faststart", str(output)]
        subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=deadline)

        made = _json("-show_streams", str(output))["streams"]
        video = next(s for s in made if s["codec_type"] == "video")
        if (int(video["nb_frames"]) != frames or Fraction(video["avg_frame_rate"]) != fps
                or abs(float(video["duration"]) - total) > 1 / float(fps)):
            report["reason"] = "the copied picture did not line up frame for frame"
            return None
        report.pop("reason")
        end = time.monotonic()
        report.update(used=True, pieces=len(segments), frames=frames, elapsed_sec=round(end - started, 3),
                      note="Picture copied unchanged; only the sound was mixed.")
        return PipeResult(0, 0, 0, "", elapsed_sec=end - started, audio_elapsed_sec=end - audio_start,
                          ffmpeg_elapsed_sec=0.0, frames_encoded=frames)
    except _ERRORS as exc:
        detail = getattr(exc, "stderr", b"") or b""
        text = detail.decode(errors="replace") if isinstance(detail, bytes) else str(detail)
        report["reason"] = f"{type(exc).__name__}: {(text or str(exc))[-300:]}"
        return None
    finally:
        if listing is not None:
            listing.unlink(missing_ok=True)
