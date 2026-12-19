"""§17.3180–3186 — Open WebUI per-person workspaces switched on from the console, end to end on real Postgres.

The app is the production auth dependency (``app.auth.require_api_key`` with the real ``api_keys`` lookup) in front
of the production access, frontdoor and auth-info routers (``AuditedRoute``). The pipelines' side is the route they
call, with their own token; an Open WebUI user is a request carrying the collected key and the On-Behalf-Of headers
the pipelines send (pipelines/_vendor/_valves.py ``engine_headers``). Every row a test makes is removed.
"""
from __future__ import annotations

import json
import logging
import uuid
from urllib.parse import quote

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import text

import app.auth as auth
from app.config import settings
from app.database import async_session
from app.modules import api_keys, audit, frontdoor, quotas
from app.routers import access, auth_info
from app.routers import frontdoor as frontdoor_router

pytestmark = pytest.mark.timeout(900)

MASTER = "master-key-made-up-3180"
TOKEN = "pipelines-token-made-up-3180-abcdef"  # noqa: S105 — a made-up test value
OBO, OBO_NAME = "X-Scaffold-On-Behalf-Of", "X-Scaffold-On-Behalf-Of-Name"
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
        await db.execute(text("DELETE FROM api_keys WHERE managed IN ('owui-frontdoor', 'owui-shared') "
                              "OR label LIKE :l"),
                         {"l": f"ux-3180-{tag}%"})
        await db.execute(text("DELETE FROM on_behalf_of_principals WHERE service = 'owui' AND external_id LIKE :t"),
                         {"t": f"%{tag}%"})
        await db.execute(text("DELETE FROM quota_overrides WHERE identity = '*' OR identity LIKE :t"),
                         {"t": f"%{tag}%"})
        await db.execute(text("SELECT set_config('scaffold.audit_sweep', 'on', true)"))
        await db.execute(text("DELETE FROM audit_events WHERE action LIKE 'frontdoor.%' OR target_id LIKE :t "
                              "OR route LIKE '/admin/%' OR route LIKE '/frontdoor/%'"), {"t": f"%{tag}%"})
        await db.commit()
    await frontdoor.per_user_on(force=True)
    await quotas.refresh_overrides(force=True)


@pytest_asyncio.fixture
async def env(monkeypatch):
    tag = uuid.uuid4().hex[:8]
    monkeypatch.setattr(settings, "multi_user_enabled", False)     # the managed key works without multi-user
    monkeypatch.setattr(settings, "audit_enabled", True)
    monkeypatch.setattr(settings, "openwebui_pipelines_key", type(settings.scaffold_api_key)(TOKEN))
    monkeypatch.setattr(auth, "_RAW_KEY", MASTER)
    audit._success_seen.clear()
    await _cleanup(tag)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://ux-under-test") as c:
        yield {"c": c, "tag": tag}
    await _cleanup(tag)


async def _collect(c, token: str | None = TOKEN) -> httpx.Response:
    return await c.get("/frontdoor/owui/credential",
                       headers={"Authorization": f"Bearer {token}"} if token is not None else {})


def _as(key: str, uid: str, name: str | None = None) -> dict:
    h = {"X-API-Key": key, OBO: uid}
    if name:
        h[OBO_NAME] = quote(name, safe=" <>@.-_")
    return h


