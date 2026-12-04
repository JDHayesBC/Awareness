"""EntityExtractor.extract() masks quoted blocks before the prompt is built
(#424). The model call is faked; no network. Invented fixtures only.
"""
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from layers import entity_extractor, quote_mask  # noqa: E402
from layers.entity_extractor import EntityExtractor  # noqa: E402

F = "`" * 3
FENCED_LINES = ["I am the tide.", "I rise at dusk."]
LEAD_IN = "Asha pasted this from her notes"
FENCED_MSG = LEAD_IN + "\n" + F + "\n" + "\n".join(FENCED_LINES) + "\n" + F
VALID = '{"entities": [], "relationships": []}'


def _extractor(responses=None):
    ex = EntityExtractor(llm_base_url="http://example.invalid/v1", llm_model="test-model")
    ex.prompts = []
    queue = list(responses) if responses else []

    async def fake(prompt):
        ex.prompts.append(prompt)
        return queue.pop(0) if queue else VALID

    ex._call_llm = fake
    return ex


async def test_lead_in_plus_fence():
    ex = _extractor()
    await ex.extract(FENCED_MSG, speaker="Asha", entity_name="Lyra")
    assert len(ex.prompts) == 1
    p = ex.prompts[0]
    for line in FENCED_LINES:
        assert line not in p
    assert quote_mask.PLACEHOLDER in p
    assert LEAD_IN in p


async def test_only_fence_makes_no_call():
    ex = _extractor()
    result = await ex.extract(
        F + "\n" + "\n".join(FENCED_LINES) + "\n" + F, speaker="Asha", entity_name="Lyra"
    )
    assert ex.prompts == []
    assert result.entities == [] and result.relationships == []
    assert result.raw_response == ""


async def test_no_quote_passes_full_text():
    ex = _extractor()
    text = "Tomas fixed the kiln today."
    await ex.extract(text, speaker="Asha", entity_name="Lyra")
    assert len(ex.prompts) == 1
    assert text in ex.prompts[0]
    assert quote_mask.PLACEHOLDER not in ex.prompts[0]


async def test_retry_prompt_also_masked():
    ex = _extractor(responses=["not json at all", VALID])
    await ex.extract(FENCED_MSG, speaker="Asha", entity_name="Lyra")
    assert len(ex.prompts) == 2
    assert "Extract entities and relationships from this text" in ex.prompts[1]
    for p in ex.prompts:
        for line in FENCED_LINES:
            assert line not in p
        assert LEAD_IN in p


async def test_speaker_detection_gets_original_text(monkeypatch):
    seen = []

    def recorder(content, channel):
        seen.append(content)
        return "Asha"

    monkeypatch.setattr(entity_extractor, "get_speaker_from_content", recorder)
    ex = _extractor()
    await ex.extract(FENCED_MSG, speaker=None, entity_name="Lyra")
    assert seen == [FENCED_MSG]


async def test_log_has_count_not_content(caplog):
    ex = _extractor()
    with caplog.at_level(logging.INFO, logger=entity_extractor.logger.name):
        await ex.extract(FENCED_MSG, speaker="Asha", entity_name="Lyra")
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("Masked 1 quoted block" in m for m in infos)
    for m in infos:
        for line in FENCED_LINES:
            assert line not in m


async def test_control_masking_off_shows_fence(monkeypatch):
    monkeypatch.setattr(quote_mask, "MASK_FENCED_BLOCKS", False)
    ex = _extractor()
    await ex.extract(FENCED_MSG, speaker="Asha", entity_name="Lyra")
    assert len(ex.prompts) == 1
    for line in FENCED_LINES:
        assert line in ex.prompts[0]


async def test_result_carries_masked_block_count():
    ex = _extractor()
    r = await ex.extract(FENCED_MSG, speaker="Asha", entity_name="Lyra")
    assert r.masked_blocks == 1
    r = await ex.extract("Tomas fixed the kiln today.", speaker="Asha", entity_name="Lyra")
    assert r.masked_blocks == 0
    r = await ex.extract(
        F + "\n" + "\n".join(FENCED_LINES) + "\n" + F, speaker="Asha", entity_name="Lyra"
    )
    assert r.masked_blocks == 1
    assert len(ex.prompts) == 2  # the fence-only message made no call


async def test_block_quote_is_masked_by_default():
    ex = _extractor()
    msg = LEAD_IN + "\n> " + FENCED_LINES[0] + "\n> " + FENCED_LINES[1] + "\nmy own line"
    r = await ex.extract(msg, speaker="Asha", entity_name="Lyra")
    assert r.masked_blocks == 1
    for line in FENCED_LINES:
        assert line not in ex.prompts[0]
    assert LEAD_IN in ex.prompts[0] and "my own line" in ex.prompts[0]
