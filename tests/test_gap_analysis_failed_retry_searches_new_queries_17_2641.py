"""§17.2641 — after a failed gap analysis the retry searches NEW queries (rag-10).

§17.613 "reused this iteration's queries" on the gap_analysis_failed sentinel, but every one was already in
state.search_history, which `_search_queries` skips: the next pass found nothing and the run ended `no_results`.
Now the retry searches the uncovered facets' queries; with none left the run stops as `gap_analysis_failed`.
Driven through the real `_search_queries` with SearXNG stubbed at `searxng_search`."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from app.modules import research_agent as ra
from app.modules import research_extractors as rx

_SID = "0b6c1f0e-2641-4d6a-9c1e-000000002641"
_FAILED = {"coverage_pct": 0, "gap_queries": [], "reason": "gap_analysis_failed"}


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


async def _run(outline, covered, gap_results):
    from app.modules.research_state import ResearchState
    st = ResearchState(topic="Widget daemon tuning", depth="deep")
    st.outline_facets = list(outline)
    st.covered_facets = set(covered)
    asked: list[str] = []

    async def searx(query, **_kw):
        asked.append(query)
        n = len(asked)
        hits = [{"url": f"https://docs.widget-project.test/p{n}", "title": f"P{n}", "content": "widget text"}]
        return rx.SearxResult(hits, hits, None, False)

    async def extract(results, *_a, **_k):
        return [{"title": r["title"], "content": "fact", "source": r["url"], "facet": "f"} for r in results]
    with patch.object(ra.settings, "research_gap_followup_below", 0.0), \
         patch.object(ra.settings, "research_searxng_delay", 0), \
         patch.object(rx, "searxng_search", AsyncMock(side_effect=searx)), \
         patch.object(ra, "_searxng_cache_get", AsyncMock(return_value=None)), \
         patch.object(ra, "_searxng_cache_set", AsyncMock()), \
         patch.object(ra, "_extract_entries", side_effect=extract), \
         patch.object(ra, "_analyze_gaps", AsyncMock(side_effect=gap_results)), \
         patch.object(ra, "_update_session_iteration", AsyncMock()), \
         patch.object(ra, "_pause_session", AsyncMock()), \
         patch.object(ra, "ingest_entries", AsyncMock(return_value={
             "new": 1, "versioned": 0, "rejected": 0, "skipped_hash": 0, "skipped_empty": 0,
             "embed_failed": 0, "upsert_failed": 0})):
        events = _events([e async for e in ra._execute_iteration_loop(
            state=st, session_id=_SID, initial_queries=[{"query": "widget daemon tuning", "facet": "f"}],
            overrides=None, topic="Widget daemon tuning", allow_pause=True)])
    return st, asked, events


@pytest.mark.asyncio
async def test_the_retry_searches_the_uncovered_facets_not_the_same_queries():
    st, asked, _ = await _run(["memory limits", "log rotation"], {"memory limits"},
                              [_FAILED, {"coverage_pct": 95, "gap_queries": []}])
    assert len(asked) == 2 and asked[0].lower() != asked[1].lower()
    assert "rotation" in asked[1].lower()
    assert st.telemetry["stop_reason"] == "coverage_threshold"


@pytest.mark.asyncio
async def test_with_every_facet_searched_the_run_stops_as_gap_analysis_failed():
    st, asked, events = await _run(["memory limits"], {"memory limits"}, [_FAILED])
    assert len(asked) == 1
    assert st.telemetry["stop_reason"] == "gap_analysis_failed"
    assert [d["reason"] for k, d in events if k == "convergence"] == ["gap_analysis_failed"]
