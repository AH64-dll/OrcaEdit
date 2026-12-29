"""Tests for Orca Editor's bundled CC0 studio SFX library."""
from pathlib import Path

from open_edit.kernel import pillar_tools
from open_edit.sfx_library import list_builtin_sfx, load_builtin_sfx_clips, resolve_sfx_path


def test_builtin_sfx_catalog_loads_all_kinds():
    items = list_builtin_sfx()
    assert len(items) >= 25
    kinds = {item["kind"] for item in items}
    assert {"whoosh", "impact", "riser", "click", "chime", "pop", "cut"}.issubset(kinds)
    for item in items:
        p = Path(item["path"])
        assert p.is_file(), f"Missing bundled SFX file: {p}"
        assert item["license"] == "CC0-1.0"
        assert float(item["duration_s"]) > 0.0


def test_builtin_sfx_query_and_place_default(tmp_path: Path):
    res = pillar_tools.dispatch_query("list_builtin_sfx", {"kind": "whoosh"}, tmp_path)
    assert res["status"] == "ok"
    assert res["count"] >= 5
    assert all(item["kind"] == "whoosh" for item in res["sfx"])

    path = resolve_sfx_path("air-whoosh")
    assert path is not None and path.is_file()

    clips = load_builtin_sfx_clips()
    assert len(clips) == len(list_builtin_sfx())
