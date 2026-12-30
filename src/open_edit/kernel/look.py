"""Show pictures of a video, a scene page or the timeline without rendering anything.

One call returns one image: a labelled sheet of the wanted moments, or a single
large frame. A scene page stays open for a few minutes, so looking again after an
edit takes about a second.
"""
from __future__ import annotations

import hashlib
import io
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any

HTML = (".html", ".htm")
MAX_FRAMES = 40
_WIDTH = 1536


class LookError(ValueError):
    """What cannot be shown, and what to pass instead."""


def _clock(seconds: float) -> str:
    seconds = round(seconds, 2)
    return f"{int(seconds // 60)}:{seconds % 60:05.2f}"


def _moments(duration: float, scenes: list[dict[str, Any]], at, start, end, frames, scene) -> list[float]:
    """Which times to show. Without any wish: one picture per scene."""
    last = max(0.0, duration - 0.04)
    if at is not None:
        wanted = [float(t) for t in (at if isinstance(at, list) else [at])]
        wrong = [t for t in wanted if t < 0 or t > duration + 0.05]
        if wrong:
            raise LookError(f"at: {wrong[0]:g} is outside the video (0 to {duration:.2f} s)")
        return [min(t, last) for t in wanted][:MAX_FRAMES]
    if scene is not None:
        found = [s for n, s in enumerate(scenes, 1) if str(scene) in (str(n), s["name"])]
        if not found:
            names = ", ".join(f"{n}={s['name']}" for n, s in enumerate(scenes, 1)) or "this video has no scenes"
            raise LookError(f"scene {scene!r} not found. Scenes: {names}")
        start, end = found[0]["start"], found[0]["start"] + found[0]["dur"]
    if start is None and end is None:
        if scenes and (frames is None or frames == len(scenes)):
            return [min(last, s["start"] + s["dur"] * 0.65) for s in scenes][:MAX_FRAMES]
        start, end = 0.0, duration
    a, b = max(0.0, float(start or 0.0)), min(duration, float(end if end is not None else duration))
    if b <= a:
        raise LookError(f"end must be later than start, inside 0 to {duration:.2f} s")
    count = max(1, min(MAX_FRAMES, int(frames or 12)))
    if count == 1:
        return [min(last, (a + b) / 2)]
    return [min(last, a + (b - a) * (i + 0.5) / count) for i in range(count)]


def _columns(count: int, wide: bool) -> int:
    limits = ((1, 1), (4, 2), (9, 3), (20, 4), (40, 5)) if wide else ((1, 1), (3, 3), (8, 4), (18, 6), (40, 8))
    return next(c for most, c in limits if count <= most)


