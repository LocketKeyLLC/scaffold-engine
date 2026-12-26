"""§17.3620 — a step standing on an approval reads the work that was approved, not just the approval's one line.

Live (job 62bcf026, 2026-12-25): T7 "Implement core inference engine" and T8 "Implement baseline method" depended only
on T6 "Operator approves design doc", whose output is its record "Decision (operator): Approve as written — start
implementation". The approved design (T2–T5, ~58,000 characters) never reached them: T7 wrote a 0.5 threshold, no rule
base, MAX_DECISIONS 64, 120 s, 4096 MB and 40 questions where the design said cut-offs 0/0.05/0.10/0.25, R1–R11, 4,
5 s, 512 MB and 20. The plan graph is the live one.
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

PLAN = json.loads((pathlib.Path(__file__).parent / "fixtures" / "approval_gate_plan_2026_12_25.json").read_text())
JOB = "62bcf026-0bc2-4ade-817f-f0765c48930a"


def _db(plan=PLAN):
    res = MagicMock()
    res.mappings.return_value.all.return_value = plan
    db = MagicMock()
    db.execute = AsyncMock(return_value=res)
    return db


@pytest.mark.asyncio
async def test_the_code_steps_read_the_approved_design():
    keys, budget = await dp.context_through_decisions(_db(), JOB, ["T6"])        # T7's and T8's depends_on
    assert keys == ["T2", "T3", "T4", "T5", "T6"]                                # T1 is T2's, not T6's: not added
    assert budget == settings.max_report_upstream_chars                          # ~58,000 chars must not be cut to 24k


@pytest.mark.asyncio
async def test_a_step_on_a_decision_with_its_own_dependencies_reads_them_once_in_order():
    keys, _ = await dp.context_through_decisions(_db(), JOB, ["T7", "T8", "T5"])  # T9's depends_on: no decision
    assert keys == ["T7", "T8", "T5"]
    keys, _ = await dp.context_through_decisions(_db(), JOB, ["T5", "T6"])
    assert keys == ["T5", "T2", "T3", "T4", "T6"]                                 # T5 not repeated


@pytest.mark.asyncio
async def test_a_decision_on_a_decision_is_opened_all_the_way():
    plan = [{"node_key": "A", "node_type": "task", "depends_on": []},
            {"node_key": "G1", "node_type": "decision", "depends_on": ["A"]},
            {"node_key": "G2", "node_type": "decision", "depends_on": ["G1"]}]
    keys, budget = await dp.context_through_decisions(_db(plan), JOB, ["G2"])
    assert keys == ["A", "G1", "G2"] and budget == settings.max_report_upstream_chars


@pytest.mark.asyncio
async def test_no_decision_upstream_leaves_the_keys_and_the_default_budget():
    keys, budget = await dp.context_through_decisions(_db(), JOB, ["T2"])        # T2 stands on T1, which has no deps
    assert keys == ["T2"] and budget is None
    keys, budget = await dp.context_through_decisions(_db(), JOB, ["T2"], report=True)
    assert budget == settings.max_report_upstream_chars                          # a report keeps its own budget


@pytest.mark.asyncio
async def test_no_keys_costs_no_query():
    db = _db()
    assert await dp.context_through_decisions(db, JOB, []) == ([], None)
    db.execute.assert_not_awaited()


def test_the_executor_reads_through_decisions_before_fetching_upstream():
    src = inspect.getsource(ea.execute_next_node)
    i = src.index("_context_keys, _up_budget = await _through(db, job_id, _context_keys, report=_reports)")
    assert i < src.index("_upstream_labels = await _fetch_upstream_labels(db, job_id, _context_keys)")
    assert i < src.index("await _fetch_upstream_outputs(db, job_id, _context_keys)")
    assert "budget=_up_budget," in src
