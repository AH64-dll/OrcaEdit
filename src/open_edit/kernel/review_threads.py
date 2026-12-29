"""Frame notes, private voice attachments and source-time motion guidance."""

from __future__ import annotations

import io
import json
import math
import wave

from open_edit.kernel.edit_graph_service import open_store
from open_edit.kernel.export_service import _project_snapshot
from open_edit.storage.db import open_conn
from open_edit.storage.edit_graph import GraphRevisionConflict
from open_edit.storage.notes import NoteSource, NotesStore, ReviewNote, TimestampAnchor
from open_edit.storage.paths import ProjectPaths


def _schema(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS note_threads(note_id TEXT PRIMARY KEY, detail TEXT NOT NULL, voice BLOB)"
    )


def _rate(clip):
    return next(
        (float(e.params["rate"]) for e in clip.effects if e.enabled and e.effect_type == "speed"), 1.0
    )


def _mapped(note, meta, clips):
    anchor = note.anchor.model_dump(mode="json")
    result = dict(
        note_id=note.note_id,
        text=note.text,
        status=note.status.value,
        source=note.source.value,
        anchor=anchor,
        original_anchor=anchor.copy(),
        **meta,
    )
    if "source_sec" not in meta:
        return result
    t = meta["source_sec"]
    candidates = [
        c for c in clips if c.asset_hash == meta["asset_hash"] and c.in_point_sec <= t < c.out_point_sec
    ]
    selected = [c for c in candidates if c.clip_id == meta["clip_id"]] or candidates
    if len(selected) != 1 or any(e.effect_type == "speed_ramp" and e.enabled for e in selected[0].effects):
        result["needs_review"] = True
        return result
    clip = selected[0]
    rate = _rate(clip)
    anchor["t_start"] = clip.position_sec + (t - clip.in_point_sec) / rate
    anchor["t_end"] = (
        clip.position_sec + (min(meta["source_end"], clip.out_point_sec) - clip.in_point_sec) / rate
    )
    result["current_clip"] = clip.clip_id
    if meta["source_end"] > clip.out_point_sec + 1e-6:
        result["needs_review"] = True
    if meta.get("points"):
        result["points"] = [
            {**p, "at": clip.position_sec + (p["source_sec"] - clip.in_point_sec) / rate}
            for p in meta["points"]
        ]
    return result


def threads(root, *, timeline=None, project_id=None, pending=False):
    path = ProjectPaths.for_project(root).notes_db_path
    if not path.is_file():
        return []
    notes = NotesStore(path)
    project_id = project_id or open_store(root).project_id
    rows = notes.list_pending(project_id) if pending else notes.list_all(project_id)
    if not rows:
        return []
    if timeline is None:
        _, timeline, _ = _project_snapshot(root)
    clips = [c for t in timeline.tracks for c in t.clips]
    with open_conn(path) as conn:
        _schema(conn)
        details = {r[0]: json.loads(r[1]) for r in conn.execute("SELECT note_id,detail FROM note_threads")}
    return [_mapped(n, details.get(n.note_id, {}), clips) for n in rows]


def check_voice(data):
    if not isinstance(data, bytes) or len(data) > 6 * 1024 * 1024:
        raise ValueError("Use a WAV recording up to one minute")
    with wave.open(io.BytesIO(data), "rb") as audio:
        if (
            audio.getnframes() < 1
            or audio.getnframes() > audio.getframerate() * 60
            or audio.getnchannels() > 2
        ):
            raise ValueError("Use a mono or stereo voice recording up to one minute")
        if (
            len(audio.readframes(audio.getnframes()))
            != audio.getnframes() * audio.getnchannels() * audio.getsampwidth()
        ):
            raise ValueError("Incomplete recording")


