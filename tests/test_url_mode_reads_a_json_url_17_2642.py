"""§17.2642 — direct-URL research reads a JSON / plain-text URL through the same extraction as topic mode (rag-11).

URL mode ran trafilatura alone, which extracts HTML only: `POST /research topic=https://data.sec…/CIK….json` failed
"No extractable content" while the same URL found by a topic search read fine via `_non_html_text`."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from app.modules import research_agent as ra
from app.providers.base import ModelResponse, ToolCall

_DOC = json.dumps({"cik": "0000000001", "name": "Widget Holdings", "filings": {"recent": {
    "accessionNumber": ["0000000001-26-000001"], "form": ["10-K"], "filingDate": ["2026-02-01"]}},
    "addresses": {"business": {"street1": "1 Widget Way", "city": "Gizmoville"}}})


@pytest.mark.asyncio
async def test_url_mode_text_is_topic_modes_extraction():
    text = await ra._url_mode_text(_DOC)                              # §17.2930 in the extraction child
    assert text.startswith("JSON document; its fields")
    assert "accessionNumber" in text and "filingDate" in text
    data_file = await ra._url_mode_text("Date|Symbol|ShortVolume\n20261201|WDGT|100\n" * 5)
    assert data_file.startswith("Plain-text file")


@pytest.mark.asyncio
async def test_a_json_url_is_researched_not_failed():
    seen_prompts: list[str] = []

    async def tool_call(*, messages, **_kw):
        seen_prompts.append(messages[-1]["content"])
        return ModelResponse(model="m", success=True, provider="o", tool_calls=[ToolCall(
            id="t", name="record_entries", arguments={"entries": [
                {"title": "Filing form", "content": "The recent filing is a 10-K.",
                 "source": "https://data.widget-filings.test/CIK0000000001.json"}]})])
    with patch.object(ra, "_guard_and_create_session", AsyncMock(return_value=("42", None))), \
         patch.object(ra, "_robots_allowed", AsyncMock(return_value=True)), \
         patch.object(ra, "_fetch_url_bounded", AsyncMock(return_value=_DOC)), \
         patch.object(ra.model_router, "tool_call", AsyncMock(side_effect=tool_call)), \
         patch.object(ra.model_router, "generate", AsyncMock(return_value=ModelResponse(
             model="m", success=True, provider="o", text="title"))), \
         patch.object(ra, "ingest_entries", AsyncMock(return_value={
             "new": 1, "versioned": 0, "rejected": 0, "skipped_hash": 0})), \
         patch.object(ra, "_generate_summary", AsyncMock(return_value="summary text")), \
         patch.object(ra, "_update_session_iteration", AsyncMock()), \
         patch.object(ra, "_finalize_session", AsyncMock()) as fin:
        blobs = [b async for b in ra.run_research("https://data.widget-filings.test/CIK0000000001.json",
                                                  depth="medium")]
    assert any("event: research_complete" in b for b in blobs), blobs[-3:]
    assert fin.await_args.args[1] == "completed"
    assert any("accessionNumber" in p for p in seen_prompts)
