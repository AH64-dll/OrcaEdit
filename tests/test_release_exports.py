"""Delivery, source preservation and revision checks with disposable media."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from open_edit.kernel import jobs
from open_edit.kernel.edit_graph_service import initialise_project, open_store
from open_edit.kernel.export_service import _project_snapshot
from open_edit.kernel.make_video import publish
from open_edit.kernel.render_jobs import RenderJobService
from open_edit.kernel.timeline_sync import SpecError, _state, sync_timeline
from open_edit.mcp.adapters import dispatch_mcp_tool
from open_edit.storage.assets import AssetStore

needs_engine = pytest.mark.skipif(not shutil.which("melt"), reason="needs MLT")


@pytest.fixture()
def project(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs FFmpeg")
    monkeypatch.setenv("ORCA_PREFERENCES_DIR", str(tmp_path / "prefs"))
    monkeypatch.setenv("OPEN_EDIT_RENDER_BACKEND", "cpu")
    root = tmp_path / "مشروع test"
    root.mkdir()
    initialise_project(root)
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:r=24:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=f=440:r=48000:d=2",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-colorspace",
            "bt709",
            "-c:a",
            "aac",
            str(root / "source.mp4"),
        ],
        check=True,
    )
    return root


def call(root, tool, **arguments):
    return asyncio.run(dispatch_mcp_tool(tool, arguments, root))


def probe(path):
    return json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=format_name:format_tags=major_brand:stream=codec_name,width,height,avg_frame_rate",
                "-of",
                "json",
                str(path),
            ]
        )
    )


def test_draft_checks_the_final_name_before_starting(project):
    media = project / "original-draft.mp4"
    (project / "source.mp4").rename(media)
    original = media.read_bytes()
    result = call(
        project,
        "make_video",
        spec={"picture": media.name},
        output="original.mp4",
        draft=True,
        wait_sec=60,
    )
    assert media.read_bytes() == original
    assert not result["ok"] and "source" in result["error"]
    assert not jobs.recent(project)
    assert not (project / ".open_edit" / "draft").exists()


@pytest.mark.parametrize("linked", [True, False])
def test_explicit_output_cannot_replace_imported_or_linked_media(project, linked):
    store = AssetStore(project / ".open_edit" / "assets")
    media = project / "source.mp4"
    original = media.read_bytes()
    if linked:
        store.link(str(media))
    else:
        store.ingest(str(media), transcribe=False)
    result = call(
        project, "trigger_render", mode="final", output_path=str(media), wait_sec=60
    )
    assert media.read_bytes() == original
    assert not result["ok"] and "source" in result["error"]
    assert not jobs.recent(project)


@pytest.mark.parametrize("extension", ["mp4", "mov", "mkv"])
def test_export_container_matches_requested_extension(project, extension):
    media = project / "source.mp4"
    output = project / f"export.{extension}"
    publish(media, output)
    info = probe(output)
    assert [s["codec_name"] for s in info["streams"]] == ["h264", "aac"]
    if extension == "mkv":
        assert "matroska" in info["format"]["format_name"]
    elif extension == "mov":
        assert info["format"]["tags"]["major_brand"].strip() == "qt"
    else:
        assert output.read_bytes() == media.read_bytes()


def test_failed_remux_preserves_existing_output(project):
    media = project / "bad.mp4"
    media.write_bytes(b"broken")
    target = project / "previous.mkv"
    target.write_bytes(b"previous")
    with pytest.raises((RuntimeError, ValueError)):
        publish(media, target)
    assert target.read_bytes() == b"previous"
    assert not list(project.glob("*.part*"))


def test_media_linked_during_export_is_protected(project):
    media = project / "source.mp4"
    original = media.read_bytes()
    cached = project / "render.mp4"
    cached.write_bytes(b"different")
    AssetStore(project / ".open_edit" / "assets").link(str(media))
    with pytest.raises(ValueError, match="source"):
        publish(cached, media, project=project)
    assert media.read_bytes() == original
    assert not list(project.glob("*.part*"))


@needs_engine
@pytest.mark.asyncio
async def test_pinned_worker_does_not_export_a_later_cut(project):
    before = sync_timeline(project, {"picture": "source.mp4"})
    service = RenderJobService()
    try:
        job = service.enqueue(
            project.name,
            project,
            "final",
            expected_revision=before["revision"],
            encoder_backend="cpu",
            params={"scale": "320x180"},
        )
        # The worker can only start when this coroutine yields.
        sync_timeline(project, {"picture": {"file": "source.mp4", "out": 1}})
        result = await service.wait(project, job.job_id)
        assert result.status == "failed" and "revision" in result.error.lower()
        assert result.output_path is None
    finally:
        await service.shutdown()


def test_same_clip_can_be_renamed_without_replacing_it(project):
    sync_timeline(project, {"picture": {"file": "source.mp4", "label": "First"}})
    clip = _project_snapshot(project)[1].tracks[0].clips[0]
    changed = {"picture": {"file": "source.mp4", "label": "Second"}}
    assert sync_timeline(project, changed)["changed"]
    updated = _project_snapshot(project)[1].tracks[0].clips[0]
    assert updated.clip_id == clip.clip_id and updated.label == "Second"
    assert not sync_timeline(project, changed)["changed"]


def test_picture_audio_changes_are_explicit_and_reversible(project):
    original = {
        "picture": {
            "file": "source.mp4",
            "gain_db": -7,
            "fade_in": 0.2,
            "fade_out": 0.3,
        }
    }
    sync_timeline(project, original)
    clip = _project_snapshot(project)[1].tracks[0].clips[0]
    assert _state(clip) == (-7, 0.2, 0.3)
    changed = {"picture": {"file": "source.mp4", "gain_db": -5, "fade_in": 0}}
    report = sync_timeline(project, changed)
    assert report["audio_updated"] == 1 and report["unchanged"] == 0
    updated = _project_snapshot(project)[1].tracks[0].clips[0]
    assert clip.clip_id == updated.clip_id and _state(updated) == (-5, 0, 0.3)
    assert not sync_timeline(project, changed)["changed"]
    assert not sync_timeline(project, {"picture": "source.mp4"})["changed"]
    open_store(project).history_step("undo", report["revision"])
    assert _state(_project_snapshot(project)[1].tracks[0].clips[0]) == (-7, 0.2, 0.3)


@pytest.mark.parametrize("key", ["base_dir", "sound_dir", "output"])
def test_invalid_spec_paths_do_not_change_the_project(project, key):
    with pytest.raises(SpecError, match=key):
        sync_timeline(project, {"picture": "source.mp4", key: ["invalid"]})
    assert open_store(project).graph_revision() == 0


def test_nullable_defaults_and_invalid_fade(project):
    with pytest.raises(SpecError, match="fade_out"):
        sync_timeline(project, {"picture": {"file": "source.mp4", "fade_out": -2}})
    assert sync_timeline(
        project, {"picture": {"file": "source.mp4", "in": None, "gain_db": None}}
    )["ok"]


@needs_engine
def test_draft_size_and_rate_describe_the_actual_file(project):
    result = call(
        project,
        "make_video",
        spec={"picture": "source.mp4", "size": [322, 182]},
        output="movie.mp4",
        draft=True,
        wait_sec=60,
    )
    assert result["ok"], result
    video = probe(project / "movie-draft.mp4")["streams"][0]
    assert result["size"] == [video["width"], video["height"]]
    assert all(n % 2 == 0 for n in result["size"])
    assert result["fps"] == 12 and video["avg_frame_rate"] == "12/1"
    assert not (project / "movie.mp4").exists()
    assert open_store(project).graph_revision() == 0


@needs_engine
def test_async_job_reports_destination_failure(project):
    sync_timeline(project, {"picture": "source.mp4"})
    (project / "obstacle").write_text("not a directory")
    result = call(
        project,
        "trigger_render",
        mode="final",
        scale="320x180",
        encoder="cpu",
        output_path="obstacle/result.mp4",
        wait_sec=0,
    )
    if result.get("ok"):
        result = call(project, "get_render_job", job_id=result["job_id"], wait_sec=60)
    assert not result["ok"] and result.get("error"), result
    status = call(project, "status")
    assert "last_export" not in status and "last_failure" in status


@needs_engine
def test_async_job_reports_the_delivered_file_and_notices_removal(project):
    sync_timeline(project, {"picture": "source.mp4"})
    target = project / "delivered.mp4"
    queued = call(
        project,
        "trigger_render",
        mode="final",
        scale="320x180",
        encoder="cpu",
        output_path=target.name,
        wait_sec=0,
    )
    assert queued["ok"], queued
    done = call(
        project,
        "get_render_job",
        job_id=queued["job_id"],
        wait_sec=60,
        include_details=True,
    )
    assert (
        done["ok"] and done["status"] == "succeeded" and done["saved_to"] == str(target)
    )
    assert done["job_id"] == queued["job_id"] and done["qc_report"]
    assert target.is_file() and call(project, "status")["last_export"]["up_to_date"]
    target.unlink()
    status = call(project, "status")
    assert (
        status["last_export"]["file_missing"]
        and not status["last_export"]["up_to_date"]
    )


def test_completed_workers_are_collected_without_further_requests(project):
    job = jobs.start(
        project, "make", {"spec": {"picture": "source.mp4"}, "render": False}
    )
    assert jobs.wait(project, job, 60)["status"] == "succeeded"
    deadline = time.monotonic() + 5
    while job in jobs._CHILDREN and time.monotonic() < deadline:
        time.sleep(0.02)
    assert job not in jobs._CHILDREN


@pytest.mark.skipif(sys.platform != "linux", reason="Linux installation layout")
def test_direct_mcp_process_finds_installed_components(tmp_path, monkeypatch):
    from open_edit.render.monitor_review import monitor_executable
    from open_edit.runtime import activate

    monkeypatch.setattr(sys, "prefix", str(tmp_path / ".venv"))
    monkeypatch.delenv("ORCA_MONITOR_EXE", raising=False)
    folders = {
        "OPEN_EDIT_DIFFUSION_WORKER_DIR": "worker",
        "OPEN_EDIT_DIFFUSION_BROWSER_DIR": "browser",
        "PLAYWRIGHT_BROWSERS_PATH": "browsers",
    }
    for name, folder in folders.items():
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
        (tmp_path / ".runtime" / folder).mkdir(parents=True)
    activate()
    for name, folder in folders.items():
        assert Path(os.environ[name]) == tmp_path / ".runtime" / folder
    assert monitor_executable() == tmp_path / "native/target/release/orca-editor"
    monkeypatch.setenv("ORCA_MONITOR_EXE", "/custom/monitor")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/custom/browsers")
    activate()
    assert monitor_executable() == Path("/custom/monitor")
    assert os.environ["PLAYWRIGHT_BROWSERS_PATH"] == "/custom/browsers"
