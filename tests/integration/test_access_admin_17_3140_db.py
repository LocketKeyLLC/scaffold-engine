"""§17.3140 — Access administration over HTTP (app/routers/access.py) end to end, on real Postgres.

The app is the production auth dependency (``app.auth.require_api_key`` with the real ``api_keys`` lookup) in front
of the production access, auth-info and audit routers, all ``AuditedRoute``. Keys are minted with the real
``api_keys.add_key``, SSO sessions opened with the real ``sso.open_session``; keyctl's own async handlers run for
the CLI/API parity checks. Every row a test makes is deleted by the fixture (audit rows via the sweep's switch).
"""
from __future__ import annotations

import json
import uuid

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import text

import app.auth as auth
from app.config import settings
from app.database import async_session
from app.modules import api_keys, audit, quotas, sso
from app.routers import access, auth_info
from app.routers import audit as audit_router
from scripts import keyctl

pytestmark = pytest.mark.timeout(900)

MASTER = "master-key-made-up-3140"
ISSUER = "https://idp.access-3140.test/realms/engine"


def _app() -> FastAPI:
    app = FastAPI(dependencies=[Depends(auth.require_api_key)])
    app.router.route_class = audit.AuditedRoute
    app.include_router(auth_info.router)
    app.include_router(audit_router.router)
    app.include_router(access.router)
    return app


async def _q(sql: str, params: dict) -> list[dict]:
    await audit.drain()
    async with async_session() as db:
        return [dict(r) for r in (await db.execute(text(sql), params)).mappings().all()]


@pytest_asyncio.fixture
async def env(monkeypatch):
    tag = uuid.uuid4().hex[:8]
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "audit_enabled", True)
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(auth, "_RAW_KEY", MASTER)
    monkeypatch.setattr(quotas, "_overrides_at", 0.0)
    audit._success_seen.clear()
    async with async_session() as db:
        _, user_key = await api_keys.add_key(db, label=f"access-3140-{tag} user", owner=f"carol-{tag}", role="user")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://access-under-test") as c:
        yield {"c": c, "tag": tag, "user_key": user_key}
    await audit.drain()
    async with async_session() as db:
        await db.execute(text("DELETE FROM api_keys WHERE label LIKE :l"), {"l": f"access-3140-{tag}%"})
        await db.execute(text("DELETE FROM on_behalf_of_principals WHERE service LIKE :s"), {"s": f"%{tag}%"})
        await db.execute(text("DELETE FROM sso_sessions WHERE issuer = :i AND subject LIKE :s"),
                         {"i": ISSUER, "s": f"%{tag}%"})
        await db.execute(text("DELETE FROM sso_principals WHERE issuer = :i AND subject LIKE :s"),
                         {"i": ISSUER, "s": f"%{tag}%"})
        await db.execute(text("DELETE FROM quota_overrides WHERE identity LIKE :s"), {"s": f"%{tag}%"})
        await db.execute(text("SELECT set_config('scaffold.audit_sweep', 'on', true)"))
        await db.execute(text("DELETE FROM audit_events WHERE actor LIKE :t OR target_id LIKE :t "
                              "OR detail::text LIKE :t OR route LIKE '/admin/%'"), {"t": f"%{tag}%"})
        await db.commit()
    await quotas.refresh_overrides(force=True)


ADMIN = {"X-API-Key": MASTER}


async def test_a_user_principal_is_refused_every_access_route_and_the_refusal_is_on_record(env):
    c, h = env["c"], {"X-API-Key": env["user_key"]}
    reads = ["/admin/keys", "/admin/delegates", "/admin/sso/subjects", "/admin/quotas",
             f"/admin/quotas/usage?identity=carol-{env['tag']}"]
    writes = [("/admin/keys", {"label": f"access-3140-{env['tag']} sneaky", "role": "admin"}),
              ("/admin/keys/1/revoke", None),
              ("/admin/delegates/map", {"service": f"svc-{env['tag']}", "external_id": "u1", "role": "admin"}),
              ("/admin/sso/subjects/map", {"subject": f"s-{env['tag']}", "role": "admin"}),
              ("/admin/sso/subjects/revoke", {"subject": f"s-{env['tag']}"}),
              ("/admin/quotas/set", {"identity": f"carol-{env['tag']}", "limits": {"jobs_per_day": 0}}),
              ("/admin/quotas/clear", {"identity": f"carol-{env['tag']}"})]
    for path in reads:
        assert (await c.get(path, headers=h)).status_code == 403, path
    for path, body in writes:
        assert (await c.post(path, json=body, headers=h)).status_code == 403, path
    # nothing was written by the refused calls
    assert await _q("SELECT id FROM api_keys WHERE label = :l", {"l": f"access-3140-{env['tag']} sneaky"}) == []
    assert await _q("SELECT 1 FROM quota_overrides WHERE identity = :i", {"i": f"carol-{env['tag']}"}) == []
    denied = await _q("SELECT route FROM audit_events WHERE actor = :a AND outcome = 'denied' AND route LIKE "
                      "'/admin/%'", {"a": f"carol-{env['tag']}"})
    assert sorted(r["route"] for r in denied) == sorted([
        "/admin/keys", "/admin/keys/{key_id}/revoke", "/admin/delegates/map", "/admin/sso/subjects/map",
        "/admin/sso/subjects/revoke", "/admin/quotas/set", "/admin/quotas/clear"])


