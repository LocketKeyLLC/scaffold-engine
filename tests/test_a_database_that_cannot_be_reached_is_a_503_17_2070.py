"""§17.2070 — a Postgres that cannot be reached answers 503, not 500.

Live evidence (laptop engine's own error_logs, 2026-10-27 → 11-24): 59 rows,
mostly ``GET /status`` and one ``GET /jobs``, every one asyncpg's 2 s connect
timing out; the client got ``500 {"error":"TimeoutError","message":""}``. The
§17.183 typed upstream path (503 ``upstream_unreachable`` naming the service)
covered only httpx and Milvus.

The signal is the engine's own ``do_connect`` hook (app/database.py): only a
failure to OBTAIN a connection is re-raised as ``DatabaseUnavailable``; a pool
checkout timeout is ``sqlalchemy.exc.TimeoutError``, which only a pool raises.
A ``TimeoutError`` from anything else stays what it was.

The hit tests drive the PRODUCTION app (``app.main.app``: its middleware stack,
the real ``/status`` route, the real ``get_db`` and engine) with a real asyncpg
connect against a local socket — one that listens and never answers, and one
nobody listens on. The only test seam is an extra ``do_connect`` listener,
inserted ahead of the production one, that points the connect at that socket.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import time
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import httpx
import pytest
from fastapi import Depends, FastAPI
from tests._admin_caller import admin_caller
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy import exc as sa_exc
from sqlalchemy.pool import QueuePool

from app import database as db_mod
from app.auth import require_api_key
from app.authz import ROLE_ADMIN, Principal, get_principal
from app.config import settings
from app.database import async_session, engine, get_db
from app.main import app as production_app
from app.middleware.error_logging import ErrorLoggingMiddleware


# ── fixtures / helpers ────────────────────────────────────────────────


@pytest.fixture
def captured():
    """Patch only the middleware's async_session; the session mock's
    execute() receives the error_logs INSERT's bind params."""
    session = mock_session()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=None)
    with patch("app.middleware.error_logging.async_session", return_value=cm):
        yield session


@pytest.fixture
def prod_client():
    """The production app without its lifespan (no DB at startup); the key
    check and principal are fixed so /status reaches its own get_db."""
    production_app.dependency_overrides[require_api_key] = lambda: None
    production_app.dependency_overrides[get_principal] = (
        lambda: Principal(identity="op", role=ROLE_ADMIN)
    )
    try:
        yield TestClient(production_app, raise_server_exceptions=False)
    finally:
        production_app.dependency_overrides.clear()


