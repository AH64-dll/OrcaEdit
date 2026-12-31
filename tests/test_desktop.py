import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from open_edit.desktop import Session
from open_edit.kernel.edit_graph_service import open_store
from open_edit.kernel.pillar_tools import dispatch_edit
from open_edit.storage.edit_graph import GraphRevisionConflict


async def project(tmp_path):
    session = Session()
    root = tmp_path / "مشروع Orca"
    result = await session.request({"action": "new", "path": root})
    assert result["project"]["revision"] == 0
    source = tmp_path / "clip.mp4"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:r=24:d=2",
            "-c:v",
            "libx264",
            str(source),
        ],
        check=True,
    )
    result = await session.request({"action": "import", "paths": [str(source)]})
    media = result["project"]["assets"][0]["id"]
    result = await session.request({"action": "append", "id": media, "revision": 0})
    return session, root, result["project"]["tracks"][0]["clips"][0]


@pytest.mark.asyncio
async def test_guarded_editor(tmp_path):
    s, root, clip = await project(tmp_path)
    with pytest.raises(ValueError):
        await s.request({"action": "new", "path": root})
    with pytest.raises(ValueError):
        await s.request({"action": "open", "path": tmp_path})
    assert s.root == root
    with pytest.raises(GraphRevisionConflict):
        await s.request({"action": "split", "revision": 0, "id": clip["id"], "time": 1})
    store = open_store(root)
    for name, params in [
        (
            "add_clip",
            {
                "asset_hash": clip["hash"],
                "track_id": "V1",
                "position_sec": 0.5,
                "out_point_sec": 1,
            },
        ),
        ("trim_clip", {"clip_id": clip["id"], "out_point_sec": 5}),
        (
            "propose_studio_changes",
            {
                "label": "outside",
                "ops": [{"kind": "split_clip", "clip_id": clip["id"], "at_sec": 3}],
            },
        ),
        (
            "propose_studio_changes",
            {
                "label": "typo",
                "ops": [{"kind": "set_clip_properties", "clip_id": clip["id"], "mute": True}],
            },
        ),
        (
            "propose_studio_changes",
            {
                "label": "unknown",
                "ops": [
                    {
                        "kind": "add_clip",
                        "track_id": "V2",
                        "asset_hash": "bad",
                        "position_sec": 0,
                        "out_point_sec": 1,
                    }
                ],
            },
        ),
    ]:
        res = dispatch_edit(name, {**params, "expected_revision": 1}, root)
        assert res["status"] == "error", res
        assert store.graph_revision() == 1
    params = {
        "asset_hash": clip["hash"],
        "position_sec": 2,
        "out_point_sec": 1,
    }
    assert (
        dispatch_edit("add_clip", {**params, "expected_revision": 0}, root)["error_code"] == "stale_revision"
    )
    ok = dispatch_edit("add_clip", {**params, "expected_revision": 1}, root)
    assert ok["graph_revision"] == 2
    result = await s.request({"action": "poll", "revision": 1, "pending": []})
    assert result["project"]["duration"] == 3
    assert len(result["project"]["tracks"]) == 1
    result = await s.request({"action": "undo", "revision": 2})
    assert result["project"]["duration"] == 2
    result = await s.request({"action": "redo", "revision": 3})
    assert result["project"]["duration"] == 3


