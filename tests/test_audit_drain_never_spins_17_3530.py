"""§17.3530 — ``audit.drain()`` returns when the only pending writes have already finished.

A ``record_soon`` task leaves ``_pending`` through a done-callback that is only SCHEDULED when it finishes. Awaiting a
``gather`` of finished tasks never yields to the loop, so a drain entered before that callback ran spun forever on
``while _pending`` — CI 2026-12-23, a 900 s timeout holding a finished ``write_row`` task (``result=True``). Run in a
child process: the spin holds the event loop, so no in-loop timeout could ever end it.
"""
from __future__ import annotations

import subprocess
import sys

_CHILD = r"""
import asyncio
from app.modules import audit

async def main():
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    audit._pending.add(fut)
    fut.add_done_callback(audit._pending.discard)
    fut.set_result(True)          # finished; its discard is scheduled, not yet run
    assert fut in audit._pending
    await audit.drain()
    print("DRAINED", len(audit._pending))

asyncio.run(main())
"""


def test_drain_returns_when_every_pending_write_already_finished():
    try:
        out = subprocess.run([sys.executable, "-c", _CHILD], capture_output=True, text=True, timeout=60, cwd="/code")
    except subprocess.TimeoutExpired:
        raise AssertionError("audit.drain() spun on a finished task and never returned") from None
    assert "DRAINED 0" in out.stdout, (out.stdout[-500:], out.stderr[-1500:])
