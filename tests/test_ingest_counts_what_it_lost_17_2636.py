"""§17.2636 — ingest counts the entries it lost, and a research run says so (rag-5).

`ingest_entries` dropped an entry with no embedding (`continue`) or whose Milvus write raised (a warning) without
counting either; with the embedder down a research run read `ingested == 0` with entries extracted as "All extracted
entries were duplicates." Now `embed_failed` / `upsert_failed` are counted, and the run stops with
`stop_reason='ingest_failed'`. The loop is fed the stats the REAL `ingest_entries` returned with the embedder down."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import research_agent as ra
from app.modules._rag_protocol import validate_ingest_stats

_SID = "0b6c1f0e-2636-4d6a-9c1e-000000002636"
_ENTRIES = [{"title": f"Widget fact {i}", "content": f"The widget daemon reads setting number {i} at start.",
             "source_url": "https://docs.widget-project.test/a", "domain_tags": ["testing"],
             "source_type": "tech_docs", "confidence_score": 0.8} for i in range(3)]


async def _ingest(*, embed, upsert_raises: bool):
    collection = MagicMock()
    collection.query.return_value = []
    collection.search.side_effect = lambda **_kw: [[]]
    if upsert_raises:
        collection.upsert.side_effect = RuntimeError("milvus unavailable")
    session = mock_session()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    with patch("app.modules.rag_pipeline._get_client", return_value=collection), \
         patch("app.modules.rag_pipeline._embed_contents_batch", new_callable=AsyncMock, side_effect=embed), \
         patch("app.modules.rag_pipeline.async_session", return_value=session):
        from app.modules.rag_pipeline import ingest_entries
        return await ingest_entries([dict(e) for e in _ENTRIES], domain="eng")


async def _embedder_down(texts):
    return [None for _ in texts]


async def _embedder_up(texts):
    return [[0.1] * 512 for _ in texts]


@pytest.mark.asyncio
async def test_lost_entries_are_counted():
    down = await _ingest(embed=_embedder_down, upsert_raises=False)
    assert (down["new"], down["embed_failed"], down["upsert_failed"]) == (0, 3, 0)
    assert validate_ingest_stats(down) == []
    write_fails = await _ingest(embed=_embedder_up, upsert_raises=True)
    assert (write_fails["new"], write_fails["embed_failed"], write_fails["upsert_failed"]) == (0, 0, 3)
    ok = await _ingest(embed=_embedder_up, upsert_raises=False)
    assert (ok["new"], ok["embed_failed"], ok["upsert_failed"]) == (3, 0, 0)


def _events(blobs):
    out = []
    for blob in blobs:
        etype, data = None, ""
        for line in blob.splitlines():
            if line.startswith("event:"):
                etype = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        if etype:
            out.append((etype, json.loads(data) if data else {}))
    return out


async def _run_loop(stats: dict):
    from app.modules.research_state import ResearchState
    st = ResearchState(topic="t", depth="deep")

    async def _extract(*_a, **_k):
        return [{"title": "T", "content": "C", "source": "http://a", "facet": "f"},
                {"title": "U", "content": "D", "source": "http://b", "facet": "f"}]
    with patch.object(ra.settings, "research_gap_followup_below", 0.0), \
         patch.object(ra, "_search_queries", AsyncMock(return_value=[
             {"url": "http://a", "title": "t", "content": "c", "facet": "f"}])), \
         patch.object(ra, "_extract_entries", side_effect=_extract), \
         patch.object(ra, "_analyze_gaps", AsyncMock(return_value={
             "coverage_pct": 40, "gap_queries": [{"query": "q2", "facet": "f"}]})), \
         patch.object(ra, "_update_session_iteration", AsyncMock()), \
         patch.object(ra, "_pause_session", AsyncMock()), \
         patch.object(ra, "ingest_entries", AsyncMock(return_value=stats)):
        events = _events([e async for e in ra._execute_iteration_loop(
            state=st, session_id=_SID, initial_queries=[{"query": "q", "facet": "f"}],
            overrides=None, topic="t", allow_pause=True)])
    return st, events


@pytest.mark.asyncio
async def test_a_run_with_the_embedder_down_says_ingest_failed_not_duplicates():
    down = await _ingest(embed=_embedder_down, upsert_raises=False)
    st, events = await _run_loop(down)
    assert st.telemetry["stop_reason"] == "ingest_failed"
    conv = [d for k, d in events if k == "convergence"]
    assert conv[-1]["reason"] == "ingest_failed" and "could not be stored" in conv[-1]["message"]
    ic = [d for k, d in events if k == "ingestion_complete"]
    assert ic[-1]["entries_failed"] == 3
    assert st.total_ingest_failed == 3
    payload = ra._build_research_complete_payload(st, "s", mode="topic", duration_ms=5)
    assert payload["ingest_failed"] == 3
    # duplicates with nothing lost still read as duplicates
    dup = {"new": 0, "versioned": 0, "rejected": 2, "skipped_hash": 0, "skipped_empty": 0,
           "embed_failed": 0, "upsert_failed": 0}
    st2, _ = await _run_loop(dup)
    assert st2.telemetry["stop_reason"] == "all_duplicates"
