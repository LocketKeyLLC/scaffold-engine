"""§17.3800 — a defect the code reviewer finds in an earlier step's work is put to the operator: send it back?

Live (job 62bcf026, 2026-12-26 22:40 UTC): T7's reviewer passed the engine and listed, as T5's (§17.3790), "T5's Q8
givens record … carries no stated mass, so R4 cannot fire on Q8". It was written in the reason and nothing else
happened: T7 went `done` and the benchmark ran on T5's data as it was. The verdict below is the live one.

Real rows; only the session is the test database's.
"""
from __future__ import annotations

import json
import pathlib
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.config import settings
from app.modules import decision_pause as dp
from app.modules import upstream_defects as ud

LIVE = (pathlib.Path(__file__).parent / "fixtures" / "t7_pass_naming_a_t5_defect_2026_12_26.txt").read_text().strip()
Q8 = ("R4 reads stated_mass_g/initial_mass_g but T5's Q8 givens record (closed_system, nuclear_or_relativistic) "
      "carries no stated mass, so R4 cannot fire on Q8 unless the task-set data is amended as the review directs")
PLAN = [("T4", [], "done"), ("T5", ["T4"], "done"), ("T6", ["T5"], "done"), ("T7", ["T6"], "done"),
        ("T8", ["T6"], "done"), ("T1", [], "done"), ("T9", ["T7"], "pending")]


def test_the_live_one_line_verdict_and_the_new_lines_both_parse():
    assert ud.parse(LIVE) == [("T5", Q8)]
    two = "ok" + ud.render([("T5", "Q8 has no mass; so R4 cannot fire"), ("t9", "main() takes no arguments")])
    assert ud.parse(two) == [("T5", "Q8 has no mass; so R4 cannot fire"), ("T9", "main() takes no arguments")]
    assert ud.parse("ok | Noted, changes nothing on this job's data: x") == []


def test_the_frame_is_fixed_and_names_each_defect():
    f = ud.frame({"node_key": "T7", "title": "Implement core inference engine", "defects": {"T5": [Q8]}, "sig": "s"})
    assert f["question"] == "Send T5 back with the defects T7's reviewer found?"
    assert [o["label"] for o in f["options"]] == ["Send back", "Keep going"] and f["options"][0]["sends_back"]
    assert f["fixed"] and f["kind"] == "upstream" and Q8 in f["detail"]


async def _seed(jid: str, reason: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
        for i, (k, deps, st) in enumerate(PLAN):
            nid = (await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, status, tool, execution_order, depends_on, "
                "prompt_template, output_text) VALUES (:j, :k, :t, :s, 'CodeGen', :o, :d, :p, :out) RETURNING id"),
                {"j": jid, "k": k, "t": f"step {k}", "s": st, "o": i, "d": deps, "p": f"Do {k}.\n\nDone when: it is.",
                 "out": f"output of {k}" if st == "done" else None})).scalar()
            if k == "T7":
                await db.execute(text(
                    "INSERT INTO execution_logs (job_id, node_id, log_level, message, details) "
                    "VALUES (:j, :n, 'info', 'Node ''step T7'' -> done', CAST(:d AS JSONB))"),
                    {"j": jid, "n": nid, "d": json.dumps({"reason": reason})})
        await db.commit()


async def _drop(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM dag_node_edits WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


async def _nodes(jid: str) -> dict:
    from app.database import async_session
    async with async_session() as db:
        rows = (await db.execute(text("SELECT node_key, status, prompt_template FROM dag_nodes WHERE job_id = :j"),
                                 {"j": jid})).mappings().all()
        job = (await db.execute(text("SELECT status, metadata FROM jobs WHERE id = :j"), {"j": jid})).mappings().first()
    return {"job": dict(job), **{r["node_key"]: dict(r) for r in rows}}


async def _answer(jid: str, choice: str, note: str = "") -> dict:
    from app.database import async_session
    async with async_session() as db:
        return await dp.resolve_decision(db, jid, "T7", choice=choice, note=note)


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_send_back_reopens_t5_and_the_work_on_it_with_t5_s_defect_as_its_review():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid, LIVE)
        with patch.object(settings, "decision_pause_enabled", True), patch.object(dp._audit, "record", AsyncMock()):
            asked = await ud.pause_if_any(jid)
            assert asked and asked["node_key"] == "T7" and asked["kind"] == "upstream"
            assert asked["defects"] == {"T5": [Q8]}
            assert (await _nodes(jid))["job"]["status"] == "awaiting_decision"
            assert (await _answer(jid, "let the engine pick"))["outcome"] == "bad_choice"
            out = await _answer(jid, "Send back", note="Give every record the quantities its rule reads.")
        assert out["outcome"] == "sent_back" and out["reopened"] == ["T5", "T6", "T7", "T8"]
        n = await _nodes(jid)
        assert n["job"]["status"] == "executing"
        assert {k: n[k]["status"] for k in ("T1", "T4", "T5", "T6", "T7", "T8", "T9")} == {
            "T1": "done", "T4": "done", "T5": "pending", "T6": "pending", "T7": "pending", "T8": "pending",
            "T9": "pending"}
        t5 = n["T5"]["prompt_template"]
        assert "of the work T7 asked them to approve: T7's reviewer found in this step's work" in t5
        assert Q8 in t5 and "Give every record the quantities its rule reads." in t5
        assert dp.was_sent_back(t5)                       # §17.3600 gives T5 back its draft to revise
        assert "Operator review" not in n["T6"]["prompt_template"]       # only the step the defect is in
    finally:
        await _drop(jid)


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_keep_going_is_not_asked_again_and_a_defect_in_work_it_does_not_build_on_is_never_asked():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid, LIVE)
        with patch.object(settings, "decision_pause_enabled", True), patch.object(dp._audit, "record", AsyncMock()):
            assert await ud.pause_if_any(jid)
            assert (await _answer(jid, "keep going"))["outcome"] == "resolved"
            n = await _nodes(jid)
            assert n["T5"]["status"] == "done" and n["T7"]["status"] == "done"
            assert await ud.pause_if_any(jid) is None
    finally:
        await _drop(jid)
    jid = str(uuid.uuid4())
    try:
        await _seed(jid, "ok" + ud.render([("T1", "T1 is not under T7"), ("T9", "T9 comes after T7")]))
        with patch.object(settings, "decision_pause_enabled", True):
            assert await ud.pause_if_any(jid) is None
    finally:
        await _drop(jid)


def test_the_run_asks_before_any_other_pause_and_only_at_the_top_level():
    import inspect

    from app.modules import execution_agent as ea
    src = inspect.getsource(ea._pause_for_decision)
    i = src.index("await upstream_defects.pause_if_any(job_id) if _depth == 0 else None")
    assert i < src.index("decision_pause.pending_decision(db, job_id)")


async def test_a_failed_look_up_is_logged_and_never_sinks_the_run(caplog):
    with patch.object(settings, "decision_pause_enabled", True), \
         patch.object(ud, "open_question", AsyncMock(side_effect=RuntimeError("db down"))):
        assert await ud.pause_if_any(str(uuid.uuid4())) is None
    assert "upstream_defects_check_failed" in caplog.text
