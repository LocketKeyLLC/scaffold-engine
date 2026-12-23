"""§17.2203 — what the model and the operator are told about retrieved context.

Measured (laptop logs 11-20..12-04): 169 of 218 CrossEncoder top scores were
below the 0.8 confidence threshold, and the below-threshold top-3 fallback was
injected into prompts as ``[i] title + content`` with no score — a 0.001 match
read exactly like a 0.99 one. On 21 of 32 execution-node retrievals the top row
was a shortlist-TAIL row the reranker never scored (its RRF score ~0.015 beat
every reranked score). And 52 of 170 non-cached guidance frames had no research
source while the reply never said so.

These run the PRODUCTION paths with the retrieval layer mocked at its boundary
(Milvus search legs / CrossEncoder / query_rag); Milvus is not reachable here.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.config import settings
from app.modules import assist_research_lib as lib
from app.modules import execution_agent as ea
from app.modules import rag_pipeline as rp
from app.modules import research_extractors as rx


def _row(eid: str, score: float, *, title: str | None = None, reranked: bool = True,
         below: bool = False) -> dict:
    return {"entry_id": eid, "title": title or f"Title {eid}", "content": f"content {eid}",
            "domain": "eng", "reranked": reranked, "below_threshold": below,
            "scores": {"rerank": score, "final": score, "rrf": 0.015, "vector": 0.6}}


def _resp(*rows: dict, reranked: bool = True, fell_back: bool = False) -> dict:
    return {"status": "ok", "results": list(rows),
            "metadata": {"reranked": reranked, "fell_back_to_top3": fell_back,
                         "confidence_threshold": 0.8, "partitions_failed": [], "degraded": False}}


# ── the shared renderer ──────────────────────────────────────────────────────

def test_floor_default_is_the_measured_split():
    assert settings.rag_relevance_floor == 0.05
    assert rp.CONFIDENCE_THRESHOLD == 0.8, "the threshold itself is not changed by §17.2203"


def test_render_labels_close_and_weak_and_drops_below_floor_and_unscored():
    text, stats = rp.render_kb_results(_resp(
        _row("A", 0.92),
        _row("B", 0.30),
        _row("C", 0.01),                      # below the 0.05 floor
        _row("D", 0.0152, reranked=False),    # shortlist tail: an RRF score, not a relevance score
        _row("E", 0.12),
    ))
    assert text.startswith("[1] (close match, relevance 0.92) Title A\n    content A")
    assert "[2] (weak match, relevance 0.30 — may not apply here) Title B" in text
    assert "[3] (weak match, relevance 0.12 — may not apply here) Title E" in text
    assert "Title C" not in text and "Title D" not in text
    assert stats == {"retrieved": 5, "kept": 3, "weak": 2, "dropped_floor": 1, "dropped_unscored": 1}


def test_render_fallback_rows_are_weak_even_when_their_score_is_high():
    # A row served by the top-3 fallback is below the threshold by definition.
    text, _ = rp.render_kb_results(_resp(_row("A", 0.85, below=True), _row("B", 0.4, below=True),
                                         fell_back=True))
    assert "(weak match, relevance 0.85" in text and "close match" not in text


def test_render_all_below_floor_says_nothing_relevant_and_is_not_a_source():
    text, stats = rp.render_kb_results(_resp(_row("A", 0.004), _row("B", 0.001),
                                             _row("C", 0.0152, reranked=False)))
    assert text.startswith(rp.KB_NOTHING_RELEVANT)
    assert "none of the 3 retrieved passages reached the relevance floor of 0.05" in text
    assert stats["kept"] == 0
    assert not lib._is_useful_grounding(text)
    assert lib._kb_status(text) == "nothing_relevant"
    # the engine's own status line is not fenced as retrieved data
    assert ea._fenced_kb_block(text) == text


def test_render_unreranked_response_keeps_every_row_and_says_so():
    text, stats = rp.render_kb_results(_resp(_row("A", 0.016, reranked=False),
                                             _row("B", 0.015, reranked=False), reranked=False))
    assert "[1] (relevance not scored) Title A" in text and "[2] (relevance not scored) Title B" in text
    assert stats["kept"] == 2 and stats["dropped_floor"] == 0


def test_render_floor_zero_keeps_low_rows_and_empty_or_failed_keep_their_text():
    text, stats = rp.render_kb_results(_resp(_row("A", 0.004), _row("B", 0.002)), floor=0.0)
    assert stats["kept"] == 2 and "weak match, relevance 0.00" in text
    assert rp.render_kb_results({"status": "ok", "results": [], "metadata": {}})[0] \
        == "No knowledge base results found."
    degraded = {"status": "ok", "results": [], "metadata": {"degraded": True, "partitions_failed": ["eng"]}}
    assert rp.render_kb_results(degraded)[0].startswith(rp.KB_UNAVAILABLE)


# ── the three consumers ─────────────────────────────────────────────────────

async def test_milvus_search_renders_notes_and_drops_through_the_shared_renderer():
    with patch.object(ea, "query_rag", AsyncMock(return_value=_resp(
            _row("A", 0.9), _row("B", 0.2), _row("C", 0.003)))):
        out = await ea._milvus_search("q", node_key="N1")
    assert out.startswith("[1] (close match, relevance 0.90) Title A")
    assert "[2] (weak match, relevance 0.20" in out and "Title C" not in out
    with patch.object(ea, "query_rag", AsyncMock(return_value=_resp(_row("A", 0.003), _row("B", 0.001)))):
        out = await ea._milvus_search("q", node_key="N1")
    assert out.startswith(rp.KB_NOTHING_RELEVANT)


async def test_kb_union_block_renders_through_the_shared_renderer():
    with patch.object(rp, "query_rag_multi", AsyncMock(return_value=_resp(
            _row("A", 0.3), _row("B", 0.02), _row("C", 0.0164, reranked=False)))):
        text = await lib._kb_union_block(["a", "b"], rerank_query="x", node_key="N1", domain=None)
    assert text == "[1] (weak match, relevance 0.30 — may not apply here) Title A\n    content A"
    with patch.object(rp, "query_rag_multi", AsyncMock(return_value=_resp(_row("A", 0.0001)))):
        text = await lib._kb_union_block(["a", "b"], rerank_query="x", node_key="N1", domain=None)
    assert text.startswith(rp.KB_NOTHING_RELEVANT)


async def test_fetch_rag_context_labels_and_returns_nothing_when_all_below_floor():
    full = "x" * 900
    rows = [_row("A", 0.85) | {"content": full}, _row("B", 0.01)]
    with patch.object(ea, "query_rag", AsyncMock(return_value=_resp(*rows))):
        out = await ea._fetch_rag_context("q", top_k=2)
    assert out.startswith("[1] (close match, relevance 0.85) Title A\n    " + full), "content is not truncated here"
    assert "Title B" not in out
    with patch.object(ea, "query_rag", AsyncMock(return_value=_resp(_row("A", 0.01), _row("B", 0.02)))):
        assert await ea._fetch_rag_context("q", top_k=2) == ""


# ── query_rag carries the flags; scored rows sort above the unscored tail ────

class _FakeCE:
    """The CrossEncoder boundary: scores the shortlist it is handed."""

    def __init__(self, scores):
        self.scores = scores

    def __call__(self, query, docs, *a, **k):
        r = MagicMock()
        item = type("I", (), {})
        r.items = []
        for i in range(len(docs)):
            it = item()
            it.index, it.score = i, self.scores[i]
            r.items.append(it)
        r.backend, r.latency_ms = "CrossEncoder", 5.0
        return r


def _query_rag_with(scores, n_rows=12, **kw):
    from tests.test_rag_pipeline import _PatchStack, _make_vector_results, _patch_rag_deps, _run
    rows = _make_vector_results([{"entry_id": f"e{i}", "title": f"T{i}", "content": f"c{i}",
                                  "vector_score": 0.9 - i * 0.01} for i in range(n_rows)])
    patches = _patch_rag_deps(vector_results=rows)
    patches.pop("_rerank")  # the REAL _rerank; only the CrossEncoder is faked
    cache = MagicMock(get=AsyncMock(return_value=None), put=AsyncMock())
    with _PatchStack(patches), patch.object(rp, "cross_encoder_rerank", side_effect=_FakeCE(scores)), \
         patch.object(rp, "get_rag_result_cache", return_value=cache):
        return _run(rp.query_rag("q", domain="eng", top_k=5, max_candidates=10, **kw))


def test_query_rag_fallback_serves_scored_rows_not_the_unscored_tail():
    # Ten scored rows, all tiny; rows 10-11 are past the shortlist and keep RRF
    # scores (~0.014) that beat 0.001-0.01. Pre-§17.2203 the fallback top-3
    # was e10/e11 — rows the reranker never read.
    out = _query_rag_with([0.01, 0.009, 0.008, 0.007, 0.006, 0.005, 0.004, 0.003, 0.002, 0.001])
    md = out["metadata"]
    assert md["fell_back_to_top3"] is True and md["reranked"] is True
    ids = [r["entry_id"] for r in out["results"]]
    assert ids == ["e0", "e1", "e2"]
    assert all(r["reranked"] is True and r["below_threshold"] is True for r in out["results"])
    text, stats = rp.render_kb_results(out)
    assert text.startswith(rp.KB_NOTHING_RELEVANT) and stats["dropped_floor"] == 3


def test_query_rag_weak_fallback_keeps_the_scored_rows_above_the_floor():
    out = _query_rag_with([0.3, 0.2, 0.004, 0.003, 0.002, 0.001, 0.001, 0.001, 0.001, 0.001])
    assert [r["entry_id"] for r in out["results"]] == ["e0", "e1", "e2"]
    text, stats = rp.render_kb_results(out)
    assert "[1] (weak match, relevance 0.30" in text and "[2] (weak match, relevance 0.20" in text
    assert stats == {"retrieved": 3, "kept": 2, "weak": 2, "dropped_floor": 1, "dropped_unscored": 0}


def test_query_rag_confident_rows_are_close_matches_and_not_below_threshold():
    out = _query_rag_with([0.95, 0.9, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1])
    assert [r["entry_id"] for r in out["results"]] == ["e0", "e1"]
    assert not any(r["below_threshold"] for r in out["results"])
    text, _ = rp.render_kb_results(out)
    assert text.count("close match") == 2


async def test_query_rag_multi_carries_flags_and_threshold():
    async def fake_query_rag(q, **kw):
        return {"status": "ok", "results": [
            {"entry_id": f"{q}{i}", "content": f"c{q}{i}", "title": f"T{q}{i}",
             "scores": {"rrf": 0.03 - i * 0.001, "vector": 0.5, "keyword": 0.0}} for i in range(3)],
            "metadata": {}}

    with patch.object(rp, "query_rag", fake_query_rag), \
         patch.object(rp, "cross_encoder_rerank", side_effect=_FakeCE([0.4, 0.02, 0.01, 0.01, 0.01, 0.01])):
        out = await rp.query_rag_multi(["a", "b"], rerank_query="x", top_k=5)
    assert out["metadata"]["confidence_threshold"] == 0.8 and out["metadata"]["fell_back_to_top3"] is True
    assert all(r["reranked"] is True and r["below_threshold"] is True for r in out["results"])
    text, stats = rp.render_kb_results(out)
    assert stats["kept"] == 1 and text.startswith("[1] (weak match, relevance 0.40")


# ── the operator's no-sources line ──────────────────────────────────────────

def test_no_sources_note_names_the_engines_and_the_kb_reason():
    rx.note_engine_health("brave,startpage,bing", [["brave", "Suspended: too many requests"],
                                                   ["startpage", "timeout"]])
    note = lib.no_sources_note([], {"searches": 2, "kb": ["nothing_relevant", "empty"]}, what="walkthrough")
    assert note.startswith("\n\n_No sources were found when this walkthrough was written: ")
    assert "the web search returned nothing usable (search engines brave, startpage were not responding)" in note
    assert "the knowledge base had nothing relevant" in note
    assert note.rstrip().endswith("before relying on them._")


def test_no_sources_note_is_silent_with_a_source_or_without_a_search():
    rep = {"searches": 1, "kb": ["used"]}
    assert lib.no_sources_note([{"kind": "milvus", "query": "q", "text": "[1] x"}], rep, what="fix") == ""
    assert lib.no_sources_note([], {"searches": 0, "kb": []}, what="fix") == ""
    assert lib.no_sources_note([], None, what="fix") == ""
    # no engine reported down → no engine list; KB failed → said so
    note = lib.no_sources_note([], {"searches": 1, "kb": ["unavailable"]}, what="answer")
    assert "nothing usable, and the knowledge base could not be searched" in note


async def test_guide_with_no_sources_tells_the_operator(monkeypatch):
    """The production non-stream guide: one query, KB all below the floor, web empty."""
    from app.modules import assist_guide
    from tests.test_assist_guide import _ctx, _resp as _chat_resp, _tool_resp
    rx.note_engine_health("brave,qwant", [["brave", "Suspended: access denied"]])
    with patch.object(assist_guide.model_router, "tool_call",
                      new=AsyncMock(return_value=_tool_resp(["nginx install ubuntu"]))), \
         patch.object(ea, "query_rag", AsyncMock(return_value=_resp(_row("A", 0.002), _row("B", 0.001)))), \
         patch.object(ea, "_searxng_search", AsyncMock(return_value="No search results found.")), \
         patch.object(assist_guide.model_router, "chat", new=AsyncMock(return_value=_chat_resp("## Run\n1. go"))):
        res = await assist_guide.generate_guidance(ctx=_ctx("shell"), research=True, node_key="T3")
    assert res["guidance_meta"]["research_sources"] == [] and res["guidance_meta"]["no_sources"] is True
    assert "_No sources were found when this walkthrough was written: the web search returned nothing " \
           "usable (search engine brave was not responding), and the knowledge base had nothing relevant." \
           in res["guidance"]


async def test_guide_with_a_source_has_no_line_and_a_declined_search_has_none_either():
    from app.modules import assist_guide
    from tests.test_assist_guide import _ctx, _resp as _chat_resp, _tool_resp
    with patch.object(assist_guide.model_router, "tool_call",
                      new=AsyncMock(return_value=_tool_resp(["nginx install ubuntu"]))), \
         patch.object(ea, "query_rag", AsyncMock(return_value=_resp(_row("A", 0.9)))), \
         patch.object(ea, "_searxng_search", AsyncMock(return_value="No search results found.")), \
         patch.object(assist_guide.model_router, "chat", new=AsyncMock(return_value=_chat_resp("## Run\n1. go"))):
        res = await assist_guide.generate_guidance(ctx=_ctx("shell"), research=True, node_key="T3")
    assert [s["kind"] for s in res["guidance_meta"]["research_sources"]] == ["milvus"]
    assert "No sources were found" not in res["guidance"] and res["guidance_meta"]["no_sources"] is False
    with patch.object(assist_guide.model_router, "tool_call",
                      new=AsyncMock(return_value=_tool_resp([], success=False))), \
         patch.object(assist_guide.model_router, "chat", new=AsyncMock(return_value=_chat_resp("## Run\n1. go"))):
        res = await assist_guide.generate_guidance(ctx=_ctx("shell"), research=True, node_key="T3")
    assert "No sources were found" not in res["guidance"], "no search ran: nothing failed to find anything"


async def test_stream_guide_union_path_streams_and_stores_the_line(monkeypatch):
    from app.modules import assist_guide
    from tests.test_assist_guide import _ctx, _tool_resp
    monkeypatch.setattr(lib.settings, "assist_research_rerank_once", True)

    async def _stream(*a, **k):
        yield "## Run\n1. go"

    with patch("app.modules.assist_guide.read_cached_guidance", new=AsyncMock(return_value=None)), \
         patch.object(assist_guide.model_router, "tool_call",
                      new=AsyncMock(return_value=_tool_resp(["q one", "q two"]))), \
         patch.object(rp, "query_rag_multi", AsyncMock(return_value=_resp(_row("A", 0.01), _row("B", 0.003)))), \
         patch.object(ea, "_searxng_search", AsyncMock(return_value="No search results found.")), \
         patch.object(assist_guide.model_router, "stream_chat", new=_stream), \
         patch.object(assist_guide, "apply_post_generation_guards",
                      new=AsyncMock(side_effect=lambda t, **k: (t, {}))), \
         patch.object(assist_guide, "persist_guidance", new=AsyncMock()) as persist:
        events = [ev async for ev in assist_guide.generate_guidance_stream(
            session_id="s", node_key="T3", ctx=_ctx("shell"), research=True, force=True, db=mock_session())]
    deltas = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "_No sources were found when this walkthrough was written" in deltas
    assert "the knowledge base had nothing relevant" in deltas
    assert "_No sources were found" in persist.await_args.kwargs["guidance"]
    assert persist.await_args.kwargs["guidance_meta"]["no_sources"] is True


async def test_answer_with_no_sources_says_so():
    from tests.test_assist_guide import _resp as _chat_resp
    with patch.object(ea, "query_rag", AsyncMock(return_value=_resp(_row("A", 0.001)))), \
         patch.object(lib, "_searxng_structured", AsyncMock(return_value=[])), \
         patch.object(ea, "_searxng_search", AsyncMock(return_value="No search results found.")), \
         patch.object(lib.model_router, "chat", new=AsyncMock(return_value=_chat_resp("Run the thing."))):
        res = await lib.research_one(question="how do I restart the proxy service on the host?",
                                     node_key="T3", job_context="The proxy is caddy on CT 111.")
    assert res["sources"] == []
    assert res["answer"].startswith("Run the thing.")
    assert "_No sources were found when this answer was written" in res["answer"]


async def test_fix_with_no_sources_says_so():
    from app.modules import assist_guide
    from tests.test_assist_guide import _ctx, _resp as _chat_resp, _tool_resp
    with patch.object(assist_guide.model_router, "tool_call",
                      new=AsyncMock(return_value=_tool_resp(["nginx fails to bind port 80"]))), \
         patch.object(ea, "query_rag", AsyncMock(return_value=_resp(_row("A", 0.004)))), \
         patch.object(lib, "_searxng_structured", AsyncMock(return_value=[])), \
         patch.object(ea, "_searxng_search", AsyncMock(return_value="No search results found.")), \
         patch.object(assist_guide.model_router, "chat",
                      new=AsyncMock(return_value=_chat_resp("## Diagnosis\nport busy\n## Fix\nstop apache"))):
        res = await assist_guide.generate_fix(
            ctx=_ctx("shell"), error_text="nginx: [emerg] bind() to 0.0.0.0:80 failed (98: Address in use)",
            research=True, node_key="T3")
    assert res["guidance_meta"]["research_sources"] == [] and res["guidance_meta"]["no_sources"] is True
    assert "_No sources were found when this fix was written" in res["fix"]
    assert "the knowledge base had nothing relevant" in res["fix"]


@pytest.mark.parametrize("path", ["execution_agent._searxng_search", "assist_research_lib._searxng_structured"])
async def test_the_assist_searches_feed_the_engine_snapshot(path):
    """The line names engines from §17.2178's snapshot; the assist's own two
    search paths must report what SearXNG said, or the snapshot never sees them."""
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"results": [], "unresponsive_engines": [["brave", "Suspended: too many requests"],
                                                                      ["qwant", "timeout"]]}
    client = MagicMock()
    client.get = AsyncMock(return_value=resp)
    fn = ea._searxng_search if path.startswith("execution") else lib._searxng_structured
    with patch("app.utils.http_clients.get_searxng_client", return_value=client):
        await fn("nginx bind port 80")
    snap = rx.engine_health_snapshot("general")
    assert {p[0] for p in snap["last_search"]["suspended"]} == {"brave", "qwant"}
    assert lib._dead_engines() == ["brave", "qwant"]
