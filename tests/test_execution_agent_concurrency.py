"""Sprint X.24 — process-wide concurrency cap on execute_all_nodes.

Verifies the global semaphore introduced in app.modules.execution_agent:
* cap is honored (a second run sees ``queued`` while the first holds the slot)
* the slot is released on every exit path (clean, guard rejection, timeout)
* the queue timeout produces a 503-shaped error SSE
"""
import asyncio
import contextlib

from tests._execution_agent_shared import *  # noqa: F401, F403

from app.config import settings
from app.modules import execution_agent as ea
from tests.conftest import mock_session


@pytest.fixture(autouse=True)
def _force_sequential_execution(monkeypatch):
    """§17.827 (plan 7.3) — pin sequential execution mode for this module.

    The cross-job semaphore assertions here read the per-job SSE sequence to
    detect slot acquisition; under the code default
    ``parallel_execution_enabled=True`` the parallel-frontier path changes
    that sequence and 4 of the 12 tests fail. See the twin fixture in
    test_execution_agent_sse.py for the full history (§17.589 misattribution).
    """
    monkeypatch.setattr(settings, "parallel_execution_enabled", False)


@pytest.fixture(autouse=True)
def _reset_slot_sem():
    """Drop the cached semaphore so each test re-reads settings."""
    ea._reset_execution_slot_sem()
    yield
    ea._reset_execution_slot_sem()


@pytest.fixture
def _cap_one(monkeypatch):
    """Set the global cap to 1 for the duration of a test."""
    monkeypatch.setattr(settings, "execution_global_concurrency", 1)
    monkeypatch.setattr(settings, "execution_queue_timeout_seconds", 1800)
    ea._reset_execution_slot_sem()


def _make_happy_path_session(*, dag_node_count: int = 1):
    """Mock async_session that satisfies one happy-path execution."""
    guard_result = MagicMock(); guard_result.rowcount = 1
    dag_check = MagicMock(); dag_check.scalar.return_value = dag_node_count
    # §17.1107 — cleanup is a guarded transition; 'completed' refuses (no row),
    # then a SELECT for the refusal log line.
    cleanup_status = MagicMock(); cleanup_status.first.return_value = None
    cleanup_status.scalar.return_value = "completed"
    db = mock_session()
    db.execute = AsyncMock(side_effect=[
        guard_result,    # Session 1 atomic guard
        dag_check,       # Session 3 DAG count
        cleanup_status,  # finally: transition refused (already completed)
        cleanup_status,  # finally: refusal-log SELECT status
    ] + [MagicMock()] * 8)
    db.commit = AsyncMock()
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


def _patches_for_one_node(slow_event: asyncio.Event | None = None):
    """Patch _get_job / _peek_next_node / execute_next_node for one node + complete.

    If ``slow_event`` is given, ``execute_next_node`` waits on it before
    returning the first node's result, so the caller can hold the slot.
    """
    mock_get_job = AsyncMock(return_value={"status": "executing", "id": "job-1"})
    mock_peek = AsyncMock(side_effect=[
        {"node_key": "T1", "title": "T", "tool": "LLM"},
        None,
    ])

    if slow_event is None:
        mock_exec = AsyncMock(side_effect=[
            {"status": "done", "node_key": "T1", "title": "T",
             "output": "out", "verified": True, "confidence": 0.9,
             "model_used": "qwen2.5:7b"},
            {"status": "complete"},
        ])
    else:
        results = [
            {"status": "done", "node_key": "T1", "title": "T",
             "output": "out", "verified": True, "confidence": 0.9,
             "model_used": "qwen2.5:7b"},
            {"status": "complete"},
        ]
        idx = {"i": 0}

        async def _exec(*args, **kwargs):
            i = idx["i"]
            idx["i"] += 1
            if i == 0:
                await slow_event.wait()
            return results[i]

        mock_exec = _exec

    return mock_get_job, mock_peek, mock_exec


