"""§17.4020 — the job's deliverable step is told, in the prompt it actually runs on, to place the finished files and
documents with `<<file …>>` / `<<step …>>` lines.

Live (job 62bcf026 T16, 2026-12-28): `execute_next_node` built the prompt from a node snapshot with no tool, no
deliverable flags and no dependencies, so `wants_files` and `formats_what_came_before` returned nothing and §17.3820's
instruction never reached a deliverable prompt (every package log since: `placed=[]`, all added at the end). T16 copied
the design document and the program into its reply; two of three attempts stopped at the 16,384-token limit (58,500
chars) and were refused. The §17.3820/§17.3860 tests called `formats_what_came_before` with a hand-built step carrying
`depends_on` -- a shape production never passed. These tests read the messages the model is sent.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.package_files import INSTRUCTION
from tests.conftest import mock_session

T16 = {"id": "node-16", "node_key": "T16", "title": "Emit final deliverable package", "tool": "LLM", "node_type": "task",
       "prompt_template": ("Assemble the user-facing final artifact: the approved design document, the self-contained "
                           "program, the benchmark harness, and the plain-language run instructions."),
       "domain": None, "depends_on": ["T15"], "assigned_model": None, "retry_count": 0,
       "last_verification_reason": None, "is_output_node": True, "is_deliverable": True}
T14 = {**T16, "id": "node-14", "node_key": "T14", "title": "Write run instructions", "is_output_node": False,
       "is_deliverable": False, "depends_on": ["T11", "T13"],
       "prompt_template": "Write the plain-language run instructions for the operator."}


async def _prompt_sent(node: dict) -> str:
    import app.modules.execution_agent as xa
    db = mock_session(); db.commit = AsyncMock()
    rows = MagicMock(); rows.mappings.return_value.all.return_value = []; rows.fetchall.return_value = []
    db.execute = AsyncMock(return_value=rows)
    sess = MagicMock(); sess.return_value.__aenter__ = AsyncMock(return_value=db)
    sess.return_value.__aexit__ = AsyncMock(return_value=False)
    job = AsyncMock(return_value={"id": "job-1", "status": "running", "refined_brief": {"description": "A benchmark."}})
    sent: list[str] = []

    async def chat(messages, **kw):
        sent.append("\n".join(str(m.get("content") or "") for m in messages))
        return SimpleNamespace(text="## Package\n\n<<file engine.py>>\n", success=True, model="m", error=None,
                               tool_calls=None, fallback_used=False, prompt_tokens=1, completion_tokens=1, retries=0)
    with patch.object(xa.settings, "execution_optimize_enabled", False), \
         patch.object(xa.settings, "best_of_n_enabled", False), \
         patch.object(xa.settings, "node_token_streaming_enabled", False), \
         patch("app.modules.execution_agent.async_session", sess), \
         patch("app.modules.execution_agent._get_job", job), \
         patch("app.modules.execution_agent._get_next_node", AsyncMock(return_value=dict(node))), \
         patch("app.modules.execution_agent._fetch_upstream_outputs", new=AsyncMock(return_value={})), \
         patch("app.modules.execution_agent.fetch_upstream_flagged", new=AsyncMock(return_value=set())), \
         patch("app.modules.execution_agent._fetch_rag_context", new=AsyncMock(return_value="")), \
         patch("app.modules.execution_agent.model_router.chat", new=chat), \
         patch("app.modules.execution_agent._verify_output", new=AsyncMock(return_value=("pass", "ok", 0.9))), \
         patch("app.modules.execution_agent.with_finished_files", new=AsyncMock(side_effect=lambda o, **k: o)), \
         patch("app.modules.execution_agent._set_node_status", new=AsyncMock()), \
         patch("app.modules.execution_agent._log_execution", new=AsyncMock()):
        await xa.execute_next_node("job-1")
    assert sent, "the step was never sent to the model"
    return sent[0]


@pytest.mark.asyncio
async def test_the_live_deliverable_step_is_told_to_place_files_and_documents():
    prompt = await _prompt_sent(T16)
    assert INSTRUCTION.strip() in prompt
    assert "`<<file engine.py>>`" in prompt and "`<<step T14>>`" in prompt


@pytest.mark.asyncio
async def test_a_step_that_is_not_the_deliverable_is_not():
    prompt = await _prompt_sent(T14)
    assert "THE PROGRAM FILES ARE THE FINISHED ONES" not in prompt and "<<file" not in prompt


def test_the_instruction_is_said_once_when_the_formats_block_applies_too():
    import app.modules.execution_agent as xa
    with patch.object(xa, "build_base_prompt", return_value="BODY"):
        prompt = xa._build_prompt(dict(T16), {})                 # the hand-built shape, depends_on included
    assert prompt.count("THE PROGRAM FILES ARE THE FINISHED ONES") == 1
