"""
conftest.py — Shared fixtures for Scaffold Engine test suite.

NOTE (#9.8/#9.9): These top-level imports are load-bearing. Removing them
causes every `from app.X import ...` in a test module to fail with
"'app' is not a package" because pytest's path finder needs `app` as a
resolved package before test modules reference submodules like
`app.utils.embedding`. Attempted removal on 2026-04-21 caused 16 collection
errors — see drift-findings.md. If you really need to drop these, first
convert the test suite to use `tests/` as a proper package (add
`tests/__init__.py` and configure rootdir). Until then, keep them.
"""
import os

# §17.1108 — refuse to start against anything but a *_test database. Runs
# BEFORE `app` is imported so no engine is ever built against the wrong URL.
from tests import _live_write_guard as _db_guard  # noqa: E402

_non_test_db = _db_guard.explain_non_test_database()
if _non_test_db:
    import pytest as _pytest
    _pytest.exit(_non_test_db, returncode=3)

# §17.2180d — and against anything but a dead/throwaway Milvus, unless the lane opts in to READ the live one
_live_milvus = _db_guard.explain_live_milvus()
if _live_milvus:
    import pytest as _pytest
    _pytest.exit(_live_milvus, returncode=3)
# §17.2188 — and never the live Redis: the run-broker tests wrote their frames into it. Re-pointed, not refused
# (every Redis user is fail-soft and no lane needs the live one); subprocesses inherit the dead URL.
_db_guard.pin_dead_redis()
# §17.2834 — and never the operator's phone: the alert webhook/file sinks and the cloud search key are blanked
# (the lanes run with the live .env, whose ALERT_WEBHOOK_URL is the LAN ntfy).
_db_guard.pin_quiet_sinks()
# §17.2180d — the corpus write guard is in place BEFORE any test module is collected: a module's imports run at
# collection, and `scripts/create_toon_v2.py` (on main) dropped the live toon_v2 from its module body. The
# autouse fixture below re-installs it per test (idempotent) and fails the test that tried.
_db_guard.install_corpus_guard()

# §17.2190 — the guide pre-write starts a BACKGROUND generation after every delivered walkthrough. A unit test that
# guides a step would otherwise race a second, unmocked generation against its own mocks. Its tests turn it on.
os.environ.setdefault("ASSIST_GUIDE_PREFETCH_ENABLED", "false")

import app  # noqa: F401  — load-bearing; see note above
import app.model_router  # noqa: F401  — load-bearing; see note above
import pytest
from unittest.mock import AsyncMock, MagicMock

# §17.3450 — CI mounts the checkout read-only, so Hypothesis could not create `.hypothesis/` and warned on every run
# before falling back to an in-memory example database. Say so up front instead of warning.
if not os.access(os.getcwd(), os.W_OK):
    try:
        from hypothesis import settings as _hypothesis_settings
    except ImportError:            # requirements-ci.txt (Tier 1) has no Hypothesis
        pass
    else:
        _hypothesis_settings.register_profile("read-only-checkout", database=None)
        _hypothesis_settings.load_profile("read-only-checkout")

