"""§17.3960 — a file from the operator's own run is attached to a step, kept across resets, and read word for word.

Live (job 62bcf026 T13, 2026-12-27): the measured run's `benchmark_comparison.json` holds every question's `warning`
and `forced` flag at every cut-off; the record was asked for them, and could not state them -- the run reached the step
only as a typed note that had dropped the flags, and the coherence check (T15) called it a reporting gap.

The fixture is that file, word for word; only the session is the test database's.
"""
from __future__ import annotations

import inspect
import json
import pathlib
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

import app.modules.execution_agent  # noqa: F401 — binds the real app.database first (see test_execution_evidence)
from app.modules import execution_agent as ea
from app.modules import execution_evidence as xe
from app.modules import node_editor
from app.modules import operator_files as of
from app.modules.prompt_assembly import build_base_prompt

RUN = (pathlib.Path(__file__).parent / "fixtures" / "benchmark_comparison_62bcf026_2026_12_27.json").read_text()


async def _seed(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'completed')"), {"id": jid})
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, status, tool, execution_order, prompt_template, "
            "output_text, tool_config) VALUES (:j, 'T13', 'Record the smoke test', 'done', 'LLM', 0, "
            "'Append to the design document what the smoke test showed.', 'the record', CAST(:tc AS JSONB))"),
            {"j": jid, "tc": json.dumps({"urls": ["https://docs.example-vendor.test/"]})})
        await db.commit()


async def _drop(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM dag_node_edits WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


async def _tool_config(jid: str) -> dict:
    from app.database import async_session
    async with async_session() as db:
        return (await db.execute(text("SELECT tool_config FROM dag_nodes WHERE job_id = :j AND node_key = 'T13'"),
                                 {"j": jid})).scalar()


@pytest.mark.integration
async def test_the_run_file_is_attached_kept_across_a_reset_and_audited():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        from app.database import async_session
        async with async_session() as db:
            out = await of.attach(db, jid, "T13", name="benchmark_comparison.json", content=RUN, edited_by="operator")
        assert out["status"] == "ok" and out["files"][0]["chars"] == len(RUN)
        async with async_session() as db:
            await node_editor.reset_node(jid, "T13", edited_by="operator", db=db)
        tc = await _tool_config(jid)
        assert tc["urls"] == ["https://docs.example-vendor.test/"]                     # the rest of the config kept
        assert of.files_of(tc)[0]["content"] == RUN                                     # word for word, after a reset
        async with async_session() as db:
            listed = await of.list_files(db, jid, "T13")
            edit = (await db.execute(text(
                "SELECT before, after FROM dag_node_edits WHERE job_id = :j AND op = 'file_attached'"),
                {"j": jid})).mappings().one()
        assert [f["name"] for f in listed["files"]] == ["benchmark_comparison.json"]
        assert edit["before"] == {"operator_files": []} and edit["after"]["operator_files"][0]["sha256"]
    finally:
        await _drop(jid)


@pytest.mark.integration
async def test_a_file_of_the_same_name_replaces_and_a_removal_keeps_its_pre_image():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        from app.database import async_session
        async with async_session() as db:
            await of.attach(db, jid, "T13", name="benchmark_comparison.json", content="{}  ", edited_by="operator")
        async with async_session() as db:
            out = await of.attach(db, jid, "T13", name="benchmark_comparison.json", content=RUN, edited_by="operator")
        assert len(out["files"]) == 1 and out["files"][0]["chars"] == len(RUN)
        async with async_session() as db:
            assert (await of.remove(db, jid, "T13", name="benchmark_comparison.json", edited_by="operator"))["files"] == []
            gone = (await db.execute(text(
                "SELECT before FROM dag_node_edits WHERE job_id = :j AND op = 'file_removed'"), {"j": jid})).scalar()
        assert gone["operator_files"][0]["content"] == RUN
        assert of.files_of(await _tool_config(jid)) == []
    finally:
        await _drop(jid)


@pytest.mark.integration
async def test_too_large_bad_name_or_unknown_step_is_refused_never_cut(monkeypatch):
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        monkeypatch.setattr(of.settings, "operator_file_max_chars", 40000)
        from app.database import async_session
        async with async_session() as db:
            big = await of.attach(db, jid, "T13", name="benchmark_comparison.json", content=RUN, edited_by="op")
            bad = await of.attach(db, jid, "T13", name="../etc/passwd", content="x", edited_by="op")
            none = await of.attach(db, jid, "T99", name="a.json", content="{}", edited_by="op")
        assert big["http_status"] == 413 and "refused, not cut" in big["error"]
        assert bad["http_status"] == 422 and none["http_status"] == 404
        assert of.files_of(await _tool_config(jid)) == []
    finally:
        await _drop(jid)


def test_the_prompt_carries_the_file_whole():
    node = {"title": "Record the smoke test", "prompt_template": "Append the record.",
            "operator_files": [{"name": "benchmark_comparison.json", "content": RUN}]}
    prompt = build_base_prompt(node, {}, autonomous=True)
    assert RUN in prompt and "FILES FROM THE OPERATOR'S OWN RUN" in prompt
    q2 = json.loads(RUN)["engine_by_tau"]["0.0"]["results"][1]                     # the flags the record lacked
    assert (q2["id"], q2["warning"], q2["forced"]) == ("Q2", False, True)
    assert build_base_prompt({"title": "t", "prompt_template": "p"}, {}, autonomous=True).count("OPERATOR'S OWN RUN") == 0


@pytest.mark.asyncio
async def test_a_value_from_the_file_is_the_operators_not_the_plans(monkeypatch):
    from app.modules import assist_evidence as ev
    monkeypatch.setattr(xe.settings, "execution_answer_verification_enabled", True)
    monkeypatch.setattr(ev.settings, "assist_answer_verification_enabled", True)
    monkeypatch.setattr(ev, "citation_report", AsyncMock(return_value=None))
    log = "ollama version is 0.12.3\nscored 20 questions"                      # what the operator's run printed
    output = "Scoring ran on Ollama 0.12.3 for all 20 questions."
    kw = dict(need=None, sources=[], brief={"title": "b", "description": "benchmark"}, input_text="",
              upstream_text="", upstream_flagged=set(), tool="LLM", node_key="T13",
              regenerate=AsyncMock(return_value=""))
    node = {"title": "Record the run", "prompt_template": "Record the measured run.",
            "operator_files": [{"name": "measured.log", "content": log}]}
    _, rep = await xe.verify_node_output(output, task_text=xe.node_task_text(node), **kw)
    assert rep["unsupported"] == [] and rep["plan_only"] == []
    bare = {"title": "Record the run", "prompt_template": "Record the measured run."}
    _, rep2 = await xe.verify_node_output(output, task_text=xe.node_task_text(bare), **kw)
    assert [u["value"] for u in rep2["unsupported"]] == ["0.12.3"]


def test_the_file_reaches_the_step_and_not_the_search_query():
    src = inspect.getsource(ea.execute_next_node)
    assert '"operator_files": _operator_files.files_of(node.get("tool_config")),' in src
    node = {"title": "Record the run", "prompt_template": "Record it.",
            "operator_files": [{"name": "benchmark_comparison.json", "content": RUN}]}
    assert RUN in xe.node_task_text(node)
    assert "benchmark_comparison" not in xe.node_need(node, {}).query
