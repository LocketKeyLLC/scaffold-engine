"""§17.3880 — a step that checks or assembles the whole job reads every finished step at its own, larger budget.

Live (job 62bcf026 T15 "Validate deliverables coherence", 2026-12-27): it read 141,000 chars of finished steps at the
report budget of 100,000; the harness lost 24,547 chars from its middle -- `run()`'s consistency check with them -- and
the check, and the final package quoting it, asked the operator to confirm a call that is at harness.py:730.
"""
from __future__ import annotations

import inspect
import json
import pathlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.modules import decision_pause as dp
from app.modules import execution_agent as ea
from app.sandbox.job_files import sibling_files

FIX = pathlib.Path(__file__).parent / "fixtures"
PLAN = json.loads((FIX / "whole_job_plan_2026_12_27.json").read_text())
JOB = "62bcf026-0bc2-4ade-817f-f0765c48930a"
CODE = {k: (FIX / f"final_{k.lower()}_2026_12_27.txt").read_text() for k in ("T7", "T8", "T9", "T10", "T11")}
DOCS = {k: (FIX / f"doc_{k.lower()}_2026_12_27.txt").read_text() for k in ("T2", "T3", "T4", "T13", "T14")}


def _db():
    res = MagicMock()
    res.mappings.return_value.all.return_value = PLAN
    db = MagicMock()
    db.execute = AsyncMock(return_value=res)
    return db


@pytest.mark.asyncio
async def test_the_coherence_check_and_the_deliverable_read_at_the_whole_job_budget():
    settled = [r["node_key"] for r in PLAN if r["status"] == "done"]
    for step in ("T15", "T16"):                                   # the checkpoint and the deliverable
        _keys, budget = await dp.context_through_decisions(_db(), JOB, settled, report=True, step=step)
        assert budget == settings.max_whole_job_upstream_chars == 200_000, step


@pytest.mark.asyncio
async def test_any_other_report_or_step_keeps_its_budget():
    _k, budget = await dp.context_through_decisions(_db(), JOB, ["T11", "T13"], report=True, step="T14")
    assert budget == settings.max_report_upstream_chars                                  # a report, not a check
    _k, budget = await dp.context_through_decisions(_db(), JOB, ["T15"], report=False, step="T16")
    assert budget is None                                          # not reading as a report: the default


def test_at_that_budget_the_live_harness_reaches_the_check_whole():
    ups = {**{k: (v, None) for k, v in DOCS.items()}, **{k: (v, None) for k, v in CODE.items()}}
    assert 100_000 < sum(len(v) for v in {**DOCS, **CODE}.values()) < 200_000
    harness = sibling_files([{"node_key": "T9", "output_text": CODE["T9"]}], "T15", "")[0]["harness.py"]
    call = "bad_ids = check_consistency(questions)" if "bad_ids = check_consistency" in harness \
        else "check_consistency(questions)"
    whole = ea._format_upstream_block(ups, "T15", budget=settings.max_whole_job_upstream_chars)
    assert "[...truncated" not in whole and harness.strip() in whole and call in whole
    cut = ea._format_upstream_block(ups, "T15", budget=settings.max_report_upstream_chars, code_interfaces=False)
    assert "[...truncated" in cut and harness.strip() not in cut                       # what T15 was given


def test_the_executor_names_the_step():
    src = inspect.getsource(ea.execute_next_node)
    assert "await _through(db, job_id, _context_keys, report=_reports, step=node_key)" in src