# Cloud CI Tier 1 (`make ci-smoke`) installs only requirements-ci.txt — a
# strict subset of prod deps that omits redis, apscheduler, pypdf, the
# opentelemetry-* tree, sentence-transformers, etc. Test modules whose
# top-level imports transitively need any of those would fail at COLLECTION
# (pytest must import the module to discover its `-m smoke` markers). Gate
# them out here so the smoke tier can run; they still run unconditionally
# in `make test` / `make ci` inside the dev image where all deps are present.
#
# Maintenance: when a new test module surfaces an `ImportError` in cloud CI
# logs ("ERROR tests/test_foo.py ... ModuleNotFoundError: No module named X"),
# either (a) add `X` to requirements-ci.txt if it's lightweight, or (b) add
# `test_foo.py` here if its dep chain is heavy.
if os.environ.get("SCAFFOLD_CI_SMOKE_MODE"):
    collect_ignore = [
        "integration/test_execution_db.py",
        "integration/test_codegen_golden_live.py",
        "integration/test_retrieval_eval.py",
        "integration/test_sim_ngspice_db.py",
        "integration/test_sim_verilator_db.py",
        "integration/test_sim_symbiyosys_db.py",
        "integration/test_spec_extractor_live.py",
        "integration/test_specs_router_db.py",
        "integration/test_topology_select_db.py",
        "integration/test_device_sizing_db.py",
        "integration/test_report_db.py",
        "integration/test_design_db.py",
        "integration/test_digital_sizing_db.py",
        "test_assist_session_map.py",
        "test_config_endpoint.py",
        "test_cost_rollup.py",
        "test_embedding.py",
        "test_embedding_cache.py",
        "test_embedding_cache_warmup.py",
        "test_execution_verify_cache.py",
        "test_execute_all_concurrent_guard.py",
        "test_execution_agent_concurrency.py",
        "test_execution_agent_feedback.py",
        "test_execution_agent_retry.py",
        # §17.586 (#95) — these exercise execute_all_nodes / execute_next_node,
        # which open their OWN short-lived async_session() internally (not the
        # test's mock db), so they need a live Postgres. Fine in `make test`
        # (dev container has it); in cloud ci-smoke there are no services, so
        # the internal DB calls hang until pytest-timeout kills them (was 31
        # spurious "timeout" failures). Same rationale as the sibling
        # test_execution_agent_* entries above.
        "test_execution_agent_compile.py",
        "test_execution_agent_sse.py",
        "test_sse_streaming.py",
        "test_compile_synthesis_override.py",
        "test_github_ingest_cache.py",
        "test_gt_browser_module.py",
        "test_gt_extractor.py",
        "test_gt_extractor_module.py",
        "test_ideation_phase2_cancel.py",
        "test_integration.py",
        "test_main.py",
        "test_resume_endpoint.py",
        "test_observability_alerts.py",
        "test_observability_metrics.py",
        "test_observability_rollups.py",
        "test_llm_spans.py",
        "test_pre_migration_sweep.py",
        "test_rag_pipeline_smoke.py",
        "test_reindex.py",
        "test_research_agent_core.py",
        "test_research_agent_extract_no_entries.py",
        "test_research_agent_helpers.py",
        "test_research_agent_ingestion.py",
        "test_research_agent_lifecycle.py",
        "test_research_pause_resume.py",
        "test_research_pdf_mode.py",
        # §17.829 (plan 7.4) — the SSRF guard-function tests moved to
        # test_net_guard.py (smoke-marked, runs in this tier); what remains
        # here are the _fetch_url_bounded / research_agent fetch-boundary
        # tests, which stay ignored with their research_* siblings.
        # test_openapi_ssrf_guard.py is no longer ignored: openapi-spec-
        # validator + prance are in requirements-ci.txt now, and its tests
        # are smoke-marked — the fast PR gate finally has SSRF coverage.
        "test_research_ssrf_guard.py",
        "test_research_url_mode.py",
        "test_retrieval_golden.py",
        "test_score_retrieval.py",
        "test_verify_extraction.py",
        # §17.854 (audit H7) — test_web_ui.py removed (web surface retired §17.820);
        # a dead entry camouflages a typo in a live one, so pruned.
    ]


