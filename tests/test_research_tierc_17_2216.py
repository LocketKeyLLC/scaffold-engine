"""§17.2216–§17.2221 — research quality (Tier C, 2026-12-06).

2216  a failed extract ingests no raw chunk (topic + URL mode)
2217  github.com issue / README / file / release pages are read through the API
2218  the run's stop reason + per-iteration telemetry are persisted
2219  the analyzer's "no more queries" stop is said and recorded
2220  a low citation-faithfulness summary is regenerated once (threshold setting)
2221  ONE SearXNG search; every answer and failure reaches /health
"""
from __future__ import annotations

import json
import pathlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import research_agent as ra
from app.modules import research_extractors as rx

_SID = "0b6c1f0e-2216-4d6a-9c1e-000000002216"


def _failed_llm():
    from app.providers.base import ModelResponse
    return ModelResponse(model="m", success=False, error="research_llm_timeout after 300s",
                         provider="ollama")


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


# ── §17.2216 — a failed extract ingests no raw chunk ─────────────────────────


@pytest.mark.asyncio
async def test_a_failed_extract_batch_is_dropped_not_ingested_raw():
    """Two batches (12 snippet results, batch 10): the first extracts, the
    second fails. Only the extracted entries come back; the failed batch's two
    raw chunks are counted, not returned. Pre-fix they came back as
    `source_type=community` raw chunks and were ingested."""
    from app.providers.base import ModelResponse, ToolCall

    results = [{"url": f"https://site{i}.test/p", "title": f"T{i}",
                "content": f"snippet number {i} " * 8, "facet": "f"} for i in range(12)]
    ok = ModelResponse(model="m", success=True, provider="ollama", tool_calls=[ToolCall(
        id="t", name="record_entries", arguments={"entries": [
            {"title": "fact", "content": "a distilled fact about the topic", "source": "https://site0.test/p"}]})])
    calls = [ok, _failed_llm()]
    prog: dict = {}
    with patch.object(ra, "_fetch_and_extract", AsyncMock(return_value=[])), \
         patch.object(ra, "_bounded_tool_call", AsyncMock(side_effect=calls)):
        out = await ra._extract_entries(results, "topic", fetch_progress=prog)

    assert [e["content"] for e in out] == ["a distilled fact about the topic"]
    assert not any(e.get("source_type") == "community" for e in out)
    assert prog["extract_failed_batches"] == 1
    assert prog["extract_dropped_chunks"] == 2
    assert prog.get("fallback_entries", 0) == 0


@pytest.mark.asyncio
async def test_the_raw_fallback_stays_behind_its_setting():
    results = [{"url": "https://a.test/x", "title": "A", "content": "raw page text " * 10, "facet": "f"},
               {"url": "https://b.test/y", "title": "B", "content": "raw page text two " * 10, "facet": "f"}]
    with patch.object(ra.settings, "research_ingest_raw_on_extract_failure", True), \
         patch.object(ra, "_fetch_and_extract", AsyncMock(return_value=[])), \
         patch.object(ra, "_bounded_tool_call", AsyncMock(return_value=_failed_llm())):
        out = await ra._extract_entries(results, "topic")
    assert [e["source_type"] for e in out] == ["community", "community"]


@pytest.mark.asyncio
async def test_url_mode_ingests_nothing_when_every_extract_batch_fails():
    """URL mode, 7 chunks (2 batches), the extractor fails both: nothing is
    ingested, the operator gets an `extract_failed` warning, and the counts
    ride research_complete."""
    body = "\n\n".join(f"Paragraph {i}: " + ("words of page text " * 60) for i in range(7))
    ingest = AsyncMock(return_value={"new": 0, "versioned": 0, "rejected": 0, "skipped_hash": 0})
    with patch.object(ra, "_unload_ollama_model", AsyncMock()), \
         patch.object(ra, "_guard_and_create_session", AsyncMock(return_value=(_SID, None))), \
         patch.object(ra, "fetch_github_page", AsyncMock(return_value=None)), \
         patch.object(ra, "_robots_allowed", AsyncMock(return_value=True)), \
         patch.object(ra, "_fetch_url_bounded", AsyncMock(return_value="<html>x</html>")), \
         patch.object(ra, "_extract_page", AsyncMock(return_value=(body, ""))), \
         patch.object(ra, "_extract_page_title", AsyncMock(return_value="Page")), \
         patch.object(ra, "_bounded_tool_call", AsyncMock(return_value=_failed_llm())), \
         patch.object(ra, "ingest_entries", ingest), \
         patch.object(ra, "_update_session_iteration", AsyncMock()), \
         patch.object(ra, "_finalize_session", AsyncMock()):
        events = _sse_events([b async for b in ra.run_research("https://blog.test/post")])

    ingest.assert_not_awaited()
    kinds = dict(events)
    assert kinds["warning"]["code"] == "extract_failed"
    stats = kinds["research_complete"]["fetch_stats"]
    assert stats["extract_failed_batches"] >= 1
    assert stats["extract_dropped_chunks"] >= 2
    assert kinds["research_complete"]["stop_reason"] == "direct_complete"


