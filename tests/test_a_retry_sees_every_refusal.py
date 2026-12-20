"""§17.1779 — a retry sees every earlier refusal of its step, not only the last.

Live (job f00ea97f T7/T8 "Implement EDGAR Form 4 / 13F ingestion", six attempts each, 2026-10-23): one attempt fixed the
sample contact and re-invented `write_ingested_item`; the next fixed that and brought `contact@example.com` back; the
third invented `write_audit_trail_entry`. The retry prompt carried `last_verification_reason` only.
"""
from __future__ import annotations

import json
import uuid

import pytest

from app.modules import execution_agent as xa
from app.modules.execution_retry import _format_reviewer_feedback

SAMPLE = "`contact@example.com` is a sample, not a value."
INVENTED = "`paper_audit_trail_writer` (step T4) has no `write_ingested_item`"
LAST = "`paper_audit_trail_writer` (step T4) has no `write_audit_trail_entry`"


def test_the_retry_block_lists_every_earlier_refusal_once():
    block = _format_reviewer_feedback({"retry_count": 2, "last_verification_reason": LAST,
                                       "prior_refusals": [SAMPLE, INVENTED, LAST]})
    assert LAST in block
    assert "every one must stay fixed" in block and SAMPLE in block and INVENTED in block
    assert block.count(LAST) == 1                                   # the latest is not repeated in the history


def test_a_first_attempt_and_a_step_with_one_refusal_are_unchanged():
    assert _format_reviewer_feedback({"retry_count": 0, "last_verification_reason": LAST,
                                      "prior_refusals": [SAMPLE]}) == ""
    one = _format_reviewer_feedback({"retry_count": 1, "last_verification_reason": LAST, "prior_refusals": [LAST]})
    assert "every one must stay fixed" not in one and LAST in one


@pytest.mark.integration
async def test_prior_refusals_are_read_from_the_run_log():
    from app.database import async_session
    text = xa.text
    jid, nid = str(uuid.uuid4()), None
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'retry history', 'running')"),
                             {"id": jid})
            nid = (await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, status, execution_order) "
                "VALUES (:j, 'T7', 'Implement EDGAR Form 4 ingestion', 'pending', 0) RETURNING id"), {"j": jid})).scalar()
            # §17.2073 — live, each attempt logs in its own transaction; here all five share one, where now() is one
            # instant and `ORDER BY created_at` is a tie in any order. Each row gets its own earlier-to-later time.
            for ago, (msg, reason) in zip(range(5, 0, -1), [
                    ("Node 'Implement EDGAR Form 4 ingestion' -> failed", SAMPLE),
                    ("Node 'Implement EDGAR Form 4 ingestion' evidence: unsupported=0", None),
                    ("Node 'Implement EDGAR Form 4 ingestion' -> failed", INVENTED),
                    ("Node 'Implement EDGAR Form 4 ingestion' -> failed", SAMPLE + "  "),   # a repeat
                    ("Node 'Implement EDGAR Form 4 ingestion' -> failed", LAST)], strict=True):
                await db.execute(text("INSERT INTO execution_logs (job_id, node_id, log_level, message, details, "
                                      "created_at) VALUES (:j, :n, 'warning', :m, CAST(:d AS jsonb), "
                                      "now() - make_interval(secs => :ago))"),
                                 {"j": jid, "n": nid, "m": msg, "ago": ago,
                                  "d": json.dumps({"reason": reason} if reason else {"x": 1})})
            await db.commit()
        async with async_session() as db:
            got = await xa.prior_refusals(db, jid, str(nid))
        assert got == [SAMPLE, INVENTED, LAST]
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM execution_logs WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()


@pytest.mark.asyncio
async def test_the_executor_puts_the_history_in_the_prompt():
    from unittest.mock import AsyncMock, patch
    from tests.test_codegen_for_the_engine_reads_the_engine import GROUNDED, _run
    with patch.object(xa, "prior_refusals", new=AsyncMock(return_value=[SAMPLE, LAST])):
        captured, _, _ = await _run(GROUNDED, {"description": "Write a news CLI.", "goals": ["A CLI."]},
                                    node_extra={"retry_count": 2, "last_verification_reason": LAST})
    assert SAMPLE in captured["prompt"] and "every one must stay fixed" in captured["prompt"]


@pytest.mark.integration
async def test_a_reset_or_edited_step_is_not_held_to_its_old_versions_refusals():
    """§17.1815 — live 5b4880c0 T4: after a reset and a new prompt, the old version's refusals led two of three
    attempts back to the module the step no longer writes."""
    from app.database import async_session
    text = xa.text
    jid = str(uuid.uuid4())
    log = ("INSERT INTO execution_logs (job_id, node_id, log_level, message, details, created_at) VALUES "
           "(:j, :n, 'warning', 'Node x -> failed', CAST(:d AS jsonb), now() + make_interval(secs => :t))")
    edit = ("INSERT INTO dag_node_edits (job_id, node_key, op, after, edited_by, created_at) VALUES "
            "(:j, :k, :op, CAST(:a AS jsonb), 'test', now() + make_interval(secs => :t))")
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'retry history', 'running')"),
                             {"id": jid})
            ids = []
            for k in ("T4", "T6"):
                ids.append((await db.execute(text(
                    "INSERT INTO dag_nodes (job_id, node_key, title, status, execution_order) "
                    "VALUES (:j, :k, 'x', 'pending', 0) RETURNING id"), {"j": jid, "k": k})).scalar())
            nid, other = ids
            for t, reason in ((1, "old: tests/test_paper_entry_batch.py"), (5, SAMPLE), (8, LAST)):
                await db.execute(text(log), {"j": jid, "n": nid, "d": json.dumps({"reason": reason}), "t": t})
            await db.execute(text(log), {"j": jid, "n": other, "d": json.dumps({"reason": SAMPLE}), "t": 1})
            for k, op, after, t in (("T4", "reset", {"status": "pending"}, 2),
                                    ("T4", "edit", {"prompt_template": "Python module `new.py`."}, 3),   # changed
                                    ("T4", "reset", {"status": "pending"}, 6),                         # a retry
                                    ("T4", "edit", {"depends_on": ["T1"]}, 7),                         # only edges
                                    ("T6", "reset", {"status": "pending"}, 4),
                                    ("T6", "reorder", {"execution_order": 3}, 5)):
                await db.execute(text(edit), {"j": jid, "k": k, "op": op, "a": json.dumps(after), "t": t})
            await db.commit()
        async with async_session() as db:
            got = await xa.prior_refusals(db, jid, str(nid))
            only_retried = await xa.prior_refusals(db, jid, str(other))
        assert got == [SAMPLE, LAST]                  # cut at the prompt edit, not at the later reset or edge edit
        assert only_retried == [SAMPLE]               # a retry and a reorder keep the history (§17.1815b)
    finally:
        async with async_session() as db:
            for tbl in ("execution_logs", "dag_node_edits"):
                await db.execute(text(f"DELETE FROM {tbl} WHERE job_id = :j"), {"j": jid})  # noqa: S608 — SQL built from this test's own literals, not input
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()
