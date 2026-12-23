"""§17.2072 — a Postgres that is starting up or full answers 503, not 500.

§17.2070 typed a connect that times out or is refused at the socket. Two more
"not now" refusals happen DURING the connect, from a Postgres that is up and
speaking the protocol:

  * SQLSTATE 57P03 "the database system is starting up" — every host or
    container restart opens this window (asyncpg ``CannotConnectNowError``);
  * SQLSTATE 53300 "sorry, too many clients already" (asyncpg
    ``TooManyConnectionsError``).

Measured (SQLAlchemy 2.1.9, asyncpg 0.32.0): the asyncpg dialect re-raises the
asyncpg error from its connect as ``AsyncAdapt_asyncpg_dbapi.Error`` *from*
the asyncpg error; that is what the ``do_connect`` hook sees, and the caller
gets ``sqlalchemy.exc.DBAPIError`` — not an OSError, so pre-fix the client got
``500 {"error": "DBAPIError"}``.

The hit tests drive the PRODUCTION app (``app.main.app``: middleware stack,
the real ``/status`` route, ``get_db``, the engine and its connect hook) with a
real asyncpg connect against a tiny fake Postgres on a local socket that
answers the startup message with a genuine ``ErrorResponse`` carrying the
SQLSTATE. The only test seam is an extra ``do_connect`` listener, inserted
ahead of the production one, that points the connect at that socket.
"""
from __future__ import annotations

import asyncio
import socket
import struct
import threading
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import asyncpg
import pytest
from fastapi import Depends, FastAPI
from tests._admin_caller import admin_caller
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError

from app import database as db_mod
from app.auth import require_api_key
from app.authz import ROLE_ADMIN, Principal, get_principal
from app.database import async_session, engine
from app.main import app as production_app
from app.middleware.error_logging import ErrorLoggingMiddleware


# ── a fake Postgres that refuses the startup with a SQLSTATE ──────────

_SSL_REQUEST = 80877103
_GSSENC_REQUEST = 80877104


