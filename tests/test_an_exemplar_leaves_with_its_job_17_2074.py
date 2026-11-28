"""§17.2074 — an exemplar leaves with its job.

The learning flywheel ingests a completed job's deliverable into ``toon_v2`` as
``source_type="exemplar"``, ``source_url="job:<id>"``. Nothing ever took one out: ``DELETE /jobs/{id}`` cascaded in
Postgres and left the Milvus row; a withdrawn deliverable (``retract_deliverable``) kept its exemplar; a reopened job
that re-completed could hold two. Ordinary retrieval filters only on ``domain``, so every such row stayed a source.

Production functions throughout; the one stub is the Milvus client boundary (``rag_pipeline._get_client``), a fake
that evaluates the filters the code sends -- so a filter naming the wrong job, or none, removes the wrong rows here.
"""
from __future__ import annotations

import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

import app.modules.rag_pipeline as rp
from app.authz import Principal
from app.config import settings
from app.modules import flywheel
from tests.conftest import make_mock_db

pytestmark = pytest.mark.asyncio

JOB_A = "11111111-2222-4333-8444-555555555555"
JOB_B = "66666666-7777-4888-8999-aaaaaaaaaaaa"
JOB_GONE = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
JOB_FAILED = "12121212-3434-4565-8787-909090909090"


def _row(eid: str, job: str, *, created_at: int = 1_000, domain: str = "eng") -> dict:
    return {"entry_id": eid, "source_type": "exemplar", "source_url": f"job:{job}", "domain": domain,
            "created_at": created_at}


class FakeMilvus:
    """A MilvusClient stand-in holding rows in memory and EVALUATING the filters it is sent (the conjunctions the
    flywheel builds: ``field == "s"``, ``created_at <= n``, ``entry_id in [...]``). Unknown clauses fail loudly."""

    _CLAUSE = re.compile(r'^(\w+) == "((?:[^"\\]|\\.)*)"$|^(\w+) <= (\d+)$|^entry_id in \[(.*)\]$')

    def __init__(self, rows: list[dict], *, fail: Exception | None = None):
        self.rows = [dict(r) for r in rows]
        self.fail = fail
        self.queries: list[dict] = []
        self.deletes: list[str] = []
        self.flushes = 0

    def _match(self, row: dict, expr: str) -> bool:
        for clause in expr.split(" and "):
            m = self._CLAUSE.match(clause.strip())
            assert m, f"fake cannot evaluate clause {clause!r}"
            if m.group(1):
                if str(row.get(m.group(1))) != m.group(2).replace('\\"', '"').replace("\\\\", "\\"):
                    return False
            elif m.group(3):
                if not int(row.get(m.group(3)) or 0) <= int(m.group(4)):
                    return False
            else:
                ids = re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(5))
                if row.get("entry_id") not in ids:
                    return False
        return True

    def query(self, *, collection_name, filter, output_fields, limit=16384, **kw):
        if self.fail:
            raise self.fail
        assert collection_name == "toon_v2"
        self.queries.append({"filter": filter, **kw})
        return [{f: r.get(f) for f in output_fields} for r in self.rows if self._match(r, filter)][:limit]

    def delete(self, *, collection_name, filter):
        assert collection_name == "toon_v2"
        self.deletes.append(filter)
        self.rows = [r for r in self.rows if not self._match(r, filter)]

    def flush(self, *, collection_name):
        self.flushes += 1


@pytest.fixture
def corpus(monkeypatch):
    """Two jobs' exemplars plus a research row that shares nothing with them."""
    fake = FakeMilvus([
        _row("exemplar-job-11111111-a", JOB_A), _row("exemplar-job-11111111-b", JOB_A),
        _row("exemplar-job-66666666", JOB_B),
        {"entry_id": "scaffold-nfs-mounts", "source_type": "research", "source_url": "https://docs.invalid/nfs",
         "domain": "eng", "created_at": 1_000},
    ])
    monkeypatch.setattr(rp, "_get_client", lambda: fake)
    monkeypatch.setattr(settings, "cache_rag_results", False)
    return fake


def _ids(fake: FakeMilvus) -> list[str]:
    return sorted(r["entry_id"] for r in fake.rows)


ADMIN = Principal(identity="admin", role="admin")
USER = Principal(identity="someone-else", role="user")


# ---- DELETE /jobs/{id} ----

async def test_deleting_a_job_withdraws_its_exemplar_and_only_its(corpus):
    from app.routers.jobs import delete_job
    db = make_mock_db([{"id": JOB_A}])
    db.execute.return_value.fetchone.return_value = (JOB_A,)
    out = await delete_job(JOB_A, db=db, principal=ADMIN)
    assert out.deleted is True
    db.commit.assert_awaited_once()
    await flywheel.drain_exemplar_withdrawals()
    assert _ids(corpus) == ["exemplar-job-66666666", "scaffold-nfs-mounts"]
    assert corpus.deletes and all(JOB_A not in d for d in corpus.deletes)  # deleted by entry id
    assert any(f'source_url == "job:{JOB_A}"' in q["filter"] and 'source_type == "exemplar"' in q["filter"]
               for q in corpus.queries)
    assert corpus.flushes == 1


async def test_a_delete_that_deleted_no_row_withdraws_nothing(corpus):
    """The owner predicate: a non-owner deletes zero rows and gets a 404 -- the owner's exemplar stays."""
    from app.routers.jobs import delete_job
    db = make_mock_db([])
    db.execute.return_value.fetchone.return_value = None
    with pytest.raises(HTTPException) as ei:
        await delete_job(JOB_A, db=db, principal=USER)
    assert ei.value.status_code == 404
    await flywheel.drain_exemplar_withdrawals()
    assert corpus.queries == [] and corpus.deletes == []
    assert len(corpus.rows) == 4


async def test_milvus_down_never_fails_a_delete(monkeypatch, caplog):
    from app.routers.jobs import delete_job
    fake = FakeMilvus([_row("exemplar-job-11111111-a", JOB_A)], fail=ConnectionError("milvus unreachable"))
    monkeypatch.setattr(rp, "_get_client", lambda: fake)
    db = make_mock_db([{"id": JOB_A}])
    db.execute.return_value.fetchone.return_value = (JOB_A,)
    with caplog.at_level(logging.WARNING, logger="scaffold.flywheel"):
        out = await delete_job(JOB_A, db=db, principal=ADMIN)
        await flywheel.drain_exemplar_withdrawals()
    assert out.deleted is True
    warn = [r for r in caplog.records if r.levelno == logging.WARNING and "exemplar_withdraw_failed" in r.getMessage()]
    assert warn and JOB_A in warn[0].getMessage() and "job_deleted" in warn[0].getMessage()


