"""§17.4310 — a draft the engine runs is told the time each command gets and how to wait past it, and a block that
starts work in the background and reads what it writes with no wait between is refused (a shape refusal: the step is
redrafted).

Live (job c937f020 T12 "Run harness scoring", 2027-01-02): scoring 20 questions with qwen3:4b on CPU takes minutes,
longer than the 180 s the runner gives a command. The drafter started `nohup python3 harness.py … &`, then at once
read `benchmark_comparison.json` ("re-run step 4 as needed") and ran a `python3 -c` over it: the runner runs each
command once, so the file was read before it could exist (tests/fixtures/c937f020_t12_background_read_2027_01_02.json;
the home folder masked).
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path

from app.modules import run_gates
from app.modules import supervised_runs as sr
from app.modules.assist_supervised import RUN_COMMAND_TIMEOUT_S

FX = Path(__file__).parent / "fixtures"
T12 = json.loads((FX / "c937f020_t12_background_read_2027_01_02.json").read_text())
DIR = "/home/operator/bench/trap-benchmark"
OUT = f"{DIR}/benchmark_comparison.json"
WAIT = f"timeout 170 sh -c 'until test -f {OUT}; do sleep 10; done' || true"


def test_the_live_block_is_refused_at_its_first_read():
    refused = sr.reads_before_the_background_work_ends(T12["commands"], T12["verify"])
    assert len(refused) == 1
    r = refused[0]
    assert r["command"].startswith(f"test -f {OUT}")
    assert "nohup python3 harness.py" in r["why"] and f"reads `{OUT}`" in r["why"]
    assert "timeout 170 sh -c 'until test -f" in r["why"]
    assert any(m in r["why"] for m in sr._SHAPE_REFUSALS)                  # redrafted, not parked
    assert sr._WHOSE_GAP["reads what it started in the background before it can have ended"] == "drafter"


def test_the_live_block_with_waits_passes():
    cmds = list(T12["commands"])
    cmds[3:4] = [WAIT, WAIT, WAIT]
    assert sr.reads_before_the_background_work_ends(cmds, T12["verify"]) == []


def test_the_log_it_writes_counts_and_checks_count_when_no_command_waits():
    start = f"cd {DIR} && nohup python3 harness.py > /tmp/t12_run.log 2>&1 &"
    hit = sr.reads_before_the_background_work_ends([start, "tail -n 20 /tmp/t12_run.log"])
    assert hit and "/tmp/t12_run.log" in hit[0]["why"]
    hit = sr.reads_before_the_background_work_ends([start], [f"test -f {OUT}"])
    assert hit and hit[0]["command"] == f"test -f {OUT}"
    assert sr.reads_before_the_background_work_ends([start, WAIT], [f"test -f {OUT}"]) == []


def test_what_is_not_the_shape_is_left_alone():
    ok = [
        # a service started detached and read over the network: nothing it writes is read
        (["nohup node /opt/app/server.js > /tmp/app.log 2>&1 &", "curl -s http://127.0.0.1:3000/health"], []),
        # `&&` and `2>&1` are not a background start
        ([f"cd {DIR} && python3 harness.py > /tmp/run.log 2>&1", "tail -n 20 /tmp/run.log"], [f"test -f {OUT}"]),
        # a read BEFORE the start
        ([f"sha256sum {DIR}/task_set.jsonl", f"cd {DIR} && nohup python3 harness.py > /tmp/r.log 2>&1 &", WAIT], []),
        # started in /tmp: a folder every step shares, so only its own redirect target counts
        (["cd /tmp && nohup python3 x.py > /tmp/x.log 2>&1 &", "ls /tmp/other.txt"], []),
        # an `&` inside quotes
        (["echo 'a &'", f"cat {OUT}"], []),
    ]
    for cmds, verify in ok:
        assert sr.reads_before_the_background_work_ends(cmds, verify) == [], cmds


def test_the_rule_names_the_limit_the_runner_is_given_and_the_shape_the_gate_wants():
    rule = sr.long_work_rule()
    assert sr._RUN_BUDGET_S == RUN_COMMAND_TIMEOUT_S
    assert f"after {RUN_COMMAND_TIMEOUT_S} s" in rule
    assert "nohup <command> > /tmp/<name>.log 2>&1 &" in rule
    assert "timeout 170 sh -c 'until test -f <what it writes last>; do sleep 10; done' || true" in rule
    # the shape the rule teaches is one the gate lets through
    taught = ["cd /srv/job && nohup python3 run.py > /tmp/run.log 2>&1 &",
              "timeout 170 sh -c 'until test -f /srv/job/out.json; do sleep 10; done' || true",
              "cat /srv/job/out.json"]
    assert sr.reads_before_the_background_work_ends(taught, ["test -f /srv/job/out.json"]) == []


def test_only_a_draft_the_engine_runs_is_told_and_frame_run_runs_the_check():
    src = inspect.getsource(sr.draft_runbook)
    i = src.index("prompt += long_work_rule()")
    assert "if for_channel:" in src[i - 200:i]
    assert "reads_before_the_background_work_ends(cmds, verify)" in inspect.getsource(sr.frame_run)
    assert "reads what it started in the background before it can have ended" in sr._SHAPE_REFUSALS
    assert "reads_before_the_background_work_ends" in {g.name for g in run_gates.RUN_GATES}
