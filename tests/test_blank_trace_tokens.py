import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "blank_trace_tokens", Path(__file__).resolve().parents[1] / "scripts" / "blank_trace_tokens.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

S = "91df1fb2-aaaa-bbbb-cccc-000000000000"


def test_blanks_the_tracer_shape_and_keeps_the_rest():
    row = '{"operation": "GET /tools/summary_stats", "params": "{\'limit\': \'5\', \'token\': \'%s\'}", "result": "status_200"}' % S
    out, n = mod.blank(row)
    assert n == 1 and S not in out
    assert "'limit': '5'" in out and "status_200" in out and "'token': '[redacted]'" in out


def test_blanks_other_shapes_and_case():
    for row in ['{"Token": "%s"}' % S, "x?a=1&token=%s&b=2" % S, '{\\"token\\": \\"%s\\"}' % S]:
        out, n = mod.blank(row)
        assert n == 1 and S not in out


def test_leaves_already_blank_and_unrelated_alone():
    for row in ["{'token': '[redacted]'}", "{'token': ''}", "{'mytoken': 'abc'}", "tokens: 5 used"]:
        assert mod.blank(row) == (row, 0)
