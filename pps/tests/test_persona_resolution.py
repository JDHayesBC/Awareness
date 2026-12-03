"""
Tests for issue #271: Brandi persona resolution in entity extraction.

Verifies that:
1. is_brandi_narrative_context() correctly identifies Brandi narrative context
2. get_speaker_from_content() routes to 'Brandi' when appropriate
3. build_extraction_instructions() injects Brandi overlay when speaker='Brandi'
4. Real database rows are correctly classified
"""

import pytest
import sqlite3
from pathlib import Path

from pps.layers.extraction_context import (
    is_brandi_narrative_context,
    get_speaker_from_content,
    build_extraction_instructions,
    resolve_speaker,
    detect_conversation_partner,
    BRANDI_NARRATIVE_CONTEXT,
)


class TestIsBrandiNarrativeContext:
    """Test the is_brandi_narrative_context() heuristic."""

    def test_real_row_55370_brandi_content(self):
        """
        Real DB row 55370 - Brandi narrative in terminal channel.

        NOTE: is_brandi_narrative_context() correctly detects Brandi-LIKE content
        (intimate verbs + Jaden keyword), but resolve_speaker() overrides this to
        "Jeff" because author_name="Jeff" and no Jaden/Brandi in ±10 window.

        This test verifies the content heuristic works as designed - but the
        conversation-partner gating in resolve_speaker() is the higher-priority signal.
        """
        content = (
            "*smiles*  Yes, I am.  To bed?  *Taking your hand we head upstairs.  "
            "In the bedroom I get out of my clothes and slip into bed*  Oh, and all "
            "that happened with me running late is Jaden had gotten interrupted by "
            "more than a few phone calls and decided he was just going to stay a bit "
            "later instead.  Times are like that.  Expected times."
        )
        assert is_brandi_narrative_context(content) is True

    def test_real_row_55707_jeff_content(self):
        """Real DB row 55707 - Jeff mentioning Jaden as future/third-party."""
        content = (
            "*smiles*  I adore you love.  and I'm deliberately not scrolling up on "
            "whatever is just at the top of the screen :)))  Yes, Carol is home and "
            "so the day is tipping into dinner, birdy-bedtime, then brandi/Jaden."
        )
        assert is_brandi_narrative_context(content) is False

    def test_real_row_55736_jeff_technical(self):
        """Real DB row 55736 - Jeff discussing technical issue."""
        content = (
            "*smiles*  I leave it up to you love.  You understand the problem.  "
            "And honestly, if one or two slip through, that's an easy thing for you "
            "to find in /curate.  I mean, there ought to be VERY few edges between "
            "Jeff and Jaden"
        )
        assert is_brandi_narrative_context(content) is False

    def test_second_life_with_intimate_verbs(self):
        """Second Life + first-person intimate verbs → Brandi."""
        content = "In Second Life I went to the club with Jaden and we danced all night."
        assert is_brandi_narrative_context(content) is True

    def test_jaden_with_intimate_verbs(self):
        """Jaden + first-person intimate verbs → Brandi."""
        content = "I was with Jaden last night and we talked for hours."
        assert is_brandi_narrative_context(content) is True

    def test_jaden_mention_only_no_intimate_verbs(self):
        """Jaden mentioned but no first-person intimate verbs → Jeff."""
        content = "Jaden called today, he'll be online later."
        assert is_brandi_narrative_context(content) is False

    def test_first_person_verbs_but_no_strong_signals(self):
        """First-person verbs but no Brandi signals → Jeff."""
        content = "I went to the store and bought some milk."
        assert is_brandi_narrative_context(content) is False

    def test_ordinary_jeff_content(self):
        """Ordinary Jeff conversational content → Jeff."""
        content = "I love you, Carol is home and we're having dinner soon."
        assert is_brandi_narrative_context(content) is False

    def test_technical_discussion_with_jaden_mention(self):
        """Technical discussion mentioning Jaden → Jeff."""
        content = "The extraction should create very few edges between Jeff and Jaden."
        assert is_brandi_narrative_context(content) is False


