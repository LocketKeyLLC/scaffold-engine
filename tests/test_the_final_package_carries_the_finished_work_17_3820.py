"""§17.3820 — the job's final deliverable carries the program files its code steps built; an assembling or coherence
step reads every finished step; a skipped step hands on why it was skipped.

Live (job 62bcf026, 2026-12-27 03:20 UTC): T16 "Emit final deliverable package" (depends on T15 only) had never been
shown the code and wrote a program of its own -- one `binary_collapse.py`, 40 invented questions, a logistic
regression baseline, seed 42 -- which became the job's deliverable. T13 was handed an empty T12 (skipped, with the
record of the smoke test run by hand) and wrote "smoke test: not run". The outputs below are the live ones.
"""
from __future__ import annotations

import pathlib
import re
import uuid

import pytest
from sqlalchemy import text

from app.modules import execution_agent as ea
from app.modules import package_files as pf
from app.sandbox.job_files import sibling_files

FIX = pathlib.Path(__file__).parent / "fixtures"
OUT = {k: (FIX / f"final_{k.lower()}_2026_12_27.txt").read_text() for k in ("T7", "T8", "T9", "T10", "T11", "T16")}
ROWS = [{"node_key": k, "output_text": OUT[k]} for k in ("T7", "T8", "T9", "T10", "T11")]
FILES, _ = sibling_files(ROWS, "T16", "")
T15 = {"title": "Validate deliverables coherence", "tool": "LLM", "depends_on": ["T13", "T14"],
       "prompt_template": "Check that design doc, code, and instructions agree."}
T16 = {"title": "Emit final deliverable package", "tool": "LLM", "depends_on": ["T15"], "is_output_node": True,
       "is_deliverable": True, "prompt_template": "Assemble the user-facing final artifact: the approved design "
       "document, the self-contained program, the benchmark harness, and the plain-language run instructions."}


def test_the_five_files_are_the_job_s_modules():
    assert sorted(FILES) == ["baseline.py", "cli.py", "engine.py", "harness.py", "reporter.py"]


def test_the_live_package_loses_its_invented_program_and_carries_the_built_one():
    assert "binary_collapse.py" in OUT["T16"] and "def build_task_set" in OUT["T16"]
    out, done = pf.assemble(OUT["T16"], FILES)
    assert done["removed"] == 1 and "def build_task_set" not in out and pf.REMOVED in out
    assert done["added"] == ["baseline.py", "cli.py", "engine.py", "harness.py", "reporter.py"]
    for name, src in FILES.items():
        assert src.strip() in out, name                                    # word for word
    assert "python3 binary_collapse.py" in out      # the prose is the model's: the reviewer reads it against the code


def test_a_marker_places_the_file_and_a_short_snippet_stays():
    draft = ("## Program\n\n<<file engine.py>>\n\nRun it:\n\n```python\nfrom harness import run\nrun()\n```\n\n"
             "<<file nowhere.py>>\n")
    out, done = pf.assemble(draft, FILES)
    assert done["placed"] == ["engine.py"] and done["unknown"] == ["nowhere.py"] and done["removed"] == 0
    assert out.index(FILES["engine.py"].strip()) < out.index("Run it:")       # where the step put it
    assert "from harness import run\nrun()" in out and "<<file nowhere.py>>" in out
    assert done["added"] == ["baseline.py", "cli.py", "harness.py", "reporter.py"]
    again, done2 = pf.assemble(out, FILES)
    assert again == out and done2["added"] == [] and done2["removed"] == 0             # idempotent


def test_the_assembling_and_coherence_steps_read_every_step_and_only_the_deliverable_places_files():
    assert ea.formats_what_came_before(T15) and ea.formats_what_came_before(T16)
    assert "<<file engine.py>>" in ea.formats_what_came_before(T16)
    assert "<<file" not in ea.formats_what_came_before(T15)
    assert not pf.wants_files({**T16, "tool": "CodeGen"})


def test_the_executor_assembles_after_generation():
    import inspect
    src = inspect.getsource(ea.execute_next_node)
    assert re.search(r"output = await _redraw_if_unchanged\(output, .*\n.*node_key=node_key, job_id=job_id\)", src)
    assert "await with_finished_files(out, job_id=job_id, node_key=node_key)" in inspect.getsource(ea._redraw_if_unchanged)


async def _seed(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
        for i, (k, st, tool, out, why, leaf) in enumerate([
                ("T7", "done", "CodeGen", OUT["T7"], None, False), ("T8", "done", "CodeGen", OUT["T8"], None, False),
                ("T12", "skipped", "Shell", None, "skipped by admin: smoke test run by hand; report renders", False),
                ("T16", "running", "LLM", None, None, True)]):
            await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, status, tool, execution_order, output_text, "
                "last_verification_reason, is_output_node) VALUES (:j, :k, :k, :s, :t, :o, :out, :why, :leaf)"),
                {"j": jid, "k": k, "s": st, "t": tool, "o": i, "out": out, "why": why, "leaf": leaf})
        await db.commit()


async def _drop(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_a_skipped_step_hands_on_its_reason_and_the_deliverable_gets_the_files():
    from app.database import async_session
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        async with async_session() as db:
            up = await ea._fetch_upstream_outputs(db, jid, ["T12", "T7"])
        assert up["T12"][0] == "skipped by admin: smoke test run by hand; report renders"
        assert up["T7"][0] == OUT["T7"]
        out = await pf.with_finished_files("## Package\n\n<<file engine.py>>\n", job_id=jid, node_key="T16")
        assert "```python\n" + sibling_files(ROWS, "T16", "")[0]["engine.py"].strip() in out
        assert "### baseline.py" in out                                     # the other finished file, added
        assert await pf.with_finished_files("x", job_id=jid, node_key="T12") == "x"     # not the deliverable
    finally:
        await _drop(jid)