@pytest.mark.asyncio
async def test_real_mcp_review(tmp_path):
    s, root, clip = await project(tmp_path)
    await s.request({"action": "focus", "time": 0.5, "revision": 1, "id": clip["id"]})
    await s.request(
        {
            "action": "guidance",
            "guidance_revision": 0,
            "skill": "qc-standards",
            "memory": "Keep titles short",
        }
    )
    await s.request({"action": "note", "text": "Check this cut", "time": 0.5, "revision": 1})
    cfg = await s.request({"action": "config", "format": "mcp"})
    server = json.loads(cfg["config"])["mcpServers"]["openedit"]
    async with (
        stdio_client(StdioServerParameters(**server)) as streams,
        ClientSession(*streams) as mcp,
    ):
        init = await mcp.initialize()
        assert "propose_studio_changes" in init.instructions
        assert {t.name for t in (await mcp.list_tools()).tools} == {
            "query_project",
            "edit_project",
        }

        async def query(name, /, **params):
            r = await mcp.call_tool("query_project", {"query": name, "params": params})
            assert not r.isError, r.content
            return json.loads(r.content[0].text)

        image = await mcp.call_tool(
            "query_project",
            {
                "query": "inspect_media",
                "params": {"asset_hash": clip["hash"], "start_sec": 1.99, "frames": 1},
            },
        )
        assert not image.isError and image.content[1].type == "image", image.content[:1]
        notes = await query("get_pending_notes")
        assert notes["notes"][0]["text"] == "Check this cut"
        assert notes["notes"][0]["anchor"]["t_start"] == 0.5
        brief = await query("get_editing_context", view="brief")
        assert brief["graph_revision"] == 1 and clip["id"] in str(brief)
        assert "Keep titles short" in str(await query("get_editing_context", view="guidance"))
        card = await query("describe", name="propose_studio_changes")
        assert card["examples"][2]["kind"] == "split_clip"
        args = {
            "operation": "propose_studio_changes",
            "params": {
                "label": "Split at 1 second",
                "expected_revision": 1,
                "ops": [{"kind": "split_clip", "clip_id": clip["id"], "at_sec": 1}],
            },
        }
        assert (await mcp.call_tool("edit_project", {**args, "operation": "apply_studio_changes"})).isError
        r = await mcp.call_tool("edit_project", args)
        assert not r.isError, r.content
        pid = json.loads(r.content[0].text)["proposal_id"]
        state = await s.request({"action": "poll", "revision": 1, "pending": []})
        assert state["project"]["revision"] == 1
        assert state["project"]["proposals"][0]["proposal_id"] == pid
        assert (await s.request({"action": "detail", "id": pid}))["proposal"]["ops"] == args["params"]["ops"]
        updated = await s.request({"action": "approve", "id": pid, "revision": 1})
        assert len(updated["project"]["tracks"][0]["clips"]) == 2
        assert (await query("get_edit_proposals", proposal_id=pid))["proposal"]["state"] == "approved"
        assert (await mcp.call_tool("edit_project", args)).isError
        assert open_store(root).graph_revision() == 2


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("melt"), reason="requires MLT")
async def test_native_render_preview_export_reopen(tmp_path):
    s, root, clip = await project(tmp_path)
    edit = await s.request({"action": "split", "revision": 1, "id": clip["id"], "time": 1})
    clips = edit["project"]["tracks"][0]["clips"]
    assert len(clips) == 2
    reopened = await Session().request({"action": "open", "path": root})
    assert reopened["project"]["tracks"][0]["clips"] == clips
    outputs = []
    for mode in ["preview", "export", "export"]:
        result = await s.request({"action": mode, "revision": 2, "path": str(tmp_path / "نسخة 1.mp4")})
        assert result["rendering"] == mode
        await asyncio.wait_for(s.service.wait(root, s.job.job_id), 90)
        result = await s.request({"action": "poll"})
        path = Path(result[mode])
        assert path.exists() and path not in outputs
        outputs.append(path)
        probe = await asyncio.to_thread(
            subprocess.check_output,
            ["ffprobe", "-v", "error", "-of", "json", "-show_streams", str(path)],
        )
        stream = next(i for i in json.loads(probe)["streams"] if i["codec_type"] == "video")
        assert abs(float(stream["duration"]) - 2) < 0.05
        assert stream["avg_frame_rate"] == "24/1"
        if mode == "export":
            assert (stream["width"], stream["height"], stream["nb_frames"]) == (
                320,
                180,
                "48",
            )


