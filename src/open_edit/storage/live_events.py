"""Small, transactional change feed. Readers never see a rolled back event."""

from __future__ import annotations

import json
from contextvars import ContextVar

# Scoped calls must still be authorized after obtaining the graph write lock.
request_hash = ContextVar("orca_request_hash", default=None)
guard = ContextVar("orca_write_guard", default=None)


def authorize(conn):
    check = guard.get()
    if check:
        check(conn)


def publish(conn, previous, action_id, author, request_id, ops, objects, kind="edit", *, timelines=None):
    revision = int(conn.execute("SELECT value FROM project_meta WHERE key='graph_revision'").fetchone()[0])
    if revision <= previous:
        return
    conn.execute(
        "CREATE TABLE IF NOT EXISTS live_events(revision INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
    )
    ids = {o["object_id"] for o in objects}
    ranges = []
    for obj in objects:
        for version in ("before", "after"):
            data = obj.get(version) or {}
            if obj["kind"] == "caption" and "start_sec" in data:
                ranges.append([data["start_sec"], data["end_sec"]])
    for op in ops:
        for key in (
            "clip_id",
            "target_id",
            "track_id",
            "effect_id",
            "caption_id",
            "left_clip_id",
            "right_clip_id",
        ):
            ident = getattr(op, key, None)
            if ident:
                ids.add(ident)
    # For structural changes the old and new tails may both move. Conservatively
    # invalidate the entire range when we cannot prove an exact interval.
    captions = bool(ranges) and all(o.kind in {"set_caption", "remove_caption"} for o in ops)
    audio_only = bool(ops) and all(o.kind in {"set_audio_gain", "normalize_audio"} for o in ops)
    event = dict(
        previous_revision=previous,
        revision=revision,
        action_id=action_id,
        kind=kind,
        author=author,
        request_id=request_id,
        object_ids=sorted(ids),
        ranges_sec=ranges if captions else [[0, None]],
        video=not audio_only,
        audio=not captions,
    )
    if timelines:
        from open_edit.render.preview_invalidation import _operation_intervals, classify_operation_planes

        before, after = timelines
        planes = set()
        intervals = set()
        unknown = False
        for op in ops:
            if op.kind == "add_effect" and op.effect_type in {
                "volume",
                "gain",
                "panner",
                "audio_fade_in",
                "audio_fade_out",
                "eq",
                "delay",
            }:
                planes.add("audio")
            else:
                planes.update(classify_operation_planes(op, after))
            # Video clips can carry embedded audio. Clip geometry changes
            # invalidate both, even when the target is a video track.
            if op.kind in {
                "add_clip",
                "remove_clip",
                "trim_clip",
                "move_clip",
                "slip_clip",
                "change_clip_speed",
                "duplicate_clip",
                "split_clip",
                "replace_clip_source",
                "ripple_delete_clip",
                "set_clip_properties",
            }:
                planes.add("audio")
            affected = _operation_intervals(op, before, after)
            if not affected or op.kind == "ripple_delete_clip":
                unknown = True
            else:
                intervals.update(affected)
        if not unknown and intervals:
            event["ranges_sec"] = sorted(intervals)
        if planes:
            event.update(video="video" in planes, audio="audio" in planes)
    conn.execute("INSERT INTO live_events VALUES (?,?)", (revision, json.dumps(event)))
    conn.execute("DELETE FROM live_events WHERE revision < ?", (revision - 2048,))


def since(store, revision, limit=100):
    if type(revision) is not int or revision < 0:
        raise ValueError("Use a nonnegative integer revision")
    with store._conn() as conn:
        conn.execute("BEGIN")
        now = store._revision_in(conn)
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='live_events'"
        ).fetchone()
        events = (
            [
                json.loads(r[0])
                for r in conn.execute(
                    "SELECT payload FROM live_events WHERE revision>? ORDER BY revision LIMIT ?",
                    (revision, limit),
                )
            ]
            if exists
            else []
        )
    cursor = revision
    reset = False
    project_id = store.project_id
    for event in events:
        event["project_id"] = project_id
        reset |= event["previous_revision"] != cursor
        cursor = event["revision"]
    return dict(
        graph_revision=now,
        events=events,
        cursor=cursor,
        refresh_required=reset or (cursor != now and len(events) < limit),
    )
