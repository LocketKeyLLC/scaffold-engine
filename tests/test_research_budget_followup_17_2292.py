"""§17.2292 — a run that runs out of iterations below the follow-up threshold
measures once more and follows up what the analysis still names, one round.
§17.2293 — the last measured coverage and the delivered draft's citation score
are kept with the session.

Live 2026-12-08 (c4432f87, ZFS ARC, medium): it stopped 3/3 on a stored 65%
measured BEFORE the last iteration, with six gap queries never searched, and
its citation score was never stored."""
from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from app.modules import research_agent as ra
from app.modules import research_state as rs
from app.modules.research_state import ResearchState

_SID = "0b6c1f0e-2292-4d6a-9c1e-000000002292"


async def _run(gap_results, *, depth="medium", below=0.7, max_rounds=1):
    searched: list[list[str]] = []

    async def _search(queries, st):
        searched.append([q["query"] for q in queries])
        return [{"url": f"http://a/{len(searched)}", "title": "t", "content": "c", "facet": "f"}]

    async def _extract(*_a, **_k):
        return [{"title": "T", "content": "C", "source": "http://a", "facet": "f"}]

    st = ResearchState(topic="Tuning the ZFS ARC size on a Proxmox host", depth=depth)
    st.outline_facets = ["arc max", "arc min"]
    analyze = AsyncMock(side_effect=gap_results)
    with patch.object(ra.settings, "research_gap_followup_below", below), \
         patch.object(ra.settings, "research_gap_followup_max", max_rounds), \
         patch.object(ra, "_search_queries", side_effect=_search), \
         patch.object(ra, "_extract_entries", side_effect=_extract), \
         patch.object(ra, "_analyze_gaps", analyze), \
         patch.object(ra, "_update_session_iteration", AsyncMock()), \
         patch.object(ra, "_gap_followup_model_queries", AsyncMock(return_value=[])), \
         patch.object(ra, "ingest_entries", AsyncMock(return_value={
             "new": 1, "versioned": 0, "rejected": 0, "skipped_hash": 0})):
        frames = [e async for e in ra._execute_iteration_loop(
            state=st, session_id=_SID, initial_queries=[{"query": "q", "facet": "f"}],
            overrides=None, topic=st.topic, allow_pause=False)]
    return st, searched, analyze, frames


def _g(cov, *queries, failed=False):
    out = {"coverage_pct": cov, "gap_queries": [{"query": q, "facet": "f"} for q in queries],
           "gap_facets": [f"facet {q}" for q in queries]}
    if failed:
        out["reason"] = "gap_analysis_failed"
    return out


@pytest.mark.asyncio
async def test_out_of_budget_below_the_threshold_follows_up_what_is_still_named():
    st, searched, analyze, frames = await _run([
        _g(80, "a1"), _g(65, "a2"),            # after iterations 1, 2
        _g(62, "zfs arc min default"),          # §17.2292 — measured at the budget's end
        _g(75),                                 # after the follow-up: judged a gain
    ])
    assert st.iteration == 4 and len(searched) == 4
    assert searched[3] == ["zfs arc min default"]
    (rnd,) = st.telemetry["gap_followup"]["rounds"]
    assert rnd["source"] == "budget" and rnd["coverage_pct"] == 62 and rnd["coverage_after"] == 75
    assert any("event: gap_followup" in f and "budget ran out at 62% coverage" in f for f in frames)
    assert st.telemetry["coverage_pct"] == 75         # the last real figure, not the stale one
    assert st.telemetry["stop_reason"] == "max_iterations"


@pytest.mark.asyncio
async def test_a_budget_follow_up_that_gains_nothing_stops_on_no_gain():
    st, searched, _a, _f = await _run([_g(80, "a1"), _g(65, "a2"), _g(62, "b"), _g(60, "c")])
    assert len(searched) == 4
    assert st.telemetry["stop_reason"] == "gap_followup_no_gain"


@pytest.mark.asyncio
async def test_above_the_threshold_the_budget_stop_stands_on_a_fresh_measurement():
    st, searched, analyze, _f = await _run([_g(60, "a1"), _g(65, "a2"), _g(82, "c")])
    assert len(searched) == 3 and analyze.await_count == 3
    assert st.telemetry["coverage_pct"] == 82
    assert st.telemetry["stop_reason"] == "max_iterations"
    assert "gap_followup" not in st.telemetry


@pytest.mark.asyncio
async def test_off_it_never_measures_past_the_budget():
    st, searched, analyze, _f = await _run([_g(60, "a1"), _g(65, "a2")], below=0.0)
    assert len(searched) == 3 and analyze.await_count == 2
    assert st.telemetry["stop_reason"] == "max_iterations"


@pytest.mark.asyncio
async def test_a_failed_measurement_at_the_budget_is_no_reason_to_follow_up():
    st, searched, _a, _f = await _run([_g(60, "a1"), _g(65, "a2"), _g(0, failed=True)])
    assert len(searched) == 3
    assert st.telemetry["coverage_pct"] == 65          # the failed sentinel's 0 is not a measurement
    assert st.telemetry["stop_reason"] == "max_iterations"


@pytest.mark.asyncio
async def test_the_end_of_run_save_stores_the_last_measured_coverage():
    seen = {}

    class _DB:
        async def execute(self, _sql, params):
            seen.update(params)

        async def commit(self):
            pass

    @asynccontextmanager
    async def _session():
        yield _DB()

    st = ResearchState(topic="t", depth="medium")
    st.telemetry["coverage_pct"] = 75
    with patch.object(ra, "async_session", _session):
        await rs._update_session_iteration(_SID, st)
        assert seen["coverage"] == 75
        await rs._update_session_iteration(_SID, st, 40)      # an explicit figure still wins
        assert seen["coverage"] == 40


@pytest.mark.asyncio
async def test_the_delivered_citation_score_is_kept_in_the_telemetry():
    from app.providers.base import ModelResponse

    st = ResearchState(topic="zfs arc")
    st.all_entries = [{"title": "a", "content": "zfs_arc_max is in bytes.", "source": "https://a.test",
                       "confidence_score": 0.8}]
    cf = {"score": 0.8, "supported": 8, "total": 10, "cited": 10, "dangling": 0, "unverified": 0,
          "computed": 1, "unsupported_citations": [{"claim": "x", "source_id": 1}]}
    with patch.object(ra.settings, "citation_faithfulness_check_enabled", True), \
         patch.object(ra.settings, "research_citation_regen_below", 0.7), \
         patch.object(ra.model_router, "generate", AsyncMock(return_value=ModelResponse(
             model="m", success=True, provider="o", text="Draft [1]."))), \
         patch.object(ra, "_maybe_score_citation_faithfulness", AsyncMock(return_value=cf)), \
         patch.object(ra, "_maybe_cove_revise", AsyncMock(side_effect=lambda s, *_a: s)), \
         patch.object(ra, "_maybe_score_faithfulness", AsyncMock(return_value=None)), \
         patch.object(ra, "_generate_options", AsyncMock(return_value=None)):
        await ra._generate_summary(st)
    assert st.telemetry["citation"] == {"score": 0.8, "supported": 8, "total": 10, "cited": 10,
                                        "dangling": 0, "unverified": 0, "computed": 1}
    assert rs._build_snapshot(st)["telemetry"]["citation"]["score"] == 0.8
