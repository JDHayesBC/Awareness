"""Tests for the ambient [who] lane (issue #407). No Neo4j required."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from pps.layers.custom_graph import (
    CustomGraphLayer,
    build_who_index,
    find_who_mentions,
    opening_sentences,
    render_who_block,
    render_who_line,
    strip_code,
    who_channel_allowed,
    who_gate_key,
    _WHO_BLANK_MIN_DEGREE,
    who_enabled,
)


def P(name, summary="Some description.", uuid=None, **extra):
    return {"uuid": uuid or f"u-{name}", "name": name, "entity_type": "Person",
            "summary": summary, "summary_updated_at": None, "curated_at": None,
            "degree": 50, "importance": 0.7, **extra}


def mentions(prompt, people, exclude=(), cap=2):
    return [r["name"] for r in find_who_mentions(prompt, build_who_index(people), exclude, cap)]


class TestMatching:
    def test_case_insensitive(self):
        assert mentions("ask JORDAN about it", [P("Jordan")]) == ["Jordan"]

    def test_lowercase_ordinary_name_matches(self):
        assert mentions("ask jordan about it", [P("Jordan")]) == ["Jordan"]
        assert mentions("the letter to sam", [P("Sam")]) == ["Sam"]

    def test_common_word_names_need_exact_stored_case(self):
        people = [P("Will"), P("May")]
        assert mentions("ask WILL and MAY", people) == []
        assert mentions("ask Will and May", people) == ["Will", "May"]
        assert mentions("ask will and may", people) == []

    def test_multi_space_names_resolve(self):
        assert mentions("ask Dario   Amodei today", [P("Dario  Amodei")]) == ["Dario  Amodei"]

    def test_scan_capped_at_4000_chars(self):
        assert mentions("x " * 2100 + "ask Jordan", [P("Jordan")]) == []
        assert mentions("x " * 1900 + "ask Jordan", [P("Jordan")]) == ["Jordan"]

    def test_lowercase_common_word_name_does_not_match(self):
        assert mentions("a quiet will and grace of hope", [P("Will"), P("Grace")]) == []

    def test_inside_longer_word_does_not_match(self):
        assert mentions("the Samson report, Jordans, xJordan", [P("Sam"), P("Jordan")]) == []

    def test_possessive_matches(self):
        assert mentions("Jordan's letter", [P("Jordan")]) == ["Jordan"]

    def test_short_names_ignored(self):
        assert mentions("Al and Jo went", [P("Al"), P("Jo")]) == []

    def test_aliases_are_not_mention_keys(self):
        # KNOWN_ALIASES holds role words ("geoff", "husband"...): never match mentions.
        assert mentions("then Geoff called, my husband too", [P("Jeff")]) == []
        index = build_who_index([P("Jeff")])
        assert set(index) == {"jeff"}

    def test_backticks_and_fences_stripped(self):
        people = [P("Jordan")]
        assert mentions("see `Jordan` here", people) == []
        assert mentions("```\nJordan\n```\nnothing", people) == []
        assert "Jordan" not in strip_code("a `Jordan` b ```x Jordan```")

    def test_exclusions_owner_and_speakers(self):
        people = [P("Lyra"), P("Jordan"), P("Grace")]
        assert mentions("Lyra, Jordan and Grace", people, exclude=["lyra", "Jordan"]) == ["Grace"]

    def test_exclusion_through_alias(self):
        # Node "Jeff Hayes" is excluded only because KNOWN_ALIASES maps it to Jeff.
        people = [P("Jeff Hayes"), P("Grace")]
        assert mentions("then Jeff Hayes said", people, exclude=["Jeff"]) == []
        assert mentions("then Jeff Hayes said", people, exclude=["Grace"]) == ["Jeff Hayes"]
        # and a speaker typed with an alias spelling excludes the canonical node
        assert mentions("then Jeff said", [P("Jeff")], exclude=["Geoff"]) == []

    def test_cap_and_first_mention_order(self):
        people = [P("Aaron"), P("Bella"), P("Cora")]
        assert mentions("Cora then Aaron then Bella", people) == ["Cora", "Aaron"]

    def test_same_person_twice_counts_once(self):
        assert mentions("see Grace, Grace, Grace and Aaron", [P("Grace"), P("Aaron")]) == ["Grace", "Aaron"]

    def test_duplicate_name_prefers_longest_description(self):
        people = [P("Grace", "short", uuid="a"), P("Grace", "a much longer description here.", uuid="b")]
        rows = find_who_mentions("see Grace", build_who_index(people), (), 2)
        assert rows[0]["uuid"] == "b"

    def test_exact_name_beats_decorated(self):
        people = [P("Grace (neighbor)", "long long long long description.", uuid="dec"),
                  P("Grace", "x", uuid="exact")]
        rows = find_who_mentions("hi Grace", build_who_index(people), (), 2)
        assert rows[0]["uuid"] == "exact"

    def test_decorated_reachable_by_base_when_no_exact(self):
        rows = find_who_mentions("hi Grace", build_who_index([P("Grace (neighbor)")]), (), 2)
        assert rows and rows[0]["name"] == "Grace (neighbor)"

    def test_blank_exact_loses_to_decorated_with_text(self):
        people = [P("Grace", "", uuid="exact"), P("Grace (neighbor)", "Real text.", uuid="dec")]
        rows = find_who_mentions("hi Grace", build_who_index(people), (), 2)
        assert [r["uuid"] for r in rows] == ["dec"]

    def test_all_blank_duplicates_yield_one_blank_row(self):
        people = [P("Grace", "", uuid="a"), P("Grace (neighbor)", None, uuid="b")]
        rows = find_who_mentions("hi Grace", build_who_index(people), (), 2)
        assert [r["uuid"] for r in rows] == ["a"]

    def test_common_word_name_at_sentence_start_ignored(self):
        people = [P("Will"), P("Grace")]
        for text in ("Will falls.", "Hello. Grace is here", "ok\nVal said", '"Will is long', "**Grace** x"):
            assert mentions(text, people) == [], text

    def test_common_word_name_mid_sentence_counts(self):
        assert mentions("I asked Grace about it", [P("Grace")]) == ["Grace"]

    def test_common_word_sentence_start_counts_if_also_mid_sentence(self):
        assert mentions("Grace came. Then I saw Grace again", [P("Grace")]) == ["Grace"]

    def test_ordinary_name_matches_at_sentence_start(self):
        assert mentions("Jordan is here", [P("Jordan")]) == ["Jordan"]

    def test_empty_inputs(self):
        assert mentions("", [P("Grace")]) == []
        assert mentions("Grace", []) == []


class TestTrimming:
    def test_whole_sentences_only(self):
        s = "First one. " + "Second sentence is here. " * 20
        out = opening_sentences(s, 280)
        assert out.endswith(".") and len(out) <= 280
        assert out.startswith("First one. Second sentence is here.")

    def test_short_text_unchanged(self):
        assert opening_sentences("Hello there.") == "Hello there."

    def test_long_first_sentence_cut_at_word_with_ellipsis(self):
        out = opening_sentences("word " * 100)
        assert out.endswith("…") and len(out) <= 281
        assert not out[:-1].endswith("wor")

    def test_empty_and_whitespace(self):
        assert opening_sentences("") == ""
        assert opening_sentences("   \n ") == ""

    def test_abbreviation_style_text_does_not_crash(self):
        assert opening_sentences("Dr. Smith is a friend. He is kind.")

    def test_newlines_collapsed(self):
        assert "\n" not in opening_sentences("Line one.\nLine two.")


class TestRender:
    def test_line_format(self):
        assert render_who_line(P("Grace", "She is eighty. Honest.")) == "· Grace: She is eighty. Honest. (undated)"

    def test_date_appended_when_present(self):
        row = P("Grace", "She is eighty.", summary_updated_at="2026-11-02T10:00:00Z")
        assert render_who_line(row).endswith("(written 2026-11-02, may be stale)")

    def test_undated_when_no_date(self):
        assert render_who_line(P("Grace", "She is eighty.")).endswith("She is eighty. (undated)")

    def test_generic_updated_at_not_used(self):
        row = P("Grace", "She is eighty.", updated_at="2026-11-02T10:00:00Z")
        assert render_who_line(row).endswith("(undated)")

    def test_blank_description(self):
        for blank in ("", None, "   "):
            assert render_who_line(P("Grace", blank)) == (
                '· Grace: known person, no description on file. '
                'Search before you guess: texture_search("Grace")'
            )

    def test_block(self):
        assert render_who_block([]) == ""
        assert render_who_block(["· a"]) == "**[who]**\n· a"

    def test_budget(self):
        long_a = "Maximilian Bartholomew Featherstonehaugh-Cholmondeley the Third of Westmarch"
        long_b = "Wolfeschlegelsteinhausenbergerdorff Senior and Junior of Old Lancashire County"
        text = "Sentence number one is here. " * 40
        rows = [P(n, text, summary_updated_at="2026-11-02") for n in (long_a, long_b)]
        lines = [render_who_line(r) for r in rows]
        assert all("…" in l.split(":")[0] for l in lines)
        # through the layer: the hard cap drops a trailing line rather than overflow
        shown: dict = {}
        out = run(_layer(rows).who_for_ambient(f"see {long_a} and {long_b}", shown, 1, channel=T))
        assert 0 < len(out) <= 700
        assert len(shown) == out.count("· ")  # a dropped person is not marked shown

    def test_name_capped_and_quote_stripped_in_hint(self):
        row = P('Quote"Name ' + "x" * 80, "", degree=50)
        line = render_who_line(row)
        name_part = line.split(": known person")[0][2:]
        assert len(name_part) <= 60
        hint = line.split('texture_search("')[1]
        assert hint.endswith('")') and '"' not in hint[:-2]


T = "terminal:console"


def _layer(rows=None, fail=False):
    layer = CustomGraphLayer(neo4j_password="unused", group_id="lyra")
    driver = MagicMock()
    if fail:
        driver.execute_query.side_effect = RuntimeError("neo4j down")
    else:
        driver.execute_query.return_value = ([dict(r) for r in rows or []], None, None)
    layer._get_driver = lambda: driver
    layer._driver_mock = driver
    return layer


def run(coro):
    return asyncio.run(coro)


class TestLayer:
    def test_emits_block_and_marks_shown(self):
        layer = _layer([P("Jordan", "Jordan is a she. Dom.")])
        shown: dict = {}
        out = run(layer.who_for_ambient("for Jordan", shown, 1, channel=T, exclude_names=["Lyra"]))
        assert out == "**[who]**\n· Jordan: Jordan is a she. Dom. (undated)"
        assert shown == {"who:terminal:console:u-Jordan": 1}

    def test_cooldown_suppress_and_release(self):
        layer = _layer([P("Jordan")])
        shown: dict = {}
        assert run(layer.who_for_ambient("Jordan", shown, 1, channel=T))
        assert run(layer.who_for_ambient("Jordan", shown, 15, channel=T)) == ""      # 14 later
        assert run(layer.who_for_ambient("Jordan", shown, 16, channel=T))            # 15 later
        assert shown["who:terminal:console:u-Jordan"] == 16

    def test_cooldown_is_per_channel(self, monkeypatch):
        """Terminal showing someone must not silence the Haven room (review S4),
        and a denied channel writes nothing."""
        layer = _layer([P("Jordan")])
        shown: dict = {}
        assert run(layer.who_for_ambient("Jordan", shown, 1, channel=T))
        assert run(layer.who_for_ambient("Jordan", shown, 2, channel="haven:silverglow"))
        assert run(layer.who_for_ambient("Jordan", shown, 3, channel="terminal")) == ""
        assert set(shown) == {"who:terminal:console:u-Jordan", "who:haven:silverglow:u-Jordan"}

    def test_cooled_person_does_not_use_up_slot(self):
        layer = _layer([P("Aaron"), P("Bella"), P("Cora")])
        shown = {"who:terminal:console:u-Aaron": 5}
        out = run(layer.who_for_ambient("Aaron Bella Cora", shown, 6, channel=T))
        assert "Aaron" not in out and "Bella" in out and "Cora" in out

    def test_owner_and_human_excluded(self):
        layer = _layer([P("Lyra"), P("Jeff"), P("Grace")])
        out = run(layer.who_for_ambient("Lyra Jeff Grace", {}, 1, channel=T))
        assert "Grace" in out and "Lyra" not in out and "Jeff" not in out

    def test_speakers_excluded(self):
        layer = _layer([P("Grace"), P("Aaron")])
        out = run(layer.who_for_ambient("see Grace and Aaron", {}, 1, channel=T, exclude_names=["Aaron"]))
        assert "Aaron" not in out and "Grace" in out

    def test_env_switch_off(self, monkeypatch):
        layer = _layer([P("Grace")])
        for v in ("0", "false"):
            monkeypatch.setenv("PPS_WHO_LINE", v)
            assert not who_enabled()
            assert run(layer.who_for_ambient("ask Grace", {}, 1, channel=T)) == ""
        monkeypatch.delenv("PPS_WHO_LINE")
        assert who_enabled()

    def test_neo4j_failure_returns_empty(self):
        assert run(_layer(fail=True).who_for_ambient("ask Grace", {}, 1, channel=T)) == ""

    def test_cache_one_query_across_turns(self):
        layer = _layer([P("Grace")])
        run(layer.who_for_ambient("ask Grace", {}, 1, channel=T))
        run(layer.who_for_ambient("ask Grace", {}, 2, channel=T))
        run(layer.who_for_ambient("nobody here", {}, 3, channel=T))
        assert layer._driver_mock.execute_query.call_count == 1

    def test_no_names_no_output(self):
        assert run(_layer([P("Grace")]).who_for_ambient("hello world", {}, 1, channel=T)) == ""

    def test_blank_description_line(self):
        out = run(_layer([P("Grace", "")]).who_for_ambient("ask Grace", {}, 1, channel=T))
        assert 'texture_search("Grace")' in out

    def test_empty_prompt(self):
        assert run(_layer([P("Grace")]).who_for_ambient("  ", {}, 1, channel=T)) == ""


class TestChannelGate:
    def test_defaults(self, monkeypatch):
        monkeypatch.delenv("PPS_WHO_CHANNELS", raising=False)
        for ok in ("terminal:console", "Terminal:Console", "haven:silverglow", "haven:dm-lyra-caia",
                   "haven:dm-jeff-lyra", "haven:dm-jeff-caia"):
            assert who_channel_allowed(ok), ok
        # bare "terminal" is what any unlabelled Claude Code session reports
        # (review B1); ":suffix" forms are not a match either (S2).
        for no in ("terminal", "terminal:abc", "terminal:console:x", "haven:silverglow:x",
                   "", None, "haven", "haven:living-room", "haven:silverglowx", "sl", "sl:x",
                   "discord:general", "terminalx", "haven:dm", "haven:dm-third-lyra",
                   "haven:dm-guest-lyra", "haven:dm-other-lyra", "haven:guest-room"):
            assert not who_channel_allowed(no), no

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("PPS_WHO_CHANNELS", "terminal")
        assert who_channel_allowed("terminal") and not who_channel_allowed("terminal:1")
        assert not who_channel_allowed("haven:silverglow")
        monkeypatch.setenv("PPS_WHO_CHANNELS", "")
        assert not who_channel_allowed("terminal")

    def test_denied_channel_emits_nothing_and_skips_neo4j(self):
        layer = _layer([P("Grace")])
        shown: dict = {}
        for ch in ("", "haven", "haven:living-room", "sl", "discord:x"):
            assert run(layer.who_for_ambient("I asked Grace", shown, 1, channel=ch)) == ""
        assert shown == {} and layer._driver_mock.execute_query.call_count == 0

    def test_allowed_haven_room(self):
        layer = _layer([P("Grace")])
        assert run(layer.who_for_ambient("I asked Grace", {}, 1, channel="haven:silverglow"))

    def test_first_meeting_suppresses_without_marking_shown(self):
        layer = _layer([P("Grace")])
        shown: dict = {}
        assert run(layer.who_for_ambient("I asked Grace", shown, 1, channel=T, suppress=True)) == ""
        assert shown == {}
        assert run(layer.who_for_ambient("I asked Grace", shown, 2, channel=T))

    def test_duplicates_never_both_emitted(self):
        layer = _layer([P("Grace", "", uuid="a"), P("Grace (n)", "Real text.", uuid="b")])
        out = run(layer.who_for_ambient("I asked Grace", {}, 1, channel=T))
        assert "Real text." in out and "no description" not in out and out.count("· ") == 1


class TestGateKey:
    def test_composition(self):
        assert who_gate_key("haven", "silverglow") == "haven:silverglow"
        assert who_gate_key("haven", "") == "haven"
        assert who_gate_key("terminal", "") == "terminal"
        assert who_gate_key("", "x") == ""

    def test_end_to_end_with_default_allowlist(self, monkeypatch):
        monkeypatch.delenv("PPS_WHO_CHANNELS", raising=False)
        assert who_channel_allowed(who_gate_key("haven", "silverglow"))
        assert who_channel_allowed(who_gate_key("haven", "dm-lyra-caia"))
        assert not who_channel_allowed(who_gate_key("haven", "dm-jeff-evilguest"))
        monkeypatch.setenv("PPS_WHO_CHANNELS", "haven:dm-")  # no trailing-dash prefix semantics
        assert not who_channel_allowed("haven:dm-jeff-lyra")
        assert not who_channel_allowed(who_gate_key("haven", ""))
        assert not who_channel_allowed(who_gate_key("haven", "living-room"))
        assert not who_channel_allowed(who_gate_key("sl", "anything"))


class TestDegreeGate:
    def test_threshold_both_sides(self):
        assert _WHO_BLANK_MIN_DEGREE == 20
        assert "no description" in render_who_line(P("Grace", "", degree=20))
        assert render_who_line(P("Grace", "", degree=19)) == ""
        assert render_who_line(P("Grace", "", degree=0)) == ""
        assert render_who_line(P("Grace", "", degree=None)) == ""
        # importance floor: uncurated (None) and low scores say nothing
        assert "no description" in render_who_line(P("Grace", "", degree=50, importance=0.5))
        for imp in (0.49, 0.1, None, "x"):
            assert render_who_line(P("Grace", "", degree=50, importance=imp)) == "", imp
        assert render_who_line(P("Grace", "Has text.", importance=None)).startswith("· Grace: Has text.")

    def test_pronouns_and_placeholders_are_never_people(self):
        people = [P("Her", ""), P("Him"), P("Hers"), P("Them"), P("User"), P("Jordan")]
        assert mentions("Her first live test line, then Him, Hers, Them, User and Jordan", people, cap=9) == ["Jordan"]

    def test_text_always_eligible(self):
        assert render_who_line(P("Grace", "Has text.", degree=0)).startswith("· Grace: Has text.")

    def test_layer_skips_low_degree_blank_without_marking_shown(self):
        layer = _layer([P("Grace", "", degree=3)])
        shown: dict = {}
        assert run(layer.who_for_ambient("ask Grace", shown, 1, channel=T)) == ""
        assert shown == {}

    def test_layer_emits_high_degree_blank(self):
        layer = _layer([P("Grace", "", degree=25)])
        assert "no description" in run(layer.who_for_ambient("ask Grace", {}, 1, channel=T))


class TestOpeningHeading:
    def test_leading_markdown_heading_is_dropped(self):
        text = "# What I Remember About Bitsy\n\nBitsy is our parrot. She has opinions."
        assert opening_sentences(text) == "Bitsy is our parrot. She has opinions."

    def test_heading_only_is_empty(self):
        assert opening_sentences("# Title only\n") == ""

    def test_hash_inside_text_is_kept(self):
        assert opening_sentences("Issue #407 is open.") == "Issue #407 is open."


class TestResilienceAndExclusions:
    def test_exclude_env(self, monkeypatch):
        monkeypatch.delenv("PPS_WHO_EXCLUDE", raising=False)
        layer = _layer([P("Quinn"), P("Grace")])
        out = run(layer.who_for_ambient("see quinn and Grace", {}, 1, channel=T))
        assert "Quinn" in out and "Grace" in out
        monkeypatch.setenv("PPS_WHO_EXCLUDE", "Quinn")
        layer = _layer([P("Quinn"), P("Grace")])
        out = run(layer.who_for_ambient("see quinn and Grace", {}, 1, channel=T))
        assert "Quinn" not in out and "Grace" in out

    def test_failure_backs_off_and_serves_empty(self):
        layer = _layer(fail=True)
        assert run(layer.who_for_ambient("ask Grace", {}, 1, channel=T)) == ""
        run(layer.who_for_ambient("ask Grace", {}, 2, channel=T))
        run(layer.who_for_ambient("ask Grace", {}, 3, channel=T))
        assert layer._driver_mock.execute_query.call_count == 1  # not re-queried every turn

    def test_failure_after_success_serves_stale(self, monkeypatch):
        import pps.layers.custom_graph as cg
        layer = _layer([P("Grace")])
        assert run(layer.who_for_ambient("ask Grace", {}, 1, channel=T))
        layer._who_cache_until = 0.0  # expire
        layer._driver_mock.execute_query.side_effect = RuntimeError("down")
        assert run(layer.who_for_ambient("ask Grace", {}, 2, channel=T)).startswith("**[who]**")
        assert layer._who_cache_until > 0.0

    def test_malformed_rows_skipped_individually(self):
        rows = [P("Grace"), {"uuid": "x", "name": 5, "summary": "t"}, {"uuid": "y", "name": "Zed", "summary": 7},
                {"uuid": "z", "name": None, "summary": None}]
        layer = _layer(rows)
        out = run(layer.who_for_ambient("ask Grace", {}, 1, channel=T))
        assert "Grace" in out

    def test_regex_compiled_once_per_fill(self):
        layer = _layer([P("Grace")])
        run(layer.who_for_ambient("ask Grace", {}, 1, channel=T))
        pat = layer._who_pattern
        run(layer.who_for_ambient("ask Grace", {}, 20, channel=T))
        assert layer._who_pattern is pat

    def test_works_without_embedder(self):
        layer = _layer([P("Grace")])
        layer._get_embedder = lambda: (_ for _ in ()).throw(AssertionError("no embeddings"))
        assert run(layer.who_for_ambient("ask Grace", {}, 1, channel=T))
