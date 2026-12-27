"""§17.3810 — a code step reopened after it finished revises that version; the reviewer reads what the run printed;
a writer that writes no file is not the reader's fault.

Live (job 62bcf026, 2026-12-26 23:48–23:59 UTC): sending T5 back reopened T7 and T9, both finished and checked. Each
was written again from nothing. T7's new R2 eliminated Q5's and Q6's keys; T9's new harness printed "BENCHMARK REFUSED
TO RUN" and returned 0, and stopped writing `benchmark_comparison.json`. T10's §17.3770 check then failed T10 three
times because the harness wrote no file at all.
"""
from __future__ import annotations

import inspect
import json
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.modules import decision_pause as dp
from app.modules import execution_verify as ev
from app.modules import node_editor
from app.sandbox import codegen_check as cc

GOOD = "```python\n# engine.py\ndef R2(g, c):\n    return g.get('quantity_asked') == 'momentum'\n```"
LATER = "```python\n# engine.py\ndef R2(g, c):\n    return 'zero' not in str(c)\n```"


async def _seed(jid: str) -> dict:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'blocked')"), {"id": jid})
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, status, tool, execution_order, output_text) "
            "VALUES (:j, 'T7', 'engine', 'done', 'CodeGen', 0, :o)"), {"j": jid, "o": LATER})
        ids = {}
        for name, out in (("good", GOOD), ("failed", "refused draft")):
            ids[name] = (await db.execute(text(
                "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by) VALUES "
                "(:j, 'T7', 'reset', CAST(:b AS JSONB), '{\"status\": \"pending\"}'::jsonb, 'operator:send_back') "
                "RETURNING id"),
                {"j": jid, "b": json.dumps({"status": "done" if name == "good" else "failed", "output_text": out})})).scalar()
        await db.commit()
    return ids


async def _drop(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM dag_node_edits WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_a_reset_revises_the_newest_finished_version_or_the_one_named():
    from app.database import async_session
    jid = str(uuid.uuid4())
    try:
        ids = await _seed(jid)
        async with async_session() as db:
            bad = await node_editor.reset_node(jid, "T7", db=db, base_edit=ids["failed"])
        assert bad["http_status"] == 400                          # a refused draft is not a finished version
        async with async_session() as db:
            assert (await node_editor.reset_node(jid, "T7", db=db))["status"] == "ok"
        block = await dp.previous_version_grounding(jid, "T7", "Implement the engine.", tool="codegen")
        assert "Revise THIS version" in block and LATER in block             # the newest finished: the one reset now
        async with async_session() as db:
            assert (await node_editor.reset_node(jid, "T7", db=db, base_edit=ids["good"]))["status"] == "ok"
        block = await dp.previous_version_grounding(jid, "T7", "Implement the engine.", tool="codegen")
        assert GOOD in block and LATER not in block                         # the version the operator named
        assert await dp.previous_version_grounding(jid, "T7", "x", tool="codegen", superseded=True) == ""
        assert await dp.previous_version_grounding(jid, "T7", "x", tool="llm") == ""
        reviewed = "x\n\nOperator review 2026-12-26 of the code: fix R2."
        assert await dp.previous_version_grounding(jid, "T7", reviewed, tool="codegen") == ""   # §17.3600's block
    finally:
        await _drop(jid)


def test_the_executor_attaches_it_through_the_reviewed_draft_call():
    from app.modules import execution_agent as ea
    src = inspect.getsource(ea)
    i = src.index("await _dp.reviewed_draft_grounding(")
    assert i < src.index('inputs=str(node_snapshot.get("inputs_sig") or ""), tool=tool_lower)]))') < i + 400
    assert "return await previous_version_grounding(job_id, node_key, step_text, tool=tool)" in \
        inspect.getsource(dp._draft_grounding)          # §17.3930 — the draft half


async def test_the_verdict_word_carries_what_the_run_printed():
    v = cc.ExecCheckResult("pass", "module executed cleanly", "done").verdict
    assert v == "pass" and v.output == "done" and isinstance(v, str)


async def test_the_reviewer_reads_what_a_clean_run_printed():
    run = AsyncMock(return_value=("pass", "ok", 0.9))
    printed = "BENCHMARK REFUSED TO RUN\nReason: consistency check failed\n  - Q5: key eliminated by R2"
    with patch.object(ev, "_run_verification", new=run):
        await ev._verify_codegen_output("harness", "```python\nx = 1\n```",
                                        ran=cc.ExecCheckResult("pass", "module executed cleanly", printed).verdict)
    user = run.await_args.args[0][1]["content"]
    assert "ran to the end without an error" in user and printed in user and "it has not done it" in user
    with patch.object(ev, "_run_verification", new=run):
        await ev._verify_codegen_output("harness", "```python\nx = 1\n```", ran="pass")      # the old shape still reads
    assert "What it printed" not in run.await_args.args[0][1]["content"]


async def _run_here(files, command, **_kw):
    import pathlib
    import subprocess
    import sys
    import tempfile

    from app.sandbox.client import CodeRunResult
    with tempfile.TemporaryDirectory() as d:
        for name, src in files.items():
            (pathlib.Path(d) / name).write_text(src)
        p = subprocess.run([sys.executable, *command[1:]], cwd=d, capture_output=True, text=True, timeout=60)
    return CodeRunResult(ok=p.returncode == 0, exit_code=p.returncode, stdout=p.stdout, stderr=p.stderr)


async def test_a_writer_that_ran_and_wrote_nothing_is_a_skip_and_a_clean_run_carries_its_output():
    writer = "if __name__ == '__main__':\n    print('BENCHMARK REFUSED TO RUN')\n"
    reader = "```python\nimport json\ndef load_results(p='benchmark_results.json'):\n    return json.load(open(p))\n```"
    with patch.object(cc, "run_code", _run_here):
        res = await cc.reader_smoke(reader, {"harness.py": writer}, "harness.py", "benchmark_results.json",
                                    ["load_results"])
        ran = await cc.codegen_exec_smoke("```python\nprint('BENCHMARK REFUSED TO RUN')\n```")
    assert res.verdict == "skip" and "wrote no benchmark_results.json" in res.reason
    assert ran.verdict == "pass" and ran.output == "BENCHMARK REFUSED TO RUN"


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_a_named_version_wins_for_a_reviewed_step_too_17_3811():
    """Live (T7, 2026-12-27 00:52): T7 carries operator reviews, so the reviewed-draft path ran and handed back the
    newest finished pre-image (the rewrite) instead of the version named on reset."""
    from app.database import async_session
    jid = str(uuid.uuid4())
    reviewed = "Implement the engine.\n\nOperator review 2026-12-26 of the code: fix R9."
    try:
        ids = await _seed(jid)
        async with async_session() as db:
            assert (await node_editor.reset_node(jid, "T7", db=db, base_edit=ids["good"]))["status"] == "ok"
        block = await dp.reviewed_draft_grounding(jid, "T7", reviewed, inputs="0f0f", tool="codegen")
        assert GOOD in block and LATER not in block
        async with async_session() as db:
            assert (await node_editor.reset_node(jid, "T7", db=db))["status"] == "ok"      # a plain reset names none
        block = await dp.reviewed_draft_grounding(jid, "T7", reviewed, tool="codegen")
        assert GOOD not in block
    finally:
        await _drop(jid)