@pytest.fixture(autouse=True, scope="session")
def _capture_thread_exceptions():
    """Log full tracebacks for any unhandled non-main-thread exceptions.

    pytest emits ``PytestUnhandledThreadExceptionWarning`` when a thread
    raises during a test session, but the warning summary doesn't carry
    the traceback — making the bug hard to diagnose (see §17.106/§17.108/
    §17.110 occurrences). This session-autouse hook installs
    ``threading.excepthook`` so any future occurrence writes
    ``timestamp + thread_name + full_traceback`` to a known log file an
    investigator can grep. Restores the previous hook on teardown.

    Log path: ``/tmp/.pytest_thread_exceptions.log`` (matches
    ``cache_dir = /tmp/.pytest_cache`` from pyproject.toml).
    """
    import threading
    import time
    import traceback as tb

    log_path = "/tmp/.pytest_thread_exceptions.log"
    prev_hook = threading.excepthook

    def _hook(args):
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(
                    f"\n=== THREAD EXCEPTION === "
                    f"ts={time.strftime('%Y-%m-%dT%H:%M:%S')} "
                    f"thread={args.thread.name if args.thread else '<unknown>'}\n"
                )
                tb.print_exception(
                    args.exc_type, args.exc_value, args.exc_traceback, file=f,
                )
        except OSError:
            # Never let the hook itself crash a test session (the log file is unwritable or the disk full).
            pass

    threading.excepthook = _hook
    yield
    threading.excepthook = prev_hook


def mock_session(result=None):
    """§17.3410 — an ``AsyncSession`` double whose awaited methods are async and whose plain methods are not.

    A bare ``AsyncMock()`` session hands every ``await db.execute(...)`` back an AsyncMock, so the code's own
    ``res.first()`` / ``rows.mappings().all()`` got an un-awaited coroutine: always truthy (``res.first() is not
    None`` held for a row that was never there), or an AttributeError the module's ``except`` swallowed (the
    test ran the fallback, not the path it named) — and CI printed "coroutine … was never awaited". Here
    ``execute`` returns ``result`` (a MagicMock by default: truthy rows, empty iteration), ``begin_nested()`` is
    an async context, and ``add``/``expunge``/… are plain calls, as on SQLAlchemy's AsyncSession."""
    db = AsyncMock()
    db.execute.return_value = MagicMock() if result is None else result
    for name in ("add", "add_all", "expunge", "expunge_all", "expire", "expire_all", "in_transaction", "get_bind"):
        setattr(db, name, MagicMock())
    nested = MagicMock()
    nested.__aenter__ = AsyncMock(return_value=nested)
    nested.__aexit__ = AsyncMock(return_value=False)
    db.begin_nested = MagicMock(return_value=nested)
    return db


def make_mock_db(rows: list[dict] | None = None, *, scalar=None, rowcount=None):
    """
    Build a mock AsyncSession whose .execute() returns a result object
    compatible with the common SQLAlchemy access patterns (#9.10):

      result.mappings().all()  -> rows (list of dicts)
      result.fetchall()        -> rows
      result.scalar()          -> `scalar` (or rows[0] if single-col row)
      result.scalar_one()      -> same as scalar()
      result.scalar_one_or_none() -> same as scalar()
      result.first()           -> rows[0] (or None if empty)
      result.rowcount          -> `rowcount` (default: len(rows))

    Args:
        rows: List of dicts representing the result set.
        scalar: Explicit scalar return value (overrides row-based inference).
        rowcount: Explicit rowcount override.
    """
    rows = rows or []

    mappings_obj = MagicMock()
    mappings_obj.all.return_value = rows
    # §17.145 — many modules use ``result.mappings().first()`` (e.g.
    # app/scheduler.py, app/modules/execution_agent.py, app/sim/spec_store.py).
    # Mirror the existing ``result.first()`` semantics: first row or None.
    # ``one()`` mirrors SQLAlchemy's "exactly one row" — returns rows[0]
    # when present (we don't raise here; tests use empty-list mocks to
    # exercise the not-found branch via the caller's own check).
    mappings_obj.first.return_value = rows[0] if rows else None
    mappings_obj.one.return_value = rows[0] if rows else None

    result_obj = MagicMock()
    result_obj.mappings.return_value = mappings_obj
    result_obj.fetchall.return_value = rows
    result_obj.first.return_value = rows[0] if rows else None
    # scalar() / scalar_one() / scalar_one_or_none() all return the same mock value
    inferred_scalar = scalar
    if inferred_scalar is None and rows:
        first = rows[0]
        # For single-column rows represented as {"col": value} or (value,) tuples
        if isinstance(first, dict) and len(first) == 1:
            inferred_scalar = next(iter(first.values()))
        else:
            inferred_scalar = first
    result_obj.scalar.return_value = inferred_scalar
    result_obj.scalar_one.return_value = inferred_scalar
    result_obj.scalar_one_or_none.return_value = inferred_scalar
    result_obj.rowcount = rowcount if rowcount is not None else len(rows)

    return mock_session(result_obj)


