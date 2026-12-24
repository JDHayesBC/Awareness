"""Marriage-edge guard (#424). SpouseOf only: the same name at both ends is
refused, a role word in a name is refused, and a listed co-wife pair is
written as CoWifeOf. Every other edge, and every other marriage, is untouched."""
import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pps"))
from layers import custom_graph  # noqa: E402
from layers.entity_extractor import (  # noqa: E402
    EntityExtractor, _format_edge_type_summary, _load_cowives, _load_role_words,
    _ROLE_WORDS_BUILTIN, guard_spouse_edge,
)
from layers.rich_texture_edge_types import EDGE_TYPE_MAP, EDGE_TYPES  # noqa: E402

COWIVES = frozenset({frozenset(("ana", "bea"))})


def g(s, t, e, cowives=COWIVES):
    return guard_spouse_edge(s, t, e, cowives)


@pytest.fixture
def files(tmp_path, monkeypatch):
    cw = tmp_path / "cowives.txt"
    cw.write_text("# comment\nAna\tBea\nbroken line\nAna\tAna\n", encoding="utf-8")
    monkeypatch.setenv("PPS_COWIVES_FILE", str(cw))
    monkeypatch.setenv("PPS_ROLE_WORDS_FILE", str(tmp_path / "no_role_words.txt"))
    monkeypatch.setenv("PPS_FACETS_FILE", str(tmp_path / "no_facets.txt"))
    return tmp_path


def build(extractor, names, rels):
    ents = [{"name": n, "type": "Person"} for n in names]
    _, out = extractor._validate_and_build(
        {"entities": ents, "relationships": rels}, entity_name="ana")
    return [(r.source_name, r.target_name, r.edge_type, r.fact_text) for r in out]


def test_type_is_registered_and_never_offered():
    assert "CoWifeOf" in EDGE_TYPES
    assert "CoWifeOf" in EDGE_TYPE_MAP[("Person", "Person")]
    summary = _format_edge_type_summary()
    assert "CoWifeOf" not in summary and "FacetOf" not in summary and "SpouseOf" in summary


# Case 1: an ordinary marriage passes through untouched.
def test_ordinary_marriage_is_untouched():
    for edge in [("Sam", "Pat", "SpouseOf"), ("Pat", "Sam", "SpouseOf"),
                 ("Sam", "Ana", "SpouseOf"), ("Bea", "Sam", "SpouseOf")]:
        assert g(*edge) == (*edge, None)


# Case 2: the same name at both ends is refused, whatever the case or spacing.
def test_same_entity_is_refused():
    for s, t in [("Sam", "Sam"), ("Sam", "sam"), (" Sam ", "SAM")]:
        *_, refusal = g(s, t, "SpouseOf")
        assert refusal == {"reason": "same_entity", "token": None}


def test_self_loops_of_other_types_are_kept():
    for e in ("Loves", "Trusts", "CollaboratesWith"):
        assert g("Sam", "Sam", e) == ("Sam", "Sam", e, None)


def test_role_word_is_refused_as_a_whole_token():
    for name, tok in [("The Wives", "wives"), ("The Wife", "wife"), ("Wives", "wives"),
                      ("The Sister-wife", "wife"), ("Entity's Wife", "wife"),
                      ("Three Wives", "wives"), ("The Other Wife", "wife"),
                      ("Her Husband", "husband"), ("My Spouse", "spouse")]:
        assert g("Sam", name, "SpouseOf")[3] == {"reason": "role_word", "token": tok}
        assert g(name, "Sam", "SpouseOf")[3] == {"reason": "role_word", "token": tok}


def test_role_word_inside_a_longer_word_passes():
    for name in ("Wifey", "Midwife Jo", "Pat Goodwife", "Housewifely", "Husbandry Bob"):
        assert g("Sam", name, "SpouseOf") == ("Sam", name, "SpouseOf", None)


def test_role_word_on_other_edge_types_is_not_checked():
    assert g("Sam", "The Wives", "Loves") == ("Sam", "The Wives", "Loves", None)


# Case 4: a listed pair becomes CoWifeOf, direction kept.
def test_listed_pair_becomes_cowife_both_directions():
    assert g("Ana", "Bea", "SpouseOf") == ("Ana", "Bea", "CoWifeOf", None)
    assert g("bea", " ANA", "SpouseOf") == ("bea", " ANA", "CoWifeOf", None)


def test_listed_pair_other_types_untouched():
    for e in ("Loves", "SiblingOf", "Trusts"):
        assert g("Ana", "Bea", e) == ("Ana", "Bea", e, None)


def test_model_written_cowife_kept_only_for_a_listed_pair():
    assert g("Ana", "Bea", "CoWifeOf") == ("Ana", "Bea", "CoWifeOf", None)
    assert g("Ana", "Pat", "CoWifeOf")[3] == {"reason": "cowife_unlisted", "token": None}
    assert g("Ana", "Ana", "CoWifeOf")[3] == {"reason": "cowife_unlisted", "token": None}


def test_loaders(files, tmp_path, monkeypatch):
    assert _load_cowives() == COWIVES
    assert _load_role_words() == _ROLE_WORDS_BUILTIN
    rw = tmp_path / "rw.txt"
    rw.write_text("# extra\nConsort\nnot a word!\n\n", encoding="utf-8")
    monkeypatch.setenv("PPS_ROLE_WORDS_FILE", str(rw))
    assert _load_role_words() == _ROLE_WORDS_BUILTIN | {"consort"}


