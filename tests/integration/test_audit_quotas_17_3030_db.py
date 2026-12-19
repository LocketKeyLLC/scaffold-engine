"""§17.3030–3034 — the audit log and per-principal quotas end to end, on real Postgres (alembic head 0022).

The app is the production auth dependency (``app.auth.require_api_key``, the real ``api_keys`` lookup) and request-id
middleware in front of the production workflow, jobs, auth-info and audit routers, every one built on
``AuditedRoute``. Keys are minted with ``api_keys.add_key``; only Phase 1's background LLM work and the Ollama model
check are stubbed. Every row a test makes is deleted by the fixture (audit rows through the sweep's own switch).
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import app.auth as auth
from app.authz import Principal
from app.config import settings
from app.database import async_session
from app.middleware.request_id import RequestIdMiddleware
from app.modules import api_keys, audit, quotas, runner_secrets
from app.routers import audit as audit_router, auth_info, jobs, workflow
from app.utils import cost_tracking

pytestmark = pytest.mark.timeout(900)

MASTER = "master-key-made-up-3030"


def _app() -> FastAPI:
    app = FastAPI(dependencies=[Depends(auth.require_api_key)])
    app.router.route_class = audit.AuditedRoute
    app.add_middleware(RequestIdMiddleware)
    app.include_router(workflow.router)
    app.include_router(jobs.router)
    app.include_router(auth_info.router)
    app.include_router(audit_router.router)
    return app


async def _models_ok(overrides=None):
    return None


async def _rows(where: str, params: dict) -> list[dict]:
    await audit.drain()
    async with async_session() as db:
        return [dict(r) for r in (await db.execute(text(
            f"SELECT * FROM audit_events WHERE {where} ORDER BY id"), params)).mappings().all()]  # noqa: S608


@pytest_asyncio.fixture
async def env(monkeypatch):
    tag = uuid.uuid4().hex[:8]
    alice, bob = f"alice-3030-{tag}", f"bob-3030-{tag}"
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "audit_enabled", True)
    monkeypatch.setattr(auth, "_RAW_KEY", MASTER)
    monkeypatch.setattr(workflow, "spawn_phase1_background", lambda *a, **kw: None)
    monkeypatch.setattr(workflow, "_require_valid_models", _models_ok)
    monkeypatch.setattr(quotas, "_overrides_at", 0.0)
    audit._success_seen.clear()
    audit._failures.clear()
    async with async_session() as db:
        alice_id, alice_key = await api_keys.add_key(db, label=f"audit-3030-{tag} alice", owner=alice, role="user")
    async with async_session() as db:
        bob_id, bob_key = await api_keys.add_key(db, label=f"audit-3030-{tag} bob", owner=bob, role="user")
    marker = f"audit test idea {tag}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://audit-under-test") as c:
        yield {"c": c, "tag": tag, "alice": alice, "bob": bob, "alice_key": alice_key, "bob_key": bob_key,
               "alice_id": alice_id, "bob_id": bob_id, "marker": marker}
    await audit.drain()
    async with async_session() as db:
        await db.execute(text("DELETE FROM jobs WHERE input_text LIKE :m"), {"m": marker + "%"})
        await db.execute(text("DELETE FROM research_sessions WHERE owner IN (:a, :b)"), {"a": alice, "b": bob})
        await db.execute(text("DELETE FROM llm_call_logs WHERE principal IN (:a, :b)"), {"a": alice, "b": bob})
        await db.execute(text("DELETE FROM quota_overrides WHERE identity IN (:a, :b)"), {"a": alice, "b": bob})
        await db.execute(text("DELETE FROM runner_secrets WHERE name LIKE :n"), {"n": f"AUDIT3030_{tag.upper()}%"})
        await db.execute(text("DELETE FROM api_keys WHERE label LIKE :l"), {"l": f"audit-3030-{tag}%"})
        await db.execute(text("SELECT set_config('scaffold.audit_sweep', 'on', true)"))
        await db.execute(text(
            "DELETE FROM audit_events WHERE actor IN (:a, :b) OR target_id IN (:ai, :bi, :a, :b) "
            "OR detail::text LIKE :t OR target_id LIKE :t OR source_ip = '10.30.30.30'"),
            {"a": alice, "b": bob, "ai": str(alice_id), "bi": str(bob_id), "t": f"%{tag}%"})
        await db.commit()
    await quotas.refresh_overrides(force=True)


def _h(key):
    return {"X-API-Key": key}


async def test_a_mutating_request_is_recorded_with_its_caller_route_target_and_outcome(env):
    r = await env["c"].post("/ideate/start", json={"idea": env["marker"]}, headers=_h(env["alice_key"]))
    assert r.status_code == 200, r.text
    rows = await _rows("actor = :a AND action LIKE 'http:%'", {"a": env["alice"]})
    assert [(x["action"], x["outcome"], x["status_code"], x["method"], x["route"]) for x in rows] == [
        ("http:POST /ideate/start", "ok", 200, "POST", "/ideate/start")]
    row = rows[0]
    assert row["role"] == "user" and row["key_id"] == env["alice_id"] and row["via_service"] is None
    assert row["source_ip"] == "127.0.0.1" and row["request_id"] == r.headers["X-Request-ID"]

    # the cancel route names its target; another user's job is a refusal (404), still on record
    job_id = r.json()["job_id"]
    other = await env["c"].post(f"/jobs/{job_id}/cancel", json={}, headers=_h(env["bob_key"]))
    assert other.status_code == 404
    mine = await env["c"].post(f"/jobs/{job_id}/cancel", json={}, headers=_h(env["alice_key"]))
    assert mine.status_code == 200, mine.text
    rows = await _rows("target_id = :j", {"j": job_id})
    assert [(x["actor"], x["action"], x["outcome"], x["target_type"]) for x in rows] == [
        (env["bob"], "http:POST /jobs/{job_id}/cancel", "refused", "job"),
        (env["alice"], "http:POST /jobs/{job_id}/cancel", "ok", "job")]
    # one auth.success per principal + credential + address window, not one per request
    succ = await _rows("actor = :a AND action = 'auth.success'", {"a": env["alice"]})
    assert len(succ) == 1 and json.loads(json.dumps(succ[0]["detail"]))["credential"] == "scoped_key"


async def test_a_denied_admin_route_and_bad_keys_are_recorded(env):
    denied = await env["c"].get("/audit", headers=_h(env["alice_key"]))
    assert denied.status_code == 403                    # users never read the log (a GET: not itself a row)
    bad = {"X-API-Key": f"not-a-key-{env['tag']}"}
    transport = httpx.ASGITransport(app=_app(), client=("10.30.30.30", 4000))
    async with httpx.AsyncClient(transport=transport, base_url="http://audit-under-test") as c:
        for _ in range(4):
            assert (await c.post("/ideate/start", json={"idea": env["marker"]}, headers=bad)).status_code == 401
    rows = await _rows("action = 'auth.failure' AND source_ip = '10.30.30.30'", {})
    assert len(rows) == 1 and rows[0]["outcome"] == "denied" and rows[0]["detail"]["count"] == 1
    assert audit.flush_auth_failures(force=True) >= 1
    rows = await _rows("action = 'auth.failure' AND source_ip = '10.30.30.30'", {})
    assert [r["detail"]["count"] for r in rows] == [1, 3] and rows[1]["detail"]["aggregated"] is True
    assert all(env["tag"] not in json.dumps(r["detail"]) for r in rows)        # the presented key is never written


async def test_get_audit_filters_and_pages_for_an_admin(env):
    for i in range(3):
        r = await env["c"].post("/ideate/start", json={"idea": f"{env['marker']} {i}"}, headers=_h(env["bob_key"]))
        assert r.status_code == 200
    page1 = await env["c"].get("/audit", params={"actor": env["bob"], "action": "http:POST /ideate", "limit": 2},
                               headers=_h(MASTER))
    assert page1.status_code == 200, page1.text
    b1 = page1.json()
    assert len(b1["events"]) == 2 and b1["next_cursor"]
    page2 = await env["c"].get("/audit", params={"actor": env["bob"], "action": "http:POST /ideate", "limit": 2,
                                                 "cursor": b1["next_cursor"]}, headers=_h(MASTER))
    b2 = page2.json()
    assert len(b2["events"]) == 1 and b2["next_cursor"] is None
    ids = [e["id"] for e in b1["events"] + b2["events"]]
    assert ids == sorted(ids, reverse=True) and len(set(ids)) == 3            # newest first, no overlap
    none = await env["c"].get("/audit", params={"actor": env["bob"], "outcome": "denied"}, headers=_h(MASTER))
    assert none.json()["events"] == []
    later = await env["c"].get("/audit", params={"actor": env["bob"],
                                                 "since": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()},
                               headers=_h(MASTER))
    assert later.json()["events"] == []
    assert (await env["c"].get("/audit", params={"cursor": "junk"}, headers=_h(MASTER))).status_code == 400


async def test_the_table_is_append_only_except_for_the_retention_sweep(env, monkeypatch):
    await audit.record("test.event", actor=env["alice"], detail={"tag": env["tag"]})
    old_at = datetime.now(timezone.utc) - timedelta(days=400)
    async with async_session() as db:
        await db.execute(text("INSERT INTO audit_events (at, action, outcome, actor) VALUES (:at, 'test.old', 'ok', :a)"),
                         {"at": old_at, "a": env["alice"]})
        await db.commit()
    for stmt in ("UPDATE audit_events SET outcome = 'error' WHERE actor = :a",
                 "DELETE FROM audit_events WHERE actor = :a"):
        async with async_session() as db:
            with pytest.raises(DBAPIError, match="append-only"):
                await db.execute(text(stmt), {"a": env["alice"]})
            await db.rollback()
    monkeypatch.setattr(settings, "audit_retention_days", 180)
    async with async_session() as db:
        await audit.sweep(db)
    left = [r["action"] for r in await _rows("actor = :a", {"a": env["alice"]})]
    assert "test.old" not in left and "test.event" in left
    async with async_session() as db:                  # the switch was the sweep's transaction only
        with pytest.raises(DBAPIError, match="append-only"):
            await db.execute(text("DELETE FROM audit_events WHERE actor = :a"), {"a": env["alice"]})
        await db.rollback()


async def test_domain_events_keys_and_secrets_never_carry_a_value(env):
    tag = env["tag"]
    async with async_session() as db:
        kid, raw = await api_keys.add_key(db, label=f"audit-3030-{tag} extra", owner=env["alice"], role="user")
    async with async_session() as db:
        assert await api_keys.revoke_key(db, key_id=kid) == 1
    name = f"AUDIT3030_{tag.upper()}_PW"
    value = f"value-{tag}-never-logged"
    async with async_session() as db:
        await runner_secrets.set_secret(db, name, value)
    token = cost_tracking.current_job_id.set(None)
    try:
        async with async_session() as db:
            got = await runner_secrets.values_for(db, [name, f"AUDIT3030_{tag.upper()}_MISSING"])
    finally:
        cost_tracking.current_job_id.reset(token)
    assert got == {name: value}
    keys = await _rows("target_type = 'api_key' AND target_id = :k", {"k": str(kid)})
    assert [(r["action"], r["actor"]) for r in keys] == [("key.mint", "operator:keyctl"),
                                                         ("key.revoke", "operator:keyctl")]
    secrets = await _rows("action LIKE 'secret.%' AND target_id LIKE :t", {"t": f"%{tag.upper()}%"})
    assert [(r["action"], r["outcome"]) for r in secrets] == [("secret.set", "ok"), ("secret.read_for_use", "refused")]
    assert secrets[1]["detail"]["missing"] == [f"AUDIT3030_{tag.upper()}_MISSING"]
    async with async_session() as db:
        hits = (await db.execute(text("SELECT count(*) FROM audit_events WHERE detail::text LIKE :v OR "
                                      "coalesce(target_id, '') LIKE :v"), {"v": f"%{value}%"})).scalar()
        assert hits == 0
        assert raw not in json.dumps([str(r) for r in keys])


async def test_jobs_per_day_quota_refuses_with_429_naming_the_limit_and_reset(env, monkeypatch):
    monkeypatch.setattr(settings, "quota_jobs_per_day", 2)
    for i in range(2):
        ok = await env["c"].post("/ideate/start", json={"idea": f"{env['marker']} q{i}"}, headers=_h(env["alice_key"]))
        assert ok.status_code == 200, ok.text
    over = await env["c"].post("/ideate/start", json={"idea": f"{env['marker']} q2"}, headers=_h(env["alice_key"]))
    assert over.status_code == 429, over.text
    d = over.json()["detail"]
    assert d["error"] == "quota_exceeded" and d["limit"] == "jobs_per_day" and d["limit_value"] == 2 and d["used"] == 2
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()
    assert d["resets_at"].startswith(tomorrow) and "2 of your 2 new jobs for today" in d["message"]   # §17.3186
    assert int(over.headers["Retry-After"]) > 0
    async with async_session() as db:              # refused before the row: still two jobs
        n = (await db.execute(text("SELECT count(*) FROM jobs WHERE owner = :a"), {"a": env["alice"]})).scalar()
    assert n == 2
    # another user is not affected; the admin is exempt
    assert (await env["c"].post("/ideate/start", json={"idea": env["marker"] + " b"},
                                headers=_h(env["bob_key"]))).status_code == 200
    # an override lifts alice's limit at once
    await quotas.set_override(env["alice"], {"jobs_per_day": 5})
    assert (await env["c"].post("/ideate/start", json={"idea": env["marker"] + " q3"},
                                headers=_h(env["alice_key"]))).status_code == 200
    # the refusal is on the audit log, both as the route's 429 and as the quota event
    rows = await _rows("actor = :a AND outcome = 'refused'", {"a": env["alice"]})
    assert {(r["action"], r["status_code"]) for r in rows} == {("quota.exceeded", 429), ("http:POST /ideate/start", 429)}
    usage = (await env["c"].get("/me/usage", headers=_h(env["alice_key"]))).json()
    assert usage["identity"] == env["alice"] and usage["exempt"] is False
    assert usage["limits"]["jobs_per_day"]["used"] == 3 and usage["limits"]["jobs_per_day"]["limit"] == 5
    admin = (await env["c"].get("/me/usage", headers=_h(MASTER))).json()
    assert admin["exempt"] is True and admin["limits"]["jobs_per_day"]["unlimited"] is True


async def test_llm_spend_is_attributed_and_its_quota_refuses_new_work(env, monkeypatch):
    alice = Principal(env["alice"])
    tok = audit.current_principal.set(alice)

    class _Resp:
        provider, model, tokens_prompt, tokens_completion = "openai", "gpt-4o", 1000, 1000
        total_duration_ms, success, error = 10, True, None

    monkeypatch.setattr(settings, "model_pricing_usd_per_1m", {"gpt-4o": [1500.0, 1500.0]})   # $3.00 per call
    try:
        await cost_tracking.record_llm_call(_Resp(), accrue=False)
    finally:
        audit.current_principal.reset(tok)
    async with async_session() as db:
        spent = (await db.execute(text("SELECT sum(cost_usd) FROM llm_call_logs WHERE principal = :a"),
                                  {"a": env["alice"]})).scalar()
    assert float(spent) == pytest.approx(3.0)
    monkeypatch.setattr(settings, "quota_llm_usd_per_day", 2.0)
    over = await env["c"].post("/ideate/start", json={"idea": env["marker"] + " s"}, headers=_h(env["alice_key"]))
    assert over.status_code == 429 and over.json()["detail"]["limit"] == "llm_usd_per_day"
    assert "$3.00 of your $2.00 AI model budget for today" in over.json()["detail"]["message"]   # §17.3186
    with pytest.raises(quotas.QuotaExceeded) as err:
        await quotas.enforce_new_research(None, alice)
    assert err.value.detail["limit"] == "llm_usd_per_day"
    assert (await env["c"].post("/ideate/start", json={"idea": env["marker"] + " t"},
                                headers=_h(env["bob_key"]))).status_code == 200


async def test_research_per_day_counts_the_callers_sessions(env, monkeypatch):
    monkeypatch.setattr(settings, "quota_research_per_day", 1)
    bob = Principal(env["bob"])
    await quotas.enforce_new_research(None, bob)            # none yet
    async with async_session() as db:
        await db.execute(text("INSERT INTO research_sessions (topic, depth, domain, status, owner) "
                              "VALUES (:t, 'shallow', 'general', 'completed', :o)"),
                         {"t": f"audit 3030 {env['tag']}", "o": env["bob"]})
        await db.commit()
    with pytest.raises(quotas.QuotaExceeded) as err:
        await quotas.enforce_new_research(None, bob)
    assert err.value.detail["limit"] == "research_per_day" and err.value.status_code == 429
    await quotas.enforce_new_research(None, Principal(env["alice"]))    # alice has none
