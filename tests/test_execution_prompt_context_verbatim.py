"""§17.1042 — the prompt optimizer may rewrite the TASK only; upstream outputs
and grounding blocks are attached verbatim around it.

Live (parallel run 2e74196b, optimizer on by default): the "minimum tokens"
rewrite of the whole assembled prompt dropped the mandatory upstream block and
the dated sources — the report node wrote "upstream outputs were not present"
and the validator graded a report it never saw. Serial runs with
skip_optimize had the block; every Run-tab run did not.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.execution_agent  # noqa: F401 — load-bearing (real app.database)

pytestmark = pytest.mark.asyncio


def _session(db):
    f = MagicMock()
    f.return_value.__aenter__ = AsyncMock(return_value=db)
    f.return_value.__aexit__ = AsyncMock(return_value=False)
    return f


async def _run(optimize_enabled: bool, retry: dict | None = None, *, task: str = "Write the analysis from T1's findings.",
               preserved: bool = True, min_words: int = 0):
    from app.modules import execution_agent as xa
    db = AsyncMock(); db.execute = AsyncMock(); db.commit = AsyncMock()
    job = AsyncMock(return_value={"id": "job-1", "status": "running",
                                  "refined_brief": {"description": "Project P", "goals": ["G"]}})
    node = AsyncMock(return_value={
        "id": "node-2", "node_key": "T2", "title": "Write the analysis", "tool": "LLM",  # not a format step: §17.1567 skips the optimizer for those
        "prompt_template": task, "domain": None,
        "depends_on": ["T1"], "assigned_model": None, "retry_count": 0,
        "last_verification_reason": None, **(retry or {})})
    captured = {}

    async def chat(messages, **kw):
        captured["prompt"] = messages[-1]["content"]
        raise RuntimeError("stop after assembly")
    opt = AsyncMock(return_value=SimpleNamespace(
        optimized_prompt="OPTIMIZED-TASK-BODY", token_count_before=50, token_count_after=5,
        intent_preserved=preserved))
    set_status = AsyncMock()
    with patch.object(xa.settings, "execution_optimize_enabled", optimize_enabled), \
         patch.object(xa, "OPTIMIZE_MIN_WORDS", min_words), \
         patch.object(xa.settings, "best_of_n_enabled", False), \
         patch.object(xa.settings, "node_token_streaming_enabled", False), \
         patch("app.modules.execution_agent.async_session", _session(db)), \
         patch("app.modules.execution_agent._get_job", job), \
         patch("app.modules.execution_agent._get_next_node", node), \
         patch("app.modules.execution_agent._fetch_upstream_outputs",
               new=AsyncMock(return_value={"T1": ("UPSTREAM-FINDINGS-ALPHA", 0.9)})), \
         patch("app.modules.execution_agent.fetch_upstream_flagged", new=AsyncMock(return_value=set())), \
         patch("app.modules.execution_agent._fetch_rag_context", new=AsyncMock(return_value="GROUND-TRUTH-BETA")), \
         patch("app.modules.execution_agent.optimize_prompt", new=opt), \
         patch("app.modules.execution_agent.model_router.chat", new=chat), \
         patch("app.modules.execution_agent._set_node_status", new=set_status), \
         patch("app.modules.execution_agent._log_execution", new=AsyncMock()):
        await xa.execute_next_node("job-1")
    return captured["prompt"], opt, set_status


async def test_the_optimizer_sees_only_the_task_and_context_is_reattached_verbatim():
    prompt, opt, set_status = await _run(optimize_enabled=True)
    sent = opt.call_args.kwargs["prompt"]
    assert "UPSTREAM-FINDINGS-ALPHA" not in sent and "GROUND-TRUTH-BETA" not in sent
    assert "Write the analysis from T1's findings." in sent
    assert prompt.startswith("## Upstream Node Outputs")
    assert "UPSTREAM-FINDINGS-ALPHA" in prompt
    assert prompt.index("UPSTREAM-FINDINGS-ALPHA") < prompt.index("OPTIMIZED-TASK-BODY") < prompt.index("GROUND-TRUTH-BETA")
    # the persisted exec prompt is the same assembled text
    assert set_status.call_args.kwargs.get("optimized_prompt") == prompt


async def test_with_the_optimizer_off_the_raw_assembly_is_unchanged():
    prompt, opt, _ = await _run(optimize_enabled=False)
    assert not opt.called
    assert prompt.startswith("## Upstream Node Outputs")
    # §17.2163 — the KB ground truth closes the prompt, fenced as untrusted data
    assert "Write the analysis from T1's findings." in prompt
    assert prompt.rstrip().endswith(">>>") and "\nGROUND-TRUTH-BETA\nUNTRUSTED-" in prompt


async def test_a_retrys_refusal_reaches_the_model_verbatim_and_never_the_optimizer():
    """§17.1845 — live (5b4880c0 T6U10): "`tests/...:28` deletes from `signal`, an append-only table ... Drop it" went
    into the optimizer and came out "Never issue DELETE statements against append-only tables"; four attempts in a
    row were refused for the same deletes."""
    why = "`tests/test_x.py:28` deletes from `signal`, an append-only table: ... Drop it"
    prompt, opt, _ = await _run(optimize_enabled=True, retry={"retry_count": 1, "last_verification_reason": why})
    sent = opt.call_args.kwargs["prompt"]
    assert why not in sent and "Reviewer feedback" not in sent
    assert "Write the analysis from T1's findings." in sent
    assert f"The previous attempt was rejected by the verifier. Reason:\n  {why}" in prompt
    assert prompt.index("Reviewer feedback") < prompt.index("OPTIMIZED-TASK-BODY")


# ── §17.2581 — the rewrite is verified; constraints stay verbatim; a short task is not rewritten ──

async def test_the_rewrite_is_verified_and_a_failed_verification_sends_the_raw_task():
    prompt, opt, _ = await _run(optimize_enabled=True, preserved=False)
    assert opt.call_args.kwargs["skip_verify"] is False          # execute's own skip_verify (default off) reaches it
    assert "OPTIMIZED-TASK-BODY" not in prompt and "Write the analysis from T1's findings." in prompt


async def test_constraint_lines_stay_verbatim_and_never_reach_the_rewrite():
    task = ("Write the analysis from T1's findings.\nNever issue DELETE against the signal table.\n"
            "Only read the files under data/.\nExplain the three trends in depth.")
    prompt, opt, _ = await _run(optimize_enabled=True, task=task)
    sent = opt.call_args.kwargs["prompt"]
    assert "Never issue DELETE" not in sent and "Only read the files" not in sent
    assert "Explain the three trends" in sent
    assert "Never issue DELETE against the signal table.\nOnly read the files under data/." in prompt
    assert prompt.index("Never issue DELETE") < prompt.index("OPTIMIZED-TASK-BODY")


async def test_a_short_task_is_sent_as_written():
    prompt, opt, _ = await _run(optimize_enabled=True, min_words=40)
    assert not opt.called and "Write the analysis from T1's findings." in prompt
