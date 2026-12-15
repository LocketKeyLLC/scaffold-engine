"""§17.2910 — the Idempotency-Key header on POST /ideate/start and /assist/{sid}/submit, on real Postgres.

The CLI's 30 s timeout on a slow Phase 1 made the operator (or a client) send the same idea again and the engine
created a second job. With a key, concurrent and repeated requests run once; the repeat gets the stored answer.
The routes are the production routers (workflow, assist) mounted on a bare app whose only addition is a dependency
that sets the caller's Principal (what require_api_key does in the real app); the claim table is the alembic head's.
"""
from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Request
from sqlalchemy import text

from app.authz import Principal
from app.database import async_session
from app.modules import idempotency
from app.routers import assist as assist_router
from app.routers import workflow

pytestmark = pytest.mark.asyncio

ALICE = Principal(identity="alice-2910", role="user", key_id=29101)
BOB = Principal(identity="bob-2910", role="user", key_id=29102)
#: the assist router's session-visibility guard reads the parent job's owner; an admin passes it without a session row
CAROL = Principal(identity="carol-2910", role="admin", key_id=29103)
WHO = {"alice": ALICE, "bob": BOB, "carol": CAROL}


def _app() -> FastAPI:
    def _who(request: Request):
        request.state.principal = WHO[request.headers.get("x-test-who", "alice")]

    app = FastAPI(dependencies=[Depends(_who)])
    app.include_router(workflow.router)
    app.include_router(assist_router.router)
    return app


async def _models_ok(overrides=None):
    return None


@pytest_asyncio.fixture
async def client(monkeypatch):
    """The real routers; Phase 1's background LLM work is not started (it is not what this tests), and the job
    insert is slowed so concurrent requests really overlap."""
    real_create = workflow.create_ideation_job

    async def slow_create(*a, **kw):
        await asyncio.sleep(0.3)
        return await real_create(*a, **kw)

    monkeypatch.setattr(workflow, "create_ideation_job", slow_create)
    monkeypatch.setattr(workflow, "spawn_phase1_background", lambda *a, **kw: None)
    # the model gate asks Ollama for its tags (503 when unreachable — the CI lane has no Ollama); a test that wants
    # the gate's refusal replaces this stub
    monkeypatch.setattr(workflow, "_require_valid_models", _models_ok)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://idem-under-test") as c:
        yield c


@pytest_asyncio.fixture
async def marker():
    """A unique idea text; teardown deletes its jobs and the test principals' keys."""
    m = f"idempotency test idea {uuid.uuid4().hex}"
    yield m
    async with async_session() as db:
        await db.execute(text("DELETE FROM jobs WHERE input_text LIKE :m"), {"m": m + "%"})
        await db.execute(text("DELETE FROM idempotency_keys WHERE principal LIKE '%-2910|%'"))
        await db.commit()


async def _jobs(m: str) -> int:
    async with async_session() as db:
        return (await db.execute(text("SELECT count(*) FROM jobs WHERE input_text LIKE :m"), {"m": m + "%"})).scalar()


async def _start(c, idea, key=None, who="alice", **extra):
    h = {"x-test-who": who}
    if key is not None:
        h["Idempotency-Key"] = key
    return await c.post("/ideate/start", json={"idea": idea, **extra}, headers=h)


async def test_concurrent_duplicates_create_exactly_one_job_and_a_replay_is_identical(client, marker):
    key = str(uuid.uuid4())
    rs = await asyncio.gather(*[_start(client, marker, key) for _ in range(5)])
    codes = sorted(r.status_code for r in rs)
    assert codes == [200, 409, 409, 409, 409], [(r.status_code, r.text) for r in rs]
    assert await _jobs(marker) == 1
    first = next(r for r in rs if r.status_code == 200)
    assert all(r.headers.get("retry-after") == "2" for r in rs if r.status_code == 409)
    assert idempotency.REPLAYED_HEADER.lower() not in first.headers

    again = await _start(client, marker, key)
    assert again.status_code == 200
    assert again.content == first.content                       # byte-identical body
    assert again.headers[idempotency.REPLAYED_HEADER] == "true"
    assert await _jobs(marker) == 1


async def test_no_header_keeps_the_old_behaviour(client, marker):
    a, b = await asyncio.gather(_start(client, marker), _start(client, marker))
    assert (a.status_code, b.status_code) == (200, 200)
    assert a.json()["job_id"] != b.json()["job_id"]
    assert await _jobs(marker) == 2
    async with async_session() as db:
        n = (await db.execute(text("SELECT count(*) FROM idempotency_keys WHERE principal LIKE '%-2910|%'"))).scalar()
    assert n == 0


async def test_the_same_key_with_a_different_body_is_422(client, marker):
    key = str(uuid.uuid4())
    assert (await _start(client, marker, key)).status_code == 200
    other = await _start(client, marker + " but different", key)
    assert other.status_code == 422
    assert "different request body" in other.json()["detail"]
    assert await _jobs(marker) == 1


