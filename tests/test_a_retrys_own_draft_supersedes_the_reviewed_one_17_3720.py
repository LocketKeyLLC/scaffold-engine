"""§17.3720 — a retry carrying its own refused draft is not also handed the pre-review draft, and the redraw of an
unchanged draft is drawn hotter.

Live (job 62bcf026 T11, 2026-12-26 15:06, llm_traces 19800–19803): each retry was handed its refused draft ("correct
it, do not start over") and then, last in the prompt, the draft from before the operator's review ("Revise THIS draft …
keep everything else as it is"); three draws came back as the same 7,066-char draft, the unchanged-redraft redraw too.
"""
from __future__ import annotations

import inspect
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import decision_pause as dp
from app.modules import execution_agent as xa

STEP = ("Write the CLI entry-point.\n\nOperator review 2026-12-26 of the code: fix these in the CLI, keep everything "
        "else:\n1. Run with no required arguments.")
OLD = "# cli.py\nimport argparse\n"


def _session():
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=MagicMock())
    cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=cm)


@pytest.mark.asyncio
async def test_a_retry_with_its_own_refused_draft_gets_no_reviewed_draft():
    with patch("app.database.async_session", _session()), \
         patch.object(dp, "named_version", AsyncMock(return_value="")), \
         patch.object(dp, "reviewed_draft", AsyncMock(return_value=OLD)) as rd:
        retry = await dp.reviewed_draft_grounding("62bcf026-0bc2-4ade-817f-f0765c48930a", "T11", STEP, superseded=True)
        first = await dp.reviewed_draft_grounding("62bcf026-0bc2-4ade-817f-f0765c48930a", "T11", STEP)
    assert retry == "" and "Revise THIS draft" in first and OLD in first
    assert rd.await_count == 1                              # the retry does not even read it


def test_the_executor_says_superseded_when_it_carries_a_prior_draft():
    src = inspect.getsource(xa.execute_next_node)
    assert 'superseded=bool(node_snapshot.get("prior_draft"))' in src


@pytest.mark.asyncio
async def test_the_redraw_of_an_unchanged_draft_is_hotter():
    draft = "```python\n# cli.py\nimport sys\n```"
    regen = AsyncMock(return_value=draft.replace("sys", "os"))
    await xa._redraw_if_unchanged(draft, tool="CodeGen", node_snapshot={"prior_draft": draft}, regen=regen,
                                  node_key="T11")
    assert regen.await_args.kwargs["temperature"] == xa._UNCHANGED_TEMPERATURE > 0.7


def test_the_regen_takes_a_temperature():
    src = inspect.getsource(xa.execute_next_node)
    assert "async def _regen_node(notice: str, temperature: float = 0.7) -> str:" in src
    assert "temperature=temperature, max_tokens=_gen_budget," in src
