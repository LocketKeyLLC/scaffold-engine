"""§17.4170 — a hands-on step is drafted as ITS step of the plan, and a block doing a later step's work is refused.

Live (job c937f020 T1, 2027-01-01 19:58): "Create isolated job folder" ("Create folder only") was drafted from that
line and the whole job's brief, and its block ran the job -- froze and hashed a question file no step had written,
wrote the prediction and scored with the harness, before the questions and the operator's approval existed. The block
and the plan are the live ones (tests/fixtures/t1_whole_job_block_2027_01_01.json).
"""
from __future__ import annotations

import json
from pathlib import Path

from app.modules import supervised_runs as sr

F = json.loads((Path(__file__).parent / "fixtures" / "t1_whole_job_block_2027_01_01.json").read_text())


def _scoped(key: str) -> dict:
    plan = F["plan"]
    me = next(n for n in plan if n["node_key"] == key)
    node = dict(me)
    node["plan_later"] = [(n["node_key"], n["title"], sr._node_text(n)) for n in plan
                          if n["execution_order"] > me["execution_order"]]
    node["plan_before"] = "\n".join(sr._node_text(n) for n in plan if n["execution_order"] < me["execution_order"])
    return node


def test_the_live_t1_block_is_refused_naming_the_later_steps():
    refused = sr.a_later_steps_files(F["commands"], _scoped("T1"))
    assert len(refused) == 1
    why = refused[0]["why"]
    assert why.startswith("is the work of a later step")
    assert "`harness.py` (T12)" in why and "`cli.py` (T13)" in why
    assert "harness.py" in refused[0]["command"]
    assert any(m in why for m in sr._SHAPE_REFUSALS)            # redrafted, not parked (a shape refusal)


def test_t1s_own_work_and_the_files_its_text_names_pass():
    node = _scoped("T1")
    assert sr.a_later_steps_files(["mkdir -p <NEW_JOB_DIR>"], node) == []
    assert sr.a_later_steps_files(["ls -l <JOB_62BCF026_DIR>/task_set.jsonl"], node) == []   # T1's own text names it


def test_a_later_step_may_work_on_what_the_steps_before_it_name():
    # T12 runs harness.py (its own text) on task_set.jsonl (named by T1/T8, before it): nothing later's
    assert sr.a_later_steps_files(["python3 harness.py --task-set-path task_set.jsonl"], _scoped("T12")) == []


def test_no_plan_no_refusal_and_no_block():
    bare = {k: v for k, v in _scoped("T1").items() if k not in ("plan_later", "plan_before")}
    assert sr.a_later_steps_files(F["commands"], bare) == []
    assert sr.plan_scope_block(bare) == ""


def test_the_draft_is_told_its_step_and_the_later_ones():
    block = sr.plan_scope_block(_scoped("T1"))
    assert 'THIS STEP ONLY: T1 "Create isolated job folder"' in block
    assert '- T7 "Obtain operator approval"' in block and '- T12 "Run harness scoring"' in block
    assert "Do not do a later step's work" in block
    assert "T1 \"" not in block.split("These come AFTER")[1]       # itself is not listed as later
