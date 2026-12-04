"""Graph nodes and edges record the conversation row they came from (#424).

No Neo4j, no network, no LLM: a recording fake driver stands in for the graph.
"""
import ast
import asyncio
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from layers.custom_graph import (  # noqa: E402
    _MERGE_EDGE,
    _MERGE_ENTITY,
    CustomGraphLayer,
    _coerce_msg_id,
)
from layers.entity_extractor import (  # noqa: E402
    ExtractedEntity,
    ExtractedRelationship,
    ExtractionResult,
)
from layers.entity_resolver import ResolvedEntity  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]


class _Driver:
    def __init__(self):
        self.calls = []

    def execute_query(self, query, **params):
        self.calls.append((query, params))
        return [], None, None


class _Extractor:
    async def extract(self, text, channel, speaker, entity_name):
        return ExtractionResult(
            entities=[
                ExtractedEntity(name="Asha", entity_type="Person"),
                ExtractedEntity(name="Tomas", entity_type="Person"),
            ],
            relationships=[
                ExtractedRelationship(
                    source_name="Asha",
                    target_name="Tomas",
                    edge_type="KNOWS",
                    fact_text="Asha repaired the kiln.",
                )
            ],
            raw_response="",
        )


class _Resolver:
    async def resolve(self, name, entity_type="Person", attributes=None):
        return ResolvedEntity(
            canonical_name=name,
            entity_type=entity_type,
            attributes=attributes or {},
        )


class _Embedder:
    def embed_entity(self, name, summary=""):
        return [0.0]

    def embed_edge(self, text):
        return [0.0]

    def embed_text(self, text):
        return [0.0]


def _layer():
    layer = CustomGraphLayer.__new__(CustomGraphLayer)
    layer._group_id = "test"
    layer._indexes_ensured = True
    drv = _Driver()
    layer._driver = drv
    layer._extractor = _Extractor()
    layer._resolver = _Resolver()
    layer._embedder = _Embedder()
    layer._get_driver = lambda: drv
    return layer, drv


def _params_in(cypher):
    return set(re.findall(r"\$(\w+)", cypher))


def _store(metadata):
    layer, drv = _layer()
    ok = asyncio.run(layer.store("Asha repaired the kiln.", metadata))
    assert ok
    return drv.calls


def _triplet():
    layer, drv = _layer()
    asyncio.run(
        layer.add_triplet_direct("Asha", "KNOWS", "Tomas", fact="Asha repaired the kiln.")
    )
    return drv.calls


@pytest.mark.parametrize(
    "value,expected",
    [(123, 123), (0, 0), ("456", 456), (" 7 ", 7)],
)
def test_coerce_accepts(value, expected):
    assert _coerce_msg_id(value) == expected


@pytest.mark.parametrize(
    "value", [None, "", "abc", True, False, 1.5, -1, "-3", "1.5", [5]]
)
def test_coerce_rejects(value):
    assert _coerce_msg_id(value) is None


@pytest.mark.parametrize("path", ["store", "triplet"])
def test_parameter_completeness(path):
    calls = _store({"message_id": 1, "channel": "terminal"}) if path == "store" else _triplet()
    seen = {_MERGE_ENTITY: 0, _MERGE_EDGE: 0}
    for query, params in calls:
        assert set(params) == _params_in(query), query[:60]
        seen[query] += 1
    assert seen[_MERGE_ENTITY] == 2
    assert seen[_MERGE_EDGE] == 1


@pytest.mark.parametrize(
    "raw,expected",
    [(123, 123), ("456", 456), (None, None), ("", None), (True, None)],
)
def test_store_passes_source_row(raw, expected):
    metadata = {"channel": "terminal", "speaker": "Asha"}
    if raw is not None:
        metadata["message_id"] = raw
    calls = _store(metadata)
    assert len(calls) == 3
    for _query, params in calls:
        assert params["src_msg_id"] == expected


def test_triplet_has_no_source_row():
    calls = _triplet()
    assert len(calls) == 3
    for _query, params in calls:
        assert params["src_msg_id"] is None


def test_edge_cypher_shape():
    create, match = _MERGE_EDGE.split("ON MATCH SET")
    assert "created_by_msg_id" in create
    assert "created_by_msg_id" not in match
    assert "source_msg_ids" in create
    assert "source_msg_ids" in match


def test_entity_cypher_shape():
    create, match = _MERGE_ENTITY.split("ON MATCH SET")
    assert "created_by_msg_id" in create
    assert "created_by_msg_id" not in match
    assert "source_msg_ids" not in _MERGE_ENTITY


def _store_metadata_keys(script):
    tree = ast.parse((REPO_ROOT / "scripts" / script).read_text())
    found = []
    # The ingest loops build the dict as a variable (store_meta = {...}) so the
    # guard flag can be read back; resolve a Name to its dict literal.
    named = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Dict)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            named[node.targets[0].id] = node.value
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "store"
        ):
            for kw in node.keywords:
                value = kw.value
                if kw.arg == "metadata" and isinstance(value, ast.Name):
                    value = named.get(value.id)
                if kw.arg == "metadata" and isinstance(value, ast.Dict):
                    found.append(
                        {k.value for k in value.keys if isinstance(k, ast.Constant)}
                    )
    return found


@pytest.mark.parametrize("script", ["kg_ingest.py", "kg_ingest_daemon.py"])
def test_ingest_scripts_pass_message_id(script):
    found = _store_metadata_keys(script)
    assert found, f"no layer.store(metadata={{...}}) literal found in {script}"
    for keys in found:
        assert "message_id" in keys
