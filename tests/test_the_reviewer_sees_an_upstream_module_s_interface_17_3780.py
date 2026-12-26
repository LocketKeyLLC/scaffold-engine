"""§17.3780 — an upstream module too long to show whole reaches the code reviewer as its interface, not its head.

Live (job 62bcf026 T10, 2026-12-26 21:32 UTC): the reporter's reviewer was shown harness.py's first 2,000 chars (the
embedded task set) and "# … (truncated)". `emit_report` and the shape of the file it writes never reached it, so it
passed a reporter that joins the harness's mismatch dicts as strings. The harness below is the live T9 output.
"""
from __future__ import annotations

import pathlib

from app.modules import execution_verify as ev

FIX = pathlib.Path(__file__).parent / "fixtures"
T9 = (FIX / "t9_harness_matching_t5_2026_12_26.txt").read_text()
T8 = (FIX / "t8_baseline_2026_12_26.txt").read_text()


def test_a_long_module_is_shown_as_its_interface():
    (key, code), = ev.collect_upstream_code({"T9": (T9, 0.9)})
    assert key == "T9"
    assert "def emit_report(" in code and "def run_engine_at_tau(" in code
    assert "mismatches[…]{letter, rule, expected}" in code             # what each mismatch holds
    assert "interface only" in code and "(truncated)" not in code
    assert len(code) <= ev._UPSTREAM_INTERFACE_CAP + 40
    assert "```" not in code                                            # the caller fences it


def test_a_short_module_is_shown_whole():
    (key, code), = ev.collect_upstream_code({"T8": (T8, 0.9)})
    assert "interface only" not in code and "(truncated)" not in code
    assert code.strip() in T8


def test_unparseable_code_is_cut_as_before():
    bad = "```python\n" + "def broken(:\n" + "x = 1\n" * 800 + "```"
    (key, code), = ev.collect_upstream_code({"T1": (bad, 0.9)})
    assert code.endswith("# … (truncated)") and len(code) < 2100