@pytest.mark.smoke
class TestExecutionConcurrencyCap:
    """X.24: a process-wide cap on parallel /execute/all runs."""

    async def test_no_queued_event_when_slot_free(self, _cap_one):
        """Single run with cap=1 → does not emit ``queued`` (slot was free)."""
        session = _make_happy_path_session()
        get_job, peek, exec_next = _patches_for_one_node()

        with patch("app.modules.execution_agent.async_session", session), \
             patch("app.modules.execution_agent._get_job", get_job), \
             patch("app.modules.execution_agent._peek_next_node", peek), \
             patch("app.modules.execution_agent.execute_next_node", exec_next):
            events = await _collect_sse(ea.execute_all_nodes("job-1"))

        assert "queued" not in [e[0] for e in events]

    async def test_cap_one_second_run_sees_queued(self, _cap_one):
        """Slot pre-held → run emits ``queued`` first, then proceeds once
        the slot is released. (Two-run concurrency would require interleaved
        ``mock.patch`` blocks which race on module attributes; pre-acquiring
        the semaphore directly is equivalent and deterministic.)"""
        sem = ea._get_execution_slot_sem()
        await sem.acquire()

        sess = _make_happy_path_session()
        get_job, peek, exec_next = _patches_for_one_node()
        events: list = []

        async def _drain():
            with patch("app.modules.execution_agent.async_session", sess), \
                 patch("app.modules.execution_agent._get_job", get_job), \
                 patch("app.modules.execution_agent._peek_next_node", peek), \
                 patch("app.modules.execution_agent.execute_next_node", exec_next):
                async for chunk in ea.execute_all_nodes("job-X"):
                    events.append(chunk)

        drain_task = asyncio.create_task(_drain())
        try:
            for _ in range(60):
                await asyncio.sleep(0.05)
                if any("event: queued" in c for c in events):
                    break
            assert any("event: queued" in c for c in events), (
                "queued event not emitted while slot was held"
            )
            sem.release()
            await asyncio.wait_for(drain_task, timeout=5)
        finally:
            if not drain_task.done():
                drain_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):    # a drain that FAILED still says so
                    await drain_task

        names = []
        for chunk in events:
            for block in chunk.strip().split("\n\n"):
                for line in block.split("\n"):
                    if line.startswith("event: "):
                        names.append(line[7:])
        assert names[0] == "queued", names
        assert "pipeline_complete" in names, names

    async def test_slot_released_on_guard_rejection(self, _cap_one):
        """Session 1 guard rejection → slot is released (next run is not queued)."""
        # Run 1: guard rejects (rowcount=0).
        guard_fail = MagicMock(); guard_fail.rowcount = 0
        db_a = AsyncMock()
        db_a.execute = AsyncMock(return_value=guard_fail)
        db_a.commit = AsyncMock()
        ctx_a = AsyncMock()
        ctx_a.__aenter__ = AsyncMock(return_value=db_a)
        ctx_a.__aexit__ = AsyncMock(return_value=False)
        sess_a = MagicMock(return_value=ctx_a)
        get_job_a = AsyncMock(return_value={"status": "running", "id": "job-A"})

        with patch("app.modules.execution_agent.async_session", sess_a), \
             patch("app.modules.execution_agent._get_job", get_job_a):
            await _collect_sse(ea.execute_all_nodes("job-A"))

        # Run 2 (after Run 1 returned): happy path. Should not see ``queued``.
        sess_b = _make_happy_path_session()
        get_job_b, peek_b, exec_b = _patches_for_one_node()

        with patch("app.modules.execution_agent.async_session", sess_b), \
             patch("app.modules.execution_agent._get_job", get_job_b), \
             patch("app.modules.execution_agent._peek_next_node", peek_b), \
             patch("app.modules.execution_agent.execute_next_node", exec_b):
            events_b = await _collect_sse(ea.execute_all_nodes("job-B"))

        assert "queued" not in [e[0] for e in events_b]

    async def test_queue_timeout_emits_503_error(self, monkeypatch):
        """When the cap is full and timeout expires → ``error`` SSE with http_status=503."""
        monkeypatch.setattr(settings, "execution_global_concurrency", 1)
        monkeypatch.setattr(settings, "execution_queue_timeout_seconds", 1)
        ea._reset_execution_slot_sem()

        # Pre-acquire the slot directly so the next run has to wait.
        sem = ea._get_execution_slot_sem()
        await sem.acquire()
        try:
            # Patch wait_for to raise TimeoutError immediately (so the test
            # doesn't have to actually sleep ``execution_queue_timeout_seconds``).
            real_wait_for = asyncio.wait_for

            async def _instant_timeout(coro, timeout):
                # Cancel the inner acquire coroutine so we don't leak it.
                fut = asyncio.ensure_future(coro)
                fut.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await fut
                raise asyncio.TimeoutError

            monkeypatch.setattr(
                "app.modules.execution_agent.asyncio.wait_for", _instant_timeout
            )

            events = await _collect_sse(ea.execute_all_nodes("job-X"))
        finally:
            sem.release()

        # First event is ``queued``, then ``error`` with http_status=503.
        names = [e[0] for e in events]
        assert names == ["queued", "error"], names
        assert events[1][1]["http_status"] == 503
        assert "queue timeout" in events[1][1]["message"].lower()

    async def test_cancel_during_session3_releases_slot_and_cleans_job(
        self, _cap_one, monkeypatch,
    ):
        """Regression for the live-verification finding: cancellation while
        Session 3 (auto-DAG generation) was awaiting an LLM call leaked the
        slot and left the job stuck at ``running`` because the cleanup
        ``await`` inside ``finally`` was interrupted by re-entrant
        cancellation. With the spawn-detached cleanup pattern, both the
        slot and the DB row recover."""
        guard_result = MagicMock(); guard_result.rowcount = 1
        # DAG count = 0 → execute_all_nodes calls dag_generator.generate_dag.
        dag_check = MagicMock(); dag_check.scalar.return_value = 0
        # Background cleanup task: SELECT status, then UPDATE jobs, UPDATE dag_nodes.
        cleanup_update_jobs = MagicMock(); cleanup_update_jobs.first.return_value = ("running",)  # §17.1107
        cleanup_update_nodes = MagicMock()

        db = mock_session()
        db.execute = AsyncMock(side_effect=[
            guard_result,        # Session 1 atomic guard UPDATE
            dag_check,           # Session 3 SELECT COUNT(*) FROM dag_nodes
            cleanup_update_jobs, # cleanup task: guarded transition running -> cancelled (§17.1107)
            cleanup_update_nodes,# cleanup task: UPDATE dag_nodes
        ])
        db.commit = AsyncMock()
        ctx = AsyncMock()
        ctx.__aenter__ = AsyncMock(return_value=db)
        ctx.__aexit__ = AsyncMock(return_value=False)
        sess = MagicMock(return_value=ctx)

        get_job = AsyncMock(return_value={"status": "executing", "id": "job-1"})

        # Patch generate_dag to raise CancelledError — simulates a real
        # disconnect during the LLM call inside Session 3.
        async def _cancelling_gen_dag(*args, **kwargs):
            raise asyncio.CancelledError()

        # generate_dag is imported lazily inside execute_all_nodes; patch the
        # source module so the import binding picks up the mock.
        from app.modules import dag_generator
        monkeypatch.setattr(dag_generator, "generate_dag", _cancelling_gen_dag)

        async def _run():
            reraised = False
            with patch("app.modules.execution_agent.async_session", sess), \
                 patch("app.modules.execution_agent._get_job", get_job):
                try:
                    async for _ in ea.execute_all_nodes("job-1"):
                        pass
                except asyncio.CancelledError:
                    reraised = True
                # Cleanup runs detached — drain inside the patch.
                await ea.drain_cleanup_tasks()
            return reraised

        reraised = await _run()
        assert reraised, "CancelledError must propagate out (framework needs it)"

        # Slot must be released for subsequent runs.
        sem = ea._get_execution_slot_sem()
        assert not sem.locked(), "Slot leaked after Session 3 cancellation"

        # DB cleanup must have flipped the job to 'cancelled'.
        update_calls = [
            c for c in db.execute.call_args_list
            if len(c.args) > 1 and isinstance(c.args[1], dict)
               and c.args[1].get("to") == "cancelled"
               and "status IN ('running')" in str(c.args[0])
        ]
        assert update_calls, "Cleanup UPDATE with status='cancelled' did not fire"

    async def test_cap_two_allows_one_concurrent_acquire(self, monkeypatch):
        """cap=2 → with one slot already taken, a run still acquires the
        second slot without queueing."""
        monkeypatch.setattr(settings, "execution_global_concurrency", 2)
        monkeypatch.setattr(settings, "execution_queue_timeout_seconds", 1800)
        ea._reset_execution_slot_sem()

        sem = ea._get_execution_slot_sem()
        await sem.acquire()  # 1 of 2 taken; the next run should NOT queue.
        try:
            sess = _make_happy_path_session()
            get_job, peek, exec_next = _patches_for_one_node()

            with patch("app.modules.execution_agent.async_session", sess), \
                 patch("app.modules.execution_agent._get_job", get_job), \
                 patch("app.modules.execution_agent._peek_next_node", peek), \
                 patch("app.modules.execution_agent.execute_next_node", exec_next):
                events = await _collect_sse(ea.execute_all_nodes("job-Y"))
        finally:
            sem.release()

        assert "queued" not in [e[0] for e in events]
        assert "pipeline_complete" in [e[0] for e in events]


