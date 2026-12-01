"""Tests for import path resolution in import_space/item_from_file (#419).

Run: pps/venv/bin/python3 -m pytest pps/tests/test_import_path_resolver.py -v
"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from layers.inventory import InventoryLayer, resolve_import_path  # noqa: E402

run = asyncio.run
NAME = "lyra"
MIRROR = "---\nname: dock\ncategory: spaces\n---\n\nThe dock.\n"


@pytest.fixture
def env(tmp_path):
    """A fake repo: <tmp>/repo/entities/lyra (this entity) and .../caia (other)."""
    mine = tmp_path / "repo" / "entities" / NAME
    other = tmp_path / "repo" / "entities" / "caia"
    (mine / "inventory_mirror" / "spaces").mkdir(parents=True)
    (mine / "inventory_mirror" / "clothing").mkdir(parents=True)
    (other / "inventory_mirror" / "spaces").mkdir(parents=True)
    (mine / "inventory_mirror" / "spaces" / "dock.md").write_text(MIRROR)
    (other / "inventory_mirror" / "spaces" / "dock.md").write_text(MIRROR)
    (mine / "inventory_mirror" / "clothing" / "scarf.md").write_text(
        "---\nname: scarf\ncategory: clothing\n---\n\nA scarf.\n")
    inv = InventoryLayer(db_path=tmp_path / "inv.db", entity_path=mine)
    return inv, mine, other


def _imp(inv, path):
    return run(inv.import_space_from_file_detailed(path, entity_name=NAME))


def _has_space(inv, name):
    with sqlite3.connect(inv.db_path) as c:
        return c.execute("SELECT 1 FROM spaces WHERE name = ?", (name,)).fetchone() is not None


def test_container_style_absolute_path(env):
    inv, mine, _ = env
    assert _imp(inv, str(mine / "inventory_mirror/spaces/dock.md")) == (True, None)
    assert _has_space(inv, "dock")


def test_host_path_for_this_entity_maps_onto_root(env, tmp_path):
    inv, mine, _ = env
    # Server root is elsewhere (like /app/entity); host path names /entities/lyra/.
    root = tmp_path / "app_entity"
    (root / "inventory_mirror/spaces").mkdir(parents=True)
    (root / "inventory_mirror/spaces/dock.md").write_text(MIRROR)
    inv2 = InventoryLayer(db_path=tmp_path / "inv2.db", entity_path=root)
    host = "/mnt/c/Users/x/Awareness/entities/lyra/inventory_mirror/spaces/dock.md"
    assert run(inv2.import_space_from_file_detailed(host, entity_name=NAME)) == (True, None)
    assert _has_space(inv2, "dock")


def test_relative_path(env):
    inv, *_ = env
    assert _imp(inv, "inventory_mirror/spaces/dock.md") == (True, None)


def test_bare_space_name(env):
    inv, *_ = env
    assert _imp(inv, "dock") == (True, None)
    assert _imp(inv, "dock.md") == (True, None)


def test_bare_item_name_uses_category(env):
    inv, *_ = env
    ok, err = run(inv.import_item_from_file_detailed("scarf", "clothing", entity_name=NAME))
    assert (ok, err) == (True, None)


def test_missing_file_names_resolved_path(env):
    inv, mine, _ = env
    ok, err = _imp(inv, "nowhere")
    assert not ok
    assert err.startswith("file not found: ")
    assert str(mine / "inventory_mirror/spaces/nowhere.md") in err


def test_dotdot_escape_rejected(env):
    inv, *_ = env
    ok, err = _imp(inv, "../caia/inventory_mirror/spaces/dock.md")
    assert not ok and ".." in err
    ok, err = _imp(inv, "inventory_mirror/../../caia/inventory_mirror/spaces/dock.md")
    assert not ok and ".." in err


def test_dotdot_in_host_path_into_other_entity_rejected(env):
    inv, *_ = env
    p = "/x/entities/lyra/../caia/inventory_mirror/spaces/dock.md"
    ok, err = _imp(inv, p)
    assert not ok and "another entity" in err


def test_host_path_for_other_entity_rejected(env):
    inv, _, other = env
    ok, err = _imp(inv, str(other / "inventory_mirror/spaces/dock.md"))
    assert not ok and "another entity" in err and "caia" in err
    assert not _has_space(inv, "dock")


def test_unrelated_absolute_path_rejected(env):
    inv, *_ = env
    ok, err = _imp(inv, "/etc/passwd")
    assert not ok and "outside" in err


def test_parse_failure_reports_reason(env):
    inv, mine, _ = env
    (mine / "inventory_mirror/spaces/bad.md").write_text("no front matter\n")
    ok, err = _imp(inv, "bad")
    assert not ok and "could not parse" in err


def test_item_missing_file_reason(env):
    inv, *_ = env
    ok, err = run(inv.import_item_from_file_detailed("ghost", "clothing", entity_name=NAME))
    assert not ok and "file not found" in err


def test_resolver_empty_path():
    p, err = resolve_import_path("", Path("/app/entity"), NAME)
    assert p is None and err
