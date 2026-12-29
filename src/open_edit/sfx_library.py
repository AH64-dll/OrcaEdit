"""Built-in CC0 studio sound effects library shipped with Orca Editor.

Gives agents and editors immediate access to real recorded/designed transitions,
whooshes, impacts, risers, UI clicks, chimes, pops, and mechanical cut sounds
without synthesizing coded audio.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any


def sfx_dir() -> Path:
    """Return the directory containing Orca Editor's bundled CC0 SFX pack."""
    return Path(__file__).resolve().parent / "assets" / "sfx"


@lru_cache(maxsize=1)
def _raw_manifest() -> tuple[dict[str, Any], ...]:
    manifest_path = sfx_dir() / "manifest.json"
    if not manifest_path.is_file():
        return ()
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    return tuple(data) if isinstance(data, list) else ()


def list_builtin_sfx(
    kind: str | None = None,
    query: str | None = None,
) -> list[dict[str, Any]]:
    """Return bundled CC0 SFX metadata with resolved absolute file paths."""
    base = sfx_dir()
    kind_norm = kind.strip().lower() if isinstance(kind, str) and kind.strip() else None
    q_norm = query.strip().lower() if isinstance(query, str) and query.strip() else None
    results: list[dict[str, Any]] = []
    for entry in _raw_manifest():
        if kind_norm and str(entry.get("kind", "")).lower() != kind_norm:
            continue
        if q_norm:
            haystack = " ".join(
                [
                    str(entry.get("sfx_id", "")),
                    str(entry.get("title", "")),
                    str(entry.get("kind", "")),
                    " ".join(str(t) for t in entry.get("tags", [])),
                ]
            ).lower()
            if q_norm not in haystack:
                continue
        file_path = base / str(entry["file"])
        if not file_path.is_file():
            continue
        item = dict(entry)
        item["path"] = str(file_path)
        results.append(item)
    return results


def resolve_sfx_path(sfx_id: str) -> Path | None:
    """Resolve a bundled ``sfx_id`` (or filename stem) to its audio file path."""
    needle = sfx_id.strip().lower()
    if not needle:
        return None
    base = sfx_dir()
    for entry in _raw_manifest():
        if str(entry.get("sfx_id", "")).lower() == needle:
            p = base / str(entry["file"])
            return p if p.is_file() else None
    return None


def is_builtin_sfx_path(path: Path) -> bool:
    """True when ``path`` resolves inside Orca Editor's bundled SFX directory."""
    try:
        resolved = path.resolve()
        root = sfx_dir().resolve()
        return resolved.is_relative_to(root) and resolved.is_file()
    except OSError:
        return False


def load_builtin_sfx_clips() -> list[Any]:
    """Load bundled CC0 SFX entries as ``SfxClip`` models for ``place_sfx``."""
    from open_edit.agent.skills.sfx_placer import SfxClip

    return [
        SfxClip(
            sfx_id=item["sfx_id"],
            kind=item["kind"],
            duration_s=float(item.get("duration_s", 0.5)),
        )
        for item in list_builtin_sfx()
    ]
