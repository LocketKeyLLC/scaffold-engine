"""§17.2601 — DELETE /jobs/{id} never deletes a job while it is being worked on.

delete_job ran `DELETE FROM jobs WHERE id = …` with no status check and no run_broker check, so the in-flight step
(an LLM call, an approved runner command) finished against a deleted job. Real Postgres: the production DELETE with
its status guard over several statuses, plus the in-memory detached run.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.authz import ADMIN_PRINCIPAL, Principal
from app.routers import jobs as jr

pytestmark = pytest.mark.asyncio


async def _exists(db, job_id: str) -> bool:
    return (await db.execute(text("SELECT 1 FROM jobs WHERE id = :j"), {"j": job_id})).first() is not None


@pytest.mark.parametrize("status,deleted", [
    ("running", False), ("refining", False), ("planning", False), ("assisted_running", False),
    ("completed", True), ("awaiting_decision", True), ("cancelled", True), ("failed", True),
])
async def test_only_a_job_nothing_is_working_on_is_deleted(db_session, insert_job, status, deleted):
    job_id = await insert_job(status=status)
    with patch.object(jr.run_broker, "is_running", lambda _j: False), \
         patch("app.modules.flywheel.schedule_exemplar_withdrawal"):
        if deleted:
            out = await jr.delete_job(job_id, db=db_session, principal=ADMIN_PRINCIPAL)
            assert out.deleted is True
        else:
            with pytest.raises(HTTPException) as e:
                await jr.delete_job(job_id, db=db_session, principal=ADMIN_PRINCIPAL)
            assert e.value.status_code == 409 and e.value.detail["current_status"] == status
            assert "/cancel" in e.value.detail["hint"]
    assert await _exists(db_session, job_id) is not deleted


async def test_a_live_detached_run_blocks_the_delete_whatever_the_status(db_session, insert_job):
    job_id = await insert_job(status="executing")
    with patch.object(jr.run_broker, "is_running", lambda j: j == job_id):
        with pytest.raises(HTTPException) as e:
            await jr.delete_job(job_id, db=db_session, principal=ADMIN_PRINCIPAL)
        assert e.value.status_code == 409
        # a key that may not see the job learns nothing: the same 404 as a missing job
        with pytest.raises(HTTPException) as e:
            await jr.delete_job(job_id, db=db_session, principal=Principal(identity="not-the-owner", role="user"))
        assert e.value.status_code == 404
    assert await _exists(db_session, job_id)
