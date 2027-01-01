"""Tests for Rust WGSL GPU color-grading, GPU caption offload, and direct FFmpeg live audio."""
from __future__ import annotations

import json
import subprocess as sp
import sys
from pathlib import Path

import pytest

from open_edit.desktop import Session, commit_studio
from open_edit.ir.types import Effect
from open_edit.render import live_start
from open_edit.render.live_monitor import _extract_gpu_grade

pytestmark = pytest.mark.skipif(sys.platform not in ("win32", "linux"), reason="Desktop live monitor pipeline")


def _make_clip(path, color: str, tone: int, dur: float = 2.0):
    sp.run(
        [
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", f"color={color}:s=640x360:r=30:d={dur}",
            "-f", "lavfi", "-i", f"sine={tone}:sample_rate=48000:d={dur}",
            "-c:v", "libx264", "-colorspace", "bt709", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ac", "2", str(path),
        ],
        check=True,
    )


def test_extract_gpu_grade_handles_colorbalance_and_rejects_curves():
    grade = _extract_gpu_grade([
        Effect(effect_id="e1", effect_type="brightness", params={"value": 0.8}),
        Effect(effect_id="e2", effect_type="colorbalance", params={"rs": 0.05, "bm": -0.04, "gh": 0.03}),
    ])
    assert grade is not None
    assert abs(grade["brightness"] - 0.8) < 1e-5
    assert abs(grade["rs"] - 0.05) < 1e-5
    assert abs(grade["bm"] + 0.04) < 1e-5
    assert abs(grade["gh"] - 0.03) < 1e-5

    # Curves require CPU filtergraph -> must not be partially offloaded.
    assert _extract_gpu_grade([
        Effect(effect_id="e3", effect_type="grade_curves", params={"master": "0/0 0.5/0.6 1/1"}),
    ]) is None


def _recipe(plan):
    """What live_start.py is told to do: these timelines have more than one clip or a gap."""
    return json.loads(Path(plan["args_after"][0]).read_text(encoding="utf-8"))


def _filters(plan):
    recipe = _recipe(plan)
    return " ".join(live_start.picture_args(recipe, 0, recipe["total"]))


@pytest.mark.asyncio
async def test_gpu_shader_offloads_grade_and_captions(tmp_path):
    root = tmp_path / "gpu-live"
    _make_clip(tmp_path / "shot.mp4", "red", 440, dur=2.0)
    s = Session()
    try:
        await s.request({"action": "new", "path": root})
        item = (await s.request({"action": "import", "paths": [str(tmp_path / "shot.mp4")]}))["project"]["assets"][0]
        proj = (await s.request({"action": "append", "revision": 0, "id": item["id"]}))["project"]
        clip_id = proj["tracks"][0]["clips"][0]["id"]

        committed = commit_studio(
            root,
            expected_revision=1,
            changes=[],
            ops=[
                {
                    "kind": "add_effect",
                    "target_kind": "clip",
                    "target_id": clip_id,
                    "effect_type": "brightness",
                    "params": {"value": 0.72},
                },
                {
                    "kind": "add_effect",
                    "target_kind": "clip",
                    "target_id": clip_id,
                    "effect_type": "color_grade",
                    "params": {"contrast": 1.12, "gamma": 1.05, "saturation": 1.18},
                },
            ],
            label="Grade clip",
        )
        cap_res = await s.request({"action": "studio_caption", "text": "GPU Live", "time": 0.25, "revision": committed["graph_revision"]})
        rev = cap_res["project"]["revision"]
        res = await s.request({"action": "preview", "revision": rev, "live": True})
        plan = res["live"]

        # GPU grade schedule extracted for frames 0..60.
        assert "gpu_grades" in plan
        grade = plan["gpu_grades"][0]
        assert (grade["first"], grade["end"]) == (0, 60)
        assert abs(grade["brightness"] - 0.72) < 1e-5
        assert abs(grade["contrast"] - 1.12) < 1e-5
        assert abs(grade["gamma"] - 1.05) < 1e-5
        assert abs(grade["saturation"] - 1.18) < 1e-5

        # FFmpeg live stream skips CPU lutyuv/eq and caption overlay baking!
        ff = plan["ffmpeg_live"]
        assert ff["pix_fmt"] == "nv12"
        assert ff["captions_baked"] is False
        fc = _filters(ff)
        assert "lutyuv=" not in fc
        assert "eq=" not in fc
        assert "overlay" not in fc

        # Direct FFmpeg audio plan present (bypasses melt startup).
        assert "ffmpeg_audio" in plan
        assert plan["ffmpeg_audio"]["bin"] == ff["bin"]
        assert _recipe(plan["ffmpeg_audio"])["kind"] == "sound"
    finally:
        await s.service.shutdown()


