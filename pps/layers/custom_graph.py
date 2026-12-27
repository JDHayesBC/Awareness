"""
Layer 3: Custom Knowledge Graph — Direct Neo4j Implementation

Replaces Graphiti (graphiti_core) with a transparent, locally-controlled pipeline:

    text → EntityExtractor → EntityResolver → GraphEmbedder → Neo4j

Key advantages over Graphiti:
- Free, local embeddings (sentence-transformers, no OpenAI quota)
- Full control over extraction prompts and validation
- Transparent dedup via multi-signal resolution
- No 30s lazy-import overhead, no opaque internals to monkey-patch

Environment variables:
    NEO4J_URI           Neo4j connection URI   (default: bolt://localhost:7687)
    NEO4J_USER          Neo4j username         (default: neo4j)
    NEO4J_PASSWORD      Neo4j password         (required)
    GRAPHITI_GROUP_ID   Entity isolation group (default: derived from ENTITY_NAME/ENTITY_PATH)
    CUSTOM_LLM_BASE_URL Passed through to EntityExtractor
    CUSTOM_LLM_MODEL    Passed through to EntityExtractor
    EMBEDDING_MODEL     Passed through to GraphEmbedder
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import numpy as np

from . import LayerHealth, LayerType, PatternLayer, SearchResult, author_guard
from .entity_extractor import EntityExtractor, ExtractionResult, _JUNK_EXACT_NAMES
from .entity_resolver import EntityResolver, KNOWN_ALIASES
from .graph_embedder import GraphEmbedder
from .timefmt import age_text, parse_utc, when_text

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# Defaults
# ─────────────────────────────────────────────

_DEFAULT_NEO4J_URI = "bolt://localhost:7687"
_DEFAULT_NEO4J_USER = "neo4j"


def _default_group_id() -> str:
    """Derive group_id from ENTITY_NAME or ENTITY_PATH, falling back to 'default'."""
    name = os.environ.get("ENTITY_NAME", "")
    if name:
        return name.lower()
    path = os.environ.get("ENTITY_PATH", "")
    if path:
        from pathlib import Path
        return Path(path).name.lower()
    return "default"


def _coerce_msg_id(value) -> Optional[int]:
    """Normalise a conversation row id to a non-negative int, else None.

    Accepts an int (not bool) or a digits-only string. Anything else means
    "source row unknown", which the Cypher writes as an absent property.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            return int(text)
    return None


# ─────────────────────────────────────────────
# Cypher constants
# ─────────────────────────────────────────────

_MERGE_ENTITY = """
MERGE (e:Entity {name: $name, group_id: $gid})
ON CREATE SET
    e.uuid = $uuid,
    e.entity_type = $entity_type,
    e.summary = $summary,
    e.embedding = $embedding,
    e.created_at = CASE WHEN $msg_ts IS NOT NULL THEN datetime($msg_ts) ELSE datetime() END,
    e.created_by_msg_id = $src_msg_id,
    e.mention_count = 1,
    e.importance = null,
    e.curated_at = null,
    e.summary_updated_at = null,
    e.summary_mention_count = null
ON MATCH SET
    e.summary = CASE WHEN $summary <> '' THEN $summary ELSE e.summary END,
    e.embedding = $embedding,
    e.updated_at = datetime(),
    e.mention_count = coalesce(e.mention_count, 0) + 1
RETURN e.uuid AS uuid
"""

_MERGE_EDGE = """
MATCH (s:Entity {name: $source_name, group_id: $gid})
MATCH (t:Entity {name: $target_name, group_id: $gid})
MERGE (s)-[r:RELATES_TO {fact_hash: $fact_hash}]->(t)
ON CREATE SET
    r.uuid = $uuid,
    r.name = $edge_type,
    r.fact = $fact_text,
    r.embedding = $embedding,
    r.group_id = $gid,
    r.created_at = CASE WHEN $msg_ts IS NOT NULL THEN datetime($msg_ts) ELSE datetime() END,
    r.created_by_msg_id = $src_msg_id,
    r.source_msg_ids = CASE WHEN $src_msg_id IS NULL THEN null ELSE [$src_msg_id] END,
    r.mention_count = 1,
    r.importance = null,
    r.curated_at = null
ON MATCH SET
    r.updated_at = datetime(),
    r.source_msg_ids = CASE
        WHEN $src_msg_id IS NULL THEN r.source_msg_ids
        WHEN $src_msg_id IN coalesce(r.source_msg_ids, []) THEN r.source_msg_ids
        ELSE coalesce(r.source_msg_ids, []) + $src_msg_id
    END,
    r.mention_count = coalesce(r.mention_count, 0) + 1
RETURN r.uuid AS uuid
"""

_FULLTEXT_ENTITIES = """
CALL db.index.fulltext.queryNodes('entity_name_ft', $query)
YIELD node, score
WHERE node.group_id = $gid
RETURN node.uuid AS uuid, node.name AS name, node.summary AS summary,
       node.entity_type AS entity_type, score AS ft_score
LIMIT $k
"""

_VECTOR_ENTITIES = """
CALL db.index.vector.queryNodes('entity_embedding', $k, $embedding)
YIELD node, score
WHERE node.group_id = $gid
RETURN node.uuid AS uuid, node.name AS name, node.summary AS summary,
       node.entity_type AS entity_type, score AS vec_score
LIMIT $k
"""

_FULLTEXT_EDGES = """
CALL db.index.fulltext.queryRelationships('edge_fact_ft', $query)
YIELD relationship, score
WHERE relationship.group_id = $gid
RETURN relationship.uuid AS uuid, relationship.fact AS fact,
       relationship.name AS edge_type, relationship.created_at AS created_at,
       relationship.mention_count AS mention_count, score AS ft_score
LIMIT $k
"""

_VECTOR_EDGES = """
CALL db.index.vector.queryRelationships('edge_embedding', $k, $embedding)
YIELD relationship, score
WHERE relationship.group_id = $gid
RETURN relationship.uuid AS uuid, relationship.fact AS fact,
       relationship.name AS edge_type, relationship.created_at AS created_at,
       relationship.mention_count AS mention_count, score AS vec_score
LIMIT $k
"""

_HEALTH_QUERY = """
MATCH (e:Entity {group_id: $gid}) RETURN count(e) AS entity_count
"""

_HEALTH_EDGE_QUERY = """
MATCH ()-[r:RELATES_TO {group_id: $gid}]->() RETURN count(r) AS edge_count
"""

# Neighborhood traversal: find entity by exact name (case-insensitive fallback)
# Returns entity summary + connected edges with source/target names
_EXPLORE_FIND_ENTITY = """
MATCH (e:Entity {group_id: $gid})
WHERE toLower(e.name) = toLower($name)
RETURN e.uuid AS uuid, e.name AS name, e.summary AS summary,
       e.entity_type AS entity_type, e.mention_count AS mention_count
LIMIT 1
"""

_EXPLORE_NEIGHBORHOOD = """
MATCH (center:Entity {group_id: $gid})
WHERE toLower(center.name) = toLower($name)
MATCH (center)-[r:RELATES_TO]-(other)
WHERE r.group_id = $gid
RETURN r.uuid AS uuid, r.fact AS fact, r.name AS edge_type,
       r.mention_count AS mention_count,
       startNode(r).name AS source_name, endNode(r).name AS target_name
ORDER BY coalesce(r.mention_count, 1) DESC
LIMIT $k
"""

# Ambient graph-recall v2 (work/ambient-recall-v3/README.md §5) — edges only,
# with the fields the re-ranker needs (embedding, mention_count, created_at)
# that the plain _FULLTEXT_EDGES/_VECTOR_EDGES queries above don't return.
_RECALL_FULLTEXT_EDGES = """
CALL db.index.fulltext.queryRelationships('edge_fact_ft', $query) YIELD relationship AS r, score
WHERE r.group_id = $gid
RETURN r.uuid AS uuid, r.fact AS fact, r.name AS edge_type,
       coalesce(r.mention_count, 1) AS mc, toString(r.created_at) AS created_at,
       r.embedding AS emb
LIMIT $k
"""

_RECALL_VECTOR_EDGES = """
CALL db.index.vector.queryRelationships('edge_embedding', $k, $embedding) YIELD relationship AS r, score
WHERE r.group_id = $gid
RETURN r.uuid AS uuid, r.fact AS fact, r.name AS edge_type,
       coalesce(r.mention_count, 1) AS mc, toString(r.created_at) AS created_at,
       r.embedding AS emb
LIMIT $k
"""


# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

def _fact_hash(fact_text: str) -> str:
    """SHA-256 fingerprint of a normalized fact — used as the MERGE key for edges."""
    normalized = " ".join(fact_text.lower().split())
    return hashlib.sha256(normalized.encode()).hexdigest()


def _rrf_score(rank: int, k: int = 60) -> float:
    """Reciprocal rank fusion score for a given rank position."""
    return 1.0 / (k + rank)


def _merge_rrf(
    fulltext: list[dict],
    vector: list[dict],
    id_key: str,
) -> list[dict]:
    """
    Combine fulltext and vector result lists via reciprocal rank fusion.

    Each row must have an ``id_key`` field for deduplication.
    Returns rows sorted by combined RRF score, highest first.
    """
    scores: dict[str, float] = {}
    rows: dict[str, dict] = {}

    for rank, row in enumerate(fulltext):
        uid = row[id_key]
        scores[uid] = scores.get(uid, 0.0) + _rrf_score(rank)
        rows[uid] = row

    for rank, row in enumerate(vector):
        uid = row[id_key]
        scores[uid] = scores.get(uid, 0.0) + _rrf_score(rank)
        if uid not in rows:
            rows[uid] = row

    return sorted(rows.values(), key=lambda r: scores[r[id_key]], reverse=True)


