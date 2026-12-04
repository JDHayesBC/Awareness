"""CustomGraphLayer.store() reports how many quoted blocks the extractor was
not shown (#424): metadata["masked_blocks"], and one log line with the row id.
It never changes what is written. No Neo4j, no network, no LLM. Invented
fixtures only.
"""
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from layers import custom_graph  # noqa: E402
from layers.custom_graph import CustomGraphLayer  # noqa: E402
from layers.entity_extractor import (  # noqa: E402
    ExtractedEntity,
    ExtractedRelationship,
    ExtractionResult,
)
from test_graph_source_msg_ids import _Driver, _Embedder, _Resolver  # noqa: E402

TEXT = "Asha repaired the kiln with Tomas."


class _Extractor:
    def __init__(self, masked_blocks=0, empty=False, fail=False):
        self.masked_blocks, self.empty, self.fail = masked_blocks, empty, fail

    async def extract(self, text, channel, speaker, entity_name):
        if self.fail:
            raise RuntimeError("model unreachable")
        if self.empty:
            return ExtractionResult(
                entities=[], relationships=[], raw_response="", masked_blocks=self.masked_blocks
            )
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
            masked_blocks=self.masked_blocks,
        )


def _run(extractor, metadata):
    layer = CustomGraphLayer.__new__(CustomGraphLayer)
    layer._group_id = "test"
    layer._indexes_ensured = True
    drv = _Driver()
    layer._driver = drv
    layer._extractor = extractor
    layer._resolver = _Resolver()
    layer._embedder = _Embedder()
    layer._get_driver = lambda: drv
    ok = asyncio.run(layer.store(TEXT, metadata))
    calls = [(q, {k: v for k, v in p.items() if k != "uuid"}) for q, p in drv.calls]
    return ok, calls


def _mask_lines(caplog):
    return [r.getMessage() for r in caplog.records if "quoted block(s) masked" in r.getMessage()]


def test_count_reported_with_row_id(caplog):
    meta = {"speaker": "Asha", "message_id": 7}
    with caplog.at_level(logging.INFO, logger=custom_graph.logger.name):
        ok, calls = _run(_Extractor(masked_blocks=2), meta)
    assert ok and len(calls) == 3
    assert meta["masked_blocks"] == 2
    lines = _mask_lines(caplog)
    assert len(lines) == 1 and "row 7" in lines[0] and "2 quoted block(s)" in lines[0]


def test_count_reported_when_nothing_was_extracted(caplog):
    meta = {"speaker": "Asha", "message_id": 8}
    with caplog.at_level(logging.INFO, logger=custom_graph.logger.name):
        ok, calls = _run(_Extractor(masked_blocks=1, empty=True), meta)
    assert ok and calls == []
    assert meta["masked_blocks"] == 1
    assert len(_mask_lines(caplog)) == 1


def test_zero_is_quiet(caplog):
    meta = {"speaker": "Asha", "message_id": 9}
    with caplog.at_level(logging.INFO, logger=custom_graph.logger.name):
        _run(_Extractor(), meta)
    assert meta["masked_blocks"] == 0
    assert _mask_lines(caplog) == []


def test_stale_count_cleared_when_extraction_fails():
    meta = {"speaker": "Asha", "masked_blocks": 9}
    ok, calls = _run(_Extractor(fail=True), meta)
    assert not ok and calls == []
    assert meta["masked_blocks"] == 0


def test_count_does_not_change_writes():
    _, none = _run(_Extractor(masked_blocks=0), {"speaker": "Asha", "message_id": 5})
    _, some = _run(_Extractor(masked_blocks=3), {"speaker": "Asha", "message_id": 5})
    assert none == some and len(none) == 3
