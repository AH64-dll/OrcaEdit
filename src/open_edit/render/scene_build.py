"""Turn an animated HTML page into video clips, drawing only what changed.

The page is cut at its own scene starts, so each scene becomes one named clip.
Every scene is stored in two-second pieces under a fingerprint of what they show.
After an edit, Orca reads the page again (fast), finds the pieces whose content
is different, and draws only those (slow). Unchanged pages cost nothing.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from fractions import Fraction
from pathlib import Path
from typing import Any

from open_edit.kernel import progress
from open_edit.render.scene_page import HELPER, SceneError, ScenePage, find_chrome

VERSION = "scene-1"
PIECE = 60  # frames
_COLOUR = ("scale=in_color_matrix=bt601:in_range=pc:out_color_matrix=bt709:out_range=tv"
           ":flags=accurate_rnd+full_chroma_int+bicubic,format=yuv420p")


def worker_count(jobs: int) -> int:
    chosen = os.environ.get("ORCA_SCENE_WORKERS")
    if chosen and chosen.isdigit() and int(chosen) > 0:
        return min(int(chosen), jobs)
    cores = os.cpu_count() or 2
    with suppress(OSError, ValueError, AttributeError):
        cores = len(os.sched_getaffinity(0))
    memory = 8.0
    with suppress(OSError, ValueError, AttributeError):
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_AVPHYS_PAGES") / 2**30
    return max(1, min(jobs, cores, 8, int(memory / 0.7) or 1))


def _hash(data: str | bytes) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def _stamp(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def _write(path: Path, data: Any) -> None:
    pending = path.with_suffix(f".{os.getpid()}.tmp")
    pending.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(pending, path)


class _Encoder:
    """Writes one piece. Every piece uses the same settings, so pieces can be joined without re-encoding."""

    def __init__(self, target: Path, fps: Fraction, crf: int):
        self.target = target
        self.pending = target.with_name(f"{target.stem}.{os.getpid()}-{threading.get_ident()}.tmp.mp4")
        self.process = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-y", "-f", "image2pipe", "-framerate", str(fps), "-c:v", "mjpeg", "-i", "-",
             "-vf", _COLOUR, "-c:v", "libx264", "-threads", "1", "-preset", "veryfast", "-crf", str(crf), "-g", str(PIECE),
             "-profile:v", "high", "-level", "5.1", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
             "-color_range", "tv", str(self.pending)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def add(self, picture: bytes) -> None:
        try:
            self.process.stdin.write(picture)
        except BrokenPipeError:
            self.finish()

    def finish(self) -> None:
        with suppress(BrokenPipeError):
            self.process.stdin.close()
        words = self.process.stderr.read().decode(errors="replace").strip()
        if self.process.wait() != 0:
            self.pending.unlink(missing_ok=True)
            raise SceneError(f"Could not save the drawn frames: {words[-300:] or 'encoder stopped'}")
        os.replace(self.pending, self.target)

    def abandon(self) -> None:
        self.process.kill()
        self.process.wait()
        self.pending.unlink(missing_ok=True)


def _same_picture(piece: Path, frame: int, fps: Fraction, fresh: bytes) -> bool:
    """Compare a stored frame with a new drawing, ignoring compression noise."""
    import numpy as np
    from PIL import Image

    drawing = Image.open(io.BytesIO(fresh)).convert("RGB")
    # At half size or less, the video's coarser colour grid no longer makes a difference.
    width, height = (min(most, side // 2) // 10 * 10 for most, side in zip((320, 320), drawing.size, strict=True))
    if width < 10 or height < 10:
        return True
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(piece), "-vf",
                          f"select=eq(n\\,{frame}),scale={width}:{height}:flags=area+accurate_rnd+full_chroma_int:in_color_matrix=bt709,format=rgb24",
                          "-frames:v", "1", "-f", "rawvideo", "-"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60).stdout
    if len(raw) != width * height * 3:
        return False
    stored = np.frombuffer(raw, np.uint8).reshape(height, width, 3).astype(int)
    drawn = np.asarray(drawing.resize((width, height), Image.Resampling.BOX)).astype(int)
    blocks = np.abs(stored - drawn).reshape(height // 10, 10, width // 10, 10, 3).mean(axis=(1, 3))
    return bool(blocks.max() < 4)


def _join(pieces: list[Path], frames: list[int], fps: Fraction, target: Path) -> None:
    listing = target.with_suffix(f".{os.getpid()}.txt")
    pending = target.with_suffix(f".{os.getpid()}.tmp.mp4")
    rows = ["ffconcat version 1.0"]
    for piece, count in zip(pieces, frames, strict=True):
        rows += [f"file '{piece.name}'", f"duration {float(count / fps):.9f}"]
    listing.write_text("\n".join(rows) + "\n", encoding="utf-8")
    try:
        done = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
                               "-map", "0:v:0", "-c", "copy", "-movflags", "+faststart", str(pending)],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
        if done.returncode:
            raise SceneError(f"Could not join the drawn frames: {done.stderr.decode(errors='replace')[-300:]}")
        os.replace(pending, target)
    finally:
        listing.unlink(missing_ok=True)
        pending.unlink(missing_ok=True)


def scene_cuts(info: dict[str, Any], fps: Fraction, stem: str) -> list[dict[str, Any]]:
    """Frame ranges of the page's scenes, covering the whole page without gaps."""
    total = round(info["duration"] * fps)
    names = {0: stem}
    for scene in sorted(info["scenes"], key=lambda s: s["start"]):
        frame = round(Fraction(scene["start"]).limit_denominator(1_000_000) * fps)
        if 0 <= frame < total:
            names[frame] = scene["name"]
    starts = sorted(names)
    return [{"name": names[a], "first": a, "last": b} for a, b in zip(starts, [*starts[1:], total], strict=True)]


