"""Guards, two real cuts, and source preview invalidation on Windows and Linux."""
import asyncio, json, subprocess as sp
from pathlib import Path
from types import SimpleNamespace
import sys
import pytest
from open_edit.desktop import Session, commit_studio
from open_edit.kernel.export_service import _project_snapshot
from open_edit.render.direct_video import _segments, source_preview
from open_edit.render.profiles import RenderProfile
from open_edit.render.encoder import select_encoder
from open_edit.storage.edit_graph import GraphRevisionConflict


pytestmark = pytest.mark.skipif(sys.platform not in ('win32', 'linux'), reason='Desktop monitor and encoding paths')

def make(path, color, tone):
    sp.run(["ffmpeg","-v","error","-f","lavfi","-i",f"color={color}:s=640x360:r=30:d=2",
            "-f","lavfi","-i",f"sine={tone}:sample_rate=48000:d=2","-c:v","libx264",
            "-colorspace","bt709","-pix_fmt","yuv420p","-c:a","aac","-ac","2",str(path)],check=True)


def pixels(path):
    raw=sp.check_output(["ffmpeg","-v","error","-xerror","-i",str(path),"-vf","scale=1:1",
                         "-c:v","rawvideo","-pix_fmt","rgb24","-f","rawvideo","-"])
    return list(zip(raw[::3],raw[1::3],raw[2::3]))


@pytest.mark.asyncio
async def test_two_shots(tmp_path):
    s=Session()
    root=tmp_path/"cuts"
    for color, tone in [("red",300),("blue",600)]:
        make(tmp_path/(color+".mp4"),color,tone)
    await s.request(dict(action="new",path=root))
    proj=(await s.request(dict(action="import",paths=[str(tmp_path/"red.mp4"),str(tmp_path/"blue.mp4")])))["project"]
    ids={m["name"]:m["id"] for m in proj["assets"]}
    proj=(await s.request(dict(action="append",revision=0,id=ids["red.mp4"])))["project"]
    first=await s.request(dict(action="preview",revision=1))
    assert first["message"]=="Playing original clip"
    assert len(pixels(first["preview"]))==60
    rev, timeline, assets = _project_snapshot(root)
    clip=timeline.tracks[0].clips[0]
    for flag in ["hidden","muted"]:
        setattr(clip,flag,True)
        assert source_preview(root,timeline,assets,tmp_path) is None
        setattr(clip,flag,False)
    clip.position_sec=.2
    assert _segments(timeline,{},RenderProfile(name="t",width=640,height=360,frame_rate_num=30,frame_rate_den=1)) is None
    proj=(await s.request(dict(action="append",revision=1,id=ids["blue.mp4"])))["project"]
    with pytest.raises(GraphRevisionConflict):
        await s.request(dict(action="preview",revision=1))
    for action in ("preview","export"):
        r=await s.request(dict(action=action,revision=2,path=str(tmp_path/"out.mp4")))
        assert r["rendering"]==action
        job=await asyncio.wait_for(s.service.wait(root,s.job.job_id),90)
        out=await s.request({"action":"poll"})
        frames=pixels(out[action])
        assert len(frames)==120 and all(r>205 and b<40 for r,g,b in frames[:60])
        assert all(b>205 and r<40 for r,g,b in frames[60:])
        assert job.result["diagnostics"]["direct_video"]["segments"]==2
        if action=="export":
            assert job.result["export_verification"]["full_decode"]
            pcm=sp.check_output(["ffmpeg","-v","error","-xerror","-i",str(out[action]),
                                 "-vn","-ac","1","-ar","48000","-f","s16le","-"])
            from array import array
            samples=array("h", pcm)
            for start,frequency in [(24000,300),(120000,600)]:
                span=samples[start:start+48000]
                assert abs(sum(a<0<=b for a,b in zip(span,span[1:]))-frequency)<3
        else:
            assert (await s.request(dict(action=action,revision=2)))["preview"]==out[action]
    await s.service.shutdown()


@pytest.mark.asyncio
async def test_live_effect_and_caption(tmp_path,monkeypatch):
    root=tmp_path/"monitor"
    make(tmp_path/"shot.mp4","red",440)
    s=Session()
    try:
        await s.request(dict(action="new",path=root))
        item=(await s.request(dict(action="import",paths=[str(tmp_path/"shot.mp4")])))["project"]["assets"][0]
        p=(await s.request(dict(action="append",revision=0,id=item["id"])))["project"]
        clip=p["tracks"][0]["clips"][0]["id"]
        commit_studio(root,expected_revision=1,changes=[],ops=[
            dict(kind="add_effect",target_kind="clip",target_id=clip,effect_type="brightness",
                 params={"value":0.63})],label="Dim")
        await s.request(dict(action="studio_caption",text="On air",time=0.5,revision=2))
        r=await s.request(dict(action="preview",revision=3,live=True))
        plan=r["live"]
        # The two-second caption starts half a second in and extends the scene.
        assert plan["audio"] and plan["frames"]==75 and plan["width"]==640
        assert 'service="brightness"' in Path(plan["scene"]).read_text(encoding="utf8")
        mask,=plan["captions"]
        assert (mask["first"],mask["end"])==(15,75)
        left,top,right,bottom=mask["box"]
        assert len(Path(mask["path"]).read_bytes())==(right-left)*(bottom-top)*4
        # A failure during monitor preparation should fall through to a rendered preview.
        def no_monitor(*a,**kw):
            raise OSError("monitor unavailable")
        monkeypatch.setattr("open_edit.render.live_monitor.prepare_monitor",no_monitor)
        r=await s.request(dict(action="preview",revision=3,live=True))
        assert r["rendering"]=="preview"
        await asyncio.wait_for(s.service.wait(root,s.job.job_id),90)
        assert (await s.request({"action":"poll"}))["preview"]
    finally:
        await s.service.shutdown()


def test_gpu_probe_failure(monkeypatch):
    monkeypatch.setattr("open_edit.render.encoder._probe_encoder",lambda name,args: name.startswith("lib"))
    assert select_encoder("gpu",tier="standard").vcodec=="libx264"


def test_runtime_failure_falls_back(tmp_path,monkeypatch):
    from open_edit.kernel import export_service as ex
    from open_edit.render.orchestrator import RenderResult
    from open_edit.ir.types import Timeline
    settings=ex.ExportSettings(folder=str(tmp_path))
    payload=dict(snapshot="render",settings=settings.model_dump(),graph_revision=1)
    (tmp_path/"export.json").write_text(json.dumps(payload))
    monkeypatch.setattr(ex,"project_timeline",lambda _:Timeline(duration_sec=2))
    monkeypatch.setattr(ex,"publish_export",lambda *a,**k:(tmp_path/"out.mp4",{"passed":True}))
    monkeypatch.setattr("open_edit.render.encoder.select_encoder",lambda backend,**k:SimpleNamespace(vcodec="libx264" if backend=="cpu" else "h264_nvenc"))
    calls=[]
    def render(**kw):
        calls.append((kw["encoder_backend"],kw["overrides"]["preset"]))
        return RenderResult(ok=len(calls)==2,output_path=str(tmp_path/"work.mp4"))
    monkeypatch.setattr("open_edit.render.orchestrator.render_project",render)
    response=ex._execute_frozen_export(tmp_path,payload,tmp_path)
    assert calls==[(None,"p5"),("cpu","medium")]
    assert response["encoder"]=="libx264" and response["warnings"]
