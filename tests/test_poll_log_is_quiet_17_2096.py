"""§17.2096 — an open SPA tab's polls no longer flood the log, and /health no longer probes the sim sidecars on
every poll.

Measured on the laptop engine (2026-12-01, 24 h, 61,945 lines): /health — polled ~every 10 s by the SPA's chrome
tick and the container healthcheck — sent GET /health to ngspice, verilator and symbiyosys on every call, and httpx
logged each at INFO (23,163 lines, 37% of the log; Ollama's /api/tags another ~7,700). /work and /jobs (~7,731 each)
and /status (2,577) each logged an INFO ``http_request_completed`` line, and /work and /status a ``*_queried`` line.

These tests drive the real probe (`app.health._check_sidecar_cached`, reached through the real `app.main.health`),
the real PerformanceMiddleware, the real `get_work`, and real httpx clients over a MockTransport — the line
httpx writes is the one it writes in production.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app import main  # noqa: F401 — imported at collection: its setup_logging resets the root handlers
from app import health as health_mod
from app.logging_config import quiet_chatty_libraries
from app.middleware.performance import PerformanceMiddleware


def _keyed_request():
    """§17.2940 — /health gives its detail only to a keyed caller; these tests read the detail, so they call the
    route the way the SPA, doctor and the pipelines do: with the engine's own key."""
    from starlette.requests import Request
    from app.config import settings as _s
    key = _s.scaffold_api_key.get_secret_value()
    return Request({"type": "http", "method": "GET", "path": "/health", "query_string": b"",
                    "headers": [(b"x-api-key", key.encode())]})


SIDECARS = ("ngspice", "verilator", "symbiyosys")
# invented hosts: a fixture never carries a live address
_SIDECAR_URLS = {"ngspice": "http://sim-spice.lab.test:8101", "verilator": "http://sim-rtl.lab.test:8102",
                 "symbiyosys": "http://sim-formal.lab.test:8103"}


class _Sidecars:
    """Real httpx clients for the three sidecars; counts the GETs each receives and answers per ``state``."""

    def __init__(self) -> None:
        self.hits = {n: 0 for n in SIDECARS}
        self.state = {n: 200 for n in SIDECARS}    # an int status, or "refuse" for a connection error
        self.delay = 0.0

    def client(self, name: str) -> httpx.AsyncClient:
        async def handler(request: httpx.Request) -> httpx.Response:
            self.hits[name] += 1
            if self.delay:
                await asyncio.sleep(self.delay)
            st = self.state[name]
            if st == "refuse":
                raise httpx.ConnectError("connection refused", request=request)
            return httpx.Response(st, json={"ok": st == 200})
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=_SIDECAR_URLS[name])

    def patches(self):
        clients = {n: self.client(n) for n in SIDECARS}
        return [patch(f"app.utils.http_clients.get_{n}_client", return_value=clients[n]) for n in SIDECARS]


def _with(patches, coro_fn):
    async def run():
        for p in patches:
            p.start()
        try:
            return await coro_fn()
        finally:
            for p in reversed(patches):
                p.stop()
    return asyncio.run(run())


# ── 1. the sidecar probe is cached ───────────────────────────────────────

def test_n_polls_within_the_ttl_probe_each_sidecar_once() -> None:
    sc = _Sidecars()

    async def polls():
        return [[await health_mod._check_sidecar_cached(n) for n in SIDECARS] for _ in range(10)]
    readings = _with(sc.patches(), polls)
    assert sc.hits == {n: 1 for n in SIDECARS}
    assert all(r["status"] == "up" for poll in readings for r in poll)
    assert "cached_age_s" not in readings[0][0] and readings[-1][0]["cached_age_s"] == 0   # a reused reading says so


def test_after_the_ttl_each_sidecar_is_probed_again_and_a_state_change_shows() -> None:
    sc = _Sidecars()

    async def polls():
        first = await health_mod._check_sidecar_cached("verilator")
        sc.state["verilator"] = "refuse"               # the sidecar goes down
        within = await health_mod._check_sidecar_cached("verilator")
        at, out = health_mod._sidecar_probe_cache["verilator"]
        health_mod._sidecar_probe_cache["verilator"] = (at - health_mod._SIDECAR_PROBE_TTL_S, out)   # TTL elapsed
        after = await health_mod._check_sidecar_cached("verilator")
        sc.state["verilator"] = 200                    # and comes back
        at, out = health_mod._sidecar_probe_cache["verilator"]
        health_mod._sidecar_probe_cache["verilator"] = (at - health_mod._SIDECAR_PROBE_TTL_S, out)
        back = await health_mod._check_sidecar_cached("verilator")
        return first, within, after, back
    first, within, after, back = _with(sc.patches(), polls)
    assert (first["status"], within["status"], after["status"], back["status"]) == ("up", "up", "down", "up")
    assert sc.hits["verilator"] == 3
    assert health_mod._SIDECAR_PROBE_TTL_S <= 30.0     # the documented bound on how late a change shows


