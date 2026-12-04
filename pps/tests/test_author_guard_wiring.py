"""The #424 author-absent guard is wired into CustomGraphLayer.store() as a
review flag only: it reports via metadata["guard_flag"], never changes what is
written, and never fails ingestion. No Neo4j, no network, no LLM.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from layers import author_guard  # noqa: E402
from layers.entity_extractor import (  # noqa: E402
    ExtractedEntity,
    ExtractedRelationship,
    ExtractionResult,
)
from test_graph_source_msg_ids import _Driver, _Embedder, _Resolver  # noqa: E402

from layers.custom_graph import CustomGraphLayer  # noqa: E402

FIRST_PERSON = "I watched Asha repair the kiln with Tomas."


class _Extractor:
    def __init__(self, source="Asha", target="Tomas", empty=False):
        self.source, self.target, self.empty = source, target, empty

    async def extract(self, text, channel, speaker, entity_name):
        if self.empty:
            return ExtractionResult(entities=[], relationships=[], raw_response="")
        return ExtractionResult(
            entities=[
                ExtractedEntity(name=self.source, entity_type="Person"),
                ExtractedEntity(name=self.target, entity_type="Person"),
            ],
            relationships=[
                ExtractedRelationship(
                    source_name=self.source,
                    target_name=self.target,
                    edge_type="KNOWS",
                    fact_text="Asha repaired the kiln.",
                )
            ],
            raw_response="",
        )


def _layer(extractor):
    layer = CustomGraphLayer.__new__(CustomGraphLayer)
    layer._group_id = "test"
    layer._indexes_ensured = True
    drv = _Driver()
    layer._driver = drv
    layer._extractor = extractor
    layer._resolver = _Resolver()
    layer._embedder = _Embedder()
    layer._get_driver = lambda: drv
    return layer, drv


def _run(extractor, metadata, content=FIRST_PERSON):
    layer, drv = _layer(extractor)
    ok = asyncio.run(layer.store(content, metadata))
    # uuid is random per call; everything else must be identical between runs.
    calls = [(q, {k: v for k, v in p.items() if k != "uuid"}) for q, p in drv.calls]
    return ok, calls


def test_flag_set_when_author_absent():
    meta = {"speaker": "Jeff", "message_id": 5}
    ok, _ = _run(_Extractor(), meta)
    assert ok
    assert meta["guard_flag"] == "author_absent:Jeff:1"


def test_flag_none_when_author_present():
    meta = {"speaker": "Asha"}
    _run(_Extractor(), meta)
    assert meta["guard_flag"] is None


def test_empty_caller_dict_is_written_back():
    meta = {}
    _run(_Extractor(), meta)
    assert "guard_flag" in meta


def test_flag_none_when_nothing_extracted():
    meta = {"speaker": "Jeff", "guard_flag": "stale"}
    ok, calls = _run(_Extractor(empty=True), meta)
    assert ok and calls == []
    assert meta["guard_flag"] is None


def test_flag_none_when_guard_raises_and_writes_unchanged(monkeypatch):
    base_meta = {"speaker": "Asha", "message_id": 5}
    _, baseline = _run(_Extractor(), dict(base_meta))

    async def boom(*a, **k):
        raise RuntimeError("guard exploded")

    monkeypatch.setattr(author_guard, "check_extraction", boom)
    meta = dict(base_meta)
    ok, calls = _run(_Extractor(), meta)
    assert ok
    assert meta["guard_flag"] is None
    assert calls == baseline


def test_flag_does_not_change_writes():
    _, absent = _run(_Extractor(), {"speaker": "Jeff"})
    _, present = _run(_Extractor(), {"speaker": "Asha"})
    assert absent == present
    assert len(absent) == 3  # two nodes, one edge


def test_guard_runs_before_haven_filter(monkeypatch):
    order = []
    real_check = author_guard.check_extraction

    async def spy_check(result, speaker, resolver, text):
        order.append(("guard", len(result.relationships)))
        return await real_check(result, speaker, resolver, text)

    monkeypatch.setattr(author_guard, "check_extraction", spy_check)

    layer, _ = _layer(_Extractor())

    def spy_filter(result, entity_name, speaker):
        order.append(("filter", len(result.relationships)))
        return ExtractionResult(entities=result.entities, relationships=[], raw_response="")

    layer._filter_for_entity_context = spy_filter
    meta = {"speaker": "Jeff", "channel": "haven", "entity_name": "Caia"}
    asyncio.run(layer.store(FIRST_PERSON, meta))
    # Guard judged the raw proposal (1 edge) before the filter ran, and the
    # filter still ran afterwards.
    assert order == [("guard", 1), ("filter", 1)]
    assert meta["guard_flag"] == "author_absent:Jeff:1"