@pytest.mark.asyncio
async def test_agent_timeline_view(tmp_path):
    import wave

    from PIL import Image

    from open_edit.agent.tools.pyagent_get_timeline_view import get_timeline_view

    _, root, clip = await project(tmp_path)
    view = get_timeline_view({"asset_hash": clip["hash"]}, root)
    assert view["status"] == "ok", view
    assert view["n_frames"] == 10 and not view["has_audio"]
    with Image.open(view["image_path"]) as image:
        assert image.width == 1920
        image.verify()
    shutil.copy(tmp_path / "clip.mp4", root / "short.mp4")
    view = get_timeline_view({"path": "short.mp4", "start_sec": 1.99, "n_frames": 2}, root)
    assert view["status"] == "ok" and view["end_sec"] == 2, view
    view = get_timeline_view({"path": "short.mp4", "start_sec": 2}, root)
    assert view["status"] == "error" and "end of media" in view["error"]
    with wave.open(str(root / "silent.wav"), "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(bytes(32000))
    view = get_timeline_view({"path": "silent.wav"}, root)
    assert view["status"] == "ok" and view["has_audio"], view
    assert view["n_frames"] == 0 and view["end_sec"] == 1


@pytest.mark.asyncio
async def test_live_agent_and_revocation(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCA_PREFERENCES_DIR", str(tmp_path / "defaults"))
    s, root, clip = await project(tmp_path)
    request = s.request
    cfg = await request(dict(action="connect", format="mcp", mode="live", media=True))
    settings = json.loads(cfg["config"])["mcpServers"]["openedit"]
    settings["env"]["ORCA_PREFERENCES_DIR"] = str(tmp_path / "defaults")
    await request(dict(action="message", revision=1, id=clip["id"], text="Make it darker", time=0.5))
    async with stdio_client(StdioServerParameters(**settings)) as streams, ClientSession(*streams) as mcp:
        await mcp.initialize()

        async def call(name, error=False, **args):
            r = await mcp.call_tool(name, args)
            assert bool(r.isError) == error, r.content[0].text[:512]
            return json.loads(r.content[0].text)

        brief = await call("query_project", query="agent_context")
        assert brief["task"]["text"] == "Make it darker" and brief["playhead_frame"] == 12
        assert brief["selected_ids"] == [clip["id"]]
        assert not {"trigger_render", "run_script"} & {t.name for t in (await mcp.list_tools()).tools}
        params = dict(
            label="Dim",
            request_id="grade",
            expected_revision=1,
            ops=[
                dict(
                    kind="add_effect",
                    target_kind="clip",
                    target_id=clip["id"],
                    effect_type="brightness",
                    params={"value": 0.65},
                )
            ],
        )

        async def edit(p, error=False):
            return await call("edit_project", operation="apply_studio_changes", params=p, error=error)

        await edit({**params, "ops": [dict(kind="free_form_code", code="no")]}, True)
        assert open_store(root).graph_revision() == 1
        assert (await edit(params))["graph_revision"] == 2
        assert (await edit(params))["duplicate"]
        assert (await edit({**params, "request_id": "late"}, True))["graph_revision"] == 2
        changes = [dict(kind="caption", object_id="hello", data=dict(text="Orca", start_sec=0.25, end_sec=1))]
        assert (await edit(dict(label="Title", expected_revision=2, request_id="title", changes=changes)))[
            "graph_revision"
        ] == 3
        feed = await call("query_project", query="changes_since", params={"revision": 1})
        assert feed["cursor"] == 3 and feed["events"][-1]["ranges_sec"] == [[0.25, 1]]
        assert feed["events"][-1]["audio"] is False
        await call("reply", text="Check this title", done=True)
        state = (await request(dict(action="poll", revision=1, pending=[], serial=1)))["project"]
        assert state["revision"] == 3 and state["agent"]["messages"][-1]["role"] == "agent"
        assert (await request(dict(action="check_revert", revision=3, id="title")))["inverse"]["can_revert"]
        after = (await request(dict(action="revert", revision=3, id="title")))["project"]
        assert after["revision"] == 4 and after["tracks"][0]["clips"][0]["effects"] == 1
        await request(dict(action="new", path=tmp_path / "other"))
        await call("query_project", query="agent_context", error=True)
        await edit({**params, "request_id": "wrong", "expected_revision": 4}, True)
        assert open_store(root).graph_revision() == 4 and open_store(s.root).graph_revision() == 0
    await s.service.shutdown()


@pytest.mark.asyncio
async def test_skills_default_override_and_read_only(tmp_path, monkeypatch):
    from open_edit.kernel.project_guidance import compiled
    from open_edit.mcp.scoped import Profile

    monkeypatch.setenv("ORCA_PREFERENCES_DIR", str(tmp_path / "settings"))
    s = Session()
    await s.request(dict(action="new", path=tmp_path / "one"))
    skills = ["edit-planning", "review-notes", "qc-standards"]
    await s.request(
        dict(action="defaults", defaults_revision=0, skills=skills, memory="Always use Arabic captions")
    )
    first = compiled(s.root)["reference"]
    assert len(first["skills"]) == 3 and first["skills"][0]["text"]
    await s.request(
        dict(action="guidance", guidance_revision=0, skills=[], disabled_skills=skills, memory="English only")
    )
    one = compiled(s.root)["reference"]
    assert "skills" not in one and one["project_notes"] == "English only"
    await s.request(dict(action="new", path=tmp_path / "two"))
    assert compiled(s.root)["reference"] == first
    await s.request(dict(action="guidance", guidance_revision=0, skills=[], private=True, memory=""))
    assert not compiled(s.root)["reference"]
    await s.request(dict(action="connect", format="mcp", mode="read"))
    p = Profile(s.root, s._token)
    assert [c["name"] for c in p.schemas()] == ["query_project"]
    for name in ["edit_project", "run_script", "trigger_render"]:
        assert (await p.dispatch(name, {}, s.root))["status"] == "error"
    await s.request(dict(action="disconnect"))
    assert (await p.dispatch("query_project", {"query": "agent_context"}, s.root))["status"] == "error"
    await s.service.shutdown()


@pytest.mark.asyncio
async def test_agent_pixels_boundaries_and_clip(tmp_path):
    import base64
    import io
    import os
    import sys
    from PIL import Image, ImageChops

    exe = Path(os.getenv("ORCA_MONITOR_EXE") or Path(sys.prefix).parent / "OrcaEditor.exe")
    if not exe.is_file():
        pytest.skip("Build native release and set ORCA_MONITOR_EXE")
    s, root, clip = await project(tmp_path)
    cfg = await s.request(dict(action="connect", format="mcp", mode="live", media=True))
    settings = json.loads(cfg["config"])["mcpServers"]["openedit"]
    settings["env"]["ORCA_MONITOR_EXE"] = str(exe)
    async with stdio_client(StdioServerParameters(**settings)) as streams, ClientSession(*streams) as mcp:
        await mcp.initialize()

        async def query(name, **params):
            result = await mcp.call_tool("query_project", {"query": name, "params": params})
            assert not result.isError, result.content[0].text[:500]
            return json.loads(result.content[0].text), result.content[1:]

        async def edit(rev, key, **args):
            result = await mcp.call_tool(
                "edit_project",
                dict(
                    operation="apply_studio_changes",
                    params=dict(expected_revision=rev, label=key, request_id=key, **args),
                ),
            )
            assert not result.isError, result.content[0].text[:500]

        def image(content):
            return Image.open(io.BytesIO(base64.b64decode(content[0].data))).convert("RGB")

        await query("agent_context")
        await edit(
            1,
            "grade",
            ops=[
                dict(
                    kind="add_effect",
                    target_kind="clip",
                    target_id=clip["id"],
                    effect_type="brightness",
                    params={"value": 0.7},
                )
            ],
        )
        info, before = await query("preview_frame", expected_revision=2, frame=12)
        _, after = await query("preview_frame", expected_revision=2, frame=24)
        await edit(
            2,
            "title",
            changes=[
                dict(kind="caption", object_id="title", data=dict(text="ORCA", start_sec=0.5, end_sec=1))
            ],
        )
        meta, sheet = await query("contact_sheet", expected_revision=3, frames=[12, 24])
        contact = image(sheet)
        w, h = image(before).size
        assert contact.size == (2 * w, h) and meta["graph_revision"] == 3
        assert ImageChops.difference(image(before), contact.crop((0, 0, w, h))).getbbox()
        assert not ImageChops.difference(image(after), contact.crop((w, 0, w * 2, h))).getbbox()
        meta, comparison = await query(
            "compare_preview", expected_revision=3, frame=12, before_sha256=info["sha256"]
        )
        assert meta["before_revision"] == 2 and image(comparison).size == (2 * w, h)
        meta, video = await query("preview_clip", expected_revision=3, frame=0, count=48)
        assert video[0].type == "resource" and video[0].resource.mimeType == "video/mp4"
        target = tmp_path / "review.mp4"
        target.write_bytes(base64.b64decode(video[0].resource.blob))
        subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(target), "-f", "null", "-"], check=True)
        assert not (root / ".open_edit/exports").exists()
    await s.service.shutdown()