# ---------------------------------------------------------------------------
# http_clients eager-init for the test suite.
# The module no longer lazy-creates clients; modules that call get_*()
# require init_clients() to have run. We re-seed the registry before every
# test so fixtures in other modules that close/reset clients don't leave
# a hole for the next test.
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _init_shared_http_clients():
    """Re-seed the http_clients registry per test. The suite shares ONE session-scoped event loop
    (pyproject.toml asyncio_default_*_loop_scope = "session"; §17.2842 corrected this docstring, which said
    each test got its own loop), but fixtures in other modules close/reset clients, and a sync test's
    TestClient runs the app in a loop of its own — a fresh registry per test keeps both from leaving a
    closed or foreign-loop client behind for the next test."""
    from app.utils import http_clients
    # Drop any registry entries from the previous test without awaiting
    # aclose() (they may belong to another loop). These are leftover Python
    # objects — GC will finalize them.
    http_clients._clients.clear()
    http_clients.init_clients()
    yield


# ---------------------------------------------------------------------------
# §17.934 — no unit test may reach the operator's LIVE orchestrator.
# ---------------------------------------------------------------------------
# `make test` runs inside the orchestrator container, which exports
# SCAFFOLD_API_KEY and resolves scaffold-orchestrator:8000 to itself. Any test
# that escapes its mocks therefore authenticates as the MASTER key against the
# real database. That is not hypothetical: the scaffold_router lane wrote 61
# fixture turns into the operator's live assist session before this existed
# (§17.770 sticky-continuity bound them to the sole active session), and after
# §17.928 those injected turns are exactly what the model reads as current
# context.
#
# tests/integration/ drives live services ON PURPOSE, so it is exempt — the
# marker check is the whole reason this is a fixture rather than an
# import-time install like the one in _scaffold_router_setup.py. The live
# ORCHESTRATOR stays off-limits to it as well (§17.2085).
@pytest.fixture(autouse=True)
def _block_live_engine_writes(request):
    from tests import _live_write_guard

    # §17.2082 — exempt from the ENGINE guard is not exempt from the CORPUS
    # guard: integration tests read the live Milvus legitimately and must never
    # write it. Installed for every test (a unit test cannot construct a real
    # client anyway); the writes the production code swallows (fail-soft
    # ingest/withdraw/sweeps) are recorded and fail the test that made them.
    _live_write_guard.install_corpus_guard()
    _live_write_guard.take_corpus_write_attempts()
    _live_write_guard.take_egress_attempts()
    # §17.2085 — exempt from the network guard is not exempt from the ENGINE:
    # an integration test asks an engine on its own (test) database, never the
    # running orchestrator on :8000.
    _live_write_guard.guard_for_test(
        integration=bool(request.node.get_closest_marker("integration")))
    yield
    egress = _live_write_guard.take_egress_attempts()
    if egress:
        pytest.fail(
            "§17.2834: this test opened a real connection off the unit-lane egress allow-list (blocked; "
            "production code may have swallowed the error): "
            + "; ".join(f"{a['method']} {a['url']}" for a in egress)
            + ". Stub the transport or pin the setting that turns the egress off.",
            pytrace=False,
        )
    attempts = _live_write_guard.take_corpus_write_attempts()
    if attempts:
        pytest.fail(
            "§17.2082: this test tried to WRITE Milvus (blocked; production code may have "
            "swallowed the error): "
            + "; ".join(f"{a['method']}({a['collection']})" for a in attempts)
            + ". Give the code under test a fake client or stub the writer.",
            pytrace=False,
        )


