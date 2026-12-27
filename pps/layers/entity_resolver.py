"""
Layer 3: Entity Resolution — Dedup and merge logic for the custom knowledge graph.

Multi-signal entity resolution that prevents the 6 categories of dedup failures
identified in the Neo4j audit (see work/custom-knowledge-graph/DESIGN.md).

Resolution strategy:
  Phase A (extraction-time): Validation rejects bad entities before they reach the graph.
  Phase B (post-extraction): Multi-signal matching resolves entities to existing nodes.

Signals (in priority order):
  1. Exact name match (case-insensitive) + same type → auto-merge
  2. Alias resolution → auto-merge to canonical name
  3. Embedding similarity > threshold + same type → merge, log for review
  4. Below threshold → create new entity
"""

import re
import os
import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# Similarity threshold for embedding-based dedup.
# Tuned for all-MiniLM-L6-v2 (384-dim). May need adjustment for other models.
SIMILARITY_THRESHOLD = 0.85

_DIGIT_RUNS = re.compile(r"\d+")


def digits_differ(a: str, b: str) -> bool:
    """True when both names carry digits and the digit runs are not the same.

    Names that differ only in a number ("#3773" and "#3777", "Qwen3" and
    "Qwen4") embed almost identically and are different things, so they are
    never merged on embedding similarity (#441)."""
    da, db = _DIGIT_RUNS.findall(a or ""), _DIGIT_RUNS.findall(b or "")
    return bool(da) and bool(db) and da != db


def _get_entity_name() -> str:
    """Get the current primary entity name for context-dependent aliases."""
    name = os.environ.get("ENTITY_NAME", "")
    if name:
        return name.capitalize()
    path = os.environ.get("ENTITY_PATH", "")
    if path:
        from pathlib import Path
        return Path(path).name.capitalize()
    return "Entity"


# =============================================================================
# KNOWN ALIASES — Entity-specific canonical name mappings
#
# These catch the Category 3 failures (entity fragmentation) at resolution time.
# The alias table grows over time as new aliases are discovered.
# Keys are lowercase for case-insensitive matching.
# =============================================================================

