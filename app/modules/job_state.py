"""§17.1107 — the ONE place a job's status changes.

Phase 1 ledger (2026-09-18) S-2..S-5: 37 raw ``UPDATE jobs SET status`` sites,
0 of them through a shared transition; ``fail_job`` (14 callers) and five
phase-success writes carried no status guard at all, so a late failure after an
operator cancel flipped ``cancelled → failed`` and a phase's success write
resurrected a cancelled job (``cancelled → planning|executing``). Four
divergent "terminal" tuples lived in four modules.

This module owns the vocabulary and the guarded write:

* ``JOB_STATUSES`` / ``TERMINAL_JOB_STATUSES`` / ``NODE_STATUSES`` — the real
  sets (``db/init.sql`` + migration 055). Node success is ``done``; nodes have
  no ``blocked``; no job ever starts at ``pending``.
* ``transition(db, job_id, to=..., ...)`` — one statement, one guard, one log
  line. The DEFAULT guard refuses to move a job that is already terminal; pass
  ``expected_from=`` for a tighter claim (``('running',)``) or
  ``allow_terminal=True`` for the few deliberate reopen paths. Extra columns
  ride in ``set_columns`` (whitelisted) so the status and its payload land
  atomically. Returns the PRIOR status on success, ``None`` when refused — the
  refusal is logged with the row's current status so a caller that ignores the
  return value still leaves evidence.

Migration policy: existing raw writes move here as they are touched;
``tests/test_job_state.py`` ratchets the raw-write count so it can only go
down. New status writes go through ``transition`` — no exceptions.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable, Mapping

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("scaffold.job_state")

JOB_STATUSES: frozenset[str] = frozenset({
    "pending", "refining", "awaiting_confirmation", "researching", "planning",
    "executing", "running", "completed", "failed", "cancelled", "blocked",
    "assisted_executing", "assisted_running", "assisted_paused",
    "aggregating", "awaiting_assist",
    "awaiting_decision",   # §17.1184 — the run stopped to ask the operator
})

# A job in one of these never moves again on its own; only an explicit reopen
# (``allow_terminal=True``) may leave them. ``blocked`` is NOT terminal: retry,
# reopen and assist-start all leave it.
TERMINAL_JOB_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})

# Real node vocabulary (``db/init.sql`` CHECK). Success is ``done``.
NODE_STATUSES: frozenset[str] = frozenset({"pending", "running", "done", "failed", "skipped"})

# Columns a transition may set alongside ``status`` — a whitelist, because the
# column name is interpolated into the statement.
SETTABLE_COLUMNS: frozenset[str] = frozenset({
    "error_summary", "refined_brief", "research_data", "workflow_summary",
    "dag_input_hash", "title", "input_text", "metadata", "compiled_output",
    "resume_attempts", "resume_done_marker", "completed_at",
    "superseded_by",       # §17.2207 — the job that replaced this one (a cancel / withdraw names it)
})

# §17.2206 — the reason a transition gives is persisted with the status it explains: ``jobs.status_reason`` is written
# by the same statement, and the 0013 trigger appends ``(from, to, reason, superseded_by, at)`` to ``job_events`` for
# every status change (raw writers too). A status change whose statement wrote no reason carries NULL, never the
# reason of an earlier change (the trigger scopes it).
STATUS_REASON_MAX = 1000

#: §17.2208 — what the 0013 trigger writes on a node moved to ``skipped`` whose writer gave no reason
UNRECORDED_SKIP_REASON = "skipped with no reason recorded by the writer"

ERROR_SUMMARY_MAX = 1000

# §17.2108 — the statuses whose ``error_summary`` IS the reason the job stands
# there: the pipeline's ``/results`` prints it as the cause for exactly these
# (``failed``/``blocked``/``cancelled``) and ``recovery.next_actions_for`` keys
# its reason-specific actions off it. Every OTHER target (the live statuses AND
# ``completed``) means the earlier failure is over: a job that left ``blocked``
# for ``awaiting_decision`` (live, 2026-12-04) kept a weeks-old "usage limit is
# reached … HTTP 429" that a later ``blocked`` with no new summary would have
# shown as its cause. ``completed`` clears too — a success carrying a failure
# text is stale by definition. A caller that passes ``error_summary`` in
# ``set_columns`` always wins.
ERROR_SUMMARY_KEEPING_STATUSES: frozenset[str] = frozenset({"failed", "blocked", "cancelled"})

# §17.2108 — the SET fragment a raw ``UPDATE jobs SET status = '<live>'`` site
# carries so it obeys the same rule as ``transition`` (gated by
# tests/test_a_live_status_carries_no_stale_error_17_2108.py: a raw write to a status outside
# ``ERROR_SUMMARY_KEEPING_STATUSES`` must set ``error_summary``).
CLEAR_STALE_ERROR_SUMMARY_SQL = "error_summary = NULL"


def clears_error_summary(to: str) -> bool:
    """§17.2108 — True when a move to ``to`` ends whatever failure the job's
    ``error_summary`` describes (see ``ERROR_SUMMARY_KEEPING_STATUSES``)."""
    return to not in ERROR_SUMMARY_KEEPING_STATUSES


def sql_status_list(statuses: Iterable[str], *, vocabulary: frozenset[str] = JOB_STATUSES) -> str:
    """Render ``'a', 'b'`` for an ``IN (...)`` clause, validating every name
    against the vocabulary so nothing but a known status literal is ever
    interpolated."""
    names = sorted({str(s) for s in statuses})
    if not names:
        raise ValueError("job_state: empty status list")
    bad = [s for s in names if s not in vocabulary]
    if bad:
        raise ValueError(f"job_state: unknown status literal(s) {bad!r}")
    return ", ".join(f"'{s}'" for s in names)


async def transition(
    db: AsyncSession,
    job_id: Any,
    *,
    to: str,
    expected_from: Iterable[str] | None = None,
    allow_terminal: bool = False,
    set_columns: Mapping[str, Any] | None = None,
    reason: str = "",
    refusal_expected_when: Iterable[str] | None = None,
) -> str | None:
    """Move ``jobs.status`` to ``to`` in one guarded statement.

    Guard precedence: ``expected_from`` (``status IN (...)``) → else
    ``allow_terminal`` (no guard) → else the default ``status NOT IN
    (terminal)``. Returns the prior status when the row moved, ``None`` when
    the guard refused (logged at WARNING with the current status). Does NOT
    commit — the caller owns the transaction, as every existing site does.

    §17.2052 — ``refusal_expected_when`` names the CURRENT statuses in which a
    refusal is the caller's expected outcome, not a fault: such a refusal is
    logged at INFO as ``job_transition_not_needed``. A refusal from any other
    status (or a missing row) still logs ``job_transition_refused`` at WARNING.
    """
    if to not in JOB_STATUSES:
        raise ValueError(f"job_state.transition: unknown target status {to!r}")

    sets = ["status = :to", "updated_at = NOW()", "status_reason = :status_reason"]
    params: dict[str, Any] = {"id": str(job_id), "to": to,
                              "status_reason": (str(reason)[:STATUS_REASON_MAX] or None) if reason else None}
    for col, val in (set_columns or {}).items():
        if col not in SETTABLE_COLUMNS:
            raise ValueError(f"job_state.transition: column {col!r} is not transition-settable")
        if col == "error_summary" and isinstance(val, str):
            val = val[:ERROR_SUMMARY_MAX]
        sets.append(f"{col} = :set_{col}")
        params[f"set_{col}"] = val
    # §17.2108 — leaving failed/blocked/cancelled for a live status (or completed) ends that failure: its text
    # must not survive to be read later as the reason for a NEW block. The caller's own error_summary wins.
    clearing = clears_error_summary(to) and "error_summary" not in (set_columns or {})
    if clearing:
        sets.append(CLEAR_STALE_ERROR_SUMMARY_SQL)

    # validated like every other status literal: a typo here would silently re-warn (or never quiet) the refusal
    expected_refusal = (frozenset(n.strip("'") for n in sql_status_list(refusal_expected_when).split(", "))
                        if refusal_expected_when is not None else frozenset())
    if expected_from is not None:
        guard = f"jobs.status IN ({sql_status_list(expected_from)})"
    elif allow_terminal:
        guard = "TRUE"
    else:
        guard = f"jobs.status NOT IN ({sql_status_list(TERMINAL_JOB_STATUSES)})"

    # The FOR UPDATE subquery reads the row AFTER taking its lock, so the prior
    # status we return is the one the guard was evaluated against — not a
    # snapshot a concurrent writer may already have replaced.
    row = (await db.execute(
        text(
            "UPDATE jobs "  # noqa: S608 — SETTABLE_COLUMNS + sql_status_list
            f"SET {', '.join(sets)} "
            "FROM (SELECT id AS prior_id, status AS prior_status, error_summary AS prior_error "
            "        FROM jobs WHERE id = :id FOR UPDATE) prior "
            f"WHERE jobs.id = prior.prior_id AND {guard} "
            "RETURNING prior.prior_status, prior.prior_error"
        ),
        params,
    )).first()
    if row is None:
        current = (await db.execute(
            text("SELECT status FROM jobs WHERE id = :id"), {"id": str(job_id)},
        )).scalar()
        # §17.2052 — a refusal the caller declared expected is the guard doing its job, not an anomaly. Live
        # (2026-11-26, job 0fb4ea7f): `_cleanup_stuck_running_job` runs after every execute_all run; when the run
        # parked for approval the job is `awaiting_decision`, its `running -> failed` claim is refused, and that
        # logged `job_transition_refused` at WARNING seven times in one day, one per park -- noise in every triage.
        if current in expected_refusal:
            logger.info(
                "job_transition_not_needed: job=%s to=%s current=%s guard=%s reason=%s",
                job_id, to, current, guard, reason or "-",
            )
            return None
        logger.warning(
            "job_transition_refused: job=%s to=%s current=%s guard=%s reason=%s",
            job_id, to, current, guard, reason or "-",
        )
        return None
    prior = row[0]
    logger.info(
        "job_transition: job=%s from=%s to=%s reason=%s", job_id, prior, to, reason or "-",
    )
    # §17.2108 — the cleared text stays on the record in the log (the failure itself was logged when it was
    # written); the row now says only what is true.
    prior_error = row[1] if len(row) > 1 else None
    if clearing and prior_error:
        logger.info(
            "job_error_summary_cleared: job=%s from=%s to=%s was=%r", job_id, prior, to, str(prior_error)[:200],
        )
    return prior


async def touch(db: AsyncSession, job_id: Any, *, reason: str = "") -> bool:
    """§17.1119 (ledger S-7) — heartbeat. The executor bumped ``jobs.updated_at``
    only at run start and exit, so a long run was reap-eligible between node
    claims once ``stale_threshold_minutes`` passed (the reaper's staleness rule
    reads ``updated_at``). Called at every node claim; touches only a job that
    is actually mid-run. Not a status write."""
    res = await db.execute(
        text("UPDATE jobs SET updated_at = NOW() "
             "WHERE id = :id AND status IN ('running', 'executing') RETURNING id"),
        {"id": str(job_id)},
    )
    return res.first() is not None

