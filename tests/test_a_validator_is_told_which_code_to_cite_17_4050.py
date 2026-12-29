"""§17.4050 — the executor sends a checking step the blocks `_check_step_blocks` returns (the code steps it must cite,
§17.4050, beside the lab's pages, §17.2005). The block itself is tested against the test database in
tests/integration/test_a_validator_is_told_which_code_to_cite_17_4050_db.py; this reads the messages the model is sent.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.execution_verify import cited_code_block
from tests.conftest import mock_session

T15 = {"id": "node-15", "node_key": "T15", "title": "Validate deliverables coherence", "tool": "LLM",
       "node_type": "checkpoint", "prompt_template": "Check the deliverables agree.", "domain": None,
       "depends_on": ["T13", "T14"], "assigned_model": None, "retry_count": 0, "last_verification_reason": None}
SENTINEL = "\n\nCODE STEPS THIS CHECK MUST CITE -- cite each of these steps by its key ...: T11 (Implement CLI entry-point)."


@pytest.mark.asyncio
async def test_the_executor_sends_the_check_step_blocks():
    import app.modules.execution_agent as xa
    db = mock_session(); db.commit = AsyncMock()
    rows = MagicMock(); rows.mappings.return_value.all.return_value = []; rows.fetchall.return_value = []
    db.execute = AsyncMock(return_value=rows)
    sess = MagicMock(); sess.return_value.__aenter__ = AsyncMock(return_value=db)
    sess.return_value.__aexit__ = AsyncMock(return_value=False)
    sent: list[str] = []

    async def chat(messages, **kw):
        sent.append("\n".join(str(m.get("content") or "") for m in messages))
        return SimpleNamespace(text="- CLI: MET — T11 defines run/score/report.", success=True, model="m", error=None,
                               tool_calls=None, fallback_used=False, prompt_tokens=1, completion_tokens=1, retries=0)
    blocks = AsyncMock(return_value=SENTINEL)
    with patch.object(xa.settings, "execution_optimize_enabled", False), \
         patch.object(xa.settings, "best_of_n_enabled", False), \
         patch.object(xa.settings, "node_token_streaming_enabled", False), \
         patch("app.modules.execution_agent.async_session", sess), \
         patch("app.modules.execution_agent._get_job", AsyncMock(return_value={"id": "job-1", "status": "running",
                                                                              "refined_brief": {"description": "x"}})), \
         patch("app.modules.execution_agent._get_next_node", AsyncMock(return_value=dict(T15))), \
         patch("app.modules.execution_agent._fetch_upstream_outputs", new=AsyncMock(return_value={})), \
         patch("app.modules.execution_agent.fetch_upstream_flagged", new=AsyncMock(return_value=set())), \
         patch("app.modules.execution_agent._fetch_rag_context", new=AsyncMock(return_value="")), \
         patch("app.modules.execution_agent._check_step_blocks", new=blocks), \
         patch("app.modules.execution_agent.model_router.chat", new=chat), \
         patch("app.modules.execution_agent._verify_output", new=AsyncMock(return_value=("pass", "ok", 0.9))), \
         patch("app.modules.execution_agent._set_node_status", new=AsyncMock()), \
         patch("app.modules.execution_agent._log_execution", new=AsyncMock()):
        await xa.execute_next_node("job-1")
    assert blocks.await_args.args[2]["node_type"] == "checkpoint"
    assert sent and SENTINEL.strip() in sent[0]


@pytest.mark.asyncio
async def test_a_step_that_is_not_a_check_reads_nothing_from_the_database():
    db = MagicMock(); db.execute = AsyncMock()
    assert await cited_code_block(db, "job-1", {"node_key": "T14", "title": "Write run instructions", "tool": "LLM",
                                               "node_type": "task"}) == ""
    db.execute.assert_not_awaited()
