"""§17.2842 — an async test must not leave tasks running on the SHARED session loop.

pyproject.toml runs the whole suite on one session-scoped event loop (module-level engines and pools bind to the
first loop). A task a test starts and never finishes keeps running into the NEXT tests, against their mocks —
§17.2190 had to switch the guide prefetch off because a background generation raced another test's mocks, and
nothing would have caught the next one. tests/conftest.py snapshots the loop's tasks around every coroutine test;
tasks created during it and still pending afterwards are cancelled and awaited, and named in a warning; under
SCAFFOLD_STRICT_TASKS=1 they fail the test.

Not a CI failure yet: the first full run (2026-12-13) named 98 tests in 34 files, mostly the model router's
telemetry writer (`llm-telemetry-writer` / `_write_telemetry`), `_cleanup_stuck_running_job`, `_reconcile_bg`,
`_derive_turn_memory_bg` and the run broker's `_writer`/`_pump`. Each is now cancelled at its test's end instead
of running into the next test; making it a failure needs those starters stubbed or awaited first (follow-up).
"""
from __future__ import annotations

import asyncio
import contextlib
import os


def strict(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return env.get("SCAFFOLD_STRICT_TASKS", "").strip().lower() in ("1", "true", "yes", "on")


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
