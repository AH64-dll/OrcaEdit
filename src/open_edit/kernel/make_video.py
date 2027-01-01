"""One description in, one finished video out.

    {"picture": "scene.html", "voice": ["voice/01.wav"], "music": {"file": "bed.mp3", "gain_db": -18},
     "sounds": [["click-1", 2.5, -6]], "sound_dir": "sfx", "output": "lesson.mp4"}

Steps: draw the animated scenes that changed, make the timeline match, export,
check the result, and put the file where the caller asked.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Awaitable, Callable
from fractions import Fraction
from pathlib import Path
from typing import Any

from open_edit.kernel import progress, small_files
from open_edit.kernel.timeline_sync import (
    SpecError,
    load_spec,
    resolve_items,
    sync_timeline,
)

HTML = (".html", ".htm")
VIDEO_TYPES = (".mp4", ".mov", ".mkv")


def publish(made: Path, target: Path, *, project: Path | None = None) -> Path:
    """Put a finished file at ``target`` in one step, so it is never half written."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".orca-", suffix=".part", dir=target.parent)
    os.close(fd)
    pending = Path(name)
    try:
        # The internal renderer produces MP4. MOV and Matroska need their own
        # muxer even when both streams can be copied without re-encoding.
        muxer = {".mov": "mov", ".mkv": "matroska"}.get(target.suffix.lower())
        if muxer:
            command = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(made),
                       "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-f", muxer, str(pending)]
            done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=1800, check=False)
            if done.returncode:
                raise ValueError(f"Could not write {target.name}: {done.stderr.decode(errors='replace')[-500:]}")
        else:
            shutil.copyfile(made, pending)
        # A user can link another source while a long export is running.
        if project is not None and (problem := output_problem(target, project)):
            raise ValueError(problem)
        small_files.replace(pending, target)
    except PermissionError as exc:
        raise PermissionError(f"Could not replace {target.name}. If it is open in another program, such as a video player, "
                              "close it and run this again; finished parts are kept.") from exc
    finally:
        pending.unlink(missing_ok=True)
    return target


def output_problem(target: Path, project: Path) -> str:
    if target.suffix.lower() not in VIDEO_TYPES:
        return f"output must end in {', '.join(VIDEO_TYPES)}"
    if target.is_dir():
        return f"output is a folder: {target}"
    destination = target.resolve()
    if (project / ".open_edit").resolve() in destination.parents:
        return "output cannot be inside .open_edit"
    from open_edit.storage.assets import list_assets_from_disk

    for asset in list_assets_from_disk(project):
        for source in (asset.original_path, asset.stored_path):
            if source and Path(source).is_absolute() and destination == Path(source).resolve():
                return "output is a project source file; choose a different name"
    return ""


def _size(value: Any) -> tuple[int, int] | None:
    if isinstance(value, str) and "x" in value:
        value = [int(v) if v.isdigit() else 0 for v in value.lower().split("x")]
    if (isinstance(value, (list, tuple)) and len(value) == 2 and all(type(v) is int and 16 <= v <= 7680 and v % 2 == 0 for v in value)):
        return int(value[0]), int(value[1])
    return None


def prepare(project: Path, spec: dict[str, Any] | None, spec_path: str | None, output: str | None = None,
            *, draft: bool = False) -> dict[str, Any]:
    """Read and check the whole description before any slow work. Raises :class:`SpecError` with every problem."""
    loaded, base = load_spec(spec, spec_path, project)
    items, problems = resolve_items(loaded, base)
    if not items["picture"] and not problems:
        problems.append({"where": "picture", "error": "missing; give a video file, a still picture or an animated .html scene"})
    size = _size(loaded["size"]) if loaded.get("size") is not None else None
    if loaded.get("size") is not None and size is None:
        problems.append({"where": "size", "error": 'must be two even numbers, for example [1920, 1080] or "1080x1920"'})
    fps = loaded.get("fps")
    if fps is not None and (isinstance(fps, bool) or not isinstance(fps, (int, float)) or not 1 <= fps <= 120):
        problems.append({"where": "fps", "error": "must be a number from 1 to 120"})
        fps = None
    chosen, target = output or loaded.get("output"), None
    if chosen:
        target = Path(str(chosen)).expanduser()
        target = target if target.is_absolute() else (project if output else base) / target
        if draft and target.name:
            target = target.with_name(f"{target.stem}-draft{target.suffix}")
        problem = output_problem(target, project)
        if not problem and any(i["path"] == target.resolve() for rows in items.values() for i in rows):
            problem = "output is also one of the source files"
        if problem:
            problems.append({"where": "output", "error": problem})
    if problems:
        raise SpecError(problems)
    return {"spec": loaded, "base": base, "items": items, "size": size, "output": target,
            "fps": Fraction(fps).limit_denominator(1001) if fps else None}


