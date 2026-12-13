"""§17.2604 — a role=user key cannot drive unbounded model calls: per-key token bucket, in-flight cap and
active-job cap on the model-calling routes, admin exempt."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient

from app.authz import ADMIN_PRINCIPAL, Principal
from app.middleware import rate_limit as rl

ALICE = Principal(identity="alice-1212", role="user", key_id=41)
BOB = Principal(identity="bob-1212", role="user", key_id=42)


@pytest.fixture(autouse=True)
def _fresh():
    rl.reset()
    yield
    rl.reset()


def _app(principal_for) -> FastAPI:
    def _who(request: Request):
        request.state.principal = principal_for(request)

    app = FastAPI(dependencies=[Depends(_who), Depends(rl.limit_expensive)])

    @app.post("/optimize")
    async def optimize():
        return {"ok": True}

    @app.get("/exec/statuses")
    async def statuses():
        return {"ok": True}

    @app.post("/ideate/start")
    async def start():
        return {"ok": True}

    @app.post("/route")
    async def route():
        await asyncio.sleep(0.3)
        return {"ok": True}
    return app


def _who_header(request: Request) -> Principal:
    return {"alice": ALICE, "bob": BOB}.get(request.headers.get("x-who", ""), ADMIN_PRINCIPAL)


def test_the_bucket_empties_per_key_and_says_when_to_retry():
    with patch.object(rl.settings, "rate_limit_expensive_per_minute", 3), TestClient(_app(_who_header)) as c:
        codes = [c.post("/optimize", headers={"x-who": "alice"}).status_code for _ in range(5)]
        assert codes == [200, 200, 200, 429, 429]
        r = c.post("/optimize", headers={"x-who": "alice"})
        assert int(r.headers["Retry-After"]) >= 1
        assert c.post("/optimize", headers={"x-who": "bob"}).status_code == 200        # bob has his own bucket
        assert all(c.post("/optimize").status_code == 200 for _ in range(10))          # admin exempt
        assert all(c.get("/exec/statuses", headers={"x-who": "alice"}).status_code == 200 for _ in range(10))


def test_the_bucket_refills():
    assert rl.take_token("k", 60, now=0.0) == 0
    for _ in range(59):
        rl.take_token("k", 60, now=0.0)
    assert rl.take_token("k", 60, now=0.0) == 1          # empty: one a second
    assert rl.take_token("k", 60, now=1.5) == 0          # refilled


def test_too_many_at_once_is_refused_and_the_slot_comes_back():
    app = _app(_who_header)

    async def run():
        import httpx
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            h = {"x-who": "alice"}
            first = await asyncio.gather(*[c.post("/route", headers=h) for _ in range(4)])
            after = await c.post("/route", headers=h)
        return [r.status_code for r in first], after.status_code

    with patch.object(rl.settings, "rate_limit_expensive_concurrent_per_key", 2), \
         patch.object(rl.settings, "rate_limit_expensive_per_minute", 0):
        codes, after = asyncio.run(run())
    assert sorted(codes) == [200, 200, 429, 429] and after == 200
    assert rl._inflight == {}


def test_a_new_job_waits_while_the_owner_has_too_many_in_progress():
    with patch.object(rl.settings, "rate_limit_active_jobs_per_owner", 2), \
         patch.object(rl, "_active_jobs", AsyncMock(side_effect=[1, 2])), TestClient(_app(_who_header)) as c:
        assert c.post("/ideate/start", headers={"x-who": "alice"}).status_code == 200
        assert c.post("/ideate/start", headers={"x-who": "alice"}).status_code == 429


def test_every_listed_route_exists_in_the_app():
    """The table names route templates; a typo (or a moved route) would silently un-throttle it."""
    from app.main import app
    real = {(m.upper(), path) for path, ops in app.openapi()["paths"].items() for m in ops}
    assert sorted(rl.EXPENSIVE - real) == []
    assert rl.JOB_CREATING <= rl.EXPENSIVE


def test_the_app_installs_the_limiter_after_auth():
    from app.main import app
    names = [getattr(d.dependency, "__name__", "") for d in app.router.dependencies]
    assert names.index("require_api_key") < names.index("limit_expensive")
