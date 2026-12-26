"""§17.3630 — a code step's earlier attempts are carried forward only when they read the same inputs.

Live (job 62bcf026 T7, 2026-12-26): T7's attempts were refused while the sandbox was broken (§17.3610) and while it
could not see the approved design (§17.3620). After both fixes the operator's reset rerun was handed the refused draft
with "Correct it, do not start over: keep everything … constants" (§17.1994/§17.1997): it kept the 0.5 threshold,
64 decisions, 120 s, 4096 MB and 40 questions, and the harness built on it lost the 20 questions. Its inputs had
changed — the design was now among them — so nothing of those attempts applied.
"""
from __future__ import annotations

import inspect
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import execution_agent as ea

J, N = "62bcf026-0bc2-4ade-817f-f0765c48930a", "8b1f3c2e-0000-4000-8000-000000000007"


def test_the_fingerprint_reads_every_input_and_only_the_inputs():
    a = ea.inputs_signature({"T6": "Decision (operator): Approve as written"})
    b = ea.inputs_signature({"T2": "# Part 1", "T3": "## Limits", "T4": "# Part 2", "T5": "# Task set",
                             "T6": "Decision (operator): Approve as written"})
    assert a != b                                                   # the live change: the design joined the inputs
    assert b == ea.inputs_signature({"T6": "Decision (operator): Approve as written", "T5": "# Task set",
                                     "T4": "# Part 2", "T3": "## Limits", "T2": "# Part 1"})    # order-free
    assert b != ea.inputs_signature({"T2": "# Part 1 (revised)", "T3": "## Limits", "T4": "# Part 2",
                                     "T5": "# Task set", "T6": "Decision (operator): Approve as written"})
    assert ea.inputs_signature({}) == ea.inputs_signature(None)


def _db(newest):
    res = MagicMock()
    res.scalars.return_value.first.return_value = newest
    db = MagicMock()
    db.execute = AsyncMock(return_value=res)
    return db


@pytest.mark.asyncio
async def test_attempts_on_other_inputs_start_the_window_over():
    db = _db("")                                     # the live attempts: logged before the fingerprint existed
    assert await ea.mark_inputs_changed(db, J, N, "T7", "00a93043c0d6a02ef16761ea3745ff21")
    ins = db.execute.await_args_list[-1]
    assert "INSERT INTO dag_node_edits" in ins.args[0].text and "'inputs_changed'" in ins.args[0].text
    assert json.loads(ins.args[1]["a"]) == {"inputs": "00a93043c0d6a02ef16761ea3745ff21"}
    assert json.loads(ins.args[1]["b"]) == {"inputs": None}

    db = _db("0123456789abcdef0123456789abcdef")    # a different fingerprint
    assert await ea.mark_inputs_changed(db, J, N, "T7", "00a93043c0d6a02ef16761ea3745ff21")


@pytest.mark.asyncio
async def test_a_retry_on_the_same_inputs_keeps_its_history():
    db = _db("00a93043c0d6a02ef16761ea3745ff21")
    assert not await ea.mark_inputs_changed(db, J, N, "T7", "00a93043c0d6a02ef16761ea3745ff21")
    assert db.execute.await_count == 1                              # read only, nothing written
    db = _db(None)                                                  # no refused attempt in the window
    assert not await ea.mark_inputs_changed(db, J, N, "T7", "00a93043c0d6a02ef16761ea3745ff21")


def test_every_carry_reads_a_window_an_inputs_change_cuts():
    assert "'inputs_changed'" in ea._SINCE_THE_STEP_CHANGED
    assert "'inputs_changed'" in ea._SINCE_THE_STEP_CHANGED_OR_RESET
    for fn in (ea.prior_refusals, ea.newest_refusal, ea.prior_draft, ea.prior_imports, ea.prior_passing_tests):
        assert "_SINCE_THE_STEP_CHANGED +" in inspect.getsource(fn), fn.__name__
    assert "_SINCE_THE_STEP_CHANGED_OR_RESET +" in inspect.getsource(ea.prior_tests)


@pytest.mark.asyncio
async def test_the_mark_is_committed_on_its_own_session_and_the_fingerprint_rides_the_snapshot():
    sess = MagicMock()
    sess.commit = AsyncMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=sess)
    cm.__aexit__ = AsyncMock(return_value=False)
    snap: dict = {}
    with patch.object(ea, "async_session", MagicMock(return_value=cm)), \
         patch.object(ea, "mark_inputs_changed", AsyncMock(return_value=True)) as mark:
        await ea._mark_inputs(J, N, "T7", snap, {"T6": "x"})
    assert snap["inputs_sig"] == ea.inputs_signature({"T6": "x"})
    assert mark.await_args.args[1:] == (J, N, "T7", snap["inputs_sig"])
    sess.commit.assert_awaited_once()


def test_the_executor_marks_before_it_carries_and_logs_the_fingerprint():
    src = inspect.getsource(ea.execute_next_node)
    i = src.index("await _mark_inputs(job_id, str(node_id), node_key, node_snapshot, upstream_outputs)")
    assert i < src.index("await _carry_refusals(db, job_id, str(node_id), node_snapshot)")
    assert i < src.index("await _carry_prior_draft(db, job_id, str(node_id), node_snapshot, tool)")
    assert '"inputs": node_snapshot.get("inputs_sig")' in src