async def test_one_switch_gives_each_owui_user_their_own_workspace_and_fails_closed(env, caplog):
    c, tag = env["c"], env["tag"]
    caplog.set_level(logging.DEBUG)
    a, b = f"owui-a-{tag}", f"owui-b-{tag}"

    st = (await c.get("/admin/frontdoor/owui", headers=ADMIN)).json()
    assert st["mode"] == "shared" and st["on"] is False and "Shared" in st["summary"]
    # shared: the pipelines get their own engine key (§17.3230), and the master key acting for a user is the admin
    shared = (await _collect(c)).json()
    assert shared["mode"] == "shared" and shared["key"].startswith("sk-scaffold-") and shared["key"] != MASTER
    who = (await c.get("/auth/whoami", headers=_as(MASTER, a))).json()
    assert who["identity"] == "admin" and who["is_admin"] is True

    # the pipelines' route takes only their own token
    for bad in (None, "", "wrong-token-made-up-3180", MASTER):
        assert (await _collect(c, bad)).status_code == 401, bad

    on = await c.post("/admin/frontdoor/owui/on", headers=ADMIN)
    assert on.status_code == 200, on.text
    assert on.json()["mode"] == "per_user" and on.json()["collected_at"] is None
    got = await _collect(c)
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    raw = got.json()["key"]
    assert got.json()["mode"] == "per_user" and raw.startswith("sk-scaffold-")
    st = (await c.get("/admin/frontdoor/owui", headers=ADMIN)).json()
    assert st["collected_at"] and st["key_readable"] and st["pipelines_token_configured"]

    # two OWUI users through the collected key: each their own least-privileged principal; names shown, not trusted
    wa = (await c.get("/auth/whoami", headers=_as(raw, a, "Zoë Example <zoe@lab.test>"))).json()
    wb = (await c.get("/auth/whoami", headers=_as(raw, b, "Bo"))).json()
    assert (wa["identity"], wa["role"], wb["identity"], wb["role"]) == (f"owui/{a}", "user", f"owui/{b}", "user")
    people = {d["external_id"]: d for d in (await c.get("/admin/delegates", headers=ADMIN)).json()
              if d["service"] == "owui"}
    assert people[a]["display_name"] == "Zoë Example <zoe@lab.test>" and people[b]["display_name"] == "Bo"
    assert people[a]["last_seen_at"] and people[a]["acts_as"] == f"owui/{a}"

    # fail closed: the master key (the pipelines' fallback) or an ordinary key naming a user is refused, not the admin
    r = await c.get("/auth/whoami", headers=_as(MASTER, a))
    assert r.status_code == 403 and r.json()["detail"] == frontdoor.REFUSAL
    async with async_session() as db:
        _, plain = await api_keys.add_key(db, label=f"ux-3180-{tag} plain", owner=f"carol-{tag}", role="user")
    assert (await c.get("/auth/whoami", headers={"X-API-Key": plain})).status_code == 401   # multi-user is off

    # "This is me": the operator's own OWUI account acts as the caller (admin) — b stays a user
    me = await c.post("/admin/delegates/this-is-me", headers=ADMIN, json={"service": "owui", "external_id": a})
    assert me.status_code == 200 and me.json()["acts_as"] == "admin" and me.json()["role"] == "admin"
    wa = (await c.get("/auth/whoami", headers=_as(raw, a))).json()
    wb = (await c.get("/auth/whoami", headers=_as(raw, b))).json()
    assert (wa["identity"], wa["is_admin"], wb["identity"], wb["is_admin"]) == ("admin", True, f"owui/{b}", False)
    assert (await c.get("/admin/frontdoor/owui", headers=ADMIN)).json()["admins"] == 1

    # rotate: a new key, the old one stops at once, the pipelines collect the new one
    rot = (await c.post("/admin/frontdoor/owui/on", headers=ADMIN)).json()
    assert rot["key_id"] != st["key_id"]
    assert (await c.get("/auth/whoami", headers=_as(raw, b))).status_code == 401
    raw2 = (await _collect(c)).json()["key"]
    assert raw2 != raw and (await c.get("/auth/whoami", headers=_as(raw2, b))).json()["identity"] == f"owui/{b}"

    # off: the previous behaviour — shared, the master key is the admin again; the users keep their rows
    off = (await c.post("/admin/frontdoor/owui/off", headers=ADMIN)).json()
    assert off["mode"] == "shared" and off["people"] >= 2
    back = (await _collect(c)).json()
    assert back["mode"] == "shared" and back["key"] not in (raw2, shared["key"])   # a new shared key (§17.3230)
    assert (await c.get("/auth/whoami", headers=_as(raw2, b))).status_code == 401
    assert (await c.get("/auth/whoami", headers=_as(MASTER, b))).json()["identity"] == "admin"

    # every switch is on the record, with key ids — never a key
    await audit.drain()
    async with async_session() as db:
        rows = (await db.execute(text(
            "SELECT action, actor, detail FROM audit_events WHERE action LIKE 'frontdoor.%' ORDER BY id"))).all()
        texts = [str(r[0]) + json.dumps(r[2] if not isinstance(r[2], str) else json.loads(r[2])) for r in rows]
        all_audit = " ".join(str(r) for r in (await db.execute(text("SELECT detail FROM audit_events"))).all())
    assert [r[0] for r in rows] == ["frontdoor.shared_mint", "frontdoor.on", "frontdoor.rotate", "frontdoor.off",
                                    "frontdoor.shared_mint"], texts
    assert all(r[1] == "admin" for r in rows if r[0] != "frontdoor.shared_mint")   # the pipelines collected those
    assert raw not in all_audit and raw2 not in all_audit
    assert raw not in caplog.text and raw2 not in caplog.text, "a managed key reached the log"