# ── §17.2217 — github.com pages through the API ──────────────────────────────


def test_github_route_maps_content_pages_and_leaves_the_rest():
    from app.utils.github_page import github_route as g

    assert g("https://github.com/jellyfin/jellyfin/issues/15261") == {
        "owner": "jellyfin", "repo": "jellyfin", "kind": "issue", "number": 15261}
    assert g("https://github.com/o/r/pull/12#discussion_r1")["kind"] == "issue"
    assert g("https://github.com/o/r") == {"owner": "o", "repo": "r", "kind": "readme"}
    assert g("https://github.com/o/r.git")["repo"] == "r"
    assert g("https://github.com/o/r/tree/dev") == {"owner": "o", "repo": "r", "kind": "readme", "ref": "dev"}
    assert g("https://github.com/o/r/blob/main/docs/a b.md") == {
        "owner": "o", "repo": "r", "kind": "blob", "ref": "main", "path": "docs/a b.md"}
    assert g("https://github.com/o/r/releases/tag/v1.2.0")["tag"] == "v1.2.0"
    for other in ("https://github.com/o/r/discussions/5", "https://github.com/o/r/commit/abc",
                  "https://github.com/topics/media", "https://github.com/settings/profile",
                  "https://gitlab.com/o/r/issues/1", "https://github.com/o", "ftp://github.com/o/r"):
        assert g(other) is None, other


def _gh_client(routes: dict):
    async def _get(path, params=None):
        status, body = routes.get(path, (404, {"message": "Not Found"}))
        resp = MagicMock(status_code=status, headers={})
        resp.json.return_value = body
        return resp
    client = MagicMock()
    client.get = AsyncMock(side_effect=_get)
    return client


@pytest.mark.asyncio
async def test_an_issue_page_is_read_as_its_title_body_and_comments():
    import base64
    from app.utils.github_page import fetch_github_page

    client = _gh_client({
        "/repos/jellyfin/jellyfin/issues/15261": (200, {
            "number": 15261, "title": "Episodes resolve as Movie", "state": "open",
            "body": "After re-adding the library every episode shows as a Movie item.",
            "comments": 2, "labels": [{"name": "bug"}], "created_at": "2025-11-02T10:00:00Z",
            "updated_at": "2025-11-20T10:00:00Z"}),
        "/repos/jellyfin/jellyfin/issues/15261/comments": (200, [
            {"body": "Same here on 10.11.2; a full rescan fixed it.", "user": {"login": "a"},
             "created_at": "2025-11-03T00:00:00Z"},
            {"body": "Fixed in 10.11.3.", "user": {"login": "b"}, "created_at": "2025-11-19T00:00:00Z"}]),
        "/repos/o/r/readme": (200, {"type": "file", "path": "README.md", "size": 300,
                                    "content": base64.b64encode(b"# r\n\n" + b"Install with pip. " * 20).decode()}),
    })
    with patch("app.utils.http_clients.get_github_client", return_value=client):
        page = await fetch_github_page("https://github.com/jellyfin/jellyfin/issues/15261")
        readme = await fetch_github_page("https://github.com/o/r")
        missing = await fetch_github_page("https://github.com/o/gone/issues/1")
        unmapped = await fetch_github_page("https://example.test/a")

    assert page is not None and readme is not None
    assert "Episodes resolve as Movie" in page["text"]
    assert "every episode shows as a Movie" in page["text"]
    assert "a full rescan fixed it" in page["text"] and "Fixed in 10.11.3." in page["text"]
    assert "You signed in" not in page["text"]
    assert page["date"] == "2025-11-20"
    assert readme["text"].startswith("# r")
    assert missing is None and unmapped is None