def attachment(root, note_id):
    path = ProjectPaths.for_project(root).notes_db_path
    with open_conn(path) as conn:
        _schema(conn)
        row = conn.execute(
            "SELECT t.voice FROM note_threads t JOIN notes n ON n.note_id=t.note_id "
            "WHERE n.project_id=? AND n.note_id=? AND n.status='pending'",
            (open_store(root).project_id, note_id),
        ).fetchone()
    if not row or not row[0]:
        raise ValueError("No voice recording for this open note")
    check_voice(row[0])
    return row[0]


def save(root, req, voice=None):
    revision, timeline, _ = _project_snapshot(root)
    if revision != req["revision"]:
        raise GraphRevisionConflict(req["revision"], revision)
    start = float(req["time"])
    end = float(req.get("end", start))
    if not 0 <= start <= end <= timeline.duration_sec + 1e-6 or not math.isfinite(start + end):
        raise ValueError("Use a range within the sequence")
    text = req.get("text", "").strip()
    if (not text and not voice and not req.get("points")) or len(text) > 4000:
        raise ValueError("Add text, a drawing or a voice comment. Use up to 4000 characters.")
    if voice:
        check_voice(voice)
    tool = req.get("tool") or "note"
    if tool not in {"note", "pin", "rectangle", "arrow", "freehand", "motion"}:
        raise ValueError("Choose a supported annotation tool")
    points = []
    for x, y, at in req.get("points", []):
        if not (
            0 <= x <= 1 and 0 <= y <= 1 and start <= at <= timeline.duration_sec + 1e-6 and len(points) < 1024
        ):
            raise ValueError("Use normalized points on the program canvas")
        points.append(dict(x=x, y=y, at=at))
    if tool in ("rectangle", "arrow", "motion", "freehand") and len(points) < 2:
        raise ValueError("Drag on the monitor first")
    if points:
        end = max(end, max(p["at"] for p in points))
    meta = dict(
        tool=tool,
        points=points,
        propose_animation=bool(req.get("propose_animation")),
        has_voice=bool(voice),
        replies=[],
        request_id=None,
    )
    selected = req.get("id")
    clip = next((c for t in timeline.tracks for c in t.clips if c.clip_id == selected), None)
    if (
        clip
        and clip.in_point_sec
        <= clip.in_point_sec + (start - clip.position_sec) * _rate(clip)
        < clip.out_point_sec
    ):

        def source(t):
            return clip.in_point_sec + (t - clip.position_sec) * _rate(clip)

        meta.update(
            clip_id=selected, asset_hash=clip.asset_hash, source_sec=source(start), source_end=source(end)
        )
        for point in points:
            point["source_sec"] = source(point["at"])
    if req.get("object_id"):
        target = req["object_id"]
        if target not in timeline.object_tracks:
            raise ValueError("Choose an existing tracked object")
        meta["object_id"] = target
    note = ReviewNote(
        project_id=open_store(root).project_id,
        anchor=TimestampAnchor(t_start=start, t_end=end),
        text=text,
        source=NoteSource.voice if voice else NoteSource.region if points else NoteSource.typed,
    )
    path = ProjectPaths.for_project(root).notes_db_path
    notes = NotesStore(path)
    with open_conn(path) as conn:
        _schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        notes.insert(conn, note)
        conn.execute("INSERT INTO note_threads VALUES (?,?,?)", (note.note_id, json.dumps(meta), voice))
    return note.note_id


