"""§17.3230–3231 — Open WebUI's own engine key in shared mode, end to end on real Postgres.

Before, while per-person workspaces were off, the pipelines reached the engine with the MASTER key. Now
``GET /frontdoor/owui/credential`` hands them their own engine-managed key (``api_keys.managed = 'owui-shared'``),
minted on the first collection. The app is the production auth dependency (``app.auth.require_api_key`` with the real
``api_keys`` lookup) in front of the production access, frontdoor and auth-info routers; the pipelines are the route
they call with their own token, and an Open WebUI user is a request carrying the collected key and the On-Behalf-Of
header the pipelines send. Every row a test makes is removed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

import app.auth as auth
from app.config import settings
from app.database import async_session
from app.modules import audit, frontdoor
from app.routers import access, auth_info
from app.routers import frontdoor as frontdoor_router

pytestmark = pytest.mark.timeout(900)

MASTER = "master-key-made-up-3230"
TOKEN = "pipelines-token-made-up-3230-abcdef"  # noqa: S105 — a made-up test value
OBO = "X-Scaffold-On-Behalf-Of"
ADMIN = {"X-API-Key": MASTER}


def _app() -> FastAPI:
    app = FastAPI(dependencies=[Depends(auth.require_api_key)])
    app.router.route_class = audit.AuditedRoute
    app.include_router(auth_info.router)
    app.include_router(access.router)
    app.include_router(frontdoor_router.router)
    return app


async def _cleanup(tag: str) -> None:
    await audit.drain()
    async with async_session() as db:
        await db.execute(text("DELETE FROM api_keys WHERE managed IN ('owui-frontdoor', 'owui-shared')"))
        await db.execute(text("DELETE FROM on_behalf_of_principals WHERE service = 'owui' AND external_id LIKE :t"),
                         {"t": f"%{tag}%"})
        await db.execute(text("SELECT set_config('scaffold.audit_sweep', 'on', true)"))
        await db.execute(text("DELETE FROM audit_events WHERE action LIKE 'frontdoor.%' OR action LIKE 'key.%' "
                              "OR route LIKE '/admin/%' OR route LIKE '/frontdoor/%' OR route LIKE '/auth/%'"))
        await db.commit()
    frontdoor._collected.update(at=None, shared=None)
    await frontdoor.per_user_on(force=True)


@pytest_asyncio.fixture
async def env(monkeypatch):
    tag = uuid.uuid4().hex[:8]
    monkeypatch.setattr(settings, "multi_user_enabled", False)     # a single-operator install
    monkeypatch.setattr(settings, "audit_enabled", True)
    monkeypatch.setattr(settings, "openwebui_pipelines_key", type(settings.scaffold_api_key)(TOKEN))
    monkeypatch.setattr(auth, "_RAW_KEY", MASTER)
    audit._success_seen.clear()
    await _cleanup(tag)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://shared-under-test") as c:
        yield {"c": c, "tag": tag}
    await _cleanup(tag)


async def _collect(c) -> httpx.Response:
    return await c.get("/frontdoor/owui/credential", headers={"Authorization": f"Bearer {TOKEN}"})


async def _live_rows(kind: str) -> list:
    async with async_session() as db:
        return (await db.execute(text(
            "SELECT id, owner, role, acts_for_users FROM api_keys WHERE managed = :m AND revoked_at IS NULL"),
            {"m": kind})).all()


async def test_shared_mode_hands_the_pipelines_their_own_revocable_key_never_the_master(env, caplog):
    c, tag = env["c"], env["tag"]
    caplog.set_level(logging.DEBUG)
    st = (await c.get("/admin/frontdoor/owui", headers=ADMIN)).json()
    assert st["mode"] == "shared" and st["shared_key_id"] is None and "never your master key" in st["summary"]

    got = await _collect(c)
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    body = got.json()
    raw = body["key"]
    assert body["mode"] == "shared" and raw.startswith("sk-scaffold-") and raw != MASTER
    assert (await _collect(c)).json() == body, "a second collection hands out the same key"
    rows = await _live_rows("owui-shared")
    assert len(rows) == 1 and (rows[0].owner, rows[0].role, rows[0].acts_for_users) == ("admin", "admin", False)

    # it acts as the operator (shared mode = everyone is you), as the master key did — with its own key id
    a, b = f"owui-a-{tag}", f"owui-b-{tag}"
    for headers in ({"X-API-Key": raw}, {"X-API-Key": raw, OBO: a}, {"X-API-Key": raw, OBO: b}):
        who = (await c.get("/auth/whoami", headers=headers)).json()
        assert (who["identity"], who["role"], who["key_id"], who["via_service"]) == ("admin", "admin", rows[0].id, None)
    # §17.3240 — shared mode working as designed is not a warning that tells the operator to change a setting
    assert "on_behalf_of_ignored" not in caplog.text
    async with async_session() as db:      # it never acts FOR a user: no front-door principal was made
        n = (await db.execute(text("SELECT count(*) FROM on_behalf_of_principals WHERE external_id LIKE :t"),
                              {"t": f"%{tag}%"})).scalar()
    assert n == 0

    st = (await c.get("/admin/frontdoor/owui", headers=ADMIN)).json()
    assert st["shared_key_id"] == rows[0].id and st["shared_key_readable"] and st["shared_key_collected_at"]
    assert "connects with its own key" in st["summary"]

    # revoked like any key (Settings › Access › Keys): stops at once; the next collection makes a new one
    r = await c.post(f"/admin/keys/{rows[0].id}/revoke", headers=ADMIN)
    assert r.status_code == 200, r.text
    await frontdoor.per_user_on(force=True)
    assert (await c.get("/auth/whoami", headers={"X-API-Key": raw})).status_code == 401
    raw2 = (await _collect(c)).json()["key"]
    assert raw2 != raw and (await c.get("/auth/whoami", headers={"X-API-Key": raw2})).json()["role"] == "admin"

    # rotate from the console: the old key stops at once
    rot = await c.post("/admin/frontdoor/owui/shared/rotate", headers=ADMIN)
    assert rot.status_code == 200, rot.text
    assert rot.json()["shared_key_id"] not in (rows[0].id, None) and rot.json()["shared_key_collected_at"] is None
    assert (await c.get("/auth/whoami", headers={"X-API-Key": raw2})).status_code == 401
    raw3 = (await _collect(c)).json()["key"]
    assert raw3 not in (raw, raw2) and (await c.get("/auth/whoami", headers={"X-API-Key": raw3})).status_code == 200
    assert len(await _live_rows("owui-shared")) == 1

    await audit.drain()
    async with async_session() as db:
        events = (await db.execute(text(
            "SELECT action, detail FROM audit_events WHERE action LIKE 'frontdoor.shared%' ORDER BY id"))).all()
        all_audit = " ".join(str(r) for r in (await db.execute(text("SELECT detail FROM audit_events"))).all())
    assert [e[0] for e in events] == ["frontdoor.shared_mint", "frontdoor.shared_mint", "frontdoor.shared_rotate"]
    details = [e[1] if not isinstance(e[1], str) else json.loads(e[1]) for e in events]
    assert set(details[2]) == {"key_id", "revoked_key_id"}
    for k in (raw, raw2, raw3, MASTER):
        assert k not in all_audit and k not in caplog.text, "a key reached the audit log or the log"


async def test_concurrent_first_collections_make_exactly_one_key(env):
    """Eight pipelines workers collecting at the same moment: one live shared key, the same one for all."""
    async def one():
        async with async_session() as db:
            return await frontdoor.credential(db)

    answers = await asyncio.gather(*(one() for _ in range(8)))
    assert {a["mode"] for a in answers} == {"shared"}
    assert len({a["key"] for a in answers}) == 1, "two collections made two keys"
    assert len(await _live_rows("owui-shared")) == 1


async def test_switching_per_user_on_and_off_swaps_the_keys_and_the_shared_key_never_acts_for_users(env):
    c, tag = env["c"], env["tag"]
    shared = (await _collect(c)).json()["key"]

    on = await c.post("/admin/frontdoor/owui/on", headers=ADMIN)
    assert on.status_code == 200 and on.json()["mode"] == "per_user" and on.json()["shared_key_id"] is None
    got = (await _collect(c)).json()
    assert got["mode"] == "per_user" and got["key"] != shared
    # the shared key was revoked with the switch: it stops at once, with or without a user named
    for headers in ({"X-API-Key": shared}, {"X-API-Key": shared, OBO: f"owui-x-{tag}"}):
        assert (await c.get("/auth/whoami", headers=headers)).status_code == 401
    # the per-user key acts for each user
    who = (await c.get("/auth/whoami", headers={"X-API-Key": got["key"], OBO: f"owui-x-{tag}"})).json()
    assert (who["identity"], who["role"]) == (f"owui/owui-x-{tag}", "user")
    # rotating the shared key while on is refused in plain words
    r = await c.post("/admin/frontdoor/owui/shared/rotate", headers=ADMIN)
    assert r.status_code == 409 and "per-person workspaces" in r.json()["detail"]

    # a shared key that is live while per-person workspaces are on (made behind the switch's back) naming a user is
    # REFUSED like the master key — never served as the admin
    async with async_session() as db:
        planted = await frontdoor._mint_shared(db, replacing=None, action="frontdoor.shared_mint")
    await frontdoor.per_user_on(force=True)
    r = await c.get("/auth/whoami", headers={"X-API-Key": planted, OBO: f"owui-x-{tag}"})
    assert r.status_code == 403 and r.json()["detail"] == frontdoor.REFUSAL
    r = await c.get("/auth/whoami", headers={"X-API-Key": MASTER, OBO: f"owui-x-{tag}"})
    assert r.status_code == 403

    off = await c.post("/admin/frontdoor/owui/off", headers=ADMIN)
    assert off.json()["mode"] == "shared"
    back = (await _collect(c)).json()
    assert back["mode"] == "shared" and back["key"] not in (got["key"], shared)
    assert (await c.get("/auth/whoami", headers={"X-API-Key": got["key"], OBO: f"owui-x-{tag}"})).status_code == 401
    who = (await c.get("/auth/whoami", headers={"X-API-Key": back["key"], OBO: f"owui-x-{tag}"})).json()
    assert (who["identity"], who["role"], who["via_service"]) == ("admin", "admin", None)


async def test_the_database_refuses_a_shared_key_that_acts_for_users(env):
    c = env["c"]
    await _collect(c)
    async with async_session() as db:
        with pytest.raises(IntegrityError):
            await db.execute(text("UPDATE api_keys SET acts_for_users = true WHERE managed = 'owui-shared'"))
            await db.commit()
        await db.rollback()
        with pytest.raises(IntegrityError):
            await db.execute(text("INSERT INTO api_keys (key_hash, label, role, managed) "
                                  "VALUES ('x3230', 'bogus kind', 'user', 'owui-everyone')"))
            await db.commit()


async def test_an_unreadable_shared_key_is_replaced_by_itself(env):
    c = env["c"]
    first = (await _collect(c)).json()["key"]
    async with async_session() as db:
        await db.execute(text("UPDATE api_keys SET secret_enc = 'not-a-fernet-token' WHERE managed = 'owui-shared' "
                              "AND revoked_at IS NULL"))
        await db.commit()
    st = (await c.get("/admin/frontdoor/owui", headers=ADMIN)).json()
    assert st["shared_key_readable"] is False
    second = (await _collect(c)).json()
    assert second["mode"] == "shared" and second["key"] != first
    assert len(await _live_rows("owui-shared")) == 1
    await frontdoor.per_user_on(force=True)
    assert (await c.get("/auth/whoami", headers={"X-API-Key": first})).status_code == 401


async def test_without_the_pipelines_token_nothing_is_handed_out(env, monkeypatch):
    c = env["c"]
    monkeypatch.setattr(settings, "openwebui_pipelines_key", type(settings.scaffold_api_key)(""))
    assert (await _collect(c)).status_code == 404
    assert await _live_rows("owui-shared") == []
    r = await c.post("/admin/frontdoor/owui/shared/rotate", headers=ADMIN)
    assert r.status_code == 409 and "OPENWEBUI_PIPELINES_KEY" in r.json()["detail"]
    st = (await c.get("/admin/frontdoor/owui", headers=ADMIN)).json()
    assert "OPENWEBUI_PIPELINES_KEY" in st["summary"]
