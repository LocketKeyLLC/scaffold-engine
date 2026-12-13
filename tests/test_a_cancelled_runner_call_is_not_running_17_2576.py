"""§17.2576 — a runner command whose caller is cancelled is no longer counted as "running now" (CancelledError is a
BaseException and skipped every handler, so `runner_activity.finished` never ran)."""
from __future__ import annotations

import asyncio

import pytest

from app.modules import mcp_client as mc
from app.modules import runner_activity as ra
from app.modules.mcp_registry import McpServerSpec


@pytest.mark.asyncio
async def test_cancelled_calls_leave_nothing_in_flight(monkeypatch):
    ra.reset()
    entered = asyncio.Event()

    async def hang(spec, fn):
        entered.set()
        await asyncio.sleep(3600)
    monkeypatch.setattr(mc, "_with_session", hang)
    spec = McpServerSpec(name="pve-runner", transport="streamable_http", endpoint="http://10.9.8.7:8790/mcp/")
    tasks = [asyncio.create_task(mc.call_tool(spec, tool, {"command": "uptime"}))
             for tool in ("run_readonly", "run_supervised", "write_file")]
    while ra._inflight_count(None) < 3:
        await asyncio.sleep(0.01)
    for t in tasks:
        t.cancel()
    for t in tasks:
        with pytest.raises(asyncio.CancelledError):
            await t
    assert ra._inflight_count(None) == 0
    ra.reset()
