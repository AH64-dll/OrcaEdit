"""Prepare a high-resolution GPU live stream (with MLT fallback) for Rune's monitor.

Supports single-track and multi-track timelines, video effects (brightness,
contrast, saturation, color_grade, curves, colorbalance), visual transitions,
studio graphics, Remotion overlays, and captions at up to 1080p NV12 directly
via GPU-accelerated FFmpeg, while keeping MLT XML for audio playback and as an
automatic fallback for MLT-only effects.
"""
from __future__ import annotations

import hashlib
import math
import os
from fractions import Fraction
from pathlib import Path
import shutil

from PIL import Image

from open_edit.render.direct_video import (
    _build_overlay_graph,
    _plan_direct_segments,
)
from open_edit.render.emitter import EmitterConfig, emit_timeline
from open_edit.render.hw_accel import resolve_gpu_ffmpeg
from open_edit.render.profiles import RenderProfile
from open_edit.render.timeline_plan import build_render_plan
from open_edit.storage.assets import AssetStore


def _build_ffmpeg_live_plan(plan, profile: RenderProfile) -> dict | None:
    """Build a GPU-accelerated FFmpeg live video streaming descriptor (NV12)."""
    if os.environ.get("ORCA_LIVE_FFMPEG", "1").strip().lower() in {"0", "false", "no"}:
        return None
    planned = _plan_direct_segments(plan.melt_timeline, plan.asset_paths, profile)
    if not planned:
        return None
    segments, track_filters, fps, total_frames, _clip_count = planned
    ffmpeg_bin, caps = resolve_gpu_ffmpeg()
    if not ffmpeg_bin:
        return None

    w, h = profile.width, profile.height
    fps_str = f"{fps.numerator}/{fps.denominator}" if fps.denominator != 1 else str(fps.numerator)
    use_nvdec = bool(caps.get("cuda_decode"))
    has_any_vfx = bool(track_filters) or any(s["kind"] == "clip" and s["filters"] for s in segments)
    overlays = list(plan.overlay_clips or [])

    # Single-clip seekable mode: insert -ss before -i for instant <150ms seek!
    single_seekable = (
        len(segments) == 1
        and segments[0]["kind"] == "clip"
        and not segments[0]["info"]["is_still"]
        and all(o.still and o.label.startswith("caption:") for o in overlays)
    )

    can_cuda_scale = (
        use_nvdec
        and bool(caps.get("scale_cuda"))
        and not has_any_vfx
        and all(
            s["kind"] == "clip"
            and s["info"]["cuda_ok"]
            and s["exact_fps"]
            and s["info"]["sar"] == "1:1"
            and s["info"]["width"] * h == s["info"]["height"] * w
            for s in segments
        )
        and len(segments) == 1
    )
    can_cuda_overlay = can_cuda_scale and (not overlays or bool(caps.get("overlay_cuda")))

    args_before: list[str] = ["-nostdin", "-loglevel", "error"]
    args_after: list[str] = []
    filters: list[str] = []
    input_idx = 0
    part_labels: list[str] = []

    for i, seg in enumerate(segments):
        if seg["kind"] == "gap":
            dur = seg["frames"] / float(fps)
            filters.append(
                f"color=c=black:s={w}x{h}:r={fps_str}:d={dur:.9f},"
                f"trim=end_frame={seg['frames']},setpts=PTS-STARTPTS,format=yuv420p[part{i}]"
            )
            part_labels.append(f"[part{i}]")
            continue

        info = seg["info"]
        seg_idx = input_idx
        input_idx += 1

        if single_seekable:
            # live.rs substitutes __ORCA_SEEK_SEC__ with (base_in_sec + start/fps)
            if use_nvdec and info["cuda_ok"]:
                args_before += ["-hwaccel", "cuda"]
                if can_cuda_scale:
                    args_before += ["-hwaccel_output_format", "cuda"]
            else:
                args_before += ["-threads", "0"]
            args_after += ["-i", seg["path"]]
        else:
            if info["is_still"]:
                args_after += [
                    "-loop", "1", "-framerate", fps_str,
                    "-t", f"{seg['frames'] / float(fps):.9f}", "-i", seg["path"],
                ]
            else:
                if use_nvdec and info["cuda_ok"]:
                    args_after += ["-hwaccel", "cuda"]
                else:
                    args_after += ["-threads", "0"]
                if seg["in_sec"] > 0:
                    seek_t = (
                        float(seg["src_first_frame"] / fps)
                        if seg["exact_fps"] and seg["src_first_frame"] is not None
                        else seg["in_sec"]
                    )
                    args_after += ["-ss", f"{seek_t:.9f}"]
                args_after += ["-i", seg["path"]]

        chain: list[str] = []
        if can_cuda_scale:
            if overlays and can_cuda_overlay:
                chain.append(f"scale_cuda={w}:{h}:format=yuv420p")
            else:
                chain.append(f"scale_cuda={w}:{h}:format=nv12")
            if not single_seekable:
                chain.append(f"trim=end_frame={seg['frames']},setpts=PTS-STARTPTS")
            if not (overlays and can_cuda_overlay):
                chain.append("hwdownload,format=nv12")
            filters.append(f"[{seg_idx}:v:0]{','.join(chain)}[part{i}]")
        else:
            if not seg["exact_fps"]:
                chain.append(f"fps={fps_str}")
            if not single_seekable:
                chain.append(f"trim=end_frame={seg['frames']},setpts=PTS-STARTPTS")
            else:
                chain.append("setpts=PTS-STARTPTS")
            same_size = (info["width"], info["height"]) == (w, h) and info["sar"] == "1:1"
            if not same_size:
                if info["width"] * h == info["height"] * w and info["sar"] == "1:1":
                    chain.append(f"scale={w}:{h}:flags=bilinear,setsar=1")
                else:
                    chain.append(
                        f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bilinear,"
                        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1"
                    )
            else:
                chain.append("setsar=1")
            if seg["filters"] or info["pix_fmt"] not in ("yuv420p", "nv12") or info["is_still"]:
                chain.append("format=yuv420p")
            chain.extend(seg["filters"])
            filters.append(f"[{seg_idx}:v:0]{','.join(chain)}[part{i}]")
        part_labels.append(f"[part{i}]")

    if len(part_labels) == 1 and (can_cuda_scale or single_seekable):
        base_label = part_labels[0]
        if track_filters:
            filters.append(f"{base_label}format=yuv420p,{','.join(track_filters)}[basecut]")
            base_label = "[basecut]"
            can_cuda_overlay = False
    else:
        prefix = "".join(part_labels)
        concat_op = f"concat=n={len(part_labels)}:v=1:a=0," if len(part_labels) > 1 else ""
        post = [f"settb=expr={fps.denominator}/{fps.numerator}", "setpts=N"]
        if track_filters:
            post.append("format=yuv420p")
            post.extend(track_filters)
        filters.append(f"{prefix}{concat_op}{','.join(post)}[basecut]")
        base_label = "[basecut]"
        can_cuda_overlay = False

    captions_baked = False
    if overlays:
        ov_built = _build_overlay_graph(
            overlays, fps, w, h,
            first_input=input_idx,
            base_label=base_label,
            cuda_pipeline=can_cuda_overlay,
        )
        if not ov_built:
            return None
        ov_inputs, ov_filters, stayed_cuda = ov_built
        args_after.extend(ov_inputs)
        if single_seekable:
            # Adjust enable='gte(n,F)*lt(n,E)' to account for input -ss offset!
            ov_filters = [
                f.replace("gte(n,", "gte(n+__ORCA_START_FRAME__,").replace("lt(n,", "lt(n+__ORCA_START_FRAME__,")
                for f in ov_filters
            ]
        filters.extend(ov_filters)
        last_label = "[vout]"
        if stayed_cuda:
            filters.append(f"{last_label}scale_cuda=format=nv12,hwdownload,format=nv12[liveout]")
            last_label = "[liveout]"
        captions_baked = True
    else:
        last_label = base_label

    if single_seekable:
        if last_label != "[liveout]":
            filters.append(f"{last_label}format=nv12[liveout]")
            last_label = "[liveout]"
        extra_tail = [
            "-map", last_label,
            "-an", "-r", fps_str,
            "-frames:v", "__ORCA_REMAINING_FRAMES__",
            "-f", "rawvideo", "-pix_fmt", "nv12", "pipe:1",
        ]
        return {
            "bin": ffmpeg_bin,
            "seek_mode": "input",
            "base_in_sec": float(segments[0]["in_sec"]),
            "args_before": args_before,
            "args_after": args_after + ["-filter_complex", ";".join(filters)] + extra_tail,
            "pix_fmt": "nv12",
            "captions_baked": captions_baked,
        }

    # Multi-segment / multi-track mode: trim at timeline frame boundary.
    filters.append(
        f"{last_label}trim=start_frame=__ORCA_START_FRAME__:end_frame={total_frames},"
        f"setpts=PTS-STARTPTS,format=nv12[liveout]"
    )
    return {
        "bin": ffmpeg_bin,
        "seek_mode": "trim",
        "base_in_sec": 0.0,
        "args_before": args_before,
        "args_after": args_after + [
            "-filter_complex", ";".join(filters),
            "-map", "[liveout]",
            "-an", "-r", fps_str,
            "-f", "rawvideo", "-pix_fmt", "nv12", "pipe:1",
        ],
        "pix_fmt": "nv12",
        "captions_baked": captions_baked,
    }