@pytest.mark.parametrize("answer", ["refuse", 503])
def test_a_down_sidecar_shows_down(answer) -> None:
    sc = _Sidecars()
    sc.state["symbiyosys"] = answer

    async def polls():
        return [await health_mod._check_sidecar_cached("symbiyosys") for _ in range(5)]
    out = _with(sc.patches(), polls)
    assert [r["status"] for r in out] == ["down"] * 5
    assert sc.hits["symbiyosys"] == 1                  # a down reading is cached too: no reprobe every poll


def test_concurrent_polls_on_an_expired_reading_share_one_probe() -> None:
    sc = _Sidecars()
    sc.delay = 0.05                                    # the probe is in flight while the other polls arrive

    async def polls():
        return await asyncio.gather(*(health_mod._check_sidecar_cached("ngspice") for _ in range(8)))
    out = _with(sc.patches(), polls)
    assert sc.hits["ngspice"] == 1
    assert [r["status"] for r in out] == ["up"] * 8


# ── driving the real /health handler ──────────────────────────────────────

def _health_patches(sc: _Sidecars, ollama_hits: list[int]):
    mock_conn = AsyncMock()
    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=mock_conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    engine = MagicMock()
    engine.connect.return_value = cm
    milvus = MagicMock()
    milvus.list_collections.return_value = ["toon_v2"]
    milvus.get_collection_stats.return_value = {"row_count": 8}
    cache = MagicMock()
    cache.stats = {}
    redis = AsyncMock()
    redis.dbsize = AsyncMock(return_value=1)
    cache._get_redis = AsyncMock(return_value=redis)

    async def tags(request: httpx.Request) -> httpx.Response:
        ollama_hits[0] += 1
        return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
    ollama = httpx.AsyncClient(transport=httpx.MockTransport(tags))
    return [patch("app.main.engine", engine), patch("app.rerankers.reranker_load_failed", return_value=False),
            patch("app.utils.http_clients.get_ollama_client", return_value=ollama),
            patch("app.main.get_milvus_client", return_value=milvus),
            patch("app.utils.embedding_cache.get_cache", return_value=cache), *sc.patches()]


def _call_health_n(n: int, sc: _Sidecars) -> list[dict]:
    from app.main import app, health
    ollama_hits = [0]

    async def polls():
        old = getattr(app, "state", None)
        app.state = SimpleNamespace(reranker_prewarmed_at="2026-11-01T00:00:00+00:00", reranker_prewarm_elapsed_s=1.0,
                                    reranker_prewarm_error=None, reranker_prewarm_skipped=False)
        try:
            return [await health(_keyed_request()) for _ in range(n)]
        finally:
            app.state = old
    return _with(_health_patches(sc, ollama_hits), polls)


def test_n_health_polls_probe_each_sidecar_once() -> None:
    sc = _Sidecars()
    out = _call_health_n(6, sc)
    assert sc.hits == {n: 1 for n in SIDECARS}
    for r in out:
        assert all(r["checks"][n]["status"] == "up" for n in SIDECARS)
        assert r["status"] == "healthy"


# ── 2. httpx's per-request INFO line ─────────────────────────────────────

def _httpx_get(status: int) -> None:
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status))) as c:
            await c.get("http://upstream-feed.lab.test/v1/items")
    asyncio.run(go())


def test_httpx_success_lines_are_dropped_and_error_answers_still_log(caplog) -> None:
    quiet_chatty_libraries()
    caplog.set_level(logging.INFO)                     # the root at INFO, as the engine runs
    for st in (200, 204, 302, 404, 503):
        _httpx_get(st)
    lines = [r.getMessage() for r in caplog.records if r.name == "httpx"]
    assert len(lines) == 2, lines
    assert '"HTTP/1.1 404 Not Found"' in lines[0] and '"HTTP/1.1 503 Service Unavailable"' in lines[1]


def test_httpx_success_lines_come_back_under_a_debug_override(caplog) -> None:
    quiet_chatty_libraries()
    caplog.set_level(logging.DEBUG)                    # PATCH /config/log-level DEBUG
    _httpx_get(200)
    assert [r for r in caplog.records if r.name == "httpx" and "200 OK" in r.getMessage()]