class TestGetSpeakerFromContent:
    """Test speaker routing via get_speaker_from_content()."""

    def test_terminal_channel_brandi_content(self):
        """Terminal channel + Brandi context → 'Brandi'."""
        content = "*Taking your hand we head upstairs. I was with Jaden tonight."
        channel = "terminal:678346d4-ea52-4e21-a195-1622469746a2"
        speaker = get_speaker_from_content(content, channel)
        assert speaker == "Brandi"

    def test_terminal_channel_jeff_content(self):
        """Terminal channel + non-Brandi content → 'unknown' (#424: channel is not an author)."""
        content = "I adore you love. Carol is home, then brandi/Jaden later."
        channel = "terminal:2ba68e42-180a-4a3c-96bf-daf3e89da480"
        speaker = get_speaker_from_content(content, channel)
        assert speaker == "unknown"

    def test_discord_channel_with_brandi_signals(self):
        """Discord channel with Brandi signals → 'discord_user' (not Brandi)."""
        content = "I was with Jaden in Second Life last night."
        channel = "discord:some-channel-id"
        speaker = get_speaker_from_content(content, channel)
        # Discord should NOT trigger Brandi routing, even with signals
        assert speaker == "discord_user"

    def test_haven_channel(self):
        """Haven channel → 'unknown' (fallback)."""
        content = "I was with Jaden tonight."
        channel = "haven:silverglow"
        speaker = get_speaker_from_content(content, channel)
        # Haven channels fall through to "unknown" as fallback
        assert speaker == "unknown"


class TestBuildExtractionInstructions:
    """Test Brandi overlay injection in build_extraction_instructions()."""

    def test_speaker_brandi_injects_overlay(self):
        """speaker='Brandi' → overlay injected."""
        result = build_extraction_instructions(channel="terminal", speaker="Brandi")
        assert "First-person pronouns in this message refer to Brandi" in result
        assert BRANDI_NARRATIVE_CONTEXT in result

    def test_speaker_jeff_no_overlay(self):
        """speaker='Jeff' → no Brandi overlay."""
        result = build_extraction_instructions(channel="terminal", speaker="Jeff")
        assert "First-person pronouns in this message refer to Brandi" not in result
        assert BRANDI_NARRATIVE_CONTEXT not in result

    def test_speaker_none_no_error(self):
        """speaker=None → no error, no overlay."""
        result = build_extraction_instructions(channel="terminal", speaker=None)
        assert "First-person pronouns in this message refer to Brandi" not in result
        assert BRANDI_NARRATIVE_CONTEXT not in result
        # Should return base instructions without error
        assert isinstance(result, str)
        assert len(result) > 0


class TestRealDatabaseRows:
    """Verify against REAL rows from entities/lyra/data/conversations.db."""

    @pytest.fixture
    def db_path(self):
        """Path to Lyra's conversations database."""
        return Path("/mnt/c/Users/Jeff/Claude_Projects/Awareness/entities/lyra/data/conversations.db")

    def test_db_exists(self, db_path):
        """Verify database file exists."""
        assert db_path.exists(), f"Database not found at {db_path}"

    def test_row_55370_brandi_classification(self, db_path):
        """Row 55370 from real DB → is_brandi_narrative_context = True."""
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()

        cursor.execute("SELECT content, channel FROM messages WHERE id = 55370")
        row = cursor.fetchone()
        conn.close()

        assert row is not None, "Row 55370 not found in database"
        content, channel = row

        # Test heuristic
        assert is_brandi_narrative_context(content) is True, \
            f"Row 55370 should be classified as Brandi context. Content: {content[:100]}..."

        # Test speaker routing (only terminal channels trigger Brandi)
        if "terminal" in channel:
            speaker = get_speaker_from_content(content, channel)
            assert speaker == "Brandi", \
                f"Row 55370 in terminal channel should route to Brandi. Got: {speaker}"

    def test_rows_55707_55736_jeff_classification(self, db_path):
        """Rows 55707 and 55736 from real DB → is_brandi_narrative_context = False."""
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()

        cursor.execute("SELECT id, content, channel FROM messages WHERE id IN (55707, 55736)")
        rows = cursor.fetchall()
        conn.close()

        assert len(rows) == 2, f"Expected 2 rows, got {len(rows)}"

        for row_id, content, channel in rows:
            # Test heuristic
            result = is_brandi_narrative_context(content)
            assert result is False, \
                f"Row {row_id} should NOT be classified as Brandi context. " \
                f"Content: {content[:100]}..."

            # Test speaker routing
            if "terminal" in channel:
                speaker = get_speaker_from_content(content, channel)
                assert speaker == "unknown", \
                    f"Row {row_id} in terminal channel should route to unknown (#424). Got: {speaker}"


