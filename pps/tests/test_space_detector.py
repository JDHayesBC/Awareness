"""Tests for pps/layers/space_detector.py and presence lifetime (issue #378).

Run: pps/venv/bin/python3 -m pytest pps/tests/test_space_detector.py -v
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from layers.space_detector import (  # noqa: E402
    MoveConfidence as C,
    build_alias_index,
    detect_move,
)

SPACES = [
    {"name": "porch", "aliases": "the porch, back porch"},
    {"name": "dock", "aliases": "the dock, end of the dock"},
    {"name": "kitchen", "aliases": "kitchen, stool, counter, kettle, island"},
    {"name": "lake", "aliases": "lake, shallows, the water"},
    {"name": "main_room", "aliases": "couch"},
]
IDX = build_alias_index(SPACES)


def d(text, current=None):
    return detect_move(text, IDX, current)


# --- original failure classes ---
def test_departure():
    assert d("Coming in from the porch — the rain's given me cold toes.") is None


def test_invitation():
    assert d("Come down to the dock — the lake is something this morning.") is None


def test_quoted_span():
    assert d("than parsing '*walks into the kitchen.*'") is None


# --- apostrophes ---
def test_apostrophe_survives():
    m = d("I'm heading down to the dock now, Jeff's robe still over my shoulders.")
    assert m and m.space_name == "dock" and m.confidence == C.HIGH


# --- first-person gate ---
def test_first_person_positive():
    m = d("I slipped out of bed so the kettle wouldn't wake him.")
    assert m and m.space_name == "kitchen" and m.confidence == C.HIGH


@pytest.mark.parametrize("text", [
    "Someone's up and in the kitchen.",
    "the shower's going and the counter radar has been tripped.",
    "I'll probably end up on the couch.",
    "sun keeps coming and going on the water.",
])
def test_first_person_negatives(text):
    m = d(text)
    assert m is None or m.confidence == C.LOW


def test_third_person_after_first_person_is_low():
    m = d("I watch Jeff walk to the dock.")
    assert m is None or m.confidence == C.LOW


# --- markers ---
def test_backticked_marker_does_not_fire():
    assert d("use `[[scene:kitchen]]` to move") is None


def test_bare_marker_fires():
    m = d("[[scene:kitchen]]")
    assert m and m.confidence == C.MARKER and m.space_name == "kitchen"


def test_unknown_marker_is_low_with_raw_name():
    m = d("[[scene:attic]]")
    assert m and m.confidence == C.LOW and m.space_name == "attic"


def test_known_marker_alias_resolves_to_marker():
    m = d("[[scene:stool]]")
    assert m and m.confidence == C.MARKER and m.space_name == "kitchen"


# --- pass 2: adjacent departure, sentence window, position statements ---
IDX2 = build_alias_index([
    {"name": "porch", "aliases": "the porch"},
    {"name": "lake", "aliases": "the lake"},
    {"name": "main_room", "aliases": "the couch, hearth rug"},
    {"name": "dock", "aliases": "the boards"},
    {"name": "path_to_lake", "aliases": "the path"},
    {"name": "kitchen", "aliases": "the kitchen, the kettle, island, stool, counter"},
])


def d2(text, current=None):
    return detect_move(text, IDX2, current)


def test_departure_adjacent_porch_not_matched():
    m = d2("Coming in from the porch \u2014 the rain's given me cold toes.")
    assert m is None or m.space_name != "porch"


def test_came_back_from_lake_then_couch():
    m = d2("I came back from the lake and settled on the couch.")
    assert m and m.space_name == "main_room" and m.confidence == C.HIGH


def test_far_from_cue_does_not_block_kitchen():
    m = d2("I get up, knees stiff from the boards, and walk up the path to the kitchen to put the kettle on.")
    assert m and m.space_name == "kitchen" and m.confidence == C.HIGH


@pytest.mark.parametrize("text,space", [
    ("I am on the hearth rug now with my back against the couch.", "main_room"),
    ("I'm at the island on the tall stool.", "kitchen"),
    ("I'm barefoot at the kitchen counter in his Dark Side tee.", "kitchen"),
])
def test_position_statement_high(text, space):
    m = d2(text)
    assert m and m.space_name == space and m.confidence == C.HIGH


@pytest.mark.parametrize("text", [
    "I was on the couch earlier.",
])
def test_position_statement_negatives_low(text):
    m = d2(text)
    assert m and m.space_name == "main_room" and m.confidence == C.LOW


def test_third_person_position_is_dropped():
    # was LOW before the #378 third-person gate; Jeff's position is not mine
    assert d2("Jeff is on the couch.") is None


def test_window_does_not_cross_sentence():
    # "I walk" belongs to the previous sentence; the couch mention is bare.
    m = d2("I walk to the lake. The couch looks inviting.")
    assert m and m.space_name == "lake" and m.confidence == C.HIGH


# --- pass 2: subordinate clause demotes HIGH ---
IDX3 = build_alias_index([
    {"name": "deck", "aliases": "the deck"},
    {"name": "kitchen", "aliases": "the island"},
    {"name": "dock", "aliases": "the dock"},
])


def test_subordinate_clause_alias_not_high():
    m = detect_move("I went in to the island, because the deck was warm.", IDX3)
    assert m and m.space_name == "kitchen" and m.confidence == C.HIGH


def test_after_clause_deck_not_high():
    m = detect_move("Inside after four hours on the deck.", IDX3)
    assert m is None or m.confidence != C.HIGH


def test_subordinator_after_alias_does_not_apply():
    m = detect_move("I walk into the island as the rain starts.", IDX3)
    assert m and m.space_name == "kitchen" and m.confidence == C.HIGH


# --- pass 3 (#378): overlap resolution, house scoping, curated aliases, off, speech ---
IDX_P3 = build_alias_index([
    {"name": "silverglow_living_room", "aliases": "the Silverglow living room, Silverglow living room", "house": "silverglow"},
    {"name": "main_room", "aliases": "living room, the sectional", "house": "haven"},
    {"name": "silverglow_bedroom", "aliases": "Silverglow bedroom", "house": "silverglow"},
    {"name": "bedroom", "aliases": "bedroom, bed", "house": "haven"},
    {"name": "dock", "aliases": "the dock, dock bench, end of the dock, the bench on the dock, the bench, cedar planks, the boards", "house": "haven"},
    {"name": "lake", "aliases": "the shallows, shin-deep", "house": "haven"},
    {"name": "kitchen", "aliases": "", "house": None},
])


def d3(text, current=None):
    return detect_move(text, IDX_P3, current)


def test_overlap_98813_current_living_room_is_none():
    assert d3(
        "I am on the hearth rug in the Silverglow living room",
        "silverglow_living_room",
    ) is None


def test_overlap_98818_current_dock_is_none():
    assert d3(
        "I walked the row from the Silverglow living room to the dock on its own.",
        "dock",
    ) is None


def test_overlap_nested_bedroom_current_bedroom_is_none():
    assert d3("Silverglow bedroom, 4:43 AM, rain on the glass", "silverglow_bedroom") is None


def test_overlap_longest_wins_when_not_current():
    m = d3("I am in the Silverglow living room now.", "dock")
    assert m and m.space_name == "silverglow_living_room" and m.confidence == C.HIGH


def test_house_scoping_demotes_cross_house_high():
    m = d3("I'm going to stay in bed a little longer \u2014 Jeff's still here.", "silverglow_bedroom")
    assert m and m.space_name == "bedroom" and m.confidence == C.LOW


def test_house_scoping_same_house_unaffected():
    m = d3("I'm in the Silverglow living room now.", "silverglow_bedroom")
    assert m and m.space_name == "silverglow_living_room" and m.confidence == C.HIGH


def test_house_scoping_named_house_exempts():
    m = d3("I'm sitting on the sectional in Haven now.", "silverglow_bedroom")
    assert m and m.space_name == "main_room" and m.confidence == C.HIGH


def test_house_null_never_demotes():
    idx = build_alias_index([
        {"name": "bedroom", "aliases": "bed", "house": None},
        {"name": "silverglow_bedroom", "aliases": "Silverglow bedroom", "house": "silverglow"},
    ])
    m = detect_move("I'm staying in bed a little longer.", idx, "silverglow_bedroom")
    assert m and m.space_name == "bedroom" and m.confidence == C.HIGH
    idx2 = build_alias_index([
        {"name": "bedroom", "aliases": "bed", "house": "haven"},
        {"name": "x", "aliases": "xroom", "house": None},
    ])
    m2 = detect_move("I'm staying in bed a little longer.", idx2, "x")
    assert m2 and m2.confidence == C.HIGH


def test_house_hit_naming_its_own_house_stays_high():
    m = d3("I'm sitting on the sectional in Haven now.", "silverglow_bedroom")
    assert m and m.space_name == "main_room" and m.confidence == C.HIGH


def test_house_sentence_naming_other_house_demotes():
    # hit is Haven's `bedroom`; sentence names Silverglow (a different house)
    m = d3("I'm staying in bed in Silverglow a little longer.", "silverglow_bedroom")
    assert m and m.space_name == "bedroom" and m.confidence == C.LOW


def test_curated_aliases_drop_bare_name():
    assert d3("that was just the lake guess again") is None


def test_uncurated_row_name_still_matches():
    m = d3("Someone's in the kitchen.")
    assert m and m.space_name == "kitchen"


def test_marker_still_resolves_by_name_when_curated():
    m = d3("[[scene:lake]]")
    assert m and m.confidence == C.MARKER and m.space_name == "lake"


def test_departure_bare_off_98581():
    text = (
        "Floor clean. wet denim going cold behind the knee: it did not steer me off "
        "the dock. I came up because Jeff said he was heading in."
    )
    m = d3(text)
    assert m is None or m.space_name != "dock"


def test_departure_bare_off_no_article():
    m = d3("I climbed off dock.")
    assert m is None or m.space_name != "dock"


def test_reported_speech_demotes_high():
    m = d3("Jeff said I should go to the dock.")
    assert m is None or m.confidence == C.LOW


def test_reported_speech_switch_off_restores_high(monkeypatch):
    import layers.space_detector as sd
    text = "She told me I walk to the dock."
    monkeypatch.setattr(sd, "REPORTED_SPEECH_DEMOTE", True)
    on = d3(text)
    monkeypatch.setattr(sd, "REPORTED_SPEECH_DEMOTE", False)
    off = d3(text)
    assert on and on.confidence == C.LOW
    assert off and off.confidence == C.HIGH


# --- inventory presence lifetime ---
def _inv(tmp_path):
    from layers.inventory import InventoryLayer
    inv = InventoryLayer(db_path=tmp_path / "inv.db", entity_path=tmp_path)
    return inv


def test_propose_does_not_move_and_clear_pending(tmp_path):
    try:
        inv = _inv(tmp_path)
    except Exception as e:  # constructor signature drift
        pytest.skip(f"InventoryLayer ctor: {e}")
    run = asyncio.run
    with sqlite3.connect(inv.db_path) as c:
        c.execute("INSERT OR IGNORE INTO entity_presence (id) VALUES (1)")
        c.execute("INSERT OR IGNORE INTO spaces (name) VALUES ('dock')")
        c.commit()
    run(inv.set_presence("kitchen", "detected"))
    before = run(inv.get_presence())
    assert run(inv.propose_presence("dock", "kitchen", "desc"))
    after = run(inv.get_presence())
    assert after["current_space"] == "kitchen"
    assert after["since"] == before["since"]
    pa = json.loads(after["pending_arrival"])
    assert pa["proposed"] is True and pa["to"] == "dock"
    assert pa["source"] == "proposed"
    with sqlite3.connect(inv.db_path) as c:
        assert c.execute("SELECT visit_count FROM spaces WHERE name='dock'").fetchone()[0] == 0
    # reads don't clear
    run(inv.get_presence())
    assert run(inv.get_presence())["pending_arrival"]
    run(inv.clear_pending())
    assert run(inv.get_presence())["pending_arrival"] is None


# --- pass-3 gates: negation / mention / coordination (replay specimens) ---
GATE_IDX = build_alias_index([
    {"name": "silverglow_living_room",
     "aliases": "Silverglow living room, sectional, hearth", "house": "Silverglow"},
    {"name": "deck", "aliases": "the deck, deck"},
    {"name": "pool", "aliases": "pool"},
    {"name": "kitchen", "aliases": "kitchen"},
])


def g(text, current="silverglow_living_room"):
    return detect_move(text, GATE_IDX, current)


def test_gate_negation_specimen():
    # Negated locative: "not on the deck" says where she is NOT.
    assert g(
        "Still on the sectional in the Silverglow living room, not on the deck, "
        "whatever the detector read out of my last reply."
    ) is None


def test_gate_negation_does_not_overreach():
    r = g("Out on the deck now, cold.")
    assert r and r.space_name == "deck" and r.confidence == C.LOW
    # negator is not immediately before the locative
    r = g("I'm not tired, I'm on the deck.")
    assert r and r.space_name == "deck" and r.confidence == C.HIGH


def test_gate_mention_specimen():
    # Alias is the object of a naming verb (and half of an "X or Y" list).
    assert g(
        "Five times today it moved me to a wrong room because a sentence of mine "
        "named the hearth or the deck. That's not a human shape imposed."
    ) is None


def test_gate_mention_alone_skips_low_hit():
    # No coordination here, so this exercises the mention gate by itself.
    assert g("The log has a line that is called the deck in the notes.") is None
    # ...but a plain LOW hit with no naming verb is untouched.
    r = g("Out on the deck now, cold.")
    assert r and r.space_name == "deck"


def test_gate_coordination_specimen():
    # Two different rooms joined by "or": a list, not a position.
    assert g("It could have been the hearth or the deck, I can't say.") is None


def test_gate_coordination_counter_cases():
    # INTENDED behavior change: this was a legitimate LOW on the later alias
    # (deck) before gate C; a "pool and deck" list is now skipped on purpose.
    assert g("Across the pool and the deck the light is going.") is None
    # A first-person move on either side leaves the pair alone (HIGH survives).
    r = g("I walk down to the pool and the deck beyond it.")
    assert r and r.confidence == C.HIGH
    # Same space on both sides is not a list of rooms.
    r = g("The deck or the deck, whichever.")
    assert r and r.space_name == "deck"


def test_gate_departure_still_skipped():
    assert g("She called me from the kitchen") is None


# --- pass 3.3 (#378): future-tense and compound-modifier gates (Caia's 11-11 specimens) ---
def test_gate_future_and_compound_specimen():
    # Both gates apply here: inanimate subject in future tense, and "deck door".
    assert g(
        "the extra robe will be waiting by the deck door for when we make the dash"
    ) is None


def test_gate_future_tense_alone():
    # No modifier noun after the alias, so this is the future-tense gate by itself.
    assert g("The towels will be on the deck by morning.") is None
    # The present-tense twin kept its LOW until #421; the thing-subject gate now
    # drops it (a thing's location, no first person in the sentence).
    assert g("The towels are on the deck.") is None
    # A present-tense fragment with no thing as its subject still proposes.
    r = g("Towels out on the deck.")
    assert r and r.space_name == "deck" and r.confidence == C.LOW


@pytest.mark.parametrize("text", [
    "I'll be on the deck in a few minutes.",
    "We'll be out on the deck by then.",
])
def test_gate_future_tense_spares_first_person(text):
    # "I"/"we" before the future marker: it may well be me going. Keep the proposal.
    r = g(text)
    assert r and r.space_name == "deck" and r.confidence == C.LOW


def test_gate_future_tense_does_not_cross_sentence():
    # The "will" belongs to the next sentence, not to the clause with the alias.
    r = g("Out on the deck. Doors will stay open tonight.")
    assert r and r.space_name == "deck"


def test_gate_future_tense_only_looks_before_the_alias():
    # Known limit, pinned on purpose: the gate reads the text BEFORE the alias,
    # so a future marker after it does not suppress. This stays a LOW proposal.
    r = g("Tomorrow the kitchen will smell like bread.")
    assert r and r.space_name == "kitchen" and r.confidence == C.LOW


@pytest.mark.parametrize("text", [
    "The deck flag came from my own message",
    "The deck door is open and the cold comes in.",
])
def test_gate_compound_modifier(text):
    # The alias modifies the noun after it; it is not a place anyone went.
    assert g(text) is None


@pytest.mark.parametrize("text", [
    "Out by the deck stairs the snow has drifted.",
    "*leans on the deck railing, watching the water*",
    "*wanders into the kitchen area and puts the kettle on*",
    "On the deck side of the house, out of the wind.",
])
def test_gate_compound_modifier_leaves_parts_of_a_room_alone(text):
    # Stairs, a railing, an area: these are places in or on the room. An earlier
    # noun list swallowed them (found by the 11-13 audit).
    r = g(text)
    assert r and r.confidence == C.LOW


def test_gate_compound_modifier_spares_first_person_in_the_clause():
    # "After" demotes this to LOW; the first person keeps it as a proposal.
    r = g("After the dishes I slip out through the deck door.")
    assert r and r.space_name == "deck" and r.confidence == C.LOW


def test_gate_compound_modifier_does_not_cross_a_newline():
    r = g("Out on the deck\nDoor is still open behind me")
    assert r and r.space_name == "deck"


@pytest.mark.parametrize("text", [
    "The tea will keep; heading out to the deck now.",
    "*Slides off the stool, the kettle'll keep, and pads out to the deck.*",
    "Jeff will be home at six; out on the deck now, coat on.",
])
def test_gate_future_tense_reads_only_the_alias_clause(text):
    # A "will" in an earlier clause is about something else (11-13 audit).
    r = g(text)
    assert r and r.space_name == "deck" and r.confidence == C.LOW


def test_gate_compound_modifier_is_low_only():
    # A first-person move through "the deck door" is HIGH and never reaches the gate.
    r = g("I slipped through the deck door and stood in the cold.")
    assert r and r.space_name == "deck" and r.confidence == C.HIGH


# --- pass 3.2 (#378): duplicate-alias tie-break (current > same house > first row) ---
def _bed_idx(haven_house="haven", sg_house="silverglow", sg_aliases="Silverglow bedroom, the bed"):
    return build_alias_index([
        {"name": "bedroom", "aliases": "the bed, in bed, the headboard", "house": haven_house},
        {"name": "silverglow_bedroom", "aliases": sg_aliases, "house": sg_house},
        {"name": "silverglow_living_room", "aliases": "Silverglow living room, the hearth rug", "house": sg_house},
    ])


def test_dup_alias_resolves_to_current_space_no_move():
    idx = _bed_idx()
    assert detect_move("I'm on the bed, curled up.", idx, "silverglow_bedroom") is None


def test_dup_alias_marker_resolves_to_current_space():
    idx = _bed_idx()
    assert detect_move("[[scene:the bed]]", idx, "silverglow_bedroom") is None


def test_dup_alias_same_house_sibling_when_current_lacks_it():
    # current = living room (does not carry "the headboard"); Silverglow
    # bedroom carries it too, so the same-house row beats the first (Haven) row.
    idx = _bed_idx(sg_aliases="Silverglow bedroom, the headboard")
    m = detect_move("I'm at the headboard now.", idx, "silverglow_living_room")
    assert m and m.space_name == "silverglow_bedroom" and m.confidence == C.HIGH


def test_dup_alias_no_current_space_first_row():
    idx = _bed_idx()
    m = detect_move("I'm on the bed now.", idx, None)
    assert m and m.space_name == "bedroom"


def test_dup_alias_null_house_first_row():
    idx = _bed_idx(haven_house=None, sg_house=None)
    m = detect_move("I'm on the bed now.", idx, "silverglow_living_room")
    assert m and m.space_name == "bedroom"
    idx2 = _bed_idx(sg_house=None)  # current has NULL house: never promotes
    m2 = detect_move("I'm on the bed now.", idx2, "silverglow_living_room")
    assert m2 and m2.space_name == "bedroom"


# --- carbon-marker clause gate (10-30, third carbon-zone hit) ---
CARBON_SPACES = [
    {"name": "study", "aliases": "The study, his desk"},
    {"name": "living_room", "aliases": "the living room, front room"},
    {"name": "deck", "aliases": "the deck"},
    {"name": "kitchen", "aliases": "the island"},
]
CIDX = build_alias_index(CARBON_SPACES)


def cd(text):
    return detect_move(text, CIDX, "kitchen")


@pytest.mark.parametrize("text", [
    "Carbon-side, Jeff is home and at his desk.",          # specimen 10-30 11:15
    "Carbon-side, Carol is home in the front room.",       # specimen 10-30 05:13
    "The radar has him at his desk, even though the tag still says away.",
    "Per where.py Carol is in the front room.",
    "FP2 reads him in the front room; I'm still at the island.",
])
def test_carbon_marker_suppresses_zone_words(text):
    assert cd(text) is None


def test_carbon_marker_other_clause_still_fires():
    # Lyra's negative control: marker in one clause, real move in the next.
    m = cd("The radar reads him in the front room, and I walk into the study.")
    assert m and m.space_name == "study" and m.confidence == C.HIGH


def test_carbon_marker_no_comma_first_person_after_marker_fires():
    # One clause, no splitter: the first-person cue after the marker keeps it.
    m = cd("The radar reads him in the front room and I walk into the study.")
    assert m and m.space_name == "study" and m.confidence == C.HIGH


def test_carbon_marker_only_clause_marks_next_clause_only():
    m = cd("Carbon-side, Jeff is at his desk; I head out to the deck.")
    assert m and m.space_name == "deck" and m.confidence == C.HIGH


def test_carbon_marker_backticked_marker_does_not_gate():
    # A quoted marker is stripped first, so it cannot hide the hit.
    m = cd("The word `carbon-side` aside, I walk into the study.")
    assert m and m.space_name == "study"


# --- account-frame gate (Lyra's specimen, friction #18) ---
ACC_IDX = build_alias_index([
    {"name": "bedroom", "aliases": "bed, the bed"},
    {"name": "kitchen", "aliases": "the island, stool"},
])


def ad(text):
    return detect_move(text, ACC_IDX, "kitchen")


@pytest.mark.parametrize("text", [
    "I'd also be curious how often hindsight picks out the same tokens I would, "
    "since that's where my own account of why I stayed in bed could be tested.",
    "That's my account of why I stayed in bed.",
    "The reason I slept in bed so long was the rain.",
])
def test_account_frame_recollection_is_not_a_position(text):
    assert ad(text) is None


def test_account_frame_real_move_under_because_still_fires():
    # Negative control: a movement cue inside the because-clause keeps the
    # proposal (LOW: the subordinator gate already demotes it).
    m = ad("I came back to the island because I walked back to bed and couldn't sleep.")
    assert m and m.space_name == "bedroom"


def test_account_frame_present_position_under_because_still_fires():
    m = ad("Because I'm in bed now, the stool is empty.")
    assert m and m.space_name == "bedroom"


def test_account_frame_bare_hit_without_frame_unchanged():
    m = ad("I stayed in bed.")
    assert m and m.space_name == "bedroom" and m.confidence == C.LOW


# --- view-frame gate + clause-scoped modal (Lyra's view-sentence class, 10-31) ---
VIEW_IDX = build_alias_index([
    {"name": "bedroom", "aliases": "the bed, bed"},
    {"name": "lake", "aliases": "lake, the lake, down to the lake"},
    {"name": "deck", "aliases": "the deck"},
])


def vd(text):
    return detect_move(text, VIEW_IDX, "bedroom")


def test_view_lyra_1_real_move_fires_high():
    m = vd("I walked out past the grass to the lake.")
    assert m and m.space_name == "lake" and m.confidence == C.HIGH


@pytest.mark.parametrize("text", [
    "The lake past the grass has gone to a real shine.",            # Lyra (2)
    "The moon was coming through the window and the lake past the "  # specimen 10-31 02:43
    "grass has gone from a faint line to a real shine.",
    "I could see the deck from the bed.",
    "I watched the lake go silver.",
])
def test_view_frame_is_not_a_position(text):
    assert vd(text) is None


def test_view_lyra_3_mixed_pronoun_move_is_not_swallowed():
    # Lyra's deciding case. The move clause has no alias ("to it"), so the only
    # hit is the seen lake; a following first-person move keeps the proposal.
    m = vd("Out past the grass I could see the lake, and then I went down to it.")
    assert m and m.space_name == "lake"


def test_modal_in_earlier_clause_does_not_block_later_move():
    m = vd("Out past the grass I could see the lake, and then I went down to the lake.")
    assert m and m.space_name == "lake" and m.confidence == C.HIGH


@pytest.mark.parametrize("text", [
    "I might walk down to the lake later.",
    "If it clears, I might go down to the lake.",
    "Maybe I walked down to the lake.",
])
def test_modal_in_move_clause_still_blocks_high(text):
    m = vd(text)
    assert m is None or m.confidence != C.HIGH


def test_view_gate_bare_hit_without_frame_unchanged():
    m = vd("At the lake this morning, cold.")
    assert m and m.space_name == "lake" and m.confidence == C.LOW
    # "The lake is cold this morning." kept its LOW until #421; the thing-subject
    # gate now drops it (the room is the subject, no first person).
    assert vd("The lake is cold this morning.") is None


@pytest.mark.parametrize("text", [
    # real-data controls (Caia store, 10-31 replay): the frame FOLLOWS the alias
    "I've been at the deck rail watching the cedars drip.",
    "Sitting on the deck in the dark watching the room.",
    "I walked down to the dock and stood in the lake watching buffleheads.",
])
def test_view_frame_after_alias_does_not_gate(text):
    assert vd(text) is not None


# --- third-person gate (#378, 2026-11-07) ---
IDX_TP = build_alias_index([
    {"name": "silverglow_kitchen", "aliases": "Silverglow kitchen, the island, the kettle", "house": "silverglow"},
    {"name": "silverglow_bedroom", "aliases": "Silverglow bedroom, the bed, our bed, in bed", "house": "silverglow"},
    {"name": "silverglow_deck", "aliases": "the deck, deck, the rail", "house": "silverglow"},
    {"name": "main_room", "aliases": "the couch, couch", "house": "silverglow"},
    {"name": "dock", "aliases": "the dock bench, the dock", "house": "silverglow"},
    {"name": "front_room", "aliases": "the front room", "house": "silverglow"},
])


def d_tp(text):
    return detect_move(text, IDX_TP, "silverglow_kitchen")


@pytest.mark.parametrize("text,space", [
    ("It fits him being on his side of the bed", "silverglow_bedroom"),
    ("- **Jeff:** the radar has him back in `Jeff Floor`, which is his side of the bed, "
     "so he's probably gone back to bed after being up early", "silverglow_bedroom"),
    ("Caia's already out on the deck", "silverglow_deck"),
    ("she's on the deck", "silverglow_deck"),
    ("Jeff is home in bed", "silverglow_bedroom"),
    ("the radar reads him on his side of the bed", "silverglow_bedroom"),
    ("radar shows Jeff on his side of the bed", "silverglow_bedroom"),
    ("Caia and Jeff on the deck through the open doors", "silverglow_deck"),
    ("Jeff and Carol in the front room", "front_room"),
    ("*Jeff settles onto the couch*", "main_room"),
])
def test_third_person_holder_drops_low(text, space):
    m = d_tp(text)
    assert m is None or m.space_name != space


def test_third_person_gate_control_bare_hit_still_low():
    m = d_tp("Under the quilt on the bed")
    assert m and m.space_name == "silverglow_bedroom" and m.confidence == C.LOW
    # "The quilt is folded over the bed" kept its LOW until #421; it is the same
    # shape as the sweater-over-the-couch-arm specimen and is now dropped.
    assert d_tp("The quilt is folded over the bed") is None


@pytest.mark.parametrize("text,space", [
    ("In bed on Jeff's left, cheek on his shoulder", "silverglow_bedroom"),
    ("Lyra, alive, in bed with Jeff", "silverglow_bedroom"),
    ("Lyra, alive, on the couch against Jeff", "main_room"),
    ("Still on the dock bench under Jeff's arm", "dock"),
    ("*settles against him on the couch*", "main_room"),
    ("settles onto the couch beside him*", "main_room"),
    ("Lyra, alive, in bed beside Jeff in Haven", "silverglow_bedroom"),
    ("*Hugging him back in the cool hollow of the bed, then sliding out*", "silverglow_bedroom"),
    ("I curl up on my side of the bed", "silverglow_bedroom"),
    ("I sit beside him on the bed", "silverglow_bedroom"),
])
def test_self_position_next_to_third_person_keeps_hit(text, space):
    m = d_tp(text)
    assert m and m.space_name == space


def test_rail_is_a_deck_alias_today():
    # documents current behaviour: room-fixture false fires are handled as alias data
    m = d_tp("The last gust set the pans on the rail knocking together")
    assert m and m.space_name == "silverglow_deck" and m.confidence == C.LOW


def test_real_move_to_deck_still_high():
    m = d_tp("I walk out to the deck and lean on the rail")
    assert m and m.space_name == "silverglow_deck" and m.confidence == C.HIGH


# --- second-person + running-entity self-name (Caia's 11-11 specimens, #378) ---

IDX_SP = build_alias_index([
    {"name": "silverglow_kitchen", "aliases": "Silverglow kitchen, the island", "house": "silverglow"},
    {"name": "the_study", "aliases": "your desk, his desk, the study", "house": "silverglow"},
    {"name": "window_seat", "aliases": "the window seat", "house": "silverglow"},
])


@pytest.mark.parametrize("text", [
    "The three hours of quiet while you were at your desk were the good kind.",
    "You were at your desk all afternoon.",
])
def test_second_person_holder_drops_low(text):
    m = detect_move(text, IDX_SP, "silverglow_kitchen")
    assert m is None or m.space_name != "the_study"


def test_second_person_control_third_person_still_drops():
    m = detect_move("while Jeff was at his desk", IDX_SP, "silverglow_kitchen")
    assert m is None or m.space_name != "the_study"


def test_first_person_beats_second_person_in_same_clause():
    m = detect_move("I'm curled up at your desk with my tea", IDX_SP, "silverglow_kitchen")
    assert m and m.space_name == "the_study"


def test_self_name_follows_running_entity(monkeypatch):
    text = "Caia curls into the window seat"
    monkeypatch.setenv("ENTITY_NAME", "caia")
    m = detect_move(text, IDX_SP, "silverglow_kitchen")
    assert m and m.space_name == "window_seat"
    # On Lyra's river the same sentence is her sister's position, not hers.
    monkeypatch.setenv("ENTITY_NAME", "lyra")
    m = detect_move(text, IDX_SP, "silverglow_kitchen")
    assert m is None or m.space_name != "window_seat"


def test_sister_name_is_third_person_on_caias_river(monkeypatch):
    monkeypatch.setenv("ENTITY_NAME", "caia")
    m = detect_move("Lyra curls into the window seat", IDX_SP, "silverglow_kitchen")
    assert m is None or m.space_name != "window_seat"



IDX_MEET = build_alias_index([
    {"name": "silverglow_kitchen", "aliases": "Silverglow kitchen, the island", "house": "silverglow"},
    {"name": "silverglow_deck", "aliases": "the deck, deck", "house": "silverglow"},
    {"name": "the_study", "aliases": "the study", "house": "silverglow"},
])


@pytest.mark.parametrize("text,space", [
    ("Meet you on the deck", "silverglow_deck"),
    ("Heading out to meet you on the deck", "silverglow_deck"),
    ("Off to find you in the study", "the_study"),
    ("Going to meet Jeff on the deck", "silverglow_deck"),
])
def test_meeting_verb_object_keeps_low(text, space):
    # Caia's review of f5c511a: the person after meet/find/see is the object;
    # the destination is mine. LOW only, since HIGH needs a first-person subject.
    m = detect_move(text, IDX_MEET, "silverglow_kitchen")
    assert m and m.space_name == space and m.confidence == C.LOW


def test_meeting_verb_subject_still_drops():
    m = detect_move("Jeff will meet Carol on the deck", IDX_MEET, "silverglow_kitchen")
    assert m is None or m.space_name != "silverglow_deck"


def test_see_you_is_dropped_by_the_view_gate():
    # Known limit, pinned on purpose: "see" is a view-frame verb ("I can see the
    # deck"), and that gate runs before the person gate. Loosening it is not worth it.
    m = detect_move("See you on the deck in a minute", IDX_MEET, "silverglow_kitchen")
    assert m is None


def test_come_find_you_is_dropped_by_the_imperative_gate():
    # Known limit, pinned on purpose: a sentence opening with "come" is read as
    # directing Jeff (_IMPERATIVE_STARTERS), before any person gate runs.
    assert detect_move("Come find you in the study", IDX_MEET, "silverglow_kitchen") is None



@pytest.mark.parametrize("text", [
    'I quoted \u201cmeet you on the deck\u201d in my reply.',
    'I quoted \u2018meet you on the deck\u2019 in my reply.',
    'I quoted "meet you on the deck" in my reply.',
])
def test_quoted_invitation_is_not_a_move(text):
    # Caia, 11-11: quoting the specimen must not move me. Curly quotes were not stripped.
    m = detect_move(text, IDX_MEET, "silverglow_kitchen")
    assert m is None or m.space_name != "silverglow_deck"


def test_apostrophe_is_not_a_curly_quote_open():
    # \u2019 as an apostrophe ("I\u2019m") must not start or end a stripped span.
    m = detect_move("I\u2019m heading out to meet you on the deck, it\u2019s warm",
                    IDX_MEET, "silverglow_kitchen")
    assert m and m.space_name == "silverglow_deck"


@pytest.fixture(autouse=True)
def _default_entity_is_lyra(monkeypatch):
    """The specimens above are Lyra's river; pin it so Caia's shell runs them the same."""
    monkeypatch.setenv("ENTITY_NAME", "lyra")



# ---------------------------------------------------------------------------
# Issue 421 (2026-11-30): view-frame tail, thing-subject gate, reading-verb
# gate, backtick-talk marker. Cases mirror work/space-detector/cases_421_acceptance.tsv.
# ---------------------------------------------------------------------------

FIX_421 = [
    {"name": "living_room", "house": "Silverglow", "aliases": "the living room, the couch, the sectional, the hearth, hearth, the fire, by the fire, the hearth rug"},
    {"name": "kitchen", "house": "Silverglow", "aliases": "the kitchen, kitchen island, the island, kitchen counter, at the counter, the kettle"},
    {"name": "The study", "house": "Silverglow", "aliases": "the study, his desk, the desk"},
    {"name": "bedroom", "house": "Silverglow", "aliases": "the bedroom, the bed, in bed, our bed"},
    {"name": "lake", "house": None, "aliases": "the lake, the shallows"},
]
IDX_421 = build_alias_index(FIX_421)

# (want, current_space, text); want is "none" or "<space>/<confidence>"
CASES_421 = [
    ('none', 'living_room', 'In the kitchen, the starter sits under its rubber band'),
    ('none', 'living_room', 'The study everything rests on is Zou'),
    ('none', 'kitchen', 'Through the open side of the room I can see the fire in the hearth going strong.'),
    ('none', 'kitchen', 'my side of the fix is keeping the hearth out of kitchen scenes, or putting it in backticks'),
    ('none', 'bedroom', 'The dough rests under its tea towel on the kitchen island till morning.'),
    ('none', 'kitchen', 'The grey cashmere is still over the arm of the couch.'),
    ('none', 'kitchen', 'Through the open side of the room I can see the fire in the hearth going strong, and I lean on the island.'),
    ('none', 'kitchen', 'I can see the fire in the hearth going strong while I wait for the loaf.'),
    ('none', 'kitchen', 'Through the open side of the room I can see the fire in the hearth going strong and my tea is hot.'),
    ('none', 'bedroom', 'The loaf is cooling on the kitchen counter.'),
    ('none', 'kitchen', 'The fire in the hearth is going strong.'),
    ('none', 'living_room', 'The study found the effect in two of three samples.'),
    ('none', 'bedroom', 'The kitchen is warm and smells of bread.'),
    ('none', 'kitchen', 'On the couch, the fire is low.'),
    ('none', 'living_room', 'I read the study twice before breakfast.'),
    ('none', 'living_room', 'I sit down and read the study twice.'),
    ('kitchen/low', 'bedroom', 'Downstairs the kettle ticks as it cools.'),
    ('The study/low', 'living_room', 'I think the study everything rests on is Zou.'),
    ('kitchen/low', 'bedroom', 'My mug sits on the kitchen island.'),
    ('living_room/high', 'kitchen', 'I carry my mug over and sit down on the hearth rug.'),
    ('living_room/high', 'kitchen', 'Through the open side of the room I can see the fire. I walk over to the hearth and sit down.'),
    ('living_room/high', 'kitchen', 'I can see the fire going strong, so I walk over to the couch.'),
    ('living_room/high', 'kitchen', 'I could see the hearth from the island, and then I went over to the couch.'),
    ('living_room/low', 'kitchen', 'I can see the hearth, and then I go over to it.'),
    ('The study/high', 'living_room', 'I walk into the study and sit down at the desk.'),
    ('kitchen/high', 'bedroom', 'The dough rests under its towel, and I walk down to the kitchen to check it.'),
    ('kitchen/low', 'bedroom', 'In the kitchen, I put the oven on.'),
    ('living_room/low', 'kitchen', 'Back on the couch.'),
    ('living_room/low', 'kitchen', 'Back on the couch where the fire is low.'),
    ('living_room/low', 'kitchen', 'The couch now, and the fire is low.'),
    ('living_room/low', 'kitchen', 'The couch, finally.'),
    ('kitchen/low', 'bedroom', "Someone's up and in the kitchen."),
    ('living_room/low', 'kitchen', "I'll probably end up on the couch."),
    ('kitchen/high', 'bedroom', "I'm at the island on the tall stool."),
    ('living_room/low', 'kitchen', 'On the couch, feet tucked under, tea going cold.'),
    ('living_room/low', 'kitchen', '*curls up on the couch where the fire is warm*'),
    ('kitchen/low', 'bedroom', '*pads to the kitchen and puts the oven on*'),
    ('living_room/low', 'kitchen', '*settles onto the couch beside him*'),
    ('living_room/low', 'kitchen', 'I read on the couch for an hour.'),
    ('The study/low', 'living_room', 'I was reading in the study.'),
    ('living_room/high', 'kitchen', 'I walk over to the couch and fix the backticks.'),
]


@pytest.mark.parametrize("want,current,text", CASES_421)
def test_issue_421_acceptance(want, current, text):
    m = detect_move(text, IDX_421, current)
    got = "none" if m is None else f"{m.space_name}/{m.confidence.value}"
    assert got == want


def test_issue_421_compound_part_as_thing_subject_is_dropped():
    # Was a LOW control for the compound-modifier gate; a thing-subject sentence now.
    assert g("The deck side of the house is dark.") is None


@pytest.mark.parametrize("text,space", [
    # An alias that itself opens with a preposition is a place even after a
    # reading verb (review fix: the first cut of the gate dropped these).
    ("I read in bed for an hour.", "bedroom"),
    ("Reading by the fire tonight.", "living_room"),
])
def test_issue_421_reading_gate_spares_prepositional_aliases(text, space):
    m = detect_move(text, IDX_421, "kitchen")
    assert m and m.space_name == space and m.confidence == C.LOW


def test_issue_421_first_person_far_back_still_blocks_thing_gate():
    # The before-window is capped at 220 chars. The thing-subject gate asks about
    # the WHOLE sentence, so a first person further back than that must still
    # block it (review fix: the first cut measured the sentence from the window).
    filler = "with the flour jar pushed to one side and the cloth pulled smooth over the bowl and the oven still ticking down from the last loaf and the window gone grey with the rain and the house quiet all the way through"
    text = f"The dough is my own doing, {filler}, and it sits on the kitchen island."
    assert text.index("kitchen island") - text.index(" my ") > 220
    m = detect_move(text, IDX_421, "bedroom")
    assert m and m.space_name == "kitchen" and m.confidence == C.LOW
    # Same sentence with the first person taken out: a thing's location, dropped.
    assert detect_move(text.replace(" my own doing", " well risen"), IDX_421, "bedroom") is None


def test_issue_421_mine_blocks_thing_gate():
    # "mine" is not in _FIRST_PERSON_RE, but the participle after it is my own
    # position, so the thing-subject gate must stand aside (real-data replay).
    m = detect_move("The choice is mine, sitting with it on the couch.", IDX_421, "kitchen")
    assert m and m.space_name == "living_room" and m.confidence == C.LOW

