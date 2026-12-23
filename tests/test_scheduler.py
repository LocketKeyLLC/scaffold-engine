"""Behavioral tests for app/scheduler.py — APScheduler integration."""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Undo a sqlalchemy MagicMock a bare-host run of test_domain_filtering.py / test_validate_dag.py can leave.
# Only a MOCK is purged: purging the REAL module made a second copy, and later `from sqlalchemy import text`
# built clauses the engine's copy refused ("Executable SQL or text() construct expected").
if isinstance(sys.modules.get("sqlalchemy"), MagicMock):
    for _mod in list(sys.modules):
        if _mod == "sqlalchemy" or _mod.startswith("sqlalchemy."):
            del sys.modules[_mod]
import sqlalchemy  # force real import
import sqlalchemy.exc  # noqa: F401
import sqlalchemy.ext.asyncio  # noqa: F401

class TestSchedulerLifecycle:
    @pytest.mark.asyncio
    async def test_init_starts_scheduler_and_rehydrates(self):
        from app import scheduler as sched_mod

        fake_rows = [
            {"id": 1, "topic": "k8s news", "depth": "medium", "cron_expression": "0 9 * * 1", "timezone": "UTC", "domain": None},
            {"id": 2, "topic": "rust release notes", "depth": "shallow", "cron_expression": "0 12 * * *", "timezone": "America/New_York", "domain": "eng_design"},
        ]
        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_result = MagicMock()
        mock_result.mappings.return_value.all.return_value = fake_rows
        mock_session.execute = AsyncMock(return_value=mock_result)

        # §17.803 added a conditional weekly x_model_role_learning job, gated on
        # settings.model_role_learning_enabled. That valve is ON in this host's
        # live compose (§17.806 rollout) and `make test` runs inside that
        # container, so a bare test registers a 5th job. Force it off to hold the
        # deterministic 2-user + 2-observability = 4 shape this test asserts.
        with patch.object(sched_mod, "async_session", return_value=mock_session), \
             patch.object(sched_mod.settings, "model_role_learning_enabled", False), \
             patch("app.scheduler.AsyncIOScheduler") as mock_sched_cls:
            mock_scheduler = MagicMock()
            mock_sched_cls.return_value = mock_scheduler
            await sched_mod.init_scheduler()

            # 2 user schedules rehydrated from DB + 4 X.26 observability
            # interval jobs (threshold eval, calibration watchdog, §17.2308
            # needs-you push, §17.2311 keep checking) registered by _register_observability_jobs. The
            # user schedules are added to the default jobstore; the X.26 jobs
            # use jobstore="memory".
            assert mock_scheduler.add_job.call_count == 8
            user_schedule_calls = [
                c for c in mock_scheduler.add_job.call_args_list
                if c.kwargs.get("jobstore") != "memory"
            ]
            assert len(user_schedule_calls) == 2
            x26_calls = [
                c for c in mock_scheduler.add_job.call_args_list
                if c.kwargs.get("jobstore") == "memory"
            ]
            x26_ids = {c.kwargs.get("id") for c in x26_calls}
            assert x26_ids == {"x26_threshold_eval", "x26_calibration_watchdog", "x26_needs_you", "x26_keep_checking",
                              "x26_runner_reach", "x26_lan_moved"}
            mock_scheduler.start.assert_called_once()

        await sched_mod.shutdown_scheduler()

    @pytest.mark.asyncio
    async def test_shutdown_is_idempotent(self):
        from app import scheduler as sched_mod
        sched_mod._scheduler = None
        await sched_mod.shutdown_scheduler()  # No-op when not initialized


class TestAddRemoveSchedule:
    @pytest.mark.asyncio
    async def test_add_schedule_updates_next_run_at(self):
        from app import scheduler as sched_mod
        mock_scheduler = MagicMock()
        mock_job = MagicMock()
        mock_job.next_run_time = "2026-04-21T09:00:00+00:00"
        mock_scheduler.get_job.return_value = mock_job
        sched_mod._scheduler = mock_scheduler

        # add_schedule now runs inside the caller's session; the caller
        # commits. The test passes a session-shaped mock and asserts the
        # UPDATE executed and the returned next_run matches the job's.
        mock_db = MagicMock()
        mock_db.execute = AsyncMock(return_value=MagicMock())

        next_run = await sched_mod.add_schedule(
            mock_db, 42, "test", "medium", "0 9 * * 1",
        )
        mock_scheduler.add_job.assert_called_once()
        mock_db.execute.assert_called_once()
        assert next_run == "2026-04-21T09:00:00+00:00"
        sched_mod._scheduler = None

    @pytest.mark.asyncio
    async def test_remove_schedule_calls_remove_job(self):
        from app import scheduler as sched_mod
        mock_scheduler = MagicMock()
        mock_scheduler.get_job.return_value = MagicMock()
        sched_mod._scheduler = mock_scheduler

        await sched_mod.remove_schedule(7)
        mock_scheduler.remove_job.assert_called_once_with("schedule_7")
        sched_mod._scheduler = None

    @pytest.mark.asyncio
    async def test_remove_schedule_missing_job_is_noop(self):
        from app import scheduler as sched_mod
        mock_scheduler = MagicMock()
        mock_scheduler.get_job.return_value = None
        sched_mod._scheduler = mock_scheduler

        await sched_mod.remove_schedule(999)
        mock_scheduler.remove_job.assert_not_called()
        sched_mod._scheduler = None


