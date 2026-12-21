"""summary_stats goes by POST (token in body); there is no GET fallback."""
import importlib.util
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "sekrit-token-value"


@pytest.fixture(scope="module")
def daemon():
    spec = importlib.util.spec_from_file_location(
        "summarize_daemon_status_post", ROOT / "scripts" / "summarize_daemon.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["summarize_daemon_status_post"] = mod
    spec.loader.exec_module(mod)
    return mod


def _client(handler, seen):
    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    return httpx.AsyncClient(transport=httpx.MockTransport(wrapped))


@pytest.mark.asyncio
async def test_post_first_token_in_body_no_query(daemon):
    seen = []
    client = _client(lambda r: httpx.Response(200, json={"unsummarized_messages": 7}), seen)
    async with client:
        assert await daemon.check_unsummarized_count(client, "http://pps", TOKEN) == 7
    assert len(seen) == 1
    req = seen[0]
    assert req.method == "POST"
    assert req.url.query == b""
    assert TOKEN not in str(req.url)
    assert TOKEN in req.content.decode()


@pytest.mark.asyncio
async def test_405_raises_and_never_sends_a_get(daemon):
    # The GET fallback put the token in the URL; removed on 2026-12-21.
    seen = []

    def handler(r):
        if r.method == "POST":
            return httpx.Response(405)
        return httpx.Response(200, json={"unsummarized_messages": 12})

    client = _client(handler, seen)
    async with client:
        with pytest.raises(httpx.HTTPStatusError):
            await daemon.check_unsummarized_count(client, "http://pps", TOKEN)
    assert [r.method for r in seen] == ["POST"]
    assert all(TOKEN not in str(r.url) for r in seen)


@pytest.mark.asyncio
async def test_500_raises_and_does_not_fall_back(daemon):
    seen = []
    client = _client(lambda r: httpx.Response(500), seen)
    async with client:
        with pytest.raises(httpx.HTTPStatusError):
            await daemon.check_unsummarized_count(client, "http://pps", TOKEN)
    assert [r.method for r in seen] == ["POST"]