@contextmanager
def _fake_postgres(sqlstate: str, message: str):
    """Listen on 127.0.0.1; for each connect, decline SSL/GSS ('N'), read the
    StartupMessage and answer it with a FATAL ErrorResponse — the bytes a real
    Postgres sends while starting up (57P03) or full (53300)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)

    def _recv_exact(c: socket.socket, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = c.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("client went away")
            buf += chunk
        return buf

    def _serve_one(c: socket.socket) -> None:
        with c:
            try:
                while True:
                    (n,) = struct.unpack("!I", _recv_exact(c, 4))
                    body = _recv_exact(c, n - 4)
                    (code,) = struct.unpack("!I", body[:4])
                    if code in (_SSL_REQUEST, _GSSENC_REQUEST):
                        c.sendall(b"N")
                        continue
                    fields = (
                        b"SFATAL\0VFATAL\0C" + sqlstate.encode() + b"\0M"
                        + message.encode() + b"\0\0"
                    )
                    c.sendall(b"E" + struct.pack("!I", len(fields) + 4) + fields)
                    return
            except OSError:
                return

    def _accept_loop() -> None:
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=_serve_one, args=(c,), daemon=True).start()

    threading.Thread(target=_accept_loop, daemon=True).start()
    try:
        yield srv.getsockname()[1]
    finally:
        srv.close()


@contextmanager
def _postgres_at(port: int, timeout: float = 2.0):
    """Point the PRODUCTION engine's connects at 127.0.0.1:port (the same seam
    as the §17.2070 tests: dialect events ignore ``insert=True``, so the
    production hook is re-added after the redirect)."""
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


_STARTING = ("57P03", "the database system is starting up")
_FULL = ("53300", "sorry, too many clients already")
_BAD_PASSWORD = ("28P01", 'password authentication failed for user "scaffold"')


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
    production_app.dependency_overrides[require_api_key] = lambda: None
    production_app.dependency_overrides[get_principal] = (
        lambda: Principal(identity="op", role=ROLE_ADMIN)
    )
    try:
        yield TestClient(production_app, raise_server_exceptions=False)
    finally:
        production_app.dependency_overrides.clear()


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


async def _select_one() -> None:
    async with async_session() as s:
        await s.execute(text("SELECT 1"))


# ── hits ──────────────────────────────────────────────────────────────


def test_a_postgres_starting_up_on_status_is_a_503_naming_postgres(prod_client, captured):
    with _fake_postgres(*_STARTING) as port, _postgres_at(port):
        r = prod_client.get("/status")
    _assert_postgres_503(r, "/status")
    row = _row(captured)
    assert row["error_type"] == "transient"
    msg = row["error_message"]
    assert msg.startswith("GET /status")
    assert "DatabaseStarting" in msg
    assert "CannotConnectNowError 57P03" in msg
    assert "starting up" in msg


def test_a_postgres_with_every_slot_taken_on_status_is_a_503_naming_postgres(prod_client, captured):
    with _fake_postgres(*_FULL) as port, _postgres_at(port):
        r = prod_client.get("/status")
    _assert_postgres_503(r, "/status")
    row = _row(captured)
    assert row["error_type"] == "transient"
    assert "DatabaseFull" in row["error_message"]
    assert "TooManyConnectionsError 53300" in row["error_message"]


@pytest.mark.parametrize(
    "refusal, typed, pg_cls",
    [
        (_STARTING, "DatabaseStarting", asyncpg.exceptions.CannotConnectNowError),
        (_FULL, "DatabaseFull", asyncpg.exceptions.TooManyConnectionsError),
    ],
)
def test_the_typed_refusal_is_still_caught_by_existing_catchers(refusal, typed, pg_cls):
    """The §17.1874 frontier-claim retry catches (TimeoutError, OSError,
    DBAPIError): pre-fix these arrived as DBAPIError, now as an OSError —
    caught either way. The asyncpg error stays on the cause chain."""
    with _fake_postgres(*refusal) as port, _postgres_at(port):
        with pytest.raises((TimeoutError, OSError, DBAPIError)) as ei:
            asyncio.run(_select_one())
    exc = ei.value
    assert type(exc).__name__ == typed
    assert isinstance(exc, db_mod.DatabaseUnavailable)
    assert isinstance(exc, ConnectionError)
    assert isinstance(exc.__cause__.__cause__, pg_cls)


# ── correct misses ────────────────────────────────────────────────────


def test_a_wrong_password_is_not_unavailable_and_stays_a_500(prod_client, captured):
    """28P01 is refused at the same point of the connect, but a wrong
    password does not clear by itself: it stays the DBAPIError it was."""
    with _fake_postgres(*_BAD_PASSWORD) as port, _postgres_at(port):
        r = prod_client.get("/status")
        with pytest.raises(DBAPIError) as ei:
            asyncio.run(_select_one())
    assert r.status_code == 500, r.text
    assert r.json()["error"] == "internal_error"   # §17.2607 — no admin principal on this request: generic body
    assert not isinstance(ei.value, OSError)
    assert isinstance(ei.value.orig.__cause__, asyncpg.exceptions.InvalidPasswordError)


def _app_raising(exc: BaseException) -> FastAPI:
    app = FastAPI(dependencies=[Depends(admin_caller)])   # §17.2607 — the operator reads what failed
    app.add_middleware(ErrorLoggingMiddleware)

    @app.get("/boom")
    async def boom():
        raise exc

    return app


@pytest.mark.parametrize(
    "exc",
    [
        asyncpg.exceptions.CannotConnectNowError("the database system is starting up"),
        asyncpg.exceptions.TooManyConnectionsError("sorry, too many clients already"),
    ],
)
def test_the_same_asyncpg_class_raised_outside_the_connect_stays_a_500(exc, captured):
    """Only the connect hook types; the class alone, raised by handler code,
    is not read as "postgres down"."""
    r = TestClient(_app_raising(exc), raise_server_exceptions=False).get("/boom")
    assert r.status_code == 500
    assert r.json()["error"] == type(exc).__name__


def test_an_unrelated_asyncpg_error_from_a_real_query_stays_a_500(captured):
    """A real query against the test database that Postgres rejects (42P01)
    goes through the production engine and its hook untouched."""
    app = FastAPI(dependencies=[Depends(admin_caller)])   # §17.2607 — the operator reads what failed
    app.add_middleware(ErrorLoggingMiddleware)

    @app.get("/bad-sql")
    async def bad_sql():
        async with async_session() as s:
            await s.execute(text("SELECT * FROM no_such_table_17_2072"))

    r = TestClient(app, raise_server_exceptions=False).get("/bad-sql")
    assert r.status_code == 500, r.text
    assert r.json()["error"] == "ProgrammingError"
    row = _row(captured)
    assert 'relation "no_such_table_17_2072" does not exist' in row["error_message"]
    assert row["error_type"] == "unrecoverable"