def test_the_mcp_clients_httpx2_line_is_filtered_the_same_way(caplog) -> None:
    quiet_chatty_libraries()
    caplog.set_level(logging.INFO)
    lg = logging.getLogger("httpx2")
    fmt = 'HTTP Request: %s %s "%s %d %s"'
    lg.info(fmt, "POST", "http://runner.lab.test:8765/mcp", "HTTP/1.1", 200, "OK")
    lg.info(fmt, "POST", "http://runner.lab.test:8765/mcp", "HTTP/1.1", 502, "Bad Gateway")
    assert [r.getMessage() for r in caplog.records if r.name == "httpx2"] == [
        'HTTP Request: POST http://runner.lab.test:8765/mcp "HTTP/1.1 502 Bad Gateway"']
    assert logging.getLogger("httpcore").getEffectiveLevel() == logging.WARNING


# ── 3. the poll access lines ─────────────────────────────────────────────

@pytest.fixture
def poll_app():
    from app.authz import Principal
    from app.routers.status import get_work

    class _Rows(list):
        pass

    db = MagicMock()
    db.execute = AsyncMock(side_effect=lambda *a, **k: _Rows())
    app = FastAPI()
    app.add_middleware(PerformanceMiddleware)

    async def _work(principal=Depends(lambda: Principal(identity="op-a", role="admin"))):
        return await get_work(db=db, principal=principal)
    app.get("/work")(_work)
    app.get("/jobs")(lambda: {"jobs": []})
    app.get("/status")(lambda: {"total_jobs": 0})
    app.get("/auth/account/status")(lambda: {"ok": True})

    @app.get("/jobs/broken")
    async def broken():
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail="down")

    @app.get("/status/missing")
    async def missing():
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="nope")
    return app


def _perf(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "scaffold.perf"]


@pytest.mark.parametrize("path", ["/work", "/jobs", "/status", "/auth/account/status"])
def test_a_routine_poll_logs_its_access_line_at_debug(poll_app, caplog, path) -> None:
    caplog.set_level(logging.DEBUG)
    assert TestClient(poll_app).get(path).status_code == 200
    assert [r.levelno for r in _perf(caplog)] == [logging.DEBUG]


def test_work_queried_is_debug(poll_app, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    TestClient(poll_app).get("/work")
    q = [r for r in caplog.records if r.getMessage().startswith("work_queried")]
    assert [r.levelno for r in q] == [logging.DEBUG]


def test_a_slow_poll_logs_at_info(poll_app, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    with patch("app.middleware.performance._POLL_SLOW_MS", 0):
        TestClient(poll_app).get("/jobs")
    assert [r.levelno for r in _perf(caplog)] == [logging.INFO]


def test_failed_polls_still_log(caplog) -> None:
    from app.middleware.performance import poll_log_level
    assert poll_log_level("GET", "/jobs", 503, 3) == logging.WARNING
    assert poll_log_level("GET", "/health", 503, 3) == logging.WARNING
    assert poll_log_level("GET", "/status", 404, 3) == logging.INFO
    assert poll_log_level("GET", "/work", 401, 3) == logging.INFO
    assert poll_log_level("POST", "/jobs", 200, 3) == logging.INFO          # a write is not a poll
    assert poll_log_level("GET", "/jobs/j-1/dag", 200, 3) == logging.INFO   # nor a sub-path


def test_a_non_2xx_answer_through_the_middleware_is_not_debug(poll_app, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    with patch("app.middleware.performance._POLL_PATHS",
               frozenset({"/jobs/broken", "/status/missing"})):
        c = TestClient(poll_app)
        c.get("/jobs/broken")
        c.get("/status/missing")
    assert [r.levelno for r in _perf(caplog)] == [logging.WARNING, logging.INFO]


# ── measured: N simulated SPA polls ─────────────────────────────────────

N_POLLS = 30


def test_n_simulated_polls_write_no_info_line(poll_app, caplog) -> None:
    """One SPA tick = /health (3 sidecars + Ollama tags over real httpx) + /work + /jobs + /status. N ticks at the
    engine's INFO level reach the log as zero lines from these sources (before: 9 per tick — see the PR)."""
    quiet_chatty_libraries()
    caplog.set_level(logging.INFO)
    sc = _Sidecars()
    client = TestClient(poll_app)
    for _ in range(N_POLLS):
        _call_health_n(1, sc)
        for p in ("/work", "/jobs", "/status"):
            client.get(p)
    watched = [r for r in caplog.records
               if r.name in ("httpx", "scaffold.perf", "scaffold.routers.status") and r.levelno >= logging.INFO]
    assert watched == [], [r.getMessage() for r in watched][:5]
    assert sc.hits == {n: 1 for n in SIDECARS}