# ===========================================================================
# §17.191 — cross-DAG invariant: the global semaphore caps concurrent
# *node executions* across multiple jobs, not just within a single one.
# ===========================================================================

@pytest.mark.smoke
class TestCrossJobConcurrencyInvariant:
    """The audit (AUDIT.md 4.4) flagged that ``_execution_slot_sem`` lives
    at the module level and gates across DAGs in the same process — a
    property TestExecutionConcurrencyCap above does NOT directly verify
    because every test there exercises one job at a time. A future
    refactor that moves the cap to per-job semaphores would change
    behavior without breaking any of those tests.

    The invariant test below runs two concurrent ``execute_all_nodes``
    calls (job-A + job-B), patches ``execute_next_node`` to atomically
    increment a shared counter while it "executes", and asserts the
    counter never exceeds ``settings.execution_global_concurrency``.
    """

    @staticmethod
    def _build_per_job_patches(active_counter, exec_delay_s):
        """Build mocks for an N-job parallel run.

        Production helpers patched (all module-globals):

          * ``async_session`` → returns a FRESH happy-path session context
            on every call so two jobs' overlapping DB calls don't exhaust
            a shared side_effect iterator.
          * ``_get_job(db, job_id)`` → ``{"status": "executing", "id": job_id}``
            for any id (job-A or job-B).
          * ``_peek_next_node(job_id)`` → returns one node on the first call
            per job_id, ``None`` on the second (loop termination). Uses an
            internal per-job counter — independent state per job.
          * ``execute_next_node`` → bumps the shared active counter, sleeps
            ``exec_delay_s`` to force overlap, decrements. The counter
            mutation is locked so two jobs can't race the max-observed
            increment.

        Returns a context-manager-shaped dict of patches.
        """
        active_lock = asyncio.Lock()
        # Per-job call counter so the second call returns "complete" and the
        # main loop in execute_all_nodes terminates. execute_next_node is
        # ALWAYS called (not gated on peek's None), so the second call must
        # return a terminal status — otherwise the loop runs forever.
        exec_calls: dict[str, int] = {}

        async def _counting_exec(job_id, *args, **kwargs):
            n = exec_calls.get(job_id, 0)
            exec_calls[job_id] = n + 1
            async with active_lock:
                active_counter["count"] += 1
                active_counter["max_observed"] = max(
                    active_counter["max_observed"], active_counter["count"],
                )
            await asyncio.sleep(exec_delay_s)
            async with active_lock:
                active_counter["count"] -= 1
            if n == 0:
                return {
                    "status": "done", "node_key": "T1", "title": "T",
                    "output": "out", "verified": True, "confidence": 0.9,
                    "model_used": "qwen2.5:7b",
                }
            return {"status": "complete"}

        peek_state: dict[str, int] = {}

        async def _per_job_peek(job_id):
            n = peek_state.get(job_id, 0)
            peek_state[job_id] = n + 1
            if n == 0:
                return {"node_key": "T1", "title": "T", "tool": "LLM"}
            return None

        async def _stub_get_job(db, job_id):
            return {"status": "executing", "id": job_id}

        # Permissive session: every db.execute() returns a mock that satisfies
        # all shape probes in execute_all_nodes (rowcount=1 for the atomic
        # guard, scalar()=1 for the dag_count > 0 check). Used in place of
        # _make_happy_path_session because that helper's side_effect
        # iterator can't survive two concurrent jobs sharing the same
        # async_session() patch — each new call would advance the iterator
        # in unpredictable order. The permissive mock is shape-stable
        # across any call count.
        permissive_result = MagicMock()
        permissive_result.rowcount = 1
        permissive_result.scalar = MagicMock(return_value=1)
        permissive_db = AsyncMock()
        permissive_db.execute = AsyncMock(return_value=permissive_result)
        permissive_db.commit = AsyncMock()
        permissive_ctx = AsyncMock()
        permissive_ctx.__aenter__ = AsyncMock(return_value=permissive_db)
        permissive_ctx.__aexit__ = AsyncMock(return_value=False)
        _session_factory = MagicMock(return_value=permissive_ctx)

        return _counting_exec, _per_job_peek, _stub_get_job, _session_factory

    async def test_cap_holds_across_two_concurrent_jobs(self, monkeypatch):
        """cap=1 → two parallel ``execute_all_nodes`` runs serialize through
        the global semaphore; max simultaneous active node executions is 1."""
        monkeypatch.setattr(settings, "execution_global_concurrency", 1)
        monkeypatch.setattr(settings, "execution_queue_timeout_seconds", 1800)
        ea._reset_execution_slot_sem()

        active = {"count": 0, "max_observed": 0}
        exec_fn, peek_fn, get_job_fn, session_fn = self._build_per_job_patches(
            active, exec_delay_s=0.02,
        )

        with patch("app.modules.execution_agent.async_session", session_fn), \
             patch("app.modules.execution_agent._get_job", get_job_fn), \
             patch("app.modules.execution_agent._peek_next_node", peek_fn), \
             patch("app.modules.execution_agent.execute_next_node", exec_fn):
            events_a, events_b = await asyncio.gather(
                _collect_sse(ea.execute_all_nodes("job-A")),
                _collect_sse(ea.execute_all_nodes("job-B")),
            )

        # Invariant (a): max concurrent node executions never exceeded the cap.
        assert active["max_observed"] <= 1, (
            f"Global semaphore violated — max_observed={active['max_observed']} "
            f"> cap=1. Cross-DAG invariant broken; the cap probably moved "
            "to per-job."
        )
        # Invariant (b): both jobs completed.
        types_a = [e[0] for e in events_a]
        types_b = [e[0] for e in events_b]
        assert "pipeline_complete" in types_a, f"job-A didn't complete: {types_a}"
        assert "pipeline_complete" in types_b, f"job-B didn't complete: {types_b}"
        # At least one of the two should have observed a `queued` event —
        # the second job MUST have queued behind the first under cap=1.
        # If neither did, the cap isn't actually gating across calls.
        any_queued = "queued" in types_a or "queued" in types_b
        assert any_queued, (
            "Neither job emitted 'queued' under cap=1 — the second job "
            "should have queued behind the first. If both completed "
            "without queueing, the semaphore probably isn't gating "
            "concurrent calls."
        )

    async def test_cap_two_allows_both_jobs_in_parallel(self, monkeypatch):
        """cap=2 → both jobs hold slots simultaneously; max_observed=2, no queue."""
        monkeypatch.setattr(settings, "execution_global_concurrency", 2)
        monkeypatch.setattr(settings, "execution_queue_timeout_seconds", 1800)
        ea._reset_execution_slot_sem()

        active = {"count": 0, "max_observed": 0}
        exec_fn, peek_fn, get_job_fn, session_fn = self._build_per_job_patches(
            active, exec_delay_s=0.05,  # longer than cap=1 test to ensure overlap
        )

        with patch("app.modules.execution_agent.async_session", session_fn), \
             patch("app.modules.execution_agent._get_job", get_job_fn), \
             patch("app.modules.execution_agent._peek_next_node", peek_fn), \
             patch("app.modules.execution_agent.execute_next_node", exec_fn):
            events_a, events_b = await asyncio.gather(
                _collect_sse(ea.execute_all_nodes("job-A")),
                _collect_sse(ea.execute_all_nodes("job-B")),
            )

        # Invariant: cap=2 allows both nodes to run simultaneously.
        assert active["max_observed"] <= 2
        # If max_observed is 1, the test isn't exercising the cross-job
        # path — the 50 ms exec sleep is long enough for both to overlap.
        assert active["max_observed"] == 2, (
            f"Expected max_observed=2 under cap=2 (both jobs hold slots "
            f"simultaneously), got {active['max_observed']}. The cross-job "
            "parallel path may not be exercising the global cap."
        )
        types_a = [e[0] for e in events_a]
        types_b = [e[0] for e in events_b]
        assert "pipeline_complete" in types_a
        assert "pipeline_complete" in types_b
        # Neither should have queued — cap was 2 and only 2 jobs ran.
        assert "queued" not in types_a
        assert "queued" not in types_b