@pytest.mark.asyncio
async def test_research_fetch_reads_github_through_the_api_and_the_rest_as_html():
    """A mixed batch: the github.com issue never reaches the HTML fetcher; the
    other page does. Pre-fix both were scraped."""
    async def _gh(url, **_kw):
        if "github.com" in url:
            return {"text": "Issue body text " * 20, "title": "t", "date": "2025-11-20"}
        return None
    html_fetch = AsyncMock(return_value="<html>page</html>")
    with patch.object(ra, "fetch_github_page", AsyncMock(side_effect=_gh)), \
         patch.object(ra, "_fetch_url_bounded", html_fetch), \
         patch.object(ra, "_extract_page", AsyncMock(return_value=("Page text " * 30, ""))):
        pages = await ra._fetch_and_extract([
            {"url": "https://github.com/jellyfin/jellyfin/issues/15261"},
            {"url": "https://forum.test/t/1"},
        ])
    by_url = {p["url"]: p for p in pages}
    assert by_url["https://github.com/jellyfin/jellyfin/issues/15261"]["content"].startswith("Issue body text")
    assert by_url["https://forum.test/t/1"]["content"].startswith("Page text")
    assert [c.args[0] for c in html_fetch.await_args_list] == ["https://forum.test/t/1"]


# ── §17.2218 / §17.2219 — telemetry + the no-more-queries stop ───────────────


@pytest.mark.asyncio
async def test_the_stop_reason_and_each_iteration_are_recorded_and_persisted():
    """Deep run (6 iterations allowed); iteration 1 gap analysis names no query
    at 55% coverage — the live ce31a443 shape. The loop stops, SAYS why
    (`convergence: no_gap_queries`), and the reason + the iteration's numbers
    are in the snapshot that `_update_session_iteration` writes."""
    from app.modules.research_state import ResearchState, _build_snapshot, _rehydrate_state

    state = ResearchState(topic="t", depth="deep")
    state.outline_facets = ["a", "b"]

    async def _extract(results, topic, **kw):
        prog = kw.get("fetch_progress")
        if prog is not None:
            prog.update(total=3, ok=2, failed=1, failed_reasons={"http_403": 1},
                        extract_failed_batches=1, extract_dropped_chunks=4)
        return [{"title": "T", "content": "C", "source": "http://a", "facet": "a"}]

    snapshots = []

    async def _persist(sid, st, coverage=None):
        snapshots.append(json.loads(json.dumps(_build_snapshot(st))))

    # The gap follow-up (§17.2260) is pinned OFF: this is the stop-on-no-gap-queries shape, and an env that turns
    # the follow-up on (the laptop's .env sets RESEARCH_GAP_FOLLOWUP_BELOW=0.7) would run a second iteration.
    with patch.object(ra.settings, "research_gap_followup_below", 0.0), \
         patch.object(ra, "_search_queries", AsyncMock(return_value=[
            {"url": "http://a", "title": "t", "content": "c", "facet": "a"}] * 3)), \
         patch.object(ra, "_extract_entries", side_effect=_extract), \
         patch.object(ra, "_analyze_gaps", AsyncMock(return_value={
             "coverage_pct": 55, "gap_queries": [], "gap_facets": ["b"], "covered_facets": ["a"]})), \
         patch.object(ra, "_update_session_iteration", side_effect=_persist), \
         patch.object(ra, "ingest_entries", AsyncMock(return_value={
             "new": 1, "versioned": 0, "rejected": 0, "skipped_hash": 0})):
        events = _sse_events([e async for e in ra._execute_iteration_loop(
            state=state, session_id=_SID, initial_queries=[{"query": "q", "facet": "a"}],
            overrides=None, topic="t", allow_pause=True)])

    assert state.iteration == 1
    conv = [d for k, d in events if k == "convergence"]
    assert conv and conv[-1]["reason"] == "no_gap_queries" and conv[-1]["coverage_pct"] == 55
    tel = state.telemetry
    assert tel["stop_reason"] == "no_gap_queries"
    (it,) = tel["iterations"]
    assert it["results"] == 3 and it["extracted"] == 1 and it["ingested"] == 1
    assert it["fetch"] == {"total": 3, "ok": 2, "failed": 1, "failed_reasons": {"http_403": 1}}
    assert it["extract_dropped_chunks"] == 4
    assert it["gap"] == {"coverage_pct": 55, "gap_queries": 0, "gap_facets": 1, "failed": False}
    assert snapshots[-1]["telemetry"]["iterations"][0]["iteration"] == 1

    payload = ra._build_research_complete_payload(state, "s", mode="topic", duration_ms=5)
    assert payload["stop_reason"] == "no_gap_queries"
    assert payload["telemetry"]["iterations"][0]["gap"]["coverage_pct"] == 55

    # A resumed session keeps the recorded iterations; its stop reason restarts.
    state.telemetry["stop_reason"] = "paused"
    row = {"topic": "t", "depth": "deep", "domain": "eng", "state_snapshot": _build_snapshot(state)}
    back = _rehydrate_state(row)
    assert back.telemetry["stop_reason"] is None
    assert len(back.telemetry["iterations"]) == 1


