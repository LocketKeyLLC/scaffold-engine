"""§17.2572 — regenerate_subgraph rewrites only steps nobody holds (not running, not skipped) and records each
rewrite's pre-image in dag_node_edits (it rewrote every affected node, running and skipped included, with no row)."""
from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text


@pytest.mark.integration
async def test_regen_skips_running_and_skipped_and_keeps_the_pre_image(monkeypatch):
    from app.database import async_session
    from app.modules import dag_generator as dg
    monkeypatch.setattr(dg.settings, "assist_replan_regen_enabled", True)
    jid = str(uuid.uuid4())
    payload = {"updates": [{"node_key": k, "new_template": f"new {k}"} for k in ("T2", "T3", "T4")]}
    resp = MagicMock(success=True, text=json.dumps(payload), error=None)
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
            await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, status, prompt_template, execution_order) VALUES "
                "(:j, 'T1', 'root', 'done', 'r', 0), (:j, 'T2', 'a', 'pending', 'old T2', 1), "
                "(:j, 'T3', 'b', 'running', 'old T3', 2), (:j, 'T4', 'c', 'skipped', 'old T4', 3)"), {"j": jid})
            await db.commit()
        async with async_session() as db:
            with patch.object(dg.model_router, "generate", AsyncMock(return_value=resp)):
                out = await dg.regenerate_subgraph(job_id=jid, root_node_key="T1", root_evidence="changed",
                                                   affected_keys=["T2", "T3", "T4"], db=db)
        assert out["regenerated"] == 1
        async with async_session() as db:
            tpl = dict((await db.execute(text("SELECT node_key, prompt_template FROM dag_nodes WHERE job_id = :j"),
                                         {"j": jid})).all())
            edits = (await db.execute(text(
                "SELECT node_key, op, before FROM dag_node_edits WHERE job_id = :j"), {"j": jid})).all()
        assert tpl == {"T1": "r", "T2": "new T2", "T3": "old T3", "T4": "old T4"}
        assert len(edits) == 1 and edits[0][0] == "T2" and edits[0][1] == "regen"
        before = edits[0][2] if isinstance(edits[0][2], dict) else json.loads(edits[0][2])
        assert before == {"prompt_template": "old T2"}
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM dag_node_edits WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()
