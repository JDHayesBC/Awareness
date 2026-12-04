"""Unit tests for pps/layers/quote_mask.py (#424). Invented fixtures only."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from layers import quote_mask  # noqa: E402
from layers.quote_mask import (  # noqa: E402
    PLACEHOLDER,
    has_own_text,
    mask_for_extraction,
    mask_quoted_blocks,
)

F = "`" * 3

# (text, expected blocks, expected has_own_text)
CASES = [
    ("plain words only", 0, True),
    ("Asha\n\n" + F + "\nI am the tide.\nI rise.\n" + F, 1, True),
    (F + "\nI am the tide.\n" + F, 1, False),
    ("before\n" + F + "python\nx = 1\n" + F + "\nafter", 1, True),
    ("open only\n" + F + "\nI never close", 1, True),
    ("Tomas\n> I am the tide.\n> I rise.\nmy own line", 1, True),
    ("> only a quote", 1, False),
    (">>> quote to the end\nstill quoted", 1, False),
    ("use `x` inline and \"I am\" in marks", 0, True),
    (F + "code" + F + " on one line", 0, True),
    ("a\n" + F + "\nb\n" + F + "\nc\n> d\ne", 2, True),
    ("~~~\ntilde block\n~~~\nown", 1, True),
]


@pytest.mark.parametrize("text,want_n,want_own", CASES)
def test_draft_cases(text, want_n, want_own):
    masked, n = mask_quoted_blocks(text)
    assert n == want_n
    assert has_own_text(masked) == want_own
    if n:
        assert "tide" not in masked
        assert "never close" not in masked
        assert "still quoted" not in masked


def test_placeholder_empty_removes_block():
    m, n = mask_quoted_blocks("Asha\n\n" + F + "\nI am the tide.\n" + F, placeholder="")
    assert n == 1 and m.strip() == "Asha"
    assert PLACEHOLDER not in m


def test_blockquotes_off():
    m, n = mask_quoted_blocks("Tomas\n> quoted", mask_blockquotes=False)
    assert n == 0 and "quoted" in m


def test_fence_indent_three_is_fence():
    m, n = mask_quoted_blocks("a\n   " + F + "\nI am the tide.\n   " + F + "\nb")
    assert n == 1 and "tide" not in m


def test_fence_indent_four_is_not_fence():
    text = "a\n    " + F + "\nI am the tide.\n    " + F + "\nb"
    m, n = mask_quoted_blocks(text)
    assert n == 0 and m == text


def test_four_backtick_block_holds_three_backtick_line():
    text = "a\n````\nI am the tide.\n" + F + "\nstill inside\n````\nafter"
    m, n = mask_quoted_blocks(text)
    assert n == 1
    assert "tide" not in m and "still inside" not in m
    assert m.endswith("after")


def test_tilde_fence_not_closed_by_backticks():
    text = "a\n~~~\nI am the tide.\n" + F + "\nstill inside\n~~~\nafter"
    m, n = mask_quoted_blocks(text)
    assert n == 1
    assert "still inside" not in m and m.endswith("after")


def test_info_string_after_opening_fence():
    m, n = mask_quoted_blocks("a\n" + F + "poem title\nI am the tide.\n" + F + "\nb")
    assert n == 1 and "tide" not in m and "poem title" not in m


def test_crlf_line_endings():
    text = "Asha\r\n" + F + "\r\nI am the tide.\r\n" + F + "\r\nafter"
    m, n = mask_quoted_blocks(text)
    assert n == 1
    assert "tide" not in m
    assert "after" in m


def test_empty_and_none():
    assert mask_quoted_blocks("") == ("", 0)
    assert mask_quoted_blocks(None) == (None, 0)


def test_nothing_to_mask_is_unchanged():
    text = "Asha and Tomas walked.\n\nThey talked about the kiln.\n"
    assert mask_quoted_blocks(text) == (text, 0)


def test_consecutive_blockquote_lines_are_one_block():
    m, n = mask_quoted_blocks("> one\n> two\n> three\nown")
    assert n == 1
    assert m == PLACEHOLDER + "\nown"


def test_separated_blockquotes_are_two_blocks():
    m, n = mask_quoted_blocks("> one\nown\n> two")
    assert n == 2


def test_fences_off():
    text = "a\n" + F + "\nI am the tide.\n" + F
    m, n = mask_quoted_blocks(text, mask_fences=False)
    assert n == 0 and m == text


def test_has_own_text_default_placeholder():
    assert not has_own_text(PLACEHOLDER + "\n  " + PLACEHOLDER + "\n")
    assert has_own_text(PLACEHOLDER + "\nAsha")
    assert not has_own_text("   \n")


def test_has_own_text_empty_placeholder():
    assert has_own_text("Asha", "")
    assert not has_own_text("  \n ", "")
    # With no placeholder to strip, the default marker text counts as text.
    assert has_own_text(PLACEHOLDER, "")


# ---- house settings ----

FENCED = "Asha\n" + F + "\nI am the tide.\n" + F + "\nafter"
QUOTED = "Tomas\n> I am the tide.\nafter"


def test_house_fence_on(monkeypatch):
    monkeypatch.setattr(quote_mask, "MASK_FENCED_BLOCKS", True)
    m, n = mask_for_extraction(FENCED)
    assert n == 1 and "tide" not in m


def test_house_fence_off(monkeypatch):
    monkeypatch.setattr(quote_mask, "MASK_FENCED_BLOCKS", False)
    m, n = mask_for_extraction(FENCED)
    assert n == 0 and m == FENCED


def test_house_blockquote_on(monkeypatch):
    monkeypatch.setattr(quote_mask, "MASK_BLOCKQUOTES", True)
    m, n = mask_for_extraction(QUOTED)
    assert n == 1 and "tide" not in m


def test_house_blockquote_off(monkeypatch):
    monkeypatch.setattr(quote_mask, "MASK_BLOCKQUOTES", False)
    m, n = mask_for_extraction(QUOTED)
    assert n == 0 and m == QUOTED


def test_house_placeholder_empty(monkeypatch):
    monkeypatch.setattr(quote_mask, "EXTRACTION_PLACEHOLDER", "")
    m, n = mask_for_extraction(FENCED)
    assert n == 1
    assert PLACEHOLDER not in m and "tide" not in m
    assert m == "Asha\nafter"


def test_house_defaults():
    # Deliberate settings (#424). Changing one should mean changing this test.
    assert quote_mask.MASK_FENCED_BLOCKS is True
    assert quote_mask.MASK_BLOCKQUOTES is True
    assert quote_mask.EXTRACTION_PLACEHOLDER == PLACEHOLDER


def test_house_default_masks_both_forms():
    m, n = mask_for_extraction(FENCED)
    assert n == 1 and "tide" not in m
    m, n = mask_for_extraction(QUOTED)
    assert n == 1 and "tide" not in m and m == "Tomas\n" + PLACEHOLDER + "\nafter"
