"""§17.2640 — a topic-mode LLM-distilled entry carries provenance, so ingest writes its rag_entry_provenance row (rag-9).

The success branch of `_extract_entries` pinned `source` and confidence but never set `provenance`; ingest writes a
provenance row only when an entry has one (or a raw hash), so the bulk of a topic run was invisible to
/research/verify and the quality bump. (§17.564's log said "the LLM-success path already set provenance" — it did
not.) The entries `_extract_entries` returns are fed to the real `ingest_entries` (Milvus faked)."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import research_agent as ra
from app.providers.base import ModelResponse, ToolCall


@pytest.mark.asyncio
async def test_distilled_entries_reach_ingest_with_provenance_and_write_rows():
    results = [{"url": "https://docs.widget-project.test/setup", "title": "Setup",
                "content": "The widget daemon reads widget.conf at start. " * 6, "facet": "setup"}]
    ok = ModelResponse(model="m", success=True, provider="ollama", tool_calls=[ToolCall(
        id="t", name="record_entries", arguments={"entries": [
            {"title": "Config file", "content": "The widget daemon reads widget.conf when it starts.",
             "source": "https://docs.widget-project.test/setup"},
            {"title": "Start order", "content": "The widget daemon starts after the network is up.",
             "source": "https://docs.widget-project.test/setup"}]})])
    with patch.object(ra, "_fetch_and_extract", AsyncMock(return_value=[])), \
         patch.object(ra, "_bounded_tool_call", AsyncMock(return_value=ok)):
        entries = await ra._extract_entries(results, "widget daemon")
    assert len(entries) == 2
    assert all(e["provenance"]["source_ref"] == "https://docs.widget-project.test/setup" for e in entries)

    collection = MagicMock()
    collection.query.return_value = []
    collection.search.side_effect = lambda **_kw: [[]]
    session = mock_session()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    writes = AsyncMock()

    async def embed(texts):
        return [[0.1] * 512 for _ in texts]
    full = [{"domain_tags": ["testing"], "source_type": "tech_docs", **e} for e in entries]
    with patch("app.modules.rag_pipeline._get_client", return_value=collection), \
         patch("app.modules.rag_pipeline._embed_contents_batch", new_callable=AsyncMock, side_effect=embed), \
         patch("app.modules.rag_pipeline.async_session", return_value=session), \
         patch("app.modules.rag_pipeline.write_provenance_batch", writes):
        from app.modules.rag_pipeline import ingest_entries
        stats = await ingest_entries(full, domain="eng", session_id="0b6c1f0e-2640-4d6a-9c1e-000000002640")
    assert stats["new"] == 2
    rows = writes.await_args.args[1]
    assert len(rows) == 2
    assert {r[1]["source_ref"] for r in rows} == {"https://docs.widget-project.test/setup"}
