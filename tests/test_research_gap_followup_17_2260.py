"""§17.2260–§17.2263 — research gap follow-up (Tier C, 2026-12-06).

When gap analysis names no further query while coverage is still below
``research_gap_followup_below``, the reported uncovered facets become the next
iteration's queries (at most ``research_gap_followup_max`` rounds; a follow-up
iteration that adds no coverage stops the run). Off by default (0.0).
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from app.modules import research_agent as ra
from app.modules.research_state import ResearchState, _build_snapshot, _rehydrate_state

_SID = "0b6c1f0e-2260-4d6a-9c1e-000000002260"

# The live 5f3aeb19 run (medium, stopped 2/3 on 65%), shortened.
_TOPIC = (
    "How to increase the number of working indexers in Prowlarr (feeding Sonarr "
    "and Radarr) for more TV and movie downloads, as of 2026."
)
_OUTLINE = ["working public indexers", "Cloudflare solver status", "semi-private trackers",
            "Usenet alternative", "DHT indexers", "overview setup"]
_COVERED = ["Cloudflare solver status (partial: FlareSolverr/Byparr configuration mechanics)",
            "Usenet alternative (partial: setup architecture, NZBHydra2, SABnzbd)",
            "overview setup", "download client and app integration basics"]


def _sse_events(blobs: list[str]) -> list[tuple[str, dict]]:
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


# ── pure helpers ─────────────────────────────────────────────────────────────


def test_facets_prefer_the_analyzers_gap_facets():
    gaps = {"gap_facets": ["semi-private trackers", " ", "DHT indexers"]}
    assert ra._gap_followup_facets(gaps, _OUTLINE, _COVERED) == [
        "semi-private trackers", "DHT indexers"]


def test_facets_fall_back_to_uncovered_outline_matching_without_parentheticals():
    """No gap_facets named: the outline facets that no covered facet matches,
    where "Usenet alternative (partial: …)" counts as covering "Usenet
    alternative"."""
    assert ra._gap_followup_facets({}, _OUTLINE, _COVERED) == [
        "working public indexers", "semi-private trackers", "DHT indexers"]


def test_queries_anchor_each_facet_on_the_topics_names_and_skip_searched_ones():
    with patch.object(ra.settings, "research_recency_query_boost", True):
        # already searched, with the recency cue as the search step adds it (the current year: a literal "2026" here
        # failed every run from 2027-01-01)
        hist = {ra._apply_recency_cue("Prowlarr Sonarr DHT indexers").lower()}
        qs = ra._gap_followup_queries(
            _TOPIC, ["semi-private trackers", "DHT indexers", "Semi-private trackers",
                     "Usenet indexer paid tier pricing (NinjaCentral, NZBGeek, DrunkenSlug)"],
            hist)
    assert [q["query"] for q in qs] == [
        "Prowlarr Sonarr semi-private trackers",
        "Prowlarr Sonarr Usenet indexer paid tier pricing NinjaCentral NZBGeek",
    ]
    assert all(q["search_category"] == "general" and q["facet"] for q in qs)


def test_queries_bound_a_whole_topic_facet():
    """ce31a443's decomposition fell back to facet == the whole topic; the
    query stays a bounded keyword string, never the paragraph."""
    long_topic = ("Where to sign up for indexers that add TV and movie releases to a "
                  "Prowlarr + Sonarr + Radarr home media server in 2026, as a list")
    (q,) = ra._gap_followup_queries(long_topic, [long_topic], set())
    assert len(q["query"].split()) <= ra._FOLLOWUP_FACET_WORDS + ra._FOLLOWUP_ANCHOR_WORDS


# ── the loop ─────────────────────────────────────────────────────────────────


