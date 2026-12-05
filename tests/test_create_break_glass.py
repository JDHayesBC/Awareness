"""
Tests for the per-entity extra folders in scripts/create_break_glass.py.

Everything runs against a throwaway tree under tmp_path with invented entity and
file names. No real entity folder, backup or key is touched.
"""

from __future__ import annotations

import importlib.util
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).parent.parent / "scripts"


def _load_module():
    """Import scripts/create_break_glass.py without scripts/ being a package."""
    spec = importlib.util.spec_from_file_location(
        "create_break_glass", SCRIPTS_DIR / "create_break_glass.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["create_break_glass"] = module
    spec.loader.exec_module(module)
    return module


def _touch(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _names(pairs) -> list[str]:
    return sorted(arcname for _src, arcname in pairs)


@pytest.fixture
def cbg(monkeypatch, tmp_path):
    """The module, pointed at a throwaway project root, with one invented entity
    ("wren") that has extra folders and nothing else from the real tree."""
    module = _load_module()
    monkeypatch.setattr(module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        module, "ENTITY_EXTRA_PATTERNS", {"wren": ["notes/**/*", "memories/**/*"]}
    )
    monkeypatch.setattr(module, "PROJECT_CONFIG_FILES", [])
    monkeypatch.setattr(module, "BUNDLED_SCRIPTS", [])
    monkeypatch.setattr(module, "README_STEVE_PATH", _touch(tmp_path / "docs" / "A.md"))
    monkeypatch.setattr(module, "README_TEMPLATE_PATH", _touch(tmp_path / "docs" / "B.md"))
    return module


def test_extra_folders_are_collected_at_any_depth(cbg, tmp_path):
    entity = tmp_path / "entities" / "wren"
    _touch(entity / "notes" / "a.md")
    _touch(entity / "notes" / "deep" / "er" / "b.txt")
    _touch(entity / "other" / "c.md")  # a folder no pattern names

    pairs, skipped = cbg.collect_entity_extra_files(entity)

    assert _names(pairs) == [
        "entities/wren/notes/a.md",
        "entities/wren/notes/deep/er/b.txt",
    ]
    assert skipped == 0


def test_directory_without_an_entry_gets_nothing_extra(cbg, tmp_path):
    shared = tmp_path / "entities" / "shared-room"
    _touch(shared / "top.md")
    _touch(shared / "notes" / "a.md")
    _touch(shared / "memories" / "b.md")

    assert cbg.collect_entity_extra_files(shared) == ([], 0)
    # The base patterns still apply to it, exactly as before.
    assert _names(cbg.collect_entity_files(shared)) == ["entities/shared-room/top.md"]


def test_guard_skips_sealed_mail_and_key_material(cbg, tmp_path):
    entity = tmp_path / "entities" / "wren"
    _touch(entity / "notes" / "keep.md")
    _touch(entity / "notes" / "sealed" / "x.md")
    _touch(entity / "notes" / "sub" / "gmail" / "y.json")
    _touch(entity / "notes" / ".git" / "config")
    _touch(entity / "notes" / "local.env")
    _touch(entity / "notes" / "id.PEM")
    _touch(entity / "notes" / "box.key")
    # Dropped by the script's general exclusions, so not counted by the guard:
    _touch(entity / "notes" / "__pycache__" / "m.pyc")
    _touch(entity / "notes" / ".env")

    pairs, skipped = cbg.collect_entity_extra_files(entity)

    assert _names(pairs) == ["entities/wren/notes/keep.md"]
    assert skipped == 6


def test_the_guard_is_what_keeps_those_files_out(cbg, tmp_path, monkeypatch):
    """Control: with the guard emptied, the same files are collected."""
    entity = tmp_path / "entities" / "wren"
    _touch(entity / "notes" / "sealed" / "x.md")
    _touch(entity / "notes" / "local.env")
    monkeypatch.setattr(cbg, "EXTRA_EXCLUDE_DIRS", set())
    monkeypatch.setattr(cbg, "EXTRA_EXCLUDE_SUFFIXES", set())

    pairs, skipped = cbg.collect_entity_extra_files(entity)

    assert _names(pairs) == [
        "entities/wren/notes/local.env",
        "entities/wren/notes/sealed/x.md",
    ]
    assert skipped == 0


def test_base_files_are_not_added_twice(cbg, tmp_path):
    entity = tmp_path / "entities" / "wren"
    _touch(entity / "memories" / "word_photos" / "wp.md")
    _touch(entity / "memories" / "hearthside" / "note.txt")

    base = cbg.collect_entity_files(entity)
    assert _names(base) == ["entities/wren/memories/word_photos/wp.md"]

    pairs, _skipped = cbg.collect_entity_extra_files(
        entity, already={arcname for _src, arcname in base}
    )
    assert _names(pairs) == ["entities/wren/memories/hearthside/note.txt"]


def _build_two_directories(tmp_path: Path) -> None:
    wren = tmp_path / "entities" / "wren"
    _touch(wren / "identity.md")
    _touch(wren / "notes" / "a.md")
    _touch(wren / "notes" / "sealed" / "x.md")
    _touch(wren / "memories" / "word_photos" / "wp.md")
    _touch(wren / "memories" / "hearthside" / "note.txt")
    shared = tmp_path / "entities" / "shared-room"
    _touch(shared / "top.md")
    _touch(shared / "notes" / "a.md")


def test_dry_run_labels_extras_separately_and_flags_base_only(cbg, tmp_path, capsys):
    _build_two_directories(tmp_path)
    out_dir = tmp_path / "out"

    cbg.assemble_package(output_dir=out_dir, dry_run=True)
    out = capsys.readouterr().out

    assert "[entity:wren] 2 files" in out          # identity.md + the word photo
    assert "[entity-extra:wren] 2 files" in out    # notes/a.md + the hearthside note
    assert "[entity:shared-room] 1 files" in out
    assert "[entity-extra:shared-room]" not in out
    assert "[shared-room] base patterns only" in out
    assert "[wren] 1 file(s) under an extra folder skipped" in out
    assert not out_dir.exists()


def test_written_zip_carries_extras_once_and_no_guarded_file(cbg, tmp_path):
    _build_two_directories(tmp_path)
    out_dir = tmp_path / "out"

    cbg.assemble_package(output_dir=out_dir, dry_run=False)

    zips = list(out_dir.glob("awareness-recovery-*.zip"))
    assert len(zips) == 1
    with zipfile.ZipFile(zips[0]) as zf:
        names = zf.namelist()
    assert len(names) == len(set(names))  # nothing written twice
    assert "entities/wren/notes/a.md" in names
    assert "entities/wren/memories/hearthside/note.txt" in names
    assert "entities/wren/memories/word_photos/wp.md" in names
    assert "entities/wren/notes/sealed/x.md" not in names
    assert "entities/shared-room/top.md" in names
    assert "entities/shared-room/notes/a.md" not in names


def test_shipped_patterns_stay_inside_named_folders():
    """The real list: every pattern starts with a plain folder name, and none of
    the folders that are deliberately left out is named."""
    module = _load_module()
    left_out = {"sealed", "gmail", "media", "data", "secondlife", "inventory_mirror"}

    assert module.ENTITY_EXTRA_PATTERNS  # not empty
    for entity_name, patterns in module.ENTITY_EXTRA_PATTERNS.items():
        assert patterns, entity_name
        for pattern in patterns:
            first = pattern.split("/", 1)[0]
            assert first and "*" not in first and not first.startswith("."), pattern
            assert first.lower() not in left_out, pattern
            assert ".." not in pattern, pattern
            assert pattern.endswith("/**/*"), pattern
