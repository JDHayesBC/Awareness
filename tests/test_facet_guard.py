"""A SpouseOf edge between a facet (a persona or in-world name) and its own
person is rewritten to FacetOf. Nothing else is touched: the person's real
marriage stays SpouseOf, and so do the facet's bonds with other people."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pps"))
from layers.entity_extractor import EntityExtractor, retype_facet_edge  # noqa: E402
from layers.rich_texture_edge_types import EDGE_TYPE_MAP, EDGE_TYPES  # noqa: E402

FACETS = {"mask": "sam"}


@pytest.fixture
def extractor(tmp_path, monkeypatch):
    f = tmp_path / "facets.txt"
    f.write_text("# comment\nMask\tSam\nbroken line\nSam\tSam\n", encoding="utf-8")
    monkeypatch.setenv("PPS_FACETS_FILE", str(f))
    return EntityExtractor()


def test_facet_type_is_registered():
    assert "FacetOf" in EDGE_TYPES
    assert "FacetOf" in EDGE_TYPE_MAP[("Person", "Person")]


def test_both_directions_become_facet_to_person():
    assert retype_facet_edge("Mask", "Sam", "SpouseOf", FACETS) == ("Mask", "Sam", "FacetOf")
    assert retype_facet_edge("Sam", "Mask", "SpouseOf", FACETS) == ("Mask", "Sam", "FacetOf")


def test_real_marriage_and_facet_bonds_are_untouched():
    for edge in [("Sam", "Pat", "SpouseOf"), ("Pat", "Sam", "SpouseOf"),
                 ("Mask", "Robin", "SpouseOf"), ("Robin", "Mask", "SpouseOf"),
                 ("Mask", "Sam", "Loves"), ("Sam", "Mask", "Trusts")]:
        assert retype_facet_edge(*edge, FACETS) == edge


def test_empty_map_does_nothing():
    assert retype_facet_edge("Mask", "Sam", "SpouseOf", {}) == ("Mask", "Sam", "SpouseOf")


def test_missing_file_means_no_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("PPS_FACETS_FILE", str(tmp_path / "absent.txt"))
    assert EntityExtractor()._facets == {}


def test_guard_runs_inside_validation(extractor):
    assert extractor._facets == {"mask": "sam"}
    ents = [{"name": n, "type": "Person"} for n in ("Sam", "Mask", "Pat", "Robin")]
    rels = [
        {"source": "Sam", "target": "Mask", "type": "SpouseOf", "fact": "Sam speaks as Mask."},
        {"source": "Sam", "target": "Pat", "type": "SpouseOf", "fact": "Sam is married to Pat."},
        {"source": "Mask", "target": "Robin", "type": "SpouseOf", "fact": "Mask is bonded to Robin."},
    ]
    _, out = extractor._validate_and_build(
        {"entities": ents, "relationships": rels}, entity_name="caia")
    assert [(r.source_name, r.target_name, r.edge_type) for r in out] == [
        ("Mask", "Sam", "FacetOf"),
        ("Sam", "Pat", "SpouseOf"),
        ("Mask", "Robin", "SpouseOf"),
    ]
    assert out[0].fact_text == "Sam speaks as Mask."


def test_model_is_not_offered_the_type():
    from layers.entity_extractor import _format_edge_type_summary
    summary = _format_edge_type_summary()
    assert "FacetOf" not in summary and "SpouseOf" in summary


def test_model_written_facet_edges(extractor):
    ents = [{"name": n, "type": "Person"} for n in ("Sam", "Mask", "Robin")]
    rels = [
        {"source": "Sam", "target": "Mask", "type": "FacetOf", "fact": "Backwards."},
        {"source": "Mask", "target": "Sam", "type": "FacetOf", "fact": "Right way."},
        {"source": "Robin", "target": "Mask", "type": "FacetOf", "fact": "Not a facet pair."},
        {"source": "Mask", "target": "Robin", "type": "FacetOf", "fact": "Not a facet pair."},
    ]
    _, out = extractor._validate_and_build(
        {"entities": ents, "relationships": rels}, entity_name="caia")
    assert [(r.source_name, r.target_name, r.edge_type, r.fact_text) for r in out] == [
        ("Mask", "Sam", "FacetOf", "Backwards."),
        ("Mask", "Sam", "FacetOf", "Right way."),
    ]


def test_without_a_list_no_facet_edge_survives(tmp_path, monkeypatch):
    monkeypatch.setenv("PPS_FACETS_FILE", str(tmp_path / "absent.txt"))
    _, out = EntityExtractor()._validate_and_build(
        {"entities": [{"name": "Sam", "type": "Person"}, {"name": "Mask", "type": "Person"}],
         "relationships": [{"source": "Mask", "target": "Sam", "type": "FacetOf", "fact": "x y."}]},
        entity_name="caia")
    assert out == []
