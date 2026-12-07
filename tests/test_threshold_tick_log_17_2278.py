"""§17.2278 — the scheduler tick's ``threshold_eval_fired`` log counts alerts that were STORED, not emit attempts.

``summary["fired"]`` lists every emit attempt, including ones the cooldown held back. Counted raw, the log said
"fired count=1" every 5 minutes on 2026-12-07 while ``system_alerts`` got no new row. A held-back attempt now shows
as ``held=N`` on the clean heartbeat.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from app.observability import thresholds

_STORED = {"emitted": True, "suppressed": False, "id": "a1", "reason": None}
_HELD = {"emitted": False, "suppressed": True, "id": None, "reason": "cooldown"}


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


async def _tick_lines(fired: list) -> list[str]:
    @asynccontextmanager
    async def _session():
        yield object()

    summary = {"window_minutes": 60, "fired": fired, "unresolved_errors": 0, "total_cost_usd": 0.0}
    cap = _Capture()
    thresholds.logger.addHandler(cap)
    level = thresholds.logger.level
    thresholds.logger.setLevel(logging.INFO)
    try:
        with patch.object(thresholds.settings, "alert_eval_enabled", True), \
             patch.object(thresholds, "async_session", _session), \
             patch.object(thresholds, "refresh_gauges", AsyncMock(return_value=0)), \
             patch.object(thresholds, "evaluate_thresholds", AsyncMock(return_value=summary)):
            await thresholds.tick()
    finally:
        thresholds.logger.removeHandler(cap)
        thresholds.logger.setLevel(level)
    return [ln for ln in cap.lines if "threshold_" in ln]


@pytest.mark.asyncio
async def test_a_held_back_alert_is_not_logged_as_fired():
    lines = await _tick_lines([("evals.nightly_failed", _HELD)])
    assert not any("threshold_eval_fired" in ln for ln in lines), lines
    assert any('threshold_eval_clean' in ln and "held=1" in ln for ln in lines), lines


@pytest.mark.asyncio
async def test_fired_counts_only_the_stored_alerts_and_names_them():
    lines = await _tick_lines([("evals.nightly_failed", _HELD), ("disk.free_low:/", _STORED),
                               ("backup.stale", _HELD)])
    fired = [ln for ln in lines if "threshold_eval_fired" in ln]
    assert len(fired) == 1, lines
    assert "count=1 " in fired[0] and "held=2" in fired[0] and "kinds=disk.free_low:/" in fired[0], fired[0]


@pytest.mark.asyncio
async def test_nothing_attempted_is_a_clean_tick_with_nothing_held():
    lines = await _tick_lines([])
    assert any('threshold_eval_clean' in ln and "held=0" in ln for ln in lines), lines
