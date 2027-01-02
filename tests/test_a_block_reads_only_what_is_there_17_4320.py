"""§17.4320 / §17.4330 — a block reads only files that are there when it reads them.

Live (job c937f020 T12 "Run harness scoring", second draft, 2027-01-02):
- §17.4320: step 2 ran `sha256sum -c /tmp/trap-engine.sha256`, and only step 3 wrote that list (`printf … | tee
  /tmp/trap-engine.sha256`).
- §17.4330: step 1 ran `… && test -s prediction.txt && …`. Only T10's text said "This text is written to the new job
  folder as `prediction.txt`"; T10 is an LLM step and ran nothing, and no step that ran wrote it.
(tests/fixtures/c937f020_t12_unwritten_claim_2027_01_02.json: the block, T10's output and what T1-T11 ran; the home
folder masked.)
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path

from app.modules import held_files as hf
from app.modules import run_gates
from app.modules import supervised_runs as sr

FX = json.loads((Path(__file__).parent / "fixtures" / "c937f020_t12_unwritten_claim_2027_01_02.json").read_text())
CMDS, VERIFY = FX["commands"], FX["verify"]
DIR = "/home/operator/bench/trap-benchmark"
T10 = hf.HeldFile("c937f020", "T10.md", FX["t10_output"], kind="output")
T6 = hf.HeldFile("c937f020", "T6.md", "## Q1\nThe review, saved as review notes.\n", kind="output")
NODE = {"node_key": "T12", "held_files": [T6, T10], "plan_ran": FX["plan_ran"]}


# ── §17.4320 ────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_live_block_reads_the_hash_list_before_it_is_written():
    refused = sr.reads_a_file_a_later_command_writes(CMDS)
    assert len(refused) == 1
    r = refused[0]
    assert r["command"].endswith("sha256sum -c /tmp/trap-engine.sha256")
    assert "line 2 (" in r["why"] and "reads `/tmp/trap-engine.sha256`" in r["why"]
    assert "only line 3 of the block writes it" in r["why"]
    assert any(m in r["why"] for m in sr._SHAPE_REFUSALS)
    assert sr._WHOSE_GAP["reads a file before the command that writes it"] == "drafter"


def test_written_first_it_passes():
    fixed = list(CMDS)
    fixed[1], fixed[2] = fixed[2], fixed[1]
    assert sr.reads_a_file_a_later_command_writes(fixed) == []


def test_each_write_is_seen_and_a_clear_or_a_later_read_is_not_a_read_first():
    for write in ("echo x > /tmp/a.txt", "printf 'x' | sudo tee -a /tmp/a.txt", "cp /etc/hosts /tmp/a.txt",
                  "install -m 600 /etc/hosts /tmp/a.txt", "touch /tmp/a.txt"):
        assert sr.reads_a_file_a_later_command_writes(["cat /tmp/a.txt", write]), write
        assert sr.reads_a_file_a_later_command_writes([write, "cat /tmp/a.txt"]) == [], write
    ok = [
        ["rm -f /tmp/a.txt", "echo x > /tmp/a.txt"],                    # cleared, then written
        ["cat /tmp/a.txt.bak", "echo x > /tmp/a.txt"],                  # another file
        ["echo x > /tmp/a.txt", "cat /tmp/a.txt", "echo y >> /tmp/a.txt"],   # written first
        ["cat a.txt", "echo x > a.txt"],                                # relative: the folder cannot be told
        ["cat /tmp/x 2>/dev/null", "true"],
        # a file that already exists, backed up and then replaced (live: ADD149's Caddyfile)
        ["cp -a /etc/caddy/Caddyfile /etc/caddy/Caddyfile.bak", "printf 'x' | tee /etc/caddy/Caddyfile"],
    ]
    for cmds in ok:
        assert sr.reads_a_file_a_later_command_writes(cmds) == [], cmds
    # a scratch file an earlier step's run made is already there
    made = {"plan_ran": ["T3: printf 'x' | tee /tmp/a.txt"]}
    assert sr.reads_a_file_a_later_command_writes(["cat /tmp/a.txt", "echo x > /tmp/a.txt"], made) == []


# ── §17.4330 ────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_live_block_reads_the_prediction_only_t10s_text_wrote():
    assert not any("prediction.txt" in r for r in FX["plan_ran"])             # no step that ran wrote it
    refused = sr.a_file_only_a_step_that_ran_nothing_wrote(CMDS, VERIFY, NODE)
    assert len(refused) == 1
    r = refused[0]
    assert "test -s prediction.txt" in r["command"]
    assert "step T10's text says was written" in r["why"] and "reads `prediction.txt`" in r["why"]
    assert f"`cp {T10.path} <folder>/prediction.txt`" in r["why"]
    assert any(m in r["why"] for m in sr._SHAPE_REFUSALS)
    assert sr._WHOSE_GAP["says was written:"] == "drafter"


def test_copied_into_place_first_it_passes_and_the_held_output_is_written():
    fixed = [f"cp {T10.path} {DIR}/prediction.txt"] + CMDS
    assert sr.a_file_only_a_step_that_ran_nothing_wrote(fixed, VERIFY, NODE) == []
    attached = hf.attach([], fixed, NODE["held_files"])
    assert [f["path"] for f in attached] == [T10.path] and attached[0]["verbatim"]


def test_what_a_step_that_ran_made_or_no_step_claimed_is_left_alone():
    # task_set.jsonl, task_set.sha256 and the five files: T2/T8/T9 ran and made them; benchmark_comparison.json: the
    # harness writes it, and no step's text says it was written
    no_claim = [c for c in CMDS if "prediction.txt" not in c]
    assert sr.a_file_only_a_step_that_ran_nothing_wrote(no_claim, [v for v in VERIFY if "prediction" not in v], NODE) == []
    assert sr.a_file_only_a_step_that_ran_nothing_wrote(CMDS, VERIFY, {**NODE, "held_files": []}) == []
    code = hf.HeldFile("62bcf026", "harness.py", "# results written to prediction.txt\n")   # a job's code, not a step's text
    assert sr.a_file_only_a_step_that_ran_nothing_wrote(CMDS, VERIFY, {**NODE, "held_files": [code]}) == []
    ran = {**NODE, "plan_ran": FX["plan_ran"] + [f"T11: printf 'x' | tee {DIR}/prediction.txt"]}
    assert sr.a_file_only_a_step_that_ran_nothing_wrote(CMDS, VERIFY, ran) == []


def test_frame_run_runs_both_and_both_are_registered():
    src = inspect.getsource(sr.frame_run)
    assert "reads_a_file_a_later_command_writes(cmds, node)" in src
    assert "a_file_only_a_step_that_ran_nothing_wrote(cmds, verify, node)" in src
    names = {g.name for g in run_gates.RUN_GATES}
    assert {"reads_a_file_a_later_command_writes", "a_file_only_a_step_that_ran_nothing_wrote"} <= names
