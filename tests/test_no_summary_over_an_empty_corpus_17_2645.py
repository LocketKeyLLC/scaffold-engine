"""§17.2645 — `_generate_summary` itself refuses to summarize an empty corpus (rag-12).

The §17.812 guard lived in run_research only; resume_research (and any future caller) asked the model to "summarize"
zero entries — training-data recall stored as a completed research summary."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.modules import research_agent as ra
from app.modules.research_state import ResearchState
from app.providers.base import ModelResponse


@pytest.mark.asyncio
@pytest.mark.parametrize("cite", [False, True])
async def test_an_empty_corpus_gets_the_honest_stub_and_no_model_call(cite):
    gen = AsyncMock(return_value=ModelResponse(model="m", success=True, provider="o",
                                               text="Svelte is a component framework..."))
    with patch.object(ra.settings, "citation_faithfulness_check_enabled", cite), \
         patch.object(ra.model_router, "generate", gen):
        out = await ra._generate_summary(ResearchState(topic="kubernetes ingress"))
    assert out == ra.NO_SOURCES_SUMMARY
    gen.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_corpus_with_entries_is_still_summarized():
    st = ResearchState(topic="widget daemon")
    st.all_entries = [{"title": "a", "content": "The widget daemon reads widget.conf.", "facet": "f",
                       "source": "https://docs.widget-project.test/a", "confidence_score": 0.8}]
    gen = AsyncMock(return_value=ModelResponse(model="m", success=True, provider="o",
                                               text="The daemon reads widget.conf."))
    with patch.object(ra.settings, "citation_faithfulness_check_enabled", False), \
         patch.object(ra.model_router, "generate", gen), \
         patch.object(ra, "_generate_options", AsyncMock(return_value=None)):
        out = await ra._generate_summary(st)
    gen.assert_awaited()
    assert out.startswith("The daemon reads widget.conf.")
