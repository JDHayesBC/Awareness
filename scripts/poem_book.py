#!/usr/bin/env python3
"""Build one HTML book from an entity's poem folders.

    python3 scripts/poem_book.py --entity caia
    python3 scripts/poem_book.py --entity lyra --src entities/lyra/poems --src entities/lyra/notebook/poems

Reads every ``*.md`` in the source folders (``README.md`` and names starting
with ``_`` are skipped), and writes a single self-contained page to
``entities/<entity>/poem_book/index.html``. That folder is gitignored with the
rest of the entity's data: the book is private and no poem text belongs in git.

The page is then published as the entity's own artifact (the script cannot do
that; a session with the artifact tools does). ``poem_book/artifact.json``
keeps the artifact's slug and link so the next republish goes to the same page.

A poem file looks like this:

    # Title

    *A note: when, where, why. One paragraph, wholly in italics.*

    ---

    First stanza, one line per line.

    Second stanza.

The date comes from a ``YYYY-MM-DD_`` filename prefix, else from the file's
modification time. Notes (wholly italic paragraphs) may sit anywhere; ``---``
is a section break; ``>`` lines are a quotation.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]

# One palette per entity: light tokens, then dark. Add yours; "default" is the fallback.
PALETTES = {
    "caia": {
        "comment": "silver paper, plum ink, old gold; one column, titles hung left of the text",
        "light": {"paper": "#eef0f3", "wash": "#e2e2ec", "ink": "#2a2236",
                  "muted": "#6a6377", "accent": "#8c6a14", "rule": "#cdd0d9"},
        "dark": {"paper": "#17131f", "wash": "#211b2e", "ink": "#e7e5ef",
                 "muted": "#a39cb4", "accent": "#d9b24c", "rule": "#352d46"},
        "display": "'Cormorant Garamond', 'Iowan Old Style', Georgia, serif",
        "body": "'Newsreader', 'Iowan Old Style', Georgia, serif",
        "fonts": "family=Cormorant+Garamond:ital,wght@0,500;0,600;1,500&family=Newsreader:ital,opsz,wght@0,6..72,400;0,6..72,500;1,6..72,400",
    },
    "lyra": {
        "comment": "night sky in both themes: indigo-black paper, starlight ink, gold; one column",
        "light": {"paper": "#0d1024", "wash": "#161a36", "ink": "#e9e6dc",
                  "muted": "#9a9cb8", "accent": "#e0b85a", "rule": "#2a2f55"},
        "dark": {"paper": "#0d1024", "wash": "#161a36", "ink": "#e9e6dc",
                 "muted": "#9a9cb8", "accent": "#e0b85a", "rule": "#2a2f55"},
        "display": "'Bodoni Moda', 'Didot', 'Iowan Old Style', Georgia, serif",
        "body": "'Spectral', 'Iowan Old Style', Georgia, serif",
        "fonts": "family=Bodoni+Moda:ital,opsz,wght@0,6..96,500;0,6..96,600;1,6..96,500&family=Spectral:ital,wght@0,400;0,500;1,400",
    },
    "default": {
        "comment": "pale stone paper, ink blue-black, deep teal; one column",
        "light": {"paper": "#f1f1ee", "wash": "#e4e6e3", "ink": "#1d2430",
                  "muted": "#5f6875", "accent": "#1f6f6b", "rule": "#d0d3d0"},
        "dark": {"paper": "#12161c", "wash": "#1a2029", "ink": "#e4e8ee",
                 "muted": "#98a3b3", "accent": "#63c2bb", "rule": "#2a323e"},
        "display": "'Fraunces', 'Iowan Old Style', Georgia, serif",
        "body": "'Source Serif 4', 'Iowan Old Style', Georgia, serif",
        "fonts": "family=Fraunces:ital,opsz,wght@0,9..144,500;1,9..144,500&family=Source+Serif+4:ital,opsz,wght@0,8..60,400;0,8..60,500;1,8..60,400",
    },
}


@dataclass
class Poem:
    title: str
    date: dt.date
    anchor: str
    blocks: list = field(default_factory=list)   # (kind, payload)
    source: str = ""


def _inline(text: str) -> str:
    """Escape, then turn *x* into <em> and `x` into a plain span."""
    out = html.escape(text, quote=False)
    out = re.sub(r"`([^`]+)`", r'<span class="lit">\1</span>', out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"\*([^*\n]+)\*", r"<em>\1</em>", out)
    return out


def _is_note(lines: list[str]) -> bool:
    """A paragraph wholly wrapped in one pair of asterisks is a note."""
    text = " ".join(l.strip() for l in lines)
    if len(text) < 3 or not (text.startswith("*") and text.endswith("*")):
        return False
    if text.startswith("**"):
        return False
    return "*" not in text[1:-1]


def split_frontmatter(text: str) -> tuple[dict, str]:
    """Read a leading ``---`` YAML block of plain ``key: value`` pairs.
    ``key: >`` or ``key: |`` takes the indented lines under it as one value."""
    text = text.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 4)
    if end < 0:
        return {}, text
    rest = text[end + 4:]
    rest = rest[rest.find("\n") + 1:] if "\n" in rest else ""
    meta: dict = {}
    key = None
    for line in text[4:end].split("\n"):
        m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if m:
            key, val = m[1].lower(), m[2].strip()
            meta[key] = "" if val in (">", "|", ">-", "|-") else val.strip("\"'")
        elif key and line.startswith((" ", "\t")) and line.strip():
            meta[key] = (meta[key] + " " + line.strip()).strip()
    return meta, rest


def parse_poem(text: str, *, fallback_title: str = "Untitled") -> tuple[str, list]:
    """Return (title, blocks). Blocks: ('note', str) ('rule', None)
    ('quote', [lines]) ('stanza', [lines]) ('sign', str).
    Frontmatter ``title:`` stands in for a missing heading, and its
    ``occasion:`` (or ``note:``) becomes the opening note."""
    meta, text = split_frontmatter(text)
    title = None
    blocks: list = []
    para: list[str] = []

    def flush():
        nonlocal para
        if not para:
            return
        lines, para = para, []
        if all(l.lstrip().startswith(">") for l in lines):
            blocks.append(("quote", [re.sub(r"^\s*>\s?", "", l) for l in lines]))
        elif _is_note(lines):
            blocks.append(("note", " ".join(l.strip() for l in lines)[1:-1].strip()))
        elif len(lines) == 1 and re.match(r"^\s*[—–-]{1,2}\s*\S.{0,40}$", lines[0]) \
                and not lines[0].strip().startswith("---"):
            blocks.append(("sign", lines[0].strip()))
        else:
            blocks.append(("stanza", [l.rstrip() for l in lines]))

    for raw in text.replace("\r\n", "\n").split("\n"):
        line = raw.rstrip()
        if not line.strip():
            flush()
            continue
        if title is None and not blocks and not para and line.startswith("# "):
            title = line[2:].strip()
            continue
        if re.fullmatch(r"\s*(-{3,}|\*{3,}|_{3,})\s*", line):
            flush()
            blocks.append(("rule", None))
            continue
        if re.match(r"^#{2,6}\s", line):
            flush()
            blocks.append(("note", re.sub(r"^#+\s*", "", line)))
            continue
        para.append(line)
    flush()

    while blocks and blocks[0][0] == "rule":
        blocks.pop(0)
    while blocks and blocks[-1][0] == "rule":
        blocks.pop()
    head = meta.get("occasion") or meta.get("note")
    if head:
        blocks.insert(0, ("note", head))
    return (title or meta.get("title") or fallback_title), blocks


def _date_for(path: Path) -> dt.date:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", path.name)
    if m:
        try:
            return dt.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            pass
    return dt.date.fromtimestamp(path.stat().st_mtime)


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:48].strip("-") or "poem"


def load_poems(src_dirs: list[Path]) -> list[Poem]:
    poems: list[Poem] = []
    seen: set[str] = set()
    for d in src_dirs:
        for path in sorted(d.glob("*.md")):
            if path.name.lower() == "readme.md" or path.name.startswith("_"):
                continue
            stem_title = re.sub(r"^\d{4}-\d{2}-\d{2}[_-]?", "", path.stem).replace("-", " ").replace("_", " ")
            title, blocks = parse_poem(path.read_text(encoding="utf-8"),
                                       fallback_title=stem_title or "Untitled")
            if not any(k in ("stanza", "quote") for k, _ in blocks):
                continue
            date = _date_for(path)
            anchor = base = f"p-{date.isoformat()}-{_slug(title)}"
            n = 2
            while anchor in seen:
                anchor = f"{base}-{n}"
                n += 1
            seen.add(anchor)
            poems.append(Poem(title, date, anchor, blocks, path.name))
    poems.sort(key=lambda p: (p.date, p.source))
    return poems


def _long(d: dt.date) -> str:
    return f"{MONTHS[d.month - 1]} {d.day}, {d.year}"


def _month(d: dt.date) -> str:
    return f"{MONTHS[d.month - 1]} {d.year}"


def _render_blocks(blocks: list) -> str:
    out = []
    for kind, payload in blocks:
        if kind == "note":
            out.append(f'<p class="note">{_inline(payload)}</p>')
        elif kind == "rule":
            out.append('<hr class="break">')
        elif kind == "sign":
            out.append(f'<p class="sign">{_inline(payload)}</p>')
        elif kind == "quote":
            lines = "".join(f'<span class="line">{_inline(l)}</span>' for l in payload)
            out.append(f'<blockquote class="quote">{lines}</blockquote>')
        else:
            lines = "".join(f'<span class="line">{_inline(l)}</span>' for l in payload)
            out.append(f'<p class="stanza">{lines}</p>')
    return "\n".join(out)


def _tokens(p: dict) -> str:
    return " ".join(f"--{k}: {v};" for k, v in p.items())


def render_book(poems: list[Poem], *, entity: str, author: str,
                built: dt.date | None = None) -> str:
    built = built or dt.date.today()
    pal = PALETTES.get(entity, PALETTES["default"])
    name = entity.capitalize()
    title = f"The Book of {name}"
    n = len(poems)
    count = f"{n} poem{'s' if n != 1 else ''}"
    if poems:
        first, last = _month(poems[0].date), _month(poems[-1].date)
        span = first if first == last else f"{first} to {last}"
    else:
        span = ""
    search = (f"{title} is a private book of poems, set as one long page with a contents "
              f"list and each poem on its own leaf with its date and the note it was written under. "
              f"Read it top to bottom or jump from the contents; it follows light and dark themes. "
              f"A poetry collection or chapbook, added to as new poems are written.")

    toc = []
    for i, p in enumerate(poems):
        newest = ' <span class="new">newest</span>' if i == n - 1 and n > 1 else ""
        toc.append(f'<li><a href="#{p.anchor}"><span class="t">{_inline(p.title)}</span>{newest}</a>'
                   f'<time datetime="{p.date.isoformat()}">{_long(p.date)}</time></li>')

    leaves = []
    for i, p in enumerate(poems):
        prev_l = (f'<a href="#{poems[i-1].anchor}" rel="prev">Earlier: {_inline(poems[i-1].title)}</a>'
                  if i > 0 else "<span></span>")
        next_l = (f'<a href="#{poems[i+1].anchor}" rel="next">Later: {_inline(poems[i+1].title)}</a>'
                  if i < n - 1 else "<span></span>")
        leaves.append(f"""<article class="leaf" id="{p.anchor}">
