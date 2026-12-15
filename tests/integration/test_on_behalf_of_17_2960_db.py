"""§17.2960 — a service key acts on behalf of its front door's users, on real Postgres.

The OWUI pipelines reach the engine with one key; before this every OWUI account acted as that key's owner, so
ownership/RBAC (§17.810) could not tell OWUI users apart. The app here is the production auth dependency
(``app.auth.require_api_key``, the real ``api_keys`` lookup and the alembic head's ``on_behalf_of_principals``) in
front of the production workflow / jobs / whoami routers. Keys are minted with ``api_keys.add_key``; only Phase 1's
background LLM work and the Ollama model check are stubbed (they are not what this tests).
"""
from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import text

import app.auth as auth
from app.config import settings
from app.database import async_session
from app.modules import api_keys, on_behalf_of
from app.routers import auth_info, jobs, workflow

pytestmark = pytest.mark.asyncio

MASTER = "master-key-made-up-2960"
OBO = on_behalf_of.HEADER


def _app() -> FastAPI:
    app = FastAPI(dependencies=[Depends(auth.require_api_key)])
    app.include_router(workflow.router)
    app.include_router(jobs.router)
    app.include_router(auth_info.router)
    return app


async def _models_ok(overrides=None):
    return None


@pytest_asyncio.fixture
async def env(monkeypatch):
    """Multi-user mode with a made-up master key; a service key (owner tag = a unique service name, role admin so a
    header-less call keeps today's admin view) and an ordinary user key. Teardown deletes every row it made."""
    tag = uuid.uuid4().hex[:8]
    service = f"owui-2960-{tag}"
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(auth, "_RAW_KEY", MASTER)
    monkeypatch.setattr(workflow, "spawn_phase1_background", lambda *a, **kw: None)
    monkeypatch.setattr(workflow, "_require_valid_models", _models_ok)
    async with async_session() as db:
        svc_id, svc_key = await api_keys.add_key(db, label=f"obo-2960-{tag} service", owner=service, role="admin",
                                                 acts_for_users=True)
    async with async_session() as db:
        _, plain_key = await api_keys.add_key(db, label=f"obo-2960-{tag} plain", owner=f"plain-2960-{tag}",
                                              role="user")
    marker = f"on-behalf-of test idea {tag}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://obo-under-test") as c:
        yield {"c": c, "service": service, "svc_id": svc_id, "svc": svc_key, "plain": plain_key,
               "plain_owner": f"plain-2960-{tag}", "marker": marker}
    async with async_session() as db:
        await db.execute(text("DELETE FROM jobs WHERE input_text LIKE :m"), {"m": marker + "%"})
        await db.execute(text("DELETE FROM on_behalf_of_principals WHERE service = :s"), {"s": service})
        await db.execute(text("DELETE FROM api_keys WHERE label LIKE :l"), {"l": f"obo-2960-{tag}%"})
        await db.commit()


async def _start(e, key, user=None, suffix=""):
    h = {"X-API-Key": key}
    if user is not None:
        h[OBO] = user
    return await e["c"].post("/ideate/start", json={"idea": e["marker"] + suffix}, headers=h)


async def _owner(job_id: str) -> str | None:
    async with async_session() as db:
        return (await db.execute(text("SELECT owner FROM jobs WHERE id = CAST(:id AS uuid)"), {"id": job_id})).scalar()


def _h(key, user=None):
    return {"X-API-Key": key, **({OBO: user} if user is not None else {})}


async def _listed(e, key, user=None) -> set[str]:
    r = await e["c"].get("/jobs", params={"limit": 100, "q": e["marker"]}, headers=_h(key, user))
    assert r.status_code == 200, r.text
    return {j["id"] for j in r.json()["jobs"]}


