"""§17.4021 — a step claimed for execution carries whether it is the job's deliverable, on both claim paths, so the
prompt it runs on (§17.4020) is told to place the finished files and documents.

Live (job 62bcf026 T16, 2026-12-28 22:33, after §17.4020 deployed): the instruction was still absent from both
attempts' prompts and the first stopped at the 16,384-token limit (56,942 chars) -- `_get_next_node` and
`_claim_ready_nodes_sql` RETURN the claimed row without `is_output_node` / `is_deliverable`, and §17.4020's test had
mocked that row with them. This one claims a real row from the test database.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.execution_agent import _build_prompt, _claim_ready_nodes_sql, _get_next_node, _plan_fields
from app.modules.package_files import INSTRUCTION

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

TASK = ("Assemble the user-facing final artifact: the approved design document, the self-contained program, the "
        "benchmark harness, and the plain-language run instructions.")


async def _seed(job_id: str) -> None:
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool, "
            "prompt_template, is_output_node, is_deliverable) VALUES "
            "(:j, 'T15', 'Validate deliverables coherence', 'task', 'pending', '{}', 1, 'LLM', 'Check.', false, false), "
            "(:j, 'T16', 'Emit final deliverable package', 'task', 'pending', '{T15}', 2, 'LLM', :p, true, true)"),
            {"j": job_id, "p": TASK})
        await db.execute(text("UPDATE dag_nodes SET status = 'done' WHERE job_id = :j AND node_key = 'T15'"),
                         {"j": job_id})
        await db.commit()


def _prompt(row: dict) -> str:
    """The prompt `execute_next_node` builds: the snapshot with the step's plan fields (§17.4020)."""
    snap = {k: row.get(k) for k in ("node_key", "title", "prompt_template", "description", "node_type", "domain")}
    snap["plan"] = _plan_fields(row, row.get("tool"))
    return _build_prompt(snap, {"description": "A benchmark."})


@pytest.mark.asyncio
async def test_the_serial_claim_carries_the_flags_and_the_prompt_the_instruction(insert_job):
    jid = await insert_job(status="running")
    await _seed(jid)
    async with async_session() as db:
        row = await _get_next_node(db, jid)
    assert row and row["node_key"] == "T16" and row["is_output_node"] is True and row["is_deliverable"] is True
    assert INSTRUCTION.strip() in _prompt(row)


@pytest.mark.asyncio
async def test_the_parallel_claim_carries_them_too(insert_job):
    jid = await insert_job(status="running")
    await _seed(jid)
    async with async_session() as db:
        rows = await _claim_ready_nodes_sql(db, jid, 4)
    assert [r["node_key"] for r in rows] == ["T16"]
    assert rows[0]["is_output_node"] is True and rows[0]["is_deliverable"] is True
    assert INSTRUCTION.strip() in _prompt(rows[0])