# Case 3: with the co-wife file gone, the pair passes as SpouseOf and one
# warning says so. The other two checks do not depend on any file.
def test_missing_cowife_file(files, monkeypatch, caplog):
    monkeypatch.setenv("PPS_COWIVES_FILE", str(files / "absent.txt"))
    with caplog.at_level(logging.WARNING, logger="layers.entity_extractor"):
        ex = EntityExtractor()
    loud = [r for r in caplog.records if "co-wife file" in r.getMessage()]
    assert len(loud) == 1 and "absent.txt" in loud[0].getMessage()
    assert ex._cowives == frozenset()
    out = build(ex, ["Ana", "Bea", "Sam"], [
        {"source": "Ana", "target": "Bea", "type": "SpouseOf", "fact": "Ana calls Bea her sister-wife."},
        {"source": "Sam", "target": "Sam", "type": "SpouseOf", "fact": "Sam is married."},
        {"source": "Sam", "target": "The Wives", "type": "SpouseOf", "fact": "Sam loves the wives."},
    ])
    assert out == [("Ana", "Bea", "SpouseOf", "Ana calls Bea her sister-wife.")]
    assert [r["reason"] for r in ex._refusals] == ["same_entity", "role_word"]


def test_guard_runs_inside_validation(files, caplog):
    ex = EntityExtractor()
    rels = [
        {"source": "Ana", "target": "Bea", "type": "SpouseOf", "fact": "Ana calls Bea her sister-wife."},
        {"source": "Sam", "target": "Pat", "type": "SpouseOf", "fact": "Sam is married to Pat."},
        {"source": "sam", "target": "Sam", "type": "SpouseOf", "fact": "Sam is married."},
        {"source": "Sam", "target": "the other wife", "type": "SpouseOf", "fact": "Sam's other wife."},
        {"source": "Sam", "target": "Sam", "type": "Trusts", "fact": "Sam trusts himself."},
        {"source": "Sam", "target": "Ana", "type": "SpouseOf", "fact": "Sam is married to Ana."},
    ]
    with caplog.at_level(logging.WARNING, logger="layers.entity_extractor"):
        out = build(ex, ["Ana", "Bea", "Sam", "Pat", "The Other Wife"], rels)
    assert out == [
        ("Ana", "Bea", "CoWifeOf", "Ana calls Bea her sister-wife."),
        ("Sam", "Pat", "SpouseOf", "Sam is married to Pat."),
        ("Sam", "Sam", "Trusts", "Sam trusts himself."),
        ("Sam", "Ana", "SpouseOf", "Sam is married to Ana."),
    ]
    assert ex._refusals == [
        {"reason": "same_entity", "token": None, "source": "Sam", "target": "Sam",
         "raw_source": "sam", "raw_target": "Sam", "edge_type": "SpouseOf", "fact": "Sam is married."},
        {"reason": "role_word", "token": "wife", "source": "Sam", "target": "The Other Wife",
         "raw_source": "Sam", "raw_target": "the other wife", "edge_type": "SpouseOf",
         "fact": "Sam's other wife."},
    ]
    assert sum("SPOUSE GUARD refused" in r.getMessage() for r in caplog.records) == 2
    # A second call starts with an empty list.
    build(ex, ["Sam", "Pat"], [rels[1]])
    assert ex._refusals == []


def test_refusal_log_carries_the_row_id(tmp_path, monkeypatch):
    log = tmp_path / "refusals.jsonl"
    monkeypatch.setenv("PPS_GRAPH_REFUSAL_LOG", str(log))
    refusal = {"reason": "role_word", "token": "wife", "source": "Sam", "target": "The Other Wife",
               "raw_source": "Sam", "raw_target": "the other wife", "edge_type": "SpouseOf", "fact": "f"}
    custom_graph._log_refusals([refusal, refusal], 4242, "ana", "haven:room")
    custom_graph._log_refusals([], 4243, "ana", "haven:room")
    custom_graph._log_refusals(None, 4243, "ana", "haven:room")
    lines = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    assert lines[0]["source_msg_id"] == 4242 and lines[0]["token"] == "wife"
    assert lines[0]["raw_target"] == "the other wife" and lines[0]["channel"] == "haven:room"


def test_refusal_log_path_and_failure_never_raise(tmp_path, monkeypatch):
    monkeypatch.delenv("PPS_GRAPH_REFUSAL_LOG", raising=False)
    ent = tmp_path / "ent"
    (ent / "data").mkdir(parents=True)
    monkeypatch.setenv("ENTITY_PATH", str(ent))
    assert custom_graph._refusal_log_path("ana") == str(ent / "data" / "graph_refusals.jsonl")
    monkeypatch.setenv("ENTITY_PATH", str(tmp_path / "nowhere"))
    monkeypatch.delenv("ENTITY_NAME", raising=False)
    assert custom_graph._refusal_log_path("no-such-entity-here") is None
    assert custom_graph._refusal_log_path("../../etc") is None
    custom_graph._log_refusals([{"reason": "x"}], 1, "no-such-entity-here", "c")  # no path: no raise
    monkeypatch.setenv("PPS_GRAPH_REFUSAL_LOG", str(tmp_path / "missing_dir" / "x.jsonl"))
    custom_graph._log_refusals([{"reason": "x"}], 1, "ana", "c")  # unwritable: no raise