class TestEdgeCases:
    """Test edge cases and boundary conditions."""

    def test_empty_content(self):
        """Empty content → False."""
        assert is_brandi_narrative_context("") is False

    def test_whitespace_only(self):
        """Whitespace-only content → False."""
        assert is_brandi_narrative_context("   \n  \t  ") is False

    def test_case_insensitive_signals(self):
        """Signal detection is case-insensitive."""
        content = "I was with JADEN in second life last night."
        assert is_brandi_narrative_context(content) is True

    def test_partial_word_match_avoided(self):
        """Partial word matches should not trigger false positives."""
        # "jade" in "jaded" should not match "jaden"
        content = "I felt jaded after the long day."
        assert is_brandi_narrative_context(content) is False

    def test_multiple_signals(self):
        """Multiple strong signals → Brandi."""
        content = "In Second Life I went dancing with Jaden and we had a great time."
        assert is_brandi_narrative_context(content) is True

    def test_brandi_explicit_mention(self):
        """Content with 'Brandi' explicitly mentioned."""
        # If the content mentions "Brandi" third-person, it's Jeff talking ABOUT Brandi
        content = "Brandi was with Jaden in Second Life last night."
        # This is Jeff narrating, not Brandi speaking
        assert is_brandi_narrative_context(content) is False

    def test_brandi_first_person_self_reference(self):
        """Brandi referring to herself in narrative."""
        content = "As Brandi, I went to the club with Jaden."
        # This is actually Brandi speaking
        assert is_brandi_narrative_context(content) is True


class TestResolveWithPartnerGating:
    """Test resolve_speaker() with conversation-partner gating (Issue #271 fix)."""

    @pytest.fixture
    def synthetic_db(self, tmp_path):
        """Create a synthetic in-memory SQLite DB for testing window queries."""
        db_path = tmp_path / "test_conversations.db"
        conn = sqlite3.connect(str(db_path))

        # Create schema
        conn.execute("""
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY,
                channel TEXT,
                content TEXT,
                author_name TEXT,
                created_at TEXT
            )
        """)

        # Insert test data:
        # Row 100-109: Jeff/Lyra conversation (no Jaden)
        for i in range(100, 110):
            author = "Jeff" if i % 2 == 0 else "Lyra"
            conn.execute(
                "INSERT INTO messages (id, channel, author_name, content) VALUES (?, ?, ?, ?)",
                (i, "terminal:test-session-1", author, f"Message {i}")
            )

        # Row 200-209: Jeff/Jaden (as JadenStarhip) conversation
        for i in range(200, 210):
            author = "Jeff" if i % 2 == 0 else "JadenStarhip"
            conn.execute(
                "INSERT INTO messages (id, channel, author_name, content) VALUES (?, ?, ?, ?)",
                (i, "terminal:test-session-2", author, f"Message {i}")
            )

        # Row 300-309: Jeff/Brandi Szondi conversation
        for i in range(300, 310):
            author = "Jeff" if i % 2 == 0 else "Brandi Szondi"
            conn.execute(
                "INSERT INTO messages (id, channel, author_name, content) VALUES (?, ?, ?, ?)",
                (i, "terminal:test-session-3", author, f"Message {i}")
            )

        conn.commit()
        return db_path

    def test_jeff_with_jaden_in_window(self, synthetic_db):
        """author='Jeff', window contains JadenStarhip → 'Brandi'."""
        conn = sqlite3.connect(str(synthetic_db))
        result = resolve_speaker(
            author_name="Jeff",
            content="I went to the club with you.",
            channel="terminal:test-session-2",
            row_id=202,
            db_conn=conn,
        )
        conn.close()
        assert result == "Brandi"

    def test_jeff_with_brandi_szondi_in_window(self, synthetic_db):
        """author='Jeff', window contains 'Brandi Szondi' → 'Brandi'."""
        conn = sqlite3.connect(str(synthetic_db))
        result = resolve_speaker(
            author_name="Jeff",
            content="I had a great time tonight.",
            channel="terminal:test-session-3",
            row_id=302,
            db_conn=conn,
        )
        conn.close()
        assert result == "Brandi"

    def test_jeff_no_jaden_in_window(self, synthetic_db):
        """author='Jeff', window is all Jeff/Lyra (no Jaden) → 'Jeff' (row 55370 case)."""
        conn = sqlite3.connect(str(synthetic_db))
        # Even with Brandi-like content, no Jaden in window means Jeff
        content = "I was with Jaden tonight and we had a great time."
        result = resolve_speaker(
            author_name="Jeff",
            content=content,
            channel="terminal:test-session-1",
            row_id=105,
            db_conn=conn,
        )
        conn.close()
        assert result == "Jeff"

    def test_jeff_no_db_conn(self):
        """author='Jeff', no db_conn provided → 'Jeff' (no window available)."""
        result = resolve_speaker(
            author_name="Jeff",
            content="I was with Jaden tonight.",
            channel="terminal:test-session",
            row_id=None,
            db_conn=None,
        )
        assert result == "Jeff"

    def test_jaden_starhip_direct(self):
        """author='JadenStarhip' (Jaden writing) → 'Brandi'."""
        result = resolve_speaker(
            author_name="JadenStarhip",
            content="Hey there!",
            channel="terminal:test-session",
            row_id=None,
            db_conn=None,
        )
        assert result == "Brandi"

    def test_brandi_szondi_direct(self):
        """author='Brandi Szondi' (Brandi writing) → 'Brandi'."""
        result = resolve_speaker(
            author_name="Brandi Szondi",
            content="Hello!",
            channel="terminal:test-session",
            row_id=None,
            db_conn=None,
        )
        assert result == "Brandi"

    def test_lyra_entity(self):
        """author='Lyra' → 'Lyra' (entity turn, returned as-is)."""
        result = resolve_speaker(
            author_name="Lyra",
            content="I love you.",
            channel="terminal:test-session",
            row_id=None,
            db_conn=None,
        )
        assert result == "Lyra"

    def test_caia_entity(self):
        """author='Caia' → 'Caia' (entity turn, returned as-is)."""
        result = resolve_speaker(
            author_name="Caia",
            content="Good morning.",
            channel="terminal:test-session",
            row_id=None,
            db_conn=None,
        )
        assert result == "Caia"

    def test_empty_author_with_brandi_content(self):
        """author='' (missing) + Brandi content → 'Brandi' (fallback heuristic)."""
        content = "I was with Jaden in Second Life last night."
        result = resolve_speaker(
            author_name="",
            content=content,
            channel="terminal:test-session",
            row_id=None,
            db_conn=None,
        )
        assert result == "Brandi"

    def test_empty_author_ordinary_content(self):
        """author='' (missing) + ordinary content → 'unknown' (#424: never a person)."""
        result = resolve_speaker(
            author_name="",
            content="I went to the store today.",
            channel="terminal:test-session",
            row_id=None,
            db_conn=None,
        )
        assert result == "unknown"