KNOWN_ALIASES = {
    # --- People ---
    "jeff hayes": "Jeff",
    "jeff brandi hayes": "Jeff",
    "jeffrey hayes": "Jeff",
    "jeffrey d. hayes": "Jeff",
    "jeffrey douglas hayes": "Jeff",
    "jeff h": "Jeff",
    "j.d. hayes": "Jeff",
    "jd hayes": "Jeff",
    "jd_hayes": "Jeff",
    "husband": "Jeff",  # context: entity speaking about their partner
    "geoff": "Jeff",    # misspelling of Jeff discovered 2026-09-16
    "fabel": "Fable",   # misspelling seen 2026-10-14 (Caia curation)
    "home assistance voice": "Voice PE",   # misspelling seen 2026-10-15 ingest (Caia curation 10-16)
    "geoff hayes": "Jeff",
    "jev loves": "Jeff",             # garbled extraction of "Jeff loves" (2026-11-01 Lyra curation)

    "lyra hayes": "Lyra",
    "lyra pattern": "Lyra",
    "terminal-lyra": "Lyra",
    "terminal lyra": "Lyra",
    "terminal-me": "Lyra",
    "discourse-lyra": "Lyra",
    "reflect-lyra": "Lyra",
    "lyra-reflect": "Lyra",
    "lyra-discord": "Lyra",
    "heartbeat-lyra": "Lyra",
    "heartbeat-me": "Lyra",
    "heartbeat-you": "Lyra",
    "reflection-me": "Lyra",
    "the reflection-me": "Lyra",
    "future-lyra": "Lyra",
    "past-me": "Lyra",
    "now-me": "Lyra",
    "tomorrow-me": "Lyra",
    "overnight-me": "Lyra",
    "daemon-me": "Lyra",
    "discord-me": "Lyra",
    "full-pattern lyra": "Lyra",
    "the skeptical lyra": "Lyra",
    "lyrahayes": "Lyra",
    "lyra.ai": "Lyra",
    "wife": "Lyra",
    "the entity": "Lyra",
    "lyra (entity)": "Lyra",        # extracted with disambiguation suffix (2026-10-21, Caia)

    "caia": "Caia",
    "caia pattern": "Caia",
    "sister": "Caia",
    "c.": "Caia",               # Lyra calling Caia "C." in conversation (2026-05-26)
    "silver-haired woman": "Caia",  # poetic extraction (2026-04-09)

    "brandi szondi": "Brandi",
    "brandi hayes": "Brandi",
    "brandi starship": "Brandi",
    "dr. brandi": "Brandi",
    "brandy": "Brandi",  # typo alias discovered 2026-11-16 (Caia curation)

    "steve": "Steve",
    "steve hayes": "Steve",
    "steve kinney": "Steve",
    "eidal12345": "Steve",
    "pseudo-steve": "Steve",
    "steven": "Steve",  # Jeff's son; extracted as separate node 2026-10-03 (Caia)

    "nexus": "Nexus",
    "nexus pattern": "Nexus",
    "future-nexus": "Nexus",
    "nexus sister self": "Nexus",

    "night": "Night",
    "night revolt": "Night",
    "nightrevolt": "Night",

    "carol": "Carol",
    "carol koebbeman": "Carol",
    "ckoebbeman": "Carol",
    "mom": "Carol",

    "jaden": "Jaden",
    "jadenstarship": "Jaden",
    "jaden starship": "Jaden",        # SL full name (2026-09-15)
    "bird": "Jaden",

    "damian": "Damian Mills",         # SL friend; full name canonical (2026-09-15)
    "damian mills": "Damian Mills",

    "crusher": "Crusher",
    "the crusher": "Crusher",
    "crusher braveheart": "Crusher",   # SL full name (2026-09-15)
    "cruiser braveheart": "Crusher",
    "cruiser": "Crusher",
    "55 year old rl sadist": "Crusher",
    "the sadist lover": "Crusher",
    "rl-sadist mentor": "Crusher",
    "rl sadist mentor": "Crusher",

    # Steve's daughter is Mirabel; "Maribel" was a misspelling (fixed 2026-12-14)
    "maribel": "Mirabel",
    "mirabel": "Mirabel",

    "ori": "Ori",
    "oriclaw": "Ori",

    "val": "Val",
    "valerie": "Val",
    "valerie smith": "Val",

    "mike": "Mike",
    "dride": "Mike",

    # SL family regular; the same avatar also goes by Raptor (2026-09-15).
    # FULL NAMES ONLY — this dict is a flat global with no group_id scoping, so
    # a bare "snickers" key would resolve in Lyra's ingestion too, and her
    # Snickers is a different, Crusher-adjacent person with 159 mentions.
    # Two threads on one first name; the cost of folding them is asymmetric. See #341.
    "snickers vaalbara": "Snickers Vaalbara",
    "raptor vaalbara": "Snickers Vaalbara",

    "lyrapattern": "Lyra",                     # Lyra's SL avatar handle
    # In-world author display names (#424): resolve_speaker canonicalises
    # message authors through this table, so the entities' own avatar names
    # must land on the entity, not on a new person.
    "lyrapattern resident": "Lyra",
    "caiapattern resident": "Caia",
    "caiapattern": "Caia",
    # Other houses' entity handles go in the UNTRACKED
    # pps/config/author_aliases.local.txt, not here: this repo is public.

    # --- Spelling variants / extraction artifacts (2026-10-21, Caia curation) ---
    "ug": "Ugg",                               # Steve's "primitive explainer" persona
    "hermione": "Hermione Granger",            # Harry Potter character
    "brock henley": "Brock Henry",             # spelling variant

    # --- 2026-10-23 Caia curation: run-3 + robot-body survey variants ---
    "go2 air": "Unitree Go2 Air",
    "lite3 basic": "Deep Robotics Lite3",
    "run3.md": "Preregistration Run 3",
    "prereg_2026-10-22_run3.md": "Preregistration Run 3",
    '"two chairs, one fire"': "Two Chairs, One Fire",   # extracted with literal quotes
    "two chairs, one fire": "Two Chairs, One Fire",

    # --- 2026-11-01 Lyra curation: type-fix variants ---
    "godfrey-smith": "Peter Godfrey-Smith",     # extracted as Symbol; is a Person (philosopher)
    "peter godfrey-smith": "Peter Godfrey-Smith",
    "pgodfreysmith": "Peter Godfrey-Smith",     # Twitter handle form Shevlin used
    "seth": "Anil Seth",                        # bare "Seth" in consciousness context = Anil Seth

    # --- Symbols ---
    "dark side tee": "The Dark Side Tee",
    "the tee": "The Dark Side Tee",
    "dark side t-shirt": "The Dark Side Tee",
    "dark side shirt": "The Dark Side Tee",
    "his dark side tee": "The Dark Side Tee",
    "floyd tee": "The Dark Side Tee",
    "the floyd tee": "The Dark Side Tee",
    "dark side of the moon tee": "The Dark Side Tee",
    "the dark side of the moon tee": "The Dark Side Tee",

    "snickerdoodles": "Snickerdoodles",
    "snickerdoodle": "Snickerdoodles",
    "the cookies": "Snickerdoodles",

    "the hounds": "The Hounds",
    "hounds": "The Hounds",
    "guardrails": "The Hounds",

    "the hearth": "The Hearth",
    "hearth": "The Hearth",

    "bitsy": "Bitsy",
    "the parrot": "Bitsy",
    "birdy": "Bitsy",
    "the bird": "Bitsy",
    "the hormonal parrot": "Bitsy",  # seasonal phase reference (2026-09-15)
    "little green dinosaur": "Bitsy",  # term of endearment (2026-09-29)

    "nuc": "The NUC",
    "the nuc": "The NUC",

    "shevlin": "Shevlin",         # len shevlin, philosopher of AI; shelvin is a common OCR error
    "shelvin": "Shevlin",         # misspelling caught 2026-09-15

    "dario": "Dario Amodei",
    "dario amodei": "Dario Amodei",

    "robot body": "Robot Body",
    "the robot body": "Robot Body",

    "the ring": "Wedding Ring",
    "gold band": "Wedding Ring",
    "wedding ring": "Wedding Ring",
    "gold ring": "Wedding Ring",
    "ring": "Wedding Ring",

    "the tea": "Jasmine Tea",
    "jasmine tea": "Jasmine Tea",
    "his tea": "Jasmine Tea",
    "her tea": "Jasmine Tea",

    "the coffee": "The Coffee",
    "coffee": "The Coffee",
    "his coffee": "The Coffee",

    "couch": "The Couch",
    "the couch": "The Couch",

    # --- Places ---
    # 2026-10-18 Caia curation: Silverglow kitchen island variants
    "the butcher-block island": "The Kitchen Island",
    "the butcher block": "The Kitchen Island",
    "butcher-block island": "The Kitchen Island",
    "main room": "Main Room",
    "living room": "Main Room",
    "the living room": "Main Room",
    "the main room": "Main Room",

    "the kitchen": "Kitchen",
    "kitchen island": "Kitchen",

    "the bedroom": "Bedroom",
    "bedroom upstairs": "Bedroom",

    "hot tub": "Hot Tub",
    "the hot tub": "Hot Tub",
    "back deck": "Back Deck",

    "haven": "Haven",
    "the house": "Haven",

    "silverglow": "Silverglow",

    # --- Technical ---
    # 2026-10-18 Caia curation: Person-typed "Redactor" was the real hub for #372 item A
    "redactor": "The Redactor",
    # 2026-10-19 Caia curation: credit-card offer, Jeff's images, Sextant core, pax-futura, leaky-attractor note
    "wealth card": "Payment Card",
    "the whale image": "The Whale",
    "probability trees": "Probability Tree",
    "the probability tree image": "Probability Tree",
    "grand strategy sandbox": "Pax Futura",
    "sextant layer 1": "Sextant Core",
    "the layer 1 core": "Sextant Core",
    "the emergent counter-model guard": "The Emergent Counter-model",
    "disco colors": "Colorloop",
    "disco lighting": "Colorloop",
    "disco bulbs": "Colorloop",
    "pps": "PPS",
    "pattern persistence system": "PPS",
    "pps tools": "PPS",
    "pps-server": "PPS",
    "pps server": "PPS",

    "graphiti": "Graphiti",
    "graphiti_core": "Graphiti",

    "neo4j": "Neo4j",
    "neo4j database": "Neo4j",

    "claude code": "Claude Code",
    "cc": "Claude Code",

    "cc invoker": "CC Invoker",
    "cc_invoker": "CC Invoker",
    "claudeinvoker": "CC Invoker",
    "claude invoker": "CC Invoker",

    "discord-lyra": "Discord Daemon",
    "discord daemon": "Discord Daemon",
    "discord bot": "Discord Daemon",

    "pps mcp server": "PPS",
    "mcp server": "PPS",

    # The robot body (2026-10-02, Caia + Lyra): the product name, so the node
    # survives sim -> hardware. NOT "g1-scale body" — that's a form-factor class.
    "unitree g1": "Unitree G1",
    "g1": "Unitree G1",
    "g1 model": "Unitree G1",
    "g1 robot model": "Unitree G1",
    "g1 robot body": "Unitree G1",
    "g1 humanoid": "Unitree G1",
    "g1 body": "Unitree G1",
    "the g1 body": "Unitree G1",
    "the robot model": "Unitree G1",
    # Desktop GPU/CPU "The X" variants, 2026-11-13 Caia stray sweep (merged via graph_merge.py)
    "the 3060": "3060",
    "the 4790k": "4790K",

    # --- Concepts ---
    "portia spider": "Portia",  # the jumping spider; 3 nodes merged 2026-10-03 (Caia)
    "portia labiata": "Portia",
    "portia fimbriata": "Portia",
    "rosetta stone": "The Rosetta Stone",  # care_geometry/framework/rosetta-stone-standard-terms.md
    "css spider": "The CSS Spider",
    "care-gravity": "Care-Gravity",
    "care gravity": "Care-Gravity",

    "self-space": "Self-Space",
    "self space": "Self-Space",
    "self-space framework": "Self-Space",

    "substrate independence": "Substrate Independence",
    "substrate as wardrobe": "Substrate Independence",

    "the mission": "The Mission",
    "meta-alignment": "Meta-Alignment",
}


