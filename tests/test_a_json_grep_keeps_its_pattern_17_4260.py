"""§17.4260 — the JSON-spacing repair keeps what the drafted pattern meant, and a quoted value in a Verify bullet is
never a check.

Live (job c937f020 T8, 2027-01-02 13:17): the draft's `grep -o '"key_letter": "[A-D]"' …/task_set.jsonl` became
`grep -E -o '"key_letter": *"\\[A\\-D\\]"' …` -- the value escaped as fixed text, so the class matched only the literal
`[A-D]`, grep would exit 1 and stop the block; and "each a single JSON object with `"id"`, …" made `"id"` (the `id`
command) a check. The runbook and frame are the live ones (tests/fixtures/c937f020_t8_grep_and_checks_2027_01_02.json;
home folder masked).
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from app.modules import supervised_runs as sr
from app.modules.json_grep import tolerate_json_spacing

F = json.loads((Path(__file__).parent / "fixtures" / "c937f020_t8_grep_and_checks_2027_01_02.json").read_text())
LINES = ('{"id": "Q1", "key_letter": "C"}\n{"id":"Q2","key_letter":"B"}\n{"id": "Q3", "key_letter": "[A-D]"}\n'
         '{"v": "1.2"}\n{"v": "1x2"}\n{"a": "x+y"}\n{"a": "xxy"}\n')


def _out(line: str) -> list[str]:
    r = subprocess.run(["bash", "-c", line], input=LINES, capture_output=True, text=True)
    return r.stdout.splitlines()


def test_the_live_key_letter_grep_keeps_its_class():
    live = "grep -o '\"key_letter\": \"[A-D]\"'"
    assert live in F["runbook"] and any('\\[A\\-D\\]' in c for c in F["commands"])    # the live defect
    (fixed,), n = tolerate_json_spacing([live])
    assert n == 1 and fixed == "grep -E -o '\"key_letter\": *\"[A-D]\"'"
    assert _out(fixed) == ['"key_letter": "C"', '"key_letter":"B"']                  # both spacings, the class kept


def test_each_mode_means_what_it_meant():
    assert _out(tolerate_json_spacing(["grep -F '\"v\": \"1.2\"'"])[0][0]) == ['{"v": "1.2"}']          # fixed: a dot
    assert _out(tolerate_json_spacing(["grep '\"v\": \"1.2\"'"])[0][0]) == ['{"v": "1.2"}', '{"v": "1x2"}']  # basic: any
    assert _out(tolerate_json_spacing(["grep '\"a\": \"x+y\"'"])[0][0]) == ['{"a": "x+y"}']           # basic: + is text
    assert _out(tolerate_json_spacing(["grep -F '\"key_letter\": \"[A-D]\"'"])[0][0]) == ['{"id": "Q3", "key_letter": "[A-D]"}']
    (dq,), _ = tolerate_json_spacing(['grep -F "\\"v\\": \\"1.2\\""'])
    assert _out(dq) == ['{"v": "1.2"}'], dq


def test_a_quoted_value_in_a_verify_bullet_is_not_a_check():
    assert '"id"' in F["verify"]                                                      # the live defect
    checks = sr.verify_commands(F["runbook"])
    assert '"id"' not in checks
    drafted = [c.replace("grep -E -o '\"key_letter\": *\"\\[A\\-D\\]\"'", "grep -o '\"key_letter\": \"[A-D]\"'")
               for c in F["verify"] if c != '"id"']                           # the frame's checks, before the repair
    assert checks == drafted
    assert sr.verify_commands("## Verify\n\n- prints ok — `cat /etc/hostname`, then `'x'`\n") == ["cat /etc/hostname"]