async def test_a_key_is_scoped_to_the_caller(client, marker):
    key = str(uuid.uuid4())
    a = await _start(client, marker, key, who="alice")
    b = await _start(client, marker, key, who="bob")
    assert (a.status_code, b.status_code) == (200, 200)
    assert idempotency.REPLAYED_HEADER.lower() not in b.headers
    assert a.json()["job_id"] != b.json()["job_id"]              # bob never sees alice's stored response
    assert await _jobs(marker) == 2


async def test_an_expired_key_runs_again_and_the_sweep_deletes_it(client, marker):
    key = str(uuid.uuid4())
    first = await _start(client, marker, key)
    async with async_session() as db:
        await db.execute(text("UPDATE idempotency_keys SET created_at = NOW() - INTERVAL '25 hours' "
                              "WHERE principal = :p"), {"p": idempotency.principal_scope(ALICE)})
        await db.commit()
    again = await _start(client, marker, key)
    assert again.status_code == 200 and idempotency.REPLAYED_HEADER.lower() not in again.headers
    assert again.json()["job_id"] != first.json()["job_id"]
    assert await _jobs(marker) == 2

    # the sweep: an expired row goes, the fresh one stays
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO idempotency_keys (principal, route, idem_key, request_hash, claim_id, status_code, "
            "response_body, created_at) VALUES (:p, 'POST /ideate/start', 'old-key', 'h', 'c', 200, '{}', "
            "NOW() - INTERVAL '25 hours')"), {"p": idempotency.principal_scope(ALICE)})
        await db.commit()
        assert await idempotency.sweep_idempotency_keys(db) >= 1
        left = (await db.execute(text("SELECT idem_key FROM idempotency_keys WHERE principal = :p"),
                                 {"p": idempotency.principal_scope(ALICE)})).scalars().all()
    assert left == [key]


async def test_an_error_is_not_stored_so_a_retry_runs_again(client, marker):
    key = str(uuid.uuid4())
    missing = str(uuid.uuid4())
    r1 = await _start(client, marker, key, builds_on=[missing])
    r2 = await _start(client, marker, key, builds_on=[missing])
    assert (r1.status_code, r2.status_code) == (422, 422)       # re-ran: not 409, not a replay
    assert idempotency.REPLAYED_HEADER.lower() not in r2.headers
    async with async_session() as db:
        n = (await db.execute(text("SELECT count(*) FROM idempotency_keys WHERE idem_key = :k"), {"k": key})).scalar()
    assert n == 0
    assert await _jobs(marker) == 0


async def test_a_503_from_the_handler_releases_the_claim_so_the_retry_runs(client, marker, monkeypatch):
    """The model gate's 503 (Ollama unreachable) is not stored and leaves no claim: the retry with the same key
    runs (200, not 409 / not a replayed 503) and creates the one job."""
    from fastapi import HTTPException

    calls = {"n": 0}

    async def unreachable_once(overrides=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise HTTPException(status_code=503, detail={"error": "ollama_unreachable"})

    monkeypatch.setattr(workflow, "_require_valid_models", unreachable_once)
    key = str(uuid.uuid4())
    first = await _start(client, marker, key)
    assert first.status_code == 503
    async with async_session() as db:
        n = (await db.execute(text("SELECT count(*) FROM idempotency_keys WHERE idem_key = :k"),
                              {"k": key})).scalar()
    assert n == 0                                                # released, not left in flight
    again = await _start(client, marker, key)
    assert again.status_code == 200 and idempotency.REPLAYED_HEADER.lower() not in again.headers
    assert await _jobs(marker) == 1


async def test_a_bad_key_is_400(client, marker):
    for bad in ("", "x" * 256, "has space"):
        r = await _start(client, marker, bad)
        assert r.status_code == 400, (bad, r.status_code)
    assert await _jobs(marker) == 0


async def test_submit_runs_once_for_concurrent_retries(client, marker, monkeypatch):
    """/assist/{sid}/submit: the step's verify + commit runs once; the repeat reads the stored answer."""
    calls: list[str] = []

    async def counting_submit(session_id, body, *, db, auto_handoff=True):
        calls.append(session_id)
        await asyncio.sleep(0.3)
        return {"session_id": session_id, "node_key": body.node_key, "status": "committed", "committed": True}

    monkeypatch.setattr(assist_router, "submit_impl", counting_submit)
    sid = str(uuid.uuid4())
    key = str(uuid.uuid4())
    body = {"node_key": "n1", "output": "done", "action": "submit"}
    h = {"Idempotency-Key": key, "x-test-who": "carol"}
    rs = await asyncio.gather(*[client.post(f"/assist/{sid}/submit", json=body, headers=h)
                                for _ in range(3)])
    assert sorted(r.status_code for r in rs) == [200, 409, 409]
    assert len(calls) == 1
    replay = await client.post(f"/assist/{sid}/submit", json=body, headers=h)
    assert replay.status_code == 200 and replay.headers[idempotency.REPLAYED_HEADER] == "true"
    assert replay.content == next(r for r in rs if r.status_code == 200).content
    # the same key on ANOTHER session is a different route scope: it runs
    other = await client.post(f"/assist/{uuid.uuid4()}/submit", json=body, headers=h)
    assert other.status_code == 200 and idempotency.REPLAYED_HEADER.lower() not in other.headers
    assert len(calls) == 2
