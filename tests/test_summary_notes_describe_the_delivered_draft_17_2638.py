"""§17.2638 — after the low-citation regeneration keeps the second draft, the CoVe and faithfulness notes describe
the delivered draft, not the discarded one (rag-7).

CoVe and the B1 faithfulness score ran before the regeneration; when the second draft was kept, the summary still
said "Chain-of-Verification: revised…" (the delivered draft was never revised) and "Faithfulness: X" (scored on the
discarded draft). The CoVe and faithfulness modules are stubbed at their LLM boundary; the research_agent wiring
(`_maybe_cove_revise`, `_maybe_score_faithfulness`, `_finalize_summary_text`) is real."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.modules import research_agent as ra
from app.providers.base import ModelResponse
from tests.test_research_tierc_17_2216 import _cf, _cite_state


async def _summary(second_score: float):
    st = _cite_state()
    gen = AsyncMock(side_effect=[
        ModelResponse(model="m", success=True, provider="o", text="First draft [1] [2]."),
        ModelResponse(model="m", success=True, provider="o", text="Second draft [1]."),
    ])
    cove = AsyncMock(side_effect=lambda text, *_a, **_k: {
        "revised": text.replace("First draft", "First draft revised"), "changed": True, "questions": [1, 2, 3]})
    scored: list[str] = []

    async def faith(text, *_a, **_k):
        scored.append(text)
        return {"score": 0.4 if "First" in text else 0.95, "supported": 1, "total": 2}
    with patch.object(ra.settings, "citation_faithfulness_check_enabled", True), \
         patch.object(ra.settings, "cove_check_enabled", True), \
         patch.object(ra.settings, "faithfulness_check_enabled", True), \
         patch.object(ra.settings, "research_citation_regen_below", 0.7), \
         patch.object(ra.model_router, "generate", gen), \
         patch.object(ra, "_maybe_score_citation_faithfulness", AsyncMock(side_effect=[_cf(0.6), _cf(second_score)])), \
         patch("app.modules.cove.cove_revise", cove), \
         patch("app.modules.faithfulness.score_faithfulness", AsyncMock(side_effect=faith)), \
         patch.object(ra, "_generate_options", AsyncMock(return_value=None)):
        out = await ra._generate_summary(st)
    return st, out, scored


@pytest.mark.asyncio
async def test_a_kept_second_draft_drops_the_cove_note_and_is_rescored():
    st, out, scored = await _summary(0.9)
    assert "Second draft" in out
    assert "Chain-of-Verification" not in out and st.cove is None
    assert scored[-1] == "Second draft [1]." and st.faithfulness["score"] == 0.95
    assert "_Faithfulness: 0.95" in out


@pytest.mark.asyncio
async def test_a_kept_first_draft_keeps_its_notes():
    st, out, scored = await _summary(0.5)
    assert "First draft revised" in out
    assert "Chain-of-Verification: revised after 3" in out
    assert scored == ["First draft revised [1] [2]."] and "_Faithfulness: 0.40" in out
