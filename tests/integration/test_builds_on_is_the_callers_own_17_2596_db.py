"""§17.2596 — `builds_on` on POST /ideate/start names only jobs the caller may see.

The new job's prompts and GET /jobs/{new}/code carry the done output of every job it builds on
(engine_source.code_rows), so a role=user key naming another owner's finished job read that owner's code back.
And the 422 said `job <id> is running` for a foreign id. Real Postgres (the worktree's test DB): the production
query with the owner predicate, four jobs, one answer for everything the caller may not build on.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.authz import ADMIN_PRINCIPAL, Principal
from app.routers.workflow import BUILDS_ON_REFUSED, _finished_jobs_or_422

pytestmark = pytest.mark.asyncio

ALICE = Principal(identity="alice-1212", role="user", key_id=9001)


async def _own(db, job_id: str, owner: str) -> None:
    await db.execute(text("UPDATE jobs SET owner = :o WHERE id = :j"), {"o": owner, "j": job_id})
    await db.commit()


async def test_a_user_builds_only_on_its_own_finished_jobs(db_session, insert_job):
    mine_done = await insert_job(status="completed")
    mine_running = await insert_job(status="running")
    bobs_done = await insert_job(status="completed")
    bobs_running = await insert_job(status="running")
    for jid, owner in ((mine_done, ALICE.identity), (mine_running, ALICE.identity),
                       (bobs_done, "bob-1212"), (bobs_running, "bob-1212")):
        await _own(db_session, jid, owner)

    assert await _finished_jobs_or_422(db_session, [mine_done], ALICE) == [mine_done]
    answers = {}
    for jid in (bobs_done, bobs_running, mine_running, str(uuid.uuid4())):
        with pytest.raises(HTTPException) as e:
            await _finished_jobs_or_422(db_session, [mine_done, jid], ALICE)
        assert e.value.status_code == 422
        answers[jid] = e.value.detail.replace(jid, "<id>")
    # a foreign job (finished or not), a running one and a missing one all read the same: nothing leaks
    assert set(answers.values()) == {BUILDS_ON_REFUSED.format(jid="<id>")}
    assert not any("running" in a or "completed" in a.replace("not completed", "") for a in answers.values())


async def test_an_admin_still_builds_on_any_finished_job(db_session, insert_job):
    bobs_done = await insert_job(status="completed")
    await _own(db_session, bobs_done, "bob-1212")
    assert await _finished_jobs_or_422(db_session, [bobs_done], ADMIN_PRINCIPAL) == [bobs_done]
