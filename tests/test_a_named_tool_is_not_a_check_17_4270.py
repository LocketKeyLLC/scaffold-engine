"""§17.4270 — an inline Verify literal that only begins another check names the tool, never a check.

Live (job c937f020 T8, 2027-01-02 13:53): each bullet read "`wc -l` prints `20 …` — run `wc -l …/task_set.jsonl`";
bare `ls -l`, `wc -l`, `cat` and `sha256sum` became checks reading the runner's empty stdin or working folder, and a
`wc -l` answering 0 against "expects 20" could fail the step. The runbook is the live one
(tests/fixtures/c937f020_t8_named_tools_2027_01_02.json; home folder masked).
"""
from __future__ import annotations

import json
from pathlib import Path

from app.modules import supervised_runs as sr

F = json.loads((Path(__file__).parent / "fixtures" / "c937f020_t8_named_tools_2027_01_02.json").read_text())
TASK_SET = "/home/operator/bench/trap-benchmark/task_set.jsonl"


def test_the_live_verify_keeps_the_four_real_checks_only():
    assert {"ls -l", "wc -l", "cat", "sha256sum"} <= set(F["verify"])              # the live defect
    assert sr.verify_commands(F["runbook"]) == [f"ls -l {TASK_SET}", f"wc -l {TASK_SET}", f"cat {TASK_SET}",
                                                f"sha256sum {TASK_SET}"]


def test_a_check_that_begins_no_other_is_kept():
    rb = "## Verify\n\n- `systemctl is-active nginx` prints active\n- `df -h` shows room\n- `uptime`\n"
    assert sr.verify_commands(rb) == ["systemctl is-active nginx", "df -h", "uptime"]
    fenced = "## Verify\n\n```bash\nwc -l /etc/hosts\n```\n- `wc -l` prints the count\n"
    assert sr.verify_commands(fenced) == ["wc -l /etc/hosts"]                      # a fenced check names it too
    assert sr.verify_commands("## Verify\n\n- `cat` then `catalog`: `cat /etc/hosts`\n") == ["cat /etc/hosts"]
