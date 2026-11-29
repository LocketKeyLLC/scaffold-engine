"""§17.2081 — against real Postgres: a job whose only steps are the operator's questions (`open_decision_job`)
compiles its recorded decision(s) as the deliverable, through strategy 0, with no `compile_strategy3_fallback`
WARNING and no model rewrite of the operator's words.

Live (2026-11-28, job 4bde9ae0, the paper lab's weekly strategy question): on completion `_compile_output` found no
node marked `is_deliverable` and no `is_output_node` leaf, fell through strategies 0/1/2 and logged the strategy-3
diagnostic that means "the dag_generator's leaf-set logic missed this DAG shape" -- for a job no DAG generator built.
Every question-only job (the paper lab schedule, the approval gate, engine-written code that asks) hit it.

Everything here is production code on the real schema: the job is opened by `open_decision_job`, the run is
`execute_all_nodes`, each answer goes through `resolve_decision` (what `/jobs/{id}/decide` calls) and the run is
restarted the way the route restarts it, until the job completes. The correct miss: an ordinary multi-step job with
unmarked leaves still logs the strategy-3 diagnostic.
"""
from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.config import settings
from app.database import async_session
from app.modules import decision_pause as dp
from app.modules import execution_agent as ea
from app.modules import execution_compile as ec
from app.modules import operator_ask

pytestmark = pytest.mark.asyncio

STRATEGY3 = "compile_strategy3_fallback"


async def _drain(gen):
    return [ln[7:] for chunk in [c async for c in gen] for ln in chunk.splitlines() if ln.startswith("event: ")]


async def _job(db_session, job_id):
    row = (await db_session.execute(text(
        "SELECT status, metadata, compiled_output, compiled_output_synthesized, deliverable_kind "
        "FROM jobs WHERE id = :j"), {"j": job_id})).mappings().first()
    await db_session.commit()
    md = row["metadata"] if isinstance(row["metadata"], dict) else json.loads(row["metadata"] or "{}")
    return {**dict(row), "metadata": md}


async def _answer_until_done(db_session, job_id, answers: dict[str, tuple[str, str]]) -> list[str]:
    """Run the job; at each parked question answer it as the operator would, and restart the run, until it ends."""
    asked: list[str] = []
    for _ in range(len(answers) + 2):
        events = await _drain(ea.execute_all_nodes(job_id))
        await ea.drain_cleanup_tasks()
        job = await _job(db_session, job_id)
        if job["status"] != dp.STATUS:
            assert events[-1] == "pipeline_complete", (events, job["status"])
            return asked
        key = job["metadata"]["awaiting_decision"]["node_key"]
        asked.append(key)
        choice, note = answers[key]
        async with async_session() as db:
            out = await dp.resolve_decision(db, job_id, key, choice=choice, note=note)
        assert out["outcome"] == "resolved", out
    raise AssertionError(f"job {job_id} never finished; asked {asked}")


def _msgs(caplog):
    return [(r.levelno, r.getMessage()) for r in caplog.records]


async def test_one_question_compiles_its_decision(db_session, tracked_jobs, monkeypatch, caplog):
    monkeypatch.setattr(settings, "decision_pause_enabled", True)
    async with async_session() as db:
        job_id = await operator_ask.open_decision_job(
            db, title="Weekly strategy re-evaluation 2031-03-03", start=False,
            decisions=[operator_ask.decision("weekly_strategy", "Keep the momentum strategy for next week?",
                                             "Sharpe 0.41 over 5 sessions; drawdown 1.2%",
                                             options=["Keep", "Switch to mean reversion"])])
    tracked_jobs.append(job_id)
    with caplog.at_level(logging.DEBUG):
        asked = await _answer_until_done(db_session, job_id, {"weekly_strategy": ("Keep", "one more week of data")})
    assert asked == ["weekly_strategy"]

    job = await _job(db_session, job_id)
    out = job["compiled_output"] or ""
    assert job["status"] == "completed", job
    node_out = (await db_session.execute(text(
        "SELECT output_text FROM dag_nodes WHERE job_id = :j AND node_key = 'weekly_strategy'"),
        {"j": job_id})).scalar()
    await db_session.commit()
    assert node_out.startswith("Decision (operator): Keep") and "Note: one more week of data" in node_out, node_out
    assert node_out in out, out                                          # the deliverable IS the recorded decision
    assert "Partial deliverable" not in out, out                         # not the strategy-3 concat preamble
    assert job["deliverable_kind"] == "executed", job["deliverable_kind"]  # nothing hands-on was left unexecuted
    assert job["compiled_output_synthesized"] is False
    msgs = _msgs(caplog)
    assert not [m for _lvl, m in msgs if STRATEGY3 in m], msgs


