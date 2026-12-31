"""One look at a picture for black and motionless stretches, remembered by content.

The same file used to be decoded up to three times per export (source baseline,
black check, freeze check). It is now decoded once, split over the processor's
cores, and the answer is stored under the file's content hash. An unchanged
picture is therefore checked once in its life.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from open_edit.kernel import small_files
from open_edit.qc.black_frames import (
    DEFAULT_BLACK_MIN_SEC,
    DEFAULT_BLACK_THRESHOLD,
    DEFAULT_PICTURE_BLACK_RATIO,
    _parse_blackdetect,
)
from open_edit.qc.frozen_frames import (
    DEFAULT_FREEZE_MIN_SEC,
    DEFAULT_FREEZE_NOISE_DB,
    DEFAULT_SCALE_HEIGHT,
    _parse_freezedetect,
)

VERSION = 1
EDGE_SEC = 0.2  # short stills are kept too, so stills that meet at a join can be found
_MIN_PART_SEC = 20.0

Span = dict[str, float]


def _span(start: float, end: float) -> Span:
    return {"start_sec": round(start, 4), "end_sec": round(end, 4), "duration_sec": round(end - start, 4)}


def _scan_part(path: str, start: float, length: float, timeout: float) -> tuple[list[Span], list[Span]]:
    chain = (
        f"scale=-2:{DEFAULT_SCALE_HEIGHT}:flags=fast_bilinear,"
        f"blackdetect=d=0.1:pix_th={DEFAULT_BLACK_THRESHOLD}:pic_th={DEFAULT_PICTURE_BLACK_RATIO},"
        f"freezedetect=n={DEFAULT_FREEZE_NOISE_DB}dB:d={EDGE_SEC}"
    )
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-threads", "2"]
    if start > 0:
        command += ["-ss", f"{start:.6f}"]
    command += ["-t", f"{length:.6f}", "-i", path, "-an", "-sn", "-vf", chain, "-f", "null", "-"]
    done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        raise RuntimeError((done.stderr or "ffmpeg failed").strip().splitlines()[-1])
    black = [_span(s.start_sec, s.end_sec) for s in _parse_blackdetect(done.stderr, base_offset=start)]
    still = [_span(s.start_sec, s.end_sec)
             for s in _parse_freezedetect(done.stderr, total_duration=length, base_offset=0.0)]
    return black, [_span(s["start_sec"] + start, s["end_sec"] + start) for s in still]


def _join(spans: list[Span], gap: float) -> tuple[list[Span], list[Span]]:
    """Merge spans that touch. Returns ``(merged, those made of several parts)``."""
    merged: list[Span] = []
    joined: list[int] = []
    for span in sorted(spans, key=lambda s: s["start_sec"]):
        if merged and span["start_sec"] - merged[-1]["end_sec"] <= gap:
            merged[-1] = _span(merged[-1]["start_sec"], max(merged[-1]["end_sec"], span["end_sec"]))
            if len(merged) - 1 not in joined:
                joined.append(len(merged) - 1)
        else:
            merged.append(dict(span))
    return merged, [merged[i] for i in joined]


def scan_picture(path: str | Path, duration: float, *, workers: int | None = None,
                 timeout: float = 900.0) -> dict[str, Any]:
    """Return ``{"black": [...], "still": [...]}`` in source seconds, stills from 0.2 s up."""
    path = str(path)
    count = max(1, min(workers or (os.cpu_count() or 2), int(duration // _MIN_PART_SEC) or 1))
    step = duration / count
    cuts = [(i * step, step if i < count - 1 else duration - i * step) for i in range(count)]
    with ThreadPoolExecutor(count) as pool:
        parts = list(pool.map(lambda cut: _scan_part(path, cut[0], cut[1], timeout), cuts))
    borders = [cut[0] for cut in cuts[1:]]
    out: dict[str, Any] = {"version": VERSION, "duration_sec": round(duration, 4)}
    for name, spans in (("black", [s for p in parts for s in p[0]]), ("still", [s for p in parts for s in p[1]])):
        # Only a border between two parts can split one stretch into two.
        plain = [s for s in spans if not any(abs(s["start_sec"] - b) < 0.06 or abs(s["end_sec"] - b) < 0.06 for b in borders)]
        edge = [s for s in spans if s not in plain]
        merged, joined = _join(edge, 0.06)
        for span in joined:
            if span["duration_sec"] >= DEFAULT_FREEZE_MIN_SEC and name == "still":
                # Two touching stills are one only if the picture is really the same across the border.
                start = max(0.0, span["start_sec"] - 0.3)
                _, sure = _scan_part(path, start, min(duration, span["end_sec"] + 0.3) - start, timeout)
                merged.remove(span)
                merged.extend(sure)
        out[name] = sorted([*plain, *merged], key=lambda s: s["start_sec"])
    return out


def cached_scan(asset_hash: str, path: str | Path, duration: float, cache_dir: str | Path, **options) -> dict[str, Any]:
    """``scan_picture`` once per content hash; later calls only read the stored answer."""
    store = Path(cache_dir) / "picture_scan" / f"{asset_hash}.json"
    try:
        known = json.loads(store.read_text(encoding="utf-8"))
        if known.get("version") == VERSION and known["duration_sec"] >= round(duration, 4) - 0.05:
            return known
    except (OSError, ValueError, KeyError, TypeError):
        pass
    result = scan_picture(path, duration, **options)
    try:
        store.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=store.parent, prefix=".scan-", delete=False, encoding="utf-8") as handle:
            json.dump(result, handle)
        small_files.replace(handle.name, store)
    except OSError:
        pass
    return result


def failures(scan: dict[str, Any], *, black_min: float = DEFAULT_BLACK_MIN_SEC,
             still_min: float = DEFAULT_FREEZE_MIN_SEC) -> dict[str, list[Span]]:
    """The stretches long enough to count, using the export check's limits."""
    return {"black_frames": [s for s in _merged(scan["black"]) if s["duration_sec"] >= black_min - 1e-3],
            "frozen_frames": [s for s in _merged(scan["still"]) if s["duration_sec"] >= still_min - 1e-3]}