# ---------------------------------------------------------------------------
# §17.2842 — a coroutine test leaves no task running on the shared session loop (tests/_leaked_tasks.py).
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _no_leaked_tasks_guard(request):
    import inspect

    if inspect.iscoroutinefunction(getattr(request, "function", None)):
        request.getfixturevalue("_no_leaked_tasks")
    yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    """§17.2950 — the coroutine test body ends by settling what it started (tests/_leaked_tasks.settle), while its
    own mocks are still in place; the guard below then fails on whatever is still running."""
    import functools
    import inspect

    body = getattr(item, "obj", None)
    if not inspect.iscoroutinefunction(body):
        yield
        return
    from tests import _leaked_tasks

    @functools.wraps(body)
    async def _settled(*args, **kwargs):
        before = _leaked_tasks.pending_tasks()
        try:
            return await body(*args, **kwargs)
        finally:
            await _leaked_tasks.settle(before)

    item.obj = _settled
    try:
        yield
    finally:
        item.obj = body


@pytest.fixture
async def _no_leaked_tasks(request):
    import warnings

    from tests import _leaked_tasks

    before = _leaked_tasks.pending_tasks()
    yield
    leaked = _leaked_tasks.leaked_since(before)
    if not leaked:
        return
    names = ", ".join(sorted(_leaked_tasks.describe(t) for t in leaked))
    await _leaked_tasks.reap(leaked)
    msg = (f"§17.2842: {request.node.nodeid} left {len(leaked)} task(s) running on the shared session loop "
           f"(cancelled now): {names}. Await or cancel what the test starts, or stub the background starter.")
    if _leaked_tasks.strict():
        pytest.fail(msg, pytrace=False)
    warnings.warn(msg, stacklevel=1)


# ---------------------------------------------------------------------------
# §17.2835 — in CI a skip for a missing repo file fails the run (tests/_lane_skips.py).
# ---------------------------------------------------------------------------
_missing_file_skips: list[str] = []


def _note_missing_file_skip(report) -> None:
    from tests import _lane_skips

    if report.skipped:
        reason = _lane_skips.skip_reason(report)
        if _lane_skips.is_missing_file_skip(reason):
            _missing_file_skips.append(f"{report.nodeid}: {reason}")


def pytest_runtest_logreport(report):
    _note_missing_file_skip(report)


def pytest_collectreport(report):
    _note_missing_file_skip(report)


def pytest_sessionfinish(session, exitstatus):
    from tests import _lane_skips

    if _missing_file_skips and _lane_skips.enforced():
        print("\n§17.2835: these tests skipped because a repo file is missing from this lane — mount it "
              "(Makefile _TEST_MOUNTS and .github/workflows/test.yml):")
        for line in _missing_file_skips:
            print("  " + line)
        session.exitstatus = 1
    # §17.3410 — an AsyncMock awaited nowhere is a test double the code under test used wrong (a sync call on an
    # async mock: always-truthy rows, or an AttributeError the module swallowed). pyproject's "known noise" note
    # was wrong: every one named an engine line. The warning fires at GC, outside any one test, so it is read
    # from the session's warning reports here, not with filterwarnings.
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    unawaited = [w for w in ((reporter.stats.get("warnings") or []) if reporter else [])
                 if "AsyncMockMixin._execute_mock_call' was never awaited" in str(getattr(w, "message", ""))]
    if unawaited:
        print("\n§17.3410: an AsyncMock coroutine was never awaited — the code made a sync call on an async test "
              "double; build the session with tests.conftest.mock_session() / make_mock_db():")
        for w in unawaited:
            print(f"  {w.nodeid or '(no test)'} at {w.fslocation}")
        session.exitstatus = 1
    # §17.3440 — a pooled connection left checked out (SQLAlchemy reaps it at GC: "non-checked-in connection") is a
    # unit test that reached the real database with its awaits patched away; same reading, same verdict.
    orphaned = [w for w in ((reporter.stats.get("warnings") or []) if reporter else [])
                if "non-checked-in connection" in str(getattr(w, "message", ""))]
    if orphaned:
        print("\n§17.3440: a database connection was left checked out — a test reached the real database (stub the "
              "call, or give it mock_session()):")
        for w in orphaned:
            print(f"  {w.nodeid or '(no test)'} at {w.fslocation}")
        session.exitstatus = 1


