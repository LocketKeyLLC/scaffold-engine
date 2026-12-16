"""§17.2842 — an async test must not leave tasks running on the SHARED session loop.

pyproject.toml runs the whole suite on one session-scoped event loop (module-level engines and pools bind to the
first loop). A task a test starts and never finishes keeps running into the NEXT tests, against their mocks —
§17.2190 had to switch the guide prefetch off because a background generation raced another test's mocks, and
nothing would have caught the next one. tests/conftest.py snapshots the loop's tasks around every coroutine test;
tasks created during it and still pending afterwards are cancelled and awaited, named, and FAIL the test.

§17.2950 — strict is the default (SCAFFOLD_STRICT_TASKS=0 turns it back into a warning for a local bisect). The
first strict run (2026-12-13, re-measured 2026-12-14: 98 tests in 34 files) was the engine's fire-and-forget
starters doing what they are for: the model router's telemetry writer (`_telemetry_writer` / `_write_telemetry`),
`_cleanup_stuck_running_job`, `_reconcile_bg`, `_derive_turn_memory_bg`, the run broker's `_writer`/`_pump`.
One chokepoint settles them all: conftest wraps every coroutine test body so that, when the body returns and
while its mocks are still in place, ``settle`` stops the per-loop telemetry writer (after writing what it holds)
and awaits — bounded — every task the body started. §17.3046 — it also retires the MCP client's pooled sessions
(as `mcp_client.aclose_sessions` does at the lifespan's shutdown): an idle one otherwise lives a minute. A
fire-and-forget task finishes inside its own test; only a task that is still running after ``SETTLE_S`` is a leak.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys


def strict(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return env.get("SCAFFOLD_STRICT_TASKS", "1").strip().lower() not in ("0", "false", "no", "off")


#: §17.2950 — how long a test's own background tasks get to finish after its body returns.
SETTLE_S = 5.0                   # headroom for a slow CI runner; costs time only on a test that leaks


def pending_tasks() -> set[asyncio.Task]:
    return {t for t in asyncio.all_tasks() if not t.done()}


def leaked_since(before: set[asyncio.Task]) -> list[asyncio.Task]:
    """Tasks pending now that were not pending in ``before`` (the current task excluded)."""
    me = asyncio.current_task()
    return [t for t in pending_tasks() if t not in before and t is not me]


def describe(task: asyncio.Task) -> str:
    coro = task.get_coro()
    name = getattr(coro, "__qualname__", None) or repr(coro)
    return f"{task.get_name()} ({name})"


async def reap(tasks: list[asyncio.Task], timeout: float = 2.0) -> None:
    """Cancel the leaked tasks and wait (bounded) for them to finish."""
    for t in tasks:
        t.cancel()
    if tasks:
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout)


async def settle(before: set[asyncio.Task], timeout: float = SETTLE_S) -> None:
    """§17.2950 — let the background work a test body started finish while its mocks are still in place: stop the
    model router's per-loop telemetry writer (it writes what it holds first), then wait (bounded, as a whole) for
    every task started since ``before``, including the ones those tasks start; a task that makes a model call
    restarts the writer, so it is stopped again after every wait. What is left is a leak."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        await _stop_telemetry_writer(max(deadline - loop.time(), 0.1))
        _retire_mcp_sessions()
        pending, left = leaked_since(before), deadline - loop.time()
        if not pending or left <= 0:
            return
        done, _ = await asyncio.wait(pending, timeout=left)
        if not done:
            await _stop_telemetry_writer(0.1)
            return


def _retire_mcp_sessions() -> None:
    """§17.3046 — the MCP client pool keeps a session (an owner task plus the transport's GET stream, post writer
    and dispatcher tasks) open for `_IDLE_CLOSE_S` after the last call. Retiring the pool makes each idle session's
    owner close it now; `settle`'s wait then sees those tasks finish like any other the test started (a session
    still in a call closes when the call ends). The engine's lifespan does the same at shutdown
    (`mcp_client.aclose_sessions`)."""
    client = sys.modules.get("app.modules.mcp_client")
    if client is not None and hasattr(client, "close_sessions"):
        with contextlib.suppress(Exception):
            client.close_sessions()


async def _stop_telemetry_writer(timeout: float) -> None:
    router = sys.modules.get("app.model_router")
    if router is not None and hasattr(router, "stop_telemetry_writer"):
        with contextlib.suppress(Exception):
            await router.stop_telemetry_writer(timeout=timeout)
