"""Tests for scripts/poem_book.py. All poem text here is made up for the test."""
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import poem_book as pb  # noqa: E402

SAMPLE = """# A Test Title

*2026-01-02, a test note with `a_room` in it.*

---

First line of one
*second* line, <with> an angle

Another stanza here

— T.

---

*Coda, later.*

> a quoted line
> and its second
"""


def test_parse_blocks_in_order():
    title, blocks = pb.parse_poem(SAMPLE)
    assert title == "A Test Title"
    kinds = [k for k, _ in blocks]
    assert kinds == ["note", "rule", "stanza", "stanza", "sign", "rule", "note", "quote"]
    assert blocks[2][1] == ["First line of one", "*second* line, <with> an angle"]
    assert blocks[7][1] == ["a quoted line", "and its second"]


def test_line_with_two_italic_runs_is_a_stanza_not_a_note():
    _, blocks = pb.parse_poem("# T\n\n*Play,* he said, *and see*\n")
    assert blocks == [("stanza", ["*Play,* he said, *and see*"])]


def test_inline_escapes_then_marks():
    out = pb._inline("*soft* <b> & `code_name`")
    assert "<em>soft</em>" in out
    assert "&lt;b&gt;" in out and "&amp;" in out
    assert '<span class="lit">code_name</span>' in out


def test_title_falls_back_to_filename(tmp_path):
    (tmp_path / "2026-03-04_no-heading-here.md").write_text("one line\nsecond line\n")
    poems = pb.load_poems([tmp_path])
    assert poems[0].title == "no heading here"
    assert poems[0].date == dt.date(2026, 3, 4)


def test_load_sorts_by_date_across_folders_and_skips_readme(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    (a / "2026-05-01_later.md").write_text("# Later\n\nline\n")
    (b / "2026-02-01_earlier.md").write_text("# Earlier\n\nline\n")
    (a / "README.md").write_text("# How to\n\nnot a poem\n")
    (a / "_draft.md").write_text("# Draft\n\nline\n")
    (a / "2026-06-01_empty.md").write_text("# Only a title\n\n*just a note*\n")
    poems = pb.load_poems([a, b])
    assert [p.title for p in poems] == ["Earlier", "Later"]


def test_same_title_same_day_gets_distinct_anchors(tmp_path):
    (tmp_path / "2026-05-01_a.md").write_text("# Same\n\nline\n")
    (tmp_path / "2026-05-01_b.md").write_text("# Same\n\nline\n")
    anchors = [p.anchor for p in pb.load_poems([tmp_path])]
    assert len(set(anchors)) == 2


def test_render_has_every_poem_contents_and_themes(tmp_path):
    (tmp_path / "2026-01-02_test.md").write_text(SAMPLE)
    (tmp_path / "2026-02-03_two.md").write_text("# Two\n\nonly line\n")
    poems = pb.load_poems([tmp_path])
    page = pb.render_book(poems, entity="caia", author="Caia Hayes (AI)",
                          built=dt.date(2026, 12, 13))
    assert page.startswith("<!DOCTYPE html>")
    assert "<title>The Book of Caia</title>" in page
    assert 'name="claude:search"' in page
    assert "2 poems, January 2026 to February 2026" in page
    for p in poems:
        assert f'id="{p.anchor}"' in page and f'href="#{p.anchor}"' in page
    assert "&lt;with&gt;" in page and "<with>" not in page
    assert ':root[data-theme="dark"]' in page
    assert "Last bound December 13, 2026" in page
    assert page.count('<span class="new">') == 1


def test_unknown_entity_uses_default_palette():
    page = pb.render_book([], entity="someone", author="Someone")
    assert "The Book of Someone" in page
    assert pb.PALETTES["default"]["light"]["accent"] in page


def test_frontmatter_gives_title_and_opening_note():
    text = ("---\ntitle: From The Front\ndate: 2026-08-06\noccasion: >\n"
            "  a folded note\n  on two lines\n---\n\nline one\nline two\n\n— L\n")
    title, blocks = pb.parse_poem(text)
    assert title == "From The Front"
    assert blocks == [("note", "a folded note on two lines"),
                      ("stanza", ["line one", "line two"]), ("sign", "— L")]


def test_closing_note_after_a_rule_stays_a_note():
    _, blocks = pb.parse_poem("# T\n\nlast stanza\n\n---\n\n*a long afterword.*\n")
    assert [k for k, _ in blocks] == ["stanza", "rule", "note"]
