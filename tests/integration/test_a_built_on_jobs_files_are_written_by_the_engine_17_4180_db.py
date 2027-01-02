"""§17.4180 — on real rows: the held files are the done CodeGen steps of the jobs a job builds on, and the step the
engine picks carries them (`with_plan_scope`)."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.held_files import builds_on_files
from app.modules.supervised_runs import with_plan_scope

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

ENGINE = "# engine.py\ndef infer(q):\n    return q\n"
HARNESS = "# harness.py\nfrom engine import infer\nprint(infer(1))\n"


async def _node(jid, key, order, tool, status, out=None, title=""):
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool, "
            "prompt_template, output_text) VALUES (:j, :k, :t, 'task', :s, '{}', :o, :tool, 'p', :out)"),
            {"j": jid, "k": key, "t": title or key, "s": status, "o": order, "tool": tool, "out": out})
        await db.commit()


@pytest.mark.asyncio
async def test_the_built_on_jobs_finished_code_is_held(insert_job):
    prior = await insert_job(status="completed")
    await _node(prior, "T1", 1, "CodeGen", "done", f"```python\n{ENGINE}```", "Implement engine")
    await _node(prior, "T2", 2, "CodeGen", "done", f"```python\n{HARNESS}```", "Implement harness")
    await _node(prior, "T3", 3, "CodeGen", "failed", "```python\nbroken\n```", "Implement cli")   # not finished
    await _node(prior, "T4", 4, "LLM", "done", "a design note", "Write notes")                     # not code
    jid = await insert_job(status="running")
    async with async_session() as db:
        await db.execute(text("UPDATE jobs SET metadata = jsonb_build_object('builds_on', CAST(:b AS jsonb)) "
                              "WHERE id = :j"), {"b": json.dumps([prior]), "j": jid})
        await db.commit()
    await _node(jid, "T1", 0, "Shell", "pending", title="Create folder")
    await _node(jid, "T2", 1, "Shell", "pending", title="Run harness")
    async with async_session() as db:
        held = await builds_on_files(db, jid)
        assert len(held) == 2 and all(h.job8 == prior[:8] for h in held)
        assert {h.content.strip() for h in held} == {ENGINE.strip(), HARNESS.strip()}
        node = await with_plan_scope(db, jid, {"node_key": "T1", "execution_order": 0, "title": "Create folder"})
    assert [h.name for h in node["held_files"]] == [h.name for h in held]
    assert [k for k, _, _ in node["plan_later"]] == ["T2"]


@pytest.mark.asyncio
async def test_a_job_that_builds_on_nothing_holds_nothing(insert_job):
    jid = await insert_job(status="running")
    await _node(jid, "T1", 0, "Shell", "pending")
    async with async_session() as db:
        assert await builds_on_files(db, jid) == []
        node = await with_plan_scope(db, jid, {"node_key": "T1", "execution_order": 0})
    assert "held_files" not in node


@pytest.mark.asyncio
async def test_a_step_carries_its_inputs_outputs_and_what_ran_before_17_4200(insert_job):
    jid = await insert_job(status="running")
    ran = "## Run this\n...\n## Executed on laptop-runner (supervised, operator-approved)\n$ mkdir -p /srv/job\n\n## Verify\n"
    await _node(jid, "T1", 0, "Shell", "done", ran, "Create folder")
    await _node(jid, "T4", 3, "LLM", "done", "## The 20 questions\nQ1 ...", "Author questions")
    await _node(jid, "T3", 2, "LLM", "done", "not a dependency", "Map rules")
    await _node(jid, "T5", 4, "Shell", "pending", title="Place options")
    async with async_session() as db:
        node = await with_plan_scope(db, jid, {"node_key": "T5", "execution_order": 4, "depends_on": ["T4"]})
    assert [(h.name, h.kind) for h in node["held_files"]] == [("T4.md", "output")]
    assert node["held_files"][0].path == f"/tmp/scaffold-{jid[:8]}-T4.md"
    assert node["plan_ran"] == ["T1: mkdir -p /srv/job"]


@pytest.mark.asyncio
async def test_a_step_gets_every_output_it_builds_on_not_only_direct_17_4210(insert_job):
    """Live (T8, 02:40): T8 depends on T7 (the approval) only, and asked where T6's approved review file was."""
    jid = await insert_job(status="running")
    async with async_session() as db:
        for key, order, tool, status, deps, out in (
                ("T6", 5, "LLM", "done", [], "## Q1 review file"), ("T7", 6, "LLM", "done", ["T6"], "Approved"),
                ("T9", 7, "LLM", "done", [], "not built on"), ("T8", 8, "Shell", "pending", ["T7"], None)):
            await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool, "
                "prompt_template, output_text) VALUES (:j, :k, :k, 'task', :s, :d, :o, :t, 'p', :out)"),
                {"j": jid, "k": key, "s": status, "d": deps, "o": order, "t": tool, "out": out})
        await db.commit()
        from app.modules.held_files import upstream_outputs
        held = await upstream_outputs(db, jid, {"node_key": "T8", "depends_on": ["T7"]})
    assert [h.name for h in held] == ["T6.md", "T7.md"]
