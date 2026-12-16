"""§17.2842 — a coroutine test's leftover tasks are found, named, cancelled (tests/_leaked_tasks.py)."""
from __future__ import annotations

import asyncio

from tests import _leaked_tasks


async def _forever():
    await asyncio.sleep(3600)


async def test_only_the_tasks_started_since_the_snapshot_and_still_pending_count():
    old = asyncio.create_task(_forever(), name="old")
    before = _leaked_tasks.pending_tasks()
    done = asyncio.create_task(asyncio.sleep(0), name="done")
    await done
    new_a = asyncio.create_task(_forever(), name="new-a")
    new_b = asyncio.create_task(_forever(), name="new-b")
    await asyncio.sleep(0)
    leaked = _leaked_tasks.leaked_since(before)
    assert sorted(t.get_name() for t in leaked) == ["new-a", "new-b"]
    assert all("_forever" in _leaked_tasks.describe(t) for t in leaked)
    await _leaked_tasks.reap(leaked + [old])
    assert new_a.cancelled() and new_b.cancelled() and old.cancelled()
    assert _leaked_tasks.leaked_since(before) == []


async def test_a_coroutine_test_runs_under_the_guard(request):
    assert "_no_leaked_tasks" in request.fixturenames


def test_a_sync_test_does_not(request):
    assert "_no_leaked_tasks" not in request.fixturenames


# §17.2950 — strict by default; the body settles what it started; the telemetry writer stops between tests.

def test_strict_is_the_default_and_only_an_explicit_off_turns_it_off():
    assert _leaked_tasks.strict({}) is True
    assert _leaked_tasks.strict({"SCAFFOLD_STRICT_TASKS": ""}) is True
    assert _leaked_tasks.strict({"SCAFFOLD_STRICT_TASKS": "1"}) is True
    assert [_leaked_tasks.strict({"SCAFFOLD_STRICT_TASKS": v}) for v in ("0", "false", "OFF", "no")] == [False] * 4


async def test_settle_waits_for_finishing_tasks_and_their_children_and_leaves_the_endless_one():
    before = _leaked_tasks.pending_tasks()

    async def parent():
        await asyncio.sleep(0.02)
        asyncio.create_task(asyncio.sleep(0.05), name="child")

    quick = asyncio.create_task(asyncio.sleep(0.03), name="quick")
    spawner = asyncio.create_task(parent(), name="spawner")
    endless = asyncio.create_task(_forever(), name="endless")
    await _leaked_tasks.settle(before, timeout=0.5)
    assert quick.done() and spawner.done()
    assert [t.get_name() for t in _leaked_tasks.leaked_since(before)] == ["endless"]
    await _leaked_tasks.reap([endless])


async def test_settle_writes_the_queued_telemetry_and_stops_the_writer(monkeypatch):
    from app import model_router as mr

    written = []

    async def fake_write(resp):
        await asyncio.sleep(0.01)
        written.append(resp)

    monkeypatch.setattr(mr, "_write_telemetry", fake_write)
    before = _leaked_tasks.pending_tasks()
    assert mr._enqueue_telemetry("row-1") and mr._enqueue_telemetry("row-2")
    writer = mr._telemetry_task
    assert writer is not None and not writer.done()
    await _leaked_tasks.settle(before, timeout=2.0)
    assert written == ["row-1", "row-2"]
    assert writer.done() and mr._telemetry_task is None
    assert _leaked_tasks.leaked_since(before) == []


async def test_a_fire_and_forget_task_the_body_never_awaits_is_settled_not_leaked():
    """Without the §17.2950 body wrapper the strict guard fails this test (the task is still sleeping at teardown)."""
    asyncio.create_task(asyncio.sleep(0.2), name="fire-and-forget")



async def test_settle_closes_the_mcp_sessions_the_body_opened(monkeypatch):
    """§17.3046 — live (nightly integration lane 2026-12-16): a test that called a real runner left the pooled
    session's owner task and its transport's GET stream, post writer and dispatcher running for the pool's idle
    minute, and the strict guard failed the test at teardown. The fake opens a session the way the real transport
    does (a task group holding background tasks); settle must close both servers' sessions, not wait them out."""
    from contextlib import asynccontextmanager

    import anyio

    from app.modules import mcp_client as mc
    from app.modules.mcp_registry import McpServerSpec

    closed = []

    class _Session:
        async def list_tools(self):
            class R:
                tools = []
            return R()

    @asynccontextmanager
    async def fake_open(spec):
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(anyio.sleep_forever)          # the GET stream
                tg.start_soon(anyio.sleep_forever)          # the post writer
                yield _Session()
                tg.cancel_scope.cancel()
        finally:
            closed.append(spec.name)

    monkeypatch.setattr(mc, "_open_session", fake_open)
    specs = [McpServerSpec(name=f"lab-runner-{i}", transport="streamable_http",
                           endpoint=f"http://runner{i}.lab.test:8765/mcp/") for i in (1, 2)]
    before = _leaked_tasks.pending_tasks()
    for spec in specs:
        await mc.list_tools(spec, use_cache=False)
    assert len(_leaked_tasks.leaked_since(before)) >= 2 * 3      # owner + two transport tasks per session
    await _leaked_tasks.settle(before, timeout=2.0)
    assert sorted(closed) == ["lab-runner-1", "lab-runner-2"]
    assert _leaked_tasks.leaked_since(before) == []
