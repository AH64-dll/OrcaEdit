"""The live preview starts at any moment and shows exactly what a full run shows there."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from array import array
from pathlib import Path
from xml.etree import ElementTree

import pytest

from open_edit.render import live_start
from open_edit.render.direct_video import _build_overlay_graph
from open_edit.render.pipe_builder import OverlayClip, frame_window, overlay_filter_chain

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")
W, H = 160, 90
FRAME = W * H * 3 // 2
STARTER = Path(live_start.__file__)


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)], check=True)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    folder = tmp_path_factory.mktemp("media")
    x264 = ("-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p")
    for name, rate, group in (("a30", "30", 60), ("ntsc", "30000/1001", 48), ("b25", "25", 50)):
        ffmpeg("-f", "lavfi", "-i", f"testsrc2=s={W}x{H}:r={rate}:d=12", "-f", "lavfi", "-i", "aevalsrc=0.3*sin(2*PI*(200+30*t)*t):d=12:s=48000",
               *x264, "-g", group, "-bf", 2, "-c:a", "aac", folder / f"{name}.mp4")
    # A phone recording: the time between pictures is uneven.
    ffmpeg("-i", folder / "a30.mp4", "-an", "-vf", "select='not(eq(mod(n,7),3))',setpts=PTS+0.006*mod(N\\,3)/TB", "-fps_mode", "vfr", *x264, folder / "phone.mp4")
    ffmpeg("-f", "lavfi", "-i", f"color=c=orange:s={W}x{H}", "-frames:v", 1, folder / "still.png")
    return folder


def clip(path, frames, in_sec=0.0, *, first=None, still=False, chain=()):
    return {"kind": "clip", "frames": frames, "path": str(path), "still": still, "exact": first is not None, "first": first,
            "in_sec": in_sec, "cuda": False, "chain": ["setsar=1", "format=yuv420p", *chain]}


def picture(segments, layers=(), fps=(30, 1), after=()):
    return {"kind": "picture", "bin": shutil.which("ffmpeg"), "fps": list(fps), "size": [W, H], "total": sum(s["frames"] for s in segments),
            "segments": segments, "after": list(after), "layers": list(layers)}


def run(recipe, start, folder, size=None):
    path = folder / f"recipe-{abs(hash(json.dumps(recipe)))}.json"
    path.write_text(json.dumps(recipe))
    process = subprocess.Popen([sys.executable, "-I", "-S", str(STARTER), str(path), str(start), "pipe:1"], stdout=subprocess.PIPE)
    data = process.stdout.read(size) if size else process.stdout.read()
    process.stdout.close()
    assert process.wait(10) == 0
    return data


def pictures(recipe, start, folder, count=None):
    data = run(recipe, start, folder, count and count * FRAME)
    assert len(data) % FRAME == 0
    return [data[i:i + FRAME] for i in range(0, len(data), FRAME)]


def upper_video(path, first, stop, position, in_sec=0.0, frames=None):
    return {"path": str(path), "first": first, "stop": stop, "shown": frame_window(first, stop, 30), "still": False, "at": [0, 0],
            "frames": frames, "in_sec": in_sec, "position_sec": position, "duration_sec": (stop - first) / 30,
            "chain": f"fps=30,scale={W // 2}:{H // 2},format=yuv420p"}


@pytest.mark.parametrize("case", ["cuts", "ntsc", "layers"])
def test_every_start_shows_the_same_pictures(case, media, tmp_path):
    if case == "cuts":
        recipe = picture([clip(media / "a30.mp4", 40, 1.5, first=45), {"kind": "gap", "frames": 7}, clip(media / "b25.mp4", 50, 2.2),
                          clip(media / "still.png", 20, still=True), clip(media / "a30.mp4", 60, 8, first=240, chain=["eq=contrast=1.3"])],
                         after=["format=yuv420p", "eq=brightness=0.05"])
    elif case == "ntsc":
        recipe = picture([clip(media / "ntsc.mp4", 70, first=100), clip(media / "ntsc.mp4", 71, first=31), clip(media / "ntsc.mp4", 40, first=211)], fps=(30000, 1001))
    else:
        recipe = picture([clip(media / "a30.mp4", 90, first=10), clip(media / "a30.mp4", 90, first=150)],
                         [upper_video(media / "b25.mp4", 20, 140, 20 / 30, 1.3),
                          {"path": str(media / "still.png"), "first": 60, "stop": 100, "shown": "gte(n,60)*lt(n,100)", "still": True, "at": [10, 12],
                           "chain": "scale=20:10,format=yuva420p"}])
    whole = pictures(recipe, 0, tmp_path)
    assert len(whole) == recipe["total"]
    assert len(set(whole)) > recipe["total"] // 2  # the test film really moves
    for start in (1, 29, 39, 40, 46, 47, 61, 96, 99, 100, 117, 140, recipe["total"] - 1):
        rest = pictures(recipe, start, tmp_path)
        assert len(rest) == recipe["total"] - start
        assert [start + i for i, frame in enumerate(rest) if frame != whole[start + i]] == []


def test_uneven_phone_recording_stays_in_time(media, tmp_path):
    recipe = picture([clip(media / "phone.mp4", 120, 1.0), clip(media / "phone.mp4", 100, 6.4)])
    whole = pictures(recipe, 0, tmp_path)
    for start in (17, 44, 101, 119, 150):
        rest = pictures(recipe, start, tmp_path)
        assert len(rest) == recipe["total"] - start
        # Which of two neighbouring pictures is taken may differ, by one frame at most.
        assert all(frame in whole[max(0, start + i - 1):start + i + 2] for i, frame in enumerate(rest))


def test_source_that_ends_early_does_not_shift_the_rest(media, tmp_path):
    recipe = picture([clip(media / "a30.mp4", 60, first=330), clip(media / "a30.mp4", 30, first=90)])  # 30 pictures left, 60 asked
    alone = pictures(picture([clip(media / "a30.mp4", 30, first=90)]), 0, tmp_path)
    assert pictures(recipe, 0, tmp_path)[60:] == alone
    assert pictures(recipe, 60, tmp_path) == alone


def test_many_cuts_open_a_few_clips_at_a_time(media, tmp_path):
    segments = [clip(media / "a30.mp4", 6, first=i * 5) for i in range(70)]
    recipe = picture(segments)
    parts = list(live_start.windows(recipe, 0))
    assert parts[0][0] == 0 and parts[-1][1] == recipe["total"]
    assert all(a[1] == b[0] for a, b in zip(parts, parts[1:]))
    assert all(live_start.picture_args(recipe, a, b).count("-i") <= live_start.MAX_INPUTS + 1 for a, b in parts)
    whole = pictures(recipe, 0, tmp_path)
    source = pictures(picture([clip(media / "a30.mp4", 360, first=0)]), 0, tmp_path)
    assert whole == [source[i * 5 + k] for i in range(70) for k in range(6)]


@pytest.fixture(scope="module")
def grey_steps(tmp_path_factory):
    """A film whose brightness tells the number of the picture."""
    path = tmp_path_factory.mktemp("steps") / "steps.mkv"
    ffmpeg("-f", "lavfi", "-i", f"color=c=black:s={W}x{H}:r=30:d=1.4", "-vf", "format=yuv420p,geq=lum='60+N*4':cb=128:cr=128", "-c:v", "ffv1", path)
    return path


@pytest.mark.parametrize("way", ["export", "rendered preview", "live"])
def test_upper_video_is_on_every_frame_of_its_window(way, grey_steps, tmp_path):
    # Once it was missing from most of them: FFmpeg also asked the layer's own frame counter.
    wrong = {}
    for first in (0, 1, 4, 29, 47, 123):
        for bounds in (None, (10, 40)):
            count, total = 30, first + 45
            layer = OverlayClip(position_sec=first / 30, duration_sec=count / 30, media_path=grey_steps, alpha=False,
                                in_point_sec=0 if bounds is None else 10 / 30, half_open=bounds is not None)
            shift = 0 if bounds is None else 10
            base = ["-f", "lavfi", "-i", f"color=c=black:s={W}x{H}:r=30:d={total / 30},format=yuv420p,setparams=range=tv:colorspace=bt709"]
            if way == "live":
                from open_edit.render.live_monitor import _live_layers

                recipe = picture([{"kind": "gap", "frames": total}], _live_layers([layer], live_start.Fraction(30), W, H))
                data = b"".join(pictures(recipe, 0, tmp_path))
            else:
                if way == "export":
                    inputs, chain, _ = _build_overlay_graph([layer], live_start.Fraction(30), W, H, first_input=1, base_label="[0:v]")
                else:
                    inputs, chain = ["-i", str(grey_steps)], overlay_filter_chain([layer], W, H, first_overlay_input=1, fps=30)
                data = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *base, *inputs, "-filter_complex", ";".join(chain), "-map", "[vout]",
                                       "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"], check=True, capture_output=True).stdout
            seen = [data[i + W * H // 2 + W // 2] for i in range(0, len(data), FRAME)]
            shown = [None if value < 40 else round((value - 60) / 4) for value in seen]
            expected = [None] * first + [shift + k for k in range(count)] + [None] * (total - first - count)
            if shown != expected:
                wrong[first, bounds] = [(i, a, b) for i, (a, b) in enumerate(zip(shown, expected)) if a != b][:4]
    assert not wrong


def test_a_cut_in_the_middle_of_a_frame_moves_nothing(media):
    """25 pictures a second and cuts every 1.5 s: half of the cuts fall between two pictures."""
    from open_edit.ir.types import Clip, Timeline, Track
    from open_edit.render.direct_video import _plan_direct_audio, _plan_direct_segments
    from open_edit.render.emitter import EmitterConfig, emit_timeline
    from open_edit.render.profiles import RenderProfile

    profile = RenderProfile(name="test", width=W, height=H, frame_rate_num=25, frame_rate_den=1)
    clips = [Clip(clip_id=f"k{i}", asset_hash="a", track_id="v1", track_kind="video", position_sec=i * 1.5, in_point_sec=i * 2.9 + 0.1, out_point_sec=i * 2.9 + 1.6) for i in range(7)]
    timeline = Timeline(tracks=[Track(track_id="v1", kind="video", clips=clips)], duration_sec=10.5)
    assert any(round((c.position_sec + c.out_point_sec - c.in_point_sec) * 25) > round((c.position_sec + 1.5) * 25) for c in clips)
    paths = {"a": str(media / "a30.mp4")}
    total = round(10.5 * 25)
    segments, _filters, _fps, frames, count = _plan_direct_segments(timeline, paths, profile)
    assert count == 7 and frames == total == sum(s["frames"] for s in segments)
    sound = _plan_direct_audio(timeline, paths, live_start.Fraction(25), total)
    assert round(sum(p["dur"] for p in sound["tracks"][0]) * 25) == total
    document = ElementTree.fromstring(emit_timeline(timeline, EmitterConfig(profile={"width": W, "height": H, "frame_rate_num": 25, "frame_rate_den": 1}), paths).encode())
    entries = [e for e in document.iter("entry") if e.get("producer") == "producer_a"]
    assert sum(int(e.get("out")) - int(e.get("in")) + 1 for e in entries) == total


def samples(data):
    values = array("h")
    values.frombytes(data)
    return values


def test_sound_starts_anywhere_and_fades_keep_their_time(media, tmp_path):
    def piece(first, seconds, in_sec, *filters):
        return {"path": str(media / "a30.mp4"), "first": first, "samples": round(seconds * 48000), "in_sec": in_sec, "filters": list(filters)}

    recipe = {"kind": "sound", "bin": shutil.which("ffmpeg"), "total": 48000 * 6,
              "pieces": [piece(0, 2, 1), piece(96000, 2.5, 5, "volume=0.5"), piece(48000, 4, 3, "afade=t=out:st=1:d=3"), piece(230000, 1, 9)]}
    whole = samples(run(recipe, 0, tmp_path))
    assert len(whole) == recipe["total"] * 2 and max(whole) > 3000
    for start in (0.37, 1.0, 2.6, 4.2, 5.95):
        part = samples(run(recipe, start, tmp_path))
        at = round(start * 48000)
        assert len(part) == (recipe["total"] - at) * 2
        assert max(abs(x - y) for x, y in zip(part, whole[at * 2:])) <= 8
    # The review tool writes a file of a given length instead.
    path = next(tmp_path.glob("recipe-*.json"))
    subprocess.run([sys.executable, "-I", "-S", str(STARTER), str(path), "1.0", "-t", "0.5", str(tmp_path / "cut.pcm")], check=True)
    cut = samples((tmp_path / "cut.pcm").read_bytes())
    assert len(cut) == 48000 and max(abs(x - y) for x, y in zip(cut, whole[96000:])) <= 8


def children(pid):
    found = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
    return [int(p) for p in found]


@pytest.mark.skipif(sys.platform != "linux", reason="counts processes the Linux way")
def test_stopping_the_preview_leaves_nothing_running(media, tmp_path):
    recipe = picture([clip(media / "a30.mp4", 150, first=i) for i in range(12)])
    path = tmp_path / "recipe.json"
    path.write_text(json.dumps(recipe))
    process = subprocess.Popen([sys.executable, "-I", "-S", str(STARTER), str(path), "0", "pipe:1"], stdout=subprocess.PIPE)
    assert len(process.stdout.read(FRAME * 100)) == FRAME * 100
    started = children(process.pid)
    assert started
    process.kill()  # what the app does when the playhead moves
    process.stdout.close()
    process.wait()

    def running(pid):
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False

    deadline = time.time() + 5
    while any(map(running, started)) and time.time() < deadline:
        time.sleep(0.05)
    assert not any(map(running, started))
