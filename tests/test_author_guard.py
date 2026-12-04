"""Unit tests for pps/layers/author_guard.py (Issue #424)."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from pps.layers.author_guard import author_absent, check_extraction, is_first_person


@pytest.mark.parametrize("text", [
    "I trimmed the wick", "Then I went home", "I'm tired", "I've seen it",
    "I'd go", "I'll go", "I’m here", "give it to me", "My hands",
    "that is mine", "I did it myself", "so, me.", "(I)",
])
def test_first_person_true(text):
    assert is_first_person(text)


@pytest.mark.parametrize("text", [
    "", "it is raining", "i think so", "the timer fired", "Caia said hello",
    "mystery", "meaning", "mind the gap", "Part-time", "we went home",
])
def test_first_person_false(text):
    # lowercase standalone "i" does NOT count (predictions file: `I` case-sensitive)
    assert not is_first_person(text)


def test_author_absent_flags():
    assert author_absent("Jeff", [("Caia", "Marta")], True) == "author_absent:Jeff:1"


def test_author_present_as_source_and_target_case_insensitive():
    assert author_absent("Jeff", [("jeff", "Marta")], True) is None
    assert author_absent("Jeff", [("Marta", "JEFF")], True) is None


def test_zero_edges_unknown_and_not_first_person():
    assert author_absent("Jeff", [], True) is None
    assert author_absent("unknown", [("A", "B")], True) is None
    assert author_absent("", [("A", "B")], True) is None
    assert author_absent("Jeff", [("A", "B")], False) is None


class _Resolver:
    def __init__(self, mapping, boom=()):
        self.mapping, self.boom = mapping, set(boom)

    async def resolve(self, name, entity_type):
        assert entity_type == "Person"
        if name in self.boom:
            raise RuntimeError("neo4j down")
        return SimpleNamespace(canonical_name=self.mapping.get(name, name))


def _res(*pairs):
    return SimpleNamespace(relationships=[
        SimpleNamespace(source_name=s, target_name=t) for s, t in pairs])


def test_check_extraction_resolves_both_sides():
    r = _Resolver({"Jeffrey": "Jeff"})
    out = asyncio.run(check_extraction(_res(("Jeffrey", "Marta")), "Jeff", r, "I went"))
    assert out is None
    out = asyncio.run(check_extraction(_res(("Caia", "Marta")), "Jeff", r, "I went"))
    assert out == "author_absent:Jeff:1"


def test_check_extraction_resolver_error_falls_back_to_raw():
    r = _Resolver({}, boom={"Jeff"})
    out = asyncio.run(check_extraction(_res(("Jeff", "Marta")), "Jeff", r, "my day"))
    assert out is None


def test_check_extraction_no_edges_or_no_pronoun():
    r = _Resolver({})
    assert asyncio.run(check_extraction(_res(), "Jeff", r, "I went")) is None
    assert asyncio.run(check_extraction(_res(("A", "B")), "Jeff", r, "it rained")) is None


def test_check_extraction_reads_masked_text():
    """First person only inside a fenced block does not make the row first-person (#424)."""
    import asyncio
    from types import SimpleNamespace
    from pps.layers import author_guard

    class _Res:
        async def resolve(self, name, entity_type="Person"):
            return SimpleNamespace(canonical_name=name)

    rel = SimpleNamespace(source_name="Marta", target_name="The Stove")
    result = SimpleNamespace(relationships=[rel])
    fenced = "Marta\n\n```\nI trimmed the wick at dusk. My hands smelled of oil.\n```"
    assert asyncio.run(author_guard.check_extraction(result, "Jeff", _Res(), fenced)) is None
    plain = "I trimmed the wick at dusk. My hands smelled of oil."
    assert asyncio.run(author_guard.check_extraction(result, "Jeff", _Res(), plain)) is not None
