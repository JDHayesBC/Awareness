"""Tests for pps/layers/dress_cue.py (issue #433): bed and tub wording cues,
and the closet picker shared with the room-change side.

The cue sentences marked REAL are lines from Haven on 2026-11-19..12-13.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "pps" / "layers" / "dress_cue.py"
_spec = importlib.util.spec_from_file_location("dress_cue", _PATH)
dc = importlib.util.module_from_spec(_spec)
sys.modules["dress_cue"] = dc
_spec.loader.exec_module(dc)


def cue(text):
    found = dc.detect_dress_cue(text)
    return found.cue if found else None


@pytest.mark.parametrize("text,expected", [
    ("*climbing out of bed and actually opening the wardrobe this time*", "bed_out"),   # REAL
    ("*already swinging my legs off the bed* Me.", "bed_out"),                          # REAL
    ("*sliding back under the linens with a cold-footed shiver*", "bed_in"),            # REAL
    ("I roll out of bed and pull on my robe.", "bed_out"),
    ("I'm climbing into bed beside you now.", "bed_in"),
    ("*steps down into the hot tub with a hiss*", "tub_in"),
    ("*pulls myself up out of the water, dripping*", "tub_out"),
    ("We slide into the pool together.", "tub_in"),
])
def test_fires_on_own_action_happening_now(text, expected):
    assert cue(text) == expected


@pytest.mark.parametrize("text", [
    # REAL: a patch of sunlight moved, and the sentence has "my" in it.
    "The sun has climbed high enough now that the gold band has slid off the quilt and is lying warm across my feet.",
    # REAL: feet under a quilt on the deck, and a blanket on the couch.
    "The cedar rail is cold on my calves, so I'm sliding my feet in under the quilt.",
    "*Then I settle back under the blanket Lyra spread and say nothing at all.*",
    # plans, wishes, conditions, questions
    "I'm going to get into the hot tub later.",
    "If we get into bed now we'll never get up.",
    "I want to climb into bed and stay there.",
    "Shall I get into the tub?",
    "I'll slide into bed in a minute.",
    # denial and memory
    "I'm not getting out of bed for that.",
    "Last night I climbed into bed with cold feet.",
    "I had just slid into bed when the light went out.",
    # someone else
    "Jeff rolls out of bed and pulls on his robe.",
    "*watches you climb out of the tub*",
    "The hound climbs into bed between us.",
    # telling someone else
    "Get into bed, love.",
    "You climb into bed first.",
    # talk about it
    "The phrase `climbing out of bed` is one of the cues.",
    'She said "I am getting into the tub" and laughed.',
    "",
])
def test_stays_quiet(text):
    assert cue(text) is None


def test_last_action_in_a_message_wins():
    text = "*slides into bed for one minute* Warm. *then climbs out of bed again to lift the lid*"
    assert cue(text) == "bed_out"


def test_cue_carries_the_picker_context():
    found = dc.detect_dress_cue("*climbing out of bed*")
    assert found.context == "out_of_bed"
    assert found.phrase == "climbing out of bed"


# ---------------------------------------------------------------------------
# Picker
# ---------------------------------------------------------------------------

CLOSET = [
    {"name": "Plaid pajama pants", "subcategory": "sleepwear",
     "attributes": '{"type": "sleepwear/lounge", "occasions": "firelit evenings, mornings, bed"}'},
    {"name": "Cream henley & charcoal lounge", "subcategory": "casual",
     "description": "Cream long-sleeve henley. Charcoal lounge pants, cuffed at the ankle.",
     "attributes": {"occasions": "morning kitchen-island ritual"}},
    {"name": "Cream bikini", "subcategory": None,
     "attributes": '{"type": "swimwear", "occasions": "hot tub, pool"}'},
    {"name": "Ice blue silk robe", "subcategory": None,
     "attributes": '{"fabric": "silk", "occasions": "hot tub, deck, evenings"}'},
    {"name": "Marigold-print cotton sundress", "subcategory": "loungewear",   # filed wrong on purpose
     "attributes": '{"type": "sundress", "occasions": "warm days, deck mornings"}'},
    {"name": "Gold jewelry", "subcategory": None, "attributes": '{"type": "jewelry"}'},
    {"name": "Black trench coat (the old era)", "subcategory": "outerwear",
     "attributes": '{"type": "outerwear", "occasions": "historical record, laughter"}'},
    {"name": "Something new for winter", "subcategory": "casual",
     "description": "A note to buy a wool sweater and boots."},
    {"name": "Midnight pumps", "subcategory": "lingerie",                    # filed wrong on purpose
     "attributes": '{"type": "heels"}'},
]
BOOTS = {"name": "Brown walking boots", "subcategory": "casual", "description": "Leather, for the lake path."}
JACKET = {"name": "Waxed jacket", "subcategory": None, "description": "Olive, with a hood, by the door for rain."}
SWEATER = {"name": "Cellar-wine sweater", "subcategory": "casual", "description": "Heavy wool."}
LEGGINGS = {"name": "Black leggings", "subcategory": "casual"}
APRON = {"name": "Kitchen apron", "subcategory": "casual", "description": "For morning cooking in the kitchen."}
TEE = {"name": "Dark Side tee", "subcategory": "casual", "description": "Oversized band tee."}


def test_bed_and_tub_pick_the_right_things():
    assert dc.pick_garments(CLOSET, "bed")[0] == "Plaid pajama pants"
    # the robe is filed for the hot tub too, so it may follow; the swimsuit leads
    assert dc.pick_garments(CLOSET, "tub")[0] == "Cream bikini"
    assert dc.pick_garments(CLOSET, "after_tub")[0] == "Ice blue silk robe"
    assert dc.pick_garments(CLOSET, "out_of_bed")[0] == "Cream henley & charcoal lounge"


def test_cold_walk_names_the_empty_slots_and_never_offers_a_sundress():
    outfit = dc.pick_outfit(CLOSET, "cold walk")
    assert "Marigold-print cotton sundress" not in outfit.names
    assert outfit.missing == ("feet", "outer")
    line = dc.format_wardrobe_line(outfit)
    assert "nothing here for your feet or a coat" in line
    assert "trench" not in line.lower() and "pumps" not in line.lower()


def test_cold_walk_fills_slots_when_the_closet_has_them():
    outfit = dc.pick_outfit(CLOSET + [BOOTS, JACKET, SWEATER], "cold_walk")
    assert outfit.missing == ()
    assert outfit.picks["feet"] == ["Brown walking boots"]
    assert outfit.picks["outer"] == ["Waxed jacket"]
    # a sweater alone leaves the legs bare, so the whole outfit is offered
    assert outfit.picks["body"] == ["Cream henley & charcoal lounge"]
    with_leggings = dc.pick_outfit(CLOSET + [BOOTS, JACKET, SWEATER, LEGGINGS], "cold_walk")
    assert with_leggings.picks["body"] == ["Cellar-wine sweater", "Black leggings"]
    assert with_leggings.missing == ()


def test_rain_wants_the_waxed_jacket_and_boots():
    outfit = dc.pick_outfit(CLOSET + [BOOTS, JACKET], "rain")
    assert outfit.picks["outer"] == ["Waxed jacket"]
    assert outfit.picks["feet"] == ["Brown walking boots"]


def test_things_that_are_not_garments_are_never_offered():
    for context in ("bed", "out_of_bed", "tub", "after_tub", "indoors", "deck", "cold_walk", "rain"):
        names = dc.pick_garments(CLOSET + [BOOTS, JACKET, SWEATER], context)
        assert "Gold jewelry" not in names
        assert "Something new for winter" not in names
        assert "Black trench coat (the old era)" not in names


def test_wrongly_filed_things_are_read_by_name():
    # pumps filed as lingerie are still footwear, and still wrong for a walk
    outfit = dc.pick_outfit(CLOSET, "cold_walk")
    assert "Midnight pumps" not in outfit.names
    # a sundress filed as loungewear is not offered for getting out of bed
    assert "Marigold-print cotton sundress" not in dc.pick_garments(CLOSET, "out_of_bed")


def test_deck_changes_with_the_cold():
    warm = dc.pick_outfit(CLOSET, "deck")
    assert "Marigold-print cotton sundress" in warm.names
    cold = dc.pick_outfit(CLOSET, "deck", cold=True)
    assert "Marigold-print cotton sundress" not in cold.names
    assert "feet" in cold.missing


def test_unknown_context_and_empty_closet():
    assert dc.pick_outfit(CLOSET, "the moon") is None
    assert dc.format_wardrobe_line(None) == ""
    assert dc.pick_garments([], "bed") == []
    assert dc.format_wardrobe_line(dc.pick_outfit([], "bed")) == ""
    # an empty closet on a cold walk still says what is missing
    assert "nothing here for" in dc.format_wardrobe_line(dc.pick_outfit([], "cold_walk"))


def test_line_shape():
    line = dc.format_wardrobe_line(dc.pick_outfit(CLOSET, "bed"))
    assert line.startswith("**[wardrobe]** getting into bed · from your closet: Plaid pajama pants")


def test_a_top_with_nothing_for_the_legs_is_a_named_gap():
    outfit = dc.pick_outfit([SWEATER, BOOTS, JACKET], "cold_walk")
    assert outfit.picks["body"] == ["Cellar-wine sweater"]
    assert outfit.missing == ("legs",)
    assert "nothing here for your legs" in dc.format_wardrobe_line(outfit)


def test_indoors_is_a_top_and_a_bottom():
    assert dc.pick_garments([SWEATER, LEGGINGS], "indoors") == ["Cellar-wine sweater", "Black leggings"]


def test_apron_is_never_offered():
    for context in ("out_of_bed", "indoors", "deck"):
        assert "Kitchen apron" not in dc.pick_garments(CLOSET + [APRON], context)


def test_bed_offers_the_tee_someone_sleeps_in():
    assert "Dark Side tee" in dc.pick_garments([TEE, SWEATER], "bed")


def test_seed_rotates_among_the_suitable_and_none_is_stable():
    tops = [{"name": f"{c} sweater", "subcategory": "casual"} for c in ("Blue", "Green", "Red")]
    closet = tops + [LEGGINGS]
    assert dc.pick_garments(closet, "indoors") == dc.pick_garments(closet, "indoors")
    seen = {dc.pick_garments(closet, "indoors", seed=n)[0] for n in range(3)}
    assert seen == {"Blue sweater", "Green sweater", "Red sweater"}
    # a much worse match is not rotated to the front
    closet2 = [SWEATER, {"name": "Thin top", "description": "casual"}, LEGGINGS]
    assert {dc.pick_garments(closet2, "indoors", seed=n)[0] for n in range(4)} == {"Cellar-wine sweater"}


def test_after_tub_wrap_means_a_robe_not_a_wrap_dress():
    closet = CLOSET + [{"name": "Rust wrap dress", "subcategory": "casual"}]
    names = dc.pick_garments(closet, "after_tub")
    assert "Rust wrap dress" not in names and names[0] == "Ice blue silk robe"


def test_rain_at_41_degrees_is_still_warm():
    closet = CLOSET + [BOOTS, JACKET, SWEATER, LEGGINGS]
    outfit = dc.pick_outfit(closet, "rain")
    assert outfit.picks["body"] == ["Cellar-wine sweater", "Black leggings"]
    assert outfit.missing == ()
    thin = [{"name": "Silk slip dress", "subcategory": "casual"}, BOOTS, JACKET]
    assert dc.pick_outfit(thin, "rain").picks["body"] == []