@pytest.mark.asyncio
async def test_gpu_shader_env_toggle_and_multiclip_spans(tmp_path, monkeypatch):
    root = tmp_path / "gpu-multi"
    _make_clip(tmp_path / "a.mp4", "red", 330, dur=1.0)
    _make_clip(tmp_path / "b.mp4", "blue", 520, dur=1.0)
    s = Session()
    try:
        await s.request({"action": "new", "path": root})
        assets = (await s.request({"action": "import", "paths": [str(tmp_path / "a.mp4"), str(tmp_path / "b.mp4")]}))["project"]["assets"]
        by_name = {a["name"]: a["id"] for a in assets}
        await s.request({"action": "append", "revision": 0, "id": by_name["a.mp4"]})
        proj = (await s.request({"action": "append", "revision": 1, "id": by_name["b.mp4"]}))["project"]
        c0, c1 = proj["tracks"][0]["clips"][0]["id"], proj["tracks"][0]["clips"][1]["id"]

        committed = commit_studio(
            root,
            expected_revision=2,
            changes=[],
            ops=[
                {
                    "kind": "add_effect",
                    "target_kind": "clip",
                    "target_id": c0,
                    "effect_type": "brightness",
                    "params": {"value": 0.65},
                },
                {
                    "kind": "add_effect",
                    "target_kind": "clip",
                    "target_id": c1,
                    "effect_type": "saturation",
                    "params": {"value": 1.4},
                },
            ],
            label="Two grades",
        )
        rev = committed["graph_revision"]
        res = await s.request({"action": "preview", "revision": rev, "live": True})
        spans = res["live"]["gpu_grades"]
        assert len(spans) == 2
        assert (spans[0]["first"], spans[0]["end"]) == (0, 30)
        assert abs(spans[0]["brightness"] - 0.65) < 1e-5
        assert (spans[1]["first"], spans[1]["end"]) == (30, 60)
        assert abs(spans[1]["saturation"] - 1.4) < 1e-5

        # Env flag cleanly disables GPU shader offload and falls back to FFmpeg CPU filters.
        monkeypatch.setenv("ORCA_LIVE_GPU_SHADER", "0")
        res2 = await s.request({"action": "preview", "revision": rev, "live": True})
        assert "gpu_grades" not in res2["live"]
        fc = _filters(res2["live"]["ffmpeg_live"])
        assert "lutyuv=" in fc and "eq=saturation=" in fc
    finally:
        await s.service.shutdown()


def test_grade_order_and_clipping_preserved():
    grade = Effect(effect_id="first", effect_type="color_grade", params={"contrast": 1.3})
    light = Effect(effect_id="second", effect_type="brightness", params={"value":.8})
    assert _extract_gpu_grade([light,grade])
    assert _extract_gpu_grade([grade,light]) is None
    assert _extract_gpu_grade([light,light]) is None


def test_live_and_export_caption_rasters_identical(tmp_path):
    from PIL import Image
    from open_edit.ir.captions import CaptionCue
    from open_edit.render.captions import monitor_mask, caption_image
    from pathlib import Path
    cue = CaptionCue(text="ORCA • اختبار",start_sec=0,end_sec=2)
    path, box = monitor_mask(tmp_path,cue,640,360,tmp_path)
    with Image.open(caption_image(tmp_path,cue,640,360)) as im:
        assert box==im.getchannel("A").getbbox()
        assert Path(path).read_bytes() == im.crop(box).tobytes("raw","BGRA")
