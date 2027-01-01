"""§17.4160 — a step revising its draft is shown what of an input that finished again is new since the draft read it.

Live (job 62bcf026 T13, 2027-01-01 15:17): T12 ran in the engine's sandbox again -- its record now dated, three
commands, "Result: all 3 commands exited 0." T13 was told only that T12 had finished again, and returned its draft
("### 3.1 Smoke test, 2026-12-27", "Both commands exited 0") byte for byte. The texts are the live ones
(tests/fixtures/t12_sandbox_rerun_2027_01_01.json).
"""
from __future__ import annotations

import json
from pathlib import Path

from app.modules import decision_pause as dp

F = json.loads((Path(__file__).parent / "fixtures" / "t12_sandbox_rerun_2027_01_01.json").read_text())
T12 = ("T12", "Smoke-test the program")


def test_the_live_rerun_shows_the_date_the_third_command_and_the_result():
    fresh = dp.new_input_lines(F["before"], F["after"])
    assert fresh[0].startswith("Run in the engine's sandbox on 2027-01-01 at 15:16 UTC")
    assert any(ln.startswith("3. `python harness.py` — exit code 0") for ln in fresh)
    assert fresh[-1] == "Result: all 3 commands exited 0."                     # the last line survives the cut
    assert len(fresh) == dp._INPUT_HEAD + 1 + dp._INPUT_TAIL
    assert fresh[dp._INPUT_HEAD] == "… (3 more new lines not shown)"


def test_nothing_new_or_unknown_is_nothing():
    assert dp.new_input_lines(F["after"], F["after"]) == []
    assert dp.new_input_lines("", F["after"]) == [] and dp.new_input_lines(F["before"], "") == []
    assert dp.new_input_lines("a\nb", "b\na\n  a") == []                     # order and whitespace aside
    assert dp.new_input_lines("a", "a\nb\nc") == ["b", "c"]                    # under the cap: all, uncut


def test_the_writer_is_told_the_lines_and_the_old_note_is_unchanged_without_them():
    shown = [(*T12, dp.new_input_lines(F["before"], F["after"]))]
    block = dp.changed_since_block([T12], shown)
    plain = dp.changed_since_block([T12])
    assert block.startswith(plain) and plain == dp.changed_since_block([T12], [])
    assert "does not reflect them yet" in block and '> Result: all 3 commands exited 0.' in block
    assert 'T12 "Smoke-test the program":\n> Run in the engine' in block
    assert dp.changed_since_block([], shown) == ""                            # no change named: no lines either


def test_the_reviewer_is_told_the_lines():
    shown = [(*T12, dp.new_input_lines(F["before"], F["after"]))]
    check = dp.changed_inputs_check(shown)
    assert "has not followed them" in check and "- Result: all 3 commands exited 0." in check
    assert dp.changed_inputs_check([]) == ""
