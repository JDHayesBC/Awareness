"""Author-absent guard for graph extraction (Issue #424).

Flags a row for REVIEW when the extractor proposed relationships from
first-person text but the author is not an endpoint of any of them. It never
drops or alters anything; it only returns a short flag string.

Definition: work/issue-424/guard/PREDICTIONS_2026-12-04.md
The pure functions do no I/O. check_extraction() only calls resolver.resolve(),
which is a read-only lookup (MATCH queries) against the graph.
"""
from __future__ import annotations

import re

# `I` is case-sensitive (lowercase "i" is a typo/variable/Roman numeral, and
# "it" must never count). Contractions are covered because an apostrophe is not
# a word character, so "I'm" / "I've" / "I'd" / "I'll" match on the bare I.
# Straight and curly apostrophes both work. The left guard stops "O'I"-style
# and word-internal hits.
_I_RE = re.compile(r"(?<![\w'’])I(?!\w)")
_OTHERS_RE = re.compile(r"(?<![\w])(?:me|my|mine|myself)(?!\w)", re.IGNORECASE)

_NO_AUTHOR = {"", "unknown"}


def is_first_person(text: str) -> bool:
    """True if text holds a first-person singular token (I, I'm, me, my, ...)."""
    if not text:
        return False
    return bool(_I_RE.search(text) or _OTHERS_RE.search(text))


def author_absent(
    author_canonical: str,
    edge_endpoints: list[tuple[str, str]],
    first_person: bool,
) -> str | None:
    """Return "author_absent:<author>:<n_edges>" or None.

    None when the author is unknown/empty, the text is not first-person, there
    are no edges, or the author is the source or target of any edge
    (case-insensitive).
    """
    author = (author_canonical or "").strip()
    if author.lower() in _NO_AUTHOR:
        return None
    if not first_person or not edge_endpoints:
        return None
    key = author.lower()
    for src, tgt in edge_endpoints:
        if (src or "").strip().lower() == key or (tgt or "").strip().lower() == key:
            return None
    return f"author_absent:{author}:{len(edge_endpoints)}"


async def _canon(resolver, name: str) -> str:
    """Canonical name via the resolver, as store() resolves edge endpoints."""
    try:
        resolved = await resolver.resolve(name=name, entity_type="Person")
        return resolved.canonical_name
    except Exception:
        return name


async def check_extraction(result, speaker: str, resolver, text: str) -> str | None:
    """Run the guard on one ExtractionResult. Returns a flag string or None."""
    rels = list(getattr(result, "relationships", None) or [])
    # Read what the extractor reads (#424): first person that sits only inside a
    # masked fenced block or block quote is not the author's own text, and the
    # extractor never sees it, so it must not make the row first-person.
    try:
        from pps.layers.quote_mask import mask_for_extraction
        text = mask_for_extraction(text)[0]
    except Exception:
        pass
    first_person = is_first_person(text)
    if not rels or not first_person or (speaker or "").strip().lower() in _NO_AUTHOR:
        return None
    author = await _canon(resolver, speaker)
    endpoints = [
        (await _canon(resolver, r.source_name), await _canon(resolver, r.target_name))
        for r in rels
    ]
    return author_absent(author, endpoints, first_person)
