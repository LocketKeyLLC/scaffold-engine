"""§17.2374 — settle_interrupted never blocks forever on the caller's own uncommitted row lock (review 2026-12-12,
runs-7). resolve_run's `status='done'` UPDATE stays uncommitted in the caller's session while it awaits the
after-run probes; when that await dies, resolve_decision called settle_interrupted, whose OWN session UPDATEs the
same row -- and with no lock_timeout anywhere, waited on the caller forever. Against the real test database.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.authz import ADMIN_PRINCIPAL
from app.modules import decision_pause as dp
from app.modules import supervised_runs as sr


async def _job_with_a_running_node(db, jid: str) -> None:
    await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'settle lock', 'awaiting_decision')"),
                     {"id": jid})
    await db.execute(text("INSERT INTO dag_nodes (job_id, node_key, title, status, execution_order) "
                          "VALUES (:j, 'T1', 'x', 'running', 0)"), {"j": jid})


async def _cleanup(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM dag_nodes WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_settle_gives_up_on_a_lock_it_cannot_get_instead_of_hanging():
    from app.database import async_session
    jid = str(uuid.uuid4())
    try:
        async with async_session() as db:
            await _job_with_a_running_node(db, jid)
            await db.commit()
        async with async_session() as caller:
            await caller.execute(text("UPDATE dag_nodes SET status = 'done' WHERE job_id = :j AND node_key = 'T1' "
                                      "AND status = 'running'"), {"j": jid})     # uncommitted: holds the row
            t0 = time.monotonic()
            moved = await asyncio.wait_for(sr.settle_interrupted(jid, "T1", RuntimeError("probe died")), 30)
            assert moved is False and time.monotonic() - t0 < 20
            await caller.rollback()
    finally:
        await _cleanup(jid)


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_resolve_decision_releases_its_own_lock_and_the_node_is_settled():
    from app.database import async_session
    jid = str(uuid.uuid4())
    waiting = {"kind": "run", "node_key": "T1", "commands": ["pct exec 111 -- true"], "verify": []}

    async def dies_after_the_done_update(db, job_id, node_key, *a, **kw):
        await db.execute(text("UPDATE dag_nodes SET status = 'done' WHERE job_id = :j AND node_key = :k "
                              "AND status = 'running'"), {"j": job_id, "k": node_key})
        raise RuntimeError("after_run probe: connection reset")
    try:
        async with async_session() as db:
            await _job_with_a_running_node(db, jid)
            await db.execute(text("UPDATE jobs SET metadata = CAST(:m AS jsonb) WHERE id = :j"),
                             {"j": jid, "m": __import__("json").dumps({"awaiting_decision": waiting})})
            await db.commit()
        async with async_session() as db:
            with patch.object(sr, "resolve_run", new=dies_after_the_done_update), \
                 patch("app.modules.execution_agent.unmet_dependencies", new=AsyncMock(return_value=[])):
                with pytest.raises(RuntimeError):
                    await asyncio.wait_for(dp.resolve_decision(db, jid, "T1", choice="run", principal=ADMIN_PRINCIPAL), 30)
        async with async_session() as db:
            row = (await db.execute(text("SELECT status, last_verification_reason FROM dag_nodes "
                                         "WHERE job_id = :j AND node_key = 'T1'"), {"j": jid})).first()
        assert row[0] == "failed" and "connection reset" in row[1]
    finally:
        await _cleanup(jid)
