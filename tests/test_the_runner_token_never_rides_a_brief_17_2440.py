"""§17.2440 — a runner recipe's brief names the registered token, never carries it; the engine fills it for the operator.

Before: `known_facts_block` wrote the X-Runner-Token (read + allow-listed root writes on the Proxmox host) into the
brief, which went to the refinement/planning models (cloud included), jobs.input_text/refined_brief and llm_traces.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import assist_placeholders as ap
from app.modules import engine_setup as es

TOKEN = "7f3c9a1e5b2d4f6a8c0e1b3d5f7a9c2e4b6d8f0a1c3e5b7d"


def _db():
    db = MagicMock()
    row = MagicMock()
    row.mappings.return_value.first.return_value = {"metadata": {"environment": {}}}
    row.first.return_value = None
    db.execute = AsyncMock(return_value=row)
    return db


@pytest.mark.asyncio
@pytest.mark.parametrize("rid", ["local_runner", "runner_writes", "runner_secrets"])
async def test_no_runner_brief_carries_the_token(rid):
    with patch.object(es, "_registered_runner_token", new=AsyncMock(return_value=TOKEN)), \
         patch.object(es, "_plan_write_prefixes", new=AsyncMock(return_value=["qm set"])):
        out = await es.known_facts_block(_db(), es.BY_ID[rid])
    assert TOKEN not in out and es.RUNNER_TOKEN_PLACEHOLDER in out


@pytest.mark.asyncio
async def test_the_engine_fills_the_token_where_the_operator_reads_the_step():
    text = "python3 /tmp/local_runner_mcp.py --install --port 8790 --token <RUNNER_TOKEN> --write-allow <PREFIX>"
    with patch.object(es, "_registered_runner_token", new=AsyncMock(return_value=TOKEN)), \
         patch.object(ap.model_router, "tool_call", new=AsyncMock()) as model:
        out, applied = await ap.resolve_placeholders(text=text, session_id="s", environment={}, db=MagicMock())
    assert f"--token {TOKEN}" in out and applied["RUNNER_TOKEN"]["source"] == "engine"
    assert "<PREFIX>" in out                                     # anything else is not the engine's to fill
    model.assert_not_awaited()                                   # no facts: the model layer never ran