@pytest.mark.asyncio
async def test_watch_folder_transaction_and_retry(tmp_path):
    s, root, clip = await project(tmp_path)
    folder = Path((await s.request(dict(action="connect", mode="live", format="files")))["config"])
    ctx = json.loads((folder / "project.json").read_text("utf8"))
    params = dict(
        label="Dim",
        request_id="grade",
        expected_revision=1,
        ops=[
            dict(
                kind="add_effect",
                target_kind="clip",
                target_id=clip["id"],
                effect_type="brightness",
                params={"value": 0.65},
            )
        ],
    )
    cmd = dict(
        project_id=ctx["project_id"],
        context_version=ctx["context_version"],
        tool="edit_project",
        arguments=dict(operation="apply_studio_changes", params=params),
    )

    async def send(i, command):
        tmp = folder / "changes" / f"{i}.tmp"
        tmp.write_text(json.dumps(command))
        await s.request(dict(action="poll", revision=1, pending=[]))
        assert not (folder / "receipts" / f"{i}.json").exists()
        tmp.rename(tmp.with_suffix(".json"))
        await s.request(dict(action="poll", revision=1, pending=[]))
        return json.loads((folder / "receipts" / f"{i}.json").read_text("utf8"))

    assert (await send(1, {**cmd, "project_id": "different"}))["status"] == "error"
    assert (await send(2, cmd))["graph_revision"] == 2
    assert (await send(3, cmd))["duplicate"]
    params["request_id"] = "late"
    assert (await send(4, cmd))["error_code"] == "stale_revision"
    assert open_store(root).graph_revision() == 2
    await s.request(dict(action="disconnect"))
    assert not s.inbox
    await s.service.shutdown()


