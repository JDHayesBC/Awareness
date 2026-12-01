"""Issue #418, fault 2: the MCP proxy passes a handler's 404 detail through."""
import importlib.util
import sys
from pathlib import Path

import pytest

PPS = Path(__file__).resolve().parent.parent


@pytest.fixture
def proxy():
    spec = importlib.util.spec_from_file_location("pps_server_proxy404", PPS / "server.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pps_server_proxy404"] = mod
    spec.loader.exec_module(mod)
    return mod


class _Resp:
    ok = False

    def __init__(self, payload, text="x", json_ok=True):
        self.status_code = 404
        self._payload, self.text, self._json_ok = payload, text, json_ok

    def json(self):
        if not self._json_ok:
            raise ValueError("not json")
        return self._payload


def _run(monkeypatch, proxy, resp):
    monkeypatch.setattr(proxy.requests, "post", lambda url, json=None, timeout=None: resp)
    monkeypatch.setattr(proxy.requests, "get", lambda url, **kw: resp)
    return proxy._forward("email_sync_status", {})[0].text


def test_custom_detail_passes_through(monkeypatch, proxy):
    text = _run(monkeypatch, proxy, _Resp({"detail": "Email archive not found at /x/y.db."}))
    assert text == "email_sync_status: Email archive not found at /x/y.db."
    assert "not found on HTTP server" not in text


def test_default_detail_reads_as_missing_tool(monkeypatch, proxy):
    text = _run(monkeypatch, proxy, _Resp({"detail": "Not Found"}))
    assert text == "Tool 'email_sync_status' not found on HTTP server"


def test_non_json_body_reads_as_missing_tool(monkeypatch, proxy):
    text = _run(monkeypatch, proxy, _Resp(None, text="<html>", json_ok=False))
    assert "Tool 'email_sync_status' not found on HTTP server" == text