@pytest.fixture
def realistic_settings():
    """§17.854 (audit H4) — a REAL, isolated Settings object for patching a
    module's ``settings`` reference. Use it INSTEAD of a bare
    ``patch("mod.settings")`` (which installs a MagicMock whose every unpinned
    valve reads truthy — the trap that's bitten this suite three times):

        def test_x(realistic_settings, monkeypatch):
            realistic_settings.some_valve = True   # pin only what you test
            monkeypatch.setattr(mod, "settings", realistic_settings)

    Unpinned valves keep their real defaults, so the test exercises a
    configuration that actually exists. A deep copy of the live singleton so
    mutations never leak across tests."""
    from app.config import settings as _live
    return _live.model_copy(deep=True)


@pytest.fixture(autouse=True)
def _clear_searxng_probe_cache():
    """§17.991 — the /health SearXNG probe caches its reading in module-level
    state for 5 minutes so that polling /health does not re-query live search
    engines every 15 seconds.

    That cache is process-wide, so without this the FIRST test to call
    ``_check_searxng`` poisons every later one: five tests in
    test_research_search_resilience.py failed on their predecessor's cached
    result, each asserting against a response its own mock never produced.
    Cleared around every test rather than in one file, so a future test that
    touches /health cannot be silently served a stale reading.
    """
    try:
        from app import health
    except Exception:  # pragma: no cover — app not importable in some lanes
        yield
        return
    from app.modules import research_extractors as _rx

    def _reset_engines():
        # §17.2178 — the probe now reads the engines' state real searches recorded: process-wide too
        _rx._last_search.update(at=0.0, asked=[], dead=[])
        _rx._engine_streak.clear()
        _rx._engine_cooldown_until.clear()
    health._searxng_probe_cache.update(at=0.0, result=None)
    health.clear_sidecar_probe_cache()        # §17.2096 — the sim-sidecar readings, same reason
    _reset_engines()
    yield
    health._searxng_probe_cache.update(at=0.0, result=None)
    health.clear_sidecar_probe_cache()
    _reset_engines()


@pytest.fixture(autouse=True)
def _no_pooled_mcp_session_carries_over():
    """§17.2098 — `mcp_client` keeps one live session per (event loop, server) for up to a minute. Async tests share
    one session-scoped loop, so a session a test opened (on its own monkeypatched `_open_session`) would otherwise be
    handed to the next test that calls the same server name. Retired after every test; each closes in its own task."""
    yield
    try:
        from app.modules import mcp_client
    except Exception:  # pragma: no cover — app not importable in some lanes
        return
    mcp_client.close_sessions()
    mcp_client._pools.clear()


@pytest.fixture(autouse=True)
def _embed_context_unread(monkeypatch):
    """§17.2095 — the embed chokepoint asks Ollama (/api/show) for the embedder's context once per model and keeps
    it in module state. A unit test must neither reach a real Ollama for it nor inherit the reading another test
    left: the reading is cleared and the network read answers "unknown" (no client-side bound) unless a test
    patches `model_router._read_embed_context` itself."""
    try:
        from app import model_router
    except Exception:  # pragma: no cover — app not importable in some lanes
        yield
        return
    model_router._EMBED_CONTEXT.clear()

    async def _unread(_model):
        return None
    monkeypatch.setattr(model_router, "_read_embed_context", _unread)
    yield
    model_router._EMBED_CONTEXT.clear()