@pytest.mark.asyncio
async def test_external_original_move_change_and_collect(tmp_path, monkeypatch):
    from open_edit.storage.assets import AssetStore

    monkeypatch.setenv("ORCA_PREFERENCES_DIR", str(tmp_path / "settings"))
    s = Session()
    root = tmp_path / "linked"
    src = tmp_path / "external.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:r=30:d=2",
            "-c:v",
            "libx264",
            str(src),
        ],
        check=True,
    )
    await s.request(dict(action="new", path=root))
    asset = (await s.request(dict(action="link", paths=[src])))["project"]["assets"][0]
    key = asset["id"]
    store = AssetStore(root / ".open_edit/assets")
    assert store.path(key) == src and not store._cas_path(key).exists()
    timeline = (await s.request(dict(action="append", id=key, revision=0)))["project"]["tracks"]
    moved = tmp_path / "moved.mp4"
    src.rename(moved)
    assert (await s.request(dict(action="poll", revision=1, pending=[])))["offline"]
    assert store.path(key) is None
    src.write_bytes(b"changed")
    with pytest.raises(ValueError, match="fingerprint"):
        await s.request(dict(action="relink", id=key, path=src))
    state = (await s.request(dict(action="relink", id=key, path=moved)))["project"]
    timeline[0]["clips"][0]["name"] = moved.name
    assert state["tracks"] == timeline and state["revision"] == 1
    assert store.path(key) == moved
    result = await s.request(dict(action="preview", live=True, interactive=True, revision=1))
    assert result["live"]["frames"] == 60
    await s.request(dict(action="collect", id=key))
    moved.write_bytes(b"changed")
    assert store.path(key) == store._cas_path(key)
    assert not store.get(key).linked
    await s.service.shutdown()