async def test_a_minted_key_is_returned_once_works_and_is_never_readable_again(env):
    c, tag = env["c"], env["tag"]
    r = await c.post("/admin/keys", json={"label": f"  access-3140-{tag} dana laptop ", "owner": f"dana-{tag}",
                                          "role": "user"}, headers=ADMIN)
    assert r.status_code == 201, r.text
    assert r.headers["cache-control"] == "no-store"
    minted = r.json()
    raw, key_id = minted["raw_key"], minted["id"]
    assert raw.startswith("sk-scaffold-") and minted["label"] == f"access-3140-{tag} dana laptop"
    assert minted["owner"] == f"dana-{tag}" and minted["role"] == "user" and minted["acts_for_users"] is False

    who = await c.get("/auth/whoami", headers={"X-API-Key": raw})
    assert who.status_code == 200 and who.json()["identity"] == f"dana-{tag}"

    listed = (await c.get("/admin/keys", headers=ADMIN)).json()
    mine = [k for k in listed if k["id"] == key_id]
    assert len(mine) == 1 and "raw_key" not in mine[0] and "key_hash" not in mine[0]
    assert raw not in json.dumps(listed) and api_keys.hash_key(raw) not in json.dumps(listed)

    # the raw key reaches no audit row (domain event or request row)
    rows = await _q("SELECT * FROM audit_events WHERE target_id = :k OR detail::text LIKE :t OR route = '/admin/keys'",
                    {"k": str(key_id), "t": f"%{tag}%"})
    assert any(x["action"] == "key.mint" and x["actor"] == "admin" for x in rows), rows
    assert any(x["action"] == "http:POST /admin/keys" and x["outcome"] == "ok" and x["status_code"] == 201
               for x in rows), rows
    assert raw not in json.dumps(rows, default=str)

    rv = await c.post(f"/admin/keys/{key_id}/revoke", headers=ADMIN)
    assert rv.status_code == 200 and rv.json() == {"revoked": 1}
    assert (await c.get("/auth/whoami", headers={"X-API-Key": raw})).status_code == 401
    again = await c.post(f"/admin/keys/{key_id}/revoke", headers=ADMIN)
    assert again.status_code == 404
    revokes = await _q("SELECT outcome FROM audit_events WHERE action = 'key.revoke' AND target_id = :k ORDER BY id",
                       {"k": str(key_id)})
    assert [x["outcome"] for x in revokes] == ["ok", "refused"]
    assert [k for k in (await c.get("/admin/keys", headers=ADMIN)).json() if k["id"] == key_id] == []
    assert [k["revoked_at"] is not None for k in
            (await c.get("/admin/keys?include_revoked=true", headers=ADMIN)).json() if k["id"] == key_id] == [True]


async def test_mint_validation_is_keyctls(env, capsys):
    c, tag = env["c"], env["tag"]
    for bad, why in (({"label": "   "}, "label is required"), ({"label": "x" * 201}, None),
                     ({"label": f"access-3140-{tag} r", "role": "root"}, None)):
        r = await c.post("/admin/keys", json=bad, headers=ADMIN)
        assert r.status_code in (400, 422), (bad, r.text)
        if why:
            assert why in r.text
    # keyctl refuses the same blank label with the same words
    assert await keyctl._add("   ", None, "user") == 2
    assert "label is required" in capsys.readouterr().out


