"""§17.2555 — the serial claim's heartbeat is committed.

The serial path touched jobs.updated_at AFTER `_get_next_node` committed the claim, and on the LLM path nothing in
Phase 1 committed again: the session closed, the UPDATE rolled back, and §17.1119's heartbeat was dead. A long
serial run went reap-eligible while a hands-on step was being drafted. The heartbeat now rides the claim's own
transaction; this test reads updated_at from a fresh session after the claim session closes.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text


@pytest.mark.integration
async def test_a_serial_claim_advances_updated_at_after_the_session_closes():
    from app.database import async_session
    from app.modules import execution_agent as ea
    jid = str(uuid.uuid4())
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status, updated_at) "
                                  "VALUES (:id, 'x', 'running', NOW() - INTERVAL '2 hours')"), {"id": jid})
            await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, status, execution_order) "
                "VALUES (:j, 'T1', 'one', 'pending', 0), (:j, 'T2', 'two', 'pending', 1)"), {"j": jid})
            await db.commit()
        async with async_session() as db:
            node = await ea._get_next_node(db, jid)
            # the LLM path reads only, then the session exits (rolls back anything uncommitted)
        assert node is not None and node["node_key"] == "T1"
        async with async_session() as db:
            age = (await db.execute(text(
                "SELECT EXTRACT(EPOCH FROM (NOW() - updated_at)) FROM jobs WHERE id = :id"), {"id": jid})).scalar()
        assert age < 60, f"heartbeat rolled back: updated_at is {age:.0f}s old"
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()