@pytest.mark.asyncio
async def test_motion_voice_threads(tmp_path):
    from open_edit.kernel.review_threads import attachment
    from open_edit.mcp.scoped import Profile
    from open_edit.mcp.connection import context

    s, root, clip = await project(tmp_path)
    wav = tmp_path / "comment.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=660:d=0.35", "-ar", "16000", str(wav)],
        check=True,
    )
    await s.request(dict(action="attach_voice", path=wav))
    saved = await s.request(
        dict(
            action="note",
            id=clip["id"],
            time=1.1,
            end=1.4,
            revision=1,
            text="تابع المتحدث • follow the speaker",
            tool="motion",
            points=[[0.2, 0.4, 1.1], [0.4, 0.5, 1.4]],
            propose_animation=True,
        )
    )
    note = saved["project"]["notes"][0]
    key = note["note_id"]
    assert note["has_voice"] and attachment(root, key) == wav.read_bytes()
    assert note["points"][1]["source_sec"] == 1.4
    await s.request(dict(action="split", id=clip["id"], time=1, revision=1))
    after = await s.request(
        dict(
            action="trim in",
            id=(await s.request({"action": "refresh"}))["project"]["tracks"][0]["clips"][1]["id"],
            time=1.05,
            revision=2,
        )
    )
    item = after["project"]["notes"][0]
    assert item["current_clip"] != clip["id"] and item["anchor"]["t_start"] == pytest.approx(1.05)
    assert item["original_anchor"]["t_start"] == 1.1
    await s.request(dict(action="connect", format="mcp", mode="live", media=True))
    profile = Profile(root, s._token)
    assert context(root, s._token)["notes"][0]["propose_animation"]
    result = await profile.dispatch("query_project", dict(query="note_audio", params={"note_id": key}), root)
    assert result["mime"] == "audio/wav"
    answer = await profile.dispatch(
        "query_project", dict(query="motion_from_note", params=dict(note_id=key, expected_revision=3)), root
    )
    assert answer["status"] == "ok", answer
    change = answer["change"]
    assert change["data"]["clip_id"] == item["current_clip"]
    live = await profile.dispatch(
        "edit_project",
        dict(
            operation="apply_studio_changes",
            params=dict(changes=[change], expected_revision=3, label="Follow motion", request_id="follow"),
        ),
        root,
    )
    assert live["status"] == "ok", live
    preview = await s.request(
        dict(action="preview", revision=live["graph_revision"], interactive=True, live=True, time=1.05)
    )
    recipe = next(Path(a).read_text() for a in preview["live"]["ffmpeg_live"]["args_after"] if a.endswith(".json"))
    assert "tracked-effects" in recipe
    await s.request(dict(action="reply_note", id=key, text="أبطأ من فضلك"))
    assert context(root, s._token)["notes"][0]["replies"][0]["text"] == "أبطأ من فضلك"
    reply = await profile.dispatch("reply", dict(note_id=key, request_id="follow", text="Tracked"), root)
    assert reply["status"] == "ok"
    assert context(root, s._token)["notes"][0]["request_id"] == "follow"
    await s.request(dict(action="resolve", id=key))
    assert not context(root, s._token)["notes"]
    await s.request(dict(action="reopen", id=key))
    assert len(context(root, s._token)["notes"]) == 1
    await s.request(dict(action="delete_note", id=key))
    assert not context(root, s._token)["notes"]
    with pytest.raises(ValueError):
        attachment(root, key)
    assert wav.exists()
    await s.service.shutdown()


@pytest.mark.asyncio
async def test_chat_adapter_uses_scoped_host_and_revokes(tmp_path, monkeypatch):
    import tomllib
    from open_edit.mcp import chat_host, connection
    from open_edit.mcp.server import parse_args
    from open_edit.mcp.config import host_config
    from open_edit.mcp.scoped import Profile

    s = Session()
    await s.request(dict(action="new", path=tmp_path / "chat"))
    monkeypatch.setattr(chat_host, "executable", lambda: "codex.exe")
    await s.request(dict(action="connect", mode="live", format="codex-chat", media=False))
    token = s._token
    assert connection.validate(s.root, token)["host"] == "codex-chat"
    argv = chat_host.command(s.root, token, tmp_path / "answer.txt")
    config = tomllib.loads("\n".join(argv[i + 1] for i, k in enumerate(argv) if k == "-c"))["mcp_servers"][
        "orca"
    ]
    args = config["args"]
    assert parse_args(args[args.index("--project") :]).session == token
    assert "read-only" in argv and "--no-subagents" in argv
    fake = json.loads(host_config(s.root, "mcp", session_token="-test"))["mcpServers"]["openedit"]["args"]
    assert parse_args(fake[fake.index("--project") :]).session == "-test"
    profile = Profile(s.root, token)
    assert not {"inspect_media", "preview_clip", "preview_frame", "note_audio"} & profile.queries
    await s.request(dict(action="stop"))
    with pytest.raises(PermissionError):
        connection.validate(s.root, token)
    await s.service.shutdown()