def change(root, req, *, author="user"):
    action, ident = req["action"], req["id"]
    path = ProjectPaths.for_project(root).notes_db_path
    with open_conn(path) as conn:
        _schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute(
            "SELECT 1 FROM notes WHERE note_id=? AND project_id=?", (ident, open_store(root).project_id)
        ).fetchone():
            raise ValueError("Note no longer exists")
        row = conn.execute("SELECT detail FROM note_threads WHERE note_id=?", (ident,)).fetchone()
        meta = json.loads(row[0]) if row else {"replies": []}
        if action == "delete_note":
            conn.execute("DELETE FROM note_threads WHERE note_id=?", (ident,))
            conn.execute("DELETE FROM notes WHERE note_id=?", (ident,))
        elif action in ("resolve", "reopen"):
            conn.execute(
                "UPDATE notes SET status=? WHERE note_id=?",
                ("processed" if action == "resolve" else "pending", ident),
            )
        elif action in ("reply_note", "transcript", "assign"):
            text = req["text"].strip()
            if not text or len(text) > 4000:
                raise ValueError("Use 1–4000 characters")
            if action == "reply_note":
                meta["replies"].append(dict(author=author, text=text))
            elif action == "assign":
                if not any(a["request_id"] == text for a in open_store(root).history()["actions"]):
                    raise ValueError("Select a recent request")
                meta["request_id"] = text
            else:
                conn.execute("UPDATE notes SET text=? WHERE note_id=?", (text, ident))
            conn.execute(
                "INSERT INTO note_threads(note_id,detail) VALUES(?,?) ON CONFLICT(note_id) "
                "DO UPDATE SET detail=excluded.detail",
                (ident, json.dumps(meta)),
            )
        else:
            raise ValueError("Unknown note action")


def motion_change(root, *, note_id, expected_revision, effect="highlight", width=0.18, height=0.25, text=""):
    """Compile a marked path into an editable object track, without committing it."""
    from open_edit.ir.object_tracking import ObjectTrack, TrackedEffect, TrackFrame
    import hashlib

    rev, timeline, assets = _project_snapshot(root)
    if rev != expected_revision:
        raise GraphRevisionConflict(expected_revision, rev)
    note = next((n for n in threads(root, timeline=timeline, pending=True) if n["note_id"] == note_id), None)
    if not note or note.get("tool") != "motion" or not note.get("propose_animation"):
        raise ValueError("Choose an open motion path marked for animation")
    if note.get("needs_review") or not note.get("current_clip"):
        raise ValueError("Review this motion anchor and attach it to one clip first")
    if not (0 < width <= 1 and 0 < height <= 1):
        raise ValueError("Use normalized width and height")
    target = next(c for t in timeline.tracks for c in t.clips if c.clip_id == note["current_clip"])
    asset = assets[target.asset_hash]
    if not asset.width or not asset.height or _rate(target) != 1:
        raise ValueError("Choose an untransformed video clip")
    # Drawing coordinates are relative to the canvas. Undo any padding around
    # a source whose aspect ratio differs from the first video track.
    canvas = next(
        (
            assets[c.asset_hash]
            for t in timeline.tracks
            if t.kind == "video"
            for c in sorted(t.clips, key=lambda c: c.position_sec)
            if c.asset_hash in assets
        ),
        asset,
    )
    fit = min(canvas.width / asset.width, canvas.height / asset.height)
    sx, sy = asset.width * fit / canvas.width, asset.height * fit / canvas.height
    frames = []
    for p in note["points"]:
        x, y = (p["x"] - 0.5) / sx + 0.5, (p["y"] - 0.5) / sy + 0.5
        if not 0 <= x <= 1 or not 0 <= y <= 1:
            raise ValueError("The motion path crosses outside the source image")
        frames.append(
            TrackFrame(
                time_sec=p["source_sec"],
                manual=True,
                x=min(max(0, x - width / 2), 1 - width),
                y=min(max(0, y - height / 2), 1 - height),
                width=width,
                height=height,
            )
        )
    if len(frames) < 2 or frames[-1].time_sec <= frames[0].time_sec:
        raise ValueError("Trace the subject during playback")
    key = "motion-" + hashlib.sha256(note_id.encode()).hexdigest()[:18]
    track = ObjectTrack(
        clip_id=target.clip_id,
        asset_hash=target.asset_hash,
        frames=frames,
        effects=[TrackedEffect(effect_id=key, kind=effect, text=text, strength=6)],
        label="Motion note",
    )
    return dict(
        status="ok",
        graph_revision=rev,
        note_id=note_id,
        change=dict(kind="object_track", object_id=key, data=track.model_dump(mode="json")),
    )
