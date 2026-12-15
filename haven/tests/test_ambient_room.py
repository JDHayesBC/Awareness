"""The Haven bot sends the room name to PPS for the [who] gate only when the room is
all-household (#407). Exercises the real fetch_ambient_context call path."""
from __future__ import annotations

import asyncio
import inspect
import os
import sys
from pathlib import Path

os.environ.setdefault("ENTITY_NAME", "lyra")
os.environ.setdefault("ENTITY_TOKEN", "test-token")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import haven.bot as bot  # noqa: E402


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code, self._p = status, payload or {}

    def json(self):
        return self._p


def _install(monkeypatch, members, status=200, raise_members=False):
    """Fake httpx: GET .../members returns `members`; POST ambient_recall is captured."""
    calls = {"members": 0, "post": None}

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, **k):
            calls["members"] += 1
            if raise_members:
                raise RuntimeError("boom")
            return _Resp(status, {"members": members})
        async def post(self, url, json=None, **k):
            calls["post"] = json
            return _Resp(200, {"formatted_context": "ctx"})

    monkeypatch.setattr(bot.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(bot, "PPS_HTTP_URL", "http://pps.test")
    monkeypatch.delenv("HAVEN_REDACT_ALLOW_USERS", raising=False)
    monkeypatch.delenv("HAVEN_HOUSEHOLD_HUMANS", raising=False)
    monkeypatch.delenv("HAVEN_HOUSEHOLD_BOTS", raising=False)
    bot._household_cache.clear()
    bot.room_names.clear()
    return calls


def _m(*names):
    return [{"username": n} for n in names]


def fetch(room_id="rid"):
    return asyncio.run(bot.fetch_ambient_context(speakers=["Jeff"], query="hi", room_id=room_id))


def test_household_room_sends_name_through_real_call_path(monkeypatch):
    calls = _install(monkeypatch, _m("jeff", "lyra", "caia"))
    bot.room_names["rid"] = "silverglow"
    assert fetch() == "ctx"
    assert calls["post"]["room"] == "silverglow" and calls["post"]["channel"] == "haven"


def test_unknown_room_sends_empty_string(monkeypatch):
    calls = _install(monkeypatch, _m("jeff", "lyra"))
    fetch("nope")
    assert calls["post"]["room"] == "" and calls["members"] == 0


def test_no_room_id_sends_empty_string(monkeypatch):
    calls = _install(monkeypatch, _m("jeff"))
    asyncio.run(bot.fetch_ambient_context(query="hi"))
    assert calls["post"]["room"] == ""


def test_evil_guest_room_named_like_a_dm_is_not_sent(monkeypatch):
    calls = _install(monkeypatch, _m("jeff", "lyra", "evilguest"))
    bot.room_names["rid"] = "dm-jeff-evilguest"
    fetch()
    assert calls["post"]["room"] == ""


def test_membership_cases(monkeypatch):
    for members, status, boom, expect in [
        (_m("jeff", "Lyra", "CAIA"), 200, False, True),       # case-insensitive
        (_m("jeff", "lyra"), 200, False, True),
        (_m("jeff", "lyra", "night"), 200, False, False),     # outsider
        ([], 200, False, False),                              # empty member list
        (_m("jeff", "lyra"), 500, False, False),              # non-200
        (_m("jeff", "lyra"), 200, True, False),               # exception
        ([{"username": ""}], 200, False, False),              # blank username
    ]:
        _install(monkeypatch, members, status, boom)
        assert asyncio.run(bot._room_is_household("r")) is expect, (members, status, boom)


def test_empty_household_humans_is_doubt(monkeypatch):
    _install(monkeypatch, _m("jeff", "lyra"))
    monkeypatch.setenv("HAVEN_HOUSEHOLD_HUMANS", "")
    assert asyncio.run(bot._room_is_household("r")) is False


def test_redaction_allow_list_does_not_widen_household(monkeypatch):
    """The credential-redaction allow-list is a different question (review S5)."""
    _install(monkeypatch, _m("jeff", "lyra", "guest"))
    monkeypatch.setenv("HAVEN_REDACT_ALLOW_USERS", "jeff,guest")
    assert asyncio.run(bot._room_is_household("r")) is False


def test_household_bots_env(monkeypatch):
    _install(monkeypatch, _m("jeff", "lyra", "guestbot"))
    assert asyncio.run(bot._room_is_household("r")) is False
    bot._household_cache.clear()
    monkeypatch.setenv("HAVEN_HOUSEHOLD_BOTS", "lyra,guestbot")
    assert asyncio.run(bot._room_is_household("r")) is True


def test_answer_cached_per_room(monkeypatch):
    calls = _install(monkeypatch, _m("jeff", "lyra"))
    bot.room_names["rid"] = "silverglow"
    fetch(); fetch(); fetch()
    assert calls["members"] == 1


def test_process_batch_passes_room_id_to_fetch():
    src = inspect.getsource(bot._process_batch)
    assert "fetch_ambient_context(" in src and "room_id=room_id" in src


def test_process_batch_call_site_sends_the_room_id(monkeypatch):
    """The real _process_batch call site hands its room_id to fetch_ambient_context."""
    seen = {}

    class Inv:
        async def check_and_restart_if_needed(self):
            return False

        async def query(self, prompt):
            return "hello"

    async def noop(*a, **k):
        return None

    async def fake_send(room, content):
        return True

    async def fake_ambient(speakers=None, query=None, room_id=""):
        seen["room_id"] = room_id
        return ""

    monkeypatch.setattr(bot, "invoker", Inv())
    monkeypatch.setattr(bot, "send_message", fake_send)
    monkeypatch.setattr(bot, "fetch_ambient_context", fake_ambient)
    monkeypatch.setattr(bot, "JEV_ENABLED", False)
    monkeypatch.setattr(bot, "_apply_room_model", noop)
    monkeypatch.setattr(bot, "_typing_loop", noop)
    batch = {"messages": [{"username": "jeff", "content": "hi", "display_name": "Jeff"}],
             "current_wait": 0.0}
    asyncio.run(bot._process_batch("room-xyz", batch))
    assert seen["room_id"] == "room-xyz"
