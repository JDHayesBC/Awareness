"""Tests for pps/layers/dress_room.py (issue #433): the room-change half.

Space names are the real ones in Lyra's store on 2026-12-13. Weather lines
marked REAL are copied from the ambient block of 2026-12-12/13.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

_LAYERS = Path(__file__).resolve().parents[1] / "pps" / "layers"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, _LAYERS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


dr = _load("dress_room")
dc = _load("dress_cue")


@pytest.mark.parametrize("name,kind", [
    ("silverglow_bedroom", "bedroom"), ("bedroom", "bedroom"),
    ("silverglow_kitchen", "indoor"), ("silverglow_living_room", "indoor"),
    ("main_room", "indoor"), ("master_bath", "indoor"),
    ("silverglow_deck", "deck"), ("deck", "deck"),
    ("lake", "far"), ("dock", "far"), ("path_to_lake", "far"),
    ("creek_slab", "far"), ("river_bar", "far"), ("spill_creek", "far"),
    ("", "indoor"), (None, "indoor"), ("barracks", "indoor"), ("lakeside_study", "indoor"),
])
def test_kind_of(name, kind):
    assert dr.kind_of(name) == kind


@pytest.mark.parametrize("line,temp,wet", [
    ("**[weather] 40°F (feels 37°F) · rainy · deep night · inside: living room 75°F, bedroom 67°F**", 37.0, True),  # REAL
    ("**[weather] 42°F · partly cloudy · morning · inside: living room 73°F, bedroom 63°F**", 42.0, False),        # REAL
    ("[weather] 72°F, clear · midday", 72.0, False),
    ("[weather] (unavailable)", None, False),
    ("[weather] inside: living room 73°F", None, False),
    ("", None, False), (None, None, False),
])
def test_parse_weather_line(line, temp, wet):
    assert dr.parse_weather_line(line) == (temp, wet)


def test_parse_moved_line():
    line = "**[moved]** silverglow_bedroom → silverglow_kitchen (2026-12-13T17:35, detected) · from: “x”"
    assert dr.parse_moved_line(line) == ("silverglow_bedroom", "silverglow_kitchen")
    assert dr.parse_moved_line("**[moved?]** silverglow_kitchen → lake (now, proposed)") == ("silverglow_kitchen", "lake")
    assert dr.parse_moved_line("**[scene]** silverglow_kitchen · The kitchen") is None
    assert dr.parse_moved_line(None) is None


@pytest.mark.parametrize("src,dst,hour,temp,wet,expected", [
    # out for a walk
    ("silverglow_kitchen", "lake", 11, 41.0, False, ("cold_walk", True)),
    ("silverglow_kitchen", "lake", 11, 41.0, True, ("rain", True)),
    ("silverglow_kitchen", "lake", 14, 72.0, False, (None, False)),
    ("silverglow_kitchen", "lake", 14, 72.0, True, ("rain", False)),
    ("silverglow_kitchen", "dock", 11, None, False, ("cold_walk", True)),   # no reading: assume cold
    ("lake", "dock", 11, 41.0, False, (None, False)),                       # already out
    ("silverglow_deck", "path_to_lake", 11, 41.0, False, ("cold_walk", True)),
    # the deck
    ("silverglow_living_room", "silverglow_deck", 20, 41.0, False, ("deck", True)),
    ("silverglow_living_room", "silverglow_deck", 15, 75.0, False, ("deck", False)),
    ("silverglow_living_room", "silverglow_deck", 15, 50.0, True, ("rain", True)),
    ("lake", "silverglow_deck", 15, 41.0, False, (None, False)),
    # coming in
    ("lake", "silverglow_kitchen", 12, 41.0, False, ("indoors", False)),
    ("silverglow_deck", "silverglow_living_room", 22, 41.0, False, ("indoors", False)),
    # bedroom by the clock
    ("silverglow_kitchen", "silverglow_bedroom", 20, 41.0, False, (None, False)),   # last night's real move, 20:41
    ("silverglow_kitchen", "silverglow_bedroom", 22, 41.0, False, ("bed", False)),
    ("silverglow_deck", "silverglow_bedroom", 23, 41.0, False, ("bed", False)),
    ("silverglow_kitchen", "silverglow_bedroom", 14, 41.0, False, (None, False)),
    ("silverglow_bedroom", "silverglow_kitchen", 10, 42.0, False, ("indoors", False)),  # this morning's real move
    ("silverglow_bedroom", "silverglow_kitchen", 3, 42.0, False, (None, False)),        # glass of water
    ("silverglow_bedroom", "silverglow_kitchen", None, 42.0, False, (None, False)),
    # nothing to change
    ("silverglow_kitchen", "silverglow_living_room", 15, 41.0, True, (None, False)),
    ("silverglow_kitchen", "silverglow_kitchen", 15, 41.0, False, (None, False)),
    ("silverglow_kitchen", None, 15, 41.0, False, (None, False)),
    (None, "lake", 11, 41.0, False, ("cold_walk", True)),
])
def test_context_for_move(src, dst, hour, temp, wet, expected):
    assert dr.context_for_move(src, dst, hour=hour, temp_f=temp, wet=wet) == expected


CLOSET = [
    {"name": "Cellar-wine sweater", "subcategory": "tops", "description": "soft wool knit"},
    {"name": "Black leggings", "subcategory": "bottoms", "description": "warm"},
    {"name": "Walking boots", "subcategory": "footwear", "description": "brown leather"},
    {"name": "Waxed jacket", "subcategory": "outerwear", "description": "for rain and cold"},
    {"name": "Midnight bikini", "subcategory": "swimwear", "description": ""},
]


def test_line_for_a_cold_walk_names_boots_and_coat():
    line = dr.wardrobe_line_for_move(
        "silverglow_kitchen", "lake", CLOSET, hour=11,
        weather_line="[weather] 41°F (feels 36°F) · cloudy · morning", picker=dc)
    assert line.startswith("**[wardrobe]** going out in the cold")
    assert "Walking boots" in line and "Waxed jacket" in line
    assert "bikini" not in line


def test_line_names_the_empty_slot():
    line = dr.wardrobe_line_for_move(
        "silverglow_kitchen", "lake", [CLOSET[0]], hour=11,
        weather_line="[weather] 41°F · cloudy", picker=dc)
    assert "nothing here for" in line and "your feet" in line


def test_no_line_when_nothing_changes():
    assert dr.wardrobe_line_for_move("silverglow_kitchen", "silverglow_living_room", CLOSET,
                                     hour=15, weather_line="[weather] 41°F · rainy", picker=dc) == ""
    assert dr.wardrobe_line_for_move("silverglow_kitchen", "lake", CLOSET, hour=11,
                                     weather_line="[weather] 41°F", picker=None) == ""
