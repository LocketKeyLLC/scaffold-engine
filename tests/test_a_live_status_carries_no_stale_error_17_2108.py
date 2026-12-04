"""§17.2108 — a job that leaves failed/blocked/cancelled for a live status carries no stale error_summary.

Live (2026-12-04): a job stood ``awaiting_decision`` (waiting on the operator's keys) while ``jobs.error_summary``
still held a weeks-old "the model account's usage limit is reached … HTTP 429". Nothing cleared it on the way out of
the block, so a later ``blocked`` with no new summary would have shown that 429 as its cause (``/results`` prints
error_summary as THE reason for failed/blocked/cancelled; ``recovery.next_actions_for`` keys actions off it).

The rule lives in ``job_state.transition`` (every status write's shared layer); the raw ``UPDATE jobs SET status``
sites the ratchet still allows are gated to carry the same clause.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest

from app.modules.job_state import (
    CLEAR_STALE_ERROR_SUMMARY_SQL,
    ERROR_SUMMARY_KEEPING_STATUSES,
    JOB_STATUSES,
    clears_error_summary,
    transition,
)

JID = "00000000-0000-0000-0000-00000000b2d8"
STALE = "[role=model_general provider=ollama] the model account's usage limit is reached (m:cloud): HTTP 429"
LIVE_TARGETS = ("awaiting_decision", "executing", "running", "assisted_executing", "refining", "planning",
                "awaiting_assist", "completed")


class FakeSession:
    """Records every (sql, params); the UPDATE returns (prior_status, prior_error)."""

    def __init__(self, first_row=("blocked", STALE)):
        self.calls: list[tuple[str, dict]] = []
        self.first_row = first_row

    async def execute(self, stmt, params=None):
        self.calls.append((str(stmt), dict(params or {})))
        outer = self

        class R:
            def first(self_inner):
                return outer.first_row

            def scalar(self_inner):
                return "blocked"

        return R()


def _set_clause(sql: str) -> str:
    one = " ".join(sql.split())
    return one.split(" SET ", 1)[1].split(" FROM ", 1)[0]


def test_the_keeping_set_is_exactly_the_statuses_whose_error_is_their_reason():
    assert ERROR_SUMMARY_KEEPING_STATUSES == {"failed", "blocked", "cancelled"}
    assert ERROR_SUMMARY_KEEPING_STATUSES <= JOB_STATUSES
    cleared = {s for s in JOB_STATUSES if clears_error_summary(s)}
    assert cleared == JOB_STATUSES - {"failed", "blocked", "cancelled"}
    assert {"awaiting_decision", "completed", "executing", "assisted_paused"} <= cleared


@pytest.mark.parametrize("to", LIVE_TARGETS)
async def test_a_move_to_a_live_status_clears_the_stale_error(to, caplog):
    db = FakeSession()
    with caplog.at_level(logging.INFO, logger="scaffold.job_state"):
        prior = await transition(db, JID, to=to, allow_terminal=True, reason="t")
    assert prior == "blocked"
    sets = _set_clause(db.calls[0][0])
    assert CLEAR_STALE_ERROR_SUMMARY_SQL in sets, sets
    assert "prior_error" in db.calls[0][0], "the cleared text is read under the same row lock"
    cleared = [r.getMessage() for r in caplog.records if "job_error_summary_cleared" in r.getMessage()]
    assert len(cleared) == 1 and "HTTP 429" in cleared[0] and f"to={to}" in cleared[0], cleared


@pytest.mark.parametrize("to", sorted(ERROR_SUMMARY_KEEPING_STATUSES))
async def test_a_move_to_a_failure_status_without_a_new_summary_keeps_the_old_one(to, caplog):
    db = FakeSession(first_row=("executing", STALE))
    with caplog.at_level(logging.INFO, logger="scaffold.job_state"):
        await transition(db, JID, to=to, reason="t")
    assert "error_summary" not in _set_clause(db.calls[0][0])
    assert not [r for r in caplog.records if "job_error_summary_cleared" in r.getMessage()]


@pytest.mark.parametrize("to,given", [
    ("executing", "a fresh reason"), ("awaiting_decision", None), ("failed", "budget"), ("blocked", "quota"),
])
async def test_the_callers_error_summary_wins_and_is_assigned_once(to, given):
    db = FakeSession()
    await transition(db, JID, to=to, allow_terminal=True, set_columns={"error_summary": given, "title": "T"})
    sets = _set_clause(db.calls[0][0])
    # Postgres refuses two assignments to one column: the caller's value is the only one
    assert sets.count("error_summary =") == 1, sets
    assert "error_summary = :set_error_summary" in sets
    assert db.calls[0][1]["set_error_summary"] == given


async def test_no_cleared_line_when_there_was_nothing_to_clear(caplog):
    db = FakeSession(first_row=("planning", None))
    with caplog.at_level(logging.INFO, logger="scaffold.job_state"):
        await transition(db, JID, to="executing")
    assert CLEAR_STALE_ERROR_SUMMARY_SQL in _set_clause(db.calls[0][0])
    assert not [r for r in caplog.records if "job_error_summary_cleared" in r.getMessage()]


# ── the raw sites the ratchet still allows obey the same rule ───────────────────────────────────────────────────

ROOT = Path(__file__).resolve().parents[1]
RAW_STATUS_SET = re.compile(r"UPDATE\s+jobs\b((?:(?!\bWHERE\b)[\s\S]){0,400}?)\bWHERE\b")
STATUS_TARGET = re.compile(r"\bstatus\s*=\s*(?:'(\w+)'|:(\w+))")


def _offenders(source: str, name: str) -> tuple[list[str], int]:
    """Raw status writes whose target clears (a live literal, or a bound param that may be live) yet whose SET
    clause never mentions error_summary. Returns (offenders, raw status writes seen)."""
    out, seen = [], 0
    for m in RAW_STATUS_SET.finditer(source):
        tgt = STATUS_TARGET.search(m.group(1))
        if not tgt:
            continue
        seen += 1
        literal = tgt.group(1)
        if literal is not None and not clears_error_summary(literal):
            continue
        if "error_summary" not in m.group(1):
            out.append(f"{name}:{source[:m.start()].count(chr(10)) + 1} status={literal or ':' + tgt.group(2)}")
    return out, seen


def test_the_gate_bites_on_a_live_raw_write_and_misses_a_failure_write():
    src = (
        'text("UPDATE jobs SET status = \'executing\', updated_at = NOW() WHERE id = :id")\n'
        'text("UPDATE jobs SET status = \'failed\', updated_at = NOW() WHERE id = :id")\n'
        'text("UPDATE jobs SET status = :s, compiled_output = :c WHERE id = :id")\n'
        'text("UPDATE jobs SET status = \'awaiting_assist\', error_summary = NULL WHERE id = :id")\n'
        'text("UPDATE jobs SET metadata = :m WHERE id = :id AND status = \'running\'")\n'
    )
    bad, seen = _offenders(src, "x.py")
    assert seen == 4, "the payload-only UPDATE (status in WHERE) is not a status write"
    assert bad == ["x.py:1 status=executing", "x.py:3 status=:s"], bad


def test_every_raw_live_status_write_clears_the_stale_error():
    bad, seen = [], 0
    for f in sorted((ROOT / "app").rglob("*.py")):
        if f.name == "job_state.py":
            continue
        b, n = _offenders(f.read_text(encoding="utf-8"), str(f.relative_to(ROOT)))
        bad += b
        seen += n
    assert seen >= 20, f"the gate went blind: saw only {seen} raw status writes"
    assert not bad, "raw job-status writes to a live status must clear error_summary (§17.2108): " + ", ".join(bad)
