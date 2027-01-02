"""A token sent in the URL is refused everywhere and never written down.

Extracts the helpers from server_http.py by AST (importing the module needs
the whole PPS stack), the same way test_status_post_forwarding.py does.
"""
import ast
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVER_HTTP = Path(__file__).resolve().parents[1] / "docker" / "server_http.py"
WANT = {"_TOKEN_IN_URL_RE", "_redact_token_in_url", "_params_without_token",
        "_RedactTokenInAccessLog", "_refuse_token_in_url"}


@pytest.fixture(scope="module")
def ns():
    src = SERVER_HTTP.read_text()
    chunks, found = [], set()
    for n in ast.parse(src).body:
        name = getattr(n, "name", None)
        if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name):
            name = n.targets[0].id
        if name in WANT:
            chunks.append(ast.get_source_segment(src, n))
            found.add(name)
    assert found == WANT, WANT - found
    env = {
        "re": re, "logging": logging, "Request": object,
        "JSONResponse": lambda status_code, content: SimpleNamespace(
            status_code=status_code, content=content),
    }
    exec(compile("\n\n".join(chunks), str(SERVER_HTTP), "exec"), env)
    return env


SECRET = "91df1fb2-aaaa-bbbb-cccc-000000000000"


@pytest.mark.parametrize("line", [
    f"/tools/summary_stats?token={SECRET}",
    f"/tools/x?a=1&token={SECRET}&b=2",
    f"/tools/x?TOKEN={SECRET}",
    f'"POST /tools/x?token={SECRET} HTTP/1.1"',
])
def test_redact_removes_the_value(ns, line):
    out = ns["_redact_token_in_url"](line)
    assert SECRET not in out
    assert "[redacted]" in out


def test_redact_keeps_other_parameters(ns):
    out = ns["_redact_token_in_url"](f"/tools/x?a=1&token={SECRET}&b=2 HTTP/1.1")
    assert out == "/tools/x?a=1&token=[redacted]&b=2 HTTP/1.1"


def test_redact_leaves_unrelated_text_alone(ns):
    for s in ["/health", "/tools/x?limit=5", "/tools/x?mytoken=abc"]:
        assert ns["_redact_token_in_url"](s) == s


def test_params_without_token(ns):
    out = ns["_params_without_token"]({"token": SECRET, "Token": SECRET, "limit": "5"})
    assert out == {"token": "[redacted]", "Token": "[redacted]", "limit": "5"}
    assert SECRET not in str(out)


def test_access_log_filter_redacts_uvicorn_record(ns):
    # uvicorn.access logs: '%s - "%s %s HTTP/%s" %d' with the full path as an arg.
    rec = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0,
        '%s - "%s %s HTTP/%s" %d',
        ("172.18.0.1:1", "POST", f"/tools/summary_stats?token={SECRET}", "1.1", 200),
        None,
    )
    assert ns["_RedactTokenInAccessLog"]().filter(rec) is True
    text = rec.getMessage()
    assert SECRET not in text
    assert "token=[redacted]" in text
    assert text.endswith("200")


def test_access_log_filter_never_drops_a_record(ns):
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "plain", None, None)
    assert ns["_RedactTokenInAccessLog"]().filter(rec) is True
    assert rec.getMessage() == "plain"


@pytest.mark.parametrize("query,refused", [
    ({"token": "good"}, True),
    ({"Token": "good"}, True),
    ({"limit": "5"}, False),
    ({}, False),
])
def test_refusal_is_by_parameter_name(ns, query, refused):
    r = ns["_refuse_token_in_url"](SimpleNamespace(query_params=query))
    assert (r is not None) == refused
    if refused:
        assert r.status_code == 400


def test_middleware_refuses_before_calling_the_route():
    src = SERVER_HTTP.read_text()
    mw = src[src.index('"""Middleware to trace all HTTP requests'):]
    mw = mw[:mw.index("@app.get(\"/health\")")]
    assert mw.index("_refuse_token_in_url(request)") < mw.index("await call_next(request)")
    assert "_params_without_token(request.query_params)" in mw
    assert "str(dict(request.query_params))" not in mw
