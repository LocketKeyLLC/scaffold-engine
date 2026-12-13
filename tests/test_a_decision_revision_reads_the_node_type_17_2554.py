"""§17.2554 — revise_decision reads node_type off the real _load_nodes row.

_load_nodes never selected node_type, so every node read as "not a decision node" (409) and the §17.1241
revise path never ran in production. The older tests patched _load_nodes with dicts that carried node_type
(a mocked judge). This one seeds real dag_nodes rows and drives revise_decision unpatched.
"""
from __future__ import annotations

import uuid

import pytest

from app.modules import node_editor

text = node_editor.text


@pytest.mark.integration
async def test_an_answered_decision_is_revised_through_the_real_row():
    from app.database import async_session
    jid = str(uuid.uuid4())
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
            await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, status, node_type, execution_order, output_text) "
                "VALUES (:j, 'D1', 'Pick', 'done', 'decision', 0, 'old answer'), "
                "       (:j, 'T2', 'Build', 'done', 'task', 1, 'built')"), {"j": jid})
            await db.execute(text("UPDATE dag_nodes SET depends_on = ARRAY['D1'] WHERE job_id = :j "
                                  "AND node_key = 'T2'"), {"j": jid})
            await db.commit()
        async with async_session() as db:
            out = await node_editor.revise_decision(jid, "D1", choice="the new answer", edited_by="test", db=db)
        assert "error" not in out, out
        async with async_session() as db:
            nt = await node_editor._load_nodes(db, jid)
            refused = await node_editor.revise_decision(jid, "T2", choice="x", edited_by="test", db=db)
        assert {n["node_key"]: n["node_type"] for n in nt} == {"D1": "decision", "T2": "task"}
        assert refused.get("http_status") == 409 and "not a decision node" in refused["error"]
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM dag_node_edits WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()
