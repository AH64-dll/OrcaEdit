"""The one-call workflow: describe a video, see it, build it, check it.

Everything here runs on tiny generated media. Tests that need FFmpeg or a
browser are skipped where those are missing.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from open_edit.kernel import jobs, progress
from open_edit.kernel.edit_graph_service import initialise_project, open_store
from open_edit.kernel.look import LookError, look
from open_edit.kernel.pillar_tools import describe_capability, dispatch_edit
from open_edit.kernel.timeline_sync import SpecError, sync_timeline
from open_edit.mcp import adapters, review_profile
from open_edit.render.cache import render_cache_key
from open_edit.render.scene_page import find_chrome

needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs FFmpeg")
needs_engine = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("melt")), reason="needs FFmpeg and MLT")
needs_browser = pytest.mark.skipif(find_chrome() is None or not shutil.which("ffmpeg"), reason="needs Chrome or Chromium")

BT709 = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, stdin=subprocess.DEVNULL)


def film(path: Path, seconds: float = 2, colour: str = "", size: str = "1920x1080", tags=BT709) -> Path:
    source = f"color=c={colour}:s={size}:r=30:d={seconds}" if colour else f"testsrc2=s={size}:r=30:d={seconds}"
    matrix = "bt709" if tags == BT709 else "bt601"
    ffmpeg("-f", "lavfi", "-i", source, "-vf", f"scale=out_color_matrix={matrix}:out_range=tv:flags=accurate_rnd+full_chroma_int,format=yuv420p",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-g", "30", *tags, str(path))
    return path


def tone(path: Path, seconds: float = 0.5) -> Path:
    ffmpeg("-f", "lavfi", "-i", f"sine=f=440:d={seconds}:r=48000", "-ac", "2", str(path))
    return path


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "مشروع أول"  # real folders have spaces and letters of every language
    folder.mkdir()
    initialise_project(folder)
    return folder


def call(project: Path, tool: str, **arguments):
    return asyncio.run(adapters.dispatch_mcp_tool(tool, arguments, project))


# --- one description, one timeline -------------------------------------------------


@needs_ffmpeg
def test_every_mistake_is_reported_at_once_with_a_suggestion(project: Path):
    tone(project / "click.wav")
    with pytest.raises(SpecError) as caught:
        sync_timeline(project, {"picture": "nothing.mp4", "sounds": [["clik", 1], {"file": "click.wav", "att": 2}], "base_dir": "."})
    text = str(caught.value)
    assert len(caught.value.problems) == 3
    assert "nothing.mp4" in text and "did you mean 'at'" in text and "did you mean 'click.wav'" in text
    assert open_store(project).graph_revision() == 0, "a wrong description must not change the project"


@needs_ffmpeg
def test_timeline_follows_the_description_and_only_differences_change(project: Path):
    film(project / "a.mp4", 2, size="320x180")
    film(project / "b.mp4", 2, "red", size="320x180")
    tone(project / "s.wav", 1.0)
    spec = {"picture": "a.mp4", "sounds": [["s.wav", 0], ["s.wav", 0.5, -6], ["s.wav", 1.0]]}
    first = sync_timeline(project, spec)
    assert (first["added"], first["removed"], first["duration_sec"]) == (4, 0, 2.0)
    assert first["tracks"] == 3, "overlapping sounds need two lanes, the third fits on the first"
    again = sync_timeline(project, spec)
    assert again["changed"] is False and again["unchanged"] == 4 and again["revision"] == first["revision"]

    spec["sounds"][1][2] = -9
    louder = sync_timeline(project, spec)
    assert (louder["added"], louder["removed"], louder["unchanged"]) == (1, 1, 3)
    other = sync_timeline(project, {**spec, "picture": "b.mp4"})
    assert (other["replaced"], other["unchanged"]) == (1, 3), "a new version of the same shot keeps its clip"

    store = open_store(project)
    store.history_step("undo", store.graph_revision())
    assert sync_timeline(project, {**spec, "picture": "a.mp4"})["changed"] is False, "one undo reverses one build"


@needs_ffmpeg
def test_clips_placed_by_hand_are_left_alone(project: Path):
    film(project / "a.mp4", 2, size="320x180")
    tone(project / "s.wav")
    placed = dispatch_edit("add_clip", {"path": "s.wav", "position_sec": 1, "gain_db": -3}, project)
    assert placed["status"] == "ok" and placed["track_id"] == "a1"
    result = sync_timeline(project, {"picture": "a.mp4"})
    assert result["removed"] == 0 and "a1" in result["warnings"][0]
    second = dispatch_edit("add_clip", {"path": "s.wav", "position_sec": 1.2}, project)
    assert second["track_id"] == "a2", "a sound that overlaps goes to a free track by itself"


@needs_ffmpeg
def test_the_documented_batch_edit_works_as_written(project: Path):
    film(project / "a.mp4", 2, size="320x180")
    sync_timeline(project, {"picture": "a.mp4"})
    state = call(project, "status")
    clip = state["clips"][0]
    assert (clip["name"], clip["start_sec"], clip["end_sec"]) == ("a.mp4", 0, 2)
    example = describe_capability("apply_studio_changes")["examples"][0]
    assert "changes" not in example
    params = {"expected_revision": state["revision"], "ops": [
        {"kind": "add_effect", "target_kind": "clip", "target_id": clip["clip_id"], "effect_type": "brightness", "params": {"value": 0.4}},
        {"kind": "set_caption", "caption_id": "c1", "cue": {"text": "Hello", "start_sec": 0.2, "end_sec": 1.5}}]}
    assert call(project, "edit_project", operation="apply_studio_changes", params=params)["status"] == "ok"
    assert call(project, "status")["clips"][0]["effects"] == ["brightness"]


@needs_ffmpeg
@pytest.mark.parametrize("extension", ["jpg", "png"])
def test_a_still_picture_can_be_shown_for_any_length(project: Path, extension: str):
    ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=320x180:d=0.04", "-frames:v", "1", str(project / f"p.{extension}"))
    with pytest.raises(SpecError, match="seconds to show"):
        sync_timeline(project, {"picture": f"p.{extension}"})
    assert sync_timeline(project, {"picture": {"file": f"p.{extension}", "out": 7}})["duration_sec"] == 7


# --- export ------------------------------------------------------------------------


def _picture_hash(path: Path) -> str:
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:v", "-c", "copy", "-bsf:v", "h264_mp4toannexb", "-f", "md5", "-"],
                          check=True, capture_output=True, text=True).stdout


def _middle_colour(path: Path) -> tuple[int, ...]:
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", "0.5", "-i", str(path), "-frames:v", "1", "-vf",
                          "crop=64:64,scale=1:1:flags=area+accurate_rnd+full_chroma_int:in_color_matrix=bt709,format=rgb24", "-f", "rawvideo", "-"],
                         check=True, capture_output=True).stdout
    return tuple(raw)


@needs_engine
def test_untouched_picture_is_copied_and_reuse_is_judged_the_same(project: Path):
    # One second stands still, so the check has something to say about the source.
    film(project / "move.mp4", 2)
    film(project / "still.mp4", 2, "0x336699")
    tone(project / "s.wav")
    spec = {"picture": ["move.mp4", "still.mp4"], "sounds": [["s.wav", 0.5, -6]]}
    made = call(project, "make_video", spec=spec, output="out/video.mp4", wait_sec=100)
    assert made["ok"], made
    assert made["picture"] == "copied without re-encoding" and made["duration_sec"] == 4
    ffmpeg("-f", "concat", "-safe", "0", "-i", str(_list(project, "move.mp4", "still.mp4")), "-c", "copy", str(project / "joined.mp4"))
    assert _picture_hash(project / "out/video.mp4") == _picture_hash(project / "joined.mp4"), "the picture must be the same data"
    assert any("stands still at 0:02" in note for note in made["check"]["notes"])
    again = call(project, "make_video", spec=spec, output="out/video.mp4", wait_sec=100)
    assert again["check"]["passed"] == made["check"]["passed"] is True
    assert again["check"]["notes"] == made["check"]["notes"]

    state = call(project, "status")
    assert state["last_export"]["up_to_date"] and Path(state["last_export"]["file"]) == project / "out/video.mp4"
    call(project, "make_video", spec={**spec, "sounds": []}, render=False, wait_sec=60)
    assert call(project, "status")["last_export"]["up_to_date"] is False


def _list(folder: Path, *names: str) -> Path:
    (folder / "list.txt").write_text("".join(f"file '{n}'\n" for n in names))
    return folder / "list.txt"


@needs_engine
def test_old_colour_standard_is_converted_not_relabelled(project: Path):
    film(project / "old.mp4", 1, "0xC83C28", tags=[w.replace("bt709", "smpte170m") for w in BT709])  # RGB 200, 60, 40
    made = call(project, "make_video", spec={"picture": "old.mp4"}, output="new.mp4", wait_sec=100)
    assert made["ok"], made
    assert "BT.601" in made["picture"], "the answer must say why the picture was encoded again"
    assert all(abs(a - b) <= 3 for a, b in zip(_middle_colour(project / "new.mp4"), (200, 60, 40), strict=True))


@needs_engine
def test_vertical_film_stays_vertical(project: Path):
    film(project / "tall.mp4", 1, size="360x640")
    made = call(project, "make_video", spec={"picture": "tall.mp4"}, output="tall-out.mp4", wait_sec=100)
    assert made["ok"], made
    assert made["size"] == [360, 640] and made["picture"] == "copied without re-encoding"


# --- animated scenes ---------------------------------------------------------------

PAGE = """<!doctype html><style>body{margin:0;background:#123;font:60px sans-serif;color:#fff}
.box{position:absolute;width:90px;height:90px;background:%(colour)s}</style>
<div id=one>First<div class=box id=a></div></div><div id=two>%(word)s<div class=box id=b></div></div>
<script>window.DURATION=2;window.SCENES=[{name:"one",start:0,dur:1},{name:"two",start:1,dur:1}];window.CUES=%(cues)s;
window.seek=t=>{one.style.display=t<1?"block":"none";two.style.display=t<1?"none":"block";a.style.left=t*100+"px";b.style.left=t*80+"px"}</script>"""


def page(folder: Path, word: str = "Second", colour: str = "#c33", cues: str = "[]") -> Path:
    path = folder / "scene.html"
    path.write_text(PAGE % {"word": word, "colour": colour, "cues": cues})
    return path


@needs_browser
def test_only_scenes_that_look_different_are_drawn_again(project: Path):
    from open_edit.render.scene_build import build_scene

    def build() -> int:
        return build_scene(project, project / "scene.html", size=(320, 180))["drawn_frames"]

    page(project)
    first = build_scene(project, project / "scene.html", size=(320, 180))
    assert [c["name"] for c in first["clips"]] == ["one", "two"] and first["drawn_frames"] == 60
    assert build() == 0
    page(project, word="Changed")
    assert build() == 30, "only the second scene shows this word"
    page(project, word="Changed", colour="#3c3")
    assert build() == 60, "both scenes show the box"
    (project / "scene.html").write_text((project / "scene.html").read_text() + "<!-- a note -->")
    assert build() == 0, "a change nobody can see costs nothing"


@needs_browser
def test_wrong_sound_name_stops_before_drawing(project: Path):
    from open_edit.kernel.make_video import compile_scenes, prepare

    page(project, cues='[[0.5,"no-such-sound",-3]]')
    with pytest.raises(SpecError, match="no-such-sound"):
        compile_scenes(project, prepare(project, {"picture": "scene.html"}, None))
    assert not list((project / ".open_edit" / "scene_cache").glob("*.mp4"))


@needs_browser
@needs_engine
def test_page_becomes_a_finished_video_with_its_sounds(project: Path):
    page(project, cues='[[0.5,"confirmation-1",-3]]')
    made = call(project, "make_video", spec={"picture": "scene.html", "size": [320, 180]}, output="page.mp4", wait_sec=100)
    assert made["ok"], made
    assert made["picture"] == "copied without re-encoding" and made["scenes"]["starts"] == [[0.0, "one"], [1.0, "two"]]
    assert made["check"]["sound"]["peak_db"] > -60, "the page's own sound must be in the mix"


@needs_browser
def test_a_page_without_time_says_what_to_add(project: Path):
    from open_edit.render.scene_page import SceneError, ScenePage

    (project / "plain.html").write_text("<h1>hello</h1>")
    with pytest.raises(SceneError, match="window.seek"):
        ScenePage(project / "plain.html", (320, 180))
    (project / "broken.html").write_text("<script>window.DURATION=1;window.seek=t=>0;missing()</script>")
    with pytest.raises(SceneError, match="missing is not defined"):
        ScenePage(project / "broken.html", (320, 180))


# --- looking -----------------------------------------------------------------------


@needs_ffmpeg
def test_look_shows_files_and_the_timeline(project: Path):
    from PIL import Image

    film(project / "a.mp4", 2, size="320x180")
    seen = look(project, source="a.mp4", frames=4)
    assert Image.open(io.BytesIO(Path(seen["image_path"]).read_bytes())).width > 600 and len(seen["shown"]) == 4
    with pytest.raises(LookError, match="no picture yet"):
        look(project)
    sync_timeline(project, {"picture": "a.mp4"})
    assert look(project, at=1.0)["shown"] == [1.0]
    with pytest.raises(LookError, match="outside the video"):
        look(project, at=99)
    with pytest.raises(LookError, match="did you mean 'a.mp4'"):
        look(project, source="aa.mp4")


@needs_browser
def test_look_sees_an_edit_to_the_page_at_once(project: Path):
    from open_edit.render.scene_page import WARM

    try:
        page(project)
        before = look(project, source="scene.html", scene="two", frames=1, size=[320, 180])
        page(project, colour="#3c3")
        after = look(project, source="scene.html", scene="two", frames=1, size=[320, 180])
        assert before["shown"] == after["shown"] == [1.5]
        assert Path(before["image_path"]).read_bytes() != Path(after["image_path"]).read_bytes()
    finally:
        WARM.close()


# --- jobs, connection, reference ---------------------------------------------------


@needs_engine
def test_work_goes_on_after_the_caller_is_gone(project: Path):
    film(project / "a.mp4", 1)
    code = ("import sys;from pathlib import Path;from open_edit.kernel import jobs;"
            "print(jobs.start(Path(sys.argv[1]),'make',{'spec':{'picture':'a.mp4'},'output':'late.mp4'}))")
    job_id = subprocess.run([sys.executable, "-c", code, str(project)], check=True, capture_output=True, text=True).stdout.strip()
    done = jobs.wait(project, job_id, 100)
    assert done["status"] == "succeeded", done
    assert (project / "late.mp4").is_file()


def test_stored_file_names_leave_room_for_windows_paths():
    """Windows allows 260 characters for a whole path; these names once took 180 of them."""
    long = render_cache_key("a" * 64, "1080p30_custom_1920x1080@30/1_q=standard_color=rec709-v1", "cuts=4|hyperframes=none|studio=" + "b" * 64)
    other = render_cache_key("a" * 64, "1080p30_custom_1920x1080@30/1_q=standard_color=rec709-v1", "cuts=5|hyperframes=none|studio=" + "b" * 64)
    assert len(long) <= 72 and long != other
    assert render_cache_key("graph", "final") == "graph_final"


@needs_ffmpeg
def test_progress_is_reported_in_any_folder(project: Path):
    target = progress.progress_file(project, "job-1")
    film(project / "a.mp4", 1)
    ffmpeg(*progress.ffmpeg_args("Exporting", 1, path=target), "-i", str(project / "a.mp4"), "-f", "null", "-")
    assert progress.read(project, "job-1")["percent"] > 90


def test_a_dead_worker_is_reported_on_every_system(project: Path):
    jobs.write(project, "make-dead", kind="make", args={}, status="running", created=time.time() - 60, pid=2**22 + 12344)
    assert jobs.read(project, "make-dead")["status"] == "failed"
    jobs.write(project, "make-other", kind="make", args={}, status="running", created=time.time() - 90000, pid=os.getpid())
    assert jobs.read(project, "make-other")["status"] == "failed", "another program with the same number is not the job"


@pytest.mark.skipif(os.name != "posix", reason="uses POSIX processes")
def test_a_running_worker_can_be_stopped(project: Path):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "make-live"], start_new_session=True)
    try:
        jobs.write(project, "make-live", kind="make", args={}, status="running", created=time.time(), pid=sleeper.pid)
        stopped = call(project, "cancel_render_job", job_id="make-live")
        assert stopped["status"] == "cancelled" and sleeper.wait(5) != 0
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


@needs_engine
@pytest.mark.skipif(os.name != "posix", reason="uses POSIX signals")
def test_a_shutdown_is_not_reported_as_cancelled_by_the_user(project: Path):
    film(project / "a.mp4", 3)
    job_id = jobs.start(project, "make", {"spec": {"picture": "a.mp4"}, "output": "x.mp4"})
    deadline = time.monotonic() + 20
    while not (now := jobs.read(project, job_id)).get("pid") and time.monotonic() < deadline:
        time.sleep(0.02)
    os.kill(now["pid"], 15)
    ended = jobs.wait(project, job_id, 20)
    assert ended["status"] == "failed" and "interrupted" in ended["error"]
    assert "interrupted" in call(project, "status")["last_failure"]["error"]


def test_child_programs_cannot_read_or_write_the_connection():
    code = ("import subprocess,sys;from open_edit.mcp.stdio_guard import isolate_stdio;i,o=isolate_stdio();"
            "stolen=subprocess.run(['cat'],capture_output=False,stdout=subprocess.PIPE).stdout;print('noise');sys.stdout.flush();"
            "o.write(i.readline()+repr(stolen));o.flush()")
    if not shutil.which("cat"):
        pytest.skip("needs cat")
    done = subprocess.run([sys.executable, "-c", code], input="message\n", capture_output=True, text=True, timeout=30)
    assert done.stdout == "message\nb''", done.stderr
    assert "noise" in done.stderr


def test_everything_listed_can_be_explained():
    listed = describe_capability()
    for name in listed["queries"] + listed["operations"] + listed["generators"] + listed["start_here"] + list(listed["reference"]):
        answer = describe_capability(name)
        assert answer["status"] == "ok" and (answer.get("documentation") or answer.get("parameters") is not None), name
    assert "new_position_sec" in describe_capability("move_clip")["parameters"]
    cue = describe_capability("set_caption")["parameters"]["cue"]
    assert "text: text" in cue and "start_sec: number" in cue and "style?: {" in cue, "a nested object must show its fields"
    assert "make_video" in describe_capability("make_vidoe")["error"]


def test_whole_video_tools_stay_out_of_review_first_connections(project: Path):
    assert [s["name"] for s in review_profile.schemas()] == ["query_project", "edit_project"]
    for name in ("make_video", "look", "status"):
        answer = asyncio.run(review_profile.dispatch(name, {}, project))
        assert answer["ok"] is False


def test_a_plain_folder_becomes_a_project_only_when_something_changes(tmp_path: Path):
    assert call(tmp_path, "status")["empty"] is True
    assert call(tmp_path, "look")["error_code"] == "empty_project"
    assert not (tmp_path / ".open_edit").exists()


# --- checks ------------------------------------------------------------------------


@needs_ffmpeg
def test_loudness_matches_the_reference_meter(tmp_path: Path):
    from open_edit.qc.loudness import measure_loudness

    ffmpeg("-f", "lavfi", "-i", "anoisesrc=d=12:c=pink:a=0.3:seed=3", "-af", "volume='if(lt(mod(t,4),2),1,0.05)':eval=frame", "-ar", "48000", "-ac", "2", str(tmp_path / "n.wav"))
    text = subprocess.run(["ffmpeg", "-nostdin", "-i", str(tmp_path / "n.wav"), "-af", "ebur128=framelog=quiet", "-f", "null", "-"], capture_output=True, text=True).stderr
    reference = float(text.rsplit("I:", 1)[1].split()[0])
    assert measure_loudness(tmp_path / "n.wav")["lufs"] == pytest.approx(reference, abs=0.15)


@needs_ffmpeg
def test_picture_scan_finds_black_and_still_parts_across_its_own_seams(tmp_path: Path):
    from open_edit.qc.picture_scan import failures, scan_picture

    parts = [film(tmp_path / "1.mp4", 5, size="320x180"), film(tmp_path / "2.mp4", 6, "black", size="320x180"), film(tmp_path / "3.mp4", 5, size="320x180")]
    ffmpeg("-f", "concat", "-safe", "0", "-i", str(_list(tmp_path, *(p.name for p in parts))), "-c", "copy", str(tmp_path / "all.mp4"))
    found = failures(scan_picture(tmp_path / "all.mp4", 16.0))
    assert [(round(s["start_sec"]), round(s["end_sec"])) for s in found["black_frames"]] == [(5, 11)]
    assert [(round(s["start_sec"]), round(s["end_sec"])) for s in found["frozen_frames"]] == [(5, 11)]


def test_job_answers_are_plain_json(project: Path):
    jobs.write(project, "make-x", kind="make", args={}, status="succeeded", result={"output": "a.mp4"}, created=1.0)
    json.dumps(call(project, "get_render_job", job_id="make-x"))
