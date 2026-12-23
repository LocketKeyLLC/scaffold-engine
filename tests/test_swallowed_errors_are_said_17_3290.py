"""§17.3290 — ruff S110/S112 (`try/except: pass|continue`) swept to zero in app/ and pipelines/.

Each test drives the REAL code path with a failure injected by monkeypatch and asserts what used to happen
silently is now logged (caplog) or, for the one fail-open safety screen, refused. The helper the sites share
(app/utils/best_effort.py) is pinned first: a cancel always propagates, secrets never reach the log line.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from unittest.mock import AsyncMock, patch
from tests.conftest import make_mock_db, mock_session

import pytest

from app.utils import best_effort as be

FAKE_KEY = "sk-" + "Q7f" * 9   # made up; the redactor's OpenAI-style shape


def _events(caplog, level=None):
    return [r.getMessage() for r in caplog.records if level is None or r.levelno == level]


# ── the shared helper ────────────────────────────────────────────────────────────────────────────────────────────


def test_best_effort_logs_the_failure_at_the_asked_level_and_redacts(caplog):
    caplog.set_level(logging.DEBUG, logger="scaffold")
    with be.best_effort("thing_failed", level=logging.WARNING, where="x"):
        raise RuntimeError(f"upstream said key={FAKE_KEY}")
    msgs = _events(caplog, logging.WARNING)
    assert len(msgs) == 1 and 'event="thing_failed"' in msgs[0] and "where='x'" in msgs[0]
    assert "RuntimeError" in msgs[0] and FAKE_KEY not in msgs[0]


def test_best_effort_never_swallows_a_cancel():
    with pytest.raises(asyncio.CancelledError), be.best_effort("x"):
        raise asyncio.CancelledError()


@pytest.mark.asyncio
async def test_rollback_quietly_says_a_failed_rollback_at_debug(caplog):
    caplog.set_level(logging.DEBUG, logger="scaffold")
    db = mock_session()
    db.rollback.side_effect = ConnectionError("connection is closed")
    await be.rollback_quietly(db, where="unit")
    assert any('event="rollback_failed"' in m and "where='unit'" in m for m in _events(caplog, logging.DEBUG))


@pytest.mark.asyncio
async def test_reap_task_logs_an_error_the_task_died_of_and_absorbs_its_own_cancel(caplog):
    caplog.set_level(logging.DEBUG, logger="scaffold")

    async def boom():
        raise ValueError("worker blew up")

    async def sleeper():
        await asyncio.sleep(30)

    t_err = asyncio.ensure_future(boom())
    t_slow = asyncio.ensure_future(sleeper())
    await asyncio.sleep(0)
    await be.reap_task(t_err, where="err")
    await be.reap_task(t_slow, where="slow")
    warns = _events(caplog, logging.WARNING)
    assert len(warns) == 1 and "reaped_task_failed" in warns[0] and "worker blew up" in warns[0]
    assert t_slow.cancelled()


async def test_reap_task_lets_a_cancel_of_the_caller_go_on_up():
    """The reaped task's own cancel is absorbed; a cancel aimed at the task CALLING reap_task is not."""
    async def sleeper():
        await asyncio.sleep(30)

    async def shutdown(worker):
        await be.reap_task(worker, where="caller-cancel")
        return "finished"            # reached only if the caller's cancel was swallowed

    async def stubborn():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)  # still winding down while reap_task awaits it
            raise

    worker = asyncio.ensure_future(stubborn())
    await asyncio.sleep(0)
    caller = asyncio.ensure_future(shutdown(worker))
    await asyncio.sleep(0.01)          # caller is now inside reap_task, awaiting the worker
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert caller.cancelled()


# ── defect: a safety screen that RAISED judged the command read-only ─────────────────────────────────────────────


def test_read_only_screen_fails_closed_when_the_unsafe_screen_raises(monkeypatch, caplog):
    from app.modules import assist_guide, assist_state_check
    caplog.set_level(logging.WARNING, logger="scaffold")
    assert assist_state_check.read_only_command("cat /etc/hostname") is True   # the baseline: a plain read passes

    def broken(_text):
        raise RuntimeError("screen crashed")
    monkeypatch.setattr(assist_guide, "find_shell_unsafe_commands", broken)
    assert assist_state_check.read_only_command("cat /etc/hostname") is False
    assert any("read_only_unsafe_screen_failed" in m for m in _events(caplog, logging.WARNING))


# ── defect: a worker / task that died of an ERROR while being reaped was dropped without a word ──────────────────


@pytest.mark.asyncio
async def test_inflight_worker_error_is_logged_not_dropped(caplog):
    from app.modules import execution_agent
    caplog.set_level(logging.WARNING)

    async def failed():
        raise KeyError("node vanished")

    async def cancelled():
        await asyncio.sleep(30)

    t1 = asyncio.ensure_future(failed())
    t2 = asyncio.ensure_future(cancelled())
    await asyncio.sleep(0)
    t2.cancel()
    await execution_agent._await_keepalives_cancelled(t1, t2)
    warns = [m for m in _events(caplog, logging.WARNING) if "inflight_task_failed" in m]
    assert len(warns) == 1 and "node vanished" in warns[0]   # the cancelled one is the expected outcome, not said


@pytest.mark.asyncio
async def test_dependency_wait_stop_says_an_error_the_wait_died_of(caplog):
    from app import startup_deps
    caplog.set_level(logging.WARNING, logger="scaffold")

    async def died():
        raise OSError("db unreachable")
    t = asyncio.ensure_future(died())
    await asyncio.sleep(0)
    await startup_deps.stop_dependency_wait(t)
    assert any("reaped_task_failed" in m and "dependency_wait" in m for m in _events(caplog, logging.WARNING))


