"""§17.2131–§17.2134 — the run broker's shutdown, cancel and stream contracts.

* §17.2131 — a graceful restart (``shutdown_all``) leaves an in-flight job
  ``running`` for the next boot's crash-resume instead of settling it as
  ``cancelled`` (a hard crash already resumed; a deploy stranded).
* §17.2132 — ``cancel`` keeps the run live until its task has exited: a slow
  unwind is ``cancelling``, ``is_running`` stays True and a start attaches.
* §17.2133 — a subscriber that falls behind the bounded buffer is never left
  waiting forever: it is told what it missed and keeps streaming.
* §17.2134 — every data frame carries an SSE ``id:``; a reconnect resumes after
  ``Last-Event-ID``; keepalive comments are not stored; a quiet stream gets
  keepalives from the broker.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

from app.modules import run_broker
from tests.conftest import mock_session


@pytest.fixture(autouse=True)
def _clean_registry(monkeypatch):
    run_broker._runs.clear()
    run_broker._stopped_for_shutdown.clear()
    monkeypatch.setattr(run_broker, "_redis", lambda: None)
    yield
    run_broker._runs.clear()
    run_broker._stopped_for_shutdown.clear()


def _frame(i: int) -> str:
    return f"event: node_done\ndata: {{\"n\": {i}}}\n\n"


def _source(frames: int, delay: float = 0.005, keepalive_every: int = 0):
    async def gen():
        for i in range(frames):
            await asyncio.sleep(delay)
            if keepalive_every and i % keepalive_every == 0:
                yield ": keepalive\n\n"
            yield _frame(i)
    return gen


def _ids(frames: list[str]) -> list[str]:
    return [f.split("\n", 1)[0][len("id: "):] for f in frames if f.startswith("id: ")]


def _ns(frames: list[str]) -> list[int]:
    return [int(f.split('"n": ')[1].split("}")[0]) for f in frames if '"n": ' in f]


async def _drain(agen, limit: int | None = None) -> list[str]:
    out: list[str] = []
    async for f in agen:
        out.append(f)
        if limit is not None and len(out) >= limit:
            break
    return out


# ── §17.2134 — ids, Last-Event-ID, keepalives ────────────────────────────

@pytest.mark.asyncio
async def test_every_data_frame_carries_a_rising_id_and_keepalives_are_not_stored():
    run = run_broker.start("j-ids", _source(12, keepalive_every=3))
    await asyncio.wait_for(run.done.wait(), timeout=5)
    frames = await _drain(run_broker.subscribe(run))
    assert _ns(frames) == list(range(12))
    ids = _ids(frames)
    assert len(ids) == 12 and len({i.split("-")[0] for i in ids}) == 1
    assert [int(i.split("-")[1]) for i in ids] == list(range(1, 13))
    assert not any(f.startswith(":") for _s, f in run.frames), "a keepalive was stored in the replay buffer"
    assert len(run.frames) == 12


@pytest.mark.asyncio
async def test_a_reconnect_resumes_after_its_last_event_id_even_when_the_buffer_wrapped(monkeypatch):
    """The old client skipped N frames by count; with keepalives in the buffer
    and a wrapped deque that count pointed at the wrong frame. An id cannot."""
    monkeypatch.setattr(run_broker, "MAX_FRAMES", 8)
    run = run_broker.start("j-resume", _source(20, delay=0.002, keepalive_every=2))
    await asyncio.wait_for(run.done.wait(), timeout=5)
    # A client rendered frames up to n=14 (seq 15), then dropped.
    last = f"{run.epoch}-15"
    frames = await _drain(run_broker.subscribe(run, last_event_id=last))
    assert _ns(frames) == [15, 16, 17, 18, 19]


@pytest.mark.asyncio
async def test_an_id_from_another_run_replays_this_run_whole():
    first = run_broker.start("j-epoch", _source(4))
    await asyncio.wait_for(first.done.wait(), timeout=5)
    old_last = _ids(await _drain(run_broker.subscribe(first)))[-1]
    second = run_broker.start("j-epoch", _source(6))
    await asyncio.wait_for(second.done.wait(), timeout=5)
    assert second.epoch != first.epoch
    assert _ns(await _drain(run_broker.subscribe(second, last_event_id=old_last))) == list(range(6))
    for junk in ("", "garbage", f"{second.epoch}-x", None):
        assert _ns(await _drain(run_broker.subscribe(second, last_event_id=junk))) == list(range(6))


@pytest.mark.asyncio
async def test_a_live_resume_streams_only_what_came_after():
    gate = asyncio.Event()

    async def gen():
        for i in range(3):
            yield _frame(i)
        await gate.wait()
        for i in range(3, 6):
            yield _frame(i)

    run = run_broker.start("j-live", lambda: gen())
    first = await _drain(run_broker.subscribe(run), limit=3)
    sub = run_broker.subscribe(run, last_event_id=_ids(first)[-1])
    gate.set()
    assert _ns(await asyncio.wait_for(_drain(sub), timeout=5)) == [3, 4, 5]


@pytest.mark.asyncio
async def test_a_quiet_run_sends_keepalives_to_its_subscribers():
    gate = asyncio.Event()

    async def gen():
        yield _frame(0)
        await gate.wait()
        yield _frame(1)

    run = run_broker.start("j-quiet", lambda: gen())
    sub = run_broker.subscribe(run, keepalive_s=0.02)
    got = await asyncio.wait_for(_drain(sub, limit=3), timeout=2)
    assert got[1] == ": keepalive\n\n" and got[2] == ": keepalive\n\n"
    gate.set()
    rest = await asyncio.wait_for(_drain(sub), timeout=2)
    assert _ns(rest) == [1]


# ── §17.2133 — a slow subscriber is never stranded ───────────────────────

@pytest.mark.asyncio
async def test_a_subscriber_that_falls_behind_the_buffer_keeps_streaming_and_ends(monkeypatch, caplog):
    """Before: past MAX_FRAMES queued, the subscriber was discarded with nothing
    on its queue and waited on queue.get() forever."""
    monkeypatch.setattr(run_broker, "MAX_FRAMES", 5)
    gate = asyncio.Event()

    async def gen():
        yield _frame(0)
        await gate.wait()
        for i in range(1, 30):
            yield _frame(i)

    run = run_broker.start("j-slow", lambda: gen())
    sub = run_broker.subscribe(run)
    first = await _drain(sub, limit=1)                # the consumer stalls here…
    gate.set()
    await asyncio.wait_for(run.done.wait(), timeout=5)  # …while 29 more frames land
    with caplog.at_level(logging.WARNING, logger="scaffold"):
        rest = await asyncio.wait_for(_drain(sub), timeout=2)
    assert _ns(first) == [0]
    assert rest[0].startswith(": 24 earlier frame(s)"), rest[:2]
    assert _ns(rest) == list(range(25, 30))
    assert any("run_broker_subscriber_lagged" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_many_subscribers_each_see_every_frame():
    run = run_broker.start("j-many", _source(30, delay=0.001))
    outs = await asyncio.gather(*[_drain(run_broker.subscribe(run)) for _ in range(4)])
    for out in outs:
        assert _ns(out) == list(range(30))


# ── §17.2132 — cancel ends the run only when the task has ────────────────

@pytest.mark.asyncio
async def test_a_slow_unwind_stays_running_until_the_task_exits(monkeypatch):
    monkeypatch.setattr(run_broker, "CANCEL_WAIT_S", 0.05)
    release = asyncio.Event()
    produced: list[str] = []

    async def gen():
        try:
            yield _frame(0)
            await asyncio.sleep(60)
        finally:
            await asyncio.shield(release.wait())   # the generator's DB cleanup, slow

    run = run_broker.start("j-slowcancel", lambda: gen())
    await asyncio.sleep(0.02)
    assert await run_broker.cancel("j-slowcancel") is True
    assert not run.done.is_set(), "the run was marked ended while its task was still unwinding"
    assert run_broker.is_running("j-slowcancel") and run_broker.is_cancelling("j-slowcancel")

    def second():
        produced.append("second")
        return _source(1)()

    assert run_broker.start("j-slowcancel", second) is run, "a start in the unwind window launched a second run"
    assert produced == []
    release.set()
    await asyncio.wait_for(run.done.wait(), timeout=2)
    assert not run_broker.is_running("j-slowcancel") and not run_broker.is_cancelling("j-slowcancel")


# ── §17.2131 — shutdown is not a cancel ──────────────────────────────────

@pytest.mark.asyncio
async def test_shutdown_marks_its_runs_and_a_new_start_clears_the_mark():
    seen: dict[str, bool] = {}

    def src(key):
        async def gen():
            try:
                yield _frame(0)
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                seen[key] = run_broker.stopped_for_shutdown(key)
                raise
        return gen

    run_broker.start("j-a", src("j-a"))
    run_broker.start("j-b", src("j-b"))
    await asyncio.sleep(0.02)
    await run_broker.shutdown_all()
    assert seen == {"j-a": True, "j-b": True}
    run_broker.start("j-a", _source(1))
    assert not run_broker.stopped_for_shutdown("j-a")


@pytest.mark.asyncio
async def test_an_operator_cancel_is_not_a_shutdown():
    seen: list[bool] = []

    async def gen():
        try:
            yield _frame(0)
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            seen.append(run_broker.stopped_for_shutdown("j-op"))
            raise

    run_broker.start("j-op", lambda: gen())
    await asyncio.sleep(0.02)
    await run_broker.cancel("j-op")
    assert seen == [False]


@pytest.mark.asyncio
async def test_shutdown_waits_once_for_all_runs_not_once_per_run(monkeypatch):
    monkeypatch.setattr(run_broker, "CANCEL_WAIT_S", 0.2)
    hold = asyncio.Event()

    def stubborn():
        async def gen():
            try:
                yield _frame(0)
                await asyncio.sleep(60)
            finally:
                await asyncio.shield(hold.wait())
        return gen

    for k in ("s1", "s2", "s3", "s4"):
        run_broker.start(k, stubborn())
    await asyncio.sleep(0.02)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await run_broker.shutdown_all()
    assert loop.time() - t0 < 0.6, "shutdown waited CANCEL_WAIT_S per run"
    hold.set()


def _executor_session():
    """The same fake session test_execution_agent_sse's cancel test uses: guard,
    dag check, tool tags, progress count, then the cleanup's guarded UPDATE."""
    from unittest.mock import AsyncMock, MagicMock
    guard = MagicMock(); guard.rowcount = 1
    dag_check = MagicMock(); dag_check.scalar.return_value = 1
    tools = MagicMock(); tools.mappings.return_value.all.return_value = [{"tool": "LLM"}]
    prog = MagicMock(); prog.mappings.return_value.first.return_value = {"total": 1, "done": 0}
    cleanup = MagicMock(); cleanup.first.return_value = ("running",)
    db = mock_session()
    db.execute = AsyncMock(side_effect=[guard, dag_check, tools, prog, cleanup])
    db.commit = AsyncMock()
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return db, MagicMock(return_value=ctx)