async def _run_loop(state, gap_results, *, below=0.7, max_rounds=1, model_queries=None):
    searched: list[list[str]] = []

    async def _search(queries, st):
        searched.append([q["query"] for q in queries])
        return [{"url": f"http://a/{len(searched)}", "title": "t", "content": "c", "facet": "f"}]

    async def _extract(*_a, **_k):
        return [{"title": "T", "content": "C", "source": "http://a", "facet": "f"}]

    model = AsyncMock(return_value=model_queries or [])
    with patch.object(ra.settings, "research_gap_followup_below", below), \
         patch.object(ra.settings, "research_gap_followup_max", max_rounds), \
         patch.object(ra, "_search_queries", side_effect=_search), \
         patch.object(ra, "_extract_entries", side_effect=_extract), \
         patch.object(ra, "_analyze_gaps", AsyncMock(side_effect=gap_results)), \
         patch.object(ra, "_update_session_iteration", AsyncMock()), \
         patch.object(ra, "_gap_followup_model_queries", model), \
         patch.object(ra, "ingest_entries", AsyncMock(return_value={
             "new": 1, "versioned": 0, "rejected": 0, "skipped_hash": 0})):
        events = _sse_events([e async for e in ra._execute_iteration_loop(
            state=state, session_id=_SID, initial_queries=[{"query": "q", "facet": "f"}],
            overrides=None, topic=state.topic, allow_pause=False)])
    return events, searched, model


def _state(depth="deep"):
    st = ResearchState(topic=_TOPIC, depth=depth)
    st.outline_facets = list(_OUTLINE)
    return st


@pytest.mark.asyncio
async def test_low_coverage_no_query_follows_up_the_gap_facets():
    """Iteration 1 names no query at 55% with two gap facets → iteration 2
    searches them; it raises coverage to 65% (still below 70%) but again names none → the one
    allowed round is spent: stop_reason gap_followup_exhausted."""
    st = _state()
    gaps = [
        {"coverage_pct": 55, "gap_queries": [], "gap_facets": ["semi-private trackers", "DHT indexers"]},
        {"coverage_pct": 65, "gap_queries": [], "gap_facets": ["DHT indexers"]},
    ]
    events, searched, model = await _run_loop(st, gaps)
    assert st.iteration == 2
    assert searched[1] == ["Prowlarr Sonarr semi-private trackers", "Prowlarr Sonarr DHT indexers"]
    (fu,) = [d for k, d in events if k == "gap_followup"]
    assert fu["round"] == 1 and fu["coverage_pct"] == 55 and fu["source"] == "facets"
    assert fu["queries"] == searched[1] and "55% coverage" in fu["message"]
    conv = [d for k, d in events if k == "convergence"]
    assert conv[-1]["reason"] == "gap_followup_exhausted"
    tel = st.telemetry
    assert tel["stop_reason"] == "gap_followup_exhausted"
    (rnd,) = tel["gap_followup"]["rounds"]
    assert rnd["after_iteration"] == 1 and rnd["coverage_after"] == 65
    assert tel["iterations"][0]["gap_followup"] == {"source": "facets", "queries": 2}
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_follow_up_that_adds_no_coverage_stops_the_run():
    st = _state()
    gaps = [
        {"coverage_pct": 55, "gap_queries": [], "gap_facets": ["DHT indexers"]},
        # the follow-up iteration adds nothing, even though it now names queries
        {"coverage_pct": 55, "gap_queries": [{"query": "x y", "facet": "f"}], "gap_facets": ["z"]},
    ]
    events, searched, _ = await _run_loop(st, gaps, max_rounds=3)
    assert st.iteration == 2 and len(searched) == 2
    assert st.telemetry["stop_reason"] == "gap_followup_no_gain"
    conv = [d for k, d in events if k == "convergence"]
    assert conv[-1] == {"reason": "gap_followup_no_gain", "coverage_pct": 55,
                        "coverage_before": 55, "gap_facets": ["z"]}


@pytest.mark.asyncio
async def test_off_by_default_and_above_threshold_keep_the_plain_stop():
    for below, cov in ((0.0, 55), (0.7, 70)):
        st = _state()
        events, searched, _ = await _run_loop(
            st, [{"coverage_pct": cov, "gap_queries": [], "gap_facets": ["DHT indexers"]}],
            below=below)
        assert st.iteration == 1 and len(searched) == 1, (below, cov)
        assert st.telemetry["stop_reason"] == "no_gap_queries"
        assert "gap_followup" not in st.telemetry
        assert st.telemetry["stop_gap_facets"] == ["DHT indexers"]
        assert not [k for k, _ in events if k == "gap_followup"]
    assert ra.settings.__class__.model_fields["research_gap_followup_below"].default == 0.0