def _merged(spans: list[Span]) -> list[Span]:
    """Overlapping finds are one find."""
    out: list[Span] = []
    for span in sorted(spans, key=lambda s: s["start_sec"]):
        if out and span["start_sec"] < out[-1]["end_sec"] - 1e-3:
            out[-1] = _span(out[-1]["start_sec"], max(out[-1]["end_sec"], span["end_sec"]))
        else:
            out.append(span)
    return out


def timeline_scan(pieces: list[tuple[float, float, float, dict[str, Any]]]) -> tuple[dict[str, Any], list[tuple[float, float]]]:
    """Place source scans on the timeline.

    ``pieces`` holds ``(position, source_in, source_out, scan)``. Also returns
    the windows around joins where two stills meet, which need a real look.
    """
    out: dict[str, Any] = {"version": VERSION, "black": [], "still": []}
    for position, first, last, scan in pieces:
        for name in ("black", "still"):
            for span in scan[name]:
                start, end = max(first, span["start_sec"]), min(last, span["end_sec"])
                if end - start > 1e-3:
                    out[name].append(_span(position + start - first, position + end - first))
    joins = [p[0] for p in pieces[1:]]
    doubtful = []
    for border in joins:
        before = [s for s in out["still"] if abs(s["end_sec"] - border) < 0.06]
        after = [s for s in out["still"] if abs(s["start_sec"] - border) < 0.06]
        if before and after and before[0]["duration_sec"] + after[0]["duration_sec"] >= DEFAULT_FREEZE_MIN_SEC:
            doubtful.append((before[0]["start_sec"], after[0]["end_sec"]))
    return out, doubtful
