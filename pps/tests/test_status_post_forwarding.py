"""summary_stats / graphiti_ingestion_stats: token travels in a POST body.

Covers the MCP stdio proxy (pps/server.py `_forward`) with a fake `requests`,
and the HTTP server's shared GET/POST helpers (extracted by source, because
importing server_http.py needs the whole PPS stack).
"""
import ast
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PPS = Path(__file__).resolve().parent.parent
SERVER_HTTP = PPS / "docker" / "server_http.py"
TOKEN = "sekrit-token-value"
TOOLS = ["summary_stats", "graphiti_ingestion_stats"]


# ---------------------------------------------------------------- MCP proxy

@pytest.fixture
def proxy():
    spec = importlib.util.spec_from_file_location("pps_server_status_post", PPS / "server.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pps_server_status_post"] = mod
    spec.loader.exec_module(mod)
    for t in TOOLS:
        mod._TOOL_SCHEMAS[t] = {"properties": {"token": {}}}
    mod.ENTITY_TOKEN = TOKEN
    return mod


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.ok = status < 400
        self.text = str(payload)

    def json(self):
        return self._payload


def _fake_requests(monkeypatch, proxy, post_status, get_status=200):
    calls = []

    def post(url, json=None, timeout=None):
        calls.append(("POST", url, json, None))
        return _Resp(post_status, {"unsummarized_messages": 4})

    def get(url, params=None, timeout=None):
        calls.append(("GET", url, None, params))
        return _Resp(get_status, {"unsummarized_messages": 4})

    monkeypatch.setattr(proxy.requests, "post", post)
    monkeypatch.setattr(proxy.requests, "get", get)
    return calls


@pytest.mark.parametrize("tool", TOOLS)
def test_proxy_posts_token_in_body(monkeypatch, proxy, tool):
    calls = _fake_requests(monkeypatch, proxy, 200)
    out = proxy._forward(tool, {})
    assert "unsummarized_messages" in out[0].text
    assert [c[0] for c in calls] == ["POST"]
    assert "?" not in calls[0][1]
    assert calls[0][2] == {"token": TOKEN}


@pytest.mark.parametrize("tool", TOOLS)
def test_proxy_405_retries_once_with_get(monkeypatch, proxy, tool):
    calls = _fake_requests(monkeypatch, proxy, 405)
    out = proxy._forward(tool, {})
    assert "unsummarized_messages" in out[0].text
    assert [c[0] for c in calls] == ["POST", "GET"]
    # The fallback is the old behaviour exactly: a plain GET. The proxy never
    # sent a token in the URL before, and the fallback must not start.
    assert calls[1][3] is None
    assert "?" not in calls[1][1] and TOKEN not in calls[1][1]


@pytest.mark.parametrize("tool", TOOLS)
def test_proxy_500_does_not_fall_back(monkeypatch, proxy, tool):
    calls = _fake_requests(monkeypatch, proxy, 500)
    out = proxy._forward(tool, {})
    assert "500" in out[0].text
    assert [c[0] for c in calls] == ["POST"]


def test_pps_health_stays_get(monkeypatch, proxy):
    calls = _fake_requests(monkeypatch, proxy, 200)
    proxy._forward("pps_health", {})
    assert [c[0] for c in calls] == ["GET"]


# ------------------------------------------------- server_http shared helpers

@pytest.fixture
def http_ns():
    src = SERVER_HTTP.read_text()
    tree = ast.parse(src)
    want = {"_summary_stats_response", "_graphiti_ingestion_stats_response",
            "summary_stats", "summary_stats_post",
            "graphiti_ingestion_stats", "graphiti_ingestion_stats_post"}
    chunks, found = [], set()
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in want:
            chunks.append(ast.get_source_segment(src, n))
            found.add(n.name)
    assert found == want, want - found
    # The request model, extracted too so POST takes the real TokenOnlyRequest.
    from pydantic import BaseModel

    class TokenOnlyRequest(BaseModel):
        token: str = ""

    auth_calls = []

    def check_auth(token, entity_token, master_token, name, tool):
        auth_calls.append((token, tool))
        return None if token == "good" else "bad token"

    layer = SimpleNamespace(
        count_unsummarized_messages=lambda: 60,
        get_recent_summaries=lambda n: [{"created_at": "2026-01-01T00:00:00"}],
        count_uningested_to_graphiti=lambda: 5,
    )
    ns = {
        "TokenOnlyRequest": TokenOnlyRequest,
        "check_auth": check_auth,
        "ENTITY_TOKEN": "e", "MASTER_TOKEN": "m", "ENTITY_NAME": "n",
        "message_summaries": layer,
        "_utc": lambda v: v,
        "JSONResponse": lambda status_code, content: SimpleNamespace(
            status_code=status_code, content=content),
        # Routes are decorated in the real file; extraction drops decorators.
    }
    exec(compile("\n\n".join(chunks), str(SERVER_HTTP), "exec"), ns)
    ns["_auth_calls"] = auth_calls
    return ns


@pytest.mark.asyncio
@pytest.mark.parametrize("get_name,post_name", [
    ("summary_stats", "summary_stats_post"),
    ("graphiti_ingestion_stats", "graphiti_ingestion_stats_post"),
])
async def test_get_and_post_return_same_payload(http_ns, get_name, post_name):
    via_get = await http_ns[get_name](token="good")
    via_post = await http_ns[post_name](http_ns["TokenOnlyRequest"](token="good"))
    assert via_get == via_post
    assert isinstance(via_get, dict)


@pytest.mark.asyncio
@pytest.mark.parametrize("get_name,post_name", [
    ("summary_stats", "summary_stats_post"),
    ("graphiti_ingestion_stats", "graphiti_ingestion_stats_post"),
])
async def test_get_and_post_both_403_on_bad_token(http_ns, get_name, post_name):
    r1 = await http_ns[get_name](token="nope")
    r2 = await http_ns[post_name](http_ns["TokenOnlyRequest"](token="nope"))
    assert r1.status_code == r2.status_code == 403
    assert r1.content == r2.content


def test_routes_are_registered_for_both_methods():
    src = SERVER_HTTP.read_text()
    for tool in TOOLS:
        assert f'@app.get("/tools/{tool}")' in src
        assert f'@app.post("/tools/{tool}")' in src