def _picture_shape(project: Path, items: list[dict[str, Any]]) -> tuple[tuple[int, int] | None, Fraction | None]:
    """Size and speed of the first film, so vertical films stay vertical."""
    from open_edit.render.direct_video import _probe_video_stream

    for item in items:
        if item["path"].suffix.lower() in HTML:
            return None, None
        info = _probe_video_stream(str(item["path"]))
        if info and not info["is_still"]:
            return _size([info["width"], info["height"]]), info["fps"] if 1 <= info["fps"] <= 120 else None
    return None, None


def compile_scenes(project: Path, plan: dict[str, Any], *, scale: float = 1.0, crf: int = 16) -> tuple[dict[str, Any], dict[str, Any]]:
    """Replace each animated page by its clips and its own sound cues."""
    from open_edit.render.scene_build import build_scene

    spec, items = plan["spec"], plan["items"]
    pages = [i for i in items["picture"] if i["path"].suffix.lower() in HTML]
    size, fps = plan["size"], plan["fps"]
    if not pages:
        found_size, found_fps = _picture_shape(project, items["picture"])
        size, fps = size or found_size or (1920, 1080), fps or found_fps or Fraction(30)
    size, fps = size or (1920, 1080), fps or Fraction(30)
    report: dict[str, Any] = {"size": list(size), "fps": float(fps), "scenes": [], "drawn_frames": 0, "total_frames": 0, "notes": []}
    if not pages:
        return spec, report
    picture: list[dict[str, Any]] = []
    cues: list[dict[str, Any]] = []
    cursor = 0.0
    for item in items["picture"]:
        at = cursor if item["at"] is None else item["at"]
        if item not in pages:
            entry = {k: item[k] for k in ("in", "out", "label") if item[k]} | {"file": str(item["path"]), "at": at}
            entry.update({k: item[k] for k in item["audio_keys"]})
            picture.append(entry)
            if item["out"] is None:
                from open_edit.render.direct_video import _probe_video_stream

                info = _probe_video_stream(str(item["path"])) or {}
                cursor = at + (info["nb_frames"] / float(info["fps"]) if info.get("nb_frames") and info.get("fps") else 0) - item["in"]
            else:
                cursor = at + item["out"] - item["in"]
            continue
        if item["in"] or item["out"] is not None:
            raise SpecError([{"where": item["where"], "error": "in and out are for films; change the length inside the page"}])
        def cues_exist(info: dict[str, Any], page: str = item["path"].name) -> None:
            _found, wrong = resolve_items({"sounds": [{"file": c["file"]} for c in info["cues"]], "sound_dir": spec.get("sound_dir")}, plan["base"])
            if wrong:
                raise SpecError([{"where": w["where"].replace("sounds", f"{page} CUES"), "error": w["error"]
                                  + ("" if spec.get("sound_dir") else ". Set sound_dir to the folder with the sound files")} for w in wrong[:20]])

        made = build_scene(project, item["path"], fps=fps, size=size, scale=scale, crf=crf, on_open=cues_exist)
        report["drawn_frames"] += made["drawn_frames"]
        report["total_frames"] += made["frames"]
        report["notes"] += made["notes"]
        for clip in made["clips"]:
            picture.append({"file": clip["path"], "at": round(at + clip["at"], 6), "label": clip["name"]})
            report["scenes"].append([round(at + clip["at"], 3), clip["name"]])
        cues += [{"file": c["file"], "at": round(at + c["at"], 6), "gain_db": c["gain_db"], "where": f"{item['path'].name} CUES[{n}]"}
                 for n, c in enumerate(made["cues"])]
        cursor = at + made["duration_sec"]
    spec = {**spec, "picture": picture}
    if cues:
        given = spec.get("sounds") or []
        given = given if isinstance(given, list) and not (given and isinstance(given[0], str) and len(given) > 1 and isinstance(given[1], (int, float))) else [given]
        spec["sounds"] = [*given, *({k: v for k, v in c.items() if k != "where"} for c in cues)]
        report["cues"] = len(cues)
    return spec, report


