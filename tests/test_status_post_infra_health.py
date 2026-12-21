"""infra_health summary_stats: POST only, token in the body; stdlib urllib faked."""
import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "sekrit-token-value"


@pytest.fixture(scope="module")
def ih():
    spec = importlib.util.spec_from_file_location(
        "infra_health_status_post", ROOT / "scripts" / "infra_health.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["infra_health_status_post"] = mod
    spec.loader.exec_module(mod)
    return mod


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(url, code):
    return urllib.error.HTTPError(url, code, "x", {}, io.BytesIO(b""))


def _install(monkeypatch, ih, responder):
    calls = []

    def fake_urlopen(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        method = "GET" if isinstance(req, str) else req.get_method()
        body = None if isinstance(req, str) else req.data
        calls.append((method, url, body))
        return responder(method, url)

    monkeypatch.setattr(ih.urllib.request, "urlopen", fake_urlopen)
    return calls


def test_post_first_token_in_body_no_query(monkeypatch, ih):
    calls = _install(monkeypatch, ih, lambda m, u: _Resp({"unsummarized_messages": 3}))
    assert ih._summary_stats("http://h", TOKEN) == {"unsummarized_messages": 3}
    assert len(calls) == 1
    method, url, body = calls[0]
    assert method == "POST" and "?" not in url and TOKEN not in url
    assert json.loads(body) == {"token": TOKEN}


def test_405_returns_none_and_never_sends_a_get(monkeypatch, ih):
    # The GET fallback put the token in the URL; removed on 2026-12-21.
    def responder(m, u):
        if m == "POST":
            raise _http_error(u, 405)
        return _Resp({"unsummarized_messages": 9})

    calls = _install(monkeypatch, ih, responder)
    assert ih._summary_stats("http://h", TOKEN) is None
    assert [c[0] for c in calls] == ["POST"]
    assert all(TOKEN not in c[1] for c in calls)


def test_500_returns_none_and_does_not_fall_back(monkeypatch, ih):
    def responder(m, u):
        raise _http_error(u, 500)

    calls = _install(monkeypatch, ih, responder)
    assert ih._summary_stats("http://h", TOKEN) is None
    assert [c[0] for c in calls] == ["POST"]
