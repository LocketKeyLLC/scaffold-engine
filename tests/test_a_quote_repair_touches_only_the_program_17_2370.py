"""§17.2370 — the §17.1270 quote repair edits only the program's own single-quoted text (review 2026-12-12,
runs2-9). Its tracker flipped on every `'`, so an apostrophe inside "…" inverted it and `\\"` in OTHER arguments
(a double-quoted header, where it IS an escape) was stripped -- while the note said "nothing else was changed"."""
from __future__ import annotations

import shlex

from app.modules import supervised_runs as sr


def test_only_the_python_program_is_repaired():
    cmd = """curl -s -H "it's \\"x\\"" http://h/api | python3 -c 'import sys; print(f"n: {dict(a=1)[\\"a\\"]}")'"""
    assert sr.payload_will_not_compile([cmd])
    fixed, repairs = sr.repair_shell_quoted_payloads([cmd])
    assert repairs and not sr.payload_will_not_compile(fixed)
    head_before, _, _ = cmd.partition("| python3")
    head_after, _, prog = fixed[0].partition("| python3")
    assert head_after == head_before                     # the header argument is byte-identical
    assert shlex.split(prog)[-1] == 'import sys; print(f"n: {dict(a=1)["a"]}")'


def test_quoted_words_that_are_not_a_program_are_never_touched():
    for cmd in ("""grep -F 'say \\"hi\\"' /etc/motd && echo "don't \\"stop\\"" """,
                """jq -r '.a' /tmp/x.json; curl -d 'k=\\"v\\"' http://h""",
                """curl -H "it's \\"x\\"" http://h"""):
        assert sr._unescape_in_single_quotes(cmd) == cmd, cmd


def test_the_printf_program_shape_is_still_repaired():
    cmd = """printf '%s\\n' 'import json' 'e={"name": 1}' 'print(f"added: {e[\\"name\\"]}")' | tee /tmp/a.py"""
    fixed = sr._unescape_in_single_quotes(cmd)
    assert 'print(f"added: {e["name"]}")' in fixed and fixed.endswith("| tee /tmp/a.py")