@pytest.mark.asyncio
async def test_every_stop_records_its_own_reason():
    from app.modules.research_state import ResearchState

    async def _run(depth, gaps, results=True, entries_ingested=1):
        st = ResearchState(topic="t", depth=depth)

        async def _extract(*_a, **_k):
            return [{"title": "T", "content": "C", "source": "http://a", "facet": "f"}]
        # §17.2292 — pin the follow-up off: the live .env's 0.7 reaches this lane through wtest's --env-file
        with patch.object(ra.settings, "research_gap_followup_below", 0.0), \
             patch.object(ra, "_search_queries", AsyncMock(return_value=(
                [{"url": "http://a", "title": "t", "content": "c", "facet": "f"}] if results else []))), \
             patch.object(ra, "_extract_entries", side_effect=_extract), \
             patch.object(ra, "_analyze_gaps", AsyncMock(return_value=gaps)), \
             patch.object(ra, "_update_session_iteration", AsyncMock()), \
             patch.object(ra, "_pause_session", AsyncMock()), \
             patch.object(ra, "ingest_entries", AsyncMock(return_value={
                 "new": entries_ingested, "versioned": 0, "rejected": 0, "skipped_hash": 0})):
            async for _ in ra._execute_iteration_loop(
                    state=st, session_id=_SID, initial_queries=[{"query": "q", "facet": "f"}],
                    overrides=None, topic="t", allow_pause=True):
                pass
        return st.telemetry["stop_reason"]

    more = {"coverage_pct": 40, "gap_queries": [{"query": "q2", "facet": "f"}]}
    assert await _run("shallow", more) == "max_iterations"
    assert await _run("deep", more, results=False) == "no_results"
    assert await _run("deep", more, entries_ingested=0) == "all_duplicates"
    assert await _run("deep", {"coverage_pct": 90, "gap_queries": []}) == "coverage_threshold"
    assert await _run("deep", {"coverage_pct": 60, "gap_queries": []}) == "no_gap_queries"
    assert await _run("deep", {**more, "needs_clarification": True,
                               "clarifying_question": "Which one?"}) == "paused"


# ── §17.2220 — regenerate a low-citation summary once ────────────────────────


def _cf(score):
    return {"score": score, "supported": int(score * 10), "total": 10, "cited": 10, "dangling": 0,
            "unverified": 0, "unsupported_citations": [{"claim": "X is the default", "source_id": 2}]}


def _cite_state():
    from app.modules.research_state import ResearchState
    st = ResearchState(topic="jellyfin library types")
    st.all_entries = [
        {"title": "a", "content": "Libraries have a content type.", "source": "https://a.test", "confidence_score": 0.8},
        {"title": "b", "content": "Mixed libraries resolve items as folders.", "source": "https://b.test", "confidence_score": 0.7},
    ]
    return st


