"""Bounded native review using the same Rust Live surface as the editor."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path

from PIL import Image

from open_edit.kernel.edit_graph_service import open_store
from open_edit.kernel.export_service import _project_snapshot, export_defaults
from open_edit.render.live_monitor import prepare_monitor
from open_edit.storage.edit_graph import GraphRevisionConflict

QUERIES = {"preview_frame", "contact_sheet", "preview_clip", "compare_preview"}


def _audio(plan, start, seconds, path):
    if not plan["audio"]:
        return False
    au = plan.get("ffmpeg_audio")
    if au:
        args = [au["bin"], *au["args_before"]]
        if au["seek_mode"] == "input":
            args.extend(["-ss", str(au["base_in_sec"] + start)])
        args.extend(
            a.replace("__ORCA_START_SEC__", str(start)).replace("__ORCA_REMAINING_SEC__", str(seconds))
            for a in au["args_after"][:-1]
        )
        if "-t" not in args:
            args += ["-t", str(seconds)]
        args.append(str(path))
    else:
        first = round(start * plan["num"] / plan["den"])
        end = first + round(seconds * plan["num"] / plan["den"]) - 1
        args = [
            plan["melt"],
            "-silent",
            plan["scene"],
            f"in={first}",
            f"out={end}",
            "-consumer",
            f"avformat:{path}",
            "f=s16le",
            "acodec=pcm_s16le",
            "video_off=1",
            "channels=2",
            "frequency=48000",
        ]
    subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=8, check=True)
    if path.stat().st_size < 4:
        raise ValueError("Preview audio unavailable")
    return True


def _audio_summary(root, revision, pcm, start, end):
    from array import array

    raw = Path(pcm).read_bytes()
    samples = array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) & 1)])
    if sys.byteorder != "little":
        samples.byteswap()
    n = len(samples)
    base, extra = divmod(n, 64)
    bins = []
    pos = 0
    for i in range(64):
        size = base + (1 if i < extra else 0)
        if size:
            chunk = samples[pos : pos + size]
            peak = max(abs(min(chunk)), abs(max(chunk)))
            bins.append(round(peak / 32768.0, 3))
        else:
            bins.append(0.0)
        pos += size
    actual, timeline, assets = _project_snapshot(root)
    if revision != actual:
        raise GraphRevisionConflict(revision, actual)
    words = []
    for track in timeline.tracks:
        if track.muted:
            continue
        for clip in track.clips:
            if clip.muted or clip.asset_hash not in assets:
                continue
            rate = next(
                (
                    e.params.get("speed", e.params.get("rate", 1))
                    for e in clip.effects
                    if e.enabled and e.effect_type == "speed"
                ),
                1,
            )
            for word in assets[clip.asset_hash].alignment:
                a = clip.position_sec + (word.t_start - clip.in_point_sec) / rate
                b = clip.position_sec + (word.t_end - clip.in_point_sec) / rate
                a = max(a, start, clip.position_sec)
                b = min(b, end, clip.position_sec + (clip.out_point_sec - clip.in_point_sec) / rate)
                if a < b:
                    words.append(dict(text=word.word, start_sec=a, end_sec=b))
    return dict(waveform_peak=bins, words=sorted(words, key=lambda w: w["start_sec"])[:150])


def monitor_executable() -> Path:
    """Locate the native monitor beside the installed Python environment."""
    explicit = os.environ.get("ORCA_MONITOR_EXE")
    if explicit:
        return Path(explicit)
    relative = "OrcaEditor.exe" if os.name == "nt" else "native/target/release/orca-editor"
    return Path(sys.prefix).parent / relative


class MonitorReview:
    def __init__(self, root):
        self.root = root
        self.store = open_store(root)
        self.folder = tempfile.TemporaryDirectory(prefix="orca-review-", ignore_cleanup_errors=True)
        self.worker = None
        self.plans = OrderedDict()
        self.cache = OrderedDict()
        self.lock = threading.Lock()

    def close(self):
        if self.worker:
            self.worker.stdin.close()
            try:
                self.worker.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.worker.kill()
                self.worker.wait()
            self.worker = None
        self.folder.cleanup()

    def _capture(self, plan, frames, output):
        if self.worker is None or self.worker.poll() is not None:
            self.worker = subprocess.Popen(
                [str(monitor_executable()), "--monitor-pipe"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        worker = self.worker
        worker.stdin.write(json.dumps(dict(plan=plan, frames=frames, output=str(output))).encode() + b"\n")
        worker.stdin.flush()
        answer = queue.Queue()
        threading.Thread(target=lambda: answer.put(worker.stdout.readline()), daemon=True).start()
        try:
            reply = answer.get(timeout=10)
        except queue.Empty:
            worker.kill()
            worker.wait()
            raise ValueError("Native monitor timeout")
        if not reply:
            raise ValueError("Native monitor stopped")
        data = json.loads(reply)
        if not data.get("ok"):
            raise ValueError(data.get("error", "Native capture failed"))
        if output.stat().st_size != plan["width"] * plan["height"] * 4 * len(frames):
            raise ValueError("Incomplete monitor capture")

    def _plan(self, revision, edge):
        key = revision, edge
        from open_edit.storage.assets import list_assets_from_disk

        if any(a.linked and not a.stored_path for a in list_assets_from_disk(self.root)):
            self.plans.clear()
            self.cache.clear()
            raise ValueError("Original media is offline or changed. Relink it before review.")
        if key not in self.plans:
            snapshot = _project_snapshot(self.root)
            actual, timeline, assets = snapshot
            settings = export_defaults(self.root, snapshot=snapshot)
            if actual != revision or settings["graph_revision"] != revision:
                raise GraphRevisionConflict(revision, actual)
            settings = settings["settings"]
            try:
                plan = prepare_monitor(
                    self.root, timeline, assets, Path(self.folder.name), settings, force_live=True, edge=edge
                )
            except (OSError, ValueError, KeyError, RuntimeError):
                plan = None
            if not plan:
                w, h = settings["width"], settings["height"]
                factor = min(1, edge / max(w, h))
                n, d = settings["fps_num"], settings["fps_den"]
                plan = dict(
                    width=max(16, 2 * round(w * factor / 2)),
                    height=max(16, 2 * round(h * factor / 2)),
                    num=n,
                    den=d,
                    frames=round(timeline.duration_sec * n / d),
                    range_only=True,
                    audio=any(
                        c.asset_hash in assets
                        and (assets[c.asset_hash].has_audio or assets[c.asset_hash].type == "audio")
                        for t in timeline.tracks
                        for c in t.clips
                    ),
                )
            self.plans[key] = plan
            if len(self.plans) > 8:
                self.plans.popitem(last=False)
        return self.plans[key]

    def get(self, query, params):
        with self.lock:
            return self._get(query, params)

    def _get(self, query, params):
        if query not in QUERIES or params.keys() - {
            "expected_revision",
            "frame",
            "frames",
            "count",
            "before_sha256",
            "before_revision",
            "known_sha256",
        }:
            raise ValueError("Choose a review query, expected_revision and frame(s)")
        revision = params.get("expected_revision")
        if type(revision) is not int or revision < 0:
            raise ValueError("Use the integer expected_revision from agent_context")
        current = self.store.graph_revision()
        if revision != current:
            raise GraphRevisionConflict(revision, current)
        video = query == "preview_clip"
        sheet = query == "contact_sheet"
        edge = 640 if video else 480 if sheet else 960
        plan = self._plan(revision, edge)
        n, d = plan["num"], plan["den"]
        frame = params.get("frame")
        if frame is None:
            from open_edit.kernel.studio_service import get_editing_context

            focus = get_editing_context(self.root, view="brief")
            frame = min(plan["frames"] - 1, round(focus["playhead_sec"] * n / d))
        if type(frame) is not int:
            raise ValueError("Use a zero-based frame number")
        frames = [frame]
        if sheet:
            frames = params.get("frames", [])
            if not isinstance(frames, list) or not 1 <= len(frames) <= 6:
                raise ValueError("Contact sheets require 1–6 frames")
        if video:
            count = params.get("count", min(round(2 * n / d), plan["frames"] - frame))
            if type(count) is not int or not 1 <= count <= min(180, round(3 * n / d)):
                raise ValueError("Review clips are limited to three seconds and 180 frames")
            frames = list(range(frame, frame + count))
        if any(type(i) is not int or not 0 <= i < plan["frames"] for i in frames):
            raise ValueError("Requested frame outside the current timeline")
        before = params.get("before_sha256") if query == "compare_preview" else None
        prior = None
        if query == "compare_preview":
            options = [
                (info, data)
                for info, data in self.cache.values()
                if info["sha256"] == before
                and info["query"] == "preview_frame"
                and info["frames"] == frames
                and info["graph_revision"] < revision
                and params.get("before_revision", info["graph_revision"]) == info["graph_revision"]
            ]
            if not options:
                raise ValueError(
                    "Supply the SHA-256 of an earlier preview_frame at this frame from this session"
                )
            prior = max(options, key=lambda x: x[0]["graph_revision"])
        key = (revision, query, tuple(frames), before, prior[0]["graph_revision"] if prior else None)
        for info, data in list(self.cache.values()):
            if info["_key"] == key:
                return self._deliver(info, data, params, True)
        w, h = plan["width"], plan["height"]
        if w * h * 4 * len(frames) > 192 * 1024**2:
            raise ValueError("Use a shorter preview range")
        with tempfile.TemporaryDirectory(dir=self.folder.name) as directory:
            tmp = Path(directory)
            raw = tmp / "frames.rgba"
            sound = tmp / "sound.pcm"
            fallback = bool(plan.get("range_only"))
            if not fallback:
                try:
                    self._capture(plan, frames, raw)
                except (ValueError, OSError):
                    if self.worker and self.worker.poll() is None:
                        self.worker.kill()
                        self.worker.wait()
                    self.worker = None
                    raw.unlink(missing_ok=True)
                    fallback = True
            if fallback:
                from open_edit.render.range_review import capture

                capture(self.root, revision, plan, frames, raw, sound if video and plan["audio"] else None)
            audio = False
            summary = {}
            if video:
                duration = len(frames) * d / n
                audio = sound.is_file() if fallback else _audio(plan, frame * d / n, duration, sound)
                if audio:
                    summary = _audio_summary(
                        self.root, revision, sound, frame * d / n, frame * d / n + duration
                    )
                args = [
                    shutil.which("ffmpeg") or "ffmpeg",
                    "-v",
                    "error",
                    "-nostdin",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgba",
                    "-s",
                    f"{w}x{h}",
                    "-r",
                    f"{n}/{d}",
                    "-i",
                    str(raw),
                ]
                if audio:
                    args.extend(
                        [
                            "-f",
                            "s16le",
                            "-ar",
                            "48000",
                            "-ac",
                            "2",
                            "-i",
                            str(tmp / "sound.pcm"),
                            "-c:a",
                            "aac",
                        ]
                    )
                output = tmp / "review.mp4"
                subprocess.run(
                    [
                        *args,
                        "-t",
                        str(duration),
                        "-c:v",
                        "libx264",
                        "-preset",
                        "veryfast",
                        "-crf",
                        "17",
                        "-pix_fmt",
                        "yuv420p",
                        "-movflags",
                        "+faststart",
                        str(output),
                    ],
                    stdin=subprocess.DEVNULL, capture_output=True,
                    check=True,
                    timeout=10,
                )
                data = output.read_bytes()
            else:
                images = []
                if before:
                    previous, blob = prior
                    if (
                        previous["frames"] != frames
                        or previous["query"] != "preview_frame"
                        or previous["dimensions"] != [w, h]
                    ):
                        raise ValueError("Compare two frames of the same number and size")
                    images.append(Image.open(io.BytesIO(blob)).convert("RGB"))
                with raw.open("rb") as src:
                    for _ in frames:
                        images.append(Image.frombytes("RGBA", (w, h), src.read(w * h * 4)).convert("RGB"))
                cols = min(3, len(images))
                canvas = Image.new("RGB", (cols * w, ((len(images) + cols - 1) // cols) * h))
                for i, image in enumerate(images):
                    canvas.paste(image, ((i % cols) * w, (i // cols) * h))
                buf = io.BytesIO()
                canvas.save(buf, "PNG", compress_level=2)
                w, h = canvas.size
                data = buf.getvalue()
        if len(data) > 6 * 1024**2:
            raise ValueError("Attachment exceeds 6 MiB. Reduce frame count.")
        sha = hashlib.sha256(data).hexdigest()
        info = dict(
            _key=key,
            status="ok",
            query=query,
            project_id=self.store.project_id,
            requested_revision=revision,
            graph_revision=revision,
            frames=frames,
            fps=[n, d],
            start_sec=min(frames) * d / n,
            end_sec=(max(frames) + 1) * d / n,
            dimensions=[w, h],
            quality="Cached range" if fallback else "Rune monitor",
            proxy=True if fallback else plan.get("proxy", False),
            fresh=True,
            bytes=len(data),
            approximate=bool(fallback or plan.get("proxy") or plan.get("gpu_grades")),
            estimated_image_tiles=math.ceil(w / 512) * math.ceil(h / 512) * (len(frames) if video else 1),
            **summary,
            pixels=w * h * len(frames) if video else w * h,
            sha256=sha,
            audio=audio,
            mime="video/mp4" if video else "image/png",
        )
        if before:
            info.update(before_revision=previous["graph_revision"], before_sha256=before)
        self.cache[key] = (info, data)
        while len(self.cache) > 24 or sum(len(x[1]) for x in self.cache.values()) > 32 * 1024**2:
            self.cache.popitem(last=False)
        return self._deliver(info, data, params, False)

    def _deliver(self, info, data, params, hit):
        actual = self.store.graph_revision()
        if actual != info["graph_revision"]:
            raise GraphRevisionConflict(info["graph_revision"], actual)
        result = {k: v for k, v in info.items() if not k.startswith("_")}
        result["cache_hit"] = hit
        if params.get("known_sha256") != result["sha256"]:
            result["_monitor_blob"] = base64.b64encode(data).decode()
        return result