# ─────────────────────────────────────────────
# Ambient graph-recall v2 (work/ambient-recall-v3/README.md §5)
#
# Ported from the read-only prototype at work/ambient-recall-v3/recall_proto.py
# (build_query_v2, new_recall_v2, specificity, global_novelty, temporal_cooldown,
# recency, lucene_safe, render_block). Kept as free functions — same names, same
# math — so they're unit-testable against fake edge rows without Neo4j.
# ─────────────────────────────────────────────

_LUCENE_SPECIALS = re.compile(r'[+\-!(){}\[\]^"~*?:\\/]|&&|\|\|')

# There is exactly one carbon human in this graph; "prior turns by the human
# author" (README §5 query blend) always means Jeff, regardless of which
# entity's group_id we're recalling against.
_RECALL_HUMAN_AUTHOR = "Jeff"


def lucene_safe(q: str) -> str:
    """Strip Lucene special characters so the fulltext leg never throws.

    Bug fixed here (README §2/§4): the server previously fed the raw prompt
    into `db.index.fulltext.queryNodes/queryRelationships` — a stray '?' or
    '"' in the query text raises, the exception is swallowed by the caller's
    try/except, and half the retrieval silently vanishes.
    """
    return " ".join(_LUCENE_SPECIALS.sub(" ", q or "").split())


def specificity(fact: str) -> float:
    """Concrete facts (numbers, quoted names, proper nouns) are the ones
    otherwise worth asking to have repeated. Only ~6.5% of edges carry a
    digit; ~29% a quote."""
    s = 1.0
    if re.search(r"\d", fact or ""):
        s += 0.30
    if re.search(r"['\"‘’“”]", fact or ""):
        s += 0.15
    caps = len(re.findall(r"\b[A-Z][a-z]{2,}", fact or ""))
    s += 0.05 * min(max(caps - 1, 0), 4)
    return s


def global_novelty(mention_count: int) -> float:
    """Well-worn in the whole graph (re-extracted many times) → already-held,
    already-known → low novelty."""
    return 1.0 / (1.0 + math.log(max(mention_count, 1)))


def temporal_cooldown(edge_uuid: str, turn_idx: int, shown: dict) -> float:
    """Shown by the formatter recently → decay. The HABITUATING sense — the
    opposite adaptation curve from the [urgent]/[arcs] klaxon, which must
    escalate and never fade. `shown` is {edge_uuid: turn_idx last surfaced},
    kept by the caller across calls so cooldown persists turn to turn."""
    last = shown.get(edge_uuid)
    if last is None:
        return 1.0
    d = turn_idx - last
    return 0.10 if d < 4 else (0.45 if d < 12 else 1.0)


def recency(created_at: str, now: datetime) -> float:
    """Mild boost for facts from the last ~6 weeks. The echo/in-window drops
    already suppress facts literally still in view; this lifts recent-but-
    unheld facts (e.g. something said in Haven a few hours ago)."""
    try:
        ts = (created_at or "").replace("Z", "+00:00").replace(" ", "T")
        t = datetime.fromisoformat(ts)
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        age = (now - t).total_seconds() / 86400.0
        return 1.0 + 0.4 * math.exp(-max(age, 0) / 45.0)
    except Exception:
        return 1.0


def render_recall_block(picked: list[dict]) -> str:
    """Render the ambient `[recall]` block (README §5). Replaces the old
    '- rich_texture: N facts matched …' manifest count line. Empty-when-none
    so the composer can omit the block entirely rather than print a header
    with nothing under it."""
    if not picked:
        return ""
    lines = ["**[recall]**"]
    for s in picked:
        lines.append(f"· {s.get('fact', '')}  ({s.get('created_at', '?')})")
    return "\n".join(lines)


def _unit_vec(v) -> np.ndarray:
    arr = np.asarray(v, dtype=np.float32)
    n = np.linalg.norm(arr)
    return arr / n if n else arr


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    return float(a @ b / (na * nb)) if na and nb else 0.0


def _normalize_ts(ts: str) -> str:
    """Normalize an ISO or space-separated timestamp to 'YYYY-MM-DD HH:MM'
    (minute precision — matches the composer's window-row timestamps) so
    lexical comparison works regardless of which format a given caller used."""
    if not ts:
        return ""
    return ts.replace("T", " ")[:16]


def _build_recall_query(
    embedder: GraphEmbedder,
    prompt: str,
    window_rows: list[dict],
    w_prompt: float = 0.65,
) -> tuple[np.ndarray, str]:
    """Blend prompt + prior *human* turns in EMBEDDING space (README §4: a v1
    that concatenated prompt + the entity's own last responses lost, because
    the entity's own turns lead with scene/mood and out-scored the actual
    topic). The entity's own turns are excluded — they're already in context,
    not the topic Jeff is steering toward. Fulltext leg gets the prompt alone.
    """
    human_prev = [
        (row.get("content") or "")[:400]
        for row in window_rows
        if row.get("author") == _RECALL_HUMAN_AUTHOR
    ]
    embs = embedder.embed_batch([prompt[:400]] + human_prev)
    q = w_prompt * _unit_vec(embs[0])
    if human_prev:
        rest = (1.0 - w_prompt) / len(human_prev)
        for e in embs[1:]:
            q = q + rest * _unit_vec(e)
    return _unit_vec(q), prompt[:400]


# ─────────────────────────────────────────────
# Ambient [who] lane (issue #407)
#
# A separate lane OUTSIDE the three scored recall slots: when the incoming
# prompt names a known Person, surface the opening of that person's curated
# description (Entity.summary) so the entity doesn't guess from three stray
# edges. Deterministic and cheap: a cached name list + a word-boundary regex.
# No embeddings, no LLM. Pure helpers here; the Neo4j-touching method is
# CustomGraphLayer.who_for_ambient.
# ─────────────────────────────────────────────

# Entity types the lane covers. Add more here later (e.g. "Pet").
_WHO_ENTITY_TYPES: tuple[str, ...] = ("Person",)
_WHO_CAP = 2                 # people per turn
_WHO_MAX_CHARS = 280         # description opening, ~whole sentences
_WHO_COOLDOWN_CALLS = 15     # don't repeat a person within this many ambient calls
_WHO_MIN_NAME_LEN = 3
_WHO_BLANK_MIN_DEGREE = 20   # blank-description line only for nodes with at least this many edges
# ...and a curated importance at or above this. Uncurated (null) counts as below:
# live on 2026-12-14 the blank line fired on the ordinary words "Her" and "Test",
# both old low-importance leftovers filed as people.
_WHO_BLANK_MIN_IMPORTANCE = 0.5
_WHO_CACHE_TTL_S = 300.0     # name-list cache lifetime (a few minutes)
_WHO_FAIL_BACKOFF_S = 60.0   # after a failed refresh, don't retry for this long

_WHO_ENTITIES_QUERY = """
MATCH (e:Entity {group_id: $gid})
WHERE e.entity_type IN $types
RETURN e.uuid AS uuid, e.name AS name, e.entity_type AS entity_type,
       e.summary AS summary,
       toString(e.summary_updated_at) AS summary_updated_at,
       toString(e.curated_at) AS curated_at,
       e.importance AS importance,
       COUNT { (e)-[:RELATES_TO]-() } AS degree
"""

_CODE_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_CODE_SPAN_RE = re.compile(r"`[^`\n]*`")
_DECORATION_RE = re.compile(r"^(.*?)\s*\([^)]*\)\s*$")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])[\"')\]”’]*\s+")


def who_enabled() -> bool:
    """PPS_WHO_LINE env switch: on by default; "0"/"false"/"off"/"no" disables."""
    return os.environ.get("PPS_WHO_LINE", "1").strip().lower() not in (
        "0", "false", "off", "no", "",
    )


def strip_code(text: str) -> str:
    """Remove fenced code blocks and `backtick spans` before name matching."""
    text = _CODE_FENCE_RE.sub(" ", text or "")
    return _CODE_SPAN_RE.sub(" ", text)


def opening_sentences(text: str, limit: int = _WHO_MAX_CHARS) -> str:
    """Whole sentences from the start of `text` totalling at most ~`limit` chars.

    Never cuts mid-sentence unless the first sentence alone exceeds `limit`;
    then cuts at a word boundary and adds an ellipsis.
    """
    # Curated descriptions sometimes open with a markdown heading line
    # ("# What I Remember About X"); a heading is a title, not a sentence.
    lines = (text or "").splitlines()
    while lines and (not lines[0].strip() or lines[0].lstrip().startswith("#")):
        lines.pop(0)
    flat = " ".join(" ".join(lines).split())
    if not flat:
        return ""
    sentences = _SENTENCE_END_RE.split(flat)
    out = ""
    for s in sentences:
        cand = f"{out} {s}".strip() if out else s
        if len(cand) <= limit:
            out = cand
            continue
        break
    if out:
        return out
    first = sentences[0]
    cut = first[:limit].rsplit(" ", 1)[0].rstrip(",;:- ")
    return (cut or first[:limit]) + "…"


def _alias_resolve(name: str) -> str:
    """Canonical lowercase name for an alias (or the name itself)."""
    low = (name or "").strip().lower()
    return KNOWN_ALIASES.get(low, low).lower()


# Names that are also ordinary English words. A capitalised match of one of
# these at the very start of a sentence ("Night falls.", "Will you...") is
# ambiguous, so it only counts when the name also appears capitalised
# mid-sentence somewhere in the same prompt.
# Each deployment adds its own (short names, nicknames that are words) with env
# PPS_WHO_EXACT_CASE_NAMES, comma-separated; read once at import.
_WHO_COMMON_WORD_NAMES: frozenset[str] = frozenset({
    "night", "dash", "will", "may", "grace", "hope", "bill", "mark",
    "rose", "joy", "art", "test",
}) | frozenset(
    x.strip().lower()
    for x in os.environ.get("PPS_WHO_EXACT_CASE_NAMES", "").split(",")
    if x.strip()
)

