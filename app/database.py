"""Async database connection and session management."""
import sys
from typing import AsyncGenerator

from asyncpg.exceptions import CannotConnectNowError, TooManyConnectionsError
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings

# §17.808 — under pytest, `with TestClient(app)` runs the app lifespan on a
# FRESH event loop per instance (Starlette drives it through an anyio
# BlockingPortal). A pooled asyncpg connection created on one test's loop and
# then reused by the next test's lifespan raises "attached to a different loop"
# / "Connection._cancel was never awaited" — which surfaced as
# `migrations_hook_crashed` plus ~99 web-test setup ERRORs in the §17.807
# baseline. NullPool makes every checkout a fresh connection bound to the
# CURRENT loop and fully closed on return, so nothing crosses loops. This
# mirrors the per-test httpx-client re-seed in tests/conftest.py
# (`_init_shared_http_clients`). The live orchestrator process imports this
# module WITHOUT pytest loaded, so production keeps the real connection pool —
# `"pytest" in sys.modules` is true only inside the test process, and is
# already set by the time conftest eager-loads `app` at collection start.
_UNDER_PYTEST = "pytest" in sys.modules

_engine_kwargs: dict = {
    "echo": (settings.log_level.lower() == "debug"),
    # §17.179 — cap the asyncpg connect handshake. Default is 60 s, which under
    # an unreachable Postgres host (e.g. cloud-CI smoke where `scaffold-postgres`
    # is NXDOMAIN) makes every async_session() open block for a full minute
    # before raising. Healthy localhost connects complete in milliseconds.
    # §17.179 follow-up (2026-05-23): lowered 5 → 2 s to match the tightened
    # lifespan probe cap (_STARTUP_PROBE_TIMEOUT_S=2.0 in app/main.py). This is
    # the connect timeout only — per-query budgets stay unbounded.
    "connect_args": {"timeout": 2, "server_settings": None},
}


def server_settings() -> dict[str, str]:
    """§17.2602 — the Postgres session limits every engine connection is opened with (0 = not set: the server's
    default, unlimited). Values are milliseconds, sent as asyncpg ``server_settings`` at connect."""
    wanted = {
        "statement_timeout": settings.db_statement_timeout_ms,
        "idle_in_transaction_session_timeout": settings.db_idle_in_transaction_timeout_ms,
        "lock_timeout": settings.db_lock_timeout_ms,
    }
    return {k: str(int(v)) for k, v in wanted.items() if v}


_engine_kwargs["connect_args"]["server_settings"] = server_settings()
if _UNDER_PYTEST:
    # No pool → no connection survives to be reused on a different loop.
    # pool_size/max_overflow are invalid with NullPool, so they're omitted here.
    _engine_kwargs["poolclass"] = NullPool
else:
    _engine_kwargs["pool_size"] = 10
    _engine_kwargs["max_overflow"] = 20
    _engine_kwargs["pool_pre_ping"] = True
    _engine_kwargs["pool_timeout"] = settings.db_pool_timeout_s      # §17.2602 — explicit, configurable

engine = create_async_engine(settings.database_url, **_engine_kwargs)


class DatabaseUnavailable(OSError):
    """§17.2070 — Postgres did not give the engine a connection.

    Raised ONLY from the engine's connect hook below, so the type alone says
    "the connect to Postgres failed" — no traceback text is read to know it.
    The HTTP error middleware maps it to 503 ``upstream_unreachable`` with
    ``service: postgres``. It stays an ``OSError`` (and the two concrete
    classes stay a ``TimeoutError`` / ``ConnectionError``) so every existing
    ``except (TimeoutError, OSError, ...)`` around a database call — e.g. the
    §17.1874 frontier-claim retry — still catches it, and §17.2068's
    error_type (``timeout`` / ``transient``) is unchanged. §17.2072's
    ``DatabaseStarting`` / ``DatabaseFull`` are ``ConnectionError``s too
    (``transient``); before, they reached callers as a ``DBAPIError``, which
    the same retry also caught.
    """


class DatabaseConnectTimeout(DatabaseUnavailable, TimeoutError):
    """The asyncpg connect handshake hit the ``connect_args`` timeout."""