async def test_keyctl_and_the_api_write_identical_rows_and_audit_events(env, capsys):
    c, tag = env["c"], env["tag"]
    # keys: same owner/role/service, one through each door (keyctl runs as its own process: no caller in context)
    audit.current_principal.set(None)
    assert await keyctl._add(f"access-3140-{tag} svc cli", f"svc-{tag}", "user", True) == 0
    r = await c.post("/admin/keys", json={"label": f"access-3140-{tag} svc api", "owner": f"svc-{tag}",
                                          "role": "user", "service": True}, headers=ADMIN)
    assert r.status_code == 201, r.text
    capsys.readouterr()
    keys = await _q("SELECT id, owner, role, acts_for_users, revoked_at FROM api_keys WHERE label LIKE :l ORDER BY id",
                    {"l": f"access-3140-{tag} svc %"})
    assert len(keys) == 2
    strip = lambda d: {k: v for k, v in d.items() if k != "id"}  # noqa: E731
    assert strip(keys[0]) == strip(keys[1]) == {"owner": f"svc-{tag}", "role": "user", "acts_for_users": True,
                                                "revoked_at": None}
    mints = await _q("SELECT actor, target_type, detail FROM audit_events WHERE action = 'key.mint' AND target_id IN "
                     "(:a, :b) ORDER BY id", {"a": str(keys[0]["id"]), "b": str(keys[1]["id"])})
    assert [m["actor"] for m in mints] == ["operator:keyctl", "admin"]
    assert {k: v for k, v in mints[0]["detail"].items() if k != "label"} == \
           {k: v for k, v in mints[1]["detail"].items() if k != "label"}

    # delegates: the same mapping through each door
    service = f"svc-{tag}"
    assert await keyctl._delegate_map(service, "owui-u1", "admin", f"ops-{tag}") == 0
    r = await c.post("/admin/delegates/map", json={"service": service, "external_id": "owui-u2", "role": "admin",
                                                   "identity": f"ops-{tag}"}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["acts_as"] == f"ops-{tag}" and r.json()["role"] == "admin"
    rows = await _q("SELECT external_id, identity, role FROM on_behalf_of_principals WHERE service = :s "
                    "ORDER BY external_id", {"s": service})
    assert [(x["identity"], x["role"]) for x in rows] == [(f"ops-{tag}", "admin")] * 2
    listed = (await c.get("/admin/delegates", headers=ADMIN)).json()
    assert {(d["external_id"], d["acts_as"]) for d in listed if d["service"] == service} == \
           {("owui-u1", f"ops-{tag}"), ("owui-u2", f"ops-{tag}")}
    bad = await c.post("/admin/delegates/map", json={"service": service, "external_id": "has space"}, headers=ADMIN)
    assert bad.status_code == 400 and "not a front-door user id" in bad.text

    # quotas: the same limits through each door (keyctl: strings, the API: JSON numbers / null)
    assert await keyctl._quota_set(f"q-cli-{tag}", {"jobs_per_day": "20", "usd_day": "2.5", "concurrent": None}) == 0
    r = await c.post("/admin/quotas/set", json={"identity": f"q-api-{tag}",
                                                "limits": {"jobs_per_day": 20, "llm_usd_per_day": 2.5}}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["limits"] == {"jobs_per_day": 20.0, "llm_usd_per_day": 2.5}
    ov = await _q("SELECT identity, limits FROM quota_overrides WHERE identity IN (:a, :b) ORDER BY identity",
                  {"a": f"q-cli-{tag}", "b": f"q-api-{tag}"})
    assert ov[0]["limits"] == ov[1]["limits"] == {"jobs_per_day": 20.0, "llm_usd_per_day": 2.5}
    sets = await _q("SELECT actor, detail FROM audit_events WHERE action = 'quota.set' AND target_id IN (:a, :b) "
                    "ORDER BY id", {"a": f"q-cli-{tag}", "b": f"q-api-{tag}"})
    assert [s["actor"] for s in sets] == ["operator:keyctl", "admin"] and sets[0]["detail"] == sets[1]["detail"]
    # validation is the module's for both: unknown limit, negative, nothing to set
    for body, why in (({"bogus": 1}, "unknown limit"), ({"jobs_per_day": -1}, "must be a number >= 0"),
                      ({}, "nothing to set")):
        r = await c.post("/admin/quotas/set", json={"identity": f"q-api-{tag}", "limits": body}, headers=ADMIN)
        assert r.status_code == 400 and why in r.text, (body, r.text)
    assert await keyctl._quota_set(f"q-cli-{tag}", {}) == 2
    assert "nothing to set" in capsys.readouterr().out


async def test_quota_overrides_usage_and_clear(env):
    c, tag = env["c"], env["tag"]
    who = f"erin-{tag}"
    assert (await c.post("/admin/quotas/set", json={"identity": who, "limits": {"jobs_per_day": 3}},
                         headers=ADMIN)).status_code == 200
    q = (await c.get("/admin/quotas", headers=ADMIN)).json()
    assert set(q["defaults"]) == set(quotas.LIMITS) == set(q["limits"])
    assert [o["limits"] for o in q["overrides"] if o["identity"] == who] == [{"jobs_per_day": 3.0}]
    assert [o["updated_by"] for o in q["overrides"] if o["identity"] == who] == ["admin"]
    u = (await c.get("/admin/quotas/usage", params={"identity": who}, headers=ADMIN)).json()
    assert u["identity"] == who and u["limits"]["jobs_per_day"]["limit"] == 3.0
    assert u["limits"]["jobs_per_day"]["used"] == 0 and u["exempt"] is False
    # a null drops one limit; clear drops the row; a second clear is a 404 on record as refused
    r = await c.post("/admin/quotas/set", json={"identity": who, "limits": {"jobs_per_day": None,
                                                                             "research_per_day": 1}}, headers=ADMIN)
    assert r.json()["limits"] == {"research_per_day": 1.0}
    assert (await c.post("/admin/quotas/clear", json={"identity": f" {who} "}, headers=ADMIN)).json() == {"cleared": True}
    assert (await c.post("/admin/quotas/clear", json={"identity": who}, headers=ADMIN)).status_code == 404
    clears = await _q("SELECT outcome FROM audit_events WHERE action = 'quota.clear' AND target_id = :i ORDER BY id",
                      {"i": who})
    assert [x["outcome"] for x in clears] == ["ok", "refused"]


async def test_sso_subjects_list_map_and_revoke(env, capsys):
    c, tag = env["c"], env["tag"]
    sub_a, sub_b = f"alice-{tag}", f"bob-{tag}"
    for sub in (sub_a, sub_a, sub_b):
        await sso.open_session({"iss": ISSUER, "sub": sub, "name": sub.split("-")[0].title()})
    got = (await c.get("/admin/sso/subjects", headers=ADMIN)).json()
    assert got["issuer"] == ISSUER
    mine = {s["subject"]: s for s in got["subjects"] if s["subject"] in (sub_a, sub_b)}
    assert mine[sub_a]["live_sessions"] == 2 and mine[sub_b]["live_sessions"] == 1
    assert mine[sub_a]["mapped"] is False and mine[sub_a]["acts_as"] == sso.derived_identity(ISSUER, sub_a)

    r = await c.post("/admin/sso/subjects/map", json={"subject": sub_a, "role": "admin", "identity": f"ops-{tag}"},
                     headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["mapped"] is True and r.json()["role"] == "admin" and r.json()["acts_as"] == f"ops-{tag}"
    # keyctl maps bob the same way: identical row. keyctl is its own process with no caller; the in-process HTTP
    # client above left the admin principal in this task's context, so drop it as a fresh process would have none
    audit.current_principal.set(None)
    assert await keyctl._sso_map(sub_b, "admin", f"ops-{tag}", None) == 0
    rows = await _q("SELECT subject, identity, role FROM sso_principals WHERE issuer = :i AND subject IN (:a, :b) "
                    "ORDER BY subject", {"i": ISSUER, "a": sub_a, "b": sub_b})
    assert [(x["identity"], x["role"]) for x in rows] == [(f"ops-{tag}", "admin")] * 2
    maps = await _q("SELECT actor, detail FROM audit_events WHERE action = 'sso.map' AND target_id IN (:a, :b) "
                    "ORDER BY id", {"a": sub_a, "b": sub_b})
    assert [m["actor"] for m in maps] == ["admin", "operator:keyctl"] and maps[0]["detail"] == maps[1]["detail"]

    rv = await c.post("/admin/sso/subjects/revoke", json={"subject": sub_a}, headers=ADMIN)
    assert rv.json() == {"revoked": 2}
    assert (await c.post("/admin/sso/subjects/revoke", json={"subject": "  "}, headers=ADMIN)).status_code == 400
    assert await keyctl._sso_revoke("  ", None) == 2
    capsys.readouterr()
    after = {s["subject"]: s["live_sessions"] for s in (await c.get("/admin/sso/subjects", headers=ADMIN)).json()[
        "subjects"] if s["subject"] in (sub_a, sub_b)}
    assert after == {sub_a: 0, sub_b: 1}
    ev = await _q("SELECT actor, detail FROM audit_events WHERE action = 'sso.revoke' AND target_id = :a", {"a": sub_a})
    assert [(e["actor"], e["detail"]["sessions_revoked"]) for e in ev] == [("admin", 2)]