# Channels allowed to carry [who]; env PPS_WHO_CHANNELS (comma-separated exact
# entries) overrides. Default-deny: a description can hold private family facts.
# Entries match EXACTLY. There is deliberately no prefix or suffix form: any
# Haven user can create a room with any name. Family rooms only; a direct room
# with anyone outside the household is not listed.
_WHO_DEFAULT_CHANNELS = (
    # "terminal:console" is the interactive terminal session ONLY: the hook adds
    # room="console" when start-entity.sh's TERMINAL_WAKE marker is in its
    # environment. A bare "terminal" is what ANY Claude Code session without
    # CC_INVOKER_CHANNEL reports (the old Discord daemon's included), so it is
    # deliberately not listed.
    "terminal:console,haven:silverglow,haven:dm-jeff-lyra,"
    "haven:dm-jeff-caia,haven:dm-lyra-caia"
)
_SENTENCE_LEAD_CHARS = " \t\"'\u201c\u2018*_("
_WHO_SCAN_CHARS = 4000       # only the first N chars of the prompt are scanned
_WHO_NAME_MAX = 60           # rendered name cap
_WHO_BLOCK_MAX = 700         # hard cap on the whole [who] block

# Never described by this automatic lane, whatever the prompt says (env
# PPS_WHO_EXCLUDE, comma-separated, case-insensitive; default none). For a
# person whose description should only ever come up when deliberately asked
# for. The names are deployment data, so they live in the env, not here.
_WHO_DEFAULT_EXCLUDE = ""


def who_exclusions() -> set[str]:
    """Lowercase names the lane never describes (PPS_WHO_EXCLUDE)."""
    raw = os.environ.get("PPS_WHO_EXCLUDE")
    if raw is None:
        raw = _WHO_DEFAULT_EXCLUDE
    return {x.strip().lower() for x in raw.split(",") if x.strip()}


def who_gate_key(channel: str | None, room: str | None = "") -> str:
    """Channel string the [who] gate checks: "<channel>:<room>" when a room is
    named (Haven: "haven:silverglow"), otherwise the bare channel."""
    ch = (channel or "").strip()
    rm = (room or "").strip()
    return f"{ch}:{rm}" if ch and rm else ch


def who_channel_allowed(channel: str | None) -> bool:
    """True when `channel` matches the PPS_WHO_CHANNELS allowlist.

    Exact match only: no prefix form and no `:suffix` form, so
    "haven:silverglow:x" and a bare "terminal" are both denied under the
    defaults. Empty or unknown channel is denied.

    This gate is advisory, not authentication: `channel` and `room` are strings
    the caller supplies. It keeps honest callers (hook, Haven bot, SL, voice)
    in their lanes; it does not stop someone who can already reach this server,
    who could call texture_search for the same text anyway.
    """
    ch = (channel or "").strip().lower()
    if not ch:
        return False
    raw = os.environ.get("PPS_WHO_CHANNELS")
    if raw is None:
        raw = _WHO_DEFAULT_CHANNELS
    for p in (x.strip().lower() for x in raw.split(",")):
        if p and ch == p:
            return True
    return False


def _norm_ws(text: str) -> str:
    return " ".join((text or "").split())


def build_who_index(people: list[dict]) -> dict[str, dict]:
    """Map lowercase, whitespace-normalised NAME -> best Person row.

    Names only: KNOWN_ALIASES is a global table of role words (wife, sister,
    mom...) and is deliberately NOT used to match mentions (it is still used
    on the exclusion side). When several nodes answer to the same name (exact
    name plus decorated variants "X (something)", reachable by their
    undecorated base), the one WITH description text wins; among those the
    exact-name node, then the longest text. If none has text the exact-name
    node stands in, so the blank line is only used when every candidate is
    blank. Malformed rows (non-string name/summary) are skipped one by one.
    """
    def rank(row: dict) -> tuple:
        text = (row.get("summary") or "").strip()
        return (0 if text else 1, 0 if row["_exact"] else 1, -len(text))

    best: dict[str, dict] = {}
    for row in people:
        try:
            name = _norm_ws(row.get("name"))
            summ = row.get("summary")
            if not isinstance(row.get("name"), str) or (summ is not None and not isinstance(summ, str)):
                continue
            if len(name) < _WHO_MIN_NAME_LEN:
                continue
            # Pronouns and placeholders the extractor once filed as people
            # (#339 stops new ones; old graphs still hold some). Never a person.
            if name.lower() in _JUNK_EXACT_NAMES:
                continue
            m = _DECORATION_RE.match(name)
            keys = [(name.lower(), True)]
            if m and len(m.group(1)) >= _WHO_MIN_NAME_LEN:
                keys.append((m.group(1).lower(), False))
            for key, exact in keys:
                cand = dict(row, _exact=exact)
                cur = best.get(key)
                if cur is None or rank(cand) < rank(cur):
                    best[key] = cand
        except Exception:
            continue
    return best


def _display_for_key(key: str, row: dict) -> str:
    """The stored spelling (whitespace-normalised) a key stands for."""
    name = _norm_ws(row.get("name"))
    if name.lower() == key:
        return name
    m = _DECORATION_RE.match(name)
    return m.group(1) if m and m.group(1).lower() == key else name


def compile_who_pattern(index: dict[str, dict]):
    """One compiled regex for every name in `index` (None when empty).

    Ordinary names match case-insensitively as whole words. Names in
    _WHO_COMMON_WORD_NAMES match only in their exact stored case, so "WILL"
    and "night" never match Will / Night.
    """
    if not index:
        return None
    alts = []
    for k in sorted(index, key=len, reverse=True):  # longest first: "jeff hayes" before "jeff"
        if k in _WHO_COMMON_WORD_NAMES:
            alts.append(re.escape(_display_for_key(k, index[k])).replace(r"\ ", r"\s+"))
        else:
            alts.append("(?i:" + re.escape(k).replace(r"\ ", r"\s+") + ")")
    return re.compile(r"(?<!\w)(?:" + "|".join(alts) + r")(?!\w)")


def _at_sentence_start(text: str, pos: int) -> bool:
    """True when `pos` begins a sentence: start of text, or after . ! ? or a
    newline, ignoring leading whitespace, quotes, asterisks."""
    i = pos
    while i > 0 and text[i - 1] in _SENTENCE_LEAD_CHARS:
        i -= 1
    return i == 0 or text[i - 1] in ".!?\n"


def find_who_mentions(
    prompt: str,
    index: dict[str, dict],
    exclude_names: set[str] | list[str] | tuple[str, ...] = (),
    cap: int = _WHO_CAP,
    pattern=None,
) -> list[dict]:
    """People named in `prompt`, in order of first mention, at most `cap`.

    Whole-word and case-insensitive ("sam" matches Sam), except names in
    _WHO_COMMON_WORD_NAMES (exact stored case, and not counted when every
    occurrence is at the start of a sentence). Only the first _WHO_SCAN_CHARS
    of the code-stripped prompt are scanned. `exclude_names` are compared
    after alias resolution, so an excluded "Jeff" also excludes a node named
    "Jeff Hayes". `pattern` is the precompiled regex for `index`.
    """
    if not prompt or not index:
        return []
    if pattern is None:
        pattern = compile_who_pattern(index)
    if pattern is None:
        return []
    text = strip_code(prompt)[:_WHO_SCAN_CHARS]
    excluded = {_alias_resolve(n) for n in exclude_names if n}
    hits: dict[str, dict] = {}
    for m in pattern.finditer(text):
        row = index.get(_norm_ws(m.group(0)).lower())
        if row is None:
            continue
        uid = row.get("uuid") or row.get("name")
        h = hits.setdefault(uid, {"row": row, "first": m.start(), "mid": False})
        if not _at_sentence_start(text, m.start()):
            h["mid"] = True
    found: list[dict] = []
    for h in sorted(hits.values(), key=lambda h: h["first"]):
        row = h["row"]
        name = _norm_ws(row.get("name")).lower()
        base = (_DECORATION_RE.match(name) or [None, name])[1].lower()
        if name in excluded or base in excluded or _alias_resolve(name) in excluded:
            continue
        if base in _WHO_COMMON_WORD_NAMES and not h["mid"]:
            continue
        found.append(row)
        if len(found) >= cap:
            break
    return found


def _who_date(row: dict) -> str:
    """YYYY-MM-DD of the last description write, only from description-specific
    properties (summary_updated_at, curated_at). The generic `updated_at` is
    deliberately NOT used: it moves on every re-mention, not on edits."""
    for key in ("summary_updated_at", "curated_at"):
        v = (row.get(key) or "").strip()
        if v and v.lower() != "null" and re.match(r"\d{4}-\d{2}-\d{2}", v):
            return v[:10]
    return ""


def render_who_line(row: dict) -> str:
    """One `[who]` line for a Person row. A blank description gets a pointer
    only when the node's `degree` >= _WHO_BLANK_MIN_DEGREE and its `importance`
    >= _WHO_BLANK_MIN_IMPORTANCE; otherwise "" (no line)."""
    name = _norm_ws(row.get("name"))
    if len(name) > _WHO_NAME_MAX:
        name = name[: _WHO_NAME_MAX - 1].rstrip() + "…"
    desc = opening_sentences(row.get("summary") or "")
    if not desc:
        try:
            degree = int(row.get("degree") or 0)
        except (TypeError, ValueError):
            degree = 0
        try:
            importance = float(row.get("importance"))
        except (TypeError, ValueError):
            importance = 0.0
        if degree < _WHO_BLANK_MIN_DEGREE or importance < _WHO_BLANK_MIN_IMPORTANCE:
            return ""  # blank and barely connected or never judged to matter: say nothing
        hint = name.replace('"', "")
        return (
            f'· {name}: known person, no description on file. '
            f'Search before you guess: texture_search("{hint}")'
        )
    date = _who_date(row)
    suffix = f" (written {date}, may be stale)" if date else " (undated)"
    return f"· {name}: {desc}{suffix}"


