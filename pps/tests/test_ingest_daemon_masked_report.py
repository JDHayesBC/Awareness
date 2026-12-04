"""The timer's ingest script reports quoted blocks the extractor was not shown (#424).

The graph layer logs the per-row count at INFO. The ingest daemon sets its
logging level to WARNING, so that line never reaches the journal. The daemon
therefore reports the count through its own log(). These tests read the
daemon's source, because the script refuses to be imported outside the
project venv.
"""
import ast
from pathlib import Path

DAEMON = Path(__file__).resolve().parents[2] / "scripts" / "kg_ingest_daemon.py"
SOURCE = DAEMON.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _function(name):
    for node in TREE.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{name} not found in {DAEMON.name}")


def _load(log):
    """The two reporting helpers, run against a stand-in log()."""
    ns = {"log": log}
    for name in ("note_masked", "masked_summary"):
        exec(compile(ast.Module(body=[_function(name)], type_ignores=[]), str(DAEMON), "exec"), ns)
    return ns["note_masked"], ns["masked_summary"]


def test_masked_row_is_reported_with_its_row_id():
    lines = []
    note_masked, _ = _load(lines.append)
    summary = {}
    assert note_masked("asha", 4711, {"masked_blocks": 2}, summary) == 2
    assert len(lines) == 1
    assert "4711" in lines[0] and "2 quoted block" in lines[0] and "asha" in lines[0]
    assert summary == {"masked_rows": 1, "masked_blocks": 2}


def test_unmasked_row_is_quiet_and_leaves_the_summary_alone():
    lines = []
    note_masked, _ = _load(lines.append)
    for meta in ({"masked_blocks": 0}, {}, {"masked_blocks": None}):
        summary = {"processed": 3}
        assert note_masked("asha", 1, meta, summary) == 0
        assert summary == {"processed": 3}
    assert lines == []


def test_counts_add_up_over_rows():
    lines = []
    note_masked, masked_summary = _load(lines.append)
    summary = {}
    note_masked("asha", 1, {"masked_blocks": 1}, summary)
    note_masked("asha", 2, {"masked_blocks": 0}, summary)
    note_masked("asha", 3, {"masked_blocks": 3}, summary)
    assert summary == {"masked_rows": 2, "masked_blocks": 4}
    assert len(lines) == 2
    tail = masked_summary(summary)
    assert "4 quoted block" in tail and "2 row" in tail


def test_a_bad_count_never_raises():
    lines = []
    note_masked, _ = _load(lines.append)
    for bad in ("tide", object(), [1], -2):
        assert note_masked("asha", 1, {"masked_blocks": bad}, {}) == 0
    assert note_masked("asha", 1, None, {}) == 0
    assert lines == []


def test_a_failing_log_never_escapes():
    def broken(_line):
        raise OSError("kiln")

    note_masked, _ = _load(broken)
    assert note_masked("asha", 1, {"masked_blocks": 1}, {}) == 0


def test_summary_tail_is_empty_when_nothing_was_masked():
    _, masked_summary = _load(lambda _line: None)
    assert masked_summary({}) == ""
    assert masked_summary({"processed": 5, "masked_blocks": 0}) == ""


def _calls(node, name):
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name) and n.func.id == name]


def test_the_row_loop_reports_after_store_and_before_marking():
    ingest = _function("ingest_entity")
    stores = [n for n in ast.walk(ingest) if isinstance(n, ast.Call)
              and isinstance(n.func, ast.Attribute) and n.func.attr == "store"]
    notes = _calls(ingest, "note_masked")
    marks = _calls(ingest, "mark_ingested")
    assert len(stores) == 1 and len(notes) == 1 and len(marks) == 1
    assert stores[0].lineno < notes[0].lineno < marks[0].lineno
    assert [ast.unparse(a) for a in notes[0].args] == ["entity", "msg_id", "store_meta", "summary"]


def test_the_done_line_carries_the_summary_tail():
    ingest = _function("ingest_entity")
    done = [n for n in _calls(ingest, "log") if "Done:" in ast.unparse(n)]
    assert len(done) == 1
    assert "masked_summary(summary)" in ast.unparse(done[0])