@pytest.mark.asyncio
@pytest.mark.parametrize("second_score,kept", [(0.9, "second"), (0.5, "first")])
async def test_a_low_citation_summary_is_regenerated_once_and_the_better_kept(second_score, kept):
    from app.providers.base import ModelResponse

    st = _cite_state()
    gen = AsyncMock(side_effect=[
        ModelResponse(model="m", success=True, provider="o", text="First draft [1] [2]."),
        ModelResponse(model="m", success=True, provider="o", text="Second draft [1]."),
    ])
    score = AsyncMock(side_effect=[_cf(0.6), _cf(second_score)])
    with patch.object(ra.settings, "citation_faithfulness_check_enabled", True), \
         patch.object(ra.settings, "research_citation_regen_below", 0.7), \
         patch.object(ra.model_router, "generate", gen), \
         patch.object(ra, "_maybe_score_citation_faithfulness", score), \
         patch.object(ra, "_maybe_cove_revise", AsyncMock(side_effect=lambda s, *_a: s)), \
         patch.object(ra, "_maybe_score_faithfulness", AsyncMock(return_value=None)), \
         patch.object(ra, "_generate_options", AsyncMock(return_value=None)):
        out = await ra._generate_summary(st)

    assert gen.await_count == 2
    regen_prompt = gen.await_args_list[1].args[0]
    assert '"X is the default" cited source [2]' in regen_prompt
    assert ("Second draft" in out) is (kept == "second")
    assert ("First draft" in out) is (kept == "first")
    assert st.citation_faithfulness["score"] == (second_score if kept == "second" else 0.6)
    assert st.telemetry["summary"] == {"citation_regen": True, "first_score": 0.6,
                                       "second_score": second_score, "kept": kept}


@pytest.mark.asyncio
@pytest.mark.parametrize("threshold,first", [(0.0, 0.6), (0.7, 0.8)])
async def test_no_regeneration_when_off_or_the_score_is_high_enough(threshold, first):
    from app.providers.base import ModelResponse

    st = _cite_state()
    gen = AsyncMock(return_value=ModelResponse(model="m", success=True, provider="o", text="Draft [1]."))
    with patch.object(ra.settings, "citation_faithfulness_check_enabled", True), \
         patch.object(ra.settings, "research_citation_regen_below", threshold), \
         patch.object(ra.model_router, "generate", gen), \
         patch.object(ra, "_maybe_score_citation_faithfulness", AsyncMock(return_value=_cf(first))), \
         patch.object(ra, "_maybe_cove_revise", AsyncMock(side_effect=lambda s, *_a: s)), \
         patch.object(ra, "_maybe_score_faithfulness", AsyncMock(return_value=None)), \
         patch.object(ra, "_generate_options", AsyncMock(return_value=None)):
        await ra._generate_summary(st)
    assert gen.await_count == 1
    assert "summary" not in st.telemetry


# ── §17.2221 — one SearXNG search; health hears every answer ─────────────────


@pytest.fixture
def _fresh_engine_health():
    saved = (dict(rx._last_search), dict(rx._engine_streak), dict(rx._engine_cooldown_until))
    rx._last_search.update(at=0.0, asked=[], dead=[], error=None)
    rx._engine_streak.clear()
    rx._engine_cooldown_until.clear()
    yield
    rx._last_search.clear(); rx._last_search.update(saved[0])
    rx._engine_streak.clear(); rx._engine_streak.update(saved[1])
    rx._engine_cooldown_until.clear(); rx._engine_cooldown_until.update(saved[2])


def _searx(*responses):
    """A SearXNG client whose successive /search answers are ``responses``
    (an int status, or a dict body for a 200)."""
    seq = list(responses)

    async def _get(path, params=None, **_kw):
        r = seq.pop(0)
        resp = MagicMock()
        if isinstance(r, int):
            resp.status_code = r
            resp.json.return_value = {}
        else:
            resp.status_code = 200
            resp.json.return_value = r
        return resp
    client = MagicMock()
    client.get = AsyncMock(side_effect=_get)
    return client


