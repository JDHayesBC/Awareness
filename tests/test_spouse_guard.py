"""Marriage-edge guard (#424). SpouseOf only: the same name at both ends is
refused, a role word in a name is refused, and a listed co-wife pair is
written as CoWifeOf. Every other edge, and every other marriage, is untouched."""
import asyncio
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


def test_refusal_log_uses_the_path_the_caller_gave(tmp_path, monkeypatch):
    """The host ingest sets neither $ENTITY_PATH nor an entity name (seen live
    2026-12-23: 'no refusal log path'), so the scripts hand the layer a path."""
    monkeypatch.delenv("PPS_GRAPH_REFUSAL_LOG", raising=False)
    monkeypatch.delenv("ENTITY_PATH", raising=False)
    monkeypatch.delenv("ENTITY_NAME", raising=False)
    log = tmp_path / "graph_refusals.jsonl"
    refusal = {"reason": "cowife_unlisted", "token": None, "source": "Pat", "target": "Ana"}
    custom_graph._log_refusals([refusal], 77, None, "haven:room")  # nothing derivable: no file, no raise
    assert not log.exists()
    custom_graph._log_refusals([refusal], 77, None, "haven:room", path=str(log))
    row = json.loads(log.read_text().strip())
    assert row["source_msg_id"] == 77 and row["reason"] == "cowife_unlisted"
    layer = custom_graph.CustomGraphLayer(group_id="g", refusal_log_path=log)
    assert layer._refusal_log_path == str(log)
    assert custom_graph.CustomGraphLayer(group_id="g")._refusal_log_path is None


def test_overlapping_extractions_keep_their_own_refusals(files, monkeypatch):
    """Two extract() calls on ONE extractor, interleaved: A starts and waits
    in the model call, B runs start to finish, then A resumes. Each result
    must carry only its own refusals."""
    ex = EntityExtractor()
    ents = [{"name": n, "type": "Person"} for n in ("Sam", "Pat", "The Wives")]
    replies = {
        "A": {"entities": ents, "relationships": [
            {"source": "Sam", "target": "Sam", "type": "SpouseOf", "fact": "A1"},
            {"source": "Sam", "target": "The Wives", "type": "SpouseOf", "fact": "A2"}]},
        "B": {"entities": ents, "relationships": [
            {"source": "Pat", "target": "Pat", "type": "SpouseOf", "fact": "B1"}]},
        "C": {"entities": ents, "relationships": [
            {"source": "Sam", "target": "Pat", "type": "SpouseOf", "fact": "C1"}]},
    }
    order = []
    sentinel = ex._refusals = [{"reason": "left by an earlier caller"}]

    async def run():
        b_done, c_done = asyncio.Event(), asyncio.Event()

        async def fake_llm(prompt):
            key = next(k for k in "ABC" if f"message {k}" in prompt)
            order.append(f"start {key}")
            if key == "A":           # A parks here until B and C have finished
                await b_done.wait()
                await c_done.wait()
            order.append(f"reply {key}")
            return json.dumps(replies[key])

        monkeypatch.setattr(ex, "_call_llm", fake_llm)

        async def one(key, done=None):
            res = await ex.extract(f"message {key}", channel="terminal",
                                   speaker="Sam", entity_name="ana")
            order.append(f"done {key}")
            if done:
                done.set()
            return res

        return await asyncio.gather(one("A"), one("B", b_done), one("C", c_done))

    a, b, c = asyncio.run(run())
    # The interleaving really happened: A began first and finished last.
    assert order[0] == "start A" and order[-1] == "done A"
    assert order.index("done B") < order.index("reply A")
    assert [r["fact"] for r in a.refusals] == ["A1", "A2"]
    assert [r["reason"] for r in a.refusals] == ["same_entity", "role_word"]
    assert [r["fact"] for r in b.refusals] == ["B1"]
    assert c.refusals == [] and [r.fact_text for r in c.relationships] == ["C1"]
    assert a.refusals is not b.refusals
    # extract() neither reads nor writes the shared attribute, so there is
    # nothing for one call to overwrite. (This line fails on fb43a4c.)
    assert ex._refusals is sentinel
