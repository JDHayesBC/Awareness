"""
Mask quoted blocks before graph extraction (issue 424).

A message can carry material its author did not say as themselves: a pasted
block, a quotation, lines in a character's voice. The graph extractor has
been seen turning the first-person lines of a fenced block into facts about
a real person. This module removes the two block forms that carry an
explicit mark, so that the extractor never sees them:

  - fenced blocks (a line starting with three or more backticks or tildes,
    up to the matching closing line, or to the end of the text if unclosed)
  - block-quote lines (lines starting with ">"; ">>>" quotes to the end)

Inline spans (single backticks, quotation marks) are left alone.
Pure functions, standard library only.
"""
import re

PLACEHOLDER = "[quoted block omitted]"

_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_BLOCKQUOTE = re.compile(r"^ {0,3}>")


def mask_quoted_blocks(text, mask_fences=True, mask_blockquotes=True, placeholder=PLACEHOLDER):
    """Return (masked_text, number_of_blocks_masked)."""
    if not text:
        return text, 0
    lines = text.split("\n")
    out = []
    count = 0
    i = 0
    while i < len(lines):
        line = lines[i]
        opened = _FENCE_OPEN.match(line) if mask_fences else None
        if opened:
            marker, rest = opened.group(1), opened.group(2)
            char = marker[0]
            if char == "`" and "`" in rest:
                # An inline code span that happens to start the line.
                out.append(line)
                i += 1
                continue
            closing = re.compile(r"^ {0,3}%s{%d,}\s*$" % (re.escape(char), len(marker)))
            j = i + 1
            while j < len(lines) and not closing.match(lines[j]):
                j += 1
            if placeholder:
                out.append(placeholder)
            count += 1
            i = j + 1
            continue
        if mask_blockquotes and _BLOCKQUOTE.match(line):
            if line.lstrip().startswith(">>>"):
                j = len(lines)
            else:
                j = i
                while j < len(lines) and _BLOCKQUOTE.match(lines[j]):
                    j += 1
            if placeholder:
                out.append(placeholder)
            count += 1
            i = j
            continue
        out.append(line)
        i += 1
    return "\n".join(out), count


def has_own_text(masked_text, placeholder=PLACEHOLDER):
    """True if anything besides placeholders and whitespace is left."""
    rest = masked_text.replace(placeholder, "") if placeholder else masked_text
    return bool(rest.strip())


# House settings: the one place that decides what the graph extractor is not shown.
# Both marked forms are masked. A quoted line credited to the wrong person
# stays in the graph, while a true fact lost from one message usually recurs
# in others.
MASK_FENCED_BLOCKS = True
MASK_BLOCKQUOTES = True
EXTRACTION_PLACEHOLDER = PLACEHOLDER


def mask_for_extraction(text):
    """Return (masked_text, n_blocks_masked) under the house settings."""
    return mask_quoted_blocks(
        text,
        mask_fences=MASK_FENCED_BLOCKS,
        mask_blockquotes=MASK_BLOCKQUOTES,
        placeholder=EXTRACTION_PLACEHOLDER,
    )
