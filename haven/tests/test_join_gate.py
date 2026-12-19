"""POST /api/rooms/{room_id}/join is admin only and never opens a DM.

Membership gates reading a room's history, so an open self-join would let any
logged-in user read any room whose id they hold. Runs the real FastAPI app
over ASGI against a temp SQLite DB.
"""
from __future__ import annotations

import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="haven-test-")
os.environ.setdefault("HAVEN_DB_PATH", os.path.join(_TMP, "haven.db"))

import httpx  # noqa: E402
import pytest_asyncio  # noqa: E402

from haven import server  # noqa: E402
from haven.auth import hash_token  # noqa: E402
from haven.db import HavenDB  # noqa: E402


async def _user(db, name, *, bot=False, admin=False):
    token = f"tok-{name}"
    u = await db.create_user(name, name.title(), hash_token(token), is_bot=bot)
    if admin:
        await db.set_admin(u["id"], True)
    return {**u, "h": {"Authorization": f"Bearer {token}"}}


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    db = HavenDB(tmp_path / "t.db")
    await db.initialize()
    monkeypatch.setattr(server, "db", db)

    async def capture(room_id, event):
        pass

    monkeypatch.setattr(server.manager, "broadcast_to_room", capture)

    jeff = await _user(db, "jeff", admin=True)
    member = await _user(db, "member")
    lyra = await _user(db, "lyra", bot=True)
    outsider = await _user(db, "outsider")
    room = await db.create_room("private", "Private", member["id"])
    dm = await db.find_or_create_dm(member["id"], lyra["id"])
    await db.create_message(room["id"], member["id"], "secret")

    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        yield type("Env", (), dict(
            db=db, client=client, room=room, dm=dm,
            jeff=jeff, member=member, lyra=lyra, outsider=outsider,
        ))
    await db.close()


def join(room):
    return f"/api/rooms/{room['id']}/join"


async def test_outsider_cannot_self_join_or_read(env):
    r = await env.client.post(join(env.room), headers=env.outsider["h"])
    assert r.status_code == 403
    assert not await env.db.is_room_member(env.room["id"], env.outsider["id"])
    r = await env.client.get(f"/api/rooms/{env.room['id']}/messages", headers=env.outsider["h"])
    assert r.status_code == 403


async def test_bot_cannot_self_join(env):
    r = await env.client.post(join(env.room), headers=env.lyra["h"])
    assert r.status_code == 403
    assert not await env.db.is_room_member(env.room["id"], env.lyra["id"])


async def test_unauthenticated_join_is_rejected(env):
    r = await env.client.post(join(env.room))
    assert r.status_code in (401, 403)


async def test_admin_can_join_a_room(env):
    r = await env.client.post(join(env.room), headers=env.jeff["h"])
    assert r.status_code == 200 and r.json()["joined"] is True
    assert await env.db.is_room_member(env.room["id"], env.jeff["id"])


async def test_nobody_joins_a_dm_not_even_admin(env):
    for who in (env.jeff, env.outsider):
        r = await env.client.post(join(env.dm), headers=who["h"])
        assert r.status_code == 403
        assert not await env.db.is_room_member(env.dm["id"], who["id"])


async def test_invite_by_a_member_still_works(env):
    r = await env.client.post(
        f"/api/rooms/{env.room['id']}/invite",
        headers=env.member["h"], json={"user_id": env.outsider["id"]},
    )
    assert r.status_code == 200
    assert await env.db.is_room_member(env.room["id"], env.outsider["id"])


async def test_member_cannot_invite_a_third_into_a_dm(env):
    r = await env.client.post(
        f"/api/rooms/{env.dm['id']}/invite",
        headers=env.member["h"], json={"user_id": env.outsider["id"]},
    )
    assert r.status_code == 403
    assert not await env.db.is_room_member(env.dm["id"], env.outsider["id"])
