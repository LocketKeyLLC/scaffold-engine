"""§17.2574 — split_step is all or nothing: a child the editor refuses undoes the children already inserted, so
the step is not left half-split behind a stamp that blocks every later split. Real rows; only the model's proposal
and one refusal are faked."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from app.modules import node_editor
from app.modules import step_decomposition as sd

STEPS = [{"title": f"Part {i}", "description": f"Do part {i} of the work. Done when part {i} exists."}
         for i in (1, 2, 3)]


async def _plan(jid):
    from app.database import async_session
    async with async_session() as db:
        return [dict(r) for r in (await db.execute(text(
            "SELECT node_key, title, description, status, depends_on, tool FROM dag_nodes WHERE job_id = :j "
            "ORDER BY execution_order, node_key"), {"j": jid})).mappings().all()]


@pytest.mark.integration
async def test_a_refused_child_undoes_the_split_and_a_later_split_succeeds(monkeypatch):
    from app.database import async_session
    jid = str(uuid.uuid4())

    async def propose(node, brief, environment, upstream="", reason=""):
        return STEPS
    monkeypatch.setattr(sd, "propose_split", propose)
    real_insert = node_editor.insert_node
    refuse = {"on": True}

    async def insert(job_id, spec, *, db, edited_by):
        if refuse["on"] and spec["node_key"] == "ADD3":
            return {"error": "refused for the test", "http_status": 400}
        return await real_insert(job_id, spec, db=db, edited_by=edited_by)
    monkeypatch.setattr(node_editor, "insert_node", insert)
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
            await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, description, status, tool, execution_order) VALUES "
                "(:j, 'ADD1', 'Build the whole service', 'everything', 'pending', 'LLM', 0)"), {"j": jid})
            await db.commit()
        plan = await _plan(jid)
        out = await sd.split_step(jid, dict(plan[0]), plan, {"description": "b"}, None, reason="too big")
        assert out == []
        plan = await _plan(jid)
        assert [n["node_key"] for n in plan] == ["ADD1"], "no half-split left behind"
        assert sd.already_split(plan, "ADD1") == []
        refuse["on"] = False
        out = await sd.split_step(jid, dict(plan[0]), plan, {"description": "b"}, None, reason="too big")
        assert out and out[0].startswith("split ADD1 into 3 steps")
        assert len(sd.already_split(await _plan(jid), "ADD1")) == 3
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM dag_node_edits WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()