@pytest.mark.asyncio
async def test_the_assist_search_refused_by_searxng_reaches_health(_fresh_engine_health):
    """The assist's deep search gets HTTP 429 from SearXNG on both the primary
    and the wide net. /health's engine snapshot must say so. Pre-fix the
    assist copy raised on the 429 and recorded nothing: the snapshot still
    read `degraded: False, last_search: None`."""
    from app.modules.assist_research_lib import _searxng_structured

    with patch("app.utils.http_clients.get_searxng_client", return_value=_searx(429, 429)):
        out = await _searxng_structured("jellyfin episodes resolve as movies")
    assert out == []
    snap = rx.engine_health_snapshot("general")
    assert snap["degraded"] is True
    assert snap["last_search"]["error"] == "http_429"


@pytest.mark.asyncio
async def test_the_wide_net_answer_is_recorded_and_used(_fresh_engine_health):
    """Primary answers with nothing relevant; the wide net answers with a
    relevant hit and one engine suspended. The caller gets the hit and the
    snapshot records the wide net's answer (pre-fix no copy recorded it)."""
    primary = {"results": [{"title": "Best Buy", "url": "https://bestbuy.test", "content": "Shop deals"}],
               "unresponsive_engines": []}
    wide = {"results": [{"title": "Jellyfin episodes resolve as movies",
                         "url": "https://forum.test/jellyfin", "content": "jellyfin episodes movies fix"}],
            "unresponsive_engines": [["qwant", "CAPTCHA"]]}
    with patch("app.utils.http_clients.get_searxng_client", return_value=_searx(primary, wide)):
        sr = await rx.searxng_search("jellyfin episodes resolve as movies")
    assert [r["url"] for r in sr.results] == ["https://forum.test/jellyfin"]
    assert sr.fallback_used and sr.error is None
    last = rx.engine_health_snapshot("general")["last_search"]
    assert set(last["asked"]) == {e.strip() for e in rx.SEARXNG_FALLBACK_ENGINES.split(",")}
    assert last["suspended"] == [["qwant", "CAPTCHA"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["research", "planning", "execution", "assist"])
async def test_every_search_caller_goes_through_the_one_search(caller, _fresh_engine_health):
    """Each of the four former copies, given the same SearXNG answer, asks the
    same engines and records the same health."""
    from app.modules import assist_research_lib, execution_agent, gt_extractor
    from app.modules.research_state import ResearchState

    body = {"results": [{"title": "Jellyfin library scan", "url": "https://docs.test/jf",
                         "content": "jellyfin library scan episodes"}],
            "unresponsive_engines": [["brave", "Suspended: too many requests"]]}
    client = _searx(body, body)
    with patch("app.utils.http_clients.get_searxng_client", return_value=client), \
         patch.object(ra, "_searxng_cache_get", AsyncMock(return_value=None)), \
         patch.object(ra, "_searxng_cache_set", AsyncMock()), \
         patch.object(ra.settings, "research_searxng_delay", 0.0):
        q = "jellyfin library scan episodes"
        if caller == "research":
            out = await ra._search_queries([{"query": q, "facet": "f"}], ResearchState(topic="t"))
        elif caller == "planning":
            out = await gt_extractor.search_searxng(q)
        elif caller == "execution":
            out = await execution_agent._searxng_search(q)
        else:
            out = await assist_research_lib._searxng_structured(q)
    assert "https://docs.test/jf" in str(out)
    params = client.get.await_args_list[0].kwargs["params"]
    assert params["engines"] == rx._engines_for_category("general") and "categories" not in params
    assert rx.engine_health_snapshot("general")["last_search"]["suspended"] == [
        ["brave", "Suspended: too many requests"]]


def test_only_the_one_search_issues_a_searxng_query():
    """Discovery, not a list: any module under app/ that both takes the
    SearXNG client and sends a `/search` is a fifth copy. Pre-fix:
    research_agent, gt_extractor, execution_agent, assist_research_lib."""
    app_dir = pathlib.Path(rx.__file__).resolve().parent.parent
    offenders = []
    for path in sorted(app_dir.rglob("*.py")):
        src = path.read_text()
        if "get_searxng_client" in src and '"/search"' in src:
            offenders.append(str(path.relative_to(app_dir.parent)))
    assert offenders == ["app/modules/research_extractors.py"], offenders
