"""§17.2091 — APScheduler's per-run INFO lines are not logged; its warnings and errors are.

"Running job …" and "… executed successfully" were 384 + 386 lines in 24 h on the laptop engine. The unified logging
setup raises the ``apscheduler`` logger to WARNING. These tests run a real AsyncIOScheduler (the engine's scheduler
class) under the engine's logging setup and read what reached the root handlers.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

from app import main  # noqa: F401 — imported at collection: its setup_logging resets the root handlers (caplog's too)
from app.logging_config import QUIET_LIBRARY_LEVELS, quiet_chatty_libraries


def test_the_engine_logging_setup_raises_apscheduler_to_warning() -> None:
    assert QUIET_LIBRARY_LEVELS["apscheduler"] == logging.WARNING   # §17.2096 added the httpcore loggers beside it
    assert logging.getLogger("apscheduler").level == logging.WARNING
    # the loggers APScheduler writes to inherit it
    for name in ("apscheduler.executors.default", "apscheduler.scheduler"):
        assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING


@pytest.mark.asyncio
async def test_a_run_is_silent_and_a_failing_run_still_logs_its_error(caplog) -> None:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    quiet_chatty_libraries()
    caplog.set_level(logging.INFO)  # the root at INFO, as the engine runs
    ran: list[str] = []

    async def tick() -> None:
        ran.append("tick")

    async def broken() -> None:
        raise RuntimeError("plant-2091 job failure")

    scheduler = AsyncIOScheduler()
    scheduler.add_job(tick, id="tick-2091")
    scheduler.add_job(broken, id="broken-2091")
    scheduler.start()
    try:
        for _ in range(100):
            if ran and any(r.levelno >= logging.ERROR for r in caplog.records):
                break
            await asyncio.sleep(0.05)
    finally:
        scheduler.shutdown(wait=False)

    assert ran == ["tick"]
    from_aps = [r for r in caplog.records if r.name.startswith("apscheduler")]
    messages = [r.getMessage() for r in from_aps]
    assert not any("Running job" in m or "executed successfully" in m for m in messages), messages
    errors = [r for r in from_aps if r.levelno >= logging.ERROR]
    assert errors and ".broken (trigger" in errors[0].getMessage(), messages
    assert errors[0].exc_info and str(errors[0].exc_info[1]) == "plant-2091 job failure"


def test_a_warning_from_apscheduler_still_comes_through(caplog) -> None:
    quiet_chatty_libraries()
    caplog.set_level(logging.INFO)
    executor_log = logging.getLogger("apscheduler.executors.default")
    executor_log.info('Running job "tick (trigger: interval[0:05:00], next run at: 2026-11-30 11:05:00 UTC)"')
    executor_log.warning('Run time of job "tick" was missed by 0:00:42')
    messages = [r.getMessage() for r in caplog.records if r.name.startswith("apscheduler")]
    assert messages == ['Run time of job "tick" was missed by 0:00:42']
