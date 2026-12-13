"""§17.2692 — the paper lab's fill-stream task is held for its life and cancelled (and awaited) at engine shutdown.

Before: install() discarded the task `loop.create_task(run_fill_tracker())` returned; asyncio holds tasks weakly, and
nothing cancelled it at shutdown ("Task was destroyed but it is pending"), so its finally-flush never ran."""
from __future__ import annotations

import asyncio
import gc
from unittest.mock import patch

import pytest

from app import labs
from app.modules import paper_wire_engine_entry_module as entry


@pytest.mark.asyncio
async def test_the_task_is_held_and_shutdown_cancels_and_awaits_it():
    ended: list[str] = []

    async def stream():
        try:
            await asyncio.sleep(3600)
        finally:
            ended.append("flushed")     # the tracker's finally writes its buffered fills here

    with patch.object(entry, "run_fill_tracker", stream):
        task = entry._start_stream_consumer()
        task2 = entry._start_stream_consumer()
    del task, task2
    gc.collect()
    await asyncio.sleep(0)
    assert len(entry._TASKS) == 2                 # held: nothing but this set references them
    await labs.shutdown_labs()
    await asyncio.sleep(0)                        # the done-callbacks run on the next turn
    assert ended == ["flushed", "flushed"] and entry._TASKS == set()


@pytest.mark.asyncio
async def test_one_labs_failed_shutdown_does_not_stop_the_others(caplog):
    async def boom():
        raise RuntimeError("x")

    with patch.object(entry, "shutdown", boom):
        await labs.shutdown_labs(("paper_wire_engine_entry_module", "no_such_lab_module"))
    assert "lab_shutdown_failed" in caplog.text