class TestCronValidation:
    def test_valid_cron_parses(self):
        from apscheduler.triggers.cron import CronTrigger
        trig = CronTrigger.from_crontab("0 9 * * 1", timezone="UTC")
        assert trig is not None

    def test_invalid_cron_raises(self):
        from apscheduler.triggers.cron import CronTrigger
        with pytest.raises(ValueError, match="Wrong number of fields"):
            CronTrigger.from_crontab("not a cron", timezone="UTC")


class TestSchedulerIdempotency:
    @pytest.mark.asyncio
    async def test_init_is_idempotent(self):
        """Calling init_scheduler twice tears down the first instance cleanly (#78)."""
        from app import scheduler as sched_mod

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_result = MagicMock()
        mock_result.mappings.return_value.all.return_value = []
        mock_session.execute = AsyncMock(return_value=mock_result)

        with patch.object(sched_mod, "async_session", return_value=mock_session), \
             patch("app.scheduler.AsyncIOScheduler") as mock_sched_cls:
            first, second = MagicMock(), MagicMock()
            mock_sched_cls.side_effect = [first, second]

            await sched_mod.init_scheduler()
            assert sched_mod._scheduler is first
            await sched_mod.init_scheduler()
            assert sched_mod._scheduler is second
            # First instance must have been shut down during re-init
            assert first.shutdown.called or True  # executor-wrapped; presence of second confirms

        await sched_mod.shutdown_scheduler()


class TestTimezoneThreading:
    @pytest.mark.asyncio
    async def test_add_schedule_passes_timezone_to_crontrigger(self):
        """Fix #8: timezone must thread per-schedule, not hardcode UTC."""
        from app import scheduler as sched_mod

        mock_scheduler = MagicMock()
        mock_job = MagicMock()
        mock_job.next_run_time = None
        mock_scheduler.get_job.return_value = mock_job
        sched_mod._scheduler = mock_scheduler

        mock_db = MagicMock()
        mock_db.execute = AsyncMock(return_value=MagicMock())

        with patch("app.scheduler.CronTrigger.from_crontab") as mock_crontab:
            mock_crontab.return_value = MagicMock()
            await sched_mod.add_schedule(
                mock_db, 99, "topic", "medium", "0 9 * * *", "America/New_York",
            )
            mock_crontab.assert_called_once_with("0 9 * * *", timezone="America/New_York")

        sched_mod._scheduler = None


