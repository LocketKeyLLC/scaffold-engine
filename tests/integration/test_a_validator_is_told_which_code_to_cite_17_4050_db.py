"""§17.4050 — a validation step is told, in its prompt, which code steps the §17.377 citation guard will hold it to.

Live (job 62bcf026 T15 "Validate deliverables coherence", 2026-12-28, every rerun): the first attempt was refused
"missing=['T11']" -- its prompt never said which steps to cite -- and the retry, told, cited it. The job's shape is
seeded in the test database: T11 code, T13/T14 documents built on it, T15 the check on T13 and T14.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.execution_agent import _check_step_blocks

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


async def _seed(job_id: str) -> None:
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool) VALUES "
            "(:j, 'T9', 'Implement benchmark harness', 'task', 'done', '{}', 1, 'CodeGen'), "
            "(:j, 'T11', 'Implement CLI entry-point', 'task', 'done', '{T9}', 2, 'CodeGen'), "
            "(:j, 'T12', 'Smoke test', 'task', 'skipped', '{T11}', 3, 'Shell'), "
            "(:j, 'T13', 'Record smoke-test in design doc', 'task', 'done', '{T12}', 4, 'LLM'), "
            "(:j, 'T14', 'Write run instructions', 'task', 'done', '{T11,T13}', 5, 'LLM'), "
            "(:j, 'T15', 'Validate deliverables coherence', 'checkpoint', 'pending', '{T13,T14}', 6, 'LLM')"),
            {"j": job_id})
        await db.commit()


@pytest.mark.asyncio
async def test_the_live_check_is_told_to_cite_t11_and_a_writing_step_is_told_nothing(insert_job):
    jid = await insert_job(status="running")
    await _seed(jid)
    async with async_session() as db:
        t15 = await _check_step_blocks(db, jid, {"node_key": "T15", "title": "Validate deliverables coherence",
                                                 "tool": "LLM", "node_type": "checkpoint"})
        t14 = await _check_step_blocks(db, jid, {"node_key": "T14", "title": "Write run instructions",
                                                 "tool": "LLM", "node_type": "task"})
    assert "CODE STEPS THIS CHECK MUST CITE" in t15 and "T11 (Implement CLI entry-point)" in t15
    assert "this list is not the scope of the check: walk every requirement" in t15      # §17.4051
    assert "T9 (" not in t15                                   # the nearest code only (§17.1755): T11 builds on T9
    assert "CODE STEPS THIS CHECK MUST CITE" not in t14
