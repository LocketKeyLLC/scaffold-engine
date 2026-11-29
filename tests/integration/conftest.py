"""Integration-test fixtures.

These tests hit the real Postgres container (``scaffold-postgres``) and the
real schema rather than the dict-mock ``make_mock_db`` used elsewhere in the
suite.

Isolation: each test records the job IDs it touches via the ``track_job`` /
``insert_job`` fixtures. A teardown fixture deletes those rows (and cascades
to ``dag_nodes`` via ``ON DELETE CASCADE``). No savepoint magic — production
code opens its own sessions, so we let it commit and clean up afterward.

asyncpg pool isolation (#flake-2026-05-06): even with the session-scoped
event loop set in pyproject.toml, the engine.dispose() autouse below
catches a residual cross-loop case where SQLAlchemy's pool tries to
``_close_connection`` on a connection whose original asyncio loop has
moved on, raising ``RuntimeError: Event loop is closed`` from
``asyncpg/connection.py:_cancel_current_command``. Disposing the pool
before each test forces a fresh asyncpg connection bound to the current
loop. Cost is one TCP handshake per test (~5 ms against scaffold-postgres);
the integration suite is small (~18 tests) so the overhead is negligible.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session, engine


def pytest_collection_modifyitems(items):
    """§17.828 (plan 7.5) — auto-mark everything in this directory `integration`.

    Cloud CI (test.yml) deselects these with ``-m "not integration"``; the
    marker replaces the old ``-k "not integration"`` node-id substring match,
    which only worked because the directory happens to be named
    "integration". This hook sees the whole session's items, so filter to
    files under this directory.
    """
    here = str(Path(__file__).parent)
    for item in items:
        if str(item.fspath).startswith(here):
            item.add_marker(pytest.mark.integration)


# §17.2064 — a live test that starts its OWN engine/helper subprocess writes
# their output to files under $ITEST_LOG_DIR (default /tmp). In a throwaway
# container that directory dies with the container, so a failure there left
# nothing but an assertion line: one "1 failed, 23 passed" on main 92c26e33
# could not be explained afterwards. A module that spawns processes names its
# log files in ``ITEST_LOGS``; when one of its tests fails (setup, call or
# teardown), the tail of each file is attached to the report, so the failure
# prints the engine's side of the story wherever it ran.
ITEST_LOG_TAIL_LINES = 150


def itest_log_tail(path: Path, lines: int = ITEST_LOG_TAIL_LINES) -> str:
    """The last ``lines`` lines of ``path``, or a line saying why there are none."""
    try:
        text_ = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return f"(no such file: {path})"
    except OSError as exc:
        return f"(unreadable: {path}: {exc})"
    tail = text_.splitlines()[-lines:]
    return "\n".join(tail) if tail else f"(empty: {path})"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if not report.failed:
        return
    names = getattr(getattr(item, "module", None), "ITEST_LOGS", ()) or ()
    if not names:
        return
    import os
    log_dir = Path(os.environ.get("ITEST_LOG_DIR", "/tmp"))
    for name in names:
        report.sections.append(
            (f"§17.2064 {name} (last {ITEST_LOG_TAIL_LINES} lines, {report.when})",
             itest_log_tail(log_dir / name)))


# §17.2082 — this lane runs on the TEST database with the LIVE Milvus, so it must
# never write the corpus. The class-level write guard (tests/conftest.py,
# tests/_live_write_guard.py) covers this process; the two fixtures below cover
# what it cannot. (1) Exemplar ingest + the orphan sweep are OFF, so an assist or
# run completion does not even try (test_assist_flow's completions ingested
# "Exemplar — job <id8> (assist_completed)" rows into the live corpus on every
# run). A test of those paths turns the valve on itself, with a fake client.
# (2) The engines and helpers the live tests start (`python -m uvicorn
# app.main:app`, inheriting os.environ) get the guard through
# tests/_corpus_guard_site/sitecustomize.py and the valves by env. Session
# scope so it is in os.environ before any module-scoped engine fixture copies it.
@pytest.fixture(scope="session", autouse=True)
def _corpus_guard_for_lane_subprocesses():
    import os

    from tests._live_write_guard import corpus_guard_subprocess_env

    lane_env = corpus_guard_subprocess_env()
    saved = {k: os.environ.get(k) for k in lane_env}
    os.environ.update(lane_env)
    yield lane_env
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(autouse=True)
def _no_exemplar_writes_in_this_lane(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "exemplar_ingest_enabled", False)
    monkeypatch.setattr(settings, "exemplar_orphan_sweep_enabled", False)


_ORCH_REACHABLE: bool | None = None


def _orchestrator_reachable() -> bool:
    """§17.1080 — one probe per session: is the running orchestrator there?
    The Postgres-only CI lane has the database but no engine; tests marked
    `needs_orchestrator` skip instead of failing on name resolution."""
    global _ORCH_REACHABLE
    if _ORCH_REACHABLE is None:
        import httpx
        try:
            httpx.get("http://scaffold-orchestrator:8000/health", timeout=3.0)
            _ORCH_REACHABLE = True
        except Exception:  # noqa: BLE001 — unreachable is the answer, whatever the reason
            _ORCH_REACHABLE = False
    return _ORCH_REACHABLE


@pytest.fixture(autouse=True)
def _skip_without_orchestrator(request):
    if request.node.get_closest_marker("needs_orchestrator") and not _orchestrator_reachable():
        pytest.skip("orchestrator not reachable at scaffold-orchestrator:8000 (needs_orchestrator)")


@pytest_asyncio.fixture
async def engine_client():
    """§17.2053 — an HTTP client for the engine IN THIS PROCESS, on this
    process's database.

    The test process writes its fixture rows through ``app.database.async_session``,
    which §17.1108 pins to the TEST database (``*_test``; conftest refuses any
    other). The running orchestrator at ``scaffold-orchestrator:8000`` reads
    PRODUCTION — so a test that seeds a row here and then asks that engine for
    it gets ``404 ... not found`` every time (14 such failures across six files,
    unrun because CI's Tier 2 is gated off). Serving the app through
    ``httpx.ASGITransport`` puts the router and the rows on the same database,
    and keeps the test's writes off the operator's engine.

    Usage: ``async with engine_client(timeout=10.0) as client:`` then relative
    paths (``client.get("/design/...")``). The timeout is accepted for parity
    with the old call sites; ASGITransport itself never times out a request.
    """
    import httpx

    from app.main import app

    def _make(*, timeout: float = 10.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://engine-under-test",
            timeout=timeout,
        )

    return _make


@pytest_asyncio.fixture(autouse=True)
async def _reset_db_pool():
    """Dispose the SQLAlchemy engine's connection pool before every test.

    See module docstring — without this, asyncpg connections from a
    previous test's loop linger in the pool and crash on teardown.
    Disposing yields a fresh pool for the current test's loop.
    """
    await engine.dispose()
    yield


@pytest_asyncio.fixture
async def db_session(tracked_jobs) -> AsyncSession:
    """A real AsyncSession backed by the app's engine. Test code commits as
    production code would; the ``track_job``/``insert_job`` fixtures handle
    cleanup of any rows the test produced.

    §17.1079 — depends on ``tracked_jobs`` so that it is torn down FIRST:
    whatever the test left open on this connection (a SELECT's autobegun
    transaction, `_compile_output`'s uncommitted metadata UPDATE) is rolled
    back before the cleanup DELETE on another connection needs the row."""
    async with async_session() as session:
        yield session
        await session.rollback()


@pytest_asyncio.fixture
async def tracked_jobs():
    """Collects job IDs produced during a test; teardown deletes them.

    §17.1079 — the DELETE runs on its OWN connection (NullPool under pytest)
    while the test's ``db_session`` may still hold an uncommitted write on the
    same job row (`_compile_output` now records evidence in ``jobs.metadata``
    and the test never commits after it): the DELETE then waits on that row
    lock until pytest-timeout kills the teardown — four errors in
    test_execution_db.py, invisible in CI because Tier 2 is skipped there.
    Fixture ORDER is the fix: ``db_session`` depends on this fixture, so its
    rollback runs first and the DELETE finds the row unlocked."""
    ids: list[str] = []
    yield ids
    if not ids:
        return
    async with async_session() as session:
        await session.execute(
            text("DELETE FROM jobs WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": ids},
        )
        await session.commit()


@pytest_asyncio.fixture
async def insert_job(tracked_jobs):
    """Helper: insert a job row in the given status; returns its UUID and
    auto-cleans up after the test finishes."""

    async def _insert(*, status: str = "planning", title: str = "integration test",
                      input_text: str = "test input",
                      refined_brief: dict | None = None) -> str:
        async with async_session() as session:
            row = await session.execute(
                text("""
                    INSERT INTO jobs (title, input_text, status, refined_brief)
                    VALUES (:t, :i, :s, CAST(:b AS JSONB))
                    RETURNING id
                """),
                {
                    "t": title,
                    "i": input_text,
                    "s": status,
                    "b": json.dumps(refined_brief or {"description": "x", "goals": ["g"]}),
                },
            )
            jid = str(row.scalar_one())
            await session.commit()
        tracked_jobs.append(jid)
        return jid

    return _insert


@pytest_asyncio.fixture
async def track_job(tracked_jobs):
    """For tests that call production code which creates a job internally
    (e.g. ``refine_idea``). Pass the resulting job_id to mark it for cleanup."""
    def _track(job_id: str) -> str:
        tracked_jobs.append(job_id)
        return job_id
    return _track
