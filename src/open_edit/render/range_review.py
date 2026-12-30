"""Bounded fallback for compositions the low-latency monitor cannot stream."""

from __future__ import annotations

import asyncio
import subprocess

from open_edit.kernel.edit_graph_service import open_store
from open_edit.kernel.render_jobs import RenderJobService
from open_edit.render.preview_cache import PreviewChunkCache
from open_edit.storage.edit_graph import GraphRevisionConflict


def parameters(plan, frames):
    n, d = plan["num"], plan["den"]
    runs = []
    for i in sorted(set(frames)):
        if runs and runs[-1][1] == i:
            runs[-1][1] += 1
        else:
            runs.append([i, i + 1])
    return dict(
        media="both",
        priority="interactive",
        fps_num=n,
        fps_den=d,
        chunk_frames=max(1, round(n / d)),
        monitor_size=[plan["width"], plan["height"]],
        ranges=[dict(start_sec=a * d / n, end_sec=b * d / n) for a, b in runs],
    )


def artifacts(root, revision, params, frames):
    store = open_store(root)
    current = store.graph_revision()
    if current != revision:
        raise GraphRevisionConflict(revision, current)
    from open_edit.ir.hash import compute_edit_graph_hash

    cache = PreviewChunkCache(root / ".open_edit/preview_chunks")
    manifest = cache.read_manifest()
    if (
        not manifest
        or manifest.graph_revision != revision
        or manifest.edit_graph_hash != compute_edit_graph_hash(store.read_snapshot()[1])
        or manifest.fps_num != params["fps_num"]
        or manifest.fps_den != params["fps_den"]
        or [manifest.profile.get(k) for k in ("width", "height")] != params["monitor_size"]
    ):
        return {}
    result = {}
    requested = set(frames)
    for c in manifest.chunks:
        if not any(c.start_frame <= i < c.end_frame for i in requested):
            continue
        if c.playback.status != "green" or not c.playback.current:
            return {}
        path = cache._validate_artifact_file(c.playback.current)
        if not path.resolve().is_relative_to(cache.root.resolve()):
            raise ValueError("Preview escaped the project cache")
        for i in requested:
            if c.start_frame <= i < c.end_frame:
                result[i] = (path, c.start_frame, c.end_frame)
    return result if requested == result.keys() else {}


async def ensure(root, revision, params, frames):
    found = artifacts(root, revision, params, frames)
    if found:
        return found
    service = RenderJobService()
    try:
        job = service.enqueue(root.name, root, "preview-chunks", expected_revision=revision, params=params)
        try:
            job = await asyncio.wait_for(service.wait(root, job.job_id), 25)
        except TimeoutError as exc:
            await service.cancel(root, job.job_id)
            raise ValueError("Range preview timed out. Retry with fewer frames.") from exc
        found = artifacts(root, revision, params, frames)
        if not found:
            raise ValueError(job.error or "Current range could not be composited")
        return found
    finally:
        await service.shutdown()


def capture(root, revision, plan, frames, raw, sound=None):
    params = parameters(plan, frames)
    sources = asyncio.run(ensure(root, revision, params, frames))
    n, d = plan["num"], plan["den"]
    pos = 0
    with raw.open("xb") as output:
        while pos < len(frames):
            frame = frames[pos]
            path, first, end = sources[frame]
            count = 1
            while pos + count < len(frames) and frames[pos + count] == frame + count and frame + count < end:
                count += 1
            args = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path)]
            trim = f"trim=start_frame={frame - first}:end_frame={frame - first + count},setpts=PTS-STARTPTS"
            subprocess.run(
                [*args, "-an", "-vf", trim, "-pix_fmt", "rgba", "-f", "rawvideo", "-"],
                stdin=subprocess.DEVNULL, check=True,
                timeout=8,
                stdout=output,
                stderr=subprocess.PIPE,
            )
            if sound is not None:
                start = round(frame * 48000 * d / n) - round(first * 48000 * d / n)
                length = round((frame + count) * 48000 * d / n) - round(frame * 48000 * d / n)
                with sound.open("ab") as pcm:
                    subprocess.run(
                        [
                            *args,
                            "-vn",
                            "-af",
                            f"aresample=48000,atrim=start_sample={start},apad,atrim=end_sample={length}",
                            "-ac",
                            "2",
                            "-f",
                            "s16le",
                            "-",
                        ],
                        stdin=subprocess.DEVNULL, check=True,
                        timeout=8,
                        stdout=pcm,
                        stderr=subprocess.PIPE,
                    )
            pos += count
    if raw.stat().st_size != plan["width"] * plan["height"] * 4 * len(frames):
        raise ValueError("Range preview returned incomplete video")