async def _cancel_the_executor(monkeypatch, *, shutdown: bool):
    """Drive the REAL execute_all_nodes to a CancelledError, with or without
    the shutdown mark, and return (re-raised?, the cleanup's settling writes)."""
    from unittest.mock import AsyncMock, patch
    from app.config import settings
    from app.modules import execution_agent as ea
    monkeypatch.setattr(settings, "parallel_execution_enabled", False)
    if shutdown:
        run_broker._stopped_for_shutdown.add("job-1")
    db, session = _executor_session()
    reraised = False
    with patch.object(ea, "async_session", session), \
         patch.object(ea, "_get_job", AsyncMock(return_value={"status": "executing", "id": "job-1"})), \
         patch.object(ea, "_peek_next_node", AsyncMock(return_value={"node_key": "T1", "title": "T", "tool": "LLM"})), \
         patch.object(ea, "execute_next_node", AsyncMock(side_effect=asyncio.CancelledError())):
        try:
            async for _ in ea.execute_all_nodes("job-1"):
                pass
        except asyncio.CancelledError:
            reraised = True
        await ea.drain_cleanup_tasks()
    settled = [c for c in db.execute.call_args_list
               if len(c.args) > 1 and isinstance(c.args[1], dict) and c.args[1].get("to") in ("cancelled", "failed")]
    return reraised, settled


