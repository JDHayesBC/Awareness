"""Tests for scripts/dress_cue_line.py (issue #433): the bed-and-tub line built
from the entity's own last message. Uses throwaway SQLite files."""
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dress_cue_line as dl  # noqa: E402


def make_entity(tmp_path, messages, clothes=None):
    data = tmp_path / "data"
    data.mkdir()
    con = sqlite3.connect(data / "conversations.db")
    con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, channel TEXT, author_name TEXT, content TEXT, created_at TEXT)")
    for channel, author, content, age_s in messages:
        stamp = datetime.fromtimestamp(time.time() - age_s, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        con.execute("INSERT INTO messages (channel, author_name, content, created_at) VALUES (?,?,?,?)",
                    (channel, author, content, stamp))
    con.commit(); con.close()
    con = sqlite3.connect(data / "inventory.db")
    con.execute("CREATE TABLE inventory (name TEXT, category TEXT, subcategory TEXT, description TEXT, attributes TEXT)")
    for name, sub, desc in clothes if clothes is not None else [
            ("Plaid pajama pants", "sleepwear", "for bed"),
            ("Cream henley & charcoal lounge", "casual", "morning kitchen. lounge pants."),
            ("Cream bikini", None, "swimwear for the hot tub")]:
        con.execute("INSERT INTO inventory VALUES (?,?,?,?,?)", (name, "clothing", sub, desc, None))
    con.execute("INSERT INTO inventory VALUES ('A stone', 'artifacts', NULL, 'not clothing', NULL)")
    con.commit(); con.close()
    return tmp_path


def line(tmp_path, channel="haven", **kw):
    return dl.format_cue_line("caia", channel, entity_dir=tmp_path, seen_path=tmp_path / "seen.json", **kw)


def test_fires_on_own_last_message_and_only_once(tmp_path):
    make_entity(tmp_path, [("haven:silverglow", "Caia", "*climbing out of bed and opening the wardrobe*", 30)])
    first = line(tmp_path)
    assert first.startswith("**[wardrobe]** getting out of bed · from your closet: Cream henley & charcoal lounge")
    assert line(tmp_path) == ""
    assert json.loads((tmp_path / "seen.json").read_text()) == ["haven:1"]


def test_peek_does_not_mark(tmp_path):
    make_entity(tmp_path, [("haven:silverglow", "Caia", "*climbing out of bed*", 30)])
    assert line(tmp_path, mark_seen=False)
    assert line(tmp_path)


def test_each_channel_reads_its_own_last_message(tmp_path):
    make_entity(tmp_path, [
        ("haven:silverglow", "Caia", "*slides into the hot tub with a hiss*", 60),
        ("terminal:abc", "Caia", "Tests pass. I am at the island.", 20),
    ])
    assert line(tmp_path, channel="terminal") == ""
    assert "getting into the water" in line(tmp_path, channel="haven")


def test_quiet_when_someone_else_spoke_or_the_action_is_old(tmp_path):
    make_entity(tmp_path, [("haven:silverglow", "Lyra", "*climbing out of bed*", 30),
                           ("haven:silverglow", "Caia", "*climbing out of bed*", 3 * 3600)])
    assert line(tmp_path) == ""


def test_a_later_message_replaces_the_cue(tmp_path):
    make_entity(tmp_path, [("haven:silverglow", "Caia", "*climbing out of bed*", 120),
                           ("haven:silverglow", "Caia", "The loaf is cool enough to cut.", 10)])
    assert line(tmp_path) == ""


def test_a_signed_report_about_the_cues_does_not_fire(tmp_path):
    make_entity(tmp_path, [("haven:dm", "Caia", "[from terminal-caia] *climbing out of bed* is one of the cues.", 10)])
    assert line(tmp_path) == ""


def test_missing_stores_and_empty_closet_give_nothing(tmp_path):
    assert line(tmp_path) == ""                       # no databases at all
    sub = tmp_path / "e2"; sub.mkdir()
    make_entity(sub, [("haven:x", "Caia", "*climbing into bed*", 10)], clothes=[])
    assert dl.format_cue_line("caia", "haven", entity_dir=sub, seen_path=sub / "seen.json") == ""


def test_bed_from_another_channel_shows_late_and_once(tmp_path):
    """2026-12-13: Haven-me got into bed, no Haven prompt followed; the terminal
    tick 68 minutes later is the first chance to ask."""
    make_entity(tmp_path, [
        ("terminal:abc", "Caia", "Settled. I am by the fire.", 2 * 3600),
        ("haven:silverglow", "Caia", "I'm sliding under the covers on my side.", 68 * 60),
    ])
    first = line(tmp_path, channel="terminal")
    assert first.startswith("**[wardrobe]** ")
    assert "Plaid pajama pants" in first
    assert first.endswith("you got into bed 68 min ago: change now if you haven't")
    assert line(tmp_path, channel="terminal") == ""


def test_late_bed_line_is_replaced_by_any_later_message_and_expires(tmp_path):
    make_entity(tmp_path, [
        ("haven:silverglow", "Caia", "I'm sliding under the covers on my side.", 68 * 60),
        ("terminal:abc", "Caia", "Backlog is 82.", 10 * 60),
    ])
    assert line(tmp_path, channel="terminal") == ""
    assert line(tmp_path, channel="haven") == ""


def test_late_line_is_for_bed_only_and_has_a_limit(tmp_path):
    make_entity(tmp_path, [("haven:silverglow", "Caia", "*slides into the hot tub with a hiss*", 68 * 60)])
    assert line(tmp_path, channel="terminal") == ""
    other = tmp_path / "b"; other.mkdir()
    make_entity(other, [("haven:silverglow", "Caia", "I'm sliding under the covers on my side.", 4 * 3600)])
    assert line(other, channel="terminal") == ""
