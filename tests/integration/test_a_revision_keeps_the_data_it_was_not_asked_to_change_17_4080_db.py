"""§17.4080 — the guard on real rows: the version it revises and the ask are read from the step's edit history, and
a revision written on other inputs is left as drawn."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.revision_guard import keep_unasked

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

BASE = "```python\n# m.py\nROWS = [1, 2, 3]\n\ndef score():\n    return 1\n```\n"
NEW = "```python\n# m.py\nROWS = [1, 2, 4]\n\ndef score():\n    return 2\n```\n"


async def _seed(job_id: str, inputs: str, ask: bool = True) -> None:
    async with async_session() as db:
        nid = (await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool, "
            "prompt_template) VALUES (:j, 'T9', 'Harness', 'task', 'running', '{}', 1, 'CodeGen', 'Write m.') "
            "RETURNING id"), {"j": job_id})).scalar()
        await db.execute(text(
            "INSERT INTO execution_logs (job_id, node_id, log_level, message, details, created_at) "
            "VALUES (:j, :n, 'info', 'Node ''Harness'' -> done', CAST(:d AS jsonb), NOW() - interval '1 hour')"),
            {"j": job_id, "n": nid, "d": json.dumps({"inputs": inputs})})
        await db.execute(text(
            "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by) VALUES "
            "(:j, 'T9', 'reset', CAST(:b AS jsonb), '{\"status\": \"pending\"}', 'operator')"),
            {"j": job_id, "b": json.dumps({"status": "done", "output_text": BASE})})
        if ask:
            await db.execute(text(
                "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by) VALUES "
                "(:j, 'T9', 'edit', '{\"prompt_template\": \"Write m.\"}', "
                "'{\"prompt_template\": \"Write m.\\n\\nReview: make score() return 2.\"}', 'operator')"),
                {"j": job_id})
        await db.commit()


@pytest.mark.asyncio
async def test_same_inputs_the_unasked_data_is_restored(insert_job):
    jid = await insert_job(status="running")
    await _seed(jid, "abc")
    out = await keep_unasked(NEW, tool="CodeGen", node_snapshot={"inputs_sig": "abc"}, job_id=jid, node_key="T9")
    assert "ROWS = [1, 2, 3]" in out and "return 2" in out


@pytest.mark.asyncio
async def test_other_inputs_the_draft_stands(insert_job):
    jid = await insert_job(status="running")
    await _seed(jid, "abc")
    out = await keep_unasked(NEW, tool="CodeGen", node_snapshot={"inputs_sig": "xyz"}, job_id=jid, node_key="T9")
    assert out == NEW


@pytest.mark.asyncio
async def test_a_retry_with_its_refused_draft_stands(insert_job):
    jid = await insert_job(status="running")
    await _seed(jid, "abc")
    out = await keep_unasked(NEW, tool="CodeGen", node_snapshot={"inputs_sig": "abc", "prior_draft": NEW},
                             job_id=jid, node_key="T9")
    assert out == NEW


@pytest.mark.asyncio
async def test_the_draft_leaving_generation_is_guarded(insert_job):
    """The executor's own exit from generation carries the guard (`_redraw_if_unchanged`)."""
    from app.modules.execution_agent import _redraw_if_unchanged
    jid = await insert_job(status="running")
    await _seed(jid, "abc")

    async def _no_regen(*_a, **_k):
        raise AssertionError("not a retry: nothing is redrawn")

    out = await _redraw_if_unchanged(NEW, tool="CodeGen", node_snapshot={"inputs_sig": "abc"}, regen=_no_regen,
                                     node_key="T9", job_id=jid)
    assert "ROWS = [1, 2, 3]" in out and "return 2" in out


@pytest.mark.asyncio
async def test_a_rerun_with_no_ask_stands(insert_job):
    jid = await insert_job(status="running")
    await _seed(jid, "abc", ask=False)
    out = await keep_unasked(NEW, tool="CodeGen", node_snapshot={"inputs_sig": "abc"}, job_id=jid, node_key="T9")
    assert out == NEW


@pytest.mark.asyncio
async def test_the_version_the_operator_named_is_the_base(insert_job):
    """A reset naming a finished version (`base_edit`, §17.3810): that version is what the revision keeps from."""
    jid = await insert_job(status="running")
    await _seed(jid, "abc")
    later = BASE.replace("[1, 2, 3]", "[9, 9, 9]")
    async with async_session() as db:
        first = (await db.execute(text(
            "SELECT id FROM dag_node_edits WHERE job_id = :j AND op = 'reset' ORDER BY id LIMIT 1"), {"j": jid})).scalar()
        await db.execute(text(
            "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by) VALUES "
            "(:j, 'T9', 'reset', CAST(:b AS jsonb), CAST(:a AS jsonb), 'operator')"),
            {"j": jid, "b": json.dumps({"status": "done", "output_text": later}),
             "a": json.dumps({"status": "pending", "cascade": [], "base_edit": first})})
        await db.commit()
    out = await keep_unasked(NEW, tool="CodeGen", node_snapshot={"inputs_sig": "abc"}, job_id=jid, node_key="T9")
    assert "ROWS = [1, 2, 3]" in out