# ===========================================================================
# §17.277 — public executor_inflight_count() (replaces metrics.py's
# direct private-attr access to _execution_slot_sem._value)
# ===========================================================================


@pytest.mark.smoke
class TestExecutorInflightCount:
    """§17.277 — sanctioned public accessor for the metrics module +
    future health endpoints. Encapsulates the private-attr read."""

    def test_returns_zero_when_semaphore_uninitialized(self, monkeypatch):
        """Lifespan pre-warmup / fresh-process state — returns 0 cleanly."""
        ea._reset_execution_slot_sem()  # ensure uninitialized
        assert ea.executor_inflight_count() == 0

    def test_returns_zero_when_no_slots_held(self, monkeypatch, _cap_one):
        """Cap=1, nobody holding the slot → inflight=0."""
        _ = ea._get_execution_slot_sem()  # lazy-init
        assert ea.executor_inflight_count() == 0

    async def test_returns_one_when_one_slot_held(self, monkeypatch, _cap_one):
        """Cap=1, one acquire → inflight=1. Release → back to 0."""
        sem = ea._get_execution_slot_sem()
        await sem.acquire()
        try:
            assert ea.executor_inflight_count() == 1
        finally:
            sem.release()
        assert ea.executor_inflight_count() == 0

    async def test_returns_cap_when_all_slots_held(self, monkeypatch):
        """Cap=3, three acquires → inflight=3 (full)."""
        monkeypatch.setattr(settings, "execution_global_concurrency", 3)
        ea._reset_execution_slot_sem()
        sem = ea._get_execution_slot_sem()
        await sem.acquire(); await sem.acquire(); await sem.acquire()
        try:
            assert ea.executor_inflight_count() == 3
        finally:
            sem.release(); sem.release(); sem.release()
        assert ea.executor_inflight_count() == 0
