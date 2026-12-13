"""§17.2446 — a prompt edit holds its node from the status check to the write.

Before: `update_prompt` checked the status, computed MAX(revision)+1, then ran an UPDATE with no status guard: the
executor could claim the node in between (its running prompt changed under it), and two concurrent edits computed the
same revision and hit the UNIQUE constraint -- an unhandled IntegrityError, a 500. The router passed no edited_by.
"""
import asyncio
import inspect
import uuid

import pytest
from sqlalchemy import text

from app.modules import prompt_inspector as pi


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_concurrent_edits_each_get_a_revision_and_a_running_node_is_refused():
    from app.database import async_session
    jid = str(uuid.uuid4())
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'prompt edit', 'running')"),
                             {"id": jid})
            await db.execute(text("INSERT INTO dag_nodes (job_id, node_key, title, status, execution_order, "
                                  "optimized_prompt) VALUES (:j, 'T1', 'x', 'pending', 0, 'V0'), "
                                  "(:j, 'T2', 'y', 'running', 1, 'R0')"), {"j": jid})
            await db.commit()

        async def edit(v):
            async with async_session() as db:
                return await pi.update_prompt(uuid.UUID(jid), "T1", v, db, edited_by="alice")
        results = await asyncio.gather(*(edit(f"V{i}") for i in range(1, 5)))
        assert all(r.get("updated") for r in results), results
        async with async_session() as db:
            revs = (await db.execute(text("SELECT revision_number, edited_by FROM prompt_revisions "
                                          "WHERE job_id = :j AND node_key = 'T1' ORDER BY 1"), {"j": jid})).all()
            assert [r[0] for r in revs] == [1, 2, 3, 4] and {r[1] for r in revs} == {"alice"}
            refused = await pi.update_prompt(uuid.UUID(jid), "T2", "NEW", db)
            assert "error" in refused and "running" in refused["error"]
            assert (await db.execute(text("SELECT optimized_prompt FROM dag_nodes WHERE job_id = :j AND "
                                          "node_key = 'T2'"), {"j": jid})).scalar() == "R0"
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM prompt_revisions WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM dag_nodes WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()


def test_the_write_carries_the_guard_and_the_router_says_who_and_409():
    src = inspect.getsource(pi.update_prompt)
    assert "FOR UPDATE" in src and "AND status IN ('pending', 'failed')" in src and "RETURNING 1" in src
    from app.routers import prompts
    rsrc = inspect.getsource(prompts.prompts_update)
    assert "edited_by=principal.identity" in rsrc and "409 if result.get(\"conflict\")" in rsrc
