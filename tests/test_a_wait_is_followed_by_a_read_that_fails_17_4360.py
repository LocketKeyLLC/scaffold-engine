"""§17.4360 — a block that waits for a file is followed by a line (or, when the waits end it, a check) that fails
while the file is still missing, so a wait that ran out fails the step instead of passing silently.

Live (job c937f020 T12 "Run harness scoring", fourth draft, 2027-01-02): two waits (340 s) for a scores.json that 20
scoring calls at ~22 s take ~440 s to write, then `cat /tmp/t12_score.log`, then `harness.run(use_ollama=True)`
started -- which with no scores.json yet scores everything again alongside the first run -- one wait, `cat` of its log,
and checks that pass either way (tests/fixtures/c937f020_t12_waits_2027_01_02.json; the home folder masked).
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path

from app.modules import run_gates
from app.modules import supervised_runs as sr

T12 = json.loads((Path(__file__).parent / "fixtures" / "c937f020_t12_waits_2027_01_02.json").read_text())
CMDS, VERIFY = T12["commands"], T12["verify"]
DIR = "/home/operator/bench/trap-benchmark"
SCORES, CMP = f"{DIR}/scores.json", f"{DIR}/benchmark_comparison.json"


def _wait(path: str) -> str:
    return f"timeout 170 sh -c 'until test -f {path}; do sleep 10; done' || true"


def test_the_live_block_is_refused_after_its_first_waits():
    refused = sr.waits_with_nothing_failing_after(CMDS, VERIFY)
    assert len(refused) == 1
    r = refused[0]
    assert r["command"] == "cat /tmp/t12_score.log"
    assert f"`{SCORES}`" in r["why"] and "line 7" in r["why"] and f"`test -s {SCORES}`" in r["why"]
    assert any(m in r["why"] for m in sr._SHAPE_REFUSALS)
    assert sr._WHOSE_GAP["waits for a file, and nothing after the waits fails when it is still missing"] == "drafter"


def test_each_wait_followed_by_a_failing_read_passes():
    fixed = list(CMDS)
    fixed.insert(6, f"test -s {SCORES}")                # after the scoring waits
    fixed.insert(10, f"test -s {CMP}")                  # after the run's wait
    assert sr.waits_with_nothing_failing_after(fixed, VERIFY) == []


def test_the_second_wait_is_judged_too_and_a_check_can_close_the_block():
    second = CMDS[:5] + [f"test -s {SCORES}"] + CMDS[7:9] + ["cat /tmp/t12_run.log"]
    refused = sr.waits_with_nothing_failing_after(second, VERIFY)
    assert refused and f"`{CMP}`" in refused[0]["why"]
    ends = ["nohup x > /tmp/l 2>&1 &", _wait(CMP), _wait(CMP)]
    refused = sr.waits_with_nothing_failing_after(ends, ["cat /tmp/l"])
    assert refused and "the block ends with the waits" in refused[0]["why"]
    assert sr.waits_with_nothing_failing_after(ends, [f"test -s {CMP} && echo present"]) == []


def test_a_read_that_passes_anyway_is_not_a_failing_read():
    for soft in (f"test -f {SCORES} && echo DONE || echo RUNNING", f"ls -l {SCORES} || true", f"cat {SCORES}; true"):
        cmds = ["nohup x > /tmp/l 2>&1 &", _wait(SCORES), soft]
        assert sr.waits_with_nothing_failing_after(cmds), soft
    for hard in (f"test -s {SCORES}", f"cat {SCORES}", f"python3 -c \"import json; json.load(open('{SCORES}'))\"",
                 f"[ -s {SCORES} ] && echo ready"):
        assert sr.waits_with_nothing_failing_after(["nohup x > /tmp/l 2>&1 &", _wait(SCORES), hard]) == [], hard
    # a loop that is not a wait for a file, and no wait at all
    assert sr.waits_with_nothing_failing_after(["for i in 1 2 3; do sleep 1; done", "echo ok"]) == []
    assert sr.waits_with_nothing_failing_after(["echo hi"], []) == []


def test_the_shape_the_time_limit_rule_teaches_passes():
    taught = ["cd /srv/job && nohup python3 run.py > /tmp/run.log 2>&1 &",
              "timeout 170 sh -c 'until test -f /srv/job/out.json; do sleep 10; done' || true",
              "timeout 170 sh -c 'until test -f /srv/job/out.json; do sleep 10; done' || true",
              "cat /srv/job/out.json"]
    assert sr.waits_with_nothing_failing_after(taught, ["test -f /srv/job/out.json"]) == []


def test_frame_run_runs_the_check_and_the_gate_is_registered():
    assert "waits_with_nothing_failing_after(cmds, verify)" in inspect.getsource(sr.frame_run)
    assert "waits_with_nothing_failing_after" in {g.name for g in run_gates.RUN_GATES}
