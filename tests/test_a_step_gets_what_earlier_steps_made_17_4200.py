"""§17.4200 — a step gets what this job's earlier steps made: their outputs as engine-written files, and what they ran
on the machine; and a copy onto itself is refused.

Live (job c937f020 T5, 2027-01-02 01:20): the placement script read `<BENCH_DIR>/source.json` -- "the T4 question
content ... from a JSON file the operator supplies" -- asked for `<BENCH_DIR>` "e.g. ~/bench-62bcf026b" although T1
and T2 had made and used the job's folder, and copied engine.py onto itself. The run records and the frame are the live
ones (tests/fixtures/c937f020_t5_earlier_steps_2027_01_02.json; the home folder masked).
"""
from __future__ import annotations

import json
from pathlib import Path

from app.modules import held_files as hf
from app.modules import supervised_runs as sr

F = json.loads((Path(__file__).parent / "fixtures" / "c937f020_t5_earlier_steps_2027_01_02.json").read_text())
FOLDER = "/home/operator/bench/trap-benchmark"


def test_the_machine_record_is_what_t1_and_t2_ran_with_values_filled_in():
    ran = sr.machine_record(F["rows"])
    assert f"T1: mkdir -p {FOLDER}" in ran
    assert any(r.startswith("T2: cp /tmp/scaffold-62bcf026-harness.py " + FOLDER) for r in ran)
    assert not any(" write " in r or r.split(": ", 1)[1].startswith("write ") for r in ran)   # engine writes, not commands


def test_the_draft_is_told_to_reuse_the_folder_not_ask_for_it():
    node = {"node_key": "T5", "title": "Apply seed-0 option placement",
            "plan_later": [("T6", "Write reviewable plain file", "")], "plan_ran": sr.machine_record(F["rows"])}
    block = sr.plan_scope_block(node)
    assert "ALREADY RAN ON THIS MACHINE" in block and f"- T1: mkdir -p {FOLDER}" in block
    assert "never ask the operator for a folder or file that is here" in block
    assert sr.ran_block({"plan_ran": []}) == ""


def test_an_earlier_steps_output_is_a_held_file_the_block_can_name():
    t4 = hf.HeldFile("c937f020", "T4.md", "## The 20 questions\n**Q1 — R1** …", kind="output")
    block = hf.held_block([t4])
    assert "EARLIER STEPS' OUTPUTS ON THE MACHINE" in block and "`/tmp/scaffold-c937f020-T4.md`" in block
    assert "never ask the operator to supply or retype it" in block
    assert "FILES THIS JOB BUILDS ON" not in block                       # no other job's files: that part is absent
    files = hf.attach([], [f"python3 /tmp/place.py {t4.path} {FOLDER}"], [t4])
    assert files == [{"path": t4.path, "content": t4.content, "verbatim": True}]


def test_the_live_self_copy_is_refused_and_a_real_copy_is_not():
    refused = sr.copies_onto_itself(F["t5_commands"])
    assert len(refused) == 1 and refused[0]["why"].startswith("copies a file onto itself")
    assert any(m in refused[0]["why"] for m in sr._SHAPE_REFUSALS)       # redrafted, not parked
    assert sr.copies_onto_itself([f"cp /tmp/scaffold-62bcf026-engine.py {FOLDER}/engine.py"]) == []
    assert sr.copies_onto_itself(["sudo cp -p /a/x /a/x/ && echo ok"]) != []
    assert sr.copies_onto_itself(["cp -r /a /b /c"]) == []              # several sources: not this shape
