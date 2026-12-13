"""§17.2445 — every pytest summary line is read as a sandbox verdict: warnings, skipped-last, xfail, errors in any order.

Before: `_PYTEST_COUNTS_RE` fixed the order failed/passed/skipped/errors and knew no warnings, so the routine
'3 failed, 19 passed, 4 warnings in 2.4s' gave None ("not a sandbox verdict") and the §17.2002 kept-tests drop was
skipped; '2 failed, 5 passed, 1 warning, 2 errors' read (2, 0).
"""
import pytest

from app.modules import engine_plan as ep


@pytest.mark.parametrize("line,want", [
    ("3 failed, 19 passed, 4 warnings in 2.42s", (3, 19)),
    ("===== 3 failed, 19 passed, 4 warnings in 2.42s =====", (3, 19)),
    ("2 failed, 5 passed, 1 warning, 2 errors in 1.10s", (4, 5)),
    ("19 passed, 1 skipped in 1.0s", (0, 19)),
    ("1 failed, 7 passed, 2 skipped, 1 xfailed, 1 xpassed, 3 deselected in 0.9s", (1, 7)),
    ("12 passed, 1 warning in 100.92s (0:01:40)", (0, 12)),
    ("5 errors in 0.31s", (5, 0)),
    ("1 failed, 23 errors in 2.55s", (24, 0)),
])
def test_every_summary_shape(line, want):
    assert ep.sandbox_counts("…\nFAILED tests/x.py::t - boom\n" + line) == want


def test_the_last_summary_wins_and_prose_is_not_a_verdict():
    two = "first run: 3 failed, 1 passed in 1.0s\nrerun: 1 failed, 3 passed, 2 warnings in 1.2s"
    assert ep.sandbox_counts(two) == (1, 3)
    assert ep.sandbox_counts("§17.1749 this step writes code … reaches for things in 3s") is None
    assert ep.sandbox_counts("4 warnings in 0.5s") is None                   # no test outcome at all