# ── defect: a replay write that failed vanished ─────────────────────────────────────────────────────────────────


class _Pipe:
    def __init__(self, fail):
        self.fail = fail

    def rpush(self, *a):
        pass

    def ltrim(self, *a):
        pass

    def expire(self, *a):
        pass

    async def execute(self):
        if self.fail:
            raise ConnectionError("redis down")


class _Client:
    def __init__(self):
        self.fail = True

    def pipeline(self):
        return _Pipe(self.fail)


@pytest.mark.asyncio
async def test_replay_write_failure_is_said_once_then_quiet_then_recovery(monkeypatch, caplog):
    from app.modules import run_broker
    caplog.set_level(logging.DEBUG, logger="scaffold")
    client = _Client()
    monkeypatch.setattr(run_broker, "_redis", lambda: client)
    monkeypatch.setattr(run_broker, "_replay_failing", False)
    loop = asyncio.get_running_loop()
    for frames in (["a", "b"], ["c"]):
        q: asyncio.Queue = asyncio.Queue()
        for f in frames:
            q.put_nowait(f)
        await run_broker._writer((loop, "job-x"), q)
    client.fail = False
    q = asyncio.Queue()
    q.put_nowait("d")
    await run_broker._writer((loop, "job-x"), q)
    failed = [r for r in caplog.records if "run_broker_replay_write_failed" in r.getMessage()]
    assert [r.levelno for r in failed] == [logging.WARNING, logging.DEBUG]
    assert "frames_lost=2" in failed[0].getMessage() and "job-x" in failed[0].getMessage()
    assert any("run_broker_replay_write_recovered" in m for m in _events(caplog, logging.INFO))


# ── defect: a template whose test RAISED was skipped silently and the next one drafted the step ─────────────────


class _Tmpl:
    def __init__(self, name, applies):
        self.name = name
        self._applies = applies

    def applies(self, node, truth):
        return self._applies(node, truth)


def test_select_template_says_a_template_that_raised(monkeypatch, caplog):
    from app.modules import runbook_templates as rt
    caplog.set_level(logging.WARNING, logger="scaffold")

    def boom(node, truth):
        raise TypeError("applies crashed")
    bad = _Tmpl("broken_tmpl", boom)
    good = _Tmpl("good_tmpl", lambda n, t: True)
    monkeypatch.setattr(rt, "spans_guests_with", lambda node, services: False)
    monkeypatch.setattr(rt, "subject_gid", lambda node, truth: "103")
    monkeypatch.setattr(rt, "TEMPLATES", [bad, good])
    node = {"node_key": "T9", "title": "Restart the app", "description": "", "prompt_template": ""}
    assert rt.select_template(node, truth=object()) is good   # the skip stays: one broken template never stops the rest
    warns = [m for m in _events(caplog, logging.WARNING) if "runbook_template_applies_failed" in m]
    assert len(warns) == 1 and "broken_tmpl" in warns[0] and "T9" in warns[0]


# ── defect: a submit's post-commit step that RAISED left no line (its siblings were loud) ──────────────────────


@pytest.mark.asyncio
async def test_submit_learn_step_failure_is_logged_and_the_commit_stands(caplog):
    from app.routers import assist as assist_router
    from app.routers.assist import AssistSubmitInput
    caplog.set_level(logging.WARNING, logger="scaffold")
    with contextlib.ExitStack() as es:
        for p in (
            patch.object(assist_router.settings, "assist_decision_deliberation_enabled", False),
            patch.object(assist_router.settings, "assist_capture_facts_enabled", False),
            patch.object(assist_router.settings, "assist_unified_memory_enabled", False),
            patch.object(assist_router.settings, "assist_block_on_failed_verify", False),
            patch.object(assist_router.settings, "assist_block_on_incomplete_verify", False),
            patch.object(assist_router.settings, "assist_verify_on_submit", False),
            patch.object(assist_router.settings, "assist_learn_substitutions", True),
            patch.object(assist_router.assist_agent, "get_session",
                         new=AsyncMock(return_value={"status": "active", "handoff_policy": "manual"})),
            patch.object(assist_router.assist_agent, "submit_step",
                         new=AsyncMock(return_value={"status": "committed"})),
            patch.object(assist_router.assist_agent, "learn_from_submit",
                         new=AsyncMock(side_effect=RuntimeError("extractor down"))),
            patch.object(assist_router.assist_agent, "check_submit_grounding",
                         new=AsyncMock(side_effect=LookupError("memory gone"))),
            patch.object(assist_router.assist_agent, "schedule_reconcile_on_commit"),
        ):
            es.enter_context(p)
        result = await assist_router.assist_submit(
            "sid-1", AssistSubmitInput(node_key="T1", action="submit", output="did it"), make_mock_db([]))
    assert result["status"] == "committed" and "learned_substitutions" not in result
    warns = _events(caplog, logging.WARNING)
    assert any("assist_submit_learn_substitutions_failed" in m and "extractor down" in m for m in warns)
    assert any("assist_submit_grounding_check_failed" in m and "memory gone" in m for m in warns)


def test_note_swallowed_redacts_its_fields_too(caplog):
    caplog.set_level(logging.DEBUG, logger="scaffold")
    secret = "sk-scaffold-" + "a1b2c3d4" * 6
    be.note_swallowed("probe_failed", ValueError("x"), level=logging.WARNING, node_key="T3", detail=f"key={secret}")
    assert "probe_failed" in caplog.text and "T3" in caplog.text
    assert secret not in caplog.text