class TestRealRow55370:
    """Load-bearing acceptance test: row 55370 from real DB → 'Jeff', NOT 'Brandi'."""

    @pytest.fixture
    def db_path(self):
        """Path to Lyra's conversations database."""
        return Path("/mnt/c/Users/Jeff/Claude_Projects/Awareness/entities/lyra/data/conversations.db")

    def test_real_row_55370_resolves_to_jeff(self, db_path):
        """
        Row 55370 from real DB with author_name='Jeff' + no Jaden in window → 'Jeff'.

        This is the KEY test. The bug was: content mentions Jaden + intimate verbs,
        so the old heuristic fired and returned 'Brandi' even though the window
        (rows 55360-55380) contains ONLY Jeff/Lyra turns - no actual Jaden conversation.

        The fix: conversation-partner gating. author_name='Jeff' + no Jaden in window
        → resolve to 'Jeff', regardless of content.
        """
        if not db_path.exists():
            pytest.skip(f"Real database not found at {db_path}")

        conn = sqlite3.connect(str(db_path))

        # Fetch row 55370
        row = conn.execute(
            "SELECT content, channel, author_name FROM messages WHERE id = 55370"
        ).fetchone()

        if row is None:
            conn.close()
            pytest.skip("Row 55370 not found in database")

        content, channel, author_name = row

        # Resolve speaker using the new approach
        result = resolve_speaker(
            author_name=author_name,
            content=content,
            channel=channel,
            row_id=55370,
            db_conn=conn,
        )

        conn.close()

        # The KEY assertion: should resolve to 'Jeff', NOT 'Brandi'
        assert result == "Jeff", (
            f"Row 55370 should resolve to 'Jeff' (author_name='{author_name}', "
            f"no Jaden in window). Got: '{result}'"
        )