async def test_two_owui_users_through_one_service_key_each_own_only_their_jobs(env):
    e = env
    a = await _start(e, e["svc"], "user-a-2960", " (a)")
    b = await _start(e, e["svc"], "user-b-2960", " (b)")
    assert (a.status_code, b.status_code) == (200, 200), (a.text, b.text)
    ja, jb = a.json()["job_id"], b.json()["job_id"]
    assert await _owner(ja) == f"{e['service']}/user-a-2960"
    assert await _owner(jb) == f"{e['service']}/user-b-2960"

    # each user sees its own job and not the other's — by id (404, not 403) and in the list
    assert (await e["c"].get(f"/jobs/{ja}", headers=_h(e["svc"], "user-a-2960"))).status_code == 200
    assert (await e["c"].get(f"/jobs/{ja}", headers=_h(e["svc"], "user-b-2960"))).status_code == 404
    assert (await e["c"].get(f"/jobs/{jb}", headers=_h(e["svc"], "user-a-2960"))).status_code == 404
    assert await _listed(e, e["svc"], "user-a-2960") == {ja}
    assert await _listed(e, e["svc"], "user-b-2960") == {jb}

    # whoami names the user AND the service key it came through; the first sight is recorded with that key
    who = (await e["c"].get("/auth/whoami", headers=_h(e["svc"], "user-a-2960"))).json()
    assert who["identity"] == f"{e['service']}/user-a-2960"
    assert who["role"] == "user" and who["is_admin"] is False       # least privilege, though the key is admin
    assert who["via_service"] == e["service"] and who["key_id"] == e["svc_id"]
    async with async_session() as db:
        rows = (await db.execute(text(
            "SELECT external_id, identity, role, first_key_id FROM on_behalf_of_principals WHERE service = :s "
            "ORDER BY external_id"), {"s": e["service"]})).mappings().all()
    assert [dict(r) for r in rows] == [
        {"external_id": "user-a-2960", "identity": None, "role": "user", "first_key_id": e["svc_id"]},
        {"external_id": "user-b-2960", "identity": None, "role": "user", "first_key_id": e["svc_id"]},
    ]


async def test_a_key_that_is_not_a_service_key_acts_as_itself(env):
    e = env
    # an ordinary user key cannot borrow another user's identity with the header
    r = await _start(e, e["plain"], "user-a-2960", " (plain)")
    assert r.status_code == 200, r.text
    assert await _owner(r.json()["job_id"]) == e["plain_owner"]
    who = (await e["c"].get("/auth/whoami", headers=_h(e["plain"], "user-a-2960"))).json()
    assert who["identity"] == e["plain_owner"] and who["via_service"] is None
    # the master key stays the admin principal (today's OWUI set-up keeps working unchanged)
    who = (await e["c"].get("/auth/whoami", headers=_h(MASTER, "user-a-2960"))).json()
    assert who["identity"] == "admin" and who["is_admin"] is True and who["via_service"] is None
    async with async_session() as db:
        n = (await db.execute(text("SELECT count(*) FROM on_behalf_of_principals WHERE service = :s"),
                              {"s": e["service"]})).scalar()
    assert n == 0      # neither provisioned a front-door user


async def test_no_header_keeps_todays_behaviour(env):
    e = env
    r = await _start(e, e["svc"], None, " (no header)")
    assert r.status_code == 200, r.text
    assert await _owner(r.json()["job_id"]) == e["service"]     # the key's own owner tag, as before
    who = (await e["c"].get("/auth/whoami", headers=_h(e["svc"]))).json()
    assert who["identity"] == e["service"] and who["is_admin"] is True and who["via_service"] is None


@pytest.mark.parametrize("bad", ["../etc", "a" * 129, "user a", "-leading-dash"])
async def test_a_service_key_with_a_malformed_user_is_refused_not_downgraded(env, bad):
    e = env
    r = await e["c"].get("/auth/whoami", headers=_h(e["svc"], bad))
    assert r.status_code == 400, r.text


async def test_only_an_explicit_mapping_makes_a_front_door_user_admin(env):
    e = env
    a = await _start(e, e["svc"], "user-a-2960", " (a)")
    ja = a.json()["job_id"]
    assert (await e["c"].get(f"/jobs/{ja}", headers=_h(e["svc"], "user-op-2960"))).status_code == 404
    async with async_session() as db:
        await on_behalf_of.map_principal(db, service=e["service"], external_id="user-op-2960", identity="admin",
                                         role="admin")
    who = (await e["c"].get("/auth/whoami", headers=_h(e["svc"], "user-op-2960"))).json()
    assert (who["identity"], who["is_admin"], who["via_service"]) == ("admin", True, e["service"])
    assert (await e["c"].get(f"/jobs/{ja}", headers=_h(e["svc"], "user-op-2960"))).status_code == 200
    # the mapping is per user: another (unmapped) user of the same service is still not admin
    assert (await e["c"].get(f"/jobs/{ja}", headers=_h(e["svc"], "user-b-2960"))).status_code == 404