def render_who_block(lines: list[str]) -> str:
    """The `**[who]**` block; empty string when there is nothing to say."""
    if not lines:
        return ""
    return "\n".join(["**[who]**", *lines])


# ─────────────────────────────────────────────
# Main class
# ─────────────────────────────────────────────


def edge_metadata(edge_type, created_at, mention_count=None, now=None) -> dict:
    """Metadata for one fact in a search result: its type, and when the message it came from was said.

    A fact is a summary a model wrote from a conversation. Without a date a reader
    takes it as current, so the time (UTC) and age travel with it.
    """
    meta = {"type": "edge", "edge_type": edge_type}
    then = parse_utc(created_at)
    if then:
        meta["when"] = when_text(then)
        meta["age"] = age_text(then, now)
    if isinstance(mention_count, int) and mention_count > 1:
        meta["mentions"] = mention_count
    return meta


def _refusal_log_path(entity_name: str | None) -> str | None:
    """$PPS_GRAPH_REFUSAL_LOG, else <entity folder>/data/graph_refusals.jsonl
    (from $ENTITY_PATH, or entities/<name>/ beside this package). None when no
    entity folder can be found; the refusal is then in the process log only."""
    explicit = os.environ.get("PPS_GRAPH_REFUSAL_LOG")
    if explicit:
        return explicit
    candidates = []
    if os.environ.get("ENTITY_PATH"):
        candidates.append(os.environ["ENTITY_PATH"])
    name = (entity_name or os.environ.get("ENTITY_NAME") or "").strip().lower()
    if name and re.fullmatch(r"[a-z0-9_-]+", name):
        repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        candidates.append(os.path.join(repo, "entities", name))
    for folder in candidates:
        data = os.path.join(folder, "data")
        if os.path.isdir(data):
            return os.path.join(data, "graph_refusals.jsonl")
    return None


def _log_refusals(refusals, src_msg_id, entity_name, channel, path=None) -> None:
    """Append one JSON line per refused edge. Never raises: a logging fault
    must not fail ingestion, and the refusal itself already happened.

    `path` is the caller's own log file (the host ingest scripts pass the one
    beside the entity's conversations.db; they set neither $ENTITY_PATH nor an
    entity name, so nothing could be derived there). Without it the path is
    derived by _refusal_log_path()."""
    if not refusals:
        return
    try:
        path = path or _refusal_log_path(entity_name)
        if path is None:
            logger.warning(
                "CustomGraphLayer: %d refused edge(s) on row %s, no refusal log path",
                len(refusals), src_msg_id,
            )
            return
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(path, "a", encoding="utf-8") as fh:
            for r in refusals:
                fh.write(json.dumps(
                    {"logged_at": now, "source_msg_id": src_msg_id, "channel": channel, **r},
                    ensure_ascii=False,
                ) + "\n")
    except Exception as exc:
        logger.warning("CustomGraphLayer: refusal log write failed: %s: %s", type(exc).__name__, exc)


def _log_merge(resolved, raw_name, src_msg_id, entity_name, channel, refusal_path=None) -> None:
    """Append one JSON line for a node merged on embedding similarity (#441):
    the name as extracted, the node it went to, the score and the row id.
    Written to graph_merges.jsonl beside the refusal log. Never raises."""
    logger.info(
        "CustomGraphLayer.store: row %s: embedding merge '%s' -> '%s' (%s, %.3f)",
        src_msg_id, raw_name, resolved.canonical_name, resolved.entity_type, resolved.confidence,
    )
    try:
        base = refusal_path or _refusal_log_path(entity_name)
        if base is None:
            return
        path = os.path.join(os.path.dirname(base), "graph_merges.jsonl")
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "logged_at": now, "source_msg_id": src_msg_id, "channel": channel,
                "extracted": raw_name, "merged_into": resolved.canonical_name,
                "entity_type": resolved.entity_type, "similarity": round(float(resolved.confidence), 4),
            }, ensure_ascii=False) + "\n")
    except Exception as exc:
        logger.warning("CustomGraphLayer: merge log write failed: %s: %s", type(exc).__name__, exc)


