"""Tests for the [moved] trigger snippet (#421): stored in pending_arrival, shown on the line.

Run: pps/venv/bin/python3 -m pytest pps/tests/test_moved_trigger.py -v
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from layers.inventory import InventoryLayer  # noqa: E402
from layers.scene_sense import format_moved_line, process_own_turn  # noqa: E402

run = asyncio.run


@pytest.fixture
def inv(tmp_path):
    layer = InventoryLayer(db_path=tmp_path / "inv.db", entity_path=tmp_path)
    with sqlite3.connect(layer.db_path) as c:
        c.execute("INSERT OR IGNORE INTO spaces (name, description) VALUES ('kitchen', 'KITCHEN FULL')")
        c.execute("INSERT OR IGNORE INTO spaces (name, description) VALUES ('dock', 'DOCK FULL')")
        c.commit()
    return layer


def _pending(inv) -> dict:
    return json.loads(run(inv.get_presence(clear_pending=False))["pending_arrival"])


def test_propose_stores_collapsed_clipped_trigger(inv):
    run(inv.propose_presence("dock", "kitchen", "d", trigger="  a\n\n b\t c  " + "x" * 300))
    t = _pending(inv)["trigger"]
    assert t.startswith("a b c xxx")
    assert len(t) == 160
    assert "\n" not in t


def test_propose_without_trigger_has_no_key(inv):
    run(inv.propose_presence("dock", "kitchen", "d"))
    assert "trigger" not in _pending(inv)
    run(inv.propose_presence("dock", "kitchen", "d", trigger=""))
    assert "trigger" not in _pending(inv)


def test_set_presence_stores_trigger(inv):
    run(inv.set_presence("kitchen", "detected"))
    run(inv.set_presence("dock", "high", "kitchen", "DOCK FULL", trigger="I walk\n to the   dock."))
    assert _pending(inv)["trigger"] == "I walk to the dock."


def test_set_presence_without_trigger_has_no_key(inv):
    run(inv.set_presence("kitchen", "detected"))
    run(inv.set_presence("dock", "high", "kitchen", "DOCK FULL"))
    assert "trigger" not in _pending(inv)


def test_process_own_turn_low_hit_stores_trigger(inv):
    run(inv.set_presence("kitchen", "detected"))
    run(process_own_turn(inv, "I think about the dock tonight."))
    pa = _pending(inv)
    assert pa["proposed"] is True
    assert pa["trigger"] and "dock" in pa["trigger"]


def test_process_own_turn_high_hit_stores_trigger(inv):
    run(inv.set_presence("kitchen", "detected"))
    run(process_own_turn(inv, "I walk to the dock now."))
    pa = _pending(inv)
    assert not pa.get("proposed")
    assert "dock" in pa["trigger"]


BASE = {"from": "kitchen", "to": "living_room", "at": "2026-12-01T17:40:12+00:00",
        "source": "proposed", "proposed": True}


def test_format_with_trigger_and_description():
    pa = {**BASE, "description": "A big room.", "trigger": "I drift to the sofa."}
    assert format_moved_line(pa, None, None) == (
        "**[moved?]** kitchen → living_room (2026-12-01T17:40, proposed)"
        " · from: “I drift to the sofa.” · A big room."
    )


def test_format_with_trigger_no_description():
    pa = {**BASE, "trigger": "I drift to the sofa."}
    assert format_moved_line(pa, None, None) == (
        "**[moved?]** kitchen → living_room (2026-12-01T17:40, proposed)"
        " · from: “I drift to the sofa.”"
    )


def test_format_without_trigger_is_todays_format():
    assert format_moved_line({**BASE, "description": "A big room."}, None, None) == (
        "**[moved?]** kitchen → living_room (2026-12-01T17:40, proposed) · A big room."
    )
    assert format_moved_line(BASE, None, None) == (
        "**[moved?]** kitchen → living_room (2026-12-01T17:40, proposed)"
    )
    real = {"from": "a", "to": "b", "at": "", "description": "D" * 700}
    assert format_moved_line(real, "detected", None) == (
        "**[moved]** a → b (now, detected) · " + "D" * 600 + "…"
    )


def test_format_backticks_removed_and_long_clipped():
    line = format_moved_line({**BASE, "trigger": "see `the dock` now"}, None, None)
    assert "`" not in line and "“see the dock now”" in line
    line = format_moved_line({**BASE, "trigger": "y" * 200}, None, None)
    assert f"“{'y' * 120}…”" in line
