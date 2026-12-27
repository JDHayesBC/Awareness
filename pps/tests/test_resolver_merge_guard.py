"""Embedding merges: names that differ in a number are never merged, and every
merge that does happen is written down (#441). No Neo4j, no network."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from layers.custom_graph import _log_merge  # noqa: E402
from layers.entity_resolver import EntityResolver, ResolvedEntity, digits_differ  # noqa: E402


class _Embedder:
    """Every name is as close as can be to every other."""

    def embed_text(self, text):
        return [1.0]

    def similarity(self, a, b):
        return 0.99


class _Driver:
    def __init__(self, names):
        self.names = names

    def execute_query(self, query, **p):
        if "e.embedding IS NOT NULL" in query:
            return [{"uuid": n, "name": n, "embedding": [1.0]} for n in self.names], None, None
        return [], None, None


def _similar(existing, name):
    r = EntityResolver(neo4j_driver=_Driver(existing), group_id="t", embedder=_Embedder())
    return asyncio.run(r._find_similar(name, "TechnicalArtifact"))


def test_digits_differ():
    assert digits_differ("#3773", "#3777")
    assert digits_differ("Qwen4", "Qwen3")
    assert not digits_differ("Qwen3", "qwen 3")
    assert not digits_differ("The Cedar Bed", "The Low Cedar Bed")
    assert not digits_differ("Issue 440", "The Edge Fix")


def test_different_numbers_are_not_merged():
    assert _similar(["#3777"], "#3773") is None
    assert _similar(["Qwen3"], "Qwen4") is None


def test_same_number_and_no_number_still_merge():
    assert _similar(["Qwen 3"], "Qwen3")["name"] == "Qwen 3"
    assert _similar(["The Low Cedar Bed"], "Cedar Bed")["name"] == "The Low Cedar Bed"


def test_the_guard_skips_one_candidate_not_all():
    assert _similar(["#3777", "Bug 3773"], "#3773")["name"] == "Bug 3773"


def test_merge_is_written_down(tmp_path):
    resolved = ResolvedEntity(
        canonical_name="The Low Cedar Bed", entity_type="Place", attributes={},
        existing_uuid="u", match_signal="embedding", confidence=0.91234,
    )
    _log_merge(resolved, "Cedar Bed", 42, None, "terminal", refusal_path=str(tmp_path / "graph_refusals.jsonl"))
    row = json.loads((tmp_path / "graph_merges.jsonl").read_text())
    assert row["extracted"] == "Cedar Bed" and row["merged_into"] == "The Low Cedar Bed"
    assert row["source_msg_id"] == 42 and row["similarity"] == 0.9123