class CustomGraphLayer(PatternLayer):
    """
    Custom knowledge graph layer replacing Graphiti.

    Implements the PatternLayer interface (search / store / health) backed
    by Neo4j, with local embeddings and an LLM extraction pipeline.

    Sub-components are lazy-initialised on first use so that importing this
    module does not incur the sentence-transformers startup cost (~13 s).
    """

    def __init__(
        self,
        neo4j_uri: str | None = None,
        neo4j_user: str | None = None,
        neo4j_password: str | None = None,
        group_id: str | None = None,
        refusal_log_path: str | None = None,
    ) -> None:
        self._refusal_log_path = str(refusal_log_path) if refusal_log_path else None
        self._uri = neo4j_uri or os.environ.get("NEO4J_URI", _DEFAULT_NEO4J_URI)
        self._user = neo4j_user or os.environ.get("NEO4J_USER", _DEFAULT_NEO4J_USER)
        self._password = neo4j_password or os.environ.get("NEO4J_PASSWORD", "")
        self._group_id = (
            group_id
            or os.environ.get("GRAPHITI_GROUP_ID")
            or _default_group_id()
        )

        # Lazy-initialised components — None until first use
        self._driver = None
        self._extractor: EntityExtractor | None = None
        self._embedder: GraphEmbedder | None = None
        self._resolver: EntityResolver | None = None

        self._indexes_ensured = False

    # ─────────────────────────────────────────
    # PatternLayer interface
    # ─────────────────────────────────────────

    @property
    def layer_type(self) -> LayerType:
        return LayerType.RICH_TEXTURE

    async def store(self, content: str, metadata: Optional[dict] = None) -> bool:
        """
        Ingest a text passage into the knowledge graph.

        Pipeline:
            1. Extract entities + relationships from text via LLM
            2. Resolve each entity to its canonical name (dedup/merge)
            3. Embed entities and edges with local sentence-transformers
            4. Write nodes and edges to Neo4j via MERGE

        Args:
            content:  Raw text (a conversation turn, message body, etc.)
            metadata: Optional context with keys:
                        channel   — source channel (terminal, discord, reflection)
                        speaker   — who said the text (auto-detected if absent)
                        timestamp — ISO timestamp string
                        message_id — conversation row id this text came from;
                                     recorded on nodes/edges for provenance
                        entity_name — override for primary entity resolution hint

        Returns:
            True if at least some graph data was written, False on failure.
        """
        # `is None`, not `or {}`: an empty dict the caller passed must stay the
        # same object so the caller can read guard_flag back out of it.
        if metadata is None:
            metadata = {}
        # Cleared up front so no early return leaves a stale flag behind.
        metadata["guard_flag"] = None
        metadata["masked_blocks"] = 0
        channel = metadata.get("channel", "terminal")
        speaker = metadata.get("speaker")
        entity_name = metadata.get("entity_name")
        src_msg_id = _coerce_msg_id(metadata.get("message_id"))
        # Convert timestamp to ISO format for Neo4j (expects 'T' separator)
        raw_ts = metadata.get("timestamp")
        msg_timestamp = raw_ts.replace(" ", "T") if raw_ts and " " in raw_ts else raw_ts

        try:
            driver = self._get_driver()
            await self._ensure_indexes()
        except Exception as exc:
            logger.error("CustomGraphLayer.store: Neo4j connection failed: %s", exc)
            return False

        # 1. Extract entities and relationships
        try:
            extractor = self._get_extractor()
            result = await extractor.extract(
                text=content,
                channel=channel,
                speaker=speaker,
                entity_name=entity_name,
            )
        except Exception as exc:
            logger.error("CustomGraphLayer.store: extraction failed: %s: %s", type(exc).__name__, exc)
            return False

        # Marriage edges the spouse guard refused (#424). Logged with the row
        # id before any early return: the log is the review queue.
        _log_refusals(
            getattr(result, "refusals", None), src_msg_id, entity_name, channel,
            path=getattr(self, "_refusal_log_path", None),
        )

        # Quoted blocks the extractor was not shown (#424). Recorded per row so
        # that what the mask removed can be counted and not estimated.
        masked_blocks = getattr(result, "masked_blocks", 0) or 0
        metadata["masked_blocks"] = masked_blocks
        if masked_blocks:
            logger.info(
                "CustomGraphLayer.store: row %s: %d quoted block(s) masked before extraction",
                src_msg_id,
                masked_blocks,
            )

        if not result.entities and not result.relationships:
            logger.debug("CustomGraphLayer.store: nothing extracted from text")
            return True  # Not an error — some text genuinely has no graph-worthy content

        # 1a. Author-absent guard (#424): a REVIEW flag only. Judges the
        # extractor's raw proposals, so it runs before the haven filter. It
        # never changes what is written, and an exception never fails ingestion.
        try:
            metadata["guard_flag"] = await author_guard.check_extraction(
                result, speaker, self._get_resolver(), content
            )
        except Exception as exc:
            metadata["guard_flag"] = None
            logger.warning("CustomGraphLayer.store: author guard failed: %s: %s", type(exc).__name__, exc)

        # 1b. Filter edges for entity context in shared Haven channels
        if "haven" in channel.lower() and entity_name:
            result = self._filter_for_entity_context(
                result=result,
                entity_name=entity_name,
                speaker=speaker,
            )

        # 2. Resolve entities + 3. Embed + 4. Write nodes
        embedder = self._get_embedder()
        resolver = self._get_resolver()

        # Track which canonical names were successfully written
        written_names: set[str] = set()

        # Extracted name -> canonical name of the node just written, so the edge
        # loop attaches to that same node (#440).
        resolved_names: dict[str, str] = {}

        for entity in result.entities:
            try:
                resolved = await resolver.resolve(
                    name=entity.name,
                    entity_type=entity.entity_type,
                    attributes=entity.attributes,
                )
                if resolved.match_signal == "embedding":
                    _log_merge(
                        resolved, entity.name, src_msg_id, entity_name, channel,
                        refusal_path=getattr(self, "_refusal_log_path", None),
                    )
                embedding = embedder.embed_entity(resolved.canonical_name, summary="")
                node_uuid = resolved.existing_uuid or str(uuid.uuid4())

                driver.execute_query(
                    _MERGE_ENTITY,
                    name=resolved.canonical_name,
                    gid=self._group_id,
                    uuid=node_uuid,
                    entity_type=resolved.entity_type,
                    summary="",
                    embedding=embedding,
                    msg_ts=msg_timestamp,
                    src_msg_id=src_msg_id,
                )
                written_names.add(resolved.canonical_name)
                resolved_names.setdefault(
                    entity.name.strip().lower(), resolved.canonical_name
                )
                logger.debug(
                    "Stored entity: '%s' (%s) [%s]",
                    resolved.canonical_name,
                    resolved.entity_type,
                    resolved.match_signal,
                )
            except Exception as exc:
                logger.warning(
                    "CustomGraphLayer.store: failed to write entity '%s': %s",
                    entity.name,
                    exc,
                )

        # 4. Write edges (only when both endpoints exist in the graph)
        skipped_edges = 0
        for rel in result.relationships:
            try:
                # Use the name the node loop settled on. Resolving again as a
                # "Person" can land on a different name for a Place, Concept or
                # TechnicalArtifact (#440). Only a name with no node in this
                # batch is resolved here.
                src_name = resolved_names.get(rel.source_name.strip().lower())
                if src_name is None:
                    src_name = (await resolver.resolve(
                        name=rel.source_name, entity_type="Person"
                    )).canonical_name
                tgt_name = resolved_names.get(rel.target_name.strip().lower())
                if tgt_name is None:
                    tgt_name = (await resolver.resolve(
                        name=rel.target_name, entity_type="Person"
                    )).canonical_name

                embedding = embedder.embed_edge(rel.fact_text)
                fhash = _fact_hash(rel.fact_text)

                records, _, _ = driver.execute_query(
                    _MERGE_EDGE,
                    source_name=src_name,
                    target_name=tgt_name,
                    fact_hash=fhash,
                    gid=self._group_id,
                    uuid=str(uuid.uuid4()),
                    edge_type=rel.edge_type,
                    fact_text=rel.fact_text,
                    embedding=embedding,
                    msg_ts=msg_timestamp,
                    src_msg_id=src_msg_id,
                )
                if not records:
                    # A MATCH that finds no node raises nothing: it returns no
                    # rows and writes no edge.
                    skipped_edges += 1
                    logger.debug(
                        "CustomGraphLayer.store: no node for edge '%s'->'%s'",
                        src_name,
                        tgt_name,
                    )
                    continue
                logger.debug(
                    "Stored edge: '%s' -[%s]-> '%s'",
                    src_name,
                    rel.edge_type,
                    tgt_name,
                )
            except Exception as exc:
                skipped_edges += 1
                logger.warning(
                    "CustomGraphLayer.store: failed to write edge '%s'->'%s': %s",
                    rel.source_name,
                    rel.target_name,
                    exc,
                )

        if skipped_edges:
            # Warning, not info: the host ingest timer logs at WARNING, and a
            # lost edge is the thing this line exists to show.
            logger.warning(
                "CustomGraphLayer.store: row %s: %d of %d edge(s) not written",
                src_msg_id,
                skipped_edges,
                len(result.relationships),
            )

        return bool(written_names)

    async def search(self, query: str, limit: int = 10) -> list[SearchResult]:
        """
        Hybrid search over entities and edges.

        Runs four queries in parallel (fulltext + vector for both nodes and edges),
        then combines results using reciprocal rank fusion.

        Args:
            query: Search string (keywords or natural language).
            limit: Maximum total results to return.

        Returns:
            List of SearchResult sorted by combined relevance, highest first.
        """
        try:
            driver = self._get_driver()
            await self._ensure_indexes()
        except Exception as exc:
            logger.error("CustomGraphLayer.search: Neo4j unavailable: %s", exc)
            return []

        embedder = self._get_embedder()
        try:
            # embed_text is CPU-bound (sentence-transformers); run in thread
            # so we don't block the event loop during inference.
            query_embedding = await asyncio.to_thread(embedder.embed_text, query)
        except Exception as exc:
            logger.warning("CustomGraphLayer.search: embedding failed: %s", exc)
            query_embedding = None

        k = max(limit, 10)  # Fetch more candidates before fusion narrows them down

        # Run all four Neo4j queries via asyncio.to_thread() — the synchronous
        # driver.execute_query() blocks the calling thread, which would stall
        # the uvicorn event loop if called directly in an async function.
        # We run them as concurrent tasks so the four roundtrips overlap.

        async def _run_query(cypher, **params) -> list[dict]:
            def _execute():
                records, _, _ = driver.execute_query(cypher, **params)
                return [dict(r) for r in records]
            return await asyncio.to_thread(_execute)

        # Sanitize the fulltext query — Lucene specials ('?', '"', etc.) in the
        # raw prompt used to throw here, and the exception was swallowed by
        # the try/except below, silently losing the fulltext leg (README §2/§4,
        # work/ambient-recall-v3). The vector leg still uses the raw text.
        ft_query = lucene_safe(query)

        # --- Entity fulltext ---
        entity_ft: list[dict] = []
        try:
            entity_ft = await _run_query(
                _FULLTEXT_ENTITIES, query=ft_query, gid=self._group_id, k=k
            )
        except Exception as exc:
            logger.debug("entity fulltext search failed: %s", exc)

        # --- Entity vector ---
        entity_vec: list[dict] = []
        if query_embedding:
            try:
                entity_vec = await _run_query(
                    _VECTOR_ENTITIES,
                    embedding=query_embedding, gid=self._group_id, k=k,
                )
            except Exception as exc:
                logger.debug("entity vector search failed: %s", exc)

        # --- Edge fulltext ---
        edge_ft: list[dict] = []
        try:
            edge_ft = await _run_query(
                _FULLTEXT_EDGES, query=ft_query, gid=self._group_id, k=k
            )
        except Exception as exc:
            logger.debug("edge fulltext search failed: %s", exc)

        # --- Edge vector ---
        edge_vec: list[dict] = []
        if query_embedding:
            try:
                edge_vec = await _run_query(
                    _VECTOR_EDGES,
                    embedding=query_embedding, gid=self._group_id, k=k,
                )
            except Exception as exc:
                logger.debug("edge vector search failed: %s", exc)

        # Merge entity results via RRF
        merged_entities = _merge_rrf(entity_ft, entity_vec, id_key="uuid")
        # Merge edge results via RRF
        merged_edges = _merge_rrf(edge_ft, edge_vec, id_key="uuid")

        # Build SearchResult objects
        results: list[SearchResult] = []

        for i, row in enumerate(merged_entities):
            name = row.get("name", "")
            summary = row.get("summary") or ""
            entity_type = row.get("entity_type", "")
            content = f"{name} ({entity_type}): {summary}" if summary else f"{name} ({entity_type})"
            # Normalise score: first result gets 1.0, later ones scale down
            score = 1.0 / (1 + i)
            results.append(SearchResult(
                content=content,
                source=f"neo4j:entity:{row.get('uuid', '')}",
                layer=LayerType.RICH_TEXTURE,
                relevance_score=score,
                metadata={"type": "entity", "entity_type": entity_type, "name": name},
            ))

        for i, row in enumerate(merged_edges):
            fact = row.get("fact", "")
            edge_type = row.get("edge_type", "")
            content = f"[{edge_type}] {fact}" if edge_type else fact
            score = 0.9 / (1 + i)  # Edges ranked slightly below entities by default
            results.append(SearchResult(
                content=content,
                source=f"neo4j:edge:{row.get('uuid', '')}",
                layer=LayerType.RICH_TEXTURE,
                relevance_score=score,
                metadata=edge_metadata(edge_type, row.get("created_at"), row.get("mention_count")),
            ))

        # Sort all results together by relevance and trim to requested limit
        results.sort(key=lambda r: r.relevance_score, reverse=True)
        return results[:limit]

    async def recall_for_ambient(
        self,
        prompt: str,
        window_rows: list[dict],
        shown: dict,
        turn_idx: int,
        *,
        floor: float = 0.40,
        cap: int = 3,
        echo: float = 0.90,
        div: float = 0.80,
        thresh: float = 0.30,
    ) -> list[dict]:
        """
        Ambient graph-recall v2 (work/ambient-recall-v3/README.md §5).

        Replaces the old "N facts matched" manifest count line with the
        actual facts. Query is a blended embedding (prompt at `w_prompt`=0.65,
        prior *human* turns from `window_rows` sharing the rest — see
        `_build_recall_query`), boosted by a sanitized fulltext leg. Only
        edges are considered (facts, not bare entity names). Two precise
        "already-held" filters replace the wrong "distance from live topic"
        idea a first draft (V1) tried and got backwards (README §4):

          - drop edges whose created_at falls inside the live window's time
            span — facts about turns still visible in `window_rows`;
          - drop edges that near-verbatim echo (cos > `echo`) any window turn.

        Relevance is gated as an ABSOLUTE cosine (`floor`) rather than rank
        position, so a weak top hit on a bad query can't claim relevance=1.0;
        silence (empty list) is a valid, correct answer. Final score =
        cos * specificity * global_novelty * cooldown * recency; picks are
        greedy-diverse (skip a candidate too similar to an already-picked
        one) and stop once score drops below `thresh`.

        `shown` is the caller's {edge_uuid: turn_idx last surfaced} map — kept
        by the caller (module-level, per group_id) so cooldown persists
        across ambient_recall calls. `turn_idx` is the caller's monotonic
        tick counter for that same map.

        Never raises: any Neo4j or embedding failure is logged and returns [].
        """
        if not prompt or not prompt.strip():
            return []

        try:
            driver = self._get_driver()
            await self._ensure_indexes()
        except Exception as exc:
            logger.warning("recall_for_ambient: Neo4j unavailable: %s", exc)
            return []

        embedder = self._get_embedder()
        window_rows = window_rows or []
        try:
            q_emb, ft_text = await asyncio.to_thread(
                _build_recall_query, embedder, prompt, window_rows
            )
            ctx_texts = [prompt] + [(row.get("content") or "")[:600] for row in window_rows]
            ctx_raw = await asyncio.to_thread(embedder.embed_batch, ctx_texts)
            ctx_embs = [_unit_vec(v) for v in ctx_raw]
        except Exception as exc:
            logger.warning("recall_for_ambient: embedding failed: %s", exc)
            return []

        k = 24

        async def _run(cypher, **params) -> list[dict]:
            def _exec():
                recs, _, _ = driver.execute_query(cypher, **params)
                return [dict(r) for r in recs]
            return await asyncio.to_thread(_exec)

        try:
            ft_rows = await _run(
                _RECALL_FULLTEXT_EDGES, query=lucene_safe(ft_text), gid=self._group_id, k=k
            )
        except Exception as exc:
            logger.debug("recall_for_ambient: fulltext leg failed: %s", exc)
            ft_rows = []

        try:
            vec_rows = await _run(
                _RECALL_VECTOR_EDGES, embedding=q_emb.tolist(), gid=self._group_id, k=k
            )
        except Exception as exc:
            logger.warning("recall_for_ambient: vector leg failed: %s", exc)
            vec_rows = []

        if not ft_rows and not vec_rows:
            return []

        ft_ids = {r["uuid"] for r in ft_rows}
        cands: dict[str, dict] = {r["uuid"]: r for r in vec_rows}
        for r in ft_rows:
            cands.setdefault(r["uuid"], r)

        # "In the live window's time span" — the earliest timestamp among the
        # recent turns the composer already has (window_rows), not the whole
        # session (README §5 tuning note: production uses a sliding window,
        # not session-since-start like the replay prototype did).
        window_start = None
        for row in window_rows:
            ts = _normalize_ts(row.get("timestamp") or row.get("created_at") or "")
            if ts and (window_start is None or ts < window_start):
                window_start = ts

        now = datetime.now(timezone.utc)
        scored: list[dict] = []
        for e in cands.values():
            try:
                if not e.get("emb"):
                    continue
                emb = _unit_vec(e["emb"])
                created_norm = _normalize_ts(e.get("created_at") or "")
                if window_start and created_norm and created_norm >= window_start:
                    continue  # a fact about a turn I can still see
                rel = _cosine(q_emb, emb) + (0.05 if e["uuid"] in ft_ids else 0.0)
                if rel < floor:
                    continue
                echo_max = max((_cosine(emb, c) for c in ctx_embs), default=0.0)
                if echo_max > echo:
                    continue  # near-verbatim echo of a window turn
                sp = specificity(e.get("fact") or "")
                gn = global_novelty(int(e.get("mc") or 1))
                cd = temporal_cooldown(e["uuid"], turn_idx, shown)
                rc = recency(e.get("created_at") or "", now)
                scored.append({
                    "uuid": e["uuid"],
                    "fact": e.get("fact") or "",
                    "edge_type": e.get("edge_type") or "",
                    "created_at": (e.get("created_at") or "")[:10],
                    "emb": emb,
                    "score": rel * sp * gn * cd * rc,
                })
            except Exception as exc:
                logger.debug("recall_for_ambient: skipped malformed candidate: %s", exc)

        scored.sort(key=lambda s: s["score"], reverse=True)

        picked: list[dict] = []
        for s in scored:
            if len(picked) >= cap:
                break
            if s["score"] < thresh:
                break  # lets cooldown actually silence a recent repeat
            if any(_cosine(s["emb"], p["emb"]) > div for p in picked):
                continue  # greedy diversity — skip near-dupe of an already-picked fact
            picked.append(s)

        for s in picked:
            shown[s["uuid"]] = turn_idx
        for s in picked:
            s.pop("emb", None)

        return picked

    async def _who_people(self) -> None:
        """Refresh the cached Person rows / index / compiled regex if stale.

        One Cypher query per TTL, run off the event loop thread. On failure the
        cache timestamp advances so the retry backs off (_WHO_FAIL_BACKOFF_S);
        stale data is served if we have any, otherwise the lane is empty.
        Never raises.
        """
        now = time.monotonic()
        if getattr(self, "_who_cache_until", 0.0) > now:
            return
        try:
            driver = self._get_driver()

            def _exec():
                recs, _, _ = driver.execute_query(
                    _WHO_ENTITIES_QUERY, gid=self._group_id, types=list(_WHO_ENTITY_TYPES)
                )
                return [dict(r) for r in recs]

            rows = await asyncio.to_thread(_exec)
            index = build_who_index(rows)
            self._who_rows, self._who_index = rows, index
            self._who_pattern = compile_who_pattern(index)
            self._who_cache_until = now + _WHO_CACHE_TTL_S
        except Exception as exc:
            logger.warning("who lane: Person query failed (backing off %ds): %s",
                           int(_WHO_FAIL_BACKOFF_S), exc)
            self._who_cache_until = now + _WHO_FAIL_BACKOFF_S
            if not hasattr(self, "_who_index"):
                self._who_rows, self._who_index, self._who_pattern = [], {}, None

    async def who_for_ambient(
        self,
        prompt: str,
        shown: dict,
        turn_idx: int,
        *,
        exclude_names: list[str] | tuple[str, ...] = (),
        channel: str = "",
        suppress: bool = False,
    ) -> str:
        """Ambient `[who]` lane (issue #407): the `**[who]**` block for people
        named in `prompt`, or "" when there is nothing to say.

        Default-deny gates, checked before any Neo4j work: `channel` must
        match the PPS_WHO_CHANNELS allowlist (see `who_channel_allowed`), and
        `suppress` (the caller's "a never-met speaker is present this turn")
        must be False.

        Third parties only: `exclude_names` (the store's owner, current
        speakers) plus the human author are never described. Cooldown reuses
        the caller's `shown` map under the key `who:<entity uuid>`; a person
        shown within the last `_WHO_COOLDOWN_CALLS` calls is skipped. Entries
        are recorded only for lines actually emitted.

        No embedding or LLM calls. Never raises: Neo4j trouble logs a
        warning and yields "".
        """
        try:
            if not who_enabled() or suppress or not who_channel_allowed(channel):
                return ""
            if not prompt or not prompt.strip():
                return ""
            _gate = (channel or "").strip().lower()
            await self._who_people()
            index = getattr(self, "_who_index", {})
            excl = {self._group_id, _RECALL_HUMAN_AUTHOR, *exclude_names, *who_exclusions()}
            # Take every mention (not just the first cap) so a cooled-down
            # person doesn't consume a slot a fresh one could use.
            mentions = find_who_mentions(
                prompt, index, excl, cap=10, pattern=getattr(self, "_who_pattern", None)
            )
            lines: list[str] = []
            keys: list[str] = []
            for row in mentions:
                if len(lines) >= _WHO_CAP:
                    break
                key = f"who:{_gate}:{row.get('uuid') or row.get('name')}"
                last = shown.get(key)
                if last is not None and turn_idx - last < _WHO_COOLDOWN_CALLS:
                    continue
                line = render_who_line(row)
                if not line:
                    continue
                lines.append(line)
                keys.append(key)
            # Hard budget (~700 chars): drop trailing lines until it fits. The
            # first line alone is at most ~390 chars. Dropped people are not
            # marked as shown, so they get their turn later.
            while len(lines) > 1 and len(render_who_block(lines)) > _WHO_BLOCK_MAX:
                lines.pop()
                keys.pop()
            for key in keys:
                shown[key] = turn_idx
            return render_who_block(lines)
        except Exception as exc:
            logger.warning("who_for_ambient: failed (non-fatal): %s", exc)
            return ""

    async def health(self) -> LayerHealth:
        """
        Check Neo4j connectivity and return entity/edge counts.

        Returns:
            LayerHealth with available=True if Neo4j is reachable.
        """
        try:
            driver = self._get_driver()
        except Exception as exc:
            return LayerHealth(
                available=False,
                message=f"Neo4j connection failed: {exc}",
            )

        try:
            records, _, _ = driver.execute_query(
                _HEALTH_QUERY,
                gid=self._group_id,
            )
            entity_count = records[0]["entity_count"] if records else 0

            records, _, _ = driver.execute_query(
                _HEALTH_EDGE_QUERY,
                gid=self._group_id,
            )
            edge_count = records[0]["edge_count"] if records else 0

            return LayerHealth(
                available=True,
                message=f"Neo4j healthy: {entity_count} entities, {edge_count} edges (group={self._group_id})",
                details={
                    "entity_count": entity_count,
                    "edge_count": edge_count,
                    "group_id": self._group_id,
                    "neo4j_uri": self._uri,
                },
            )
        except Exception as exc:
            return LayerHealth(
                available=False,
                message=f"Neo4j query failed: {exc}",
                details={"neo4j_uri": self._uri},
            )

    # ─────────────────────────────────────────
    # Lazy initialisation helpers
    # ─────────────────────────────────────────

    def _get_driver(self):
        """Return the Neo4j driver, connecting on first call."""
        if self._driver is not None:
            return self._driver

        try:
            from neo4j import GraphDatabase
        except ImportError as exc:
            raise ImportError(
                "neo4j Python driver is required. Install with: pip install neo4j"
            ) from exc

        if not self._password:
            raise RuntimeError(
                "NEO4J_PASSWORD environment variable is required but not set."
            )

        self._driver = GraphDatabase.driver(
            self._uri,
            auth=(self._user, self._password),
        )
        logger.info("Connected to Neo4j at %s (group_id=%s)", self._uri, self._group_id)
        return self._driver

    def _get_extractor(self) -> EntityExtractor:
        if self._extractor is None:
            self._extractor = EntityExtractor()
        return self._extractor

    def _get_embedder(self) -> GraphEmbedder:
        if self._embedder is None:
            self._embedder = GraphEmbedder()
        return self._embedder

    def _get_resolver(self) -> EntityResolver:
        if self._resolver is None:
            self._resolver = EntityResolver(
                neo4j_driver=self._driver,
                embedder=self._get_embedder(),
                group_id=self._group_id,
            )
        return self._resolver

    # ─────────────────────────────────────────
    # Curation pressure (Issue #189)
    # ─────────────────────────────────────────

    def get_curation_pressure(self) -> "tuple[float, int, float] | None":
        """
        Compute curation pressure for the ambient manifest (Issue #189).

        Returns ``(pressure, uncurated_count, days_since_last_curated)`` or
        ``None`` if Neo4j is unavailable or the query fails.

        Composite metric: ``uncurated_count / 100.0 + days_since / 14.0``

        - **uncurated_count side**: actionable backlog — 100 entities ≈ pressure 1.0
        - **days_since side**: ambient drift — 14 days without a curation pass ≈ pressure 1.0

        ``uncurated_count`` counts only entities the ``/curate`` skill allows a
        pass to touch (#345), and skips what the kruft TTL removes on its own
        (#336):

        - TechnicalArtifacts younger than 4 days are excluded: the skill forbids
          curating them, so counting them made the gauge report work that
          cannot be done, and fresh tech kept it from ever reaching zero.
        - TechnicalArtifacts with ``mention_count <= 1`` are excluded: they are
          the TTL prune's job (summarize → tech RAG → delete), not a judgment
          call, and they were most of the count.

        The two terms are summed, not ``max()``-ed (#336). Under ``max()`` the
        count term dominated permanently, so the days-since term (the one that
        says "you've stopped tending this") could never surface, and a good
        pass barely moved the number. Summed, a fresh-but-large backlog and a
        small-but-neglected one both read as pressure.

        Pressure > 1.0 is a soft signal; > 2.0 is loud.
        ``days_since`` is 999.0 when the graph has never been curated.
        """
        try:
            driver = self._get_driver()
        except Exception:
            return None

        cypher = """
            MATCH (e:Entity {group_id: $gid})
            WITH e,
                 coalesce(e.entity_type, '') = 'TechnicalArtifact' AS tech,
                 (e.created_at IS NOT NULL
                  AND e.created_at >= datetime() - duration('P4D')) AS fresh,
                 coalesce(e.mention_count, 1) AS mentions
            RETURN
                count(CASE WHEN e.curated_at IS NULL
                            AND NOT (tech AND fresh)
                            AND NOT (tech AND mentions <= 1)
                           THEN 1 END) AS uncurated_count,
                max(e.curated_at) AS last_curated
        """
        try:
            records, _, _ = driver.execute_query(cypher, gid=self._group_id)
            if not records:
                return None
            row = records[0].data()
            uncurated_count = int(row.get("uncurated_count") or 0)
            last_curated = row.get("last_curated")
            if last_curated is not None:
                try:
                    from datetime import datetime as _dt, timezone as _tz
                    if hasattr(last_curated, "to_native"):
                        lc_dt = last_curated.to_native()
                    elif isinstance(last_curated, _dt):
                        lc_dt = last_curated
                    else:
                        lc_dt = _dt.now(_tz.utc)
                    if lc_dt.tzinfo is None:
                        lc_dt = lc_dt.replace(tzinfo=_tz.utc)
                    days_since = (_dt.now(_tz.utc) - lc_dt).total_seconds() / 86400.0
                except Exception:
                    days_since = 0.0
            else:
                days_since = 999.0  # Graph has never been curated
            pressure = uncurated_count / 100.0 + days_since / 14.0
            return (pressure, uncurated_count, days_since)
        except Exception as exc:
            logger.debug("get_curation_pressure query failed: %s", exc)
            return None

    # ─────────────────────────────────────────
    # Schema / index management
    # ─────────────────────────────────────────

    async def _ensure_indexes(self) -> None:
        """
        Create Neo4j full-text and vector indexes if they don't already exist.

        Called once on first use (guarded by self._indexes_ensured). Safe to
        call repeatedly — all statements use IF NOT EXISTS.
        """
        if self._indexes_ensured:
            return

        driver = self._get_driver()
        embedder = self._get_embedder()
        dims = embedder.dimensions

        index_statements = [
            # Full-text indexes
            "CREATE FULLTEXT INDEX entity_name_ft IF NOT EXISTS FOR (e:Entity) ON EACH [e.name, e.summary]",
            "CREATE FULLTEXT INDEX edge_fact_ft IF NOT EXISTS FOR ()-[r:RELATES_TO]-() ON EACH [r.fact]",
            # Vector indexes (Neo4j 5.11+)
            (
                f"CREATE VECTOR INDEX entity_embedding IF NOT EXISTS "
                f"FOR (e:Entity) ON (e.embedding) "
                f"OPTIONS {{indexConfig: {{`vector.dimensions`: {dims}, "
                f"`vector.similarity_function`: 'cosine'}}}}"
            ),
            (
                f"CREATE VECTOR INDEX edge_embedding IF NOT EXISTS "
                f"FOR ()-[r:RELATES_TO]-() ON (r.embedding) "
                f"OPTIONS {{indexConfig: {{`vector.dimensions`: {dims}, "
                f"`vector.similarity_function`: 'cosine'}}}}"
            ),
        ]

        for stmt in index_statements:
            try:
                driver.execute_query(stmt)
            except Exception as exc:
                # Index may already exist with a different definition — log and
                # continue. A mismatch in dimensions would only affect quality,
                # not correctness of writes.
                logger.debug("Index statement skipped (%s): %s", exc, stmt[:80])

        self._indexes_ensured = True
        logger.info(
            "Neo4j indexes verified (dims=%d, group_id=%s)", dims, self._group_id
        )

    # ─────────────────────────────────────────
    # Additional Layer 3 methods (compatibility with RichTextureLayerV2)
    # ─────────────────────────────────────────

    async def explore(self, entity_name: str, depth: int = 2) -> list[SearchResult]:
        """
        Explore the neighborhood of a named entity in the knowledge graph.

        Finds the entity by name (case-insensitive), then returns:
        1. The entity itself (with summary if available) as the first result
        2. Connected edges with source/target entity names for relational context
        3. Near-duplicate edges are collapsed (same source/target/type, different phrasing)

        Falls back to hybrid search if the entity is not found by name.

        Args:
            entity_name: Name of entity to explore from (e.g., "Jeff", "Hot Tub").
            depth: Controls result count — depth * 10 edges returned (default 20).

        Returns:
            List of SearchResult: entity summary first, then ranked neighborhood edges.
        """
        t_start = time.perf_counter()
        try:
            driver = self._get_driver()
            # Note: explore does NOT call _ensure_indexes() — it uses pure
            # Cypher name lookup, not vector search. Loading the embedding
            # model (13s) would block the single-threaded server unnecessarily.
        except Exception as exc:
            logger.error("CustomGraphLayer.explore: Neo4j unavailable: %s", exc)
            return []

        edge_limit = max(depth * 10, 20)
        results: list[SearchResult] = []

        # 1. Find the entity by name (case-insensitive).
        #    Run synchronous driver call in a thread so we don't block the uvicorn
        #    event loop (sync Neo4j execute_query() holds the calling thread).
        entity_row = None
        try:
            t0 = time.perf_counter()

            def _find_entity() -> list:
                records, _, _ = driver.execute_query(
                    _EXPLORE_FIND_ENTITY,
                    name=entity_name,
                    gid=self._group_id,
                )
                return [dict(r) for r in records]

            records_list = await asyncio.to_thread(_find_entity)
            t1 = time.perf_counter()
            logger.debug(
                "explore: entity lookup for '%s' took %.3fs, got %d rows",
                entity_name, t1 - t0, len(records_list),
            )
            if records_list:
                entity_row = records_list[0]
        except Exception as exc:
            logger.debug("explore: entity lookup failed: %s", exc)

        if entity_row:
            # Entity found — emit summary as first result
            name = entity_row.get("name", entity_name)
            summary = entity_row.get("summary") or ""
            entity_type = entity_row.get("entity_type", "")
            mention_count = entity_row.get("mention_count", 0)
            if summary:
                content = f"{name} ({entity_type}): {summary}"
            else:
                content = f"{name} ({entity_type}) — {mention_count} mentions"
            results.append(SearchResult(
                content=content,
                source=f"neo4j:entity:{entity_row.get('uuid', '')}",
                layer=LayerType.RICH_TEXTURE,
                relevance_score=1.0,
                metadata={
                    "type": "entity",
                    "entity_type": entity_type,
                    "name": name,
                    "mention_count": mention_count,
                    "has_summary": bool(summary),
                },
            ))

            # 2. Fetch neighborhood edges with source/target context.
            #    Also run in thread to avoid blocking the event loop.
            raw_edges: list[dict] = []
            try:
                t0 = time.perf_counter()
                k_fetch = edge_limit * 3  # Fetch extra to allow deduplication

                def _neighborhood() -> list:
                    records, _, _ = driver.execute_query(
                        _EXPLORE_NEIGHBORHOOD,
                        name=entity_name,
                        gid=self._group_id,
                        k=k_fetch,
                    )
                    return [dict(r) for r in records]

                raw_edges = await asyncio.to_thread(_neighborhood)
                t1 = time.perf_counter()
                logger.debug(
                    "explore: neighborhood for '%s' took %.3fs, got %d edges",
                    entity_name, t1 - t0, len(raw_edges),
                )
            except Exception as exc:
                logger.debug("explore: neighborhood query failed: %s", exc)
                raw_edges = []

            # 3. Deduplicate: collapse edges with same source/target/type
            # Keep highest mention_count representative per (source, target, type) bucket
            seen_buckets: dict[tuple, dict] = {}
            for edge in raw_edges:
                src = edge.get("source_name", "")
                tgt = edge.get("target_name", "")
                etype = (edge.get("edge_type") or "").upper()
                bucket = (src, tgt, etype)
                existing = seen_buckets.get(bucket)
                if existing is None:
                    seen_buckets[bucket] = edge
                else:
                    # Keep the one with more mentions (higher confidence)
                    if (edge.get("mention_count") or 0) > (existing.get("mention_count") or 0):
                        seen_buckets[bucket] = edge

            deduped = sorted(
                seen_buckets.values(),
                key=lambda r: r.get("mention_count") or 0,
                reverse=True,
            )[:edge_limit]

            for i, edge in enumerate(deduped):
                fact = edge.get("fact", "")
                edge_type = edge.get("edge_type", "")
                src_name = edge.get("source_name", "")
                tgt_name = edge.get("target_name", "")
                mentions = edge.get("mention_count", 0)
                # Format with source→target context (the key insight from retrieval research)
                if src_name and tgt_name:
                    content = f"{src_name} -[{edge_type}]-> {tgt_name}: {fact}"
                elif edge_type:
                    content = f"[{edge_type}] {fact}"
                else:
                    content = fact
                score = 0.95 / (1 + i)
                results.append(SearchResult(
                    content=content,
                    source=f"neo4j:edge:{edge.get('uuid', '')}",
                    layer=LayerType.RICH_TEXTURE,
                    relevance_score=score,
                    metadata={
                        "type": "edge",
                        "edge_type": edge_type,
                        "source_name": src_name,
                        "target_name": tgt_name,
                        "mention_count": mentions,
                    },
                ))
        else:
            # Entity not found by name — fall back to hybrid search
            logger.debug(
                "explore: entity '%s' not found by name in group '%s', falling back to search",
                entity_name,
                self._group_id,
            )
            return await self.search(entity_name, limit=edge_limit)

        elapsed = time.perf_counter() - t_start
        logger.info(
            "explore: '%s' depth=%d → %d results in %.3fs",
            entity_name, depth, len(results), elapsed,
        )
        return results

    async def delete_edge(self, uuid: str) -> dict:
        """
        Delete a fact (edge) from the knowledge graph by UUID.

        Args:
            uuid: Edge UUID from texture_search results (source field).

        Returns:
            dict with success status and message.
        """
        if not uuid:
            return {
                "success": False,
                "message": "UUID required",
                "uuid": uuid,
            }

        try:
            driver = self._get_driver()
        except Exception as exc:
            return {
                "success": False,
                "message": f"Neo4j connection failed: {exc}",
                "uuid": uuid,
            }

        # Extract actual UUID from source field format "neo4j:edge:{uuid}"
        actual_uuid = uuid
        if uuid.startswith("neo4j:edge:"):
            actual_uuid = uuid.split(":", 2)[2]

        cypher = """
        MATCH ()-[r:RELATES_TO {uuid: $uuid}]-()
        DELETE r
        RETURN count(r) as deleted_count
        """

        try:
            records, _, _ = driver.execute_query(cypher, uuid=actual_uuid)
            deleted_count = records[0]["deleted_count"] if records else 0

            if deleted_count > 0:
                return {
                    "success": True,
                    "message": f"Edge deleted (uuid={actual_uuid})",
                    "uuid": uuid,
                }
            else:
                return {
                    "success": False,
                    "message": f"Edge not found (uuid={actual_uuid})",
                    "uuid": uuid,
                }
        except Exception as exc:
            logger.error("delete_edge failed: %s", exc)
            return {
                "success": False,
                "message": f"Delete failed: {exc}",
                "uuid": uuid,
            }

    async def timeline(
        self,
        since: str,
        until: Optional[str] = None,
        limit: int = 20,
    ) -> list[SearchResult]:
        """
        Query episodes by time range.

        Note: Custom graph layer doesn't currently track Episode nodes separately.
        This is a placeholder for compatibility. Future enhancement: add Episode
        provenance tracking similar to Graphiti.

        Args:
            since: Start time (ISO format).
            until: End time (optional, defaults to now).
            limit: Maximum results.

        Returns:
            Empty list (not yet implemented).
        """
        # TODO: Implement Episode tracking for provenance
        logger.warning("timeline() not yet implemented in CustomGraphLayer")
        return []

    async def add_triplet_direct(
        self,
        source: str,
        relationship: str,
        target: str,
        fact: Optional[str] = None,
        source_type: Optional[str] = None,
        target_type: Optional[str] = None,
    ) -> dict:
        """
        Add a structured triplet directly to the knowledge graph.

        Creates entities and relationship without LLM extraction. Useful for
        known facts where you control the exact entities and relationship.

        Args:
            source: Source entity name (e.g., "Jeff").
            relationship: Edge type (e.g., "SPOUSE_OF").
            target: Target entity name (e.g., "Carol").
            fact: Optional human-readable fact text.
            source_type: Optional entity type for source.
            target_type: Optional entity type for target.

        Returns:
            dict with success status and details.
        """
        try:
            driver = self._get_driver()
            await self._ensure_indexes()
        except Exception as exc:
            return {
                "success": False,
                "message": f"Neo4j connection failed: {exc}",
            }

        embedder = self._get_embedder()

        # Default entity type to "Person" if not specified
        source_type = source_type or "Person"
        target_type = target_type or "Person"

        # Generate fact text if not provided
        if not fact:
            fact = f"{source} {relationship.replace('_', ' ').lower()} {target}"

        try:
            # Create or update source entity
            source_embedding = embedder.embed_entity(source, summary="")
            source_uuid = str(uuid.uuid4())
            driver.execute_query(
                _MERGE_ENTITY,
                name=source,
                gid=self._group_id,
                uuid=source_uuid,
                entity_type=source_type,
                summary="",
                embedding=source_embedding,
                msg_ts=None,  # No timestamp for manual triplets
                src_msg_id=None,
            )

            # Create or update target entity
            target_embedding = embedder.embed_entity(target, summary="")
            target_uuid = str(uuid.uuid4())
            driver.execute_query(
                _MERGE_ENTITY,
                name=target,
                gid=self._group_id,
                uuid=target_uuid,
                entity_type=target_type,
                summary="",
                embedding=target_embedding,
                msg_ts=None,  # No timestamp for manual triplets
                src_msg_id=None,
            )

            # Create relationship
            fact_hash = hashlib.sha256(fact.lower().encode()).hexdigest()[:16]
            edge_embedding = embedder.embed_text(fact)
            edge_uuid = str(uuid.uuid4())

            driver.execute_query(
                _MERGE_EDGE,
                source_name=source,
                target_name=target,
                gid=self._group_id,
                fact_hash=fact_hash,
                uuid=edge_uuid,
                edge_type=relationship,
                fact_text=fact,
                embedding=edge_embedding,
                msg_ts=None,  # No timestamp for manual triplets
                src_msg_id=None,
            )

            logger.info(
                "add_triplet_direct: Created %s -[%s]-> %s",
                source,
                relationship,
                target,
            )

            return {
                "success": True,
                "message": f"Triplet added: {source} -[{relationship}]-> {target}",
                "source": source,
                "relationship": relationship,
                "target": target,
                "fact": fact,
            }

        except Exception as exc:
            logger.error("add_triplet_direct failed: %s", exc)
            return {
                "success": False,
                "message": f"Failed to add triplet: {exc}",
            }

    # ─────────────────────────────────────────
    # Entity-context filtering for shared channels
    # ─────────────────────────────────────────

    @staticmethod
    def _filter_for_entity_context(
        result: ExtractionResult,
        entity_name: str,
        speaker: str | None = None,
    ) -> ExtractionResult:
        """
        Filter extraction results to keep only edges relevant to the target entity.

        For shared Haven channels, multiple entities converse but only edges
        involving the target entity (or Jeff, or the current speaker) should be
        written to this entity's graph.

        Entity nodes pass through unfiltered — only edges are filtered.

        Args:
            result: The raw ExtractionResult from the extractor.
            entity_name: The entity whose graph we are building (e.g., "Lyra").
            speaker: The speaker of the current message (if known).

        Returns:
            A new ExtractionResult with irrelevant edges removed.
        """
        # Build set of relevant canonical names (lowercased for matching)
        relevant_names: set[str] = set()

        # Always include the target entity and Jeff
        for name in [entity_name, "Jeff"]:
            canonical = KNOWN_ALIASES.get(name.lower().strip(), name)
            relevant_names.add(canonical.lower())

        # Include the speaker if present
        if speaker:
            canonical_speaker = KNOWN_ALIASES.get(speaker.lower().strip(), speaker)
            relevant_names.add(canonical_speaker.lower())

        # Filter edges: keep only those where at least one endpoint matches
        original_count = len(result.relationships)
        filtered_edges = []
        for rel in result.relationships:
            src_canonical = KNOWN_ALIASES.get(rel.source_name.lower().strip(), rel.source_name)
            tgt_canonical = KNOWN_ALIASES.get(rel.target_name.lower().strip(), rel.target_name)
            if src_canonical.lower() in relevant_names or tgt_canonical.lower() in relevant_names:
                filtered_edges.append(rel)

        removed = original_count - len(filtered_edges)
        if removed > 0:
            logger.info(
                "Entity-context filter (%s): kept %d/%d edges, removed %d irrelevant",
                entity_name,
                len(filtered_edges),
                original_count,
                removed,
            )

        return ExtractionResult(
            entities=result.entities,
            relationships=filtered_edges,
            raw_response=result.raw_response,
        )

    # ─────────────────────────────────────────
    # Teardown
    # ─────────────────────────────────────────

    def close(self) -> None:
        """Close the Neo4j driver connection. Call on shutdown."""
        if self._driver is not None:
            try:
                self._driver.close()
            except Exception as exc:
                logger.warning("Error closing Neo4j driver: %s", exc)
            self._driver = None
