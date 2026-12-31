"""§17.4070 — the recheck on a real row: the evidence narrows, the pre-image is recorded, and the step's text,
status and downstream are untouched. A running step is refused."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.node_editor import recheck_evidence

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

TEXT = "The tested settings are cut-offs 0 / 0.05 / 0.10 / 0.25 on sshpass 1.10."
EV = {"checked": True, "plan_only": ["0.05", "1.10"], "unsupported": [], "regenerated": False,
      "footer": "\n\n---\nℹ️ **From the plan, not yet confirmed on your system** — `0.05` (version), `1.10` "
                "(version). If any of these is not what your system actually shows, tell me."}


async def _seed(job_id: str, status: str = "done") -> None:
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool, "
            "output_text, evidence) VALUES "
            "(:j, 'T2', 'Write design', 'task', :s, '{}', 1, 'LLM', :t, CAST(:ev AS jsonb)), "
            "(:j, 'T3', 'Next', 'task', 'done', '{T2}', 2, 'LLM', 'downstream', NULL)"),
            {"j": job_id, "s": status, "t": TEXT, "ev": json.dumps(EV)})
        await db.commit()


@pytest.mark.asyncio
async def test_the_recheck_narrows_and_touches_nothing_else(insert_job):
    jid = await insert_job(status="completed")
    await _seed(jid)
    async with async_session() as db:
        out = await recheck_evidence(jid, "T2", edited_by="operator", db=db)
    assert out["dropped"] == ["0.05"] and out["plan_only"] == ["1.10"] and "`1.10` (version)." in out["footer"]
    async with async_session() as db:
        rows = {r["node_key"]: r for r in (await db.execute(text(
            "SELECT node_key, status, output_text, evidence FROM dag_nodes WHERE job_id = :j"),
            {"j": jid})).mappings()}
        edit = (await db.execute(text(
            "SELECT op, before, after FROM dag_node_edits WHERE job_id = :j AND node_key = 'T2'"),
            {"j": jid})).mappings().one()
    assert rows["T2"]["status"] == "done" and rows["T2"]["output_text"] == TEXT
    assert rows["T2"]["evidence"]["plan_only"] == ["1.10"] and "0.05" not in rows["T2"]["evidence"]["footer"]
    assert rows["T3"]["status"] == "done" and rows["T3"]["output_text"] == "downstream"
    assert edit["op"] == "recheck_evidence" and edit["before"]["evidence"]["plan_only"] == ["0.05", "1.10"]


@pytest.mark.asyncio
async def test_a_running_step_is_refused(insert_job):
    jid = await insert_job(status="running")
    await _seed(jid, status="running")
    async with async_session() as db:
        out = await recheck_evidence(jid, "T2", edited_by="operator", db=db)
    assert out["http_status"] == 409