def build_scene(project_path: str | Path, scene: str | Path, *, fps: Fraction | float = 30, size: tuple[int, int] = (1920, 1080),
                scale: float = 1.0, crf: int = 16, deadline_sec: float = 7200.0,
                on_open: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Draw ``scene`` into one clip per scene. Returns clips, sound cues and what was reused.

    ``on_open`` sees the page's own description before any drawing, to stop early on mistakes.
    """
    started = time.monotonic()
    fps = Fraction(fps).limit_denominator(1001)
    scene = Path(scene).resolve()
    if size[0] % 2 or size[1] % 2 or round(size[0] * scale) % 2 or round(size[1] * scale) % 2:
        raise SceneError("Width and height must be even numbers.")
    if not scene.is_file():
        raise SceneError(f"scene not found: {scene}")
    cache = Path(project_path) / ".open_edit" / "scene_cache"
    cache.mkdir(parents=True, exist_ok=True)
    settings = json.dumps([VERSION, str(fps), size, scale, crf, find_chrome(), _hash(HELPER.read_text(encoding="utf-8"))[:12]])
    manifest_path = cache / f"page-{_hash(str(scene) + settings)[:24]}.json"
    old: dict[str, Any] = {}
    with suppress(OSError, ValueError):
        old = json.loads(manifest_path.read_text(encoding="utf-8"))
        with suppress(OSError):
            if all(_stamp(Path(p)) == s[:2] for p, s in old["files"].items()) and all(Path(c["path"]).is_file() for c in old["clips"]):
                if on_open is not None:
                    on_open(old["result"])
                return {**old["result"], "clips": old["clips"], "drawn_frames": 0, "elapsed_sec": round(time.monotonic() - started, 2)}

    progress.report("opening the scene", detail=scene.name)
    first_page = ScenePage(scene, size)
    pages: list[ScenePage] = [first_page]
    stop = threading.Event()
    lock = threading.Lock()
    failures: list[BaseException] = []
    try:
        info = first_page.info
        if on_open is not None:
            on_open(info)
        files = first_page.files()
        known = old.get("files", {})
        stamps: dict[str, list[Any]] = {}
        hashes: dict[str, str] = {}
        for address, path in files.items():
            stamp, before = _stamp(path), known.get(str(path))
            digest = before[2] if before and before[:2] == stamp else _hash(path.read_bytes())
            stamps[str(path)] = [*stamp, digest]
            hashes[address] = digest

        cuts = scene_cuts(info, fps, scene.stem)
        tasks: queue.Queue = queue.Queue()
        results: dict[tuple[int, int], Path] = {}
        total = cuts[-1]["last"]
        for number, cut in enumerate(cuts):
            for a in range(cut["first"], cut["last"], PIECE):
                tasks.put((number, a, min(a + PIECE, cut["last"])))
        count = {"done": 0, "drawn": 0, "notes": set()}
        checked: set[int] = set()

        def tell() -> None:
            progress.report("drawing scenes", done=count["done"], total=total,
                            detail=f"{count['drawn']} frames drawn, {count['done'] - count['drawn']} reused")

        def draw(page: ScenePage, prints: list[str], a: int, target: Path) -> None:
            encoder = _Encoder(target, fps, crf)
            try:
                last_print, picture = None, b""
                for offset, fingerprint in enumerate(prints):
                    if stop.is_set() or time.monotonic() - started > deadline_sec:
                        raise SceneError("Drawing was stopped.")
                    if fingerprint != last_print:
                        picture, last_print = page.draw(float((a + offset) / fps), scale=scale), fingerprint
                    encoder.add(picture)
                    if offset % 10 == 9:
                        with lock:
                            count["done"] += 10
                            count["drawn"] += 10
                            tell()
                encoder.finish()
                with lock:
                    count["done"] += len(prints) % 10
                    count["drawn"] += len(prints) % 10
            except BaseException:
                encoder.abandon()
                raise

        def work(page: ScenePage | None) -> None:
            try:
                if page is None:
                    page = ScenePage(scene, size)
                    with lock:
                        pages.append(page)
                page.learn(hashes)
                while not stop.is_set():
                    try:
                        number, a, b = tasks.get_nowait()
                    except queue.Empty:
                        return
                    prints = page.prints(a, b, float(fps))
                    piece = cache / f"{_hash(settings + '|'.join(prints))[:32]}.mp4"
                    usable = piece.is_file()
                    if usable:
                        with lock:
                            check = number not in checked
                            checked.add(number)
                        middle = (b - a) // 2
                        if check and not _same_picture(piece, middle, fps, page.draw(float((a + middle) / fps), scale=scale)):
                            usable = False  # something the page did not reveal has changed
                            with lock:
                                count["notes"].add(f"{cuts[number]['name']}: the picture changed without a visible reason, so it was drawn again.")
                                checked.discard(number)
                    if usable:
                        os.utime(piece)
                        with lock:
                            count["done"] += b - a
                            tell()
                    else:
                        draw(page, prints, a, piece)
                    results[number, a] = piece
                hidden = page.evaluate("__orca.unreadable||''")
                if hidden == "video":
                    count["notes"].add("The page contains a <video>. Put films on the timeline as a picture clip; inside a page they do not follow the time.")
            except BaseException as exc:
                stop.set()
                failures.append(exc)

        workers = worker_count(tasks.qsize())
        threads = [threading.Thread(target=work, args=(first_page if i == 0 else None,), daemon=True) for i in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if failures:
            raise failures[0]
    finally:
        stop.set()
        for page in pages:
            page.close()

    clips = []
    for number, cut in enumerate(cuts):
        starts = range(cut["first"], cut["last"], PIECE)
        pieces = [results[number, a] for a in starts]
        frames = [min(a + PIECE, cut["last"]) - a for a in starts]
        target = cache / f"clip-{_hash('|'.join(p.name for p in pieces))[:32]}.mp4"
        if not target.is_file():
            _join(pieces, frames, fps, target)
        clips.append({"path": str(target), "name": cut["name"], "at": float(cut["first"] / fps), "duration_sec": float((cut["last"] - cut["first"]) / fps)})
    result = {"scene": str(scene), "duration_sec": float(total / fps), "frames": total, "fps": float(fps), "cues": info["cues"],
              "scenes": len(cuts), "notes": sorted({*info.get("notes", []), *count["notes"]})}
    _write(manifest_path, {"files": stamps, "clips": clips, "result": result})
    return {**result, "clips": clips, "drawn_frames": count["drawn"], "elapsed_sec": round(time.monotonic() - started, 2)}


def clean_cache(project_path: str | Path, keep_days: float = 30.0) -> int:
    """Remove pieces that no build has used for a while. Returns the bytes freed."""
    cache, freed = Path(project_path) / ".open_edit" / "scene_cache", 0
    limit = time.time() - keep_days * 86400
    for path in cache.glob("*.mp4") if cache.is_dir() else ():
        with suppress(OSError):
            stat = path.stat()
            if stat.st_mtime < limit:
                path.unlink()
                freed += stat.st_size
    return freed