@pytest.mark.asyncio
async def test_review_range_fallback_and_revision(tmp_path, monkeypatch):
    import asyncio
    import base64
    from open_edit.render import monitor_review
    from open_edit.render.range_review import artifacts, parameters
    from open_edit.storage.edit_graph import GraphRevisionConflict

    s, root, clip = await project(tmp_path)
    await s.request(dict(action="split", id=clip["id"], time=1, revision=1))
    monkeypatch.setattr(monitor_review, "prepare_monitor", lambda *a, **k: None)
    monitor = monitor_review.MonitorReview(root)
    try:
        params = dict(expected_revision=2, frame=20, count=8)
        out = await asyncio.to_thread(monitor.get, "preview_clip", params)
        assert out["frames"] == list(range(20, 28)) and out["quality"] == "Cached range"
        movie = tmp_path / "review.mp4"
        movie.write_bytes(base64.b64decode(out["_monitor_blob"]))
        raw = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=nb_frames",
                "-of",
                "json",
                str(movie),
            ]
        )
        assert json.loads(raw)["streams"][0]["nb_frames"] == "8"
        plan = monitor._plan(2, 640)
        frames = [20, 27]
        paths = artifacts(root, 2, parameters(plan, frames), frames)
        answer = await s.request(dict(action="preview", interactive=True, live=False, revision=2, time=1.1))
        assert answer["preview"] == str(paths[27][0]) and answer["preview_start"] == 1
        assert answer["preview_end"] == 2 and answer["preview_revision"] == 2
        assert paths[20][0] != paths[27][0]
        assert not (root / ".open_edit/exports").exists()
        await s.request(dict(action="undo", revision=2))
        with pytest.raises(GraphRevisionConflict):
            await asyncio.to_thread(monitor.get, "preview_clip", params)
    finally:
        monitor.close()
        await s.service.shutdown()


@pytest.mark.asyncio
async def test_desktop_interactive_uses_bounded_preview(tmp_path, monkeypatch):
    s, root, clip = await project(tmp_path)
    monkeypatch.setenv("ORCA_SOURCE_PREVIEW", "0")
    result = await s.request(dict(action="preview", live=False, interactive=True, revision=1, time=0.5))
    assert result["rendering"] == "preview"
    assert s.job.mode == "preview-chunks"
    await asyncio.wait_for(s.service.wait(root, s.job.job_id), 45)
    answer = await s.request(dict(action="poll", revision=1, pending=[]))
    assert answer["preview_start"] == 0 and answer["preview_end"] == 2
    assert not (root / ".open_edit/exports").exists()
    await s.service.shutdown()


@pytest.mark.asyncio
async def test_two_writers_can_retry_without_duplicate(tmp_path):
    from open_edit.mcp import connection
    from open_edit.mcp.scoped import Profile

    s, root, clip = await project(tmp_path)
    await s.request(dict(action="connect", format="mcp", mode="live"))
    first, second = Profile(root, s._token), Profile(root, s._token)
    connection.context(root, s._token)

    def edit(profile, key):
        params = dict(
            expected_revision=1,
            request_id=key,
            label=key,
            changes=[dict(kind="caption", object_id=key, data=dict(text=key, start_sec=0.1, end_sec=1))],
        )
        return profile.dispatch("edit_project", dict(operation="apply_studio_changes", params=params), root)

    answers = await asyncio.gather(edit(first, "first"), edit(second, "second"))
    winner = next(i for i, item in enumerate(answers) if item["status"] == "ok")
    assert answers[1 - winner]["error_code"] == "stale_revision"
    assert (await edit(second, ("first", "second")[winner]))["duplicate"]
    assert open_store(root).graph_revision() == 2
    await s.service.shutdown()