def sheet(pictures: list[bytes | None], labels: list[str], strip=None) -> bytes:
    """Put pictures on one labelled sheet. Missing ones become a marked box."""
    from PIL import Image, ImageDraw, ImageFont

    images = [Image.open(io.BytesIO(p)).convert("RGB") if p else None for p in pictures]
    first = next((i for i in images if i is not None), None)
    if first is None:
        raise LookError("None of these moments could be read.")
    wide = first.width >= first.height
    columns = _columns(len(images), wide)
    width = min(_WIDTH, first.width) if len(images) == 1 else _WIDTH // columns
    if len(images) == 1 and not wide:
        width = min(720, first.width)
    height = round(width * first.height / first.width)
    bar = 0 if len(images) == 1 else 22
    rows = -(-len(images) // columns)
    extra = strip.height if strip is not None else 0
    canvas = Image.new("RGB", (width * columns, rows * (height + bar) + extra), (18, 18, 22))
    draw, font = ImageDraw.Draw(canvas), ImageFont.load_default(15)
    for n, (image, label) in enumerate(zip(images, labels, strict=True)):
        x, y = (n % columns) * width, (n // columns) * (height + bar)
        if image is None:
            draw.rectangle((x + 2, y + bar, x + width - 3, y + bar + height - 3), outline=(220, 70, 70), width=2)
            draw.text((x + 12, y + bar + 10), "could not be read", fill=(220, 70, 70), font=font)
        else:
            canvas.paste(image.resize((width, height), Image.Resampling.LANCZOS) if image.size != (width, height) else image, (x, y + bar))
        if bar:
            draw.text((x + 6, y + 2), label, fill=(255, 225, 120), font=font)
    if strip is not None:
        canvas.paste(strip.resize((canvas.width, extra)), (0, rows * (height + bar)))
    out = io.BytesIO()
    canvas.save(out, "JPEG", quality=88)
    return out.getvalue()


def _crop(value: Any, width: int, height: int) -> tuple[int, int, int, int] | None:
    if value is None:
        return None
    if not (isinstance(value, list) and len(value) == 4 and all(isinstance(v, (int, float)) for v in value)):
        raise LookError("crop must be [x, y, width, height] in pixels")
    x, y, w, h = (int(v) for v in value)
    if x < 0 or y < 0 or w < 8 or h < 8 or x + w > width or y + h > height:
        raise LookError(f"crop is outside the picture ({width}x{height})")
    return x, y, w, h


def grab(path: str | Path, seconds: float, width: int, crop=None) -> bytes | None:
    """One frame of a video file as JPEG."""
    filters = []
    if crop:
        x, y, w, h = crop
        filters.append(f"crop={w}:{h}:{x}:{y}")
    filters.append(f"scale='min(iw,{width})':-2:flags=area")
    done = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-ss", f"{max(0.0, seconds):.4f}", "-i", str(path),
                           "-frames:v", "1", "-vf", ",".join(filters), "-q:v", "3", "-f", "mjpeg", "-"],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    return done.stdout or None


def _waveform(path: Path, start: float, end: float):
    """A strip with the sound level over the shown range. Useful to find silence and peaks."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    from open_edit.qc.loudness import measure_pcm, read_pcm

    pcm = read_pcm(path, start, end - start)
    if pcm is None or len(pcm) < 1000:
        return None, None
    width, height = _WIDTH, 90
    level = np.abs(pcm).max(axis=1)
    edges = np.linspace(0, len(level), width + 1).astype(int)
    peaks = np.array([level[a:b].max() if b > a else 0 for a, b in zip(edges[:-1], edges[1:], strict=True)])
    strip = Image.new("RGB", (width, height), (10, 10, 14))
    draw = ImageDraw.Draw(strip)
    for x, peak in enumerate(peaks):
        size = max(0.0, 1 + 20 * float(np.log10(max(peak, 1e-6))) / 60) * (height - 22)  # 60 dB range
        draw.line((x, height - size, x, height), fill=(240, 90, 80) if peak > 0.97 else (110, 200, 150))
    font = ImageFont.load_default(13)
    for n in range(6):
        draw.text((min(width - 58, 4 + n * (width - 1) // 5), 2), _clock(start + (end - start) * n / 5), fill=(170, 170, 180), font=font)
    return strip, measure_pcm(pcm)


def look(project_path: str | Path, *, source: str | None = None, at: float | list[float] | None = None, start: float | None = None,
         end: float | None = None, frames: int | None = None, scene: str | int | None = None, crop: list[float] | None = None,
         sound: bool = False, size: list[int] | None = None) -> dict[str, Any]:
    """Pictures of ``source`` (a .html scene page, a film, ``render`` for the last export) or of the timeline."""
    began = time.monotonic()
    root = Path(project_path)
    facts: dict[str, Any] = {}
    if source and source not in ("timeline", "render"):
        path = Path(source).expanduser()
        path = path if path.is_absolute() else root / path
        if not path.is_file():
            near = [p.name for p in path.parent.iterdir()] if path.parent.is_dir() else []
            import difflib

            close = difflib.get_close_matches(path.name, near, 1, 0.5)
            raise LookError(f"file not found: {path}" + (f" (did you mean {close[0]!r}?)" if close else ""))
    elif source == "render":
        from open_edit.kernel.render_jobs import DEFAULT_RENDER_JOB_SERVICE

        job = DEFAULT_RENDER_JOB_SERVICE.latest_succeeded(root, "final") or DEFAULT_RENDER_JOB_SERVICE.latest_succeeded(root, "proxy")
        if job is None or not job.output_path or not Path(job.output_path).is_file():
            raise LookError("There is no finished export yet. Use make_video or trigger_render first.")
        path = Path(job.output_path)
    else:
        path = None

    strip = None
    if path is None:
        images, moments, labels, facts = _timeline(root, at, start, end, frames, scene, crop)
    elif path.suffix.lower() in HTML:
        from open_edit.kernel.make_video import _size
        from open_edit.render.scene_page import WARM

        shape = _size(size) if size else (1920, 1080)
        if shape is None:
            raise LookError("size must be two even numbers, for example [1080, 1920]")

        def draw(page):
            scenes = page.info["scenes"]
            when = _moments(page.info["duration"], scenes, at, start, end, frames, scene)
            area = _crop(crop, *shape)
            region = area or (0, 0, *shape)
            count = len(when)
            columns = _columns(count, region[2] >= region[3])
            scale = min(1.0 if not area else 2.0, (_WIDTH if count == 1 else _WIDTH / columns) / region[2])
            return page.info, when, [page.draw(t, scale=scale, quality=88, region=area) for t in when]

        info, moments, images = WARM.use(path, shape, draw)
        scenes = info["scenes"]
        labels = [_label(t, scenes) for t in moments]
        facts = {"duration_sec": info["duration"], "scenes": _scene_list(scenes), "notes": info["notes"], "live_page": True}
        if info["cues"]:
            low, high = (min(moments), max(moments)) if (at is not None or start is not None or end is not None or scene is not None) else (0, info["duration"])
            shown = [[round(c["at"], 2), c["file"], c["gain_db"]] for c in info["cues"] if low - 0.5 <= c["at"] <= high + 0.5]
            facts["sounds"] = shown[:40]
            if len(shown) > 40:
                facts["more_sounds"] = len(shown) - 40
    else:
        from open_edit.render.direct_video import _probe_raw

        probe = _probe_raw(str(path)) or {}
        streams = probe.get("streams") or []
        video = next((s for s in streams if s.get("codec_type") == "video" and s.get("disposition", {}).get("attached_pic") != 1), None)
        duration = float(probe.get("format", {}).get("duration") or 0)
        has_sound = any(s.get("codec_type") == "audio" for s in streams)
        if video is None and not has_sound:
            raise LookError(f"{path.name} has no picture or sound that can be read")
        scenes = _known_scenes(root) if source == "render" else []
        moments = _moments(duration or 0.05, scenes, at, start, end, frames, scene) if video else []
        images = []
        if video:
            area = _crop(crop, int(video["width"]), int(video["height"]))
            wide = _WIDTH if len(moments) == 1 else _WIDTH // _columns(len(moments), int(video["width"]) >= int(video["height"]))
            with ThreadPoolExecutor(4) as pool:
                images = list(pool.map(lambda t: grab(path, t, wide, area), moments))
        labels = [_label(t, scenes) for t in moments]
        facts = {"duration_sec": round(duration, 3), "file": str(path), "scenes": _scene_list(scenes),
                 **({"size": [int(video["width"]), int(video["height"])]} if video else {})}
        if has_sound and (sound or not video):
            a, b = (float(start or 0), float(end or duration)) if at is None else (min(moments), max(max(moments), min(moments) + 1))
            strip, facts["sound"] = _waveform(path, a, min(b, duration))
    if images:
        picture = sheet(images, labels, strip)
    elif strip is not None:
        out = io.BytesIO()
        strip.save(out, "JPEG", quality=88)
        picture = out.getvalue()
    else:
        raise LookError("Nothing to show.")
    folder = root / ".open_edit" / "look"
    folder.mkdir(parents=True, exist_ok=True)
    for old in sorted(folder.glob("*.jpg"), key=lambda p: p.stat().st_mtime, reverse=True)[40:]:
        with suppress(OSError):
            old.unlink()
    target = folder / f"{hashlib.sha256(picture).hexdigest()[:16]}.jpg"
    target.write_bytes(picture)
    return {"status": "ok", "ok": True, **{k: v for k, v in facts.items() if v not in (None, [], "")},
            "shown": [round(t, 3) for t in moments], "image_path": str(target), "took_sec": round(time.monotonic() - began, 2)}


def _scene_list(scenes: list[dict[str, Any]]) -> list[list[Any]]:
    return [[n, round(s["start"], 2), round(s["dur"], 2), s["name"]] for n, s in enumerate(scenes, 1)][:80]


def _label(seconds: float, scenes: list[dict[str, Any]]) -> str:
    number = next((n for n, s in reversed(list(enumerate(scenes, 1))) if s["start"] <= seconds + 1e-6), None)
    return f"{_clock(seconds)}  scene {number}" if number else _clock(seconds)


def _known_scenes(root: Path) -> list[dict[str, Any]]:
    """Named picture clips of the current timeline."""
    from open_edit.agent.tools._helpers import load_project
    from open_edit.ir.derive import derive_timeline

    with suppress(Exception):
        clips = [c for t in derive_timeline(load_project(root)).tracks if t.kind == "video" and not t.hidden for c in t.clips if not c.hidden]
        if 1 < len(clips) <= MAX_FRAMES:
            return [{"name": c.label or c.clip_id, "start": c.position_sec, "dur": c.out_point_sec - c.in_point_sec}
                    for c in sorted(clips, key=lambda c: c.position_sec)]
    return []


def _timeline(root: Path, at, start, end, frames, scene, crop):
    """Frames of the timeline as it is now: straight from the source files, or drawn by the engine when clips have effects."""
    from open_edit.agent.tools._helpers import load_project
    from open_edit.ir.derive import derive_timeline
    from open_edit.kernel.edit_graph_service import open_store
    from open_edit.storage.assets import AssetStore

    timeline = derive_timeline(load_project(root))
    tracks = [t for t in timeline.tracks if t.kind == "video" and not t.hidden and t.clips]
    clips = sorted(((c, t) for t in tracks for c in t.clips if not c.hidden), key=lambda pair: pair[0].position_sec)
    if not clips:
        raise LookError("The timeline has no picture yet. Use make_video, or pass source with a .html page or a film.")
    scenes = _known_scenes(root)
    moments = _moments(timeline.duration_sec, scenes, at, start, end, frames, scene)
    plain = len(tracks) == 1 and not tracks[0].effects and not getattr(timeline, "effects", None) and not timeline.graphics_documents
    plain = plain and all(not [e for e in c.effects if e.enabled] and not c.document_id for c, _t in clips)
    with suppress(Exception):
        from open_edit.kernel.studio_service import get_studio

        plain = plain and not any(o.get("kind") == "caption" for o in get_studio(root)["objects"])
    facts = {"duration_sec": round(timeline.duration_sec, 3), "scenes": _scene_list(scenes), "revision": open_store(root).graph_revision()}
    labels = [_label(t, scenes) for t in moments]
    store = AssetStore(root / ".open_edit" / "assets")
    if plain:
        def one(moment: float) -> bytes | None:
            clip = next((c for c, _t in clips if c.position_sec <= moment + 1e-6 < c.position_sec + c.out_point_sec - c.in_point_sec), None)
            if clip is None:
                from PIL import Image

                black = io.BytesIO()
                Image.new("RGB", (640, 360)).save(black, "JPEG")
                return black.getvalue()
            asset, path = store.get(clip.asset_hash), store.path(clip.asset_hash)
            if path is None:
                return None
            wide = _WIDTH if len(moments) == 1 else _WIDTH // _columns(len(moments), (asset.width or 16) >= (asset.height or 9))
            still = asset.type == "image"
            return grab(path, 0.0 if still else clip.in_point_sec + moment - clip.position_sec, wide,
                        _crop(crop, asset.width, asset.height) if crop else None)

        with ThreadPoolExecutor(4) as pool:
            images = list(pool.map(one, moments))
    else:
        images = _composited(root, timeline, moments, facts["revision"])
        facts["notes"] = ["Drawn by the engine with effects, layers and captions, at preview size."]
    return images, moments, labels, facts


def _composited(root: Path, timeline, moments: list[float], revision: int) -> list[bytes | None]:
    """Let the preview engine draw one second around every moment, then pick the frames."""
    import asyncio

    from open_edit.render import range_review

    fps = 30
    total = max(1, round(timeline.duration_sec * fps))
    wanted = [min(total - 1, round(t * fps)) for t in moments]
    params = range_review.parameters({"num": fps, "den": 1, "width": 640, "height": 360}, wanted)
    found = asyncio.run(range_review.ensure(root, revision, params, wanted))
    out = []
    for frame in wanted:
        entry = found.get(frame)
        out.append(grab(entry[0], (frame - entry[1] + 0.5) / fps, 768) if entry else None)
    return out
