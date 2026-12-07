"""§17.2256–2258 — the coverage critic inside `generate_dag`, on the real schema, the planner and the critic mocked.

A requirement no step covers gets the critic's step (persisted, wired by the well-formedness passes); a gap it could
not repair is kept on the job (`metadata.plan_coverage`) and named in the `dag_generated` status reason (a job_events
row); a critic that fails never blocks the plan; the flag off makes no call and leaves no record."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.config import settings
from app.modules.dag_generator import generate_dag

pytestmark = pytest.mark.asyncio


class _FakeResp:
    def __init__(self, text_value: str, *, success: bool = True, model: str = "test-model"):
        self.text = text_value
        self.success = success
        self.error = None if success else "down"
        self.model = model
        self.total_duration_ms = 5


_DAG = {
    "strategy": "sequential",
    "tasks": [
        {"id": "T1", "name": "Read the lab code", "type": "research", "depends_on": [], "tool": "LLM",
         "notes": "Read paper_*.py."},
        {"id": "T2", "name": "Write dashboard view builder", "type": "action", "depends_on": ["T1"], "tool": "LLM",
         "notes": "Positions, orders and fills."},
        {"id": "T3", "name": "Deliver the dashboard", "type": "output", "depends_on": ["T2"], "tool": "LLM",
         "notes": "Through the lab flow.", "is_deliverable": True},
    ],
}
_BRIEF = {"title": "Dash", "description": "d", "goals": ["Display open positions plus recent orders and fills",
                                                         "Display the full audit trail"]}
_VERDICT = {
    "requirements": [
        {"requirement": "Display open positions plus recent orders and fills", "covered_by": ["T2"]},
        {"requirement": "Display the full audit trail", "covered_by": []},
    ],
    "uncovered": [
        {"requirement": "Display the full audit trail", "why": "no step reads the audit trail",
         "step": {"name": "Add audit trail view", "type": "action", "tool": "LLM",
                  "notes": "Render every audit row. Done when the page lists them.", "depends_on": ["T2"]}},
    ],
}


async def _plan(db, insert_job, monkeypatch, *, enabled=True, critic=None, max_added=3, seed_meta=None):
    monkeypatch.setattr(settings, "plan_coverage_critic_enabled", enabled)
    monkeypatch.setattr(settings, "plan_coverage_critic_max_added", max_added)
    job_id = await insert_job(status="planning", refined_brief=_BRIEF)
    if seed_meta is not None:
        await db.execute(text("UPDATE jobs SET metadata = CAST(:m AS jsonb) WHERE id = CAST(:j AS uuid)"),
                         {"m": json.dumps(seed_meta), "j": job_id})
        await db.commit()
    gen = AsyncMock(return_value=_FakeResp(json.dumps(_DAG)))
    crit = critic or AsyncMock(return_value=(_VERDICT, _FakeResp("", model="critic-model")))
    with patch("app.modules.dag_generator.model_router.generate", new=gen), \
         patch("app.modules.plan_critic.model_router.generate_json", new=crit):
        res = await generate_dag(job_id, db)
    assert res["status"] == "executing", res
    rows = (await db.execute(text(
        "SELECT node_key, title, depends_on, prompt_template FROM dag_nodes WHERE job_id = :j ORDER BY node_key"),
        {"j": job_id})).mappings().all()
    meta = (await db.execute(text("SELECT metadata FROM jobs WHERE id = :j"), {"j": job_id})).scalar_one() or {}
    reason = (await db.execute(text(
        "SELECT reason FROM job_events WHERE job_id = :j AND node_key IS NULL AND to_status = 'executing' "
        "ORDER BY id DESC LIMIT 1"), {"j": job_id})).scalar_one()
    return res, {r["node_key"]: dict(r) for r in rows}, meta, reason, crit


async def test_an_uncovered_requirement_gets_the_critics_step(db_session, insert_job, monkeypatch):
    res, rows, meta, reason, crit = await _plan(db_session, insert_job, monkeypatch)
    assert crit.await_count == 1, "one critic call per plan"
    assert set(rows) == {"T1", "T2", "T3", "COV1"}
    assert rows["COV1"]["title"] == "Add audit trail view" and rows["COV1"]["depends_on"] == ["T2"]
    assert "Display the full audit trail" in rows["COV1"]["prompt_template"]
    # the well-formedness passes wired the added leaf into the plan's single sink
    assert "COV1" in (rows["T3"]["depends_on"] or []) or any(
        "COV1" in (r["depends_on"] or []) for k, r in rows.items() if k != "COV1")
    cov = meta["plan_coverage"]
    assert cov["ran"] is True and cov["model"] == "critic-model"
    assert [g["repaired_by"] for g in cov["added"]] == ["COV1"] and cov["open"] == []
    assert res["plan_coverage"] == cov
    assert any(w.startswith("plan_coverage_step_added: COV1") for w in res["warnings"])
    assert reason == "dag_generated"


async def test_a_gap_it_could_not_repair_is_kept_and_named(db_session, insert_job, monkeypatch):
    res, rows, meta, reason, _ = await _plan(db_session, insert_job, monkeypatch, max_added=0)
    assert set(rows) == {"T1", "T2", "T3"}
    assert [g["requirement"] for g in meta["plan_coverage"]["open"]] == ["Display the full audit trail"]
    assert reason.startswith("dag_generated; 1 requirement(s) no step covers: Display the full audit trail")
    assert any(w.startswith("plan_coverage_gap:") for w in res["warnings"])


async def test_a_failed_critic_never_blocks_the_plan(db_session, insert_job, monkeypatch):
    crit = AsyncMock(side_effect=RuntimeError("provider down"))
    res, rows, meta, reason, _ = await _plan(db_session, insert_job, monkeypatch, critic=crit)
    assert set(rows) == {"T1", "T2", "T3"}
    assert meta["plan_coverage"] == {"ran": False, "model": None, "error": "RuntimeError: provider down"}
    assert "coverage critic did not run" in reason
    assert any(w.startswith("plan_coverage_critic_did_not_run") for w in res["warnings"])


async def test_the_flag_off_makes_no_call_and_clears_an_earlier_record(db_session, insert_job, monkeypatch):
    crit = AsyncMock()
    res, rows, meta, reason, _ = await _plan(db_session, insert_job, monkeypatch, enabled=False, critic=crit,
                                             seed_meta={"plan_coverage": {"ran": True}, "keep": 1})
    assert crit.await_count == 0
    assert set(rows) == {"T1", "T2", "T3"}
    assert meta == {"keep": 1}, "a re-plan with the critic off must not show the earlier plan's record"
    assert reason == "dag_generated" and res["plan_coverage"] is None
