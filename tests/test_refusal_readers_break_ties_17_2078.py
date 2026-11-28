"""§17.2078 — every run-log reader breaks a tie the same way: `created_at`, then `id`.

§17.2075 gave the upstream-fix query `ORDER BY created_at, id`; the readers that hand a retry its history
(`prior_refusals`, `prior_draft`, `newest_refusal`, `prior_tests`, `prior_passing_tests`) ordered by `created_at` alone,
and the reset pre-image readers (`recover_prior_attempt`, `every_attempt`) by `created_at DESC` alone. Two rows logged
in one transaction share `created_at`, and the order between them was whatever the heap gave -- the physical order the
rows were written in. Each gate writes the same two rows in both physical orders and expects one answer.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.modules import execution_agent as xa
from app.modules import previous_attempt as pa
from app.modules import supervised_runs as sr

LOW, HIGH = "00000000-0000-4000-8000-0000000020a1", "ffffffff-ffff-4fff-bfff-fffffff020a2"
#: dag_node_edits.id is a bigserial: fixed ids far past any sequence value a test DB reaches
EDIT_LOW, EDIT_HIGH = 9_000_000_000_002_078, 9_000_000_000_002_079
AT = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)


async def _job(db) -> tuple[str, str]:
    jid = str(uuid.uuid4())
    await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'tie break', 'running')"), {"id": jid})
    nid = (await db.execute(text(
        "INSERT INTO dag_nodes (job_id, node_key, title, status, execution_order, tool) "
        "VALUES (:j, 'T5', 'Write the module', 'pending', 0, 'CodeGen') RETURNING id"), {"j": jid})).scalar()
    return jid, str(nid)


async def _clear_fixed_ids(db) -> None:
    """A run of this file cut short left them."""
    await db.execute(text("DELETE FROM execution_logs WHERE id IN (CAST(:a AS uuid), CAST(:b AS uuid))"),
                     {"a": LOW, "b": HIGH})
    await db.execute(text("DELETE FROM dag_node_edits WHERE id IN (:a, :b)"), {"a": EDIT_LOW, "b": EDIT_HIGH})


async def _drop(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM dag_node_edits WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM execution_logs WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


async def _log(db, jid: str, nid: str, lid: str | None, details: dict, at: datetime) -> None:
    await db.execute(text(
        "INSERT INTO execution_logs (id, job_id, node_id, log_level, message, details, created_at) "
        "VALUES (COALESCE(CAST(:id AS uuid), uuid_generate_v4()), :j, :n, 'warning', 'Node T5 -> failed', "
        "CAST(:d AS jsonb), :t)"), {"id": lid, "j": jid, "n": nid, "d": json.dumps(details), "t": at})


async def _read_logs(rows: list[tuple[str | None, dict, datetime]], reader):
    """Write `rows` (id, details, created_at) in the order given; return `reader(db, jid, nid)`."""
    from app.database import async_session
    async with async_session() as db:
        await _clear_fixed_ids(db)
        jid, nid = await _job(db)
        for lid, details, at in rows:
            await _log(db, jid, nid, lid, details, at)
        await db.commit()
    try:
        async with async_session() as db:
            return await reader(db, jid, nid)
    finally:
        await _drop(jid)


async def _both_orders(low: dict, high: dict, reader) -> list:
    """The same two rows at one `created_at`, written low-then-high and high-then-low."""
    return [await _read_logs([(LOW, low, AT), (HIGH, high, AT)], reader),
            await _read_logs([(HIGH, high, AT), (LOW, low, AT)], reader)]


async def _in_time(older: dict, newer: dict, reader):
    """Distinct times, the newer one written first and given the LOW id: time still decides."""
    return await _read_logs([(LOW, newer, AT), (HIGH, older, AT - timedelta(seconds=5))], reader)


# ── the run-log readers (execution_logs: `id` is a random UUID, so it only makes a tie repeatable) ─────────────────

@pytest.mark.integration
async def test_prior_refusals_break_a_tie_by_id():
    got = await _both_orders({"reason": "refusal A"}, {"reason": "refusal B"}, xa.prior_refusals)
    assert got == [["refusal A", "refusal B"]] * 2
    assert await _in_time({"reason": "older"}, {"reason": "newer"}, xa.prior_refusals) == ["older", "newer"]


@pytest.mark.integration
async def test_prior_refusals_keep_the_same_newest_at_the_limit():
    async def last_one(db, jid, nid):
        return await xa.prior_refusals(db, jid, nid, limit=1)
    assert await _both_orders({"reason": "refusal A"}, {"reason": "refusal B"}, last_one) == [["refusal B"]] * 2


@pytest.mark.integration
async def test_prior_draft_is_the_same_draft_at_a_tie():
    low, high = {"reason": "r", "draft": "draft A"}, {"reason": "r", "draft": "draft B"}
    assert await _both_orders(low, high, xa.prior_draft) == ["draft B"] * 2
    assert await _in_time({"reason": "r", "draft": "older"}, {"reason": "r", "draft": "newer"},
                          xa.prior_draft) == "newer"


@pytest.mark.integration
async def test_newest_refusal_is_the_same_refusal_at_a_tie():
    assert await _both_orders({"reason": "refusal A"}, {"reason": "refusal B"}, xa.newest_refusal) == ["refusal B"] * 2
    assert await _in_time({"reason": "older"}, {"reason": "newer"}, xa.newest_refusal) == "newer"


@pytest.mark.integration
async def test_prior_tests_name_the_tests_in_one_order_at_a_tie():
    low, high = {"tests": json.dumps({"tests/test_m.py": ["test_a"]})}, \
        {"tests": json.dumps({"tests/test_m.py": ["test_b"]})}
    assert await _both_orders(low, high, xa.prior_tests) == [{"tests/test_m.py": ["test_a", "test_b"]}] * 2
    older, newer = {"tests": json.dumps({"tests/test_m.py": ["test_old"]})}, \
        {"tests": json.dumps({"tests/test_m.py": ["test_new"]})}
    assert await _in_time(older, newer, xa.prior_tests) == {"tests/test_m.py": ["test_old", "test_new"]}


@pytest.mark.integration
async def test_the_latest_passing_verdict_is_the_same_one_at_a_tie():
    def passed(src: str) -> dict:
        return {"passed_tests": json.dumps({"tests/test_m.py": {"test_x": src}})}
    assert await _both_orders(passed("def test_x(): A"), passed("def test_x(): B"), xa.prior_passing_tests) == \
        [{"tests/test_m.py": {"test_x": "def test_x(): B"}}] * 2
    assert await _in_time(passed("old"), passed("new"), xa.prior_passing_tests) == \
        {"tests/test_m.py": {"test_x": "new"}}


# ── the reset pre-image readers (dag_node_edits: `id` is a bigserial, so a tie goes to the row written later) ─────

async def _read_edits(rows: list[tuple[int, str, datetime]], reader):
    """Write reset pre-images (id, output_text, created_at) in the order given; return `reader(db, jid)`."""
    from app.database import async_session
    async with async_session() as db:
        await _clear_fixed_ids(db)
        jid, _nid = await _job(db)
        for eid, out, at in rows:
            await db.execute(text(
                "INSERT INTO dag_node_edits (id, job_id, node_key, op, before, edited_by, created_at) "
                "VALUES (:id, :j, 'T5', 'reset', CAST(:b AS jsonb), 'admin', :t)"),
                {"id": eid, "j": jid, "b": json.dumps({"output_text": out, "last_verification_reason": "no"}),
                 "t": at})
        await db.commit()
    try:
        async with async_session() as db:
            return await reader(db, jid)
    finally:
        await _drop(jid)


A_REPORT, B_REPORT = "report A " + "a" * 240, "report B " + "b" * 240


async def _edits_both_orders(reader) -> list:
    return [await _read_edits([(EDIT_LOW, A_REPORT, AT), (EDIT_HIGH, B_REPORT, AT)], reader),
            await _read_edits([(EDIT_HIGH, B_REPORT, AT), (EDIT_LOW, A_REPORT, AT)], reader)]


async def _recovered(db, jid):
    return (await sr.recover_prior_attempt(db, jid, {"node_key": "T5", "output_text": ""}))["output_text"]


async def _newest_report(db, jid):
    return await pa.every_attempt(db, jid, "T5", limit=1)


@pytest.mark.integration
async def test_recover_prior_attempt_takes_the_later_pre_image_at_a_tie():
    assert await _edits_both_orders(_recovered) == [B_REPORT] * 2
    assert await _read_edits([(EDIT_LOW, "newer", AT), (EDIT_HIGH, "older", AT - timedelta(seconds=5))],
                             _recovered) == "newer"


@pytest.mark.integration
async def test_every_attempt_takes_the_later_pre_image_at_a_tie():
    assert await _edits_both_orders(_newest_report) == [[B_REPORT]] * 2
    assert await _read_edits([(EDIT_LOW, A_REPORT, AT), (EDIT_HIGH, B_REPORT, AT - timedelta(seconds=5))],
                             _newest_report) == [A_REPORT]