@contextmanager
def _silent_socket():
    """A port that completes the TCP handshake (kernel backlog) and never
    says a word — asyncpg waits for the server's first message and times out,
    the live row's shape."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(8)
    try:
        yield s.getsockname()[1]
    finally:
        s.close()


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@contextmanager
def _postgres_at(port: int, timeout: float):
    """Point the PRODUCTION engine's connects at 127.0.0.1:port. Registered
    ahead of the production do_connect hook (dialect events ignore
    ``insert=True``, so the production hook is re-added after it), it only
    edits the connect params; the production hook — when there is one —
    still makes (and types) the connect. On a tree without it the dialect's
    own connect runs with the edited params."""
    prod = getattr(db_mod, "_connect_or_unavailable", None)

    def _redirect(dialect, conn_rec, cargs, cparams):
        cparams.update(host="127.0.0.1", port=port, timeout=timeout)

    if prod is not None:
        event.remove(engine.sync_engine, "do_connect", prod)
    event.listen(engine.sync_engine, "do_connect", _redirect)
    if prod is not None:
        event.listen(engine.sync_engine, "do_connect", prod)
    try:
        yield
    finally:
        event.remove(engine.sync_engine, "do_connect", _redirect)
        if prod is not None:
            event.remove(engine.sync_engine, "do_connect", prod)
            event.listen(engine.sync_engine, "do_connect", prod)


def _row(session) -> dict:
    session.execute.assert_awaited_once()
    return session.execute.await_args.args[1]


def _assert_postgres_503(r, path: str) -> None:
    assert r.status_code == 503, (r.status_code, r.text)
    body = r.json()
    assert body["error"] == "upstream_unreachable"
    assert body["service"] == "postgres"
    assert body["path"] == path
    assert "scaffold-postgres" in body["hint"]


# ── hits: a Postgres the engine cannot get a connection from ─────────


def test_a_postgres_connect_timeout_on_status_is_a_503_naming_postgres(prod_client, captured):
    with _silent_socket() as port, _postgres_at(port, timeout=0.3):
        r = prod_client.get("/status")
    _assert_postgres_503(r, "/status")
    # §17.2068's row is kept: a timeout, naming the request and the cause.
    row = _row(captured)
    assert row["error_type"] == "timeout"
    msg = row["error_message"]
    assert msg.startswith("GET /status")
    assert "DatabaseConnectTimeout" in msg and "caused by TimeoutError" in msg


def test_a_refused_postgres_connection_on_status_is_a_503_naming_postgres(prod_client, captured):
    with _postgres_at(_closed_port(), timeout=0.3):
        r = prod_client.get("/status")
    _assert_postgres_503(r, "/status")
    row = _row(captured)
    assert row["error_type"] == "transient"
    assert "DatabaseUnreachable" in row["error_message"]
    assert "ConnectionRefusedError" in row["error_message"]


def test_a_pool_checkout_timeout_is_a_503_naming_postgres(prod_client, captured):
    """A real SQLAlchemy pool with its one connection held: the checkout
    waits pool_timeout and raises sqlalchemy.exc.TimeoutError."""
    pool = QueuePool(MagicMock, pool_size=1, max_overflow=0, timeout=0.1)
    held = pool.connect()

    async def _exhausted_db():
        pool.connect()
        yield None

    production_app.dependency_overrides[get_db] = _exhausted_db
    r = prod_client.get("/status")
    held.close()
    _assert_postgres_503(r, "/status")
    assert _row(captured)["error_type"] == "timeout"


def test_the_typed_connect_failure_is_still_a_timeout_and_an_oserror():
    """Existing catchers around DB calls — the §17.1874 frontier-claim retry
    catches (TimeoutError, OSError, DBAPIError) — must still catch it."""
    async def _go():
        async with async_session() as s:
            await s.execute(text("SELECT 1"))

    with _silent_socket() as port, _postgres_at(port, timeout=0.2):
        with pytest.raises(TimeoutError):
            asyncio.run(_go())
    with _postgres_at(_closed_port(), timeout=0.2):
        with pytest.raises(ConnectionError):
            asyncio.run(_go())


def test_the_row_write_to_a_down_postgres_falls_back_without_a_second_long_wait(prod_client, caplog):
    """Nothing patched: the error_logs write goes to the same unreachable
    Postgres, fails within its budget, and the §17.263 journald fallback
    carries the context."""
    with caplog.at_level(logging.ERROR, logger="scaffold.errors"), \
            _silent_socket() as port, _postgres_at(port, timeout=0.3):
        t0 = time.monotonic()
        r = prod_client.get("/status")
        elapsed = time.monotonic() - t0
    _assert_postgres_503(r, "/status")
    assert elapsed < 3.0, elapsed
    fallback = [m.getMessage() for m in caplog.records
                if "error_log_db_write_failed:" in m.getMessage()]
    assert fallback, [m.getMessage() for m in caplog.records]
    assert "DatabaseConnectTimeout" in fallback[0]
    assert "path=/status" in fallback[0]


def test_a_row_write_that_hangs_after_a_pool_timeout_is_cut_off():
    """A pool-checkout timeout means the row write would wait pool_timeout
    (30 s) again; it gets the short budget instead."""
    async def _hang(*_a, **_k):
        await asyncio.sleep(20)

    session = mock_session()
    session.execute = _hang
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=None)
    app = _app_raising(sa_exc.TimeoutError("QueuePool limit of size 10 overflow 20 reached"))
    with patch("app.middleware.error_logging.async_session", return_value=cm):
        t0 = time.monotonic()
        r = TestClient(app, raise_server_exceptions=False).get("/boom")
        elapsed = time.monotonic() - t0
    _assert_postgres_503(r, "/boom")
    assert elapsed < 5.0, elapsed


# ── correct misses: a timeout that is not Postgres refusing a connection ─


def _app_raising(exc: BaseException) -> FastAPI:
    app = FastAPI(dependencies=[Depends(admin_caller)])   # §17.2607 — the operator reads what failed
    app.add_middleware(ErrorLoggingMiddleware)

    @app.get("/boom")
    async def boom():
        raise exc

    return app


def test_a_bare_timeout_error_from_handler_code_stays_a_500(captured):
    r = TestClient(_app_raising(TimeoutError()), raise_server_exceptions=False).get("/boom")
    assert r.status_code == 500
    assert r.json()["error"] == "TimeoutError"
    assert _row(captured)["error_type"] == "timeout"


def test_a_handlers_own_timeout_around_a_slow_connect_is_not_postgres_down(captured):
    """The handler's own asyncio.timeout expires while the connect is still
    waiting: the connect is CANCELLED (a BaseException the hook lets through)
    and the TimeoutError is the handler's — not a failure to obtain a
    connection, so it is not typed as one."""
    app = FastAPI(dependencies=[Depends(admin_caller)])   # §17.2607 — the operator reads what failed
    app.add_middleware(ErrorLoggingMiddleware)

    @app.get("/budget")
    async def budget():
        async with asyncio.timeout(0.2):
            async with async_session() as s:
                await s.execute(text("SELECT 1"))

    with _silent_socket() as port, _postgres_at(port, timeout=5.0):
        r = TestClient(app, raise_server_exceptions=False).get("/budget")
    assert r.status_code == 500
    assert r.json()["error"] == "TimeoutError"


def test_an_httpx_timeout_to_ollama_keeps_its_own_mapping(captured):
    exc = httpx.ReadTimeout(
        "slow", request=httpx.Request("GET", settings.ollama_base_url + "/api/chat"))
    r = TestClient(_app_raising(exc), raise_server_exceptions=False).get("/boom")
    assert r.status_code == 503
    assert r.json()["service"] == "ollama"


def test_an_httpx_timeout_to_an_unknown_host_stays_a_500(captured):
    exc = httpx.ConnectTimeout(
        "slow", request=httpx.Request("GET", "http://some.other.host:9999/"))
    r = TestClient(_app_raising(exc), raise_server_exceptions=False).get("/boom")
    assert r.status_code == 500
    assert r.json()["error"] == "ConnectTimeout"


def test_a_runtime_error_stays_a_500(captured):
    r = TestClient(_app_raising(RuntimeError("bug")), raise_server_exceptions=False).get("/boom")
    assert r.status_code == 500
    assert r.json()["error"] == "RuntimeError"


def test_a_raw_connection_refused_from_handler_code_stays_a_500(captured):
    """A refused connect to some other service (not via the engine) is not
    Postgres."""
    r = TestClient(_app_raising(ConnectionRefusedError(111, "Connect call failed")),
                   raise_server_exceptions=False).get("/boom")
    assert r.status_code == 500