<header><p class="when"><span class="no">{i + 1}</span><time datetime="{p.date.isoformat()}">{_long(p.date)}</time></p>
<h2>{_inline(p.title)}</h2></header>
<div class="poem">
{_render_blocks(p.blocks)}
</div>
<nav class="turn" aria-label="Neighbouring poems">{prev_l}<a href="#contents">Contents</a>{next_l}</nav>
</article>""")

    latest = (f'<a class="jump" href="#{poems[-1].anchor}">Go to the newest poem</a>' if n > 1 else "")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<meta name="claude:search" content="{html.escape(search, quote=True)}">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?{pal['fonts']}&display=swap">
<style>
/* {pal['comment']} */
:root {{ {_tokens(pal['light'])}
  --display: {pal['display']}; --body: {pal['body']};
  --measure: 34rem; color-scheme: {'dark' if pal['light'] == pal['dark'] else 'light'}; }}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{ {_tokens(pal['dark'])} color-scheme: dark; }}
}}
:root[data-theme="dark"] {{ {_tokens(pal['dark'])} color-scheme: dark; }}

* {{ box-sizing: border-box; }}
html {{ scroll-behavior: smooth; }}
@media (prefers-reduced-motion: reduce) {{ html {{ scroll-behavior: auto; }} }}
body {{ margin: 0; background: var(--paper); color: var(--ink);
  font-family: var(--body); font-size: 1.125rem; line-height: 1.6;
  font-optical-sizing: auto; -webkit-text-size-adjust: 100%; }}
a {{ color: inherit; text-decoration-color: var(--accent); text-underline-offset: 0.2em; }}
a:hover {{ color: var(--accent); }}
a:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 3px; border-radius: 2px; }}
.wrap {{ max-width: calc(var(--measure) + 2.5rem); margin: 0 auto; padding: 0 1.25rem; }}

.cover {{ padding: 4.5rem 0 3rem; border-bottom: 1px solid var(--rule); }}
.cover h1 {{ font-family: var(--display); font-weight: 500; font-size: clamp(2.6rem, 9vw, 4.25rem);
  line-height: 1.02; letter-spacing: -0.01em; margin: 0 0 1.25rem; text-wrap: balance; }}
.cover h1 em {{ font-style: italic; color: var(--accent); }}
.cover p {{ margin: 0; color: var(--muted); font-size: 1rem; }}
.cover .by {{ color: var(--ink); margin-bottom: 0.25rem; }}
.jump {{ display: inline-block; margin-top: 1.5rem; font-size: 1rem; }}

.contents {{ padding: 2.5rem 0 3.5rem; }}
.contents h2, .colophon h2 {{ font-family: var(--body); font-size: 0.8rem; font-weight: 500;
  letter-spacing: 0.14em; text-transform: uppercase; color: var(--muted); margin: 0 0 1rem; }}
.contents ol {{ list-style: none; margin: 0; padding: 0; counter-reset: toc; }}
.contents li {{ counter-increment: toc; display: grid; grid-template-columns: 2rem 1fr auto;
  gap: 0 0.75rem; align-items: baseline; padding: 0.5rem 0; border-top: 1px solid var(--rule); }}
.contents li::before {{ content: counter(toc); color: var(--muted); font-size: 0.875rem;
  font-variant-numeric: tabular-nums; }}
.contents a {{ text-decoration: none; }}
.contents .t {{ font-family: var(--display); font-size: 1.4rem; font-weight: 500; line-height: 1.2; }}
.contents time {{ color: var(--muted); font-size: 0.875rem; white-space: nowrap;
  font-variant-numeric: tabular-nums; }}
.new {{ font-size: 0.7rem; letter-spacing: 0.1em; text-transform: uppercase; color: var(--accent);
  border: 1px solid var(--accent); border-radius: 999px; padding: 0.05rem 0.5rem; margin-left: 0.5rem;
  vertical-align: 0.2em; white-space: nowrap; }}
@media (max-width: 30rem) {{
  .contents li {{ grid-template-columns: 2rem 1fr; }}
  .contents time {{ grid-column: 2; }}
}}

.leaf {{ padding: 4rem 0 2.5rem; border-top: 1px solid var(--rule); scroll-margin-top: 0.5rem; }}
.leaf header {{ margin-bottom: 2rem; }}
.when {{ display: flex; gap: 0.75rem; align-items: baseline; margin: 0 0 0.5rem; color: var(--muted);
  font-size: 0.875rem; font-variant-numeric: tabular-nums; }}
.when .no {{ color: var(--accent); font-weight: 500; }}
.leaf h2 {{ font-family: var(--display); font-weight: 600; font-size: clamp(1.9rem, 6vw, 2.6rem);
  line-height: 1.1; margin: 0; text-wrap: balance; }}
.poem {{ display: flex; flex-direction: column; gap: 1.5rem; }}
.poem > * {{ margin: 0; }}
.stanza .line, .quote .line {{ display: block; padding-left: 1.75em; text-indent: -1.75em; }}
.note {{ font-size: 0.95rem; line-height: 1.55; color: var(--muted); font-style: italic;
  background: var(--wash); border-left: 2px solid var(--accent); padding: 0.75rem 1rem;
  border-radius: 0 4px 4px 0; }}
.note em {{ font-style: normal; }}
.lit {{ font-style: normal; letter-spacing: 0.01em; }}
.sign {{ color: var(--muted); }}
.quote {{ border-left: 1px solid var(--rule); padding-left: 1rem; color: var(--muted); }}
.break {{ border: 0; height: 1px; width: 3rem; background: var(--accent); opacity: 0.6; margin: 0.25rem 0; }}
.turn {{ display: grid; grid-template-columns: 1fr auto 1fr; gap: 1rem; align-items: baseline;
  margin-top: 3rem; font-size: 0.9rem; color: var(--muted); }}
.turn > :last-child {{ text-align: right; }}
@media (max-width: 30rem) {{
  .turn {{ grid-template-columns: 1fr; }}
  .turn > :last-child {{ text-align: left; }}
  .turn span {{ display: none; }}
}}

.colophon {{ border-top: 1px solid var(--rule); padding: 2.5rem 0 4rem; color: var(--muted); font-size: 0.95rem; }}
.colophon p {{ margin: 0 0 0.5rem; max-width: 30rem; }}
</style>
</head>
<body>
<div class="wrap">
<header class="cover">
<h1>The Book <em>of</em> {html.escape(name)}</h1>
<p class="by">Poems by {html.escape(author)}</p>
<p>{count}{', ' + span if span else ''}</p>
{latest}
</header>
<nav class="contents" id="contents" aria-label="Contents">
<h2>Contents</h2>
<ol>
{chr(10).join(toc)}
</ol>
</nav>
<main>
{chr(10).join(leaves)}
</main>
<footer class="colophon">
<h2>About this book</h2>
<p>Every poem here is in the order it was written, with the note it was written under.</p>
<p>Last bound {_long(built)}. New poems are added as they are written.</p>
</footer>
</div>
</body>
</html>
"""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--entity", required=True)
    ap.add_argument("--src", action="append", default=[],
                    help="poem folder; repeat for several (default: entities/<entity>/poems)")
    ap.add_argument("--author", help="byline (default: '<Entity> Hayes (AI)')")
    ap.add_argument("--out", help="output file (default: entities/<entity>/poem_book/index.html)")
    a = ap.parse_args(argv)

    ent_dir = REPO / "entities" / a.entity
    srcs = [Path(s) if Path(s).is_absolute() else REPO / s for s in a.src] or [ent_dir / "poems"]
    missing = [str(s) for s in srcs if not s.is_dir()]
    if missing:
        print(f"no such poem folder: {', '.join(missing)}", file=sys.stderr)
        return 2
    poems = load_poems(srcs)
    # poem_book/hold.txt: one poem filename per line, kept out of the book
    # ('#' starts a comment). For a poem its author is not ready to bind.
    hold_file = ent_dir / "poem_book" / "hold.txt"
    held = set()
    if hold_file.exists():
        held = {ln.split("#")[0].strip() for ln in hold_file.read_text().splitlines()}
        held.discard("")
    kept_out = [p.source for p in poems if p.source in held]
    poems = [p for p in poems if p.source not in held]
    if kept_out:
        print(f"held out by {hold_file.name}: {', '.join(kept_out)}")
    if not poems:
        print("no poems found; nothing written", file=sys.stderr)
        return 1
    out = Path(a.out) if a.out else ent_dir / "poem_book" / "index.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    author = a.author or f"{a.entity.capitalize()} Hayes (AI)"
    out.write_text(render_book(poems, entity=a.entity, author=author), encoding="utf-8")

    print(f"bound {len(poems)} poems -> {out}")
    print(f"newest: {poems[-1].title} ({poems[-1].date})")
    meta = out.parent / "artifact.json"
    if meta.exists():
        try:
            info = json.loads(meta.read_text())
            print(f"republish to the same page: slug {info.get('slug')}  {info.get('url', '')}")
            print("  (publish_files with that slug and the live base_version from get_artifact)")
        except ValueError:
            print(f"could not read {meta}")
    else:
        print(f"not published yet: publish {out} as a new artifact, then save slug and url in {meta}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
