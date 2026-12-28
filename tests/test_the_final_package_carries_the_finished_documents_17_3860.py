"""§17.3860 — the job's final deliverable carries the documents its steps wrote, word for word, as it carries the
program files (§17.3820).

Live (job 62bcf026 T16, 2026-12-27 15:25 UTC): the package said the design document and the run instructions were
"reproduced in full in the upstream outputs above" -- outputs a reader of the package never sees. The outputs and the
plan rows below are the live ones.
"""
from __future__ import annotations

import json
import pathlib
import uuid

import pytest
from sqlalchemy import text

from app.modules import execution_agent as ea
from app.modules import package_files as pf

FIX = pathlib.Path(__file__).parent / "fixtures"
DOCS = {k: (FIX / f"doc_{k.lower()}_2026_12_27.txt").read_text() for k in ("T2", "T3", "T4", "T13", "T14")}
T16 = (FIX / "doc_t16_pointing_upstream_2026_12_27.txt").read_text()
PLAN = json.loads((FIX / "doc_plan_rows_2026_12_27.json").read_text())
TITLES = {r["node_key"]: r["title"] for r in PLAN}
IN_PLAN_ORDER = {k: (TITLES[k], DOCS[k]) for k in ("T2", "T3", "T4", "T13", "T14")}


def test_the_documents_are_the_design_parts_and_the_run_instructions():
    assert [r["node_key"] for r in PLAN if pf.is_document(r)] == ["T2", "T3", "T4", "T13", "T14"]


def test_the_live_package_gets_every_document_word_for_word_in_plan_order():
    assert "upstream outputs above" in T16 and DOCS["T14"].strip() not in T16
    out, done = pf.assemble_documents(T16, IN_PLAN_ORDER)
    assert done["added"] == ["T2", "T3", "T4", "T13", "T14"] and done["placed"] == []
    at = [out.index(DOCS[k].strip()) for k in ("T2", "T3", "T4", "T13", "T14")]
    assert at == sorted(at) and min(at) > len(T16.rstrip()) - 1
    assert "### T14 — Write run instructions" in out


def test_a_marker_places_the_document_and_the_result_is_stable():
    draft = "# Package\n\n## README.md\n\n<<step t14>>\n\n## Design\n\n<<step T2>>\n\n<<step T99>>\n"
    out, done = pf.assemble_documents(draft, IN_PLAN_ORDER)
    assert done["placed"] == ["T14", "T2"] and done["unknown"] == ["T99"]
    # §17.4031 — "## Design" above T2 is dropped: T2 is titled ("# … Design Document, Part 1")
    assert out.index("## README.md") < out.index(DOCS["T14"].strip()) < out.index(DOCS["T2"].strip())
    assert "## Design\n" not in out
    assert done["added"] == ["T3", "T4", "T13"]
    again, done2 = pf.assemble_documents(out, IN_PLAN_ORDER)
    assert again == out and done2["added"] == []                                          # idempotent


def test_the_deliverable_is_told_to_place_documents_and_never_point_upstream():
    t16 = {"title": "Emit final deliverable package", "tool": "LLM", "depends_on": ["T15"], "is_output_node": True,
           "prompt_template": "Assemble the user-facing final artifact: the approved design document and the "
           "plain-language run instructions."}
    said = ea.formats_what_came_before(t16)
    assert "<<step T14>>" in said and "in the upstream outputs above" in said


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_with_finished_files_adds_the_documents_from_the_job():
    from app.database import async_session
    jid = str(uuid.uuid4())
    rows = [("T5", "LLM", "task", ["fixed task set with machine-checkable answers + fixed seed"], "T5-OUTPUT-NOT-A-DOCUMENT", False),
            ("T14", "LLM", "task", ["plain-language run instructions document"], DOCS["T14"], False),
            ("T15", "LLM", "checkpoint", ["validation report"], "T15-OUTPUT-NOT-A-DOCUMENT", False),
            ("T16", "LLM", "task", ["final deliverable"], None, True)]
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
            for i, (k, tool, typ, po, out, leaf) in enumerate(rows):
                await db.execute(text(
                    "INSERT INTO dag_nodes (job_id, node_key, title, status, tool, node_type, execution_order, "
                    "output_text, is_output_node, planned_outputs) VALUES (:j, :k, :k, :s, :t, :ty, :o, :out, :leaf, "
                    "CAST(:po AS jsonb))"),
                    {"j": jid, "k": k, "s": "running" if leaf else "done", "t": tool, "ty": typ, "o": i, "out": out,
                     "leaf": leaf, "po": json.dumps(po)})
            await db.commit()
        out = await pf.with_finished_files("## Package\n\nSee below.\n", job_id=jid, node_key="T16")
        assert DOCS["T14"].strip() in out and "NOT-A-DOCUMENT" not in out
        assert await pf.with_finished_files("x", job_id=jid, node_key="T15") == "x"        # not the deliverable
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()
