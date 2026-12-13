"""§17.2568 — edit_node's optimistic lock holds under concurrency: two edits carrying the same expected_version, one
wins and the other is refused 409 (before: both passed the unlocked check and both wrote -- a lost update)."""
from __future__ import annotations

import asyncio
import uuid

import pytest

from app.modules import node_editor

text = node_editor.text


@pytest.mark.integration
async def test_concurrent_edits_with_the_same_version():
    from app.database import async_session
    jid = str(uuid.uuid4())
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
            await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, status, prompt_template, execution_order) "
                "VALUES (:j, 'T1', 'one', 'pending', 'orig', 0), (:j, 'T2', 'two', 'pending', 'other', 1)"),
                {"j": jid})
            await db.commit()
            v0 = (await db.execute(text("SELECT edit_version FROM dag_nodes WHERE job_id = :j AND node_key = 'T1'"),
                                   {"j": jid})).scalar()

        async def edit(body):
            async with async_session() as db:
                return await node_editor.edit_node(jid, "T1", {"prompt_template": body}, expected_version=v0,
                                                   edited_by="test", db=db)
        outs = await asyncio.gather(edit("first"), edit("second"))
        statuses = sorted((str(o.get("status") or o.get("http_status")) for o in outs))
        assert statuses == ["409", "ok"], outs
        async with async_session() as db:
            v1, txt = (await db.execute(text(
                "SELECT edit_version, prompt_template FROM dag_nodes WHERE job_id = :j AND node_key = 'T1'"),
                {"j": jid})).one()
        assert v1 == v0 + 1
        winner = "first" if outs[0].get("status") == "ok" else "second"
        assert txt == winner
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM dag_node_edits WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()
