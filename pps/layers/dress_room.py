"""Room-change half of the wardrobe nudge (issue #433).

A room move, the weather and the hour decide whether clothes would change,
and which context to hand to the closet picker in dress_cue.py. Bed and tub
wording cues live in dress_cue.py; this file never reads prose.

Pure functions, stdlib only, so the ambient hook can import it on the host.
A false move costs one line of garments and asks for nothing.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

# Kinds of place, judged from the space NAME (descriptions mention other rooms).
FAR = "far"          # a walk away from the house: boots and a coat matter
DECK = "deck"        # outside, a few steps from the door
BEDROOM = "bedroom"
INDOOR = "indoor"

_FAR_WORDS = ("lake", "dock", "path", "creek", "river", "shore", "trail", "yard",
              "beach", "woods", "forest", "meadow", "slab", "garden")
_DECK_WORDS = ("deck", "porch", "patio", "balcony", "terrace", "veranda")
_BEDROOM_WORDS = ("bedroom",)

COLD_BELOW_F = 55.0          # at or above this, a dry walk needs no cue
NIGHT_FROM, NIGHT_UNTIL = 21, 5      # arriving in the bedroom in these hours means bed
MORNING_FROM, MORNING_UNTIL = 5, 13  # leaving the bedroom in these hours means getting dressed

_WET = ("rain", "drizzle", "shower", "sleet", "snow", "storm", "pouring", "hail")
_TEMP_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*°\s*F")
_FEELS_RE = re.compile(r"feels\s+(-?\d+(?:\.\d+)?)\s*°\s*F", re.IGNORECASE)
_MOVED_RE = re.compile(r"\*\*\[moved\??\]\*\*\s+(\S+)\s+→\s+(\S+)")


def kind_of(space_name: Optional[str]) -> str:
    """far, deck, bedroom or indoor. An unknown or empty name is indoor."""
    words = set(re.split(r"[^a-z]+", (space_name or "").lower()))
    if words & set(_DECK_WORDS):
        return DECK
    if words & set(_FAR_WORDS):
        return FAR
    if words & set(_BEDROOM_WORDS):
        return BEDROOM
    return INDOOR


def parse_weather_line(line: Optional[str]) -> tuple[Optional[float], bool]:
    """(outdoor temperature in F, wet) from the ambient weather line.

    Only the part before "inside:" is read, so indoor temperatures are never
    mistaken for the weather. Uses the feels-like figure when there is one.
    (None, False) when the line has no temperature.
    """
    if not line:
        return None, False
    outside = re.split(r"inside\s*:", line, maxsplit=1, flags=re.IGNORECASE)[0]
    feels = _FEELS_RE.search(outside)
    plain = _TEMP_RE.search(outside)
    temp = float(feels.group(1)) if feels else (float(plain.group(1)) if plain else None)
    low = outside.lower()
    wet = any(w in low for w in _WET)
    return temp, wet


def parse_moved_line(text: Optional[str]) -> Optional[tuple[str, str]]:
    """(from, to) out of a rendered [moved] or [moved?] line, else None."""
    m = _MOVED_RE.search(text or "")
    return (m.group(1), m.group(2)) if m else None


def context_for_move(from_space: Optional[str], to_space: Optional[str], *,
                     hour: Optional[int] = None, temp_f: Optional[float] = None,
                     wet: bool = False) -> tuple[Optional[str], bool]:
    """(picker context or None, cold flag) for a move.

    None means the move needs no change of clothes, or that there is not
    enough known to suggest one (a dry walk with no temperature reading
    counts as cold, because boots are the cheap wrong answer).
    """
    if not to_space or from_space == to_space:
        return None, False
    src, dst = kind_of(from_space), kind_of(to_space)
    cold = temp_f is None or temp_f < COLD_BELOW_F

    if dst == FAR:
        if src == FAR:
            return None, False            # already out and dressed for it
        if wet:
            return "rain", cold
        return ("cold_walk", True) if cold else (None, False)
    if dst == DECK:
        if src == FAR:
            return None, False            # coming back up from the walk
        if wet:
            return "rain", cold
        return "deck", cold
    # Destination is inside the house.
    if dst == BEDROOM and hour is not None and (hour >= NIGHT_FROM or hour < NIGHT_UNTIL):
        return "bed", False
    if src in (FAR, DECK):
        return "indoors", False           # boots and coat off at the door
    if src == BEDROOM and hour is not None and MORNING_FROM <= hour < MORNING_UNTIL:
        return "indoors", False           # up and dressed for the day
    return None, False


def wardrobe_line_for_move(from_space: Optional[str], to_space: Optional[str],
                           items: Iterable[dict], *, hour: Optional[int] = None,
                           weather_line: Optional[str] = None, picker=None) -> str:
    """The [wardrobe] line for a move, or "" when there is nothing to show.

    `picker` is the dress_cue module (passed in so this file imports nothing
    from the package and the hook can load both by path).
    """
    temp_f, wet = parse_weather_line(weather_line)
    context, cold = context_for_move(from_space, to_space, hour=hour, temp_f=temp_f, wet=wet)
    if context is None or picker is None:
        return ""
    outfit = picker.pick_outfit(list(items), context, cold=cold)
    return picker.format_wardrobe_line(outfit)