@pytest.mark.asyncio
async def test_mixed_audio_cut_preview_and_cancel(tmp_path):
    from open_edit.mcp import connection
    from open_edit.mcp.scoped import Profile
    import base64
    import os
    import sys

    exe = Path(os.getenv("ORCA_MONITOR_EXE") or Path(sys.prefix).parent / "OrcaEditor.exe")
    if not exe.is_file():
        pytest.skip("Build native release and set ORCA_MONITOR_EXE")
    s, root, clip = await project(tmp_path)
    await s.request(dict(action="split", revision=1, id=clip["id"], time=1))
    audio = tmp_path / "tone.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=530:d=2:r=48000", str(audio)], check=True
    )
    assets = (await s.request(dict(action="import", paths=[str(audio)])))["project"]["assets"]
    tone = next(a for a in assets if a["kind"] == "audio")
    state = (await s.request(dict(action="append", revision=2, id=tone["id"])))["project"]
    await s.request(dict(action="connect", format="mcp", mode="live", media=True))
    profile = Profile(root, s._token)
    try:
        await s.request(
            dict(
                action="poll",
                time=0.75,
                id=state["tracks"][0]["clips"][0]["id"],
                pending=[],
                serial=1,
                revision=3,
            )
        )
        assert connection.context(root, s._token)["playhead_frame"] == 18
        answer = await profile.dispatch(
            "query_project", dict(query="preview_clip", params=dict(expected_revision=3, count=12)), root
        )
        assert answer.get("audio") and answer["frames"] == list(range(18, 30)), str(answer)[:280]
        assert len(answer["waveform_peak"]) == 64 and min(answer["waveform_peak"]) > 0.01
        assert connection.context(root, s._token)["playhead_frame"] == 18
        movie = tmp_path / "cut.mp4"
        movie.write_bytes(base64.b64decode(answer["_monitor_blob"]))
        streams = json.loads(
            subprocess.check_output(["ffprobe", "-v", "error", "-of", "json", "-show_streams", str(movie)])
        )["streams"]
        assert (
            len(streams) == 2
            and abs(float(streams[1]["duration"]) - 0.5) < 0.04
            and streams[0]["nb_frames"] == "12"
        )
        assert not (root / ".open_edit/exports").exists()
        target = tmp_path / "cancel.mp4"
        await s.request(dict(action="export", revision=3, path=str(target)))
        await s.request(dict(action="cancel"))
        assert not target.exists()
    finally:
        profile.close()
        await s.service.shutdown()


@pytest.mark.asyncio
async def test_stdio_mcp_preview_clip_with_audio(tmp_path):
    import base64
    import os
    import sys

    exe = Path(os.getenv("ORCA_MONITOR_EXE") or Path(sys.prefix).parent / "OrcaEditor.exe")
    if not exe.is_file():
        pytest.skip("Build native release and set ORCA_MONITOR_EXE")
    s, root, _ = await project(tmp_path)
    audio = tmp_path / "tone.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=2:r=48000", str(audio)], check=True
    )
    assets = (await s.request(dict(action="import", paths=[str(audio)])))["project"]["assets"]
    tone = next(a for a in assets if a["kind"] == "audio")
    await s.request(dict(action="append", revision=1, id=tone["id"]))
    cfg = await s.request(dict(action="connect", format="mcp", mode="live", media=True))
    settings = json.loads(cfg["config"])["mcpServers"]["openedit"]
    settings["env"]["ORCA_MONITOR_EXE"] = str(exe)
    async with stdio_client(StdioServerParameters(**settings)) as streams, ClientSession(*streams) as mcp:
        await mcp.initialize()
        res = await asyncio.wait_for(
            mcp.call_tool(
                "query_project",
                {"query": "preview_clip", "params": {"expected_revision": 2, "frame": 6, "count": 12}},
            ),
            timeout=15,
        )
        assert not res.isError, res.content[0].text[:500]
        meta = json.loads(res.content[0].text)
        assert meta.get("audio") and len(meta.get("waveform_peak", [])) == 64
        assert min(meta["waveform_peak"]) > 0.01
        movie = tmp_path / "stdio_audio.mp4"
        movie.write_bytes(base64.b64decode(res.content[1].resource.blob))
        subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(movie), "-f", "null", "-"], check=True)
    await s.service.shutdown()