@pytest.mark.asyncio
async def test_no_follow_up_when_no_iteration_remains():
    """shallow = 2 iterations: the follow-up takes iteration 2, the last one.
    §17.2292 — the loop measures once more to judge it (30% > 10%: a gain), but
    the one round is spent, so nothing is searched past the budget."""
    st = _state(depth="shallow")
    events, searched, _ = await _run_loop(
        st, [{"coverage_pct": 10, "gap_queries": [], "gap_facets": ["DHT indexers"]},
             {"coverage_pct": 30, "gap_queries": [{"query": "more", "facet": "f"}], "gap_facets": ["x"]}])
    assert st.iteration == st.max_iterations == len(searched)
    assert st.telemetry["gap_followup"]["rounds"][-1]["coverage_after"] == 30
    assert st.telemetry["stop_reason"] == "gap_followup_exhausted"


@pytest.mark.asyncio
async def test_the_model_is_asked_once_only_when_no_facet_is_known():
    st = _state()
    st.outline_facets = ["Cloudflare solver status"]
    st.covered_facets = {"Cloudflare solver status"}
    mq = [{"query": "prowlarr indexer alternatives", "facet": "f", "search_category": "it"}]
    gaps = [{"coverage_pct": 40, "gap_queries": [], "gap_facets": [],
             "covered_facets": ["Cloudflare solver status"]},
            {"coverage_pct": 60, "gap_queries": [], "gap_facets": []}]
    events, searched, model = await _run_loop(st, gaps, model_queries=mq)
    model.assert_awaited_once()
    assert searched[1] == ["prowlarr indexer alternatives"]
    assert st.telemetry["gap_followup"]["rounds"][0]["source"] == "model"


@pytest.mark.asyncio
async def test_every_facet_already_searched_asks_the_model_then_stops_plainly():
    st = _state()
    st.search_history.add("prowlarr sonarr dht indexers")
    events, searched, model = await _run_loop(
        st, [{"coverage_pct": 40, "gap_queries": [], "gap_facets": ["DHT indexers"]}])
    assert len(searched) == 1
    assert st.telemetry["stop_reason"] == "no_gap_queries"
    assert st.telemetry["gap_followup"]["skipped"] == "no_new_queries"
    model.assert_awaited_once()  # the one model call, which also found nothing new


@pytest.mark.asyncio
async def test_the_model_fallback_is_one_call_and_drops_searched_queries():
    from app.providers.base import ModelResponse
    st = _state()
    st.search_history.add("old query")
    resp = ModelResponse(model="m", success=True, provider="ollama")
    call = AsyncMock(return_value=resp)
    parsed = {"facets": ["a", "b"], "queries": [
        {"query": "old query", "facet": "a", "search_category": "general"},
        {"query": "new query", "facet": "b", "search_category": "it"}, {"query": " "}]}
    with patch.object(ra, "_bounded_tool_call", call), \
         patch.object(ra, "read_tool_args", return_value=parsed):
        qs = await ra._gap_followup_model_queries(
            st, {"assessment": "missing usenet"}, overrides=None, session_id=_SID)
    call.assert_awaited_once()
    assert [q["query"] for q in qs] == ["new query"]
    assert "missing usenet" in call.await_args.kwargs["messages"][1]["content"]


def test_rounds_taken_survive_a_resume():
    st = _state()
    st.telemetry["gap_followup"] = {"rounds": [{"after_iteration": 1}]}
    row = {"topic": "t", "depth": "deep", "domain": "eng", "state_snapshot": _build_snapshot(st)}
    back = _rehydrate_state(row)
    assert back.telemetry["gap_followup"]["rounds"] == [{"after_iteration": 1}]


def test_the_event_is_in_the_vocabulary_and_rendered():
    from app import sse_events
    assert sse_events.GAP_FOLLOWUP == "gap_followup"
    assert "gap_followup" in sse_events.ALL_EVENT_NAMES
