"""§17.4100 — on real rows: a finished importer of a changed interface is reset; an unchanged interface, a text step,
or a step that did not finish leaves it alone."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.stale_importers import reopen_stale_importers

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

F = json.loads((Path(__file__).parent.parent / "fixtures" / "t9_t11_interfaces_2026_12_31.json").read_text())


async def _seed(job_id: str, t9_before: str, t11_tool: str = "CodeGen") -> None:
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool, "
            "output_text, completed_at) VALUES "
            "(:j, 'T9', 'Implement benchmark harness', 'task', 'done', '{}', 1, 'CodeGen', :t9, NOW()), "
            "(:j, 'T11', 'Implement CLI entry-point', 'task', 'done', '{T9}', 2, :tool, :t11, "
            " NOW() - interval '2 days')"),
            {"j": job_id, "t9": F["t9_now"], "t11": F["t11"], "tool": t11_tool})
        await db.execute(text(
            "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by, created_at) VALUES "
            "(:j, 'T9', 'reset', CAST(:b AS jsonb), '{\"status\": \"pending\", \"cascade\": []}', 'operator', "
            " NOW() - interval '1 day')"),
            {"j": job_id, "b": json.dumps({"status": "done", "output_text": t9_before})})
        await db.commit()


async def _status(job_id: str) -> str:
    async with async_session() as db:
        return (await db.execute(text("SELECT status FROM dag_nodes WHERE job_id = :j AND node_key = 'T11'"),
                                 {"j": job_id})).scalar()


@pytest.mark.asyncio
async def test_t11_is_reopened_when_t9_changes_what_it_imports(insert_job):
    jid = await insert_job(status="running")
    await _seed(jid, F["t9_then"])
    async with async_session() as db:
        assert await reopen_stale_importers(db, jid, "T9", tool="CodeGen", status="done") == ["T11"]
        await db.commit()                          # the settling step's own commit carries the reset
    assert await _status(jid) == "pending"
    async with async_session() as db:
        by = (await db.execute(text(
            "SELECT edited_by FROM dag_node_edits WHERE job_id = :j AND node_key = 'T11' AND op = 'reset' "
            "ORDER BY id DESC LIMIT 1"), {"j": jid})).scalar()
    assert by == "engine:interface_changed"


@pytest.mark.asyncio
async def test_the_same_interface_leaves_it_done(insert_job):
    jid = await insert_job(status="running")
    await _seed(jid, F["t9_now"])
    async with async_session() as db:
        assert await reopen_stale_importers(db, jid, "T9", tool="CodeGen", status="done") == []
        await db.commit()
    assert await _status(jid) == "done"


@pytest.mark.asyncio
async def test_a_text_step_or_an_unfinished_one_is_left_alone(insert_job):
    jid = await insert_job(status="running")
    await _seed(jid, F["t9_then"], t11_tool="LLM")
    async with async_session() as db:
        assert await reopen_stale_importers(db, jid, "T9", tool="CodeGen", status="done") == []
        assert await reopen_stale_importers(db, jid, "T9", tool="CodeGen", status="failed") == []
        await db.commit()
    assert await _status(jid) == "done"


@pytest.mark.asyncio
async def test_a_failed_check_leaves_the_session_usable(insert_job):
    """The check runs under a savepoint on the settling step's session: a failure inside does not abort it."""
    from unittest.mock import patch
    jid = await insert_job(status="running")
    await _seed(jid, F["t9_then"])
    async with async_session() as db:
        with patch("app.modules.stale_importers.changed_names", side_effect=RuntimeError("boom")):
            assert await reopen_stale_importers(db, jid, "T9", tool="CodeGen", status="done") == []
        assert (await db.execute(text("SELECT 1"))).scalar() == 1
        await db.commit()
    assert await _status(jid) == "done"
