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
