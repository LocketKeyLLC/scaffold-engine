"""§17.4120 — on real rows: the lines of the step's text new since the version a rerun revises, found from the reset
pre-images and the edits; a byte-identical rerun is the same version; a named version is read from where it stood."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.decision_pause import review_changed_lines

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

F = json.loads((Path(__file__).parent.parent / "fixtures" / "t9_review_reworded_2027_01_01.json").read_text())
NEW = "2. T5 defines the expected `forced` from the rules alone"


async def _rows(job_id: str, rows: list[tuple]) -> list[int]:
    """rows: (op, before, after, created 'N hours ago'); returns their ids."""
    ids = []
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool, "
            "prompt_template) VALUES (:j, 'T9', 'Implement benchmark harness', 'task', 'pending', '{}', 1, 'CodeGen', "
            ":pt)"), {"j": job_id, "pt": F["after"]})
        for op, before, after, hours in rows:
            ids.append((await db.execute(text(
                "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by, created_at) VALUES "
                "(:j, 'T9', :op, CAST(:b AS jsonb), CAST(:a AS jsonb), 'operator', NOW() - make_interval(hours => :h)) "
                "RETURNING id"), {"j": job_id, "op": op, "b": json.dumps(before), "a": json.dumps(after),
                                  "h": hours})).scalar())
        await db.commit()
    return ids


def _done(output: str, hours_ago: int) -> dict:
    from datetime import datetime, timedelta, timezone
    return {"status": "done", "output_text": output,
            "completed_at": (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()}


EDIT = ("edit", {"prompt_template": F["before"]}, {"prompt_template": F["after"]}, 10)


@pytest.mark.asyncio
async def test_the_reworded_line_since_the_draft(insert_job):
    jid = await insert_job(status="running")
    await _rows(jid, [("reset", _done("harness v1", 20), {"status": "pending"}, 10), EDIT])
    fresh = await review_changed_lines(jid, "T9")
    assert len(fresh) == 1 and fresh[0].startswith(NEW)


@pytest.mark.asyncio
async def test_a_byte_identical_rerun_is_still_the_old_version(insert_job):
    """Live: T9 at 11:34 repeated the 12-28 version word for word; the next reset must still show the new line."""
    jid = await insert_job(status="running")
    await _rows(jid, [("reset", _done("harness v1", 20), {"status": "pending"}, 10), EDIT,
                      ("reset", _done("harness v1", 5), {"status": "pending"}, 1)])
    fresh = await review_changed_lines(jid, "T9")
    assert len(fresh) == 1 and fresh[0].startswith(NEW)


@pytest.mark.asyncio
async def test_a_version_written_after_the_edit_has_nothing_new(insert_job):
    jid = await insert_job(status="running")
    await _rows(jid, [("reset", _done("harness v1", 20), {"status": "pending"}, 10), EDIT,
                      ("reset", _done("harness v2, forced from the rules", 5), {"status": "pending"}, 1)])
    assert await review_changed_lines(jid, "T9") == []


@pytest.mark.asyncio
async def test_a_named_version_reads_from_where_it_stood(insert_job):
    jid = await insert_job(status="running")
    ids = await _rows(jid, [("reset", _done("harness v1", 20), {"status": "pending"}, 10), EDIT,
                            ("reset", _done("harness v2, forced from the rules", 5), {"status": "pending"}, 2)])
    await _rows_more(jid, ids[0])
    fresh = await review_changed_lines(jid, "T9")
    assert len(fresh) == 1 and fresh[0].startswith(NEW)


async def _rows_more(job_id: str, base: int) -> None:
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by) VALUES "
            "(:j, 'T9', 'reset', '{\"status\": \"pending\"}', CAST(:a AS jsonb), 'operator')"),
            {"j": job_id, "a": json.dumps({"status": "pending", "cascade": False, "base_edit": str(base)})})
        await db.commit()


@pytest.mark.asyncio
async def test_no_finished_version_or_no_edit_is_nothing(insert_job):
    jid = await insert_job(status="running")
    await _rows(jid, [])
    assert await review_changed_lines(jid, "T9") == []
    jid2 = await insert_job(status="running")
    await _rows(jid2, [("reset", _done("harness v1", 20), {"status": "pending"}, 10)])
    assert await review_changed_lines(jid2, "T9") == []