class DatabaseUnreachable(DatabaseUnavailable, ConnectionError):
    """The connect was refused / reset, or the host did not resolve."""


class DatabaseStarting(DatabaseUnavailable, ConnectionError):
    """§17.2072 — Postgres answered the connect with SQLSTATE 57P03 ("the
    database system is starting up" / recovering / shutting down): asyncpg's
    ``CannotConnectNowError``. Every host or container restart opens this
    window; it closes by itself."""


class DatabaseFull(DatabaseUnavailable, ConnectionError):
    """§17.2072 — Postgres refused the connect with SQLSTATE 53300 ("sorry,
    too many clients already" / slots reserved): asyncpg's
    ``TooManyConnectionsError``. Every slot is taken; it clears when one is
    released."""


# §17.2072 — the server-side refusals of a connect that mean "not now", not
# "never" (an auth or protocol error is the second kind and stays untyped).
_REFUSED_FOR_NOW = (
    (CannotConnectNowError, DatabaseStarting),
    (TooManyConnectionsError, DatabaseFull),
)


def _refused_for_now(exc: BaseException) -> tuple[type[DatabaseUnavailable], BaseException] | None:
    """(typed class, asyncpg error) for a connect Postgres refused for now, or None.

    SQLAlchemy's asyncpg dialect (2.1) re-raises asyncpg's error from its
    connect as ``AsyncAdapt_asyncpg_dbapi.Error`` *from* the original, so the
    asyncpg class is the ``__cause__``; a dialect that passes it through bare
    is matched on the exception itself."""
    for candidate in (exc, exc.__cause__):
        if candidate is None:                   # §17.2072b — no cause: nothing to match (and pyright narrows)
            continue
        for pg_cls, typed in _REFUSED_FOR_NOW:
            if isinstance(candidate, pg_cls):
                return typed, candidate
    return None


@event.listens_for(engine.sync_engine, "do_connect")
def _connect_or_unavailable(dialect, _conn_rec, cargs, cparams):
    """§17.2070 — make the dialect's connect, typing a failure to reach Postgres.

    asyncpg's connect raises a bare ``TimeoutError`` (``asyncio.timeout``'s,
    ``from CancelledError``) or a raw ``OSError`` (refused, reset, DNS), and
    SQLAlchemy passes both through unwrapped — identical to a ``TimeoutError``
    raised by any other code in a handler. This hook runs for every new pool
    connection and nowhere else, so what it re-raises is a failure to OBTAIN a
    connection and nothing more. A ``CancelledError`` (an outer timeout, a
    client disconnect) is a BaseException and passes through untouched.
    §17.2072 — Postgres refusing the connect FOR NOW (57P03 starting up,
    53300 too many clients) is typed too; an auth or protocol error is not,
    and stays as it is (a wrong password is not "unavailable").
    """
    try:
        return dialect.connect(*cargs, **cparams)
    except DatabaseUnavailable:
        raise
    except TimeoutError as exc:
        raise DatabaseConnectTimeout(
            f"postgres did not accept a connection within {cparams.get('timeout')}s"
        ) from exc
    except OSError as exc:
        raise DatabaseUnreachable("postgres could not be reached") from exc
    except Exception as exc:
        refused = _refused_for_now(exc)
        if refused is None:
            raise
        typed, pg = refused
        raise typed(
            f"postgres refused the connection for now "
            f"({type(pg).__name__} {getattr(pg, 'sqlstate', '?')}): {pg}"
        ) from exc

async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency — yields an async database session.

    Callers commit explicitly. Teardown rolls back on ANY unhandled
    exception, including ``asyncio.CancelledError``.

    §17.274 — must catch ``BaseException``, not ``Exception``.
    ``CancelledError`` is a ``BaseException`` subclass (not Exception);
    Starlette raises it when the client disconnects mid-request. The
    pre-§17.274 ``except Exception`` would let CancelledError leak past
    the rollback, leaving the transaction in an inconsistent state and
    holding row-level locks until the connection's eventual GC.
    """
    async with async_session() as session:
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise
