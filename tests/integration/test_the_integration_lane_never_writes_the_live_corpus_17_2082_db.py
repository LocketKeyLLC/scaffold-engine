"""§17.2082 — the integration lane never writes the live corpus (the lane's side, on the test database).

test_assist_flow.py's completions ingested "Exemplar — job <id8> (assist_completed)" rows into the LIVE `toon_v2`
on every run: assist finalize calls `flywheel.maybe_ingest_exemplar`, ingest is ON by default, and this lane runs
with the live `.env`. Here: the real finalize path from test_assist_flow's own fixture does not ingest; a production
write path is blocked while its read passes; and an engine this lane starts (a child interpreter with the lane's
environment, as the live tests' uvicorn engines are) is guarded too. The Milvus boundary is a fake throughout —
nothing here can write any real corpus, even on code without the fix.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules import assist_agent, flywheel
from app.modules import rag_pipeline as rp
from tests.integration.test_assist_flow import seeded_job  # noqa: F401 — the fixture, reused
from tests.test_the_integration_lane_never_writes_the_live_corpus_17_2082 import (
    WRITE_CALLS, recording_client,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_assist_finalize_in_this_lane_ingests_no_exemplar(seeded_job, monkeypatch):  # noqa: F811
    """Walk test_assist_flow's three-step job to completion: finalize compiles the deliverable and reaches the
    flywheel hook, which ingests nothing — exemplar ingest is off in this lane."""
    client = recording_client()
    monkeypatch.setattr(rp, "_get_client", lambda: client)
    ingest = AsyncMock(return_value={"new": 1})
    monkeypatch.setattr(rp, "ingest_entries", ingest)  # flywheel imports it at call time
    real_hook = flywheel.maybe_ingest_exemplar
    hook_results: list[bool] = []

    async def _hook(**kw):
        hook_results.append(await real_hook(**kw))
        return hook_results[-1]

    monkeypatch.setattr(flywheel, "maybe_ingest_exemplar", _hook)

    async with async_session() as db:
        sid = (await assist_agent.start_assist_session(job_id=seeded_job, replan_policy="disabled", db=db))["session_id"]
    for key in ("T1", "T2", "T3"):
        async with async_session() as db:
            assert (await assist_agent.get_next_step(session_id=sid, db=db))["node_key"] == key
        async with async_session() as db:
            await assist_agent.submit_step(session_id=sid, node_key=key, evidence=f"operator did {key}",
                                           evidence_kind="text", action="submit", db=db)
    async with async_session() as db:
        job = (await db.execute(text("SELECT status, compiled_output, deliverable_kind FROM jobs WHERE id = :id"),
                                {"id": seeded_job})).mappings().first()
    # the control: finalize ran, compiled the deliverable and called the flywheel hook
    assert job["status"] == "completed" and (job["compiled_output"] or "").strip()
    assert hook_results == [False], hook_results
    # the subject: nothing was ingested, nothing reached the (fake) corpus
    ingest.assert_not_called()
    assert not WRITE_CALLS & set(client._handler.calls)


@pytest.mark.asyncio
async def test_a_production_write_is_blocked_and_its_read_passes(monkeypatch):
    from tests._live_write_guard import LiveCorpusWriteBlocked, take_corpus_write_attempts

    job = "0d3e8f51-2c6a-4b7d-a9e0-6f1b2c3d4e5f"
    client = recording_client([{"entry_id": "exemplar-0d3e8f51", "domain": "eng",
                                "source_url": f"job:{job}", "created_at": 1}])
    monkeypatch.setattr(rp, "_get_client", lambda: client)
    take_corpus_write_attempts()
    assert [r["job_id"] for r in await flywheel.list_exemplars()] == [job]  # read: reaches the handler
    with pytest.raises(LiveCorpusWriteBlocked, match="§17.2082"):
        await flywheel.delete_exemplar_entries(["exemplar-0d3e8f51"])
    assert client._handler.calls == ["query"]
    assert [a["method"] for a in take_corpus_write_attempts()] == ["delete"]


def test_an_engine_this_lane_starts_cannot_write_the_corpus():
    """The live tests start engines with ``env={**os.environ, ...}``: whatever this lane put in os.environ is
    what they run with. Such a child has the write guard installed and ingest + the orphan sweep off."""
    out = subprocess.run(
        [sys.executable, "-c", textwrap.dedent("""
            from pymilvus import MilvusClient
            from app.config import settings
            print(getattr(MilvusClient.upsert, "__corpus_guard__", False),
                  getattr(MilvusClient.delete, "__corpus_guard__", False),
                  getattr(MilvusClient.query, "__corpus_guard__", False),
                  settings.exemplar_ingest_enabled, settings.exemplar_orphan_sweep_enabled)
        """)],
        cwd=str(ROOT), env={**os.environ}, capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.split() == ["True", "True", "False", "False", "False"]


def test_this_lane_has_exemplar_ingest_off(monkeypatch):
    from app.config import settings

    client = recording_client()
    monkeypatch.setattr(rp, "_get_client", lambda: client)
    ingest = AsyncMock(return_value={"new": 1})
    monkeypatch.setattr(rp, "ingest_entries", ingest)
    assert settings.exemplar_ingest_enabled is False
    assert settings.exemplar_orphan_sweep_enabled is False
    assert asyncio.run(flywheel.maybe_ingest_exemplar(
        job_id="7e2a9c41-5b3d-4e8f-8a1c-2d9e0f1a3b4c", compiled_output="x", deliverable_kind="report",
        grounding_score=0.99)) is False
    ingest.assert_not_called()
    assert client._handler.calls == []