@pytest.fixture(autouse=True)
def _clear_runner_policy_cache():
    """§17.2014 — `assist_supervised` keeps each runner's write policy, and why its newest probe failed, in
    module-level state; `channel_state` re-probes a runner whose probe failed. Without this a test that probes a
    failing fake runner leaves the failure for the next one: in CI's order §17.1369's "answered with no policy" test
    was re-probed through a fake that takes no `use_cache` and read `TypeError`. Same shape as §17.991's above."""
    try:
        from app.modules import assist_supervised
    except Exception:  # pragma: no cover — app not importable in some lanes
        yield
        return
    assist_supervised.clear_policy_cache()
    yield
    assist_supervised.clear_policy_cache()


@pytest.fixture(autouse=True)
def _call_site_policy_in_memory():
    """§17.2236 — the think-off / cut-budget policy reads its window back from llm_call_logs once per process. A
    test lane must not: a row another test wrote would flip a later test's call site. Each test starts with an
    empty, already-hydrated policy (a test of the read-back resets it with ``hydrated=False`` itself)."""
    try:
        from app.utils import think_policy
    except Exception:  # pragma: no cover — app not importable in some lanes
        yield
        return
    think_policy.reset()
    yield
    think_policy.reset()


@pytest.fixture(autouse=True)
def _clear_recent_sends():
    """§17.2202 — the duplicate-send debounce remembers each session's last started message turn in module
    state; a test that starts a turn must not make the next test's identical send look like a double click."""
    try:
        from app.modules import assist_turn
    except Exception:  # pragma: no cover — app not importable in some lanes
        yield
        return
    assist_turn._RECENT_SENDS.clear()
    yield
    assist_turn._RECENT_SENDS.clear()


@pytest.fixture(autouse=True)
def _health_cache_per_test():
    """§17.2603 — GET /health serves a cached composite result for a few seconds; a test that patches a probe
    must not read the previous test's result."""
    try:
        from app.health import clear_health_cache
    except Exception:  # pragma: no cover — app not importable in some lanes
        yield
        return
    clear_health_cache()
    yield
    clear_health_cache()


# §17.1935 — a lab delivered into the engine (`app/labs.py`) adds real modules under the names the engine's own tests
# use as fixtures for the jobs that wrote it (`paper_trade_proposer`, `paper_fill_tracker`, …): live, delivering the
# paper-trading lab turned 28 of those tests red -- the gates read the delivered module where the test hands in its
# own. The engine's tests see the engine without its delivered labs; a lab's own tests (tests/labs/) see it whole.
def _lab_prefixes() -> tuple[str, ...]:
    try:
        from app.labs import LABS
    except Exception:
        return ()
    return tuple(f"app.modules.{lab.split('_', 1)[0]}_" for lab in LABS)


@pytest.fixture(autouse=True)
def _no_tool_audit_unless_asked(request, monkeypatch):
    """§17.1939 — `engine_findings` runs pyright and vulture over the code a step writes (~12 s a call, the engine's
    own app/ tree copied in). Every test that reaches `engine_findings` would pay it, and under load crossed the
    30 s per-test timeout; only a test marked `tool_audit` runs the real gate, the rest see no findings."""
    if request.node.get_closest_marker("tool_audit"):
        yield
        return
    from app.modules import engine_source

    async def _none(_files):
        return []
    monkeypatch.setattr(engine_source, "tool_audit_findings", _none)
    yield


@pytest.fixture(autouse=True)
def _the_engine_without_its_delivered_labs(request, monkeypatch):
    prefixes = _lab_prefixes()
    if not prefixes or "tests/labs/" in str(request.node.path).replace("\\", "/"):
        yield
        return
    from app.modules import engine_plan, engine_source
    whole = engine_source.module_index
    index = {k: v for k, v in whole().items() if not k.startswith(prefixes)}
    monkeypatch.setattr(engine_source, "module_index", lambda: index)
    monkeypatch.setattr(engine_plan, "module_index", lambda: index)
    yield
