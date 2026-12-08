"""§17.2209 / §17.2211 — the planner's `outputs` survive the insert; the done-when flag states them; the temperature
is the setting. Production path: `generate_dag` on the real schema with the planner model mocked."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.config import settings
from app.modules.dag_generator import generate_dag

pytestmark = pytest.mark.asyncio


class _FakeResp:
    def __init__(self, text_value: str):
        self.text = text_value
        self.success = True
        self.error = None
        self.model = "test-model"
        self.total_duration_ms = 5


_DAG = {
    "strategy": "sequential",
    "tasks": [
        {"id": "T1", "name": "Decide the stack", "type": "decision", "depends_on": [], "tool": "LLM",
         "outputs": ["chosen libraries and why"], "notes": "Pick the OCR library."},
        {"id": "T2", "name": "Write the parser", "type": "action", "depends_on": ["T1"], "tool": "LLM",
         "outputs": ["parser module exporting extract_blocks(text)", "  "],
         "notes": "Write it. Done when `extract_blocks('x')` returns []."},
        {"id": "T3", "name": "Document usage", "type": "output", "depends_on": ["T2"], "tool": "LLM",
         "outputs": [], "notes": "Readme.", "is_deliverable": True},
    ],
}


async def _plan(db, insert_job, monkeypatch, *, done_when: bool, temperature: float = 0.3):
    monkeypatch.setattr(settings, "dag_outputs_done_when_enabled", done_when)
    monkeypatch.setattr(settings, "dag_generation_temperature", temperature)
    # §17.2279 — the coverage critic (on in the live .env the integration lane reads) makes a second model call;
    # this test's canned reply is the planner JSON, so the critic note would land in the job_events reason.
    monkeypatch.setattr(settings, "plan_coverage_critic_enabled", False)
    job_id = await insert_job(status="planning", refined_brief={"title": "T", "description": "d", "goals": ["g"]})
    gen = AsyncMock(return_value=_FakeResp(json.dumps(_DAG)))
    with patch("app.modules.dag_generator.model_router.generate", new=gen):
        res = await generate_dag(job_id, db)
    assert res["status"] == "executing", res
    rows = (await db.execute(text(
        "SELECT node_key, planned_outputs, prompt_template FROM dag_nodes WHERE job_id = :j ORDER BY node_key"),
        {"j": job_id})).mappings().all()
    planner_calls = [c for c in gen.await_args_list if c.kwargs.get("system", "").startswith(
        __import__("app.modules.dag_generator", fromlist=["DAG_SYSTEM"]).DAG_SYSTEM[:40])]
    return job_id, {r["node_key"]: dict(r) for r in rows}, planner_calls


async def test_outputs_are_kept_and_the_flag_off_changes_no_step(db_session, insert_job, monkeypatch):
    job_id, rows, calls = await _plan(db_session, insert_job, monkeypatch, done_when=False)
    assert rows["T1"]["planned_outputs"] == ["chosen libraries and why"]
    assert rows["T2"]["planned_outputs"] == ["parser module exporting extract_blocks(text)"]
    assert rows["T3"]["planned_outputs"] is None
    assert [rows[k]["prompt_template"] for k in ("T1", "T2", "T3")] == [
        "Pick the OCR library.", "Write it. Done when `extract_blocks('x')` returns [].", "Readme."]
    assert calls and all(c.kwargs["temperature"] == 0.3 for c in calls)
    ev = (await db_session.execute(text(
        "SELECT from_status, to_status, reason FROM job_events WHERE job_id = :j AND node_key IS NULL ORDER BY id"),
        {"j": job_id})).all()
    assert [tuple(e) for e in ev][-1] == ("planning", "executing", "dag_generated")


async def test_the_flag_states_the_outputs_as_done_when_only_where_the_notes_have_none(
        db_session, insert_job, monkeypatch):
    _, rows, calls = await _plan(db_session, insert_job, monkeypatch, done_when=True, temperature=0.0)
    assert rows["T1"]["prompt_template"] == "Pick the OCR library.\n\nDone when: chosen libraries and why."
    assert rows["T2"]["prompt_template"] == "Write it. Done when `extract_blocks('x')` returns []."   # its own bar
    assert rows["T3"]["prompt_template"] == "Readme."                                                # no outputs
    assert calls and all(c.kwargs["temperature"] == 0.0 for c in calls)
