"""An edge attaches to the node store() just wrote, whatever its type (#440).

No Neo4j, no network, no LLM: a small in-memory driver stands in for the graph.
The real EntityResolver is used, because the fault is in how store() calls it.
"""
import asyncio
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from layers.custom_graph import _MERGE_EDGE, _MERGE_ENTITY, CustomGraphLayer  # noqa: E402
from layers.entity_extractor import (  # noqa: E402
    ExtractedEntity,
    ExtractedRelationship,
    ExtractionResult,
)
from layers.entity_resolver import EntityResolver  # noqa: E402


class _Graph:
    """Nodes by exact name, edges by (source, target). MATCH misses return no rows."""

    def __init__(self, nodes):
        self.nodes = dict(nodes)
        self.edges = []

    def execute_query(self, query, **p):
        if query == _MERGE_ENTITY:
            self.nodes.setdefault(p["name"], p["entity_type"])
            return [{"uuid": "n"}], None, None
        if query == _MERGE_EDGE:
            if p["source_name"] in self.nodes and p["target_name"] in self.nodes:
                self.edges.append((p["source_name"], p["target_name"]))
                return [{"uuid": "e"}], None, None
            return [], None, None
        if "toLower(e.name) = toLower($name)" in query:
            for name, kind in self.nodes.items():
                if name.lower() == p["name"].lower():
                    return [{"uuid": "n", "name": name, "entity_type": kind}], None, None
        return [], None, None


class _Embedder:
    def embed_entity(self, name, summary=""):
        return [0.0]

    def embed_edge(self, text):
        return [0.0]


def _run(nodes, entities, source, target):
    graph = _Graph(nodes)

    class _Extractor:
        async def extract(self, text, channel, speaker, entity_name):
            return ExtractionResult(
                entities=[ExtractedEntity(name=n, entity_type=t) for n, t in entities],
                relationships=[
                    ExtractedRelationship(
                        source_name=source,
                        target_name=target,
                        edge_type="VISITS",
                        fact_text="Asha visits the reading room.",
                    )
                ],
                raw_response="",
            )

    layer = CustomGraphLayer.__new__(CustomGraphLayer)
    layer._group_id = "test"
    layer._indexes_ensured = True
    layer._driver = graph
    layer._get_driver = lambda: graph
    layer._extractor = _Extractor()
    layer._embedder = _Embedder()
    layer._resolver = EntityResolver(neo4j_driver=graph, embedder=None, group_id="test")
    assert asyncio.run(layer.store("Asha visits the reading room.", {"message_id": 7}))
    return graph


@pytest.mark.parametrize("node,kind", [
    ("reading ROOM b", "Place"),
    ("VIN", "Concept"),
    ("kiln-Notes", "TechnicalArtifact"),
])
def test_edge_reaches_an_existing_non_person_node(node, kind):
    graph = _run(
        {node: kind},
        [("Asha", "Person"), (node.lower(), kind)],
        "Asha",
        node.lower(),
    )
    assert graph.edges == [("Asha", node)]


def test_person_to_person_still_works():
    graph = _run({}, [("Asha", "Person"), ("Tomas", "Person")], "Asha", "Tomas")
    assert graph.edges == [("Asha", "Tomas")]


def test_endpoint_outside_the_batch_is_still_resolved():
    graph = _run({"Tomas": "Person"}, [("Asha", "Person")], "Asha", "tomas")
    assert graph.edges == [("Asha", "Tomas")]


def test_an_edge_with_no_node_is_counted_in_the_log(caplog):
    with caplog.at_level(logging.INFO, logger="layers.custom_graph"):
        graph = _run({}, [("Asha", "Person")], "Asha", "Nobody Written")
    assert graph.edges == []
    assert "1 of 1 edge(s) not written" in caplog.text
