"""§17.4070 — a finished step's evidence footer is re-read with the current value rules, without running it again.

Live (job 62bcf026, 2026-12-29): T2-T5 and T16 still showed the cut-offs `0.05` / `0.10` / `0.25`, the quiz choice
`1.12 km/s` and the score `rated 1.00` as unconfirmed release versions -- footers computed before §17.3900-4060 taught
the rules otherwise. Clearing them meant rerunning the step, which has the model redraw approved text. The fixtures
are T4's text and its stored evidence, as they were.
"""
from __future__ import annotations

import json
from pathlib import Path

from app.modules.execution_evidence import recheck_summary

FIX = Path(__file__).parent / "fixtures"
T4_TEXT = (FIX / "t4_benchmark_protocol_2026_12_29.txt").read_text()
T4_EV = json.loads((FIX / "t4_stale_evidence_2026_12_29.json").read_text())


def test_the_live_t4_footer_is_cleared():
    assert T4_EV["plan_only"] and T4_EV["unsupported"] == ["1.12"] and T4_EV["footer"]
    new, dropped = recheck_summary(T4_EV, T4_TEXT, tool="LLM")
    assert sorted(dropped) == ["0.05", "0.10", "0.25", "1.12"]
    assert new["plan_only"] == [] and new["unsupported"] == [] and new["footer"] == ""
    assert new["checked"] is True and new["regenerated"] is T4_EV["regenerated"]


def test_the_t16_score_is_dropped():
    ev = {"checked": True, "plan_only": ["1.00"], "unsupported": [],
          "footer": "\n\n---\nℹ️ **From the plan, not yet confirmed on your system** — `1.00` (version). If any of "
                    "these is not what your system actually shows, tell me."}
    text = "every candidate except the one qwen3:4b rated 1.00 carries an exact 0.00 score"
    new, dropped = recheck_summary(ev, text, tool="LLM")
    assert dropped == ["1.00"] and new["footer"] == ""


def test_a_value_still_read_stays_flagged_and_other_lines_are_kept():
    shape = "⚠️ **Command mismatch** — these pair an interpreter with a file it cannot run: `python run.sh`"
    ev = {"checked": True, "plan_only": ["1.10", "0.25"], "unsupported": ["2.35"],
          "footer": "\n\n---\nℹ️ **From the plan, not yet confirmed on your system** — `1.10` (version), `0.25` "
                    "(version). If any of these is not what your system actually shows, tell me.\n" + shape
                    + "\n⚠️ **Unverified specifics** — these values appear in no source: `2.35` (version)"}
    text = "Install sshpass 1.10 on libc 2.35, then run with the cut-off at 0.25."
    new, dropped = recheck_summary(ev, text, tool="LLM")
    assert dropped == ["0.25"]
    assert new["plan_only"] == ["1.10"] and new["unsupported"] == ["2.35"]
    assert "`1.10` (version)." in new["footer"] and "0.25" not in new["footer"]
    assert shape in new["footer"] and "`2.35` (version)" in new["footer"]


def test_a_footer_left_with_only_other_lines_keeps_them():
    shape = "⚠️ **Command mismatch** — `python run.sh`"
    ev = {"checked": True, "plan_only": ["0.05"], "unsupported": [],
          "footer": "\n\n---\nℹ️ **From the plan, not yet confirmed on your system** — `0.05` (version).\n" + shape}
    new, dropped = recheck_summary(ev, "a cut-off of 0.05", tool="LLM")
    assert dropped == ["0.05"] and new["footer"] == "\n\n---\n" + shape


def test_unchecked_evidence_is_left_alone():
    assert recheck_summary({"checked": False}, "x 1.10", tool="LLM") == ({"checked": False}, [])
    assert recheck_summary(None, "x", tool="LLM") == ({}, [])