async def test_the_switch_is_closed_without_the_pipelines_token_and_says_why(env, monkeypatch):
    c = env["c"]
    monkeypatch.setattr(settings, "openwebui_pipelines_key", type(settings.scaffold_api_key)(""))
    assert (await _collect(c)).status_code == 404
    r = await c.post("/admin/frontdoor/owui/on", headers=ADMIN)
    assert r.status_code == 409 and "OPENWEBUI_PIPELINES_KEY" in r.json()["detail"] and "make deploy" in r.json()["detail"]
    assert (await c.get("/admin/frontdoor/owui", headers=ADMIN)).json()["on"] is False
    # a user-role principal cannot flip it at all
    async with async_session() as db:
        _, user_key = await api_keys.add_key(db, label=f"ux-3180-{env['tag']} user", owner=f"dan-{env['tag']}")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    for path in ("/admin/frontdoor/owui/on", "/admin/frontdoor/owui/off"):
        assert (await c.post(path, headers={"X-API-Key": user_key})).status_code == 403


async def test_defaults_for_everyone_are_set_from_the_console_and_apply_to_owui_users(env):
    c, tag = env["c"], env["tag"]
    q = (await c.get("/admin/quotas", headers=ADMIN)).json()
    assert q["everyone"] == {} and q["defaults"] == q["builtin_defaults"]
    r = await c.post("/admin/quotas/set", headers=ADMIN, json={"identity": "*", "limits": {"jobs_per_day": 3,
                                                                                            "research_per_day": 0}})
    assert r.status_code == 200, r.text
    await c.post("/admin/quotas/set", headers=ADMIN, json={"identity": f"owui/own-{tag}", "limits": {"jobs_per_day": 7}})
    q = (await c.get("/admin/quotas", headers=ADMIN)).json()
    assert q["everyone"] == {"jobs_per_day": 3, "research_per_day": 0}
    assert q["defaults"]["jobs_per_day"] == 3 and q["defaults"]["research_per_day"] == 0
    assert q["defaults"]["concurrent_jobs"] == q["builtin_defaults"]["concurrent_jobs"]
    assert [o["identity"] for o in q["overrides"]] == [f"owui/own-{tag}"], "the everyone row is not a person"
    from app.authz import Principal
    assert quotas.limits_for(Principal(f"owui/x-{tag}"))["jobs_per_day"] == 3        # the everyone row
    assert quotas.limits_for(Principal(f"owui/own-{tag}"))["jobs_per_day"] == 7      # their own row wins
    assert set(quotas.limits_for(Principal("admin", role="admin")).values()) == {0.0}  # admins stay unlimited