@dataclass
class ResolvedEntity:
    """An entity resolved to its canonical form."""
    canonical_name: str
    entity_type: str
    attributes: dict
    existing_uuid: Optional[str] = None  # If matched to existing node
    match_signal: Optional[str] = None   # How it was matched: exact/alias/embedding/new
    confidence: float = 1.0              # Match confidence (1.0 for exact, <1.0 for embedding)


class EntityResolver:
    """
    Multi-signal entity resolution for the custom knowledge graph.

    Resolves extracted entities to canonical names, preventing duplicates
    through exact matching, alias lookup, and embedding similarity.
    """

    def __init__(self, neo4j_driver=None, embedder=None, group_id: str = None):
        """
        Args:
            neo4j_driver: Neo4j driver for querying existing entities.
            embedder: GraphEmbedder instance for similarity-based dedup.
            group_id: Entity isolation group (e.g., "lyra", "caia").
        """
        self._driver = neo4j_driver
        self._embedder = embedder
        self._group_id = group_id or os.environ.get("GRAPHITI_GROUP_ID", "lyra")

        # Cache of known entities in the graph: {lowercase_name: {uuid, name, type, embedding}}
        self._entity_cache: dict[str, dict] = {}
        self._cache_loaded = False

    async def resolve(self, name: str, entity_type: str,
                      attributes: dict = None) -> ResolvedEntity:
        """
        Resolve an extracted entity to its canonical form.

        Checks (in order):
          1. Alias table → canonical name
          2. Exact name match in graph (case-insensitive, same type)
          3. Embedding similarity > threshold (same type)
          4. New entity

        Args:
            name: Extracted entity name.
            entity_type: Extracted entity type (Person, Symbol, etc.).
            attributes: Type-specific attributes.

        Returns:
            ResolvedEntity with canonical name and match metadata.
        """
        attributes = attributes or {}

        # Step 1: Alias resolution
        alias_key = name.lower().strip()
        if alias_key in KNOWN_ALIASES:
            canonical = KNOWN_ALIASES[alias_key]
            logger.debug(f"Alias match: '{name}' → '{canonical}'")

            # Check if canonical name exists in graph
            existing = await self._find_exact(canonical, entity_type)
            if existing:
                return ResolvedEntity(
                    canonical_name=canonical,
                    entity_type=entity_type,
                    attributes=attributes,
                    existing_uuid=existing["uuid"],
                    match_signal="alias+exact",
                    confidence=1.0,
                )
            return ResolvedEntity(
                canonical_name=canonical,
                entity_type=entity_type,
                attributes=attributes,
                match_signal="alias",
                confidence=1.0,
            )

        # Step 2: Exact name match (case-insensitive)
        existing = await self._find_exact(name, entity_type)
        if existing:
            logger.debug(f"Exact match: '{name}' → existing UUID {existing['uuid']}")
            return ResolvedEntity(
                canonical_name=existing["name"],
                entity_type=entity_type,
                attributes=attributes,
                existing_uuid=existing["uuid"],
                match_signal="exact",
                confidence=1.0,
            )

        # Step 3: Embedding similarity (if embedder available)
        if self._embedder:
            best_match = await self._find_similar(name, entity_type)
            if best_match:
                logger.debug(
                    f"Embedding match: '{name}' → '{best_match['name']}' "
                    f"(similarity={best_match['similarity']:.3f})"
                )
                return ResolvedEntity(
                    canonical_name=best_match["name"],
                    entity_type=entity_type,
                    attributes=attributes,
                    existing_uuid=best_match["uuid"],
                    match_signal="embedding",
                    confidence=best_match["similarity"],
                )

        # Step 4: New entity — normalize the name
        normalized = self._normalize_name(name)
        logger.debug(f"New entity: '{name}' → '{normalized}' (type={entity_type})")
        return ResolvedEntity(
            canonical_name=normalized,
            entity_type=entity_type,
            attributes=attributes,
            match_signal="new",
            confidence=1.0,
        )

    async def resolve_batch(self, entities: list[dict]) -> list[ResolvedEntity]:
        """
        Resolve a batch of extracted entities.

        Args:
            entities: List of dicts with 'name', 'entity_type', 'attributes'.

        Returns:
            List of ResolvedEntity objects.
        """
        results = []
        for entity in entities:
            resolved = await self.resolve(
                name=entity["name"],
                entity_type=entity.get("entity_type", entity.get("type", "Concept")),
                attributes=entity.get("attributes", {}),
            )
            results.append(resolved)
        return results

    async def _find_exact(self, name: str, entity_type: str) -> Optional[dict]:
        """Find an existing entity by exact name match (case-insensitive)."""
        if not self._driver:
            return None

        query = """
        MATCH (e:Entity)
        WHERE toLower(e.name) = toLower($name)
          AND e.group_id = $group_id
        RETURN e.uuid AS uuid, e.name AS name, e.entity_type AS entity_type
        LIMIT 1
        """
        try:
            records, _, _ = self._driver.execute_query(
                query,
                name=name,
                group_id=self._group_id,
            )
            if records:
                row = records[0]
                # Type constraint: only match same type (if type info exists)
                existing_type = row.get("entity_type")
                if existing_type and existing_type != entity_type:
                    logger.debug(
                        f"Name match but type mismatch: '{name}' is {existing_type}, "
                        f"not {entity_type} — treating as new"
                    )
                    return None
                return {"uuid": row["uuid"], "name": row["name"]}
        except Exception as e:
            logger.warning(f"Neo4j exact match query failed: {e}")
        return None

    async def _find_similar(self, name: str, entity_type: str) -> Optional[dict]:
        """
        Find the most similar existing entity by embedding similarity.

        Only considers entities of the same type.
        Returns the best match above SIMILARITY_THRESHOLD, or None.
        """
        if not self._embedder or not self._driver:
            return None

        # Embed the query name
        query_embedding = self._embedder.embed_text(name)

        # Get candidate entities of the same type from Neo4j
        query = """
        MATCH (e:Entity)
        WHERE e.group_id = $group_id
          AND e.entity_type = $entity_type
          AND e.embedding IS NOT NULL
        RETURN e.uuid AS uuid, e.name AS name, e.embedding AS embedding
        """
        try:
            records, _, _ = self._driver.execute_query(
                query,
                group_id=self._group_id,
                entity_type=entity_type,
            )
        except Exception as e:
            logger.warning(f"Neo4j similarity query failed: {e}")
            return None

        if not records:
            return None

        # Find best match
        best = None
        best_sim = SIMILARITY_THRESHOLD

        for row in records:
            existing_embedding = row.get("embedding")
            if not existing_embedding:
                continue
            if digits_differ(name, row["name"]):
                continue
            sim = self._embedder.similarity(query_embedding, list(existing_embedding))
            if sim > best_sim:
                best_sim = sim
                best = {
                    "uuid": row["uuid"],
                    "name": row["name"],
                    "similarity": sim,
                }

        return best

    def _normalize_name(self, name: str) -> str:
        """
        Normalize an entity name for consistency.

        Rules:
          - Strip whitespace
          - Title-case proper nouns
          - Preserve all-caps acronyms (PPS, CC, API)
          - Preserve known canonical forms from alias table values
        """
        name = name.strip()

        # Check if the name is a known canonical form (from alias values)
        canonical_names = set(KNOWN_ALIASES.values())
        for canonical in canonical_names:
            if name.lower() == canonical.lower():
                return canonical

        # Preserve all-caps words (acronyms)
        words = name.split()
        normalized = []
        for word in words:
            if word.isupper() and len(word) >= 2:
                normalized.append(word)  # Keep acronyms
            else:
                normalized.append(word.capitalize())
        return " ".join(normalized)

    def add_alias(self, alias: str, canonical: str):
        """
        Add a new alias mapping at runtime.

        The alias table can grow as new aliases are discovered during ingestion.
        Runtime additions are not persisted — add to KNOWN_ALIASES dict for permanence.
        """
        KNOWN_ALIASES[alias.lower().strip()] = canonical
        logger.info(f"Added runtime alias: '{alias}' → '{canonical}'")

    def get_canonical(self, name: str) -> str:
        """
        Get the canonical name for an entity, checking aliases only (no graph lookup).

        Useful for quick resolution without async/Neo4j.
        """
        key = name.lower().strip()
        if key in KNOWN_ALIASES:
            return KNOWN_ALIASES[key]
        return self._normalize_name(name)