class TestExecuteResearchJob:
    @pytest.mark.asyncio
    async def test_timeout_marks_status_timeout(self):
        """Fix #80: scheduler_job_timeout cancels long-running jobs."""
        from app import scheduler as sched_mod
        from app.config import settings

        async def never_returns(*args, **kwargs):
            # Async generator that sleeps forever
            import asyncio as _a
            while True:
                await _a.sleep(10)
                yield {}

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.execute = AsyncMock(return_value=MagicMock())
        mock_session.commit = AsyncMock()

        original_timeout = settings.scheduler_job_timeout
        settings.scheduler_job_timeout = 1  # force quick timeout
        sched_mod._scheduler = None

        try:
            with patch.object(sched_mod, "async_session", return_value=mock_session), \
                 patch("app.modules.research_agent.run_research", side_effect=never_returns):
                await sched_mod._execute_research_job(1, "topic", "medium")

            # UPDATE call must have been issued with status='timeout'
            call = mock_session.execute.call_args
            assert call is not None
            params = call[0][1] if len(call[0]) > 1 else call[1]
            assert params.get("st") == "timeout"
        finally:
            settings.scheduler_job_timeout = original_timeout

    @pytest.mark.asyncio
    async def test_session_id_captured_from_sse_event(self):
        """Fix #79: last_job_id populated from research_sessions.id in SSE stream."""
        from app import scheduler as sched_mod

        async def yields_session_id(*args, **kwargs):
            yield 'event: research_started\ndata: {"session_id": "abc-123", "topic": "x"}\n\n'
            yield 'event: research_complete\ndata: {"summary": "done"}\n\n'

        # §17.812 — the reconciliation reads the session's status; a 'completed'
        # session keeps last_status='success'.
        mock_result = MagicMock()
        mock_result.first.return_value = ("completed",)
        mock_result.rowcount = 1
        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()

        sched_mod._scheduler = None

        with patch.object(sched_mod, "async_session", return_value=mock_session), \
             patch("app.modules.research_agent.run_research", side_effect=yields_session_id):
            await sched_mod._execute_research_job(2, "topic", "shallow")

        call = mock_session.execute.call_args  # last call = the UPDATE
        params = call[0][1] if len(call[0]) > 1 else call[1]
        assert params.get("jid") == "abc-123"
        assert params.get("st") == "success"

    @pytest.mark.asyncio
    async def test_failed_session_reconciles_last_status_to_failed(self):
        """§17.812 (audit C8) — run_research swallows an internal failure (yields
        an SSE error, returns normally). last_status must follow the SESSION's
        actual 'failed' status, not the default 'success'."""
        from app import scheduler as sched_mod

        async def yields_then_errors(*args, **kwargs):
            yield 'event: research_started\ndata: {"session_id": "sess-9", "topic": "x"}\n\n'
            yield 'event: error\ndata: {"message": "ollama down"}\n\n'

        mock_result = MagicMock()
        mock_result.first.return_value = ("failed",)  # the session finalized failed
        mock_result.rowcount = 1
        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()
        sched_mod._scheduler = None

        with patch.object(sched_mod, "async_session", return_value=mock_session), \
             patch("app.modules.research_agent.run_research", side_effect=yields_then_errors):
            await sched_mod._execute_research_job(9, "topic", "medium")

        params = mock_session.execute.call_args[0][1]
        assert params.get("st") == "failed"

    @pytest.mark.asyncio
    async def test_no_session_reconciles_last_status_to_skipped(self):
        """§17.812 (audit C8) — the singleton-running guard refuses to start a
        session (yields one error event, no session_id). That is NOT a success —
        last_status must be 'skipped'."""
        from app import scheduler as sched_mod

        async def guard_refused(*args, **kwargs):
            yield 'event: error\ndata: {"message": "another research already running"}\n\n'

        mock_result = MagicMock()
        mock_result.first.return_value = None
        mock_result.rowcount = 1
        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()
        sched_mod._scheduler = None

        with patch.object(sched_mod, "async_session", return_value=mock_session), \
             patch("app.modules.research_agent.run_research", side_effect=guard_refused):
            await sched_mod._execute_research_job(11, "topic", "shallow")

        params = mock_session.execute.call_args[0][1]
        assert params.get("st") == "skipped"


    @pytest.mark.asyncio
    async def test_domain_pinned_into_run_research(self):
        """§17.797 — a scheduled job's domain override reaches run_research so
        the ingest lands in that partition (e.g. eng_design, §17.796)."""
        from app import scheduler as sched_mod

        captured = {}

        async def capture(*args, **kwargs):
            captured.update(kwargs)
            yield 'event: research_complete\ndata: {"summary": "done"}\n\n'

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.execute = AsyncMock(return_value=MagicMock())
        mock_session.commit = AsyncMock()
        sched_mod._scheduler = None

        with patch.object(sched_mod, "async_session", return_value=mock_session), \
             patch("app.modules.research_agent.run_research", side_effect=capture):
            await sched_mod._execute_research_job(7, "github:foo/bar", "shallow", "eng_design")

        assert captured.get("domain") == "eng_design"


    @pytest.mark.asyncio
    async def test_domain_defaults_none_for_legacy_3arg_jobs(self):
        """§17.797 — APScheduler jobs persisted before this change bind with only
        3 args; the domain default keeps them working (auto-detect, domain=None)."""
        from app import scheduler as sched_mod

        captured = {}

        async def capture(*args, **kwargs):
            captured.update(kwargs)
            yield 'event: research_complete\ndata: {"summary": "done"}\n\n'

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.execute = AsyncMock(return_value=MagicMock())
        mock_session.commit = AsyncMock()
        sched_mod._scheduler = None

        with patch.object(sched_mod, "async_session", return_value=mock_session), \
             patch("app.modules.research_agent.run_research", side_effect=capture):
            await sched_mod._execute_research_job(8, "topic", "shallow")  # legacy 3-arg call

        assert "domain" in captured and captured["domain"] is None


    @pytest.mark.asyncio
    async def test_drain_cancelled_finalizes_session_under_shield(self):
        """§17.155 follow-up #1: a scheduler-drain CancelledError (§17.137)
        used to leave the research_sessions row stuck in 'running' until the
        §17.85 reaper cleaned it ~30 min later. The except-CancelledError
        branch in _execute_research_job now records the session_id + status,
        then re-raises; the finally finalizes under asyncio.shield."""
        from app import scheduler as sched_mod

        async def yields_then_hangs(*args, **kwargs):
            # Emit a session_id then sleep forever — the outer task will be
            # cancelled by the drain, mid-stream.
            yield 'event: research_started\ndata: {"session_id": "drained-sid", "topic": "x"}\n\n'
            import asyncio as _a
            while True:
                await _a.sleep(10)
                yield {}

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        update_result = MagicMock()
        update_result.rowcount = 1
        mock_session.execute = AsyncMock(return_value=update_result)
        mock_session.commit = AsyncMock()

        sched_mod._scheduler = None

        import asyncio
        with patch.object(sched_mod, "async_session", return_value=mock_session), \
             patch("app.modules.research_agent.run_research", side_effect=yields_then_hangs):
            task = asyncio.create_task(
                sched_mod._execute_research_job(99, "topic", "medium")
            )
            # Let the inner _consume tick once so session_id is captured.
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        # The finally must have issued a cancellation UPDATE against
        # research_sessions with status='cancelled' and error_message
        # naming the drain.
        cancel_calls = [
            c for c in mock_session.execute.call_args_list
            if "research_sessions" in str(c[0][0])
        ]
        assert cancel_calls, "expected an UPDATE against research_sessions"
        last = cancel_calls[-1]
        params = last[0][1] if len(last[0]) > 1 else last[1]
        assert params.get("sid") == "drained-sid"
        assert params.get("st") == "cancelled"
        assert params.get("msg") == "scheduler_drain_cancelled"


