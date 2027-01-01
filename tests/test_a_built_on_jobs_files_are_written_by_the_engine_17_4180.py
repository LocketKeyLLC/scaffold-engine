"""§17.4180 — a job that builds on another gets that job's finished files onto the machine from the engine itself.

Live (job c937f020 T1, 2027-01-01 21:37): the step asked the operator for job 62bcf026's folder (engine.py, harness.py,
cli.py …); no copy existed anywhere under their home. The engine holds the exact bytes (the real files:
tests/fixtures/c937f020_held_files_2027_01_01.json), so it writes them, covered by the approval, and never asks.
"""
from __future__ import annotations

import json
from pathlib import Path

from app.modules import held_files as hf
from app.modules import supervised_runs as sr

F = json.loads((Path(__file__).parent / "fixtures" / "c937f020_held_files_2027_01_01.json").read_text())
HELD = [hf.HeldFile(F["job8"], n, c) for n, c in F["files"].items()]
POLICY = {"allow": ["ANY"], "sudo": True, "can_write_files": True}
NODE = {"node_key": "T12", "title": "Run harness scoring", "execution_order": 11,
        "prompt_template": "Reuse 62bcf026 harness.py unchanged. One pass per question, temperature 0, seed 0.",
        "held_files": HELD}
COPY = """## Run this

```bash
mkdir -p /tmp/trap_bench
cp /tmp/scaffold-62bcf026-engine.py /tmp/trap_bench/engine.py
cp /tmp/scaffold-62bcf026-harness.py /tmp/trap_bench/harness.py
```

## Verify

- `sha256sum /tmp/trap_bench/harness.py`
"""


def _frame(runbook, node=NODE, policy=POLICY):
    spec = type("S", (), {"name": "laptop-runner", "headers": {}, "endpoint": "http://172.18.0.1:8790/mcp/"})()
    return sr.frame_run(node, runbook, spec, policy, inventory={"cts": {}, "vms": {}, "names": {}})


def test_the_held_files_are_the_five_finished_modules():
    assert sorted(h.name for h in HELD) == ["baseline.py", "cli.py", "engine.py", "harness.py", "reporter.py"]
    assert HELD[0].path == f"/tmp/scaffold-62bcf026-{HELD[0].name}" and len(HELD[0].sha256) == 64


def test_the_draft_is_told_the_files_are_the_engines_and_never_to_ask():
    block = hf.held_block(HELD)
    assert "never ask the operator for one" in block
    h = next(x for x in HELD if x.name == "harness.py")
    assert f"`harness.py` (from job 62bcf026): `{h.path}`, sha256 `{h.sha256}`" in block
    assert hf.held_block([]) == ""


def test_the_frame_carries_exactly_the_named_files_byte_for_byte_and_runs():
    frame = _frame(COPY)
    by_path = {f["path"]: f for f in frame["files"]}
    assert set(by_path) == {"/tmp/scaffold-62bcf026-engine.py", "/tmp/scaffold-62bcf026-harness.py"}
    assert by_path["/tmp/scaffold-62bcf026-harness.py"]["content"] == F["files"]["harness.py"]
    assert all(f.get("verbatim") for f in frame["files"])
    assert frame["refused"] == [], [r["why"][:120] for r in frame["refused"]]
    assert not frame["inputs"]                                      # nothing in the code is asked for


def test_a_draft_that_wrote_a_held_path_itself_gets_the_engines_bytes():
    forged = COPY + "\n## Write these files\n\n### /tmp/scaffold-62bcf026-engine.py\n```python\nprint('retyped')\n```\n"
    frame = _frame(forged)
    eng = [f for f in frame["files"] if f["path"] == "/tmp/scaffold-62bcf026-engine.py"]
    assert len(eng) == 1 and eng[0]["content"] == F["files"]["engine.py"]


def test_no_file_channel_or_no_held_files_changes_nothing():
    assert all(not f.get("verbatim") for f in _frame(COPY, policy={**POLICY, "can_write_files": False})["files"])
    bare = {k: v for k, v in NODE.items() if k != "held_files"}
    assert _frame(COPY, node=bare)["files"] == []
    assert hf.attach([], ["mkdir -p x"], HELD) == []


def test_filling_values_leaves_a_held_file_untouched():
    f = {"path": "/tmp/scaffold-62bcf026-x.py", "content": "print('<NOT_AN_INPUT>')", "verbatim": True}
    out, problems = sr.fill_files([f], {"NOT_AN_INPUT": "oops"})
    assert out == [f] and problems == []


def test_copying_a_held_file_is_not_a_later_steps_work():
    node = {**NODE, "node_key": "T1", "execution_order": 0, "prompt_template": "Create the job folder.",
            "plan_later": [("T13", "Generate report", "Reuse reporter.py/cli.py unchanged.")], "plan_before": ""}
    assert sr.a_later_steps_files(["cp /tmp/scaffold-62bcf026-cli.py /tmp/trap_bench/cli.py"], node) == []
    assert sr.a_later_steps_files(["python3 /tmp/trap_bench/report.md"], {**node, "held_files": []}) == []


def test_the_draft_sees_what_each_held_file_defines_17_4181():
    """Live (T2, 22:40): told names and digests only, T2 asked the operator for the task set harness.py embeds."""
    block = hf.held_block(HELD)
    assert "def ensure_task_set(" in block and "Write the embedded task set to `path` when it is missing" in block
    assert "'--task-set-path'" in block and "'--report-path'" in block and "add_parser('score'" in block
    assert "never from the operator" in block and "an option not listed here does not exist" in block
    assert all(len(hf.outline(h)) <= hf.OUTLINE_CHARS + 8 for h in HELD)
    assert hf.outline(hf.HeldFile("62bcf026", "task_set.jsonl", '{"id": "Q1"}\n')) == ""