async def test_no_collection_is_logged_not_raised(monkeypatch, caplog):
    monkeypatch.setattr(rp, "_get_client", lambda: None)
    with caplog.at_level(logging.WARNING, logger="scaffold.flywheel"):
        assert await flywheel.withdraw_exemplar(JOB_A, reason="t") is None
    assert any(JOB_A in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


# ---- retract_deliverable ----

def _retract_session(monkeypatch, *, matched: bool) -> AsyncSession:
    """A real AsyncSession (its commit fires the real session events) whose SQL is answered in memory."""
    import app.modules.artifacts as artifacts
    db = AsyncSession()
    res = MagicMock()
    res.fetchone.return_value = (JOB_A,) if matched else None
    monkeypatch.setattr(db, "execute", AsyncMock(return_value=res))
    monkeypatch.setattr(artifacts, "drop_job_artifacts", AsyncMock(return_value=0))
    return db


async def test_a_retract_that_matched_withdraws_after_the_commit(corpus, monkeypatch):
    from app.modules.execution_compile import retract_deliverable
    db = _retract_session(monkeypatch, matched=True)
    assert await retract_deliverable(db, JOB_A) is True
    await flywheel.drain_exemplar_withdrawals()
    assert corpus.queries == [], "no Milvus I/O inside the caller's transaction"
    await db.commit()
    await flywheel.drain_exemplar_withdrawals()
    assert _ids(corpus) == ["exemplar-job-66666666", "scaffold-nfs-mounts"]
    # A later commit on the same session does not withdraw again.
    n = len(corpus.queries)
    await db.commit()
    await flywheel.drain_exemplar_withdrawals()
    assert len(corpus.queries) == n


async def test_a_retract_that_did_not_match_withdraws_nothing(corpus, monkeypatch):
    from app.modules.execution_compile import retract_deliverable
    db = _retract_session(monkeypatch, matched=False)
    assert await retract_deliverable(db, JOB_A) is False
    await db.commit()
    await flywheel.drain_exemplar_withdrawals()
    assert corpus.queries == [] and len(corpus.rows) == 4


async def test_a_refused_status_move_withdraws_nothing(corpus, monkeypatch):
    """A retry/reopen whose guard refuses (`transition` returns None) retracts nothing -- the exemplar stays."""
    import app.modules.job_state as job_state
    from app.modules.execution_compile import retract_deliverable
    db = _retract_session(monkeypatch, matched=True)
    monkeypatch.setattr(job_state, "transition", AsyncMock(return_value=None))
    assert await retract_deliverable(db, JOB_A, to="executing", expected_from=("failed", "blocked")) is False
    await db.commit()
    await flywheel.drain_exemplar_withdrawals()
    assert corpus.queries == [] and len(corpus.rows) == 4


async def test_milvus_down_never_fails_a_retry(monkeypatch, caplog):
    from app.modules.execution_compile import retract_deliverable
    fake = FakeMilvus([_row("exemplar-job-11111111-a", JOB_A)], fail=TimeoutError("deadline exceeded"))
    monkeypatch.setattr(rp, "_get_client", lambda: fake)
    db = _retract_session(monkeypatch, matched=True)
    with caplog.at_level(logging.WARNING, logger="scaffold.flywheel"):
        assert await retract_deliverable(db, JOB_A, reason="retry") is True
        await db.commit()
        await flywheel.drain_exemplar_withdrawals()
    assert any("exemplar_withdraw_failed" in r.getMessage() and JOB_A in r.getMessage() for r in caplog.records)


async def test_a_late_withdraw_spares_an_exemplar_written_after_it_was_asked(corpus, monkeypatch):
    """The background withdraw carries `created_before`: a re-completion's fresh exemplar is not its to take."""
    import time as _time
    corpus.rows.append(_row("exemplar-job-11111111-fresh", JOB_A, created_at=int(_time.time()) + 3600))
    task = flywheel.schedule_exemplar_withdrawal(JOB_A, reason="t")
    assert task is not None
    await flywheel.drain_exemplar_withdrawals()
    assert "exemplar-job-11111111-fresh" in _ids(corpus)
    assert not {"exemplar-job-11111111-a", "exemplar-job-11111111-b"} & set(_ids(corpus))


# ---- re-ingest: one job, one exemplar ----

async def test_re_ingest_withdraws_the_jobs_previous_exemplar_first(corpus, monkeypatch):
    monkeypatch.setattr(settings, "exemplar_ingest_enabled", True)
    monkeypatch.setattr(settings, "exemplar_min_grounding", 0.85)
    seen: dict = {}

    async def _ingest(entries, domain="eng", **kw):
        seen["rows_at_ingest"] = _ids(corpus)
        seen["kw"] = kw
        corpus.rows.append(_row("exemplar-job-11111111-new", JOB_A))
        return {"new": 1}

    monkeypatch.setattr(rp, "ingest_entries", _ingest)
    assert await flywheel.maybe_ingest_exemplar(
        job_id=JOB_A, compiled_output="the changed deliverable", deliverable_kind="report",
        grounding_score=0.9) is True
    assert seen["rows_at_ingest"] == ["exemplar-job-66666666", "scaffold-nfs-mounts"]
    assert seen["kw"].get("strong_dedup") is True
    assert [r["entry_id"] for r in corpus.rows if r["source_url"] == f"job:{JOB_A}"] == ["exemplar-job-11111111-new"]


async def test_a_refused_ingest_withdraws_nothing(corpus, monkeypatch):
    """Below the grounding bar nothing is ingested -- and nothing of the job's is taken out either."""
    monkeypatch.setattr(settings, "exemplar_ingest_enabled", True)
    monkeypatch.setattr(settings, "exemplar_min_grounding", 0.85)
    monkeypatch.setattr(rp, "ingest_entries", AsyncMock())
    assert await flywheel.maybe_ingest_exemplar(
        job_id=JOB_A, compiled_output="x", deliverable_kind="report", grounding_score=0.3) is False
    assert corpus.queries == [] and len(corpus.rows) == 4


async def test_strong_dedup_reaches_the_semantic_search(monkeypatch):
    """`ingest_entries(strong_dedup=True)` reads at Strong consistency in the semantic pass (the one a just-deleted
    row could otherwise ghost into); the default path does not."""
    calls: list[dict] = []
    client = MagicMock()
    client.query.return_value = []
    client.search.side_effect = lambda **kw: calls.append(kw) or [[]]
    monkeypatch.setattr(rp, "_get_client", lambda: client)
    monkeypatch.setattr(rp, "_embed_contents_batch", AsyncMock(side_effect=lambda texts: [[0.1] * 512 for _ in texts]))
    monkeypatch.setattr(settings, "cache_rag_results", False)
    entry = {"title": "t", "canonical_text": "body text", "source_type": "exemplar", "source_url": f"job:{JOB_A}"}
    await rp.ingest_entries([entry], domain="eng", strong_dedup=True)
    await rp.ingest_entries([dict(entry, canonical_text="other body")], domain="eng")
    assert calls[0].get("consistency_level") == "Strong"
    assert "consistency_level" not in calls[1]


# ---- the orphan finder ----

async def test_the_orphan_finder_lists_only_rows_whose_job_is_gone(monkeypatch):
    fake = FakeMilvus([
        _row("exemplar-a", JOB_A), _row("exemplar-gone-1", JOB_GONE), _row("exemplar-gone-2", JOB_GONE),
        _row("exemplar-failed", JOB_FAILED),
        {"entry_id": "exemplar-nojob", "source_type": "exemplar", "source_url": "job:not-a-uuid", "domain": "eng"},
        {"entry_id": "scaffold-nfs-mounts", "source_type": "research", "source_url": "https://docs.invalid/nfs"},
    ])
    monkeypatch.setattr(rp, "_get_client", lambda: fake)
    db = make_mock_db([{"id": JOB_A, "status": "completed"}, {"id": JOB_FAILED, "status": "failed"}])
    orphans = await flywheel.find_orphan_exemplars(db)
    assert sorted((o["entry_id"], o["reason"]) for o in orphans) == [
        ("exemplar-gone-1", "job_missing"), ("exemplar-gone-2", "job_missing"), ("exemplar-nojob", "no_job_id")]
    params = db.execute.call_args.args[1]
    assert sorted(params["ids"]) == sorted([JOB_A, JOB_GONE, JOB_FAILED])
    wider = await flywheel.find_orphan_exemplars(db, include_not_completed=True)
    assert ("exemplar-failed", "job_failed") in {(o["entry_id"], o["reason"]) for o in wider}
    assert "exemplar-a" not in {o["entry_id"] for o in wider}
    assert fake.deletes == []


async def test_the_orphan_tool_deletes_nothing_without_apply(monkeypatch):
    import importlib.util
    import pathlib

    spec = importlib.util.spec_from_file_location(
        "withdraw_orphan_exemplars", pathlib.Path(__file__).parents[1] / "scripts" / "withdraw_orphan_exemplars.py")
    assert spec and spec.loader
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)

    fake = FakeMilvus([_row("exemplar-a", JOB_A), _row("exemplar-gone", JOB_GONE)])
    monkeypatch.setattr(rp, "_get_client", lambda: fake)
    monkeypatch.setattr(settings, "cache_rag_results", False)
    db = make_mock_db([{"id": JOB_A, "status": "completed"}])

    class _Session:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            return False

    import app.database as database
    monkeypatch.setattr(database, "async_session", lambda: _Session())
    lines: list[str] = []
    assert await tool.run(apply=False, include_not_completed=False, out=lines.append) == 1
    assert fake.deletes == [] and len(fake.rows) == 2
    assert any(JOB_GONE in ln for ln in lines) and not any(f"job={JOB_A}" in ln for ln in lines)
    assert await tool.run(apply=True, include_not_completed=False, out=lines.append) == 0
    assert _ids(fake) == ["exemplar-a"]
    assert await tool.run(apply=False, include_not_completed=False, out=lines.append) == 0


async def test_an_unreachable_corpus_is_an_error_not_zero_orphans(monkeypatch):
    monkeypatch.setattr(rp, "_get_client", lambda: None)
    with pytest.raises(RuntimeError):
        await flywheel.find_orphan_exemplars(SimpleNamespace())