@pytest.mark.asyncio
async def test_a_run_stopped_by_shutdown_is_left_running_for_crash_resume(monkeypatch, caplog):
    with caplog.at_level(logging.INFO):
        reraised, settled = await _cancel_the_executor(monkeypatch, shutdown=True)
    assert reraised, "the CancelledError must still propagate"
    assert settled == [], f"a shutdown settled the job: {settled}"
    assert any("left running for crash-resume (reason=shutdown)" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_an_operator_cancel_of_the_executor_still_settles_cancelled(monkeypatch):
    reraised, settled = await _cancel_the_executor(monkeypatch, shutdown=False)
    assert reraised
    assert [c.args[1]["to"] for c in settled] == ["cancelled"]


@pytest.mark.asyncio
async def test_a_persisted_replay_is_cut_after_the_last_event_id_of_the_same_run():
    run = run_broker.start("j-replay", _source(5))
    await asyncio.wait_for(run.done.wait(), timeout=5)
    stored = [f for _s, f in run.frames]
    assert _ns(run_broker.frames_after(stored, f"{run.epoch}-3")) == [3, 4]
    assert _ns(run_broker.frames_after(stored, "deadbeef-3")) == [0, 1, 2, 3, 4]
    assert _ns(run_broker.frames_after(stored, None)) == [0, 1, 2, 3, 4]
