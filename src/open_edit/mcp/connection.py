"""Project-scoped desktop sessions shared by MCP and the local command inbox."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from pathlib import Path

from open_edit.kernel.edit_graph_service import open_store
from open_edit.kernel.project_guidance import compiled
from open_edit.storage import live_events

KEY = "desktop_agent_v2"
MODES = {"live", "review", "read"}


def _read(conn):
    row = conn.execute("SELECT value FROM project_meta WHERE key=?", (KEY,)).fetchone()
    return json.loads(row[0]) if row else {}


def _write(conn, state):
    state["serial"] = state.get("serial", 0) + 1
    conn.execute(
        "INSERT OR REPLACE INTO project_meta(key,value) VALUES(?,?)",
        (KEY, json.dumps(state, ensure_ascii=False)),
    )


def _digest(root, token):
    return hashlib.sha256((str(Path(root).resolve()) + "\n" + token).encode()).hexdigest()


def status(root):
    with open_store(root)._conn() as conn:
        state = _read(conn)
    state.pop("digest", None)
    return state


def connect(root, mode, host, *, media=False):
    if mode not in MODES or host not in {"mcp", "codex", "opencode", "files", "codex-chat"}:
        raise ValueError("Unknown host or permission")
    token = secrets.token_urlsafe(32)
    with open_store(root)._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        state = _read(conn)
        state.update(
            digest=_digest(root, token),
            mode=mode,
            host=host,
            media=media is True,
            task=None,
            acknowledged=None,
            connected_at=time.time(),
            seen=None,
        )
        _write(conn, state)
    return token


def disconnect(root, *, stop=False):
    with open_store(root)._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        state = _read(conn)
        state.pop("digest", None)
        state.update(mode=None, task=None, media=False, stopped=stop, acknowledged=None)
        _write(conn, state)


def check(conn, root, token, mode=None):
    state = _read(conn)
    if (
        not token
        or not secrets.compare_digest(state.get("digest", ""), _digest(root, token))
        or not state.get("mode")
        or mode
        and state["mode"] != mode
    ):
        raise PermissionError("Orca disconnected this session. Reconnect from the active project.")
    return state


def validate(root, token, mode=None):
    with open_store(root)._conn() as conn:
        return check(conn, root, token, mode)


def post(root, text, *, token=None, done=False, time_sec=None, context_version=None):
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 4000:
        raise ValueError("Use 1–4000 characters")
    with open_store(root)._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        state = check(conn, root, token) if token else _read(conn)
        if not state.get("mode"):
            raise ValueError("Connect your agent first")
        message = dict(role="agent" if token else "user", text=text.strip(), time=time.time(), at=time_sec)
        if not token:
            state["acknowledged"] = None
            message["context_version"] = context_version
            state["task"] = message
        elif done:
            state["task"] = None
        state["messages"] = [*state.get("messages", []), message][-100:]
        _write(conn, state)
    return {"status": "ok", "serial": state["serial"]}


def context(root, token):
    from open_edit.kernel.studio_service import get_editing_context
    from open_edit.kernel.review_threads import threads

    store = open_store(root)
    result = get_editing_context(root, view="brief")
    from open_edit.kernel.export_service import export_defaults

    defaults = export_defaults(root)
    if defaults["graph_revision"] != result["graph_revision"]:
        raise ValueError("Timeline changed. Read the context again.")
    settings = defaults["settings"]
    from open_edit.storage.assets import list_assets_from_disk

    result["transcript_available"] = any(a.alignment for a in list_assets_from_disk(root))
    result["fps"] = [settings["fps_num"], settings["fps_den"]]
    result["playhead_frame"] = round(result["playhead_sec"] * settings["fps_num"] / settings["fps_den"])
    result.update(compiled(root))
    result["project_id"] = store.project_id
    notes = threads(root, project_id=store.project_id, pending=True)
    result["notes"] = sorted(
        notes, key=lambda item: abs(item["anchor"].get("t_start", 0) - result["playhead_sec"])
    )[:10]
    result["note_count"] = len(notes)
    with store._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        state = check(conn, root, token)
        if store._revision_in(conn) != result["graph_revision"]:
            from open_edit.storage.edit_graph import GraphRevisionConflict

            raise GraphRevisionConflict(result["graph_revision"], store._revision_in(conn))
        state.update(acknowledged=result["context_version"], seen=time.time())
        _write(conn, state)
        result.update(
            task=state.get("task"),
            messages=state.get("messages", [])[-10:],
            mode=state["mode"],
            media_permission=state["media"],
        )
    return result


def receipt(store, req_id, digest):
    with store._conn() as conn:
        row = conn.execute(
            "SELECT value FROM project_meta WHERE key=?", ("live_request:" + req_id,)
        ).fetchone()
    if row:
        record = json.loads(row[0])
        if record["hash"] != digest:
            raise ValueError("Request ID was already used for a different edit")
        return {**record["receipt"], "duplicate": True}


def apply(root, token, params):
    from open_edit.kernel.studio_service import commit_studio
    from open_edit.storage.edit_graph import GraphRevisionConflict
    from open_edit.mcp.scoped import validate_batch

    store = open_store(root)
    state = validate(root, token, "live")
    validate_batch(params, live=True)
    key = params["request_id"]
    digest = hashlib.sha256(json.dumps(params, sort_keys=True, allow_nan=False).encode()).hexdigest()
    previous = receipt(store, key, digest)
    if previous:
        return previous
    version = compiled(root)["context_version"]
    if state.get("acknowledged") != version or params.get("context_version", version) != version:
        raise ValueError(
            "Read query_project(agent_context) before editing. Instructions changed or were not read."
        )

    def authorize(conn):
        current = check(conn, root, token, "live")
        if current.get("acknowledged") != version or current.get("task") != state.get("task"):
            raise ValueError("The active request changed. Read agent_context again.")
        if conn.execute("SELECT 1 FROM project_meta WHERE key=?", ("live_request:" + key,)).fetchone():
            raise ValueError("Duplicate request ID")

    reset = live_events.guard.set(authorize)
    mark = live_events.request_hash.set(digest)
    try:
        try:
            result = commit_studio(
                root,
                author="ai",
                request_id=key,
                expected_revision=params["expected_revision"],
                label=params["label"],
                ops=params.get("ops", []),
                changes=params.get("changes", []),
            )
        except (GraphRevisionConflict, ValueError):
            previous = receipt(store, key, digest)
            if previous:
                return previous
            raise
    finally:
        live_events.guard.reset(reset)
        live_events.request_hash.reset(mark)
    return result
