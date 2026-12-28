"""§17.3990 — a reviewed draft written before part of what the step builds on changed is still revised, told what
changed; it is withheld only when the change is unexplained or most of what it builds on changed.

Live (job 62bcf026, 2026-12-28 02:00): T9 (the harness) was sent back for a 30-line forced check. T13 (the record) and
T14 (the run instructions) read it, so their input fingerprints changed and §17.3750 withheld their reviewed drafts:
both were written again from nothing -- T13 dropped a flagged discrepancy and its flag totals, T14 called Q11–Q20
"the rule-bearing half". Of the twelve finished steps T13 could build on, one (T9) had finished again since its draft.

Real texts and the live timings; only the session is the test database's.
"""
from __future__ import annotations

import json
import pathlib
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from app.modules import decision_pause as dp

DRAFT = (pathlib.Path(__file__).parent / "fixtures" / "t13_record_with_flags_2026_12_28.txt").read_text()
STEP = ("Append to the design document what the smoke test showed.\n\nOperator review 2026-12-28 of the record "
        "(forced check): in §3.2, record what the re-check reports. Keep everything else as it is.")
WAS, NOW = "5aeb5c1144d7348a614a8bd00c8a3cb2", "125c135d3f1b696d79018b9eacef2b68"
UTC = timezone.utc
DRAFT_DONE = datetime(2026, 12, 28, 0, 41, 30, tzinfo=UTC)


async def _seed(jid: str, *, refinished: tuple[str, ...] = ("T9",), base_edit: bool = False) -> None:
    from app.database import async_session
    plan = [("T2", [], "Write algorithm design section"), ("T5", ["T2"], "Write the task set"),
            ("T7", ["T2"], "Implement core inference engine"), ("T9", ["T5", "T7"], "Implement benchmark harness"),
            ("T12", ["T9"], "Run the smoke test"), ("T13", ["T12"], "Record smoke-test in design doc"),
            ("T14", ["T13"], "Write run instructions")]
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
        for i, (k, deps, title) in enumerate(plan):
            again = k in refinished
            done_at = datetime(2026, 12, 28, 1, 50, tzinfo=UTC) if again else datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
            nid = (await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, status, tool, execution_order, depends_on, "
                "prompt_template, output_text, completed_at) VALUES (:j, :k, :t, :s, 'LLM', :o, :d, :p, :out, :c) "
                "RETURNING id"),
                {"j": jid, "k": k, "t": title, "s": "pending" if k == "T13" else "done", "o": i, "d": deps,
                 "p": STEP if k == "T13" else k, "out": f"output of {k}", "c": None if k == "T13" else done_at})).scalar()
            if k == "T13":
                await db.execute(text(
                    "INSERT INTO execution_logs (job_id, node_id, log_level, message, details, created_at) VALUES "
                    "(:j, :n, 'info', 'Node ''Record smoke-test in design doc'' -> done', CAST(:d AS JSONB), :t)"),
                    {"j": jid, "n": nid, "d": json.dumps({"inputs": WAS}), "t": DRAFT_DONE})
        eid = (await db.execute(text(
            "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by, created_at) VALUES "
            "(:j, 'T13', 'reset', CAST(:b AS JSONB), '{}'::jsonb, 'operator', :t) RETURNING id"),
            {"j": jid, "b": json.dumps({"status": "done", "output_text": DRAFT, "completed_at": DRAFT_DONE.isoformat()}),
             "t": datetime(2026, 12, 28, 2, 0, 56, tzinfo=UTC)})).scalar()
        await db.execute(text(
            "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by, created_at) VALUES "
            "(:j, 'T13', 'reset', CAST(:b AS JSONB), CAST(:a AS JSONB), 'operator', :t)"),
            {"j": jid, "b": json.dumps({"status": "done"}),
             "a": json.dumps({"status": "pending", "cascade": [], **({"base_edit": eid} if base_edit else {})}),
             "t": datetime(2026, 12, 28, 2, 0, 57, tzinfo=UTC)})
        await db.commit()


async def _drop(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM dag_node_edits WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


@pytest.mark.integration
async def test_one_changed_upstream_keeps_the_draft_and_names_it():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        block = await dp.reviewed_draft_grounding(jid, "T13", STEP, inputs=NOW, tool="llm")
        assert "Revise THIS draft" in block and "## Part 3 — Test Record" in block and "5 of 10" in block
        assert 'T9 "Implement benchmark harness"' in block and "SINCE THAT DRAFT WAS WRITTEN" in block
        assert "T14" not in block.split("SINCE THAT DRAFT WAS WRITTEN")[1]          # built on T13: not an input
    finally:
        await _drop(jid)


@pytest.mark.integration
async def test_most_of_what_it_builds_on_changed_withholds_the_draft():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid, refinished=("T2", "T5", "T7", "T9"))
        assert "Revise THIS draft" not in await dp.reviewed_draft_grounding(jid, "T13", STEP, inputs=NOW, tool="llm")
    finally:
        await _drop(jid)


@pytest.mark.integration
async def test_an_unexplained_change_withholds_the_draft():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid, refinished=())
        assert "Revise THIS draft" not in await dp.reviewed_draft_grounding(jid, "T13", STEP, inputs=NOW, tool="llm")
    finally:
        await _drop(jid)


@pytest.mark.integration
async def test_the_same_inputs_carry_no_note_and_a_named_version_carries_it():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        same = await dp.reviewed_draft_grounding(jid, "T13", STEP, inputs=WAS, tool="llm")
        assert "Revise THIS draft" in same and "SINCE THAT DRAFT WAS WRITTEN" not in same
    finally:
        await _drop(jid)
    jid = str(uuid.uuid4())
    try:
        await _seed(jid, base_edit=True)
        named = await dp.reviewed_draft_grounding(jid, "T13", STEP, inputs=NOW, tool="llm")
        assert "5 of 10" in named and 'T9 "Implement benchmark harness"' in named
    finally:
        await _drop(jid)