async def build(project: Path, args: dict[str, Any], export: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
    """The whole job. ``args``: spec or spec_path, output, render, draft."""
    started = time.monotonic()
    draft = bool(args.get("draft"))
    plan = prepare(project, args.get("spec"), args.get("spec_path"), args.get("output"), draft=draft)
    home, scale = project, 1.0
    if draft:
        # A draft is a small, separate video. The real timeline is not touched.
        home, scale = project / ".open_edit" / "draft", 0.5
        if not (home / ".open_edit" / "edit_graph.db").is_file():
            from open_edit.kernel.edit_graph_service import initialise_project

            home.mkdir(parents=True, exist_ok=True)
            initialise_project(home)
        if any(item["path"].suffix.lower() in HTML for item in plan["items"]["picture"]):
            size, fps = (1920, 1080), Fraction(30)
        else:
            size, fps = _picture_shape(project, plan["items"]["picture"])
        plan["size"] = plan["size"] or size or (1920, 1080)
        plan["fps"] = max(Fraction(1), (plan["fps"] or fps or Fraction(30)) / 2)
    timings: dict[str, float] = {}
    # Draw odd half-dimensions at full resolution and let the final scaler
    # round to an even pixel count for the encoder.
    draw_scale = 1.0 if draft and any(v % 4 or v < 32 for v in plan["size"]) else scale
    spec, scenes = await asyncio.to_thread(compile_scenes, home, plan, scale=draw_scale, crf=23 if draft else 16)
    timings["draw_scenes"] = round(time.monotonic() - started, 1)
    step = time.monotonic()
    progress.report("building the timeline")
    spec = {**spec, "base_dir": str(plan["base"])}
    synced = await asyncio.to_thread(sync_timeline, home, spec)
    timings["timeline"] = round(time.monotonic() - step, 1)
    out: dict[str, Any] = {"revision": synced["revision"], "duration_sec": synced["duration_sec"],
                           "timeline": {k: synced[k] for k in ("added", "removed", "replaced", "renamed", "audio_updated", "unchanged", "tracks")},
                           "size": scenes["size"], "fps": scenes["fps"], "warnings": synced["warnings"] + scenes["notes"]}
    if scenes["total_frames"]:
        out["scenes"] = {"count": len(scenes["scenes"]), "drawn_frames": scenes["drawn_frames"],
                         "reused_frames": scenes["total_frames"] - scenes["drawn_frames"], "starts": scenes["scenes"][:60]}
    if args.get("render", True):
        step = time.monotonic()
        width, height = (max(16, 2 * round(v * scale / 2)) for v in scenes["size"])
        out["size"] = [width, height]
        fps = Fraction(scenes["fps"]).limit_denominator(1001)
        out["fps"] = float(fps)
        params = {"scale": f"{width}x{height}", "frame_rate_num": fps.numerator, "frame_rate_den": fps.denominator}
        options = {"mode": "final", "params": params, "expected_revision": synced["revision"],
                   "output_path": str(plan["output"]) if plan["output"] else None}
        if home is project:
            done = await export(options)
        else:
            from open_edit.kernel.job_worker import run_render

            home_job = f"draft-{os.getpid()}"
            try:
                done = await run_render(home, home_job, options, output_project=project)
            finally:
                with contextlib.suppress(OSError):
                    (home / ".open_edit" / "jobs" / f"{home_job}.json").unlink()
        timings["export"] = round(time.monotonic() - step, 1)
        result = done["result"]
        final = plan["output"] or Path(result["output_path"])
        copied = (result.get("diagnostics") or {}).get("picture_copy") or {}
        report = result.get("qc_report") or {}
        out.update(output=str(final), size_mb=round(final.stat().st_size / 1e6, 1), render_job_id=done["job_id"],
                   check={"passed": report.get("passed"), "problems": report.get("problems", []), "notes": report.get("notes", []),
                          "sound": report.get("sound")},
                   picture=("copied without re-encoding" if copied.get("used") else f"re-encoded: {copied.get('reason') or 'cached result'}"))
        if result.get("cache_hit"):
            out["picture"] = "nothing changed since the last export, so it was reused"
        if draft:
            out["draft"] = "half size and half frame rate, for checking movement and timing only"
    timings["total"] = round(time.monotonic() - started, 1)
    out["took_sec"] = timings
    return out
