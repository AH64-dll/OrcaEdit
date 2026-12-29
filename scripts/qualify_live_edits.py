"""Drive committed timeline changes from a separate process while Rune plays."""

from __future__ import annotations
import asyncio
import json
import os
import sys
import time
from pathlib import Path

from open_edit.runtime import activate

activate()
from open_edit.desktop import Session
from open_edit.mcp.scoped import Profile


async def main(folder, media):
    folder.mkdir()
    os.environ["OPEN_EDIT_PROJECTS_ROOT"] = str(folder)
    root = folder / "live"
    session = Session()
    request = session.request
    await request(dict(action="new", path=root))
    a = (await request(dict(action="link", paths=[str(media)])))["project"]["assets"][0]
    project = (await request(dict(action="append", id=a["id"], revision=0)))["project"]
    clip = project["tracks"][0]["clips"][0]["id"]
    assert project["duration"] >= 5.9
    await request(dict(action="connect", mode="live", format="mcp", media=False))
    profile = Profile(root, session._token)
    ctx = await profile.dispatch("query_project", dict(query="agent_context"), root)
    rev = ctx["graph_revision"]

    def publish(index, data):
        tmp = folder / "writing"
        tmp.write_text(json.dumps(data), "utf8")
        tmp.rename(folder / f"done{index}")

    publish(0, dict(revision=rev))
    try:
        for i in range(1, 66):
            deadline = time.monotonic() + 18
            while not (folder / f"go{i}").is_file():
                if time.monotonic() > deadline:
                    raise TimeoutError("Renderer did not request next edit")
                await asyncio.sleep(0.002)
            start = time.perf_counter()
            if i == 4:
                result = (await request(dict(action="undo", revision=rev)))["project"]
                rev = result["revision"]
            else:
                if i == 1:
                    batch = dict(
                        ops=[
                            dict(
                                kind="add_effect",
                                target_kind="clip",
                                target_id=clip,
                                effect_type="brightness",
                                params={"value": 0.7},
                            )
                        ]
                    )
                elif i == 3 or i > 35:
                    batch = dict(
                        ops=[
                            dict(
                                kind="trim_clip",
                                clip_id=clip,
                                new_in_point_sec=0,
                                new_out_point_sec=5.4 if i % 2 else 5.7,
                            )
                        ]
                    )
                else:
                    batch = dict(
                        changes=[
                            dict(
                                kind="caption",
                                object_id="test",
                                data=dict(text=f"ORCA • {i:02d}", start_sec=0, end_sec=5.3),
                            )
                        ]
                    )
                params = dict(label=f"Edit {i}", request_id=f"step-{i}", expected_revision=rev, **batch)
                result = await profile.dispatch(
                    "edit_project", dict(operation="apply_studio_changes", params=params), root
                )
                if "error" in result:
                    raise ValueError(result["error"])
                rev = result["graph_revision"]
            publish(i, dict(revision=rev, ready=time.time(), ack_ms=(time.perf_counter() - start) * 1000))
        assert not (root / ".open_edit/exports").exists()
    finally:
        profile.close()
        await session.service.shutdown()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), Path(sys.argv[2])))