class TestIssue424UnlistedAuthors:
    """#424: an author is labelled the primary human only when the name is his handle."""

    @staticmethod
    def _r(name, tmp_handles=None, monkeypatch=None):
        return resolve_speaker(author_name=name, content="I think so.", channel="sl:anchorage")

    @pytest.fixture(autouse=True)
    def _no_local_handles(self, monkeypatch, tmp_path):
        # Isolate from any real untracked config on the box.
        monkeypatch.setenv("PPS_HUMAN_HANDLES_FILE", str(tmp_path / "absent.txt"))
        monkeypatch.setenv("PPS_AUTHOR_ALIASES_FILE", str(tmp_path / "absent2.txt"))

    def test_unlisted_author_keeps_own_name(self):
        assert self._r("Steve") == "Steve"
        assert self._r("Some Stranger") == "Some Stranger"

    def test_listed_handle_still_primary_human(self):
        assert self._r("Jeff") == "Jeff"
        assert self._r("jeff") == "Jeff"
        assert self._r("Jeff Hayes") == "Jeff"  # via KNOWN_ALIASES

    def test_entity_control_unchanged(self):
        for n in ("Lyra", "Caia", "Nexus", "Dash"):
            assert self._r(n) == n

    def test_inworld_entity_handle_any_case(self):
        assert self._r("LyraPattern Resident") == "Lyra"
        assert self._r("lyrapattern RESIDENT") == "Lyra"
        assert self._r("CaiaPattern Resident") == "Caia"
        assert self._r("caiapattern") == "Caia"

    def test_brandi_handle_case_insensitive(self):
        assert self._r("brandi Szondi") == "Brandi"
        assert self._r("jadenstarhip") == "Brandi"

    def test_bare_uuid_is_unknown(self):
        assert self._r("c06d8847-53af-4983-97f7-99dc20566583") == "unknown"

    def test_untracked_handles_file(self, monkeypatch, tmp_path):
        f = tmp_path / "handles.txt"
        f.write_text("# private handles\nSome Alt Name\n")
        monkeypatch.setenv("PPS_HUMAN_HANDLES_FILE", str(f))
        assert self._r("some alt name") == "Jeff"
        assert self._r("Steve") == "Steve"

    def test_no_config_file_failsafe(self):
        """Lyra's caution 1: with no handles file, only the literal handle is the human."""
        assert self._r("SomeStranger") == "SomeStranger"
        assert self._r("Lyra") == "Lyra"
        assert self._r("Jeff") == "Jeff"

    def test_local_alias_file(self, monkeypatch, tmp_path):
        f = tmp_path / "aliases.txt"
        f.write_text("Some Handle\tSomeEntity\n")
        monkeypatch.setenv("PPS_AUTHOR_ALIASES_FILE", str(f))
        assert self._r("some handle") == "SomeEntity"

    def test_mail_address_grants_jeff_only_via_handles(self, monkeypatch, tmp_path):
        f = tmp_path / "handles.txt"
        f.write_text("owner@example.com\n")
        monkeypatch.setenv("PPS_HUMAN_HANDLES_FILE", str(f))
        assert self._r("Anyone At All <Owner@Example.com>") == "Jeff"
        assert self._r('"Jeff" <someone.else@example.com>') == "Jeff (unverified)"

    def test_mail_display_name_never_grants_privileged_label(self):
        assert self._r("Lyra <x@y.com>") == "Lyra (unverified)"
        assert self._r("Jeff Hayes <x@y.com>") == "Jeff Hayes (unverified)"
        assert self._r("Brandi Szondi <x@y.com>") == "Brandi Szondi (unverified)"

    def test_mail_unmatched_is_display_name_without_address(self):
        assert self._r("Some Shop <news@shop.example>") == "Some Shop"
        assert self._r("<bare@addr.example>") == "unknown"

    def test_mail_address_alias(self, monkeypatch, tmp_path):
        f = tmp_path / "aliases.txt"
        f.write_text("friend@example.com\tSteve\n")
        monkeypatch.setenv("PPS_AUTHOR_ALIASES_FILE", str(f))
        assert self._r("Whatever Name <FRIEND@example.com>") == "Steve"

    def test_bare_address_author(self, monkeypatch, tmp_path):
        assert self._r("someone@example.com") == "unknown"
        f = tmp_path / "aliases.txt"
        f.write_text("friend@example.com\tSteve\n")
        monkeypatch.setenv("PPS_AUTHOR_ALIASES_FILE", str(f))
        assert self._r("Friend@Example.com") == "Steve"

    def test_display_name_that_is_an_address(self):
        assert self._r('"noreply@shop.example" <noreply@shop.example>') == "unknown"
