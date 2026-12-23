"""§17.3490 — re-registering a scheduler job by id is an update, not a failed INSERT in the Postgres log.

Every boot re-adds the same ids with ``replace_existing=True``. APScheduler's own store INSERTs first and lets the
unique violation tell it to UPDATE, so each restart wrote one ``duplicate key value violates unique constraint
"apscheduler_jobs_pkey"`` ERROR per job into the Postgres log (5 per boot live). Run against the real test database:
the conflict has to be resolved by Postgres, not a stand-in.
"""
from __future__ import annotations

import uuid

import pytest
from apscheduler.jobstores.base import ConflictingIdError
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import event

from app.config import settings
from app.scheduler import _UpsertingJobStore


def _noop() -> None:  # the job body is never run here
    return None


@pytest.fixture
def store():
    table = f"apscheduler_jobs_t{uuid.uuid4().hex[:8]}"
    s = _UpsertingJobStore(url=settings.sync_database_url, tablename=table)
    errors: list[str] = []
    event.listen(s.engine, "handle_error", lambda ctx: errors.append(str(ctx.original_exception)[:120]))
    s.errors = errors
    yield s
    s.jobs_t.drop(s.engine, checkfirst=True)
    s.engine.dispose()


def test_re_adding_an_id_updates_it_with_no_database_error(store):
    sched = BackgroundScheduler(jobstores={"default": store}, timezone="UTC")
    sched.start(paused=True)
    try:
        sched.add_job(_noop, "cron", hour=3, id="paper_daily_batch", replace_existing=True)
        sched.add_job(_noop, "cron", hour=7, id="paper_daily_batch", replace_existing=True)
        job = sched.get_job("paper_daily_batch")
        assert str(job.trigger.fields[5]) == "7", "the second registration must replace the first"
        assert len(sched.get_jobs()) == 1
    finally:
        sched.shutdown(wait=False)
    assert store.errors == [], f"the database refused a statement: {store.errors}"


def test_a_conflict_without_replace_still_raises(store):
    sched = BackgroundScheduler(jobstores={"default": store}, timezone="UTC")
    sched.start(paused=True)
    try:
        sched.add_job(_noop, "cron", hour=3, id="schedule_10")
        with pytest.raises(ConflictingIdError):
            sched.add_job(_noop, "cron", hour=4, id="schedule_10")
    finally:
        sched.shutdown(wait=False)
    assert store.errors == []