async def test_two_questions_compile_both_decisions_unrewritten(db_session, tracked_jobs, monkeypatch, caplog):
    """Two questions, the second asked after the first, with synthesis ON globally: both decisions are the
    deliverable, in order, verbatim -- the operator's words are never sent through a model rewrite."""
    monkeypatch.setattr(settings, "decision_pause_enabled", True)
    monkeypatch.setattr(settings, "compile_synthesis_enabled", True)
    async with async_session() as db:
        job_id = await operator_ask.open_decision_job(
            db, title="Paper orders 2031-03-04", start=False,
            decisions=[operator_ask.decision("order_1", "Approve: buy 3 XLK at market", "cap $40.00; risk passed"),
                       operator_ask.decision("order_2", "Approve: sell 2 XLE at market", depends_on=["order_1"])])
    tracked_jobs.append(job_id)
    synth = AsyncMock(return_value="REWRITTEN BY A MODEL")
    with patch.object(ec, "_synthesize_compiled_output", synth), \
         patch.object(ec, "_maybe_grounding_gate", AsyncMock(side_effect=lambda _j, t, *_a, **_k: t)), \
         caplog.at_level(logging.DEBUG):
        asked = await _answer_until_done(db_session, job_id, {"order_1": ("Approve", "go"),
                                                              "order_2": ("Reject", "energy is fine")})
    assert asked == ["order_1", "order_2"]

    job = await _job(db_session, job_id)
    out = job["compiled_output"] or ""
    assert job["status"] == "completed", job
    assert "Decision (operator): Approve" in out and "Decision (operator): Reject" in out, out
    assert out.index("Decision (operator): Approve") < out.index("Decision (operator): Reject"), out
    assert "REWRITTEN BY A MODEL" not in out and synth.await_count == 0, out
    assert job["compiled_output_synthesized"] is False
    assert job["deliverable_kind"] == "executed", job["deliverable_kind"]
    msgs = _msgs(caplog)
    assert not [m for _lvl, m in msgs if STRATEGY3 in m], msgs


async def test_an_ordinary_job_with_unmarked_leaves_still_logs_the_diagnostic(db_session, insert_job, caplog):
    """The correct miss: the diagnostic keeps its purpose for a planned job whose leaves nobody marked."""
    job_id = await insert_job(status="executing", refined_brief={"title": "notes", "description": "summarize notes"})
    await db_session.execute(text("""
        INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool,
                               prompt_template, output_text, completed_at)
        VALUES (:j, 'T1', 'Collect the notes', 'task', 'done', '{}', 0, 'LLM', 'collect', 'twelve notes', NOW()),
               (:j, 'T2', 'Summarize the notes', 'task', 'done', '{T1}', 1, 'LLM', 'summarize', 'a summary', NOW())
    """), {"j": job_id})
    await db_session.commit()
    with caplog.at_level(logging.DEBUG):
        out, synthesized = await ec._compile_output(job_id, db_session)
    await db_session.rollback()
    assert out and "twelve notes" in out and "a summary" in out and synthesized is False, out
    hits = [(lvl, m) for lvl, m in _msgs(caplog) if STRATEGY3 in m]
    assert hits and hits[0][0] == logging.WARNING and job_id in hits[0][1], _msgs(caplog)