def prepare_monitor(root, timeline, assets, folder, settings):
    video = [t for t in timeline.tracks if t.kind == "video" and t.clips and not t.hidden]
    if not video or not timeline.duration_sec or timeline.object_tracks:
        return None
    clips = [c for t in timeline.tracks for c in t.clips]
    if any(c.document_id and not c.asset_hash for c in clips):
        return None
    if any(c.asset_hash and c.asset_hash not in assets for c in clips):
        return None
    # Prefer native source playback for a pristine, complete MP4.
    if (
        len(video) == 1
        and len(clips) == 1
        and not timeline.captions
        and not timeline.visual_transitions
        and not timeline.overlays
        and not timeline.remotion_compositions
        and not timeline.graphics_documents
    ):
        c = clips[0]
        a = assets[c.asset_hash]
        if (not c.effects and not video[0].effects and not c.muted and not video[0].muted
                and not c.hidden and not c.position_sec and not c.in_point_sec
                and c.out_point_sec == a.duration_sec and a.codec == "h264"
                and Path(a.original_path).suffix.lower() == ".mp4"):
            return None

    n, d = settings["fps_num"], settings["fps_den"]
    fps_val = n / max(d, 1)
    w, h = settings["width"], settings["height"]
    # High-resolution GPU live preview: up to 1080p for <=35fps, 720p for 60fps.
    default_edge = 1920 if fps_val <= 35.0 else 1280
    try:
        max_edge = max(320, min(3840, int(os.environ.get("ORCA_LIVE_MAX_EDGE", str(default_edge)))))
    except ValueError:
        max_edge = default_edge
    ratio = min(1.0, max_edge / max(w, h))
    w, h = (max(16, 2 * round(x * ratio / 2)) for x in (w, h))

    # Materialize studio graphics if present so they can stream live too.
    if timeline.graphics_documents:
        from open_edit.render.studio_graphics import materialize_graphics_documents
        timeline = materialize_graphics_documents(timeline, root)

    profile = RenderProfile(name="monitor", width=w, height=h, frame_rate_num=n, frame_rate_den=d)
    plan = build_render_plan(
        timeline, [], AssetStore(root / ".open_edit/assets"), "proxy",
        frame_profile=profile,
    )
    melt = shutil.which("melt")
    if not melt:
        return None

    # Try GPU-accelerated FFmpeg live streaming first (supports multitrack,
    # transitions, graphics, Remotion, effects, and high-res NV12 output!).
    ffmpeg_live = _build_ffmpeg_live_plan(plan, profile)

    # If FFmpeg live streaming isn't available, fall back to MLT live monitor
    # (restricted to single-track + captions and capped at 640px for CPU speed).
    if ffmpeg_live is None:
        if (
            len(video) != 1
            or timeline.overlays
            or timeline.graphics_documents
            or timeline.remotion_compositions
            or timeline.visual_transitions
            or any(not o.still or not o.label.startswith("caption:") for o in plan.overlay_clips)
        ):
            return None
        if max(w, h) > 640:
            ratio = min(1.0, 640 / max(settings["width"], settings["height"]))
            w, h = (max(16, 2 * round(x * ratio / 2)) for x in (settings["width"], settings["height"]))
            profile = RenderProfile(name="monitor", width=w, height=h, frame_rate_num=n, frame_rate_den=d)
            plan = build_render_plan(
                timeline, [], AssetStore(root / ".open_edit/assets"), "proxy",
                frame_profile=profile,
            )

    xml = emit_timeline(
        plan.melt_timeline, EmitterConfig(profile=profile.model_dump()),
        asset_paths=plan.asset_paths,
    )
    scene = folder / (hashlib.sha256(xml.encode()).hexdigest() + ".mlt")
    if not scene.exists():
        scene.write_text(xml, encoding="utf8")

    masks = []
    for overlay in plan.overlay_clips:
        if not (overlay.still and overlay.label.startswith("caption:")):
            continue
        with Image.open(overlay.media_path) as im:
            rgba = im.convert("RGBA")
            box = rgba.getchannel("A").getbbox()
            if not box:
                continue
            pixels = rgba.crop(box).tobytes("raw", "BGRA")
        path = folder / (hashlib.sha256(pixels).hexdigest() + ".bgra")
        if not path.exists():
            path.write_bytes(pixels)
        masks.append(dict(
            path=str(path), box=box,
            first=math.ceil(overlay.position_sec * n / d - 1e-8),
            end=math.ceil((overlay.position_sec + overlay.duration_sec) * n / d - 1e-8),
        ))

    result = dict(
        melt=melt,
        scene=str(scene),
        width=w,
        height=h,
        num=n,
        den=d,
        frames=round(timeline.duration_sec * n / d),
        captions=masks,
        audio=any(
            c.asset_hash in assets and (assets[c.asset_hash].has_audio or assets[c.asset_hash].type == "audio")
            for c in clips
        ),
    )
    if ffmpeg_live is not None:
        result["ffmpeg_live"] = ffmpeg_live
    return result
