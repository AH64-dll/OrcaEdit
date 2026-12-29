"""Prepare a high-resolution GPU live stream (with MLT fallback) for Rune's monitor.

Supports single-track and multi-track timelines, GPU WGSL color grading
(brightness, contrast, saturation, color_grade, colorbalance), GPU caption
compositing, visual transitions, studio graphics, Remotion overlays, and fast
direct FFmpeg PCM audio streaming — keeping MLT XML intact as an automatic
fallback for MLT-only effects.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import math
import os
from pathlib import Path
import shutil
from typing import Any

from PIL import Image

from open_edit.render.direct_video import (
    _build_overlay_graph,
    _plan_direct_audio,
    _plan_direct_segments,
    _video_effects,
)
from open_edit.render.emitter import EmitterConfig, emit_timeline
from open_edit.render.hw_accel import resolve_gpu_ffmpeg
from open_edit.render.profiles import RenderProfile
from open_edit.render.timeline_plan import build_render_plan
from open_edit.storage.assets import AssetStore

_GPU_SHADER_EFFECTS = frozenset({
    "brightness",
    "contrast",
    "saturation",
    "color_grade",
    "grade_colorbalance",
    "colorbalance",
})

_MAX_GPU_CAPTIONS = 4


def _default_grade() -> dict[str, float]:
    return {
        "brightness": 1.0,
        "contrast": 1.0,
        "gamma": 1.0,
        "saturation": 1.0,
        "rs": 0.0,
        "gs": 0.0,
        "bs": 0.0,
        "rm": 0.0,
        "gm": 0.0,
        "bm": 0.0,
        "rh": 0.0,
        "gh": 0.0,
        "bh": 0.0,
    }


def _grade_is_identity(g: dict[str, float]) -> bool:
    return (
        abs(g["brightness"] - 1.0) <= 1e-5
        and abs(g["contrast"] - 1.0) <= 1e-5
        and abs(g["gamma"] - 1.0) <= 1e-5
        and abs(g["saturation"] - 1.0) <= 1e-5
        and all(
            abs(g[k]) <= 1e-5
            for k in ("rs", "gs", "bs", "rm", "gm", "bm", "rh", "gh", "bh")
        )
    )


def _extract_gpu_grade(effects: list[Any]) -> dict[str, float] | None:
    """Convert supported non-keyframed color effects to GPU shader uniforms.

    Returns ``None`` if any effect requires CPU FFmpeg filters (e.g. curves)
    so exact filter ordering is preserved without partial splitting.
    """
    grade = _default_grade()
    # The shader has a fixed order and one set of uniforms. Preserve repeated
    # or reordered effects in the FFmpeg graph where clipping is significant.
    last = -1
    for eff in effects:
        etype = getattr(eff, "effect_type", "")
        if etype not in _GPU_SHADER_EFFECTS:
            return None
        group = 0 if etype=="brightness" else 2 if etype in ("colorbalance","grade_colorbalance") else 1
        if group <= last:
            return None
        last = group
        params = getattr(eff, "params", None) or {}
        if etype == "brightness":
            level = float(params.get("value", params.get("level", 1.0)))
            if not math.isfinite(level) or level < 0.0 or level > 4.0:
                return None
            grade["brightness"] *= level
        elif etype == "contrast":
            val = float(params.get("value", params.get("contrast", 1.0)))
            if not math.isfinite(val):
                return None
            grade["contrast"] *= val
        elif etype == "saturation":
            val = float(params.get("value", params.get("saturation", 1.0)))
            if not math.isfinite(val):
                return None
            grade["saturation"] *= val
        elif etype == "color_grade":
            c = float(params.get("contrast", 1.0))
            g = float(params.get("gamma", 1.0))
            s = float(params.get("saturation", 1.0))
            if not all(math.isfinite(v) for v in (c, g, s)):
                return None
            grade["contrast"] *= c
            grade["gamma"] *= g
            grade["saturation"] *= s
        elif etype in ("grade_colorbalance", "colorbalance"):
            for k in ("rs", "gs", "bs", "rm", "gm", "bm", "rh", "gh", "bh"):
                if k in params:
                    val = float(params[k])
                    if not math.isfinite(val):
                        return None
                    grade[k] = max(-1.0, min(1.0, grade[k] + val))
    return grade


def _plan_gpu_grades(timeline, fps) -> tuple[list[dict[str, Any]], bool]:
    """Extract per-frame-span GPU color grades if all clip+track VFX are GPU-safe.

    Returns ``(spans, all_offloaded)``. When ``all_offloaded`` is True, FFmpeg
    can skip CPU color filters and stay on pure NVDEC -> scale_cuda -> NV12.
    """
    if os.environ.get("ORCA_LIVE_GPU_SHADER", "1").strip().lower() in {"0", "false", "no"}:
        return [], False
    videos = [t for t in timeline.tracks if t.kind == "video" and t.clips and not t.hidden]
    if len(videos) != 1:
        return [], False
    track = videos[0]
    track_vfx = _video_effects(track.effects)
    if track_vfx is None:
        return [], False
    track_grade = _extract_gpu_grade(track_vfx)
    if track_grade is None:
        return [], False

    fps_f = float(fps)
    spans: list[dict[str, Any]] = []
    visible_clips = [c for c in sorted(track.clips, key=lambda x: x.position_sec) if not c.hidden]
    for clip in visible_clips:
        clip_vfx = _video_effects(clip.effects)
        if clip_vfx is None:
            return [], False
        combined = _extract_gpu_grade([*clip_vfx, *track_vfx])
        if combined is None:
            return [], False
        if _grade_is_identity(combined):
            continue
        start_f = round(clip.position_sec * fps_f)
        end_f = round((clip.position_sec + (clip.out_point_sec - clip.in_point_sec)) * fps_f)
        if end_f <= start_f:
            continue
        span = {"first": start_f, "end": end_f, **combined}
        if (
            spans
            and spans[-1]["end"] == start_f
            and all(abs(spans[-1][k] - span[k]) <= 1e-5 for k in combined)
        ):
            spans[-1]["end"] = end_f
        else:
            spans.append(span)
    return spans, True


def _max_overlapping_captions(masks: list[dict[str, Any]]) -> int:
    events: list[tuple[int, int]] = []
    for m in masks:
        events.append((int(m["first"]), 1))
        events.append((int(m["end"]), -1))
    events.sort(key=lambda e: (e[0], e[1]))
    cur = peak = 0
    for _, delta in events:
        cur += delta
        if cur > peak:
            peak = cur
    return peak


def _build_ffmpeg_audio_plan(plan, fps, total_frames: int, ffmpeg_bin: str) -> dict | None:
    """Build a fast direct FFmpeg PCM s16le 48kHz stereo audio streaming plan."""
    if os.environ.get("ORCA_LIVE_FFMPEG_AUDIO", "1").strip().lower() in {"0", "false", "no"}:
        return None
    direct_audio = _plan_direct_audio(plan.melt_timeline, plan.asset_paths, fps, total_frames)
    if not direct_audio or not direct_audio.get("has_audio"):
        return None

    tracks = direct_audio["tracks"]
    total_dur = float(direct_audio["total_dur"])

    # Fast single-clip seekable audio: -ss before -i for instant <50ms play start!
    if len(tracks) == 1 and len(tracks[0]) == 1 and tracks[0][0]["kind"] == "clip":
        piece = tracks[0][0]
        # Give time-dependent fades their original clip PTS even after an
        # input seek. Avoid decoding minutes of audio to review a late frame.
        if all(f.startswith(("afade=", "volume=", "pan=")) for f in piece["filters"]):
            args_before = ["-nostdin", "-loglevel", "error"]
            args_after: list[str] = ["-i", piece["path"], "-vn"]
            if piece["filters"]:
                chain = ["asetpts=PTS-STARTPTS+__ORCA_START_SEC__/TB", *piece["filters"], "asetpts=PTS-STARTPTS"]
                args_after += ["-af", ",".join(chain)]
            args_after += [
                "-t", "__ORCA_REMAINING_SEC__",
                "-ar", "48000", "-ac", "2",
                "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
            ]
            return {
                "bin": ffmpeg_bin,
                "seek_mode": "input",
                "base_in_sec": float(piece["in_sec"]),
                # Allow a tail-only trim to retain already-buffered PCM when
                # the only timing change is the standard 30ms end fade.
                "tail_key": [piece["path"], piece["in_sec"], [f for f in piece["filters"]
                             if not f.startswith("afade=t=out:")]] if all(
                    not f.startswith("afade=t=out:") or f.endswith(":d=0.030")
                    for f in piece["filters"]) else None,
                "args_before": args_before,
                "args_after": args_after,
            }

    # General multi-clip / multi-track audio graph trimmed at timeline __ORCA_START_SEC__.
    args_before = ["-nostdin", "-loglevel", "error"]
    args_after = []
    filters: list[str] = []
    input_idx = 0
    track_labels: list[str] = []
    for ti, pieces in enumerate(tracks):
        piece_labels: list[str] = []
        for pi, piece in enumerate(pieces):
            plabel = f"[at{ti}p{pi}]"
            if piece["kind"] == "silence":
                filters.append(
                    f"anullsrc=r=48000:cl=stereo:d={piece['dur']:.9f},"
                    f"atrim=duration={piece['dur']:.9f},asetpts=PTS-STARTPTS{plabel}"
                )
            else:
                if piece["in_sec"] > 0:
                    args_after += ["-ss", f"{piece['in_sec']:.9f}"]
                args_after += ["-i", piece["path"]]
                ain = input_idx
                input_idx += 1
                achain = [
                    f"atrim=duration={piece['dur']:.9f}",
                    "asetpts=PTS-STARTPTS",
                    "aresample=48000:async=1:first_pts=0",
                    "aformat=sample_rates=48000:channel_layouts=stereo",
                    *piece["filters"],
                ]
                filters.append(f"[{ain}:a:0]{','.join(achain)}{plabel}")
            piece_labels.append(plabel)
        tlabel = f"[atrk{ti}]"
        if len(piece_labels) == 1:
            filters.append(f"{piece_labels[0]}anull{tlabel}")
        else:
            filters.append(f"{''.join(piece_labels)}concat=n={len(piece_labels)}:v=0:a=1{tlabel}")
        track_labels.append(tlabel)

    if len(track_labels) == 1:
        mixed = track_labels[0]
    else:
        filters.append(
            f"{''.join(track_labels)}amix=inputs={len(track_labels)}:duration=longest:normalize=0[amixout]"
        )
        mixed = "[amixout]"
    filters.append(
        f"{mixed}atrim=start=__ORCA_START_SEC__:end={total_dur:.6f},asetpts=PTS-STARTPTS[liveaudio]"
    )
    return {
        "bin": ffmpeg_bin,
        "seek_mode": "trim",
        "base_in_sec": 0.0,
        "args_before": args_before,
        "args_after": args_after + [
            "-filter_complex", ";".join(filters),
            "-map", "[liveaudio]",
            "-vn", "-ar", "48000", "-ac", "2",
            "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
        ],
    }


def _build_ffmpeg_live_plan(
    plan,
    profile: RenderProfile,
    *,
    gpu_grades_offloaded: bool = False,
    gpu_captions_offloaded: bool = False,
) -> tuple[dict | None, dict | None]:
    """Build GPU-accelerated FFmpeg live video (NV12) + audio (PCM) descriptors."""
    if os.environ.get("ORCA_LIVE_FFMPEG", "1").strip().lower() in {"0", "false", "no"}:
        return None, None
    planned = _plan_direct_segments(plan.melt_timeline, plan.asset_paths, profile)
    if not planned:
        return None, None
    segments, track_filters, fps, total_frames, _clip_count = planned
    ffmpeg_bin, caps = resolve_gpu_ffmpeg()
    if not ffmpeg_bin:
        return None, None

    # When Rust's WGSL GPU shader handles all video color effects, strip them
    # from FFmpeg so NVDEC -> scale_cuda -> NV12 stays 100% hardware-accelerated!
    if gpu_grades_offloaded:
        track_filters = []
        segments = [
            {**s, "filters": []} if s["kind"] == "clip" else s
            for s in segments
        ]

    w, h = profile.width, profile.height
    fps_str = f"{fps.numerator}/{fps.denominator}" if fps.denominator != 1 else str(fps.numerator)
    use_nvdec = bool(caps.get("cuda_decode"))
    has_any_vfx = bool(track_filters) or any(s["kind"] == "clip" and s["filters"] for s in segments)
    overlays = [] if gpu_captions_offloaded else list(plan.overlay_clips or [])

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
            return None, None
        ov_inputs, ov_filters, stayed_cuda = ov_built
        args_after.extend(ov_inputs)
        if single_seekable:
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

    ffmpeg_audio = _build_ffmpeg_audio_plan(plan, fps, total_frames, ffmpeg_bin)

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
        }, ffmpeg_audio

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
    }, ffmpeg_audio


@lru_cache(maxsize=2048)
def _caption_mask(source, size, modified, inode, folder):
    # Only retain a path and bounds. Decode each raster once per monitor, even
    # when the next graph revision contains hundreds of unchanged captions.
    with Image.open(source) as im:
        rgba = im.convert("RGBA")
        box = rgba.getchannel("A").getbbox()
        if not box:
            return None
        pixels = rgba.crop(box).tobytes("raw", "BGRA")
    path = folder / (hashlib.sha256(pixels).hexdigest() + ".bgra")
    if not path.exists():
        path.write_bytes(pixels)
    return str(path), box


def prepare_monitor(root, timeline, assets, folder, settings, *, force_live=False, edge=None):
    video = [t for t in timeline.tracks if t.kind == "video" and t.clips and not t.hidden]
    if not video or not timeline.duration_sec:
        return None
    clips = [c for t in timeline.tracks for c in t.clips]
    if any(c.document_id and not c.asset_hash for c in clips):
        return None
    if any(c.asset_hash and c.asset_hash not in assets for c in clips):
        return None
    # Prefer native source playback for a pristine, complete MP4.
    if (
        not force_live and len(video) == 1
        and len(clips) == 1
        and not timeline.object_tracks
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
    if edge is not None:
        max_edge = min(max_edge, edge)
    ratio = min(1.0, max_edge / max(w, h))
    w, h = (max(16, 2 * round(x * ratio / 2)) for x in (w, h))

    # Materialize studio graphics if present so they can stream live too.
    if timeline.graphics_documents:
        from open_edit.render.studio_graphics import materialize_graphics_documents
        timeline = materialize_graphics_documents(timeline, root)

    profile = RenderProfile(name="monitor", width=w, height=h, frame_rate_num=n, frame_rate_den=d)
    # For the ordinary single video track, upload text directly to the GPU.
    # Mixed overlays retain the full compositor to honor z-order and alpha.
    masks_direct = []
    if (len(video)==1 and timeline.captions and not timeline.object_tracks
            and not timeline.graphics_documents and not timeline.remotion_compositions
            and not timeline.overlays and not timeline.visual_transitions
            and os.environ.get("ORCA_LIVE_GPU_SHADER", "1").strip().lower() not in {"0","false","no"}):
        from open_edit.render.captions import monitor_mask
        for cue in timeline.captions.values():
            if not cue.enabled:
                continue
            mask = monitor_mask(root, cue, w, h, folder)
            if mask:
                masks_direct.append(dict(path=mask[0],box=mask[1],first=math.ceil(cue.start_sec*n/d-1e-8),
                                         end=math.ceil(cue.end_sec*n/d-1e-8)))
        if _max_overlapping_captions(masks_direct) > _MAX_GPU_CAPTIONS:
            masks_direct.clear()
    base = timeline.model_copy(update={"captions":{}}) if masks_direct else timeline
    plan = build_render_plan(
        base, [], AssetStore(root / ".open_edit/assets"), "proxy",
        frame_profile=profile,
    )
    melt = shutil.which("melt")
    if not melt:
        return None

    def _build_masks(overlay_clips):
        out = []
        for overlay in overlay_clips:
            if not (overlay.still and overlay.label.startswith("caption:")):
                continue
            source = Path(overlay.media_path)
            stat = source.stat()
            item = _caption_mask(source, stat.st_size, stat.st_mtime_ns, stat.st_ino, folder)
            if item is None:
                continue
            path, box = item
            out.append(dict(
                path=str(path), box=box,
                first=math.ceil(overlay.position_sec * n / d - 1e-8),
                end=math.ceil((overlay.position_sec + overlay.duration_sec) * n / d - 1e-8),
            ))
        return out

    if masks_direct and plan.overlay_clips:
        masks_direct.clear()
        plan = build_render_plan(timeline, [], AssetStore(root / ".open_edit/assets"), "proxy", frame_profile=profile)
    masks = masks_direct or _build_masks(plan.overlay_clips)
    only_static_captions = bool(plan.overlay_clips) and all(
        o.still and o.label.startswith("caption:") for o in plan.overlay_clips
    )
    gpu_captions_offloaded = bool(masks_direct) or (
        only_static_captions
        and len(masks) == len(plan.overlay_clips)
        and _max_overlapping_captions(masks) <= _MAX_GPU_CAPTIONS
        and os.environ.get("ORCA_LIVE_GPU_SHADER", "1").strip().lower() not in {"0", "false", "no"}
    )

    can_offload_grade = (not plan.overlay_clips) or gpu_captions_offloaded
    if can_offload_grade:
        gpu_grades, gpu_grades_offloaded = _plan_gpu_grades(plan.melt_timeline, fps_val)
    else:
        gpu_grades, gpu_grades_offloaded = [], False

    # Try GPU-accelerated FFmpeg live streaming first (supports NVDEC + scale_cuda,
    # WGSL GPU grading, GPU caption compositing, multitrack, graphics, and fast PCM audio!).
    ffmpeg_live, ffmpeg_audio = _build_ffmpeg_live_plan(
        plan,
        profile,
        gpu_grades_offloaded=gpu_grades_offloaded,
        gpu_captions_offloaded=gpu_captions_offloaded,
    )

    # If FFmpeg live streaming isn't available, fall back to MLT live monitor
    # (restricted to single-track + captions and capped at 640px for CPU speed).
    if ffmpeg_live is None:
        gpu_grades = []
        ffmpeg_audio = None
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
            masks = _build_masks(plan.overlay_clips)

    xml = emit_timeline(
        plan.melt_timeline, EmitterConfig(profile=profile.model_dump()),
        asset_paths=plan.asset_paths,
    )
    scene = folder / (hashlib.sha256(xml.encode()).hexdigest() + ".mlt")
    if not scene.exists():
        scene.write_text(xml, encoding="utf8")

    result = dict(
        melt=melt,
        scene=str(scene),
        width=w,
        height=h,
        num=n,
        den=d,
        frames=round(timeline.duration_sec * n / d),
        captions=masks,
        proxy=bool(plan.source_proxy_hits),
        audio=any(
            c.asset_hash in assets and (assets[c.asset_hash].has_audio or assets[c.asset_hash].type == "audio")
            for c in clips
        ),
    )
    if gpu_grades:
        result["gpu_grades"] = gpu_grades
    if ffmpeg_live is not None:
        result["ffmpeg_live"] = ffmpeg_live
    if ffmpeg_audio is not None:
        result["ffmpeg_audio"] = ffmpeg_audio
    return result