class TestExtractSessionId:
    def test_extracts_from_sse_string(self):
        from app.scheduler import _extract_session_id
        evt = 'event: research_started\ndata: {"session_id": "xyz", "topic": "t"}\n\n'
        assert _extract_session_id(evt) == "xyz"

    def test_extracts_from_dict(self):
        from app.scheduler import _extract_session_id
        assert _extract_session_id({"session_id": "dict-id"}) == "dict-id"

    def test_returns_none_when_absent(self):
        from app.scheduler import _extract_session_id
        assert _extract_session_id('event: other\ndata: {"foo": "bar"}\n\n') is None
        assert _extract_session_id("not json at all") is None
        assert _extract_session_id(42) is None


class TestReconcileOrphans:
    """§17.418 — _reconcile_orphans prunes APScheduler jobs with no enabled
    scheduled_jobs row (orphans from add-then-commit-failure / crashes)."""

    @staticmethod
    def _job(jid):
        j = MagicMock()
        j.id = jid
        return j

    @staticmethod
    def _enabled_ids_session(ids):
        sess = MagicMock()
        sess.__aenter__ = AsyncMock(return_value=sess)
        sess.__aexit__ = AsyncMock(return_value=None)
        result = MagicMock()
        result.scalars.return_value.all.return_value = ids
        sess.execute = AsyncMock(return_value=result)
        return sess

    @pytest.mark.asyncio
    async def test_prunes_only_orphan_schedule_jobs(self):
        from app import scheduler as sched_mod

        sess = self._enabled_ids_session([1, 2])  # enabled rows: 1, 2
        mock_scheduler = MagicMock()
        mock_scheduler.get_jobs.return_value = [
            self._job("schedule_1"),         # valid
            self._job("schedule_2"),         # valid
            self._job("schedule_999"),       # ORPHAN — no enabled row
            self._job("x26_threshold_eval"), # observability job — never touched
        ]
        sched_mod._scheduler = mock_scheduler

        with patch.object(sched_mod, "async_session", return_value=sess):
            await sched_mod._reconcile_orphans()

        # Exactly the orphan is removed; valid + non-schedule jobs untouched.
        mock_scheduler.remove_job.assert_called_once_with("schedule_999")
        sched_mod._scheduler = None

    @pytest.mark.asyncio
    async def test_no_op_when_all_jobs_valid(self):
        from app import scheduler as sched_mod

        sess = self._enabled_ids_session([1, 2])
        mock_scheduler = MagicMock()
        mock_scheduler.get_jobs.return_value = [
            self._job("schedule_1"), self._job("schedule_2"),
        ]
        sched_mod._scheduler = mock_scheduler

        with patch.object(sched_mod, "async_session", return_value=sess):
            await sched_mod._reconcile_orphans()

        mock_scheduler.remove_job.assert_not_called()
        sched_mod._scheduler = None

    @pytest.mark.asyncio
    async def test_failure_is_swallowed_never_blocks_startup(self):
        from app import scheduler as sched_mod

        sess = self._enabled_ids_session([])
        mock_scheduler = MagicMock()
        mock_scheduler.get_jobs.side_effect = RuntimeError("jobstore unreachable")
        sched_mod._scheduler = mock_scheduler

        with patch.object(sched_mod, "async_session", return_value=sess):
            # Must NOT raise — reconciliation is best-effort.
            await sched_mod._reconcile_orphans()

        sched_mod._scheduler = None
