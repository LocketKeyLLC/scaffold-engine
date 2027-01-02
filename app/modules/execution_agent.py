"""
execution_agent.py  --  Step 15

Executes DAG nodes one at a time with user confirmation gate.

Flow per node:
  fetch next pending node (deps satisfied)
    -> optimize prompt (Step 14)
      -> execute via model_router
        -> verify output (qwen2.5:7b)
          -> persist result + update status
            -> return to user for approval

Error recovery cascade (per spec):
  1. Retry same model 3x (handled by model_router)
  2. Swap to local fallback
  3. Replan node (simplified: mark failed + surface to user)
  4. Log + present to user
"""

import asyncio
import contextvars
import functools
import json
import logging
import os
import re
import time
from typing import Any, AsyncGenerator, Literal
from uuid import UUID

try:
    from json_repair import repair_json
except ImportError:  # pragma: no cover
    repair_json = None

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database import async_session
from app.utils.exc_text import describe_exc  # §17.2084
from app.modules.job_state import JOB_STATUSES, NODE_STATUSES, TERMINAL_JOB_STATUSES, sql_status_list, touch, transition
from app.utils.savepoint import savepoint   # §17.2578
from app import model_router
from app.config import settings, get_model
from app.utils.progress import EmitThrottle, ProgressTracker
from app.modules.execution_compile import _compile_output, compute_deliverable_kind  # re-exported for test patches
from app.modules.execution_compile import PARTIAL_COMPILE_OF_KEY, retract_deliverable  # §17.2069b / §17.2071
from app.modules.execution_verify import (
    VERIFY_SYSTEM, _verify_output,  # re-exported for test patches
    _verify_codegen_output,  # §17.429 — stricter CodeGen verifier
    extract_brief_goal,
    collect_upstream_code,
    collect_upstream_work,  # §17.3760
    _is_validation_llm_node,
    check_validation_citation_coverage,
    upstream_codegen_keys,
)
from app.modules.execution_codegen_gate import (
    check_python_syntax,
    format_syntax_reason,
)
from app.sandbox.codegen_check import codegen_exec_smoke  # §17.434 — job_files calls it through this name
from app.sandbox.job_files import job_exec_smoke  # §17.3640
from app.modules.prompt_optimizer import optimize_prompt
# §17.389 — re-export the canonical prompt strings from prompt_assembly.
# Pre-§17.389 these three constants were duplicated literally here AND
# in prompt_assembly.py (~31.8 KB of byte-equal mirrors that drifted
# silently until §17.384 added a parity test). §17.389 makes
# prompt_assembly the single source of truth and re-exports here so
# every `from app.modules.execution_agent import EXECUTION_SYSTEM_*`
# call site keeps working unchanged.
from app.modules.prompt_assembly import (
    fair_shares, share_floor,   # §17.2451 — one implementation, shared with the assist path
    EXECUTION_SYSTEM_LLM,
    EXECUTION_SYSTEM_CODEGEN,
    EXECUTION_SYSTEM_RUNBOOK,
    EXECUTION_SYSTEM_VERIFY_ADDENDUM,
    build_base_prompt,
    system_for_tool,
    truncate_output,
)
from app.modules.artifacts import persist_job_artifacts  # §17.565
from app.modules.rag_pipeline import query_rag
from app.utils.cost_tracking import current_job_id, current_node_id
from app.modules.cost_budget import enforce_job_budget  # §17.777
from app.modules import node_liveness  # §17.2135
from app.utils.llm_retry import chat_until_nonempty  # §17.465
from app.utils import cut_reply as _cut_reply  # §17.1986
from app.modules import operator_files as _operator_files  # §17.3960
from app.modules.untrusted import fence  # §17.2163

logger = logging.getLogger(__name__)


#: §17.1538/1539 — single source in step_classify (so supervised_runs' hands-on routing and the
#: executor's service measurement agree on the job's deploy target). Re-exported here for callers
#: and tests that import it from execution_agent.
from app.modules.step_classify import deploy_target_guest  # noqa: E402


def _sse_event(event: str, data: dict) -> str:
    """§17.568 — module-level SSE formatter (byte-identical to the nested
    `_sse` in execute_all_nodes) so `_run_parallel_frontier` can emit frames."""
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


#: §17.2066 — how a pipeline_complete frame starts: execute_all_nodes reads it off the parallel frontier's stream to
#: name its exit "finished".
_PIPELINE_COMPLETE_FRAME = "event: pipeline_complete\n"


def _conf_or_default(value, default: float = 0.5) -> float:
    """§17.1060 — a node's recorded confidence, or the neutral default when
    none was recorded (0.0 is a real value and stays 0.0)."""
    return default if value is None else float(value)


async def _await_keepalives_cancelled(*tasks: asyncio.Task) -> None:
    """§17.812 (audit M1) — await already-cancelled keepalive tasks during teardown.

    Swallows each task's OWN ``CancelledError`` (the one our ``.cancel()`` raised —
    the task then reports ``.cancelled() is True``) and any other exception it
    raised while unwinding. But a ``CancelledError`` delivered to the *current*
    task (e.g. the client disconnects mid-teardown) surfaces at the ``await`` with
    the child NOT cancelled — re-raise it so the outer cancellation propagates
    instead of being silently dropped (which would leave the generator emitting
    SSE + writing the DB for a consumer that is already gone).
    """
    for t in tasks:
        try:
            await t
        except asyncio.CancelledError:
            if not t.cancelled():
                raise
        except Exception as exc:
            # §17.3290 — a worker that died of an ERROR (not the cancel) was dropped without a word.
            from app.utils.best_effort import note_swallowed
            note_swallowed("inflight_task_failed", exc, level=logging.WARNING, log=logger,
                           task=t.get_name() if hasattr(t, "get_name") else "?")


async def _make_dag_progress_tracker(
    job_id: str, *, phase: str = "executing", label: str = "Executing DAG"
) -> ProgressTracker | None:
    """§17.811 — prime a ProgressTracker for a DAG run, or None when disabled.

    Counts total nodes and how many are already terminal (a resumed run may have
    done/failed/skipped nodes) so the tracker's percentage is job-wide while its
    EWMA rate only reflects units completed *this* run. Returns None when the
    valve is off or the DAG is trivial (<2 nodes — a single node's "0% → 100%"
    is pure noise). Fail-soft: any query error disables progress, never the run.
    """
    if not settings.progress_eta_enabled:
        return None
    try:
        async with async_session() as db:
            row = (
                await db.execute(
                    text(
                        "SELECT count(*) AS total, "
                        "count(*) FILTER (WHERE status IN ('done','failed','skipped')) "
                        "AS done FROM dag_nodes WHERE job_id = :jid"
                    ),
                    {"jid": job_id},
                )
            ).mappings().first()
        total = int((row and row["total"]) or 0)
        done = int((row and row["done"]) or 0)
    except Exception as exc:
        logger.warning("progress_tracker_init_failed: job=%s err=%s", job_id, exc)
        return None
    if total < 2:
        return None
    return ProgressTracker(
        total,
        phase=phase,
        unit="nodes",
        label=label,
        initial_completed=done,
        alpha=settings.progress_ewma_alpha,
    )

# ---------------------------------------------------------------------------
# Sprint X.24 — process-wide cap on concurrent execute_all_nodes runs.
# Lazy-init so the value is read from settings at first use; tests reset
# via _reset_execution_slot_sem() after mutating settings. Single-process
# uvicorn (worker=1) means a plain module global is sufficient — no
# cross-process Redis lock needed. If we ever go multi-worker the cap
# must move to Redis.
# ---------------------------------------------------------------------------
_execution_slot_sem: asyncio.Semaphore | None = None

def _get_execution_slot_sem() -> asyncio.Semaphore:
    global _execution_slot_sem
    if _execution_slot_sem is None:
        _execution_slot_sem = asyncio.Semaphore(
            settings.execution_global_concurrency
        )
    return _execution_slot_sem

def _reset_execution_slot_sem() -> None:
    """Test hook — drop the cached semaphore so the next call re-reads settings."""
    global _execution_slot_sem
    _execution_slot_sem = None

def executor_inflight_count() -> int:
    """§17.277 — public read of in-flight ``execute_all_nodes`` concurrency
    slots. Telemetry-only; returns ``0`` when the semaphore hasn't been
    initialized yet (lifespan pre-warmup or fresh test fixture).

    Encapsulates the access to ``asyncio.Semaphore._value``: the stdlib
    exposes no public inflight count, so the private read has to live
    SOMEWHERE. Putting it in the module that owns the semaphore (here,
    not in ``app/observability/metrics.py``) means future changes to
    the slot mechanism stay co-located with the readers, and external
    callers (``metrics.py``, future health endpoints) consume a
    sanctioned signature instead of reaching into another module's
    private state.
    """
    if _execution_slot_sem is None:
        return 0
    cap = settings.execution_global_concurrency
    return max(0, cap - _execution_slot_sem._value)

# ---------------------------------------------------------------------------
# Sprint X.24 — detached cleanup tasks for cancelled execute_all_nodes runs.
# Live verification surfaced that ``await`` calls inside execute_all_nodes'
# ``finally`` block were being interrupted by re-entrant cancellation
# (Starlette/uvicorn cancels the request task when the client disconnects;
# the first CancelledError is caught by the except handler, but the next
# await inside ``finally`` raises again, abandoning the DB cleanup half
# done). Spawning cleanup as a detached task — same pattern W.10 uses for
# the assist verifier — decouples it from the cancelled chain so it runs
# to completion regardless. Strong refs in _CLEANUP_TASKS keep tasks alive
# (asyncio.create_task only holds a weak ref).
# ---------------------------------------------------------------------------
_CLEANUP_TASKS: set[asyncio.Task] = set()

#: §17.2052 — the statuses a job is in when its run ended the way runs end: parked for the operator, blocked on a
#: failed step, or finished. The cleanup's `running -> failed` claim refusing on one of these is its no-op, not a fault.
CLEANUP_LEFT_RUNNING_STATUSES: frozenset[str] = frozenset({"awaiting_decision", "blocked"}) | TERMINAL_JOB_STATUSES

#: §17.2138 — a run whose job was already moved to one of these by someone else (an operator cancel, a failure)
#: still settles its own `running` steps: no run can own a step under a cancelled or failed job.
CLEANUP_SETTLES_STEPS_UNDER: frozenset[str] = frozenset({"cancelled", "failed"})

#: §17.2136 — the statuses ``execute_all_nodes`` starts a run from: a plan ready to run (``executing``: planned, an
#: approval answered, a cancelled job resumed, a failed step retried, an assist hand-off) or one a block stopped
#: (``blocked``: Run again, the runner-wait restart). Everything else has its own way forward (RUN_REFUSAL_NEXT).
RUN_STARTS_FROM: tuple[str, ...] = ("executing", "blocked")

#: §17.2136 — what to do instead, named in the 409 for each status a run does not start from.
RUN_REFUSAL_NEXT: dict[str, str] = {
    "refining": "the brief is still being written",
    "awaiting_confirmation": "confirm the brief first (POST /ideate/confirm or /jobs/{id}/advance)",
    "researching": "research is running; the plan follows it",
    "planning": "the plan is being drawn (POST /jobs/{id}/advance resumes a stranded one)",
    "aggregating": "an umbrella job finishes from its components, not from a run",
    "awaiting_assist": "this plan is hands-on: start it with /assist",
    "assisted_executing": "an assist session drives this job",
    "assisted_running": "an assist session drives this job",
    "assisted_paused": "an assist session drives this job (resume it there)",
    "awaiting_decision": "answer the parked question (POST /jobs/{id}/decide); the run continues from it",
    "failed": "retry the failed step (POST /exec/retry), then Run",
    "cancelled": "resume it (POST /jobs/{id}/resume)",
    "pending": "plan it first",
}

async def every_step_finished(db: AsyncSession, job_id: str) -> bool:
    """§17.1492 / §17.2065 — the job has steps and every one of them is finished (`done` or `skipped`).

    One rule for every place that decides "this job is complete because its plan is": the run's cleanup (a run that
    found nothing left to do) and `skip_node` (a skip that took the last open step). Unlike `_all_nodes_done`, a job
    with NO steps is not finished -- an empty plan completes nothing."""
    left = (await db.execute(text(
        "SELECT count(*) FILTER (WHERE status NOT IN ('done', 'skipped')) AS open, count(*) AS total "
        "FROM dag_nodes WHERE job_id = :jid"), {"jid": job_id})).mappings().first()
    return bool(left) and int(left["total"] or 0) > 0 and int(left["open"] or 0) == 0


async def _cleanup_stuck_running_job(job_id: str, exit_reason: str | None) -> None:
    """Reset a job stuck at ``running`` to a terminal status and mark any
    orphaned ``running`` dag_nodes as ``failed``. No-op if the job is no
    longer at ``running`` (clean exits already set ``completed``/``blocked``)."""
    if exit_reason == "shutdown":
        # §17.2131 — stopped by a graceful restart: the job stays `running` so the next boot's crash-resume
        # (execution_resume, MID_RUN_STATUSES) relaunches it, exactly as after a crash.
        logger.info("execute_all_nodes_cleanup: job=%s left running for crash-resume (reason=shutdown)", job_id)
        return
    try:
        async with async_session() as db:
            # §17.2066 — the level follows the outcome: a run that FINISHED (emitted pipeline_complete) and is
            # still `running` is completed by its named reason at INFO; a cancel, an exception or the unexplained
            # safety default below stays a WARNING.
            routine = False
            if exit_reason == "cancelled":
                terminal = "cancelled"
            elif exit_reason == "exception":
                terminal = "failed"
            else:
                terminal = "failed"  # safety default (Session 3 early-return etc.)
                # §17.1492 — unless every step is finished: a run started after an approval ran the LAST step
                # (resolve_run → decide restarts the run) finds nothing to do, emits pipeline_complete, and the
                # job was left at running → "failed". Live, the home-lab job: 131 done, 61 skipped, none failed.
                if await every_step_finished(db, job_id):      # §17.2065 — the one rule, shared with skip_node
                    terminal = "completed"
                    routine = exit_reason == "finished"
            # §17.1107 (ledger S-4) — was SELECT status → if != running return →
            # unguarded UPDATE: a cancel or completion landing between the two
            # statements was overwritten with 'failed'. One guarded claim now.
            # §17.2052 — a job that already left `running` (a park for approval, a clean `completed`/`blocked`
            # exit, a cancel) is exactly the no-op this docstring promises: the refusal is expected and logs at
            # INFO. Any OTHER current status (or a vanished row) is still a warning.
            prior = await transition(
                db, job_id, to=terminal, expected_from=("running",),
                reason=f"execute_all_nodes_cleanup:{exit_reason}",
                refusal_expected_when=CLEANUP_LEFT_RUNNING_STATUSES,
            )
            if prior is None:
                # §17.2138 — the job already left `running` -- but if a cancel (or a failure) got there first, this
                # run's steps are still `running` with nothing behind them: `POST /jobs/{id}/cancel` cancels the run
                # task, whose detached cleanup then lost the race to `cancel_active_job`'s commit and returned here
                # before settling them. They are settled the way the cleanup settles them when it wins.
                now = (await db.execute(text("SELECT status FROM jobs WHERE id = :jid"), {"jid": job_id})).scalar()
                if now not in CLEANUP_SETTLES_STEPS_UNDER:
                    return
                # the write re-asserts the job's status itself: a resume landing in between keeps its steps
                res = await db.execute(text(
                    "UPDATE dag_nodes SET status = 'failed', completed_at = NOW() "  # noqa: S608 — sql_status_list allow-list
                    "WHERE job_id = :jid AND status = 'running' AND EXISTS (SELECT 1 FROM jobs "
                    f"  WHERE id = :jid AND status IN ({sql_status_list(CLEANUP_SETTLES_STEPS_UNDER)}))"),
                    {"jid": job_id})
                await db.commit()
                n = int(getattr(res, "rowcount", 0) or 0)
                if n:
                    # routine: the operator stopped the run, and this is the run's own steps landing with it
                    logger.info("execute_all_nodes_cleanup: job=%s left running before the cleanup; %d running "
                                "step(s) settled failed (reason=%s)", job_id, n, exit_reason)
                return
            await db.execute(
                text(
                    "UPDATE dag_nodes SET status = 'failed', completed_at = NOW() "
                    "WHERE job_id = :jid AND status = 'running'"
                ),
                {"jid": job_id},
            )
            await db.commit()
            (logger.info if routine else logger.warning)(
                "execute_all_nodes_cleanup: job=%s running->%s (reason=%s)",
                job_id, terminal, exit_reason,
            )
            if terminal == "completed":
                # §17.2069 — the backstop completes the job the way every completion does: before, it flipped the
                # status and the job kept whatever deliverable it had (none, or a stale partial).
                await _job_became_completed(db, job_id, reason=f"execute_all_nodes_cleanup:{exit_reason}")
    except Exception as exc:
        logger.error(
            "execute_all_nodes_cleanup_failed: job=%s error=%s", job_id, exc,
        )

def _node_is_nonexecutable(tool: str | None) -> bool:
    """§17.624 — a node the autonomous executor cannot really run, so running it
    only fabricates runbook/skip text: a ``Shell`` step with no shell backend
    wired (``shell_tool_enabled`` False), or a ``human`` / ``human_review`` step
    (auto-skipped in auto mode). Mirrors the two short-circuits in
    ``execute_next_node`` (§17.359 Shell-runbook, H3 human-skip)."""
    t = (tool or "").lower()
    if t in ("human", "human_review"):
        return True
    if t == "shell" and not settings.shell_tool_enabled:
        return True
    # §17.772 — an MCP node with the consumer disabled cannot make its external
    # call, so autonomously "running" it only emits a skip note. Count it toward
    # the hands-on gate so an MCP-heavy DAG parks for /assist instead.
    if t == "mcp" and not settings.mcp_tool_enabled:
        return True
    return False


async def _classify_dag_executability(db: AsyncSession, job_id: str) -> dict:
    """§17.624 — count non-autonomously-executable nodes vs total and decide
    whether the DAG is predominantly hands-on (the gate threshold). Deterministic
    — no LLM call. §17.1183 — a node counts by what it DOES (step_classify:
    a command that writes, a completion observed by a command, a `user@host`
    target), not only by its tool tag: the assist engine's inserted repairs
    are tagged LLM and were invisible to the tag count (78 of 93 on the live
    home-lab plan). A checkpoint validates work the engine did not do, so it
    is hands-on whenever anything else is."""
    from app.modules.step_classify import step_is_hands_on
    rows = (await db.execute(
        text("SELECT tool, node_type, node_key, title, description, prompt_template "
             "FROM dag_nodes WHERE job_id = :jid"),
        {"jid": job_id},
    )).mappings().all()
    total = len(rows)
    flags: list[bool] = []
    by_text = 0
    # §17.1186 — with a runner whose write channel is open, a hands-on step is
    # executable (one approval each): only `human` steps still count.
    from app.modules import supervised_runs
    _ch = await supervised_runs.channel(db)
    if _ch is not None:
        logger.info("hands_on_gate_supervised job=%s runner=%s allowed=%d", job_id,
                    getattr(_ch[0], "name", "?"), len(_ch[1].get("allow") or []))
    for r in rows:
        on, why = step_is_hands_on(dict(r))
        if on and _ch is not None and not why.startswith("tool:human"):
            on, why = False, ""
        if on and not why.startswith("tool:"):
            by_text += 1
            logger.info("hands_on_by_text job=%s node=%s reason=%s", job_id, r.get("node_key"), why)
        flags.append(on)
    if any(flags):
        for i, r in enumerate(rows):
            if not flags[i] and str(r.get("node_type") or "") == "checkpoint":
                flags[i] = True
    nonexec = sum(1 for f in flags if f)
    hands_on = (
        total > 0
        and nonexec > total * settings.hands_on_assist_gate_threshold
    )
    return {"total": total, "nonexec": nonexec, "hands_on": hands_on, "by_text": by_text}


async def _park_job_awaiting_assist(
    db: AsyncSession, job_id: str, cls: dict,
) -> dict:
    """§17.624 — park a hands-on job in ``awaiting_assist``: leave its nodes
    ``pending`` (no fabricated output), set the deliverable to the rendered plan
    + PLAN-NOT-EXECUTED banner, and stamp ``deliverable_kind='plan_only'``. The
    operator then drives real execution via /assist (which seeds steps from the
    still-pending nodes). Returns the SSE summary dict."""
    claimed = (await db.execute(
        text(
            # §17.2108 — a live status carries no stale error_summary
            "UPDATE jobs SET status = 'awaiting_assist', error_summary = NULL, updated_at = now() "
            "WHERE id = :jid AND status IN ('running', 'executing') "
            "RETURNING id"
        ),
        {"jid": job_id},
    )).first()
    if claimed is None:
        # Lost ownership (a racing runner/reaper moved the row). Report without
        # further writes — the other owner is authoritative.
        return {
            "job_id": job_id, "status": "unknown", "parked": False,
            "hands_on_nodes": cls["nonexec"], "total_nodes": cls["total"],
        }
    from app.modules.execution_compile import compile_awaiting_assist_plan
    plan = await compile_awaiting_assist_plan(
        job_id, db, nonexec_count=cls["nonexec"], total=cls["total"],
    )
    await db.execute(
        text(
            "UPDATE jobs SET compiled_output = :co, "  # noqa: S608 — PARTIAL_COMPILE_OF_KEY constant
            "compiled_output_synthesized = FALSE, "
            # §17.2069b — the plan is not a cached partial: drop any partial's record of what it was compiled from
            f"metadata = COALESCE(metadata, '{{}}'::jsonb) - '{PARTIAL_COMPILE_OF_KEY}', "
            "deliverable_kind = 'plan_only', updated_at = now() WHERE id = :jid"
        ),
        {"co": plan, "jid": job_id},
    )
    await db.commit()
    logger.info(
        "hands_on_gate_parked: job=%s nonexec=%d/%d -> awaiting_assist",
        job_id, cls["nonexec"], cls["total"],
    )
    return {
        "job_id": job_id,
        "status": "awaiting_assist",
        "parked": True,
        "hands_on_nodes": cls["nonexec"],
        "total_nodes": cls["total"],
        "message": (
            f"{cls['nonexec']} of {cls['total']} steps are hands-on actions on "
            f"real systems — parked as a plan, not auto-executed. Run "
            f"`/assist {job_id}` to carry them out with the engine guiding "
            f"and verifying each step."
        ),
    }


def _spawn_cleanup_task(job_id: str, exit_reason: str | None) -> asyncio.Task:
    """Schedule cleanup as a detached task with a strong ref to prevent GC."""
    task = asyncio.create_task(_cleanup_stuck_running_job(job_id, exit_reason))
    _CLEANUP_TASKS.add(task)
    task.add_done_callback(_CLEANUP_TASKS.discard)
    return task

async def drain_cleanup_tasks(timeout: float = 5.0) -> None:
    """Test hook — wait for all in-flight cleanup tasks to complete."""
    if _CLEANUP_TASKS:
        await asyncio.wait_for(
            asyncio.gather(*list(_CLEANUP_TASKS), return_exceptions=True),
            timeout=timeout,
        )

# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

async def _get_job(db: AsyncSession, job_id: str) -> dict | None:
    row = await db.execute(
        text("SELECT id, status, refined_brief, input_text, metadata FROM jobs WHERE id = :id"),
        {"id": job_id},
    )
    r = row.mappings().first()
    return dict(r) if r else None

def _job_environment(job: dict | None) -> dict:
    """§17.1175 — `jobs.metadata.environment`, the operator's own ledger
    (facts, profile, substitutions). Fail-soft to {}: the evidence layer is an
    enhancement and must never sink a node."""
    import json as _json
    md = (job or {}).get("metadata")
    if isinstance(md, str):
        try:
            md = _json.loads(md)
        except (ValueError, TypeError):
            md = {}
    env = (md or {}).get("environment") if isinstance(md, dict) else None
    return env if isinstance(env, dict) else {}


async def _node_ledger(job_id: str, job: dict | None) -> dict:
    """§17.1480 — the ledger a node's output is checked against: the assist session's (facts, decisions, pins),
    the same one the drafter reads, else the job row's. Live: T38's documentation was checked against the job row
    (0 facts; the session held 40), so the measured Palworld address 192.168.50.44 was "unsupported" and stripped
    on regeneration. Fail-soft to the job row."""
    try:
        from app.modules.runbook_inputs import job_environment
        async with async_session() as _db:
            env = await job_environment(_db, job_id)
        if env:
            return env
    except Exception as exc:
        logger.warning("node_ledger_failed job=%s err=%r", job_id, exc)
    return _job_environment(job)


async def _orphan_diagnostic(db: AsyncSession, job_id: str) -> dict:
    """Build the diagnostic payload for an "already executing" 409.

    Returns a dict that callers (the concurrent-execution guard) embed
    into the SSE error event so the operator can decide between
    "wait for the reaper" and "call ``POST /jobs/cleanup`` now."

    Fields:
      - ``node_orphan_threshold_minutes``: how long a ``running`` node
        can sit before Stage-0 of ``reap_stale_jobs`` resets it.
      - ``cleanup_interval_seconds``: how often the reaper loop fires.
      - ``running_nodes``: list of ``{node_key, started_at,
        seconds_until_reap}`` for every ``status='running'`` dag_node
        belonging to this job, sorted by ``started_at`` ASC.
        ``seconds_until_reap`` is negative if the node is already past
        its threshold (next reaper cycle will reset it).
      - ``oldest_started_at``: ISO timestamp of the longest-running
        node, or ``None`` if no running nodes exist.
      - ``suggested_action``: ``"wait_for_reaper"`` if any node is past
        due, ``"call_cleanup_or_wait"`` if any node is approaching
        threshold (within ``cleanup_interval_seconds``), else
        ``"wait_or_inspect"`` (a legit run in progress).
      - ``cleanup_endpoint``: ``"POST /jobs/cleanup"`` — the force-reap
        path that bypasses the loop interval.

    Fail-soft: a DB error here must not mask the 409 itself, so
    callers wrap this in try/except and fall back to a minimal payload.
    """
    threshold_min = settings.node_orphan_threshold_minutes
    interval_s = settings.cleanup_interval_seconds

    rows = await db.execute(
        text(
            "SELECT node_key, started_at, "                     # noqa: S608 — last_beat_sql() constant  # §17.2135 — the reaper reads the last beat
            f"       EXTRACT(EPOCH FROM ({node_liveness.last_beat_sql()} + make_interval(mins => :thresh) - NOW())) "
            "         AS seconds_until_reap "
            "  FROM dag_nodes "
            " WHERE job_id = :jid AND status = 'running' "
            " ORDER BY started_at ASC NULLS FIRST"
        ),
        {"jid": job_id, "thresh": threshold_min},
    )
    running = []
    oldest_started_at = None
    any_past_due = False
    any_near_due = False
    for r in rows.mappings():
        sec = r["seconds_until_reap"]
        sec_int = int(sec) if sec is not None else None
        running.append({
            "node_key": r["node_key"],
            "started_at": r["started_at"].isoformat() if r["started_at"] else None,
            "seconds_until_reap": sec_int,
        })
        if oldest_started_at is None and r["started_at"]:
            oldest_started_at = r["started_at"].isoformat()
        if sec_int is not None:
            if sec_int <= 0:
                any_past_due = True
            elif sec_int <= interval_s:
                any_near_due = True

    if any_past_due:
        suggested = "wait_for_reaper"
    elif any_near_due:
        suggested = "call_cleanup_or_wait"
    else:
        suggested = "wait_or_inspect"

    return {
        "node_orphan_threshold_minutes": threshold_min,
        "cleanup_interval_seconds": interval_s,
        "running_nodes": running,
        "oldest_started_at": oldest_started_at,
        "suggested_action": suggested,
        "cleanup_endpoint": "POST /jobs/cleanup",
    }

async def _get_next_node(db: AsyncSession, job_id: str) -> dict | None:
    """Atomically claim the next dep-satisfied pending node.

    Uses compound UPDATE ... WHERE id = (...) AND status='pending' RETURNING *
    so only one concurrent executor can claim a given node.

    Concurrency precondition (§17.409, arch-review R5): the dependency check
    and the claim are two statements, not one. This is safe under the current
    **one-executor-per-job** model — `execute_next_node` claims a single node
    per call and the job's loop is sequential, so no peer can revert a
    dependency from 'done' to 'pending' between the check and the claim. If
    same-job parallel execution is ever introduced, fold the dep-satisfied
    predicate into the claim's WHERE (a NOT EXISTS over unfinished deps) so the
    claim is atomic w.r.t. dependency state.
    """
    rows = await db.execute(
        text("""
            SELECT id, node_key, depends_on, execution_order
            FROM dag_nodes
            WHERE job_id = :job_id AND status = 'pending'
            ORDER BY execution_order ASC
        """),
        {"job_id": job_id},
    )
    candidates = [dict(r) for r in rows.mappings()]
    if not candidates:
        return None

    done_rows = await db.execute(
        text("SELECT node_key FROM dag_nodes WHERE job_id = :job_id AND status IN ('done', 'skipped')"),
        {"job_id": job_id},
    )
    done_keys = {r[0] for r in done_rows}

    target = next(
        (c for c in candidates if all(d in done_keys for d in (c.get("depends_on") or []))),
        None,
    )
    if target is None:
        return None

    claim = await db.execute(
        text("""
            UPDATE dag_nodes
            SET status = 'running', started_at = NOW()
            WHERE id = :id AND status = 'pending'
            RETURNING id, node_key, title, node_type, depends_on, description,
                      assigned_model, prompt_template, execution_order, tool, domain,
                      tool_config, retry_count, last_verification_reason,
                      is_output_node, is_deliverable                       -- §17.4021
        """),
        {"id": str(target["id"])},
    )
    claimed = claim.mappings().first()
    # §17.1119 heartbeat, §17.2555 -- in the claim's own transaction so claim and heartbeat commit together. The
    # serial path used to touch AFTER this commit and never commit again on the LLM path: the session closed, the
    # UPDATE rolled back, and a long serial run went reap-eligible while a step was being drafted.
    if claimed:
        await touch(db, job_id, reason="node_claim")
    await db.commit()
    return dict(claimed) if claimed else None


_CLAIM_TRIES = 3


async def _claim_frontier(job_id: str, free: int, held: set[str]) -> list[dict]:
    """§17.1874 — the frontier's claim, retried over a transient database error. Live (5b4880c0 T5 a4, 2026-10-30
    17:29 UTC): the asyncpg connect handshake (2 s cap, §17.179) timed out once while the sandbox was busy on the same
    Postgres; the TimeoutError left `_run_parallel_frontier`, `execute_all_nodes` cleaned up and the JOB went to
    `failed` -- the step's fourth attempt and every pending step after it lost to one slow connect."""
    from sqlalchemy.exc import DBAPIError
    for attempt in range(1, _CLAIM_TRIES + 1):
        try:
            async with async_session() as db:
                claimed = await _claim_ready_nodes(db, job_id, free, exclude=held)
                if claimed:                                   # §17.1119 — heartbeat
                    await touch(db, job_id, reason="node_claim")
                    await db.commit()
            return claimed
        except (TimeoutError, OSError, DBAPIError) as exc:
            if attempt == _CLAIM_TRIES:
                raise
            logger.warning("frontier_claim_retry: job=%s try=%d/%d error=%r", job_id, attempt, _CLAIM_TRIES, exc)
            await asyncio.sleep(2.0 * attempt)
    return []


async def _claim_ready_nodes(
    db: AsyncSession, job_id: str, limit: int, exclude: set[str] | None = None,
) -> list[dict]:
    """§17.1184 — a decision node the operator has not delegated is never
    claimed here: the frontier runs everything else, then the drained loop
    asks (``_pause_for_decision``). §17.1186 — ``exclude``: hands-on nodes a
    worker handed back for approval this run (held until the loop drains)."""
    from app.modules import decision_pause
    ask = decision_pause.enabled()
    delegated = await decision_pause.delegated_decisions(db, job_id) if ask else []
    return await _claim_ready_nodes_sql(db, job_id, limit, ask=ask, delegated=delegated, exclude=sorted(exclude or ()))


async def _claim_ready_nodes_sql(
    db: AsyncSession, job_id: str, limit: int, *, ask: bool = False, delegated: list[str] | None = None,
    exclude: list[str] | None = None,
) -> list[dict]:
    """§17.568 — atomically claim up to ``limit`` dep-satisfied pending nodes
    for parallel-frontier execution. This is the atomic claim the
    ``_get_next_node`` docstring (§17.409) prescribes for same-job parallelism:
    the dep-satisfied predicate is folded into the claim's WHERE as a NOT EXISTS
    over unfinished deps, and ``FOR UPDATE SKIP LOCKED`` makes concurrent claims
    disjoint and race-free w.r.t. dependency state. Flips the claimed rows to
    'running' and returns them with the same column shape as ``_get_next_node``.
    """
    if limit <= 0:
        return []
    delegated = list(delegated or [])
    claimed = await db.execute(
        text("""
            UPDATE dag_nodes SET status = 'running', started_at = NOW()
            WHERE id IN (
                SELECT n.id FROM dag_nodes n
                WHERE n.job_id = :jid AND n.status = 'pending'
                  -- §17.2137 — a job no run owns gives no step to the frontier (cancelled/failed under it)
                  AND EXISTS (SELECT 1 FROM jobs j WHERE j.id = :jid AND j.status = 'running')
                  AND (NOT :ask OR n.node_type IS DISTINCT FROM 'decision'
                       OR n.node_key = ANY(:delegated))
                  AND NOT (n.node_key = ANY(:exclude))
                  AND NOT EXISTS (
                      SELECT 1
                      FROM unnest(COALESCE(n.depends_on, ARRAY[]::text[])) AS dep(k)
                      WHERE NOT EXISTS (
                          SELECT 1 FROM dag_nodes d
                          WHERE d.job_id = :jid AND d.node_key = dep.k
                            AND d.status IN ('done', 'skipped')
                      )
                  )
                ORDER BY n.execution_order ASC
                FOR UPDATE SKIP LOCKED
                LIMIT :lim
            )
            RETURNING id, node_key, title, node_type, depends_on, description,
                      assigned_model, prompt_template, execution_order, tool, domain,
                      tool_config, retry_count, last_verification_reason,
                      is_output_node, is_deliverable                       -- §17.4021
        """),
        {"jid": job_id, "lim": limit, "ask": ask, "delegated": delegated, "exclude": list(exclude or [])},
    )
    rows = [dict(r) for r in claimed.mappings()]
    await db.commit()
    return rows


#: §17.2581 — a task shorter than this is sent as written: a rewrite has nothing to tighten and costs a model call.
OPTIMIZE_MIN_WORDS = 40
_CONSTRAINT_LINE_RE = re.compile(r"\b(?:not|never|only|must|do not|don't|without|exactly|keep|avoid)\b", re.I)


class _NothingToOptimize(Exception):
    """§17.2581 — the task is sent as written (too short to rewrite)."""


def split_constraint_lines(task: str) -> tuple[str, str]:
    """§17.2581 — ``(constraint_lines, the_rest)``: the lines that bind the step (not / never / only / must ...)
    stay verbatim; only the rest is offered to the rewrite."""
    keep, rest = [], []
    for ln in (task or "").splitlines():
        (keep if ln.strip() and _CONSTRAINT_LINE_RE.search(ln) else rest).append(ln)
    return "\n".join(keep).strip(), "\n".join(rest).strip()


async def _rewritten_task(task_prompt: str, kept: str, *, skip_verify: bool, model_overrides: dict | None,
                          node_key: str, job_id: str) -> tuple[str, Any] | None:
    """§17.2581 — the node's task as the optimizer rewrote it, ``(body, result)``; None to send the raw task.

    The rewrite is VERIFIED (it ran with intent verification hard-off, and the execute API's skip_verify never
    reached it); a rewrite the verifier does not pass falls back to the raw task. The task's constraint lines
    (not / never / only / must ...) are kept verbatim outside the rewrite, as §17.1845 keeps the reviewer's
    refusal (``kept``, put back in front); a task too short to gain from a rewrite is not sent."""
    rest = task_prompt[len(kept):]
    rules, rewritable = split_constraint_lines(rest)
    if len(rewritable.split()) < OPTIMIZE_MIN_WORDS:
        return None
    opt_result = await optimize_prompt(
        prompt=rewritable,  # §17.1042 — the task only
        skip_verify=skip_verify,
        model_overrides=model_overrides,
    )
    body = opt_result.optimized_prompt
    if not opt_result.intent_preserved:
        logger.info("prompt_optimize_rejected node=%s job=%s (the verifier did not pass it; raw task)",
                    node_key, job_id)
        body = rewritable
    if (body or "").strip() and rules:
        body = rules + "\n\n" + body
    if kept and (body or "").strip():
        body = kept + body
    # §17.462 — never execute a node with an empty prompt. optimize_prompt guards this at the source; this is the
    # belt-and-suspenders check on the critical path (thinking-model empty content, §17.453).
    if not (body or "").strip():
        logger.warning("prompt_optimize_empty: blank optimized prompt; using raw (node=%s job=%s)", node_key, job_id)
        body = task_prompt
    return body, opt_result


def _no_nul(v):
    """§17.2563 (backstop) — Postgres refuses U+0000 in text and jsonb. model_router strips it from every reply;
    the terminal writes strip it again so text that reached them another way (a runner's output, a file read)
    cannot raise there and leave the step `running`."""
    return v.replace("\x00", "") if isinstance(v, str) else v


async def _set_node_status(
    db: AsyncSession,
    node_id: str,
    status: str,
    output: str | None = None,
    optimized_prompt: str | None = None,
    verification_reason: str | None = None,
    confidence: float | None = None,
    set_confidence: bool = False,
    expected_status: str | tuple[str, ...] | None = None,
) -> bool:
    """Update node status. COALESCE preserves prior values when caller passes None.

    §17.1107 (ledger S-5) — ``expected_status`` also accepts a tuple
    (``status IN (...)``), every terminal write in the execution body passes
    it, and a refused write is logged (``node_status_write_refused``) so the
    stale-writer case leaves evidence instead of silently losing.

    ``verification_reason`` writes to ``last_verification_reason``. When the
    caller passes ``None`` we COALESCE so a successful pass after a prior
    failure preserves the historical reason — useful for audit; not
    re-injected because the read path on the next retry is gated by status
    + retry_count, not by the column itself.

    ``confidence`` is written **only** when ``set_confidence=True`` (§17.407 —
    folded in from a separate UPDATE+commit so the verifier's confidence lands
    atomically with the terminal status, one round-trip instead of two). The
    CASE guard lets the verification path write ``None`` explicitly (skipped /
    zero-confidence nodes) while every other caller leaves the column untouched.

    §17.854 (audit A1) — ``expected_status`` adds an ``AND status = :expected``
    predicate so a write only lands if the row is still in the expected state.
    Returns True iff a row was updated. Used by the post-execution persist to
    stop an orphaned serial executor (whose run outlived a client-disconnect
    cancel) from overwriting the cleanup task's ``running → failed`` mark with a
    stale ``done``. Default None → no predicate, byte-identical to before, so
    every other caller (skip, retry-reset, best-of-N) is unchanged.

    Migration 026 added ``last_verification_reason``; pre-026 deployments of
    this code path raise ``UndefinedColumn`` on the first call. Run migrations
    on startup (default) or via `make migrate` after deploy.
    """
    where = "WHERE id = :id"
    if isinstance(expected_status, tuple):
        where += f" AND status IN ({sql_status_list(expected_status, vocabulary=NODE_STATUSES)})"
    elif expected_status is not None:
        where += " AND status = :expected"
    res = await db.execute(
        text(f"""
            UPDATE dag_nodes
            SET status = :status,
                output_text = COALESCE(:output, output_text),
                optimized_prompt = COALESCE(:optimized_prompt, optimized_prompt),
                last_verification_reason = COALESCE(:verification_reason, last_verification_reason),
                status_reason = COALESCE(:verification_reason,
                                         CASE WHEN :status = 'skipped' THEN :output END, status_reason),
                confidence = CASE WHEN :set_confidence
                             THEN CAST(:confidence AS double precision)
                             ELSE confidence END,
                completed_at = CASE WHEN :status IN ('done','failed','skipped')
                               THEN NOW() ELSE completed_at END
            {where}
            RETURNING id
        """),  # noqa: S608 — sql_status_list allow-list
        {
            "id": str(node_id),
            "status": status,
            "output": _no_nul(output),
            "optimized_prompt": _no_nul(optimized_prompt),
            "verification_reason": _no_nul(verification_reason),
            "confidence": confidence,
            "set_confidence": set_confidence,
            **({"expected": expected_status} if isinstance(expected_status, str) else {}),
        },
    )
    updated = res.fetchone() is not None
    if not updated and expected_status is not None:
        logger.warning(
            "node_status_write_refused: node=%s to=%s expected=%s",
            node_id, status, expected_status,
        )
    await db.commit()
    return updated

async def _log_execution(
    db: AsyncSession,
    job_id: str,
    node_id: str,
    level: str,
    message: str,
    details: dict | None = None,
) -> None:
    await db.execute(
        text("""
            INSERT INTO execution_logs (job_id, node_id, log_level, message, details)
            VALUES (:job_id, :node_id, :level, :message, :details)
        """),
        {
            "job_id": job_id,
            "node_id": str(node_id),
            "level": level,
            "message": _no_nul(message),
            "details": json.dumps(model_router._strip_nul_obj(details or {})),   # jsonb refuses \\u0000 too
        },
    )
    await db.commit()

async def _all_nodes_done(db: AsyncSession, job_id: str) -> bool:
    row = await db.execute(
        text("""
            SELECT COUNT(*) FROM dag_nodes
            WHERE job_id = :job_id AND status NOT IN ('done', 'skipped')
        """),
        {"job_id": job_id},
    )
    return row.scalar() == 0


# §17.854 (audit A1/A5) — terminal job-status flips funnel through these two
# guarded helpers so the "don't overwrite a terminal state" predicate lives in
# ONE place across the three autocomplete/blocked copies inside execute_next_node.
_TERMINAL_JOB_STATUSES = tuple(sorted(TERMINAL_JOB_STATUSES))  # §17.1107 — one vocabulary


async def _flip_job_completed(db: AsyncSession, job_id: str) -> bool:
    """Flip a job to 'completed', returning True iff THIS call won the flip.

    Guard: never resurrect an already-terminal job. Before §17.854 the predicate
    was ``status != 'completed'``, so an orphaned serial executor finishing after
    a client-disconnect cancel (job → 'cancelled', node → 'failed' by the cleanup
    task) would flip 'cancelled' → 'completed' and compile a deliverable for a job
    the operator cancelled. ``NOT IN (completed,cancelled,failed)`` still permits
    the legitimate running/executing/blocked → completed transitions (a retry that
    finishes the last node of a blocked job).
    """
    res = await db.execute(
        text(
            # §17.1639 — a completed job asks nothing: any parked frame left behind goes with it
            # §17.2108 — nor the failure text of a block the retry got past
            "UPDATE jobs SET status = 'completed', metadata = COALESCE(metadata, '{}'::jsonb) - 'awaiting_decision', "
            "error_summary = NULL "
            "WHERE id = :jid AND status NOT IN ('completed','cancelled','failed') "
            "RETURNING id"
        ),
        {"jid": job_id},
    )
    return res.fetchone() is not None


async def _complete_finished_job(db: AsyncSession, job_id: str, *, reason: str) -> bool:
    """Complete a job whose every step is finished: flip it to 'completed' and compile its deliverable. True iff
    THIS call won the flip (a job some other writer already completed is left as it is, and nothing is compiled
    twice).

    §17.2066 — the one finisher for a run that finds nothing left to do. It was inline in ``execute_next_node``'s
    no-claimable branch (the serial path's terminal), and the parallel frontier's terminal never reached it: that
    branch assumed the last WORKER had autocompleted the job. A run started by an approval (resolve_run → decide
    restarts the run) whose step the approval already settled claims nothing and runs no worker, so nobody completed
    the job — the cleanup's safety default did (``running->completed (reason=None)`` at WARNING, twice on job
    0fb4ea7f on 2026-11-28), without the deliverable compile and without §17.1639's frame strip. Both terminals call
    this now, and the flip names its reason.

    §17.2069 — and so does the per-step autocomplete (the step that verified was the last one,
    ``reason="last_step_verified"``), which kept its own copy: no flywheel hook, and a different rule for a job with
    nothing to compile."""
    flipped = await _flip_job_completed(db, job_id)  # §17.854 (A1)
    await db.commit()
    if flipped:
        await _job_became_completed(db, job_id, reason=reason)
    return flipped


async def _job_became_completed(db: AsyncSession, job_id: str, *, reason: str) -> None:
    """§17.2069 — what follows EVERY flip to ``completed`` the engine's run makes, whoever won it (the guarded flip
    above, `skip_node`'s transition, the run cleanup's backstop): the INFO ``job_finished`` line naming why, then the
    deliverable (`_store_completion_deliverable`). The caller has won the flip and committed it."""
    logger.info("job_finished: job=%s reason=%s", job_id, reason)
    await _store_completion_deliverable(db, job_id)  # §17.2065 — the one completion


async def _finished_work_fingerprint(db: AsyncSession, job_id: str) -> str:
    """§17.2069b — what a job's partial deliverable is compiled FROM: each finished (`done`/`skipped`) step, its status
    and its output. Equal fingerprints mean a recompile would read the same steps; the blocked branch serves its
    cached partial only then."""
    return (await db.execute(text(
        "SELECT md5(COALESCE(string_agg(node_key || ':' || status || ':' || md5(COALESCE(output_text, '')), ',' "
        "ORDER BY node_key), '')) FROM dag_nodes WHERE job_id = :jid AND status IN ('done', 'skipped')"),
        {"jid": job_id})).scalar() or ""


async def _withdraw_stale_frame(db: AsyncSession, job_id: str) -> None:
    """§17.1989 — whenever the run settles a step, the parked frame is read against its step's row
    (`decision_pause.withdraw_stale_frame`): a step finished, skipped, deleted or rewritten under its question takes
    the question with it, whichever of the many status writers moved it. (A Run reaching a parked step whose text
    changed re-drafts and re-parks it, so a Run's start needs no read of its own.) The step's own status is already
    committed: a failure here is logged loudly and does not undo it."""
    from app.modules import decision_pause
    try:
        if await decision_pause.withdraw_stale_frame(db, job_id):
            await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("decision_withdraw_failed job=%s", job_id)


async def _store_completion_deliverable(db: AsyncSession, job_id: str) -> None:
    """What a job that just became `completed` gets: its compiled deliverable, its artifacts, the flywheel hook.

    §17.2065 — lifted out of `execute_next_node`'s "nothing left to claim, every step finished" branch so a skip that
    finishes the last open step (`skip_node`) completes the job the same way a run does, not by a bare status flip
    that leaves no deliverable. The caller has already won the `completed` flip and committed it.

    §17.2069b — the rule for a completion with NOTHING to compile (no finished step produced output -- every step
    skipped, say): the job has no deliverable, so it stores none -- `retract_deliverable`, the same NULLs a retry
    writes (`_compile_output` returns None precisely "so callers can store compiled_output=NULL"). Before, this helper
    wrote nothing in that case, so a PARTIAL deliverable cached while the job was blocked became its final one; the
    per-step autocomplete wrote NULL. A compiled deliverable also drops the partial's cache key: it is not a partial."""
    # X.2: _compile_output now returns (text, was_synthesized).
    compiled, was_synthesized = await _compile_output(job_id, db)
    if not compiled:
        await retract_deliverable(db, job_id)  # §17.2071 — and the partial's artifact rows with it
        await db.commit()
        logger.info("compiled_output_stored: chars=0 synthesized=False job=%s (nothing to compile)", job_id)
        return
    kind = await compute_deliverable_kind(job_id, db)  # §17.519
    await db.execute(
        text(
            "UPDATE jobs SET compiled_output = :co, "  # noqa: S608 — PARTIAL_COMPILE_OF_KEY constant
            "compiled_output_synthesized = :syn, "
            "deliverable_kind = :dk, "
            f"metadata = COALESCE(metadata, '{{}}'::jsonb) - '{PARTIAL_COMPILE_OF_KEY}' WHERE id = :jid"
        ),
        {"co": compiled, "syn": was_synthesized,
         "dk": kind, "jid": job_id},
    )
    logger.info("compiled_output_stored: chars=%s synthesized=%s job=%s", len(compiled), was_synthesized, job_id)
    # §17.598 — commit the deliverable BEFORE persisting
    # artifacts, and run artifacts in their OWN session. The
    # artifact INSERT shares the deliverable's transaction
    # otherwise, so a DBAPI error there (e.g. a NUL byte in
    # node output) aborts the tx and the trailing commit
    # silently loses compiled_output on an already-'completed'
    # job. Best-effort: never let an artifact write break it.
    await db.commit()
    try:
        async with async_session() as _adb:
            await persist_job_artifacts(job_id, _adb, deliverable_kind=kind)
            await _adb.commit()
    except Exception:
        logger.exception("persist_job_artifacts failed (complete) job=%s", job_id)
    # §17.576 — learning flywheel (opt-in): a high-grounding
    # deliverable becomes a retrievable exemplar. No-op when
    # the valve is off or grounding is below threshold.
    try:
        _grow = await db.execute(
            text("SELECT metadata->'grounding'->>'score' FROM jobs WHERE id = :jid"),
            {"jid": job_id},
        )
        _gscore = _grow.scalar()
        from app.modules.flywheel import maybe_ingest_exemplar
        await maybe_ingest_exemplar(
            job_id=job_id, compiled_output=compiled,
            deliverable_kind=kind,
            grounding_score=float(_gscore) if _gscore is not None else None,
        )
    except Exception:
        logger.exception("exemplar_ingest hook failed job=%s", job_id)


async def _flip_job_blocked(db: AsyncSession, job_id: str) -> bool:
    """Flip a job to 'blocked', returning True iff THIS call won the flip.

    Guards: (a) never overwrite a terminal state; (b) never block a job that
    still has a RUNNING node — a concurrent ``POST /execute`` against a streaming
    ``/execute/all`` used to take the no-next-node path (its only pending
    candidates dep on a running node) and flip the live job to 'blocked'
    mid-run (§17.854 audit A5).
    """
    res = await db.execute(
        text(
            "UPDATE jobs SET status = 'blocked' "
            "WHERE id = :jid AND status NOT IN ('completed','cancelled','failed','blocked') "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM dag_nodes WHERE job_id = :jid AND status = 'running') "
            "RETURNING id"
        ),
        {"jid": job_id},
    )
    return res.fetchone() is not None

# ---------------------------------------------------------------------------
# Core execution
# ---------------------------------------------------------------------------

# §17.854 (audit A3) — was a byte-identical duplicate of
# prompt_assembly.truncate_output; aliased to the single source so the two can't
# drift. Name kept for the existing callers/tests that reference it here.
_truncate_output = truncate_output


async def _fetch_upstream_outputs(
    db, job_id: str, depends_on: list[str]
) -> dict[str, tuple[str, float | None]]:
    """Fetch (output_text, confidence) for upstream nodes by node_key.

    §17.477 — confidence is the verifier's 0..1 score (NULL for un-verified
    or skipped-verify nodes). The caller annotates each upstream section with
    it and, when over the size cap, weights the truncation budget by it.
    """
    if not depends_on:
        return {}
    rows = await db.execute(
        text(
            # §17.3820 — a step skipped with no output carries why (its reason: "skipped by <who>: <why>"). Live (job
            # 62bcf026 T13, 2026-12-27): T12 was skipped with the record of the smoke test run by hand; T13 was handed
            # an empty T12 and wrote "smoke test: not run".
            "SELECT node_key, COALESCE(NULLIF(output_text, ''), CASE WHEN status = 'skipped' "
            "THEN last_verification_reason END) AS output_text, confidence FROM dag_nodes "
            # §17.1653 — a SKIPPED step carries its evidence too (the skip note: "measured instead", "nothing to fix")
            "WHERE job_id = :jid AND node_key = ANY(:keys) AND status IN ('done', 'skipped')"
        ),
        {"jid": job_id, "keys": depends_on},
    )
    return {
        r.node_key: (r.output_text or "", r.confidence)
        for r in rows.fetchall()
    }


async def _fetch_upstream_labels(db, job_id: str, keys: list[str]) -> dict[str, str]:
    """§17.1653 — `{node_key: "<title> — <status>"}`, so a section says WHICH step it is.

    Live (job 5db1b088 T31, 2026-10-18): the report was handed `### T11 (finished …)` and `403` and called T11 an
    "API key check" that failed (it was qBittorrent reachability, where 403 means it answered); `### T26` became a
    "route/kill-switch check" (it was the panel's 17 routes). The model named each step from its output."""
    if not keys:
        return {}
    try:
        async with savepoint(db):   # §17.2578 — a failure here leaves the session usable
            rows = await db.execute(
                text("SELECT node_key, title, status FROM dag_nodes WHERE job_id = :jid AND node_key = ANY(:keys)"),
                {"jid": job_id, "keys": list(keys)})
            return {r.node_key: f"{r.title} — {r.status}" for r in rows.fetchall()}
    except Exception as exc:                 # a label must never sink the step it labels
        logger.warning("upstream_labels_failed job=%s err=%r", job_id, exc)
        return {}


async def _settled_keys(db, job_id: str, node_key: str) -> list[str]:
    """§17.1653 — every step of the job already settled, in plan order: what a REPORT step reports on. Its planned
    `depends_on` misses the steps inserted while the job ran (live: RK1/PK1/IB1, the three fixes) and the report
    never saw them.

    §17.3930 — never a step built on it: live (job 62bcf026 T13, rerun 2026-12-27 20:59 with T14–T16 kept), the test
    record read the run instructions, the coherence check and the final package -- all three built on T13, the package
    quoting T13 itself -- and when T15 changed, T13's input fingerprint changed with it and its reviewed draft was
    dropped (§17.3750) as "written on other inputs". What a step is built on does not include what is built on it."""
    try:
        async with savepoint(db):   # §17.2578 — a failure here leaves the session usable
            rows = (await db.execute(
                text("SELECT node_key, depends_on, status FROM dag_nodes WHERE job_id = :jid ORDER BY execution_order"),
                {"jid": job_id})).fetchall()
            built_on: set[str] = set()
            grew = True
            while grew:
                grew = False
                for r in rows:
                    if r.node_key not in built_on and ({node_key} | built_on) & set(r.depends_on or []):
                        built_on.add(r.node_key)
                        grew = True
            return [r.node_key for r in rows if r.node_key != node_key and r.node_key not in built_on
                    and r.status in ("done", "skipped", "failed")]
    except Exception as exc:
        logger.warning("settled_keys_failed job=%s err=%r", job_id, exc)
        return []


async def _fetch_upstream_finished(db, job_id: str, depends_on: list[str]) -> dict[str, object]:
    """§17.1566 — when each upstream node finished (``completed_at``), by node_key.

    Live (job 263e920a, T8): three census siblings T7/T7v2/T7v3 fed the final report. T7v2 and T7v3
    had last run BEFORE the library rebuild (902 Movie rows), T7 after it (Series/Season/Episode, the
    real state) — and the report called T7v3 "the most recent pass" by its key, concluding 902 items
    still lacked metadata. A section's recency is a fact the engine holds; the model must not infer it
    from a name."""
    if not depends_on:
        return {}
    try:
        async with savepoint(db):   # §17.2578 — a failure here leaves the session usable
            rows = await db.execute(
                text("SELECT node_key, completed_at FROM dag_nodes WHERE job_id = :jid AND node_key = ANY(:keys) "
                     "AND status IN ('done', 'skipped')"),
                {"jid": job_id, "keys": depends_on})
            return {r.node_key: r.completed_at for r in rows.fetchall() if r.completed_at is not None}
    except Exception as exc:                 # an annotation must never sink the step it annotates
        logger.warning("upstream_finished_lookup_failed job=%s err=%r", job_id, exc)
        return {}


def _balanced_shell(s: str) -> bool:
    """True when ``s`` closes every quote it opens (so a multi-line `$ command` has ended)."""
    import shlex
    try:
        shlex.split(s)
        return True
    except ValueError:
        return False


def _result_of(output_text: str) -> str:
    """§17.1567 — what a supervised step PRINTED, for the steps that consume it.

    A supervised node's ``output_text`` is its record: the drafted runbook (`## Run this` + a fenced
    command block), then `## Executed on <runner>` with each `$ command` followed by its output, then
    `## Verify results`. Downstream that is the wrong face: live (T8, job 263e920a) the report step saw
    three census sections each OPENING with the planner's `for item in …; do curl … | jq …` block and
    a 40-line `python3 -c` payload, mirrored them ("Commands to run on pve-runner…"), and the census
    table itself sat in the part the size cap truncated. The record stays whole on the node; the
    consumer gets the outputs — the runbook dropped, every `$ command` (quote-balanced across lines)
    dropped, the printed results and verify outputs kept."""
    text_value = str(output_text or "")
    if "## Executed on" not in text_value:
        return text_value
    _head, _, rest = text_value.partition("## Executed on")
    lines = rest.split("\n")
    out: list[str] = ["## Results (what the step's commands printed)"]
    i = 1                                           # skip the remainder of the `## Executed on …` header line
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("$ "):
            buf = ln[2:]
            while not _balanced_shell(buf) and i + 1 < len(lines):
                i += 1
                buf += "\n" + lines[i]
            i += 1
            continue
        out.append(ln)
        i += 1
    return "\n".join(out).rstrip() + "\n"


def _format_upstream_block(upstream_outputs: dict, node_key: str = "", finished: dict | None = None,
                           labels: dict | None = None, budget: int | None = None, primary: list | None = None,
                           code_interfaces: bool = True) -> str:
    """§17.477 — render the MANDATORY-CONTEXT upstream block from
    ``{node_key: (text, confidence)}`` items.

    §17.1566 — ``finished`` (``{node_key: completed_at}``) orders the sections by when they finished,
    oldest first, stamps each with its time, and says that where two disagree the LATER one is the
    current state — so a report step reads recency off the engine's facts, not off a node's name.

    - Annotates each section header with the upstream node's verifier
      confidence (omitted for NULL / un-verified nodes).
    - When the total exceeds ``settings.max_upstream_chars``, allocates each
      node's surviving char budget by ``confidence × length`` (NULL = 0.5,
      neutral) when ``settings.upstream_confidence_ranking_enabled``, else by
      length alone (legacy). Keeps the ``compile_output_min_chunk`` floor.

    Returns ``""`` for empty input. The result is a PREFIX ending in the YOUR
    TASK header — prepend it to the raw prompt. Accepts a bare ``str`` value
    defensively (degrades to no confidence) so mocks need not return tuples.
    """
    if not upstream_outputs:
        return ""
    texts: dict[str, str] = {}
    confs: dict[str, float | None] = {}
    for nk, val in upstream_outputs.items():
        if isinstance(val, tuple):
            txt, conf = val
        else:
            txt, conf = val, None
        texts[nk] = _result_of(txt)            # §17.1567 — the outputs, not the record's command text
        confs[nk] = conf

    total_chars = sum(len(v) for v in texts.values())
    truncated_keys: list[str] = []
    _budget = int(budget or settings.max_upstream_chars)          # §17.1653 — a report step passes its own
    if total_chars > _budget:
        # §17.1688 — a report step reads every settled step (§17.1653), but what it SYNTHESISES is its own depends_on:
        # live (job c2518102 T20 "Synthesize root cause findings"), its nine research steps shared the budget with every
        # raw measurement and came out cut. Its direct inputs weigh 4× in the fair share.
        _prim = {str(k) for k in (primary or [])}
        _w = {nk: (_conf_or_default(confs[nk]) if settings.upstream_confidence_ranking_enabled else 1.0)
                  * (4.0 if nk in _prim else 1.0) for nk in texts}
        shares = fair_shares({nk: len(t) for nk, t in texts.items()}, _budget, _w)
        interfaced: list[str] = []
        if code_interfaces:
            # §17.1758 — a code step reading code gets each over-share module's INTERFACE (every name and signature,
            # exact) instead of its head and tail; a module that fits its share stays whole. Then, only if still over,
            # the fair-share cut runs on what is left. Live (job 2772acae T22): 14 modules, 147k chars, each cut in the
            # middle; the tests guessed `result.orders` and an import T14 no longer has. As interfaces: 24.6k.
            # §17.4090 — and so does EVERY step (the default): a module's head and tail serve no reader better than its
            # exact interface. Replayed on job 5b4880c0's pending T11 "Validate end-to-end result" (an LLM check over
            # T9, T10, RUN and the approved work behind them: 900,621 chars at a 100,000 budget), the middle cut took
            # 802,562 chars -- every module reached the check as a head and a tail; with interfaces, 119,447, and every
            # module's names and signatures came through exact. Under its budget a step reads the same as before.
            from app.modules.code_interface import shrink_code
            for nk in texts:
                if len(texts[nk]) > max(settings.compile_output_min_chunk, shares[nk]):
                    small, used = shrink_code(texts[nk], len(texts[nk]), _truncate_output)
                    if used and len(small) < len(texts[nk]):
                        texts[nk] = small
                        interfaced.append(nk)
            if sum(len(v) for v in texts.values()) > _budget:
                shares = fair_shares({nk: len(t) for nk, t in texts.items()}, _budget, _w)
            else:
                shares = {nk: len(t) for nk, t in texts.items()}
        for nk in texts:
            share = max(share_floor(settings.compile_output_min_chunk, _budget, len(texts)), shares[nk])   # §17.2451
            if len(texts[nk]) > share:
                texts[nk] = _truncate_output(texts[nk], share)
                truncated_keys.append(nk)
        logger.info(
            "upstream_truncated",
            extra=dict(
                event="upstream_truncated",
                node_key=node_key,
                original_chars=total_chars,
                truncated_chars=sum(len(v) for v in texts.values()),
                upstream_nodes=truncated_keys,
                interfaced=interfaced,
                confidence_weighted=settings.upstream_confidence_ranking_enabled,
            ),
        )

    parts = []
    fin = finished or {}
    # §17.1566 — oldest first, so the LAST section is the latest state; a node with no time keeps plan order at the end.
    order = sorted(texts, key=lambda k: (fin.get(k) is None, fin.get(k) or 0, list(texts).index(k))) if fin else list(texts)
    for nk in order:
        c = confs[nk]
        suffix = f" (confidence: {c:.2f})" if c is not None else ""
        when = fin.get(nk)
        if when is not None:
            try:
                suffix += f" (finished {when.strftime('%Y-%m-%d %H:%M')} UTC)"
            except Exception:
                suffix += f" (finished {when})"
        _lab = (labels or {}).get(nk)
        parts.append(f"### {nk}{' — ' + _lab if _lab else ''}{suffix}\n{texts[nk]}")     # §17.1653 — which step it is
    ordered_note = (" They are listed in the order they FINISHED, oldest first; where two disagree, the later one "
                    "is the current state and the earlier one is history." if fin else "")
    return (
        "## Upstream Node Outputs (MANDATORY CONTEXT — your output MUST build on and be consistent with this work)\n"
        # §17.1565 — said plainly, because live (T8, job 263e920a) a report step read these as a plan still to be
        # carried out, doubted that the refresh had happened, and wrote the commands for someone to run it.
        "These steps ALREADY RAN before this one, in plan order. Each section below is a RESULT the machine "
        "produced, not a plan; this step runs nothing itself." + ordered_note + "\n\n"
        + "\n\n".join(parts)
        + "\n\n---\n\n## YOUR TASK (build on the upstream outputs above — do NOT rewrite or contradict them):\n"
    )


async def _maybe_node_grounding(
    job_id: str, node_id: str, output: str, evidence: str, *, tool: str | None,
) -> str:
    """§17.570 — per-node grounding loop (opt-in, default OFF). Score this
    node's output against the upstream evidence it was given; when it drifts
    below ``grounding_min_score``, CoVe-revise it IN PLACE so the corrected
    text is what gets persisted + consumed downstream — fixing drift at the
    node that introduced it. Fail-soft: a scorer/CoVe miss returns the original.
    The caller gates on groundable nodes (non-CodeGen/Shell, with evidence).
    """
    if not settings.node_grounding_enabled:
        return output
    from app.modules.faithfulness import score_faithfulness  # circular-safe
    verdict = await score_faithfulness(
        output, evidence, role=settings.faithfulness_model_role,
    )
    if verdict is None:
        return output
    score = verdict.get("score", 1.0)
    logger.info(
        "node_grounding_scored: job=%s node=%s score=%.2f supported=%d/%d tool=%s",
        job_id, node_id, score, verdict.get("supported", 0),
        verdict.get("total", 0), tool,
    )
    if score < settings.grounding_min_score:
        try:
            from app.modules.cove import cove_revise  # circular-safe
            rev = await cove_revise(
                output, evidence, role=settings.cove_model_role,
            )
            if rev and rev.get("changed") and rev.get("revised"):
                logger.info(
                    "node_grounding_corrected: job=%s node=%s score_before=%.2f",
                    job_id, node_id, score,
                )
                return rev["revised"]
        except Exception as exc:  # fail-soft — keep the original output
            logger.warning("node_grounding_correct_failed: node=%s err=%s", node_id, exc)
    return output


async def _best_of_n_inference(gen_fn, evidence: str, node_key: str) -> str:
    """§17.578 — generate ``best_of_n_count`` candidates concurrently and return
    the one best grounded in ``evidence`` (faithfulness score). Fail-soft: if all
    generations fail, falls back to a single generation; scoring misses count 0."""
    n = settings.best_of_n_count
    results = await asyncio.gather(
        *[gen_fn() for _ in range(n)], return_exceptions=True
    )
    cands = [r for r in results if isinstance(r, str) and r.strip()]
    if not cands:
        return await gen_fn()           # all failed → normal single path (may raise)
    if len(cands) == 1:
        return cands[0]
    from app.modules.faithfulness import score_faithfulness
    verdicts = await asyncio.gather(
        *[score_faithfulness(c, evidence, role=settings.faithfulness_model_role)
          for c in cands],
        return_exceptions=True,
    )
    scored = []
    for c, v in zip(cands, verdicts, strict=True):
        s = v.get("score", 0.0) if isinstance(v, dict) else 0.0
        scored.append((s, c))
    scored.sort(key=lambda x: x[0], reverse=True)
    logger.info(
        "best_of_n: node=%s candidates=%d best_score=%.2f",
        node_key, len(cands), scored[0][0],
    )
    return scored[0][1]


async def _fetch_rag_context(query: str, top_k: int = 2, domain: str | None = None) -> str:
    """Query RAG pipeline and format results as grounding context."""
    try:
        # §17.809 — quick mode disables the CPU cross-encoder rerank (~21 s/node
        # here); RRF fusion still orders the shortlist, so grounding survives.
        rag = await query_rag(
            query, top_k=top_k,
            skip_rerank=not settings.execution_rerank_enabled, domain=domain,
        )
        if rag.get("status") != "ok" or not rag.get("results"):
            return ""
        entries = []
        for r in rag["results"]:
            vec_score = r.get("scores", {}).get("vector", 0.0)
            rrf_score = r.get("scores", {}).get("rrf", 0.0)
            if vec_score < settings.rag_cosine_floor:
                logger.info("RAG skip low-relevance doc: %s (cosine=%.3f, rrf=%.4f, floor=%.3f)", r.get("title", "?"), vec_score, rrf_score, settings.rag_cosine_floor)
                continue
            entries.append(r)
        if not entries:
            logger.info("RAG: all results below cosine relevance threshold (%.3f)", settings.rag_cosine_floor)
            return ""
        # §17.2203 — the third consumer, and the one the prompt calls GROUND
        # TRUTH: 169 logged injections (11-20..12-04), each printed with no
        # score whatever the reranker said. Same renderer as the other two:
        # a relevance note per passage, the floor drop; full content kept.
        from app.modules.rag_pipeline import render_kb_results
        text_, kb_stats = render_kb_results({**rag, "results": entries}, content_chars=None)
        if not kb_stats["kept"]:
            logger.info("RAG: no result reached the relevance floor (%.3f) — %s",
                        settings.rag_relevance_floor, kb_stats)
            return ""
        return text_
    except Exception as e:
        logger.warning("RAG grounding failed: %s", e)
        return ""

# §17.854 (audit A3) — was a byte-identical duplicate of
# prompt_assembly.system_for_tool; aliased to the single source. Name kept for
# the callers/tests that reference execution_agent._system_for_tool.
_system_for_tool = system_for_tool


#: §17.1997 — the keys the engine's own round machinery writes into a step's tool_config: §17.1923
#: `extend_converging_step` (converging_rounds, converging_from) and §17.1848 `switch_code_model` (model_switched_from,
#: switched_for). They record a NEW ROUND of the same step, not a change of the step.
ROUND_BOOKKEEPING_KEYS = ("converging_rounds", "converging_from", "model_switched_from", "switched_for")
#: §17.2001 — a step with no tool_config (NULL, or JSON null) has the empty one: a round's first edit -- null to
#: `{converging_rounds, converging_from}` -- compared JSON null with `{}` and closed the window. Live (69fe61c4 T12L1,
#: 2026-11-22 21:08:39 UTC): the round's first attempt was shown none of the 16 tests the step had written, and the
#: round passed with 6 of them.
_TC_WITHOUT_ROUNDS = ("CASE WHEN jsonb_typeof(e.{side}->'tool_config') = 'object' THEN (e.{side}->'tool_config') - "
                      "array[" + ", ".join(f"'{k}'" for k in ROUND_BOOKKEEPING_KEYS) + "] "
                      "WHEN COALESCE(jsonb_typeof(e.{side}->'tool_config'), 'null') = 'null' THEN '{{}}'::jsonb "
                      "ELSE e.{side}->'tool_config' END")
#: §17.1815 — the run-log window since the step itself last changed (shared by prior_refusals and prior_imports)
#: §17.1997 — a tool_config edit closes it only when it changed more than the round bookkeeping: live (69fe61c4 T8,
#: 2026-11-22 15:35:08 and 15:48:01 UTC) each §17.1923 round edit closed it, so the round's first attempt was shown
#: no refusal and no draft and repeated the refusal the round before it had ended on. A text or tool edit still cuts.
_SINCE_THE_STEP_CHANGED = (
    "AND l.created_at > COALESCE((SELECT max(e.created_at) FROM dag_node_edits e JOIN dag_nodes d "  # noqa: S608 — code constants only
    "  ON d.job_id = e.job_id AND d.node_key = e.node_key WHERE d.id = CAST(:n AS uuid) "
    "  AND (e.op IN ('replan', 'restore', 'inputs_changed') OR (e.op = 'edit' "
    "       AND (COALESCE(e.after, '{}'::jsonb) ?| array['prompt_template', 'tool'] "
    "            OR (COALESCE(e.after, '{}'::jsonb) ? 'tool_config' AND "
    + _TC_WITHOUT_ROUNDS.format(side="after") + " IS DISTINCT FROM " + _TC_WITHOUT_ROUNDS.format(side="before")
    + "))))), '-infinity') ")
#: §17.1884 — the keep-list (§17.1864) starts over at a RESET: within one run every attempt keeps the names its
#: predecessors wrote; across resets the union snowballed (110, 133, 160, then 267 names a draw -- 94k chars, past the
#: generation ceiling, the redraws left with 68 findings they could not clear). A reset is a new run.
#: §17.1896 — but not at a reset the ENGINE made for itself: when a fix step opens for a sibling module (§17.1831) the
#: test step is reset to wait on it, and that is the same run -- its passing tests (§17.1891) and names stay kept.
#: Live (5b4880c0 T5, 2026-11-03 22:48 UTC): T5U4 opened, T5 reset, and the next attempt drew 14 tests from nothing
#: where 12 classes had passed. The operator's reset (`admin`) still starts over.
_SINCE_THE_STEP_CHANGED_OR_RESET = _SINCE_THE_STEP_CHANGED.replace(
    "e.op IN ('replan', 'restore', 'inputs_changed')",
    "e.op IN ('replan', 'restore', 'inputs_changed') OR (e.op = 'reset' AND COALESCE(e.edited_by, '') NOT LIKE '%engine%')")


# §17.2078 — every reader below orders by `l.created_at, l.id` (newest-first: `DESC, l.id DESC`), as §17.2075's
# upstream-fix query does: two attempts logged in one transaction share `created_at` and the order between them was
# undefined -- the refusal list, the "latest verdict wins" of passing tests and the newest draft could change between
# two reads of the same rows. `id` is a random UUID (the table has no sequence column), so it only makes a tie
# repeatable, not chronological.
def inputs_signature(upstream_outputs: dict | None) -> str:
    """§17.3630 — a fingerprint of what a step read: each upstream step's key and a hash of its output."""
    import hashlib
    h = hashlib.sha256()
    for k in sorted((upstream_outputs or {}).keys(), key=str):
        h.update(str(k).encode() + b"\0" + hashlib.sha256(str((upstream_outputs or {})[k] or "").encode()).digest())
    return h.hexdigest()[:32]


async def mark_inputs_changed(db, job_id: str, node_id: str, node_key: str, sig: str) -> bool:
    """§17.3630 — start the step's carry window over when its refused attempts were made on other inputs.

    Every carry from earlier attempts — the refusals (§17.1779), the newest one (§17.1997), the draft to correct
    (§17.1994), the tests to keep (§17.1864/§17.1891), the imports (§17.1851) — reads `_SINCE_THE_STEP_CHANGED`, and
    an `inputs_changed` edit is a change. Live (job 62bcf026 T7, 2026-12-26): its attempts were refused while the
    sandbox was broken (§17.3610) and while it could not see the approved design (§17.3620); after both fixes the reset
    rerun was handed that draft with "Correct it, do not start over: keep … constants", kept the 0.5 threshold, 64
    decisions, 120 s, 4096 MB and 40 questions, and the harness built on it lost the 20 questions. An attempt logged
    before this fingerprint existed counts as other inputs (once). Returns whether the window was started over."""
    newest = (await db.execute(text(
        "SELECT COALESCE(l.details->>'inputs', '') FROM execution_logs l WHERE l.job_id = :j AND l.node_id = :n "  # noqa: S608 — _SINCE_THE_STEP_CHANGED constant
        "AND l.message LIKE :failed " + _SINCE_THE_STEP_CHANGED + " ORDER BY l.created_at DESC, l.id DESC LIMIT 1"),
        {"j": job_id, "n": node_id, "failed": "%-> failed"})).scalars().first()
    if newest is None or newest == sig:
        return False
    await db.execute(text(
        "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by) "
        "VALUES (:j, :nk, 'inputs_changed', CAST(:b AS JSONB), CAST(:a AS JSONB), 'engine:inputs')"),
        {"j": job_id, "nk": node_key, "b": json.dumps({"inputs": newest or None}), "a": json.dumps({"inputs": sig})})
    logger.info("carry_window_restarted job=%s node=%s was=%s now=%s", job_id, node_key, newest or "-", sig)
    return True


async def _mark_inputs(job_id: str, node_id: str, node_key: str, node_snapshot: dict, upstream: dict) -> None:
    """§17.3630 — the step's input fingerprint on its snapshot (logged with a refused attempt), and the carry window
    started over when it differs. A helper: `execute_next_node` sits at pyright's complexity limit (#1178)."""
    node_snapshot["inputs_sig"] = inputs_signature(upstream)
    try:
        # its own committed session: the Phase-1 session is closed without a commit, and the carry reads that follow
        # (on `db`, read-committed) must see the window's new start
        async with async_session() as _mdb:
            if await mark_inputs_changed(_mdb, job_id, node_id, node_key, node_snapshot["inputs_sig"]):
                await _mdb.commit()
    except Exception as exc:
        logger.warning("inputs_mark_failed job=%s node=%s err=%r", job_id, node_key, exc)


async def prior_refusals(db, job_id: str, node_id: str, limit: int = 8) -> list[str]:
    """§17.1779 — the distinct reasons this step's earlier attempts were refused, oldest first (from the run log).
    §17.1815 — only since the step itself last CHANGED (its prompt, tool or tool config edited, or a replan/restore):
    live (follow-up 5b4880c0 T4, given a new prompt naming `paper_day_start_equity_recording.py`), "every one must stay
    fixed" listed the refusals of the version before, about `tests/test_paper_entry_batch.py` -- and two of three
    attempts went back to importing `paper_entry_batch`, the module the step no longer writes. §17.1815b — a plain
    reset (a retry of the same step), a reorder or a dependency change does not cut it: those refusals still apply."""
    rows = (await db.execute(text(
        "SELECT l.details->>'reason' FROM execution_logs l WHERE l.job_id = :j AND l.node_id = :n "  # noqa: S608 — _SINCE_THE_STEP_CHANGED constant
        "AND l.message LIKE :failed AND l.details->>'reason' IS NOT NULL "
        + _SINCE_THE_STEP_CHANGED + " ORDER BY l.created_at, l.id"),
        {"j": job_id, "n": node_id, "failed": "%-> failed"})).scalars().all()
    seen: list[str] = []
    keys: set[str] = set()
    for r in rows:
        r = (r or "").strip()
        k = " ".join(r.split())[:240]
        if r and k not in keys:
            keys.add(k)
            seen.append(r)
    return seen[-limit:]


#: §17.1994 chars of the last failed draft handed back to a CodeGen retry; every live T5 draft (23-35k) fits whole
_PRIOR_DRAFT_KEEP = 40_000


async def prior_draft(db, job_id: str, node_id: str) -> str:
    """§17.1994 — the draft this step's LAST refused attempt wrote (its `-> failed` log, §17.1974), over the same
    window as `prior_refusals` (since the step itself last changed), so the retry corrects it instead of starting
    over. Live (69fe61c4 T5, 2026-11-22 14:15-14:26 UTC): four attempts, each refused with line numbers into a draft
    the next one never saw -- each redraw wrote the module again from nothing (span labels "1w" -> "1 week" ->
    "1week" -> "1 week", `exchange_date`'s signature changed) and drew a new set of findings. Nothing when that
    attempt left no draft: the refusal's line numbers point at it and no other. A long draft keeps head and tail."""
    row = (await db.execute(text(
        "SELECT l.details->>'draft' FROM execution_logs l WHERE l.job_id = :j AND l.node_id = :n "  # noqa: S608 — _SINCE_THE_STEP_CHANGED constant
        "AND l.message LIKE :failed AND l.details->>'reason' IS NOT NULL "
        + _SINCE_THE_STEP_CHANGED + " ORDER BY l.created_at DESC, l.id DESC LIMIT 1"),
        {"j": job_id, "n": node_id, "failed": "%-> failed"})).scalars().first()
    return _kept_prior(str(row or ""))


def _kept_prior(draft: str) -> str:
    out = draft.strip()
    if len(out) <= _PRIOR_DRAFT_KEEP:
        return out
    tail = _PRIOR_DRAFT_KEEP // 4
    head = _PRIOR_DRAFT_KEEP - tail
    return f"{out[:head]}\n… [§17.1994: {len(out) - head - tail} chars of this draft cut] …\n{out[-tail:]}"


def _plain(text_: str) -> str:
    return "\n".join(ln.rstrip() for ln in text_.strip().splitlines())


def same_as_refused(output: str, prior: str) -> bool:
    """§17.3650 — is this draft the refused one (`prior_draft`) handed back unchanged? Compared as `prior_draft` keeps
    a draft (logged per §17.1974, kept per §17.1994), trailing spaces aside."""
    return bool(prior.strip()) and _plain(_kept_prior(failed_draft(output))) == _plain(prior)


_UNCHANGED_NOTICE = (
    "\n\n§17.3650 -- your answer was the refused draft above, returned unchanged, character for character. The "
    "refusal still stands and nothing in that draft answers it. Change the code the refusal names (read which file "
    "and which line it points at, and whose code that is), keep the rest as it is, and return the whole corrected "
    "answer.")


#: §17.3720 — the redraw of an unchanged draft is drawn hotter than the step's 0.7: at 0.7 with the notice appended,
#: the model returned the same draft again in 4 of 4 live cases (job 62bcf026 T9 ×3, T11, 2026-12-26)
_UNCHANGED_TEMPERATURE = 1.0


async def _redraw_if_unchanged(output: str, *, tool: object, node_snapshot: dict, regen, node_key: str,
                               job_id: str = "") -> str:
    """The output as it leaves generation: redrawn when a code retry is unchanged (§17.3650), and -- for the job's
    deliverable step -- carrying the finished program files (§17.3820, `package_files`; here, not in
    `execute_next_node`, which is at pyright's complexity limit); a text step's opening self-talk dropped (§17.3890)."""
    out = await _redraw_unchanged_code(output, tool=tool, node_snapshot=node_snapshot, regen=regen, node_key=node_key)
    if str(tool or "").lower() != "codegen":                       # §17.3890 — not the model talking to itself
        from app.modules.self_talk import strip_self_talk
        out = strip_self_talk(out, node_key=node_key)
    return await with_finished_files(out, job_id=job_id, node_key=node_key) if job_id else out


async def _redraw_unchanged_code(output: str, *, tool: object, node_snapshot: dict, regen, node_key: str) -> str:
    """§17.3650 — a code retry that returns its refused draft unchanged is redrawn once, told so, before any check
    spends the attempt on it. Live (job 62bcf026 T9, 2026-12-26): three attempts, each handed the draft and the
    refusal, each returned the draft byte for byte (md5 f262f349…, 29,314 chars); the step failed on its third without
    a line changed. A redraw that is still the same is kept: the checks refuse it as before."""
    prior = str(node_snapshot.get("prior_draft") or "")
    if str(tool or "").lower() != "codegen" or not same_as_refused(output, prior):
        return output
    logger.warning("codegen_unchanged_redraft node=%s chars=%d — redrawn (§17.3650)", node_key, len(output))
    try:
        again = await regen(_UNCHANGED_NOTICE, temperature=_UNCHANGED_TEMPERATURE)       # §17.3720
    except Exception as exc:
        logger.warning("codegen_unchanged_redraw_failed node=%s err=%r", node_key, exc)
        return output
    if not again or same_as_refused(again, prior):
        logger.warning("codegen_unchanged_redraft_again node=%s", node_key)
        return again or output
    return again


async def newest_refusal(db, job_id: str, node_id: str) -> str:
    """§17.1997 — the reason this step's LAST refused attempt was given, over the `prior_refusals` window: the
    refusal a new round's first attempt answers (its row's own reason was cleared by the round's reset)."""
    row = (await db.execute(text(
        "SELECT l.details->>'reason' FROM execution_logs l WHERE l.job_id = :j AND l.node_id = :n "  # noqa: S608 — _SINCE_THE_STEP_CHANGED constant
        "AND l.message LIKE :failed AND l.details->>'reason' IS NOT NULL "
        + _SINCE_THE_STEP_CHANGED + " ORDER BY l.created_at DESC, l.id DESC LIMIT 1"),
        {"j": job_id, "n": node_id, "failed": "%-> failed"})).scalars().first()
    return str(row or "").strip()


async def _carry_refusals(db, job_id: str, node_id: str, node_snapshot: dict) -> None:
    """§17.1779 — every earlier refusal of this step (`prior_refusals`), §17.1851 the modules its attempts imported.

    §17.1997 — read on EVERY attempt: a step whose window still holds refusals is retrying, whatever `retry_count`
    says. A new round -- §17.1923 converging, §17.1848 model switch, the operator's reset -- sets it back to 0, and the
    round's first attempt was handed neither. Live (69fe61c4 T8, 2026-11-22 15:30:48, 15:40:19, 15:51:52 UTC, 61,773
    chars each, no "Reviewer feedback"): each round opened with the refusal the one before it had cleared
    (`get_spy_benchmark(…)` without `start_date`/`end_date`; no table `paper_audit_trail`). The round's first attempt
    is given the newest refusal as its reason (`round_refusal`). A helper: `execute_next_node` sits at pyright's
    complexity limit (#1178)."""
    try:
        refusals = [str(r) for r in (await prior_refusals(db, job_id, node_id) or []) if str(r or "").strip()]
        if refusals:
            node_snapshot["prior_refusals"] = refusals
    except Exception as exc:
        logger.warning("prior_refusals_read_failed job=%s node=%s err=%r", job_id, node_snapshot.get("node_key"), exc)
    if not (node_snapshot.get("retry_count") or node_snapshot.get("prior_refusals")):
        return
    if not node_snapshot.get("retry_count"):
        try:
            node_snapshot["round_refusal"] = await newest_refusal(db, job_id, node_id)
        except Exception as exc:
            logger.warning("newest_refusal_read_failed job=%s node=%s err=%r", job_id, node_snapshot.get("node_key"),
                           exc)
    try:                                                    # §17.1851
        node_snapshot["prior_imports"] = await prior_imports(db, job_id, node_id)
    except Exception as exc:
        logger.warning("prior_imports_read_failed job=%s node=%s err=%r", job_id, node_snapshot.get("node_key"), exc)


async def _carry_prior_draft(db, job_id: str, node_id: str, node_snapshot: dict, tool: object) -> None:
    """§17.1994 — a CodeGen retry is handed its last refused draft (`prior_draft`). Not for other tools: a Shell
    step carries its run forward (`previous_attempt.carry_forward`). A helper: `execute_next_node` sits at pyright's
    complexity limit (#1178). §17.1997 — and a new round's first attempt (`retry_count` 0, refusals in the window,
    `_carry_refusals`), the switched model's too: the refusals cite lines of that draft."""
    if str(tool or "").lower() != "codegen" or not (node_snapshot.get("retry_count")
                                                     or node_snapshot.get("prior_refusals")):
        return
    try:
        draft = await prior_draft(db, job_id, node_id)
        if draft:
            node_snapshot["prior_draft"] = draft
    except Exception as exc:
        logger.warning("prior_draft_read_failed job=%s node=%s err=%r", job_id, node_snapshot.get("node_key"), exc)


def _reviewer_job_modules(es, rows: list[dict], brief: object, node_key: str, output: str) -> list[str]:
    """§17.1914 the job's modules for the code reviewer; §17.3710 under the names they really have: `app.modules.<m>`
    only for a job writing code for the engine itself, else the file names the sandbox runs them as (`job_files`)."""
    if es.targets_the_engine(brief if isinstance(brief, dict) else None):
        return [f"`app.modules.{m}` (step {k}): {es._public_api(c, 300) or '-'}"
                for m, (_p, c, k) in es.current_sources(rows).items()]
    from app.sandbox.job_files import reviewer_modules
    done = [r for r in rows if r.get("status") == "done" and str(r.get("tool") or "").lower() == "codegen"]
    return reviewer_modules(done, node_key, output)                     # the files the sandbox ran it beside


def _ec_module_imports(output: str) -> list[str]:
    from app.modules.engine_contracts import module_imports
    try:
        return module_imports(output)
    except Exception:                                    # never let the log line fail the node
        return []


def _ec_written_tests(output: str) -> dict[str, list[str]]:
    from app.modules.engine_contracts import written_tests
    try:
        return written_tests(output)
    except Exception:                                    # never let the log line fail the node
        return {}


async def prior_tests(db, job_id: str, node_id: str) -> dict[str, list[str]]:
    """§17.1864 — the tests this step's earlier attempts wrote, by test file, over the same window as
    `prior_refusals`: a retry clears the attempt's output, and the next attempt must keep every one of them. Live
    (5b4880c0 T5, 2026-10-29): 23 tests, then 11, 6, 5 across four attempts, the passing ones dropped with the rest."""
    rows = (await db.execute(text(
        "SELECT l.details->>'tests' FROM execution_logs l WHERE l.job_id = :j AND l.node_id = :n "  # noqa: S608 — _SINCE_THE_STEP_CHANGED_OR_RESET constant
        "AND l.message LIKE :failed AND l.details->>'tests' IS NOT NULL "
        + _SINCE_THE_STEP_CHANGED_OR_RESET + " ORDER BY l.created_at, l.id"),
        {"j": job_id, "n": node_id, "failed": "%-> failed"})).scalars().all()
    out: dict[str, list[str]] = {}
    for r in rows:
        try:
            for path, names in (json.loads(r or "{}") or {}).items():
                seen = out.setdefault(str(path), [])
                seen.extend(str(n) for n in names if str(n) not in seen)
        except (TypeError, ValueError, AttributeError):
            continue
    return out


async def prior_passing_tests(db, job_id: str, node_id: str) -> dict[str, dict[str, str]]:
    """§17.1891 — the source of every test that PASSED in this step's earlier attempts (the latest verdict of each
    name wins). Live (5b4880c0 T5, 2026-11-02): a2 failed one test of 32, a3 two, a4 ten -- each attempt redrew
    every body from scratch and the passing ones regressed with the rest. §17.1896 — the window is the step's own
    (`_SINCE_THE_STEP_CHANGED`: a replan, a restore, a new text), not the keep-list's: a reset -- the engine's for
    a fix step, or the operator's after one -- keeps what passed; a kept test a changed module no longer satisfies
    fails in the sandbox and is not kept again. Live (5b4880c0 T5, 2026-11-03 23:09 UTC): a cycle converged
    5 -> 4 -> 2 -> 1 failures with 13 of 14 tests kept, then the job blocked, and the operator's reset would have
    started the step from nothing."""
    # §17.1923 — and the latest verdict of each name really wins: a later attempt the sandbox RAN, in which a kept
    # test failed, takes it off. Live (5b4880c0 API_ALPACA_AUDITF1, 2026-11-05 03:41 UTC): all 18 failing tests of
    # its last attempt were kept tests -- each had passed once under an earlier draft's fixtures, failed in every
    # attempt since, and was spliced back into each new draft (the merge only ever added); 21 -> 24 -> 17 -> 22 failing
    rows = (await db.execute(text(
        "SELECT l.details->>'passed_tests', l.details->>'tests', l.details->>'reason' FROM execution_logs l "  # noqa: S608 — _SINCE_THE_STEP_CHANGED constant
        "WHERE l.job_id = :j AND l.node_id = :n AND l.message LIKE :failed "
        "AND (l.details->>'passed_tests' IS NOT NULL OR l.details->>'tests' IS NOT NULL) "
        + _SINCE_THE_STEP_CHANGED + " ORDER BY l.created_at, l.id"),
        {"j": job_id, "n": node_id, "failed": "%-> failed"})).all()
    from app.modules.engine_plan import sandbox_counts
    out: dict[str, dict[str, str]] = {}
    for passed_raw, tests_raw, reason in rows:
        try:
            passed = json.loads(passed_raw or "{}") or {}
            for path, defs in passed.items():
                if isinstance(defs, dict):
                    out.setdefault(str(path), {}).update({str(k): str(v) for k, v in defs.items()})
            if sandbox_counts(reason or "") is None:
                continue                                  # refused before the sandbox: no verdict on any test
            for path, names in (json.loads(tests_raw or "{}") or {}).items():
                ok = set((passed.get(path) or {}) if isinstance(passed.get(path), dict) else [])
                for name in names if isinstance(names, list) else []:
                    if str(name) not in ok:
                        out.get(str(path), {}).pop(str(name), None)
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def _blocks_that_say(block: str | None) -> list[str]:
    """A grounding block when it says something, else nothing (a helper: `execute_next_node` sits at pyright's
    complexity limit, #1178)."""
    return [block] if block else []


async def _surface_inherited_quietly(job_id: str, inherited: list[dict], title: str) -> None:
    """§17.1991 — the operator's alert for a defect the engine's own copy already has. A notice: it never stops the
    gate (a helper: `execute_next_node` sits at pyright's complexity limit, #1178)."""
    if not inherited:
        return
    try:
        from app.modules import engine_source as _es
        await _es.surface_inherited(job_id, inherited)
    except Exception as exc:          # noqa: BLE001 — the alert is a notice; the gate stands
        logger.warning("engine_inherited_alert_failed node='%s' error=%r", title, exc)


async def _engine_findings_split(job_id: str, node_key: str, output: str, test_syntax: list,
                                 title: str) -> tuple[list, list[dict]]:
    """§17.1749 findings for an engine-code output, with §17.1991's split: the findings on lines the engine's own copy
    already has go to the second list (and to the operator's alert), not the step's refusals. A helper:
    `execute_next_node` sits at pyright's complexity limit (#1178)."""
    from app.modules import engine_source as _es
    inherited: list[dict] = []
    async with async_session() as db:
        refs = test_syntax + await _es.engine_findings(db, job_id, node_key, output, inherited)
    await _surface_inherited_quietly(job_id, inherited, title)
    return refs, inherited


async def _inherit_module_tests(db, job_id: str, node_snapshot: dict, node: dict, tool: object) -> None:
    """§17.1992 — a code step that edits a module in place inherits that module's tests (`module_tests`): they join
    the keep-list as its own passing ones do (§17.1891), so an answer that drops one gets it back, and the prompt
    names them. A helper: `execute_next_node` sits at pyright's complexity limit (#1178)."""
    if str(tool or "").lower() != "codegen":
        return
    try:
        from app.modules import engine_source as _es
        # §17.2002 — the tests the step is there to change are never spliced back over its answer's
        node_snapshot["tests_to_fix"] = sorted(_es.tests_to_fix({**node_snapshot, "tool_config": node.get("tool_config")}))
        mt = _es.module_tests(await _es.code_rows(db, job_id), {**node_snapshot, "tool_config": node.get("tool_config")})
        if mt:
            mt["to_fix"] = node_snapshot["tests_to_fix"]
            node_snapshot["module_tests"] = mt
            node_snapshot["prior_passing"] = _es.with_module_tests(
                node_snapshot.get("prior_passing"), node_snapshot.get("prior_tests"), mt)
    except Exception as exc:
        logger.warning("module_tests_read_failed job=%s node=%s err=%r", job_id, node_snapshot.get("node_key"), exc)


async def prior_imports(db, job_id: str, node_id: str) -> list[str]:
    """§17.1851 — the job modules this step's earlier attempts imported, over the same window as `prior_refusals`
    (since the step itself last changed): a retry clears the attempt's output, so this is how the next attempt is
    shown what the functions it ran through say they do."""
    rows = (await db.execute(text(
        "SELECT l.details->>'imports' FROM execution_logs l WHERE l.job_id = :j AND l.node_id = :n "  # noqa: S608 — _SINCE_THE_STEP_CHANGED constant
        "AND l.message LIKE :failed AND l.details->>'imports' IS NOT NULL "
        + _SINCE_THE_STEP_CHANGED + " ORDER BY l.created_at, l.id"),
        {"j": job_id, "n": node_id, "failed": "%-> failed"})).scalars().all()
    out: set[str] = set()
    for r in rows:
        try:
            out |= {str(m) for m in json.loads(r or "[]")}
        except (TypeError, ValueError):
            continue
    return sorted(out)


async def _check_step_blocks(db, job_id: str, node: dict) -> str:
    """The blocks a checking step reads: the lab's pages as served (§17.2005), and the code steps it must cite
    (§17.4050). One call from the executor: `execute_next_node` sits at pyright's complexity limit."""
    from app.modules.lab_pages import block_for_step
    from app.modules.execution_verify import cited_code_block
    return ((await block_for_step(db, job_id, node)) or "") + await cited_code_block(db, job_id, node)


def _plan_fields(node, tool) -> dict:
    """§17.4020 — what the prompt needs from the step's plan that the node snapshot does not carry: its tool and whether
    it is the job's deliverable. Live (job 62bcf026 T16, 2026-12-28): the snapshot had neither, so `wants_files` and
    `formats_what_came_before` saw a step with no tool, flags or dependencies, and §17.3820's "write `<<file engine.py>>`
    … `<<step T14>>`" instruction reached no deliverable prompt since it was written (every package log: placed=[]).
    T16 copied the design document and the code into its reply and two of three attempts were refused at the
    16,384-token limit (58,500 chars). Nested under the snapshot's `plan` and unpacked by `_build_prompt` only: a top-level
    `tool` on the snapshot would change `step_module`."""
    n = node if hasattr(node, "get") else {}
    return {"tool": tool, "is_output_node": bool(n.get("is_output_node")), "is_deliverable": bool(n.get("is_deliverable"))}


def _build_prompt(node: dict, brief: dict, environment: dict | None = None) -> str:
    """Build execution prompt from node template + brief context.

    §17.854 (audit A3) — delegates to ``prompt_assembly.build_base_prompt`` so
    AUTONOMOUS node execution finally sees the §17.850 brief essentials
    (constraints / inputs_available / operator answers) that the local duplicate
    dropped — the exact §17.844/§17.845 blindness the shared module exists to
    prevent, which had been closed for the assist funnel but not here. The two
    prompt paths can no longer drift (a parity test guards it).

    Sprint W.1 — when ``retry_count > 0`` AND ``last_verification_reason`` is
    non-empty, a "Reviewer feedback" block is prepended (autonomous-only) so a
    retry sees the prior rejection instead of re-emitting the identical output.
    """
    node = {**node, **(node.get("plan") or {})}                           # §17.4020 — the step's tool and flags
    body = build_base_prompt(node, brief, environment, autonomous=True)   # §17.1564 — a run cannot ask
    from app.modules.package_files import INSTRUCTION, wants_files
    # §17.4020 — the deliverable step is told to place the finished files and documents whether or not the "formats"
    # block applies (it carries the same instruction when it does)
    body += formats_what_came_before(node) or (INSTRUCTION if wants_files(node) else "")     # §17.1565 / §17.3820
    feedback = _format_reviewer_feedback(node)
    return f"{feedback}{body}" if feedback else body


#: §17.1565 — a step whose work is to shape what earlier steps produced: a report, a summary, a list.
#: §17.1684 — and the steps that COMBINE what came before: live (job c2518102 T9 "Aggregate missing media dataset", T20
#: "Synthesize root cause findings … Merge all research"), with the default 8000-char budget split by length, T8's 40k of
#: raw profile JSON took it and T9 wrote "payload truncated" for the measurements it had been handed
_FORMATS_UPSTREAM_RE = re.compile(
    r"\b(?:format|summari[sz]e|report|compile|write\s+up|present|collate|consolidate|tabulate"
    r"|aggregate|combine|synthesi[sz]e|merge|roll\s*up"
    # §17.3820 — and a step that assembles the deliverable or checks the pieces agree. Live (job 62bcf026): T16
    # "Assemble the user-facing final artifact" and T15 "Validate deliverables coherence" read only their planned
    # dependencies; the code never reached either, and T16 wrote a program of its own.
    r"|assemble|bundle|final\s+(?:artifact|deliverable|package)|coheren\w*)\b", re.I)


def formats_what_came_before(node: dict) -> str:
    """§17.1565 — the instruction for a report/format step that CONSUMES upstream results.

    Live (job 263e920a, T8 "Produce missing metadata report. Format the verification results into a
    human-readable report. This is the final deliverable."): with the brief's goal ("run a full
    metadata and image refresh … verify … report") in its context, the step took the GOAL as its
    task — "## Node capability mismatch … Required operator actions: 1. read the API key … 2. trigger
    the refresh …" — six commands for a machine the engine can reach, and called the census it was
    handed a "pre-refresh baseline". §17.1259 refused it as instructions-not-work, three times, and
    the job blocked with the report's every input in hand. The brief says what the JOB does; this
    step's inputs are the upstream results, which already happened."""
    n = node or {}
    deps = n.get("depends_on") or []
    if not deps or str(n.get("tool") or "LLM").strip().lower() not in ("llm", ""):
        return ""
    text = " ".join(str(n.get(k) or "") for k in ("title", "prompt_template", "description"))
    if not _FORMATS_UPSTREAM_RE.search(text):
        return ""
    from app.modules.package_files import INSTRUCTION, wants_files
    return (
        "\n\nTHIS STEP FORMATS WHAT CAME BEFORE. Its inputs are the upstream results above, from steps that "
        "already ran; the project goal is what the whole JOB did, not what this step must now do. Produce the "
        "deliverable FROM those results — the report, the list, the verdict, with the real names and numbers "
        "they carry. Do not write commands for anyone to run, do not restate the job's goals as actions to "
        "perform, and do not doubt that the upstream steps ran: a listed output is a result. If an upstream "
        "result is missing or contradicts another, say so in one line inside the deliverable — and still "
        "produce it."
    ) + (INSTRUCTION if wants_files(n) else "")                              # §17.3820

# §17.299 — `_format_reviewer_feedback` lives in `execution_retry` so the
# audit's hot-path-file convention is met. Re-import keeps the original
# name reachable from this module (tests + the `_build_prompt` caller above
# both reference it on `execution_agent`).
from app.modules.execution_retry import _format_reviewer_feedback
from app.modules.package_files import with_finished_files   # §17.3820
# §17.1039 — the evidence layer on the executor (need → dated sources → verified output).
from app.modules.stale_importers import reopen_stale_importers
from app.modules.execution_evidence import (
    evidence_summary, fetch_upstream_flagged, node_need, render_node_sources,
    verify_node_output, web_sources, node_task_text as node_task_text_for,
)

# ---------------------------------------------------------------------------
# Public API

# ── Tool Dispatch ────────────────────────────────────────────

async def _searxng_search(query: str, max_results: int = 5) -> str:
    """Search SearXNG, return formatted results.

    §17.2221 — through the one SearXNG search (`research_extractors.searxng_search`):
    curated engines (§17.712), relevance gate + a wide-net retry when nothing
    relevant survived (§17.729 / §17.1435), and every answer AND failure
    recorded for /health — this copy's ``raise_for_status`` used to turn a
    SearXNG 429 into an exception that /health never heard about."""
    from app.modules.research_extractors import searxng_search

    sr = await searxng_search(query, max_results=max_results)
    if not sr.results:
        if sr.error is not None:
            return f"SearXNG search failed: {sr.error}"
        return "No search results found."
    lines = []
    for i, r in enumerate(sr.results, 1):
        title = r.get("title", "Untitled")
        snippet = r.get("content", "No snippet")
        url = r.get("url", "")
        lines.append(f"[{i}] {title}\n    {snippet}\n    {url}")
    return "\n\n".join(lines)

def _fenced_kb_block(rag_block: str) -> str:
    """§17.2163 — retrieved passages are data, fenced (a passage can carry text
    that was ingested from a hostile page). The engine's own status line
    ("No knowledge base results…", "Knowledge base unavailable…") is not."""
    if rag_block.startswith(("No knowledge base results", "Knowledge base ")):
        return rag_block
    return fence(rag_block, "knowledge base")


async def _milvus_search(query: str, node_key: str = "?", domain: str | None = None,
                         *, max_candidates: int | None = None,
                         rerank_query: str | None = None) -> str:
    """Call query_rag(), return formatted context with structured logging.

    §17.1110 — ``max_candidates`` caps the RRF shortlist the reranker scores
    (None → ``settings.rerank_max_candidates``); the assist paths pass their
    own smaller cap, execution nodes keep the default.
    §17.2270 — ``rerank_query`` (assist) scores the hits against the question
    while ``query`` (question + hint) drives the search; None → ``query``.
    """
    try:
        rag_result = await query_rag(query, domain=domain, top_k=5, max_candidates=max_candidates,
                                     rerank_query=rerank_query)
        results = rag_result.get("results", [])
        metadata = rag_result.get("metadata", {})

        # Structured retrieval log
        domains_found = set(r.get("domain", "unknown") for r in results)
        # §17.2203 — the shared renderer: each passage says how well it
        # matched, passages below the relevance floor are left out, and an
        # all-dropped result says "nothing relevant" instead of distractors.
        from app.modules.rag_pipeline import render_kb_results
        formatted, kb_stats = render_kb_results(rag_result)
        total_chars = len(formatted) if kb_stats["kept"] else 0

        logger.info(
            "milvus_retrieval",
            extra=dict(
                event="milvus_retrieval",
                node_key=node_key,
                domain=",".join(sorted(domains_found)) if domains_found else "all",
                top_k=5,
                results_returned=len(results),
                total_chars_injected=total_chars,
                # §17.2203 — what the relevance floor did to this retrieval.
                kb_kept=kb_stats["kept"], kb_weak=kb_stats["weak"],
                kb_dropped_floor=kb_stats["dropped_floor"],
                kb_dropped_unscored=kb_stats["dropped_unscored"],
                reranker_used=metadata.get("reranked", False),
                # §17.769 (Phase 4) — partition-failure visibility on the
                # autonomous grounding path.
                partitions_failed=metadata.get("partitions_failed") or [],
                degraded=bool(metadata.get("degraded")),
            ),
        )
        # §17.769 (Phase 4) — a DEGRADED retrieval (partition(s) failed AND 0
        # results) is not real absence; log it LOUD so a node grounded on nothing
        # because Milvus hiccuped is diagnosable, not silently "no context found".
        if metadata.get("degraded"):
            logger.warning(
                "rag_grounding_degraded node_key=%s: %d partition(s) failed (%s) "
                "with 0 results — grounding may be INCOMPLETE, not a true absence",
                node_key, len(metadata.get("partitions_failed") or []),
                ",".join(metadata.get("partitions_failed") or []),
            )

        # Structured rerank log (if reranking was used)
        if metadata.get("reranked", False):
            top_score = 0.0
            if results:
                scores = [r.get("scores", {}).get("rerank", 0.0) for r in results]
                top_score = max(scores) if scores else 0.0
            logger.info(
                "milvus_rerank",
                extra=dict(
                    event="milvus_rerank",
                    node_key=node_key,
                    candidates_in=metadata.get("fused_count", 0),
                    candidates_out=len(results),
                    top_score=round(top_score, 4),
                ),
            )

        # §17.2161 — an outage is not an absence (render_kb_results returns
        # empty_kb_text for 0 results); §17.2203 — nor is "nothing relevant".
        return formatted
    except Exception as e:
        logger.warning(
            "milvus_search_failed",
            extra=dict(event="milvus_search_failed", node_key=node_key, error=str(e)),
        )
        return f"Knowledge base search failed: {e}"

def _kept_after_check(output: str, res) -> dict:
    """§17.1891 — the source of each test the sandbox saw pass, kept with the failed attempt for the next one."""
    if not getattr(res, "passed", None):
        return {}
    from app.modules.engine_contracts import kept_test_sources
    return kept_test_sources(output, list(res.passed))


_DRAFT_KEEP = 64_000           # §17.1974 chars of a failed draft kept on its log; every CodeGen output measured fits


def failed_draft(output: str) -> str:
    """§17.1974 — a failed attempt's draft as the checks judged it, for its `-> failed` log (execution_logs, never
    swept): the node row's output is the next attempt's once that runs, and the trace that held the draft goes at
    `trace_retention_days` (14). Live (2026-11-19, §17.1951): three investigations found the draft swept. A longer
    draft keeps its head and its tail (the tests sit last), the cut named."""
    out = str(output or "")
    if len(out) <= _DRAFT_KEEP:
        return out
    tail = _DRAFT_KEEP // 4
    head = _DRAFT_KEEP - tail
    return f"{out[:head]}\n… [§17.1974: {len(out) - head - tail} chars cut] …\n{out[-tail:]}"


def draft_of_a_failure(status: str, output: str) -> dict:
    """§17.1974 — `{"draft": …}` for a failed attempt's log, else nothing. A helper, not an inline conditional:
    `execute_next_node` sits at pyright's complexity limit ("Code is too complex to analyze", #1178)."""
    return {"draft": failed_draft(output)} if status == "failed" and output else {}


async def _complete_required_tests(output: str, *, tool: str, node_snapshot: dict, brief: object, exec_prompt: str,
                                   exec_role: str, exec_overrides: dict, gen_budget: int, job_id: str,
                                   node_key: str) -> str:
    """§17.1801 — the required test file drawn when it is missing (`_draw_required_tests`), then §17.1891 — every
    test that passed in an earlier attempt put back as it passed, whatever path the draw took. Live (5b4880c0 T5 a3,
    2026-11-03 21:13 UTC): the splice sat after the draw's early `return output` and never ran."""
    # §17.2013 — a retry that answered only tests is read as tests, with the module of the draft it is fixing
    from app.modules.engine_contracts import answer_with_its_module
    from app.modules.engine_source import step_module
    _prior = str(node_snapshot.get("prior_draft") or "")
    output = answer_with_its_module(output, _prior, step_module({**node_snapshot, "tool": tool, "output_text": _prior})
                                    or step_module({**node_snapshot, "tool": tool}))
    output = await _draw_required_tests(output, tool=tool, node_snapshot=node_snapshot, brief=brief,
                                        exec_prompt=exec_prompt, exec_role=exec_role, exec_overrides=exec_overrides,
                                        gen_budget=gen_budget, job_id=job_id, node_key=node_key)
    return _splice_kept_tests(output, node_snapshot, node_key)


def _kept_note(node_snapshot: dict, path: str) -> str:
    """§17.1899 — what a whole-file redraw need not write: the tests the engine keeps for `path` (§17.1891), put back
    by name after the answer. Empty when nothing is kept there."""
    kept = (node_snapshot.get("prior_passing") or {}).get(path) or {}
    if not kept:
        return ""
    names = sorted(kept)
    shown = ", ".join(f"`{n}`" for n in names[:40]) + (f" … ({len(names)} in all)" if len(names) > 40 else "")
    return (f" -- except these, which the engine keeps as they passed and puts back by name, so leave them out: "
            f"{shown}")


async def _drop_refused_kept_tests(output: str, refs: list[str], test_syntax: list[str], node_snapshot: dict,
                                   job_id: str, node_key: str) -> tuple[str, list[str]]:
    """§17.1922 — a kept test the gates refuse is dropped (from this output and from what is kept for the next
    draw), and the gates read the output again: it passed against the module as it was, which has changed."""
    if not refs or not node_snapshot.get("prior_passing"):
        return output, refs
    from app.modules import engine_contracts as _kd
    from app.modules import engine_source as _es
    output, gone = _kd.drop_refused_kept(output, node_snapshot["prior_passing"], refs)
    if not gone:
        return output, refs
    for g in gone:
        gp, gn = g.split("::", 1)
        node_snapshot["prior_passing"].get(gp, {}).pop(gn, None)
    logger.warning("kept_tests_refused_dropped node=%s %s", node_key, gone)
    async with async_session() as db:
        return output, test_syntax + await _es.engine_findings(db, job_id, node_key, output)


def _splice_kept_tests(output: str, node_snapshot: dict, node_key: str) -> str:
    """§17.1891 — a test that passed in an earlier attempt is put back as it passed, before any gate reads the file:
    the attempt rewrites only what failed (and what is new), and a passing test cannot regress."""
    if not node_snapshot.get("prior_passing"):
        return output
    try:
        from app.modules import engine_contracts as _kc
        from app.modules.engine_source import inherited_kept                     # §17.1992
        from app.modules.engine_source import without_tests_to_fix                # §17.2002
        _keep = without_tests_to_fix(node_snapshot["prior_passing"], set(node_snapshot.get("tests_to_fix") or ()))
        output, _kept = _kc.splice_kept(output, inherited_kept(output, _keep, node_snapshot.get("module_tests")))
        logger.info("kept_passing_tests_spliced node=%s n=%d", node_key, len(_kept))
    except Exception as exc:
        logger.warning("kept_passing_tests_splice_failed node=%s err=%r", node_key, exc)
    return output


async def _draw_required_tests(output: str, *, tool: str, node_snapshot: dict, brief: object, exec_prompt: str,
                               exec_role: str, exec_overrides: dict, gen_budget: int, job_id: str,
                               node_key: str) -> str:
    """§17.1801 — code for the engine that left out its required test file is asked for that file alone, once, with
    the module in hand. §17.1860 — a near miss of the required path is not it: the ask names both, and the misnamed
    block goes once the required one is in hand (live: `tests/test_test_paper_twelve_modules.py`). Returns the output
    with the file appended, or unchanged when nothing was owed or the draw failed."""
    try:
        from app.modules import engine_source as _es_t
        _step = str(node_snapshot.get("prompt_template") or "")
        _need = (_es_t.missing_test_file(output, _step)
                 if _es_t.targets_the_engine(brief if isinstance(brief, dict) else {}) else None)
        if not _need:
            return output
        _mis = _es_t.misnamed_test_file(output, _step)
        _tresp = await asyncio.wait_for(chat_until_nonempty(
            model_router.chat,
            [{"role": "system", "content": _system_for_tool(tool)},
             {"role": "user", "content": exec_prompt},
             {"role": "assistant", "content": output},
             {"role": "user", "content": (
                 (f"Your answer wrote `{_mis}`; this step requires `{_need}` -- that exact path. "
                  if _mis else f"Your answer left out `{_need}`, which this step requires. ")
                 + f"Write only that file now: one ```python block whose first line is `# {_need}` -- pytest "
                 "tests of the module above (its rules, its edge cases, its failure paths), using only names "
                 "the module and this job's modules define.")}],
            {"role": exec_role, "overrides": exec_overrides, "whole": True},   # §17.1986 — a cut test file is no answer
            temperature=0.4, max_tokens=gen_budget, draws=settings.node_generation_max_draws,
            label=f"node-tests {node_key}", think_off_rescue=True),
            timeout=settings.node_timeout_seconds)
        _tests = (_tresp.text or "").strip() if getattr(_tresp, "success", False) else ""
        if _tests and _es_t.missing_test_file(_tests, _need) is None:
            if _mis:
                from app.modules.engine_contracts import drop_file_block
                output = drop_file_block(output, _mis)
                logger.info("engine_test_path_refused job=%s node=%s wrote=%s required=%s", job_id, node_key,
                            _mis, _need)
            output = output.rstrip() + "\n\n" + _tests
            logger.info("engine_tests_completed job=%s node=%s file=%s", job_id, node_key, _need)
        else:
            logger.warning("engine_tests_not_completed job=%s node=%s file=%s", job_id, node_key, _need)
    except Exception as exc:
        logger.warning("engine_tests_completion_failed node=%s err=%r", node_key, exc)
    return output


# ---------------------------------------------------------------------------

def _beats_while_it_works(fn):
    """§17.2135 — the executor's heartbeat: while ``execute_next_node`` works a job, its `running` steps are touched
    every ``node_liveness.NODE_HEARTBEAT_SECONDS``, so the reaper (which reads the last beat, not ``started_at``)
    never hands a step a live executor holds to a second one, however long the node runs. Every path that runs a
    step comes through here: the serial loop, each parallel worker, ``POST /execute``, the assist hand-off."""
    @functools.wraps(fn)
    async def _wrapper(*args, **kwargs):
        job_id = kwargs.get("job_id", args[0] if args else "")
        async with node_liveness.beating(str(job_id)):
            return await fn(*args, **kwargs)
    return _wrapper


async def _give_back_preclaimed(job_id: str, node: dict | None, why: str) -> None:
    """§17.2137 — a worker refused before it ran its step puts that step back: left `running`, nothing would ever
    finish it (the frontier's own release only covers workers it cancels)."""
    if node is not None and node.get("node_key"):
        n = await _release_claims(job_id, [str(node["node_key"])])
        if n:
            logger.warning("preclaimed_step_given_back job=%s node=%s why=%s", job_id, node["node_key"], why)


async def _review_changed_check(job_id: str, node_key: str) -> str:
    """§17.4120 — the reviewer's note of what of the step's text is new since its previous version ('' when none);
    §17.4160 — then what of the results it builds on is new since that version."""
    from app.modules.decision_pause import (changed_inputs_check, changed_inputs_since_version, review_changed_check,
                                            review_changed_lines)
    return (review_changed_check(await review_changed_lines(job_id, node_key))
            + changed_inputs_check(await changed_inputs_since_version(job_id, node_key)))


@_beats_while_it_works
async def execute_next_node(
    job_id: str,
    skip_optimize: bool = False,
    skip_verify: bool = False,
    model_overrides: dict | None = None,
    preclaimed_node: dict | None = None,
    token_q: "asyncio.Queue[str] | None" = None,
) -> dict:
    """Execute the next pending node in the DAG.

    Session-lifetime policy: this function manages its own short-lived
    async sessions around each DB phase. Long LLM work (optimize/execute/
    verify) runs with NO session open — connections are not held across
    10+ minute model calls.

    §17.568 — ``preclaimed_node`` supports parallel-frontier execution: when
    the caller (``_run_parallel_frontier``) has already atomically claimed a
    node via ``_claim_ready_nodes`` (status flipped to 'running'), it passes
    the node row here to execute that specific node, SKIPPING this function's
    own claim + the no-claimable terminal/finalize block. When None (the
    serial path and all existing callers), behavior is byte-identical: it
    claims the next ready node itself. The terminal block stays reachable for
    finalization via a no-preclaim call. The all-done autocomplete at the end
    of the per-node body is idempotent (UPDATE ... WHERE status!='completed'),
    so concurrent workers finishing the last node race safely.

    §17.776 — ``token_q``: when the caller passes an ``asyncio.Queue`` AND
    ``settings.node_token_streaming_enabled`` is on, the LLM generation phase
    streams content deltas (via ``model_router.stream_chat``) and pushes one
    pre-formatted ``node_token`` SSE frame per chunk onto the queue; the caller
    (``execute_all_nodes``) drains it into its output stream. None (every path
    that doesn't opt in) → the existing non-stream generation, byte-identical.
    Best-of-N nodes never stream (they generate N candidates and pick one).
    """
    # ---- Phase 1 (fast session): validate + claim next node ----
    async with async_session() as db:
        job = await _get_job(db, job_id)
        if not job:
            return {"status": "error", "message": f"Job {job_id} not found"}
        if job["status"] not in ("running", "executing", "planning"):
            # §17.1230 — an assist branch whose session is over, with work left,
            # belonged to nobody. Live: the job sat in `assisted_executing` while
            # its only assist session was `completed`, so /assist would not drive
            # it (the session is finished) and /execute refused it (the status is
            # not executable) — 20 pending steps reachable from no surface, and
            # the status had to be corrected by hand in SQL. `handed_off` and
            # `completed` are terminal for the SESSION, not for the WORK
            # (§17.1208). Hand it back to the executor rather than refuse.
            if str(job["status"]).startswith("assisted_") and not await _assist_session_live(db, job_id):
                if await transition(db, job_id, to="executing",
                                    expected_from=("assisted_executing", "assisted_running",
                                                   "assisted_paused"),
                                    reason="assist session over, work remains"):
                    await db.commit()
                    logger.warning("assist_branch_returned_to_executor job=%s was=%s",
                                   job_id, job["status"])
                    job = await _get_job(db, job_id) or job
            if job["status"] not in ("running", "executing", "planning"):
                await _give_back_preclaimed(job_id, preclaimed_node, f"job {job['status']}")    # §17.2137
                return {"status": "error", "message": f"Job status is '{job['status']}' — not executable"}

        # §17.777 — hard per-job budget gate. Before claiming/building/running
        # the next node, check the running spend (tokens + USD, tallied by
        # Sprint J.3 into llm_call_logs) against the job's cap. Over budget →
        # the job is flipped to 'failed' (error_summary 'cost_budget_exhausted')
        # and we return a terminal dict the driver turns into a budget_exhausted
        # SSE frame. No-op unless settings.cost_budget_enforcement_enabled and a
        # cap is set; fail-open on any telemetry read error. Runs for both the
        # serial and parallel (preclaimed) paths since both reach Phase 1.
        _budget_stop = await enforce_job_budget(db, job_id)
        if _budget_stop is not None:
            await _give_back_preclaimed(job_id, preclaimed_node, "budget")                     # §17.2137
            return _budget_stop

        # §17.1223 — the SINGLE-step path must ask the operator too.
        #
        # Both streaming loops peek before a claim and park the job when the
        # next step is the operator's to decide (§17.1184) or changes a machine
        # (§17.1186). `execute_next_node` called on its own — `POST /execute`,
        # the Run-this-step button, the MCP `execute_next` tool — did not. It
        # claimed the hands-on step, `_hand_back_for_approval` put it straight
        # back to `pending`, and the caller got `{"status": "needs_approval"}`
        # with NOTHING written to `jobs.metadata`: a status word naming an
        # approval that was never requested, on a job whose steps are nearly
        # all hands-on. Live, on the operator's home-lab job: `POST /execute`
        # answered `needs_approval` for ADD50 while the job carried no
        # `awaiting_decision` at all and the node stayed pending — the step
        # they had just said yes to could not be run by any surface.
        #
        # Ordered after the status and budget gates on purpose: parking is a
        # job-status write, and a job that is not executable must not be moved
        # into `awaiting_decision`. Skipped when the caller pre-claimed, since
        # the parallel frontier has already run this check itself.
        if preclaimed_node is None:
            try:
                _peek = await _peek_next_node(job_id)
                _ask_first = _peek is not None and (
                    str(_peek.get("node_type") or "") == "decision"
                    or (settings.execution_supervised_runs_enabled and await _hands_on_peek(_peek, job_id))
                )
            except Exception as exc:
                # Logged as an error, not a debug line: a silent miss here is
                # the model deciding for the operator (same reasoning as
                # `_pause_for_decision`'s own look-up guard).
                logger.error("single_step_pause_peek_failed job=%s err=%s", job_id, exc)
                _ask_first = False
            if _ask_first:
                # §17.2580 — the pause drafts and rehearses for minutes in its own sessions; end this session's open
                # transaction (the job read and the budget gate) first, or its connection sits idle-in-transaction
                await db.commit()
                _asked = await _pause_for_decision(job_id)
                if _asked is not None:
                    return dict(_asked)

        # §17.568 — parallel path passes an already-claimed node; serial path
        # (preclaimed_node None) claims here, byte-identical to before.
        node = (
            preclaimed_node if preclaimed_node is not None
            else await _get_next_node(db, job_id)
        )
        # §17.1119 (ledger S-7) — heartbeat: a claim proves the run is alive. The serial claim's heartbeat
        # commits inside `_get_next_node` (§17.2555); the parallel frontier's inside `_claim_frontier`.
        if node is None:
            if await _all_nodes_done(db, job_id):
                await _complete_finished_job(db, job_id, reason="no_step_left")
                return {"status": "complete", "message": "All nodes done. Job complete."}

            # Partial compile for blocked jobs (#22, cached)
            # §17.2069b — the cache holds only while the finished work it was compiled from is unchanged: the partial
            # records a fingerprint of the finished steps (`_finished_work_fingerprint`) and a block whose finished
            # steps differ -- a step finished, was skipped or re-run since -- recompiles instead of serving the older
            # text. A cached text with no fingerprint (written before §17.2069b, or the hands-on gate's plan) is
            # recompiled too, and left as it is only when nothing compiles.
            partial_result = None
            try:
                cached_row = (await db.execute(
                    text(f"SELECT compiled_output, metadata->>'{PARTIAL_COMPILE_OF_KEY}' AS fp "  # noqa: S608 — PARTIAL_COMPILE_OF_KEY constant
                         "FROM jobs WHERE id = :jid"),
                    {"jid": job_id},
                )).mappings().first() or {}
                cached_output = cached_row.get("compiled_output")
                cached_fp = cached_row.get("fp")
                current_fp = await _finished_work_fingerprint(db, job_id)
                if cached_output and cached_fp == current_fp:
                    partial_result = cached_output
                    await _flip_job_blocked(db, job_id)  # §17.854 (A5)
                    await db.commit()
                    logger.info("partial_compiled_cache_hit: job=%s chars=%s", job_id, len(partial_result))
                else:
                    # X.2: tuple return; persist synthesized flag too.
                    partial_result, partial_synthesized = await _compile_output(job_id, db)
                    if partial_result:
                        kind = await compute_deliverable_kind(job_id, db)  # §17.519
                        # §17.854 (A5) — write the partial deliverable WITHOUT
                        # touching status, then flip to 'blocked' through the
                        # guarded helper (skips a terminal/still-running job).
                        await db.execute(
                            text(
                                "UPDATE jobs SET compiled_output = :co, "  # noqa: S608 — PARTIAL_COMPILE_OF_KEY constant
                                "compiled_output_synthesized = :syn, "
                                "deliverable_kind = :dk, "
                                "metadata = COALESCE(metadata, '{}'::jsonb) || "
                                f"jsonb_build_object('{PARTIAL_COMPILE_OF_KEY}', CAST(:fp AS text)) "
                                "WHERE id = :jid"
                            ),
                            {"co": partial_result, "syn": partial_synthesized,
                             "dk": kind, "fp": current_fp, "jid": job_id},
                        )
                        await _flip_job_blocked(db, job_id)
                        # §17.598 — commit the partial deliverable first, then
                        # persist artifacts in their own session (see the
                        # 'complete' path above for the isolation rationale).
                        await db.commit()
                        try:
                            async with async_session() as _adb:
                                await persist_job_artifacts(job_id, _adb, deliverable_kind=kind)
                                await _adb.commit()
                        except Exception:
                            logger.exception("persist_job_artifacts failed (blocked) job=%s", job_id)
                    else:
                        if cached_fp is not None:
                            # §17.2069b — the cached partial no longer describes the finished work, and that work
                            # compiles to nothing now: no partial, rather than the stale one.
                            # §17.2071 — its artifact rows go with it.
                            await retract_deliverable(db, job_id)
                        await _flip_job_blocked(db, job_id)  # §17.854 (A5)
                    await db.commit()
                    logger.info("partial_compiled: job=%s chars=%s%s", job_id,
                                len(partial_result) if partial_result else 0,
                                " (the cached partial was stale)" if cached_output else "")
            except Exception as exc:
                await db.rollback()  # §17.1132 — a failed commit leaves the session unusable until rolled back
                logger.warning("partial_compile_failed: job=%s error=%s", job_id, str(exc))

            # §17.295 — distinguish "blocked by failed upstream" (operator
            # needs `/exec retry`) from "blocked by pending/running upstream"
            # (operator just waits). Pre-§17.295 the response merged both
            # under a single ambiguous label, AND the query only included
            # pending-blocked-by-failed nodes — pending-blocked-by-pending
            # nodes were silently dropped, hiding the actual wait state
            # from operators.
            blocked_nodes = []
            actionable_count = 0
            waiting_count = 0
            try:
                _all = await db.execute(
                    text("SELECT node_key, title, status, depends_on FROM dag_nodes WHERE job_id = :jid"),
                    {"jid": job_id},
                )
                _rows = _all.fetchall()
                status_by_key = {r.node_key: r.status for r in _rows}
                # Statuses that mean "dep is unfinished — caller is blocked".
                # `done` / `skipped` are success-terminal; anything else here
                # is a live blocker. The cause precedence below classifies
                # the dominant kind.
                _non_terminal = {"failed", "blocked", "pending", "running"}
                for r in _rows:
                    if r.status != "pending":
                        continue
                    deps = r.depends_on if isinstance(r.depends_on, list) else []
                    blocked_by_objs = [
                        {"node_key": k, "status": status_by_key.get(k, "unknown")}
                        for k in deps
                        if status_by_key.get(k, "done") in _non_terminal
                    ]
                    if not blocked_by_objs:
                        continue
                    # Cause precedence: any failed/blocked dep → "failed"
                    # (operator action: retry / skip). Otherwise deps are
                    # pending or running → "waiting" (operator: wait).
                    dep_statuses = {b["status"] for b in blocked_by_objs}
                    if dep_statuses & {"failed", "blocked"}:
                        cause = "failed"
                        actionable_count += 1
                    else:
                        cause = "waiting"
                        waiting_count += 1
                    blocked_nodes.append({
                        "node_key": r.node_key,
                        "title": r.title,
                        "blocked_by": blocked_by_objs,
                        "cause": cause,
                    })
            except Exception as exc:
                logger.warning("blocked_node_query_failed: job=%s error=%s", job_id, str(exc))

            # §17.295 — cause-aware top-level message so operators see the
            # split without needing to walk the per-node list.
            if actionable_count and waiting_count:
                message = (
                    f"No executable nodes — {actionable_count} need action "
                    f"(failed upstream), {waiting_count} waiting on upstream."
                )
            elif actionable_count:
                message = (
                    f"No executable nodes — {actionable_count} blocked by "
                    f"failed upstream. Use `/exec retry <job_id> <node_key>`."
                )
            elif waiting_count:
                message = (
                    f"No executable nodes — {waiting_count} waiting on "
                    f"upstream to finish."
                )
            else:
                # No pending nodes had unfinished deps but _get_next_node
                # still returned None. Rare (e.g. all nodes already
                # terminal but autocomplete didn't fire yet). Keep the
                # pre-§17.295 generic message for this edge case.
                message = "No executable nodes — dependencies not satisfied"

            return {
                "status": "blocked",
                "message": message,
                "blocked_nodes": blocked_nodes,
                "actionable_count": actionable_count,
                "waiting_count": waiting_count,
            }

        # Node claimed. Snapshot fields we need after session closes.
        node_id = node["id"]
        title = node["title"]
        node_key = node["node_key"]
        # §17.376 — node_type captured so the post-verify citation guard
        # can detect type=validation LLM nodes without a re-fetch.
        node_type_value = node.get("node_type")
        _raw_model = node.get("assigned_model", "")
        _assigned = _raw_model if _raw_model and str(_raw_model).lower() not in ("none", "null") else ""
        # Tool comparisons are case-insensitive — VALID_TOOLS pins the
        # canonical capitalization, but defensive matching here keeps the
        # node's downstream behavior consistent if a DAG generator emits a
        # lowercase variant or a hand-edited row carries one.
        tool = (node.get("tool") or "LLM").strip()
        tool_lower = tool.lower()

        # §17.89 Pattern 3 — fold the per-node `_assigned` model AND the
        # codegen-override into the per-call overrides dict so the dispatch
        # below can route via role= (and pick up the configured provider)
        # while still honoring the user's per-node model choice.
        # CodeGen override — only when assigned_model is blank.
        exec_overrides = dict(model_overrides or {})
        if tool_lower == "codegen" and not _assigned:
            exec_role = "model_coder"
        else:
            exec_role = "model_general"
            if _assigned:
                exec_overrides["model_general"] = _assigned
        exec_model = get_model(exec_role, exec_overrides)
        verifier_model = get_model("model_verifier", model_overrides)

        # §17.1461 — the operator's part is never the worker's. Live (ADD153, 2026-10-11 01:25): a parallel
        # worker claimed the human-tagged "join your devices to the tailnet" step while the pause was drafting
        # another, and the H3 short-circuit below recorded it done — "Skipped: human review not required in
        # auto mode" — 20 s after §17.1458 shipped. Handed back pending, the loop holds it and the drained loop's
        # pause asks the operator (kind `yours`).
        _op_held = await _hand_back_for_operator(db, job_id, node, tool)
        if _op_held is not None:
            return _op_held

        # ── Shell: §17.359 seam ──
        # When ``shell_tool_enabled`` is True we expect a real shell backend
        # bolted on here (subprocess dispatch, sandboxed exec, etc.). Until
        # that lands, the flag-on path must fail loudly rather than silently
        # downgrade to the runbook prompt — otherwise an operator flips the
        # flag, sees text output, and assumes the host was modified. The
        # flag-off path falls through to the normal LLM dispatch below, where
        # ``_system_for_tool("Shell")`` returns ``EXECUTION_SYSTEM_RUNBOOK``.
        # §17.1183 — an LLM-tagged step that DOES host work (a write, a
        # completion observed by a command) is a runbook step: it takes the
        # runbook prompt and is reported `runbook_only`, exactly as a Shell
        # step is, instead of being "completed" as prose.
        if tool_lower == "llm":
            from app.modules.step_classify import step_is_hands_on  # deploy_target_guest is module-level (§17.1545)
            # §17.1545 — in a deploy job (brief names a machine deploy target) a verify step checks the
            # DEPLOYED state on that machine, so it is hands-on → Shell (the runbook executor runs the
            # check) rather than an LLM task that writes the pct-exec commands as prose and is failed
            # "INSTRUCTIONS, not work". Same brief signal as the §17.1541 CodeGen reroute below.
            _rb_llm = (await db.execute(
                text("SELECT refined_brief FROM jobs WHERE id = :jid"), {"jid": job_id})).scalar()
            _on, _why = step_is_hands_on(dict(node) if hasattr(node, "keys") else {},
                                         deploy_job=bool(deploy_target_guest(str(_rb_llm or ""))))
            if _on:
                logger.info("hands_on_step_as_runbook job=%s node=%s reason=%s", job_id, node_key, _why)
                tool, tool_lower = "Shell", "shell"
        # §17.1541 — a CodeGen node in a DEPLOY job builds software that must be WRITTEN to a machine,
        # so it is routed to the develop/deploy path, not run in the sandbox code executor (which
        # verifies code but never writes it to the host). This is the chokepoint BOTH the serial and
        # the parallel-frontier paths reach for a claimed node — the peek-and-pause (§17.1539) only
        # covers the serial path, so without this a parallel worker ran the build in the sandbox and
        # the container was never touched (live: ae721781, CT 111 untouched every run). Rerouting to
        # Shell hands it back for approval below, after which pending_hands_on (brief-aware) develops
        # it and `develop.host_for` (§17.1537) delivers the files to the deploy target.
        if tool_lower == "codegen":
            from app.modules.step_classify import step_is_hands_on  # deploy_target_guest is module-level (§17.1545)
            _rb = (await db.execute(
                text("SELECT refined_brief FROM jobs WHERE id = :jid"), {"jid": job_id})).scalar()
            if deploy_target_guest(str(_rb or "")):
                _on, _why = step_is_hands_on(dict(node) if hasattr(node, "keys") else {}, develops_codegen=True)
                if _on:
                    logger.info("codegen_step_develops job=%s node=%s", job_id, node_key)
                    tool, tool_lower = "Shell", "shell"
        # §17.1186 — a hands-on step reached with a runner whose write channel
        # is open is NOT written up as a runbook: it is handed back (pending)
        # for the operator's approval, which the loop collects once drained.
        if tool_lower == "shell" and not settings.shell_tool_enabled and settings.execution_supervised_runs_enabled:
            _held = await _sandbox_or_hand_back(db, job_id, node, tool)        # §17.4130
            if _held is not None:
                return _held
        # §17.1558 — the same hand-back for an MCP machine node the frontier must HOLD (a runner write,
        # §17.1551; a runner read that splices an upstream output, §17.1555). The serial loop's peek
        # (`_hands_on_peek` → is_hands_on_node) never sees a node the PARALLEL frontier pre-claimed, and
        # this is the one chokepoint both paths reach for a claimed node (§17.1541) — without it the
        # worker fell straight through to the MCP dispatch below, where §17.1551's defense FAILED the
        # node instead of parking it. Live (263e920a, 2026-10-14): one refill claimed R1 (Shell → handed
        # back → parked) and T4 (MCP run_supervised → dispatched → failed at retry 3/3) together.
        if tool_lower == "mcp" and settings.execution_supervised_runs_enabled:
            from app.modules import supervised_runs as _sr_mcp
            if _sr_mcp.mcp_needs_the_pause(dict(node) if hasattr(node, "keys") else {}):
                _held = await _hand_back_for_approval(db, job_id, node, tool)
                if _held is not None:
                    return _held
        if tool_lower == "shell" and settings.shell_tool_enabled:
            raise NotImplementedError(
                "Shell tool execution requested but no backend wired. "
                "Either disable settings.shell_tool_enabled, or implement "
                "a shell executor here (subprocess/sandboxed) and route "
                "Shell-tagged nodes to it. See §17.359."
            )

        # ── Human: single atomic UPDATE short-circuit (H3) ──
        if tool.lower() in ("human", "human_review"):
            skip_msg = "Skipped: human review not required in auto mode"
            await _set_node_status(db, node_id, "done", output=skip_msg, expected_status="running")
            await db.commit()
            await _log_execution(db, job_id, str(node_id), "info", f"Tool dispatch: {tool} skipped")
            logger.info("tool_dispatch: %s skip node=%s", tool, node_key)
            return {
                "status": "done",
                "node_key": node_key,
                "title": title,
                "output": skip_msg,
                "passed": True,
                # §17.606 — the pipeline_complete summary counts passes via
                # r.get("verified") (not "passed"), so without this a
                # successfully-skipped human/human_review node was miscounted as
                # failed and the run reported 'partial'.
                "verified": True,
                "reason": "Tool dispatch: node skipped",
                "confidence": 1.0,
                "model_used": "none (skipped)",
                "tool": tool,
            }

        logger.info("node_execution_started: node='%s' job=%s model=%s", title, job_id, exec_model)

        brief = job.get("refined_brief") or {}
        # §17.1813 — a job refined before the brief carried `targets_engine`: the operator's own words decide
        if isinstance(brief, dict):
            from app.modules import engine_source as _es_t0
            brief = _es_t0.brief_for_the_engine(brief, job.get("input_text"))
        depends_on = node.get("depends_on") or []
        # §17.1653 — a REPORT step reads every settled step (inserted fixes included), each labelled with its title
        _reports = bool(formats_what_came_before(dict(node) if hasattr(node, "keys") else {}))
        _context_keys = list(depends_on)
        if _reports:
            _context_keys = list(dict.fromkeys(list(depends_on) + await _settled_keys(db, job_id, node_key)))
        # §17.3620 — a step standing on an approval reads the work that was approved, at the report budget
        from app.modules.decision_pause import context_through_decisions as _through
        _context_keys, _up_budget = await _through(db, job_id, _context_keys, report=_reports, step=node_key)  # §17.3880
        _upstream_labels = await _fetch_upstream_labels(db, job_id, _context_keys) if _context_keys else {}
        # Sprint X.4 — upstream-fetch try/except wrap. Same rationale as W.4:
        # without this, a DB-layer failure inside _fetch_upstream_outputs
        # (connection drop, asyncpg interface error, etc.) bubbles up to
        # execute_all_nodes' generic exception handler, which forces the
        # node 'failed' but leaves last_verification_reason NULL — defeating
        # W.1's retry-feedback loop on the next /exec/retry. A fresh session
        # is used for the error-persist path because the outer Phase 1
        # session may be poisoned by the failure.
        try:
            upstream_outputs = (
                await _fetch_upstream_outputs(db, job_id, _context_keys)
                if _context_keys else {}
            )
            # §17.1566 — when each finished, so the block can say which result is current
            _upstream_finished = (await _fetch_upstream_finished(db, job_id, _context_keys) if _context_keys else {})
            # §17.1039 — values the upstream reports left unsupported; they are
            # not credited by the upstream text they sit in (§17.1028).
            _upstream_flagged = await fetch_upstream_flagged(db, job_id, depends_on)
        except Exception as fetch_exc:
            err_msg = f"upstream fetch error: {fetch_exc}"
            logger.exception(
                "node_upstream_fetch_failed: node='%s' job=%s error=%s",
                title, job_id, fetch_exc,
            )
            async with async_session() as _err_db:
                await _set_node_status(
                    _err_db, node_id, "failed",
                    verification_reason=err_msg, expected_status="running",
                )
                await _log_execution(_err_db, job_id, node_id, "error", err_msg)
            return {
                "status": "failed",
                "node_key": node_key,
                "title": title,
                "error": err_msg,
                "verification_reason": err_msg,
                "reason": "upstream_fetch_error",
                "message": (
                    "Upstream output fetch failed. Check parent node states; "
                    "retry once the DAG is healthy."
                ),
            }

        # ── MCP: §17.772 external-tool seam ──
        # A tool='MCP' node makes a deterministic call to a registered external
        # MCP server — no LLM generation, no verifier — so it short-circuits
        # here like the human-review skip, but AFTER the upstream fetch so its
        # args can template from upstream outputs. When the consumer is disabled
        # we emit a labeled skip rather than fabricate a result (the hands-on
        # gate parks MCP-heavy DAGs; a lone MCP node in an otherwise-autonomous
        # DAG lands here).
        if tool_lower == "mcp":
            if not settings.mcp_tool_enabled:
                skip_msg = "Skipped: MCP tool execution disabled (mcp_tool_enabled=false)"
                await _set_node_status(db, node_id, "done", output=skip_msg, expected_status="running")
                await db.commit()
                await _log_execution(db, job_id, str(node_id), "info", "MCP node skipped (disabled)")
                return {
                    "status": "done", "node_key": node_key, "title": title,
                    "output": skip_msg, "passed": True, "verified": True,
                    "reason": "MCP disabled — skipped", "confidence": 1.0,
                    "model_used": "none (mcp disabled)", "tool": tool,
                }
            from app.modules.mcp_node import execute_mcp_node
            mcp_result = await execute_mcp_node(
                db, node=node, upstream_outputs=upstream_outputs, brief=brief, job_id=job_id,
            )
            _lvl = "info" if mcp_result.get("status") == "done" else "error"
            await _log_execution(
                db, job_id, str(node_id), _lvl,
                f"MCP dispatch: {mcp_result.get('reason', '')}",
            )
            logger.info("tool_dispatch: MCP node=%s status=%s", node_key, mcp_result.get("status"))
            return mcp_result

        node_snapshot = {
            "node_key": node_key,
            "title": title,
            "prompt_template": node.get("prompt_template"),
            # §17.1237 — the step's DESCRIPTION. It was missing here, so nothing
            # downstream could see it: not the prompt, not §17.1221's
            # ask-first matching, not §17.1236's gate. See build_base_prompt.
            "description": node.get("description"),
            "node_type": node.get("node_type"),
            "domain": node.get("domain"),
            # Sprint W.1 — _build_prompt prepends a Reviewer feedback block
            # when retry_count > 0 AND a prior rejection reason is on the row.
            "retry_count": node.get("retry_count") or 0,
            "last_verification_reason": node.get("last_verification_reason"),
            "operator_files": _operator_files.files_of(node.get("tool_config")),   # §17.3960 — the operator's run
            "plan": _plan_fields(node, tool),                                     # §17.4020 — for the prompt only
        }
        # §17.1779 — and every earlier refusal of this step, not only the last: live (job f00ea97f T7/T8, six attempts
        # each) one attempt fixed the sample contact and re-invented `write_ingested_item`, the next fixed that and
        # brought the sample back. A retry that sees one reason trades one defect for another. §17.1997 — a new
        # round's first attempt too.
        await _mark_inputs(job_id, str(node_id), node_key, node_snapshot, upstream_outputs)     # §17.3630
        await _carry_refusals(db, job_id, str(node_id), node_snapshot)
        # §17.1868 — on every attempt, not only a retry: the history outlives a plain reset (§17.1864), so the first
        # attempt after one is held to the names its earlier attempts wrote -- it is shown them too. Live (5b4880c0 T5,
        # 2026-10-30): attempt 1 was refused for "dropped 30 of the 30 tests your earlier attempts wrote", a list its
        # prompt never carried.
        try:                                                    # §17.1864
            node_snapshot["prior_tests"] = await prior_tests(db, job_id, str(node_id))
            node_snapshot["prior_passing"] = await prior_passing_tests(db, job_id, str(node_id))   # §17.1891
        except Exception as exc:
            logger.warning("prior_tests_read_failed job=%s node=%s err=%r", job_id, node_key, exc)
        await _inherit_module_tests(db, job_id, node_snapshot, node, tool)          # §17.1992
        await _carry_prior_draft(db, job_id, str(node_id), node_snapshot, tool)     # §17.1994
    # ---- Session closed. LLM phase begins. ----

    # Sprint J.3.a — set cost-tracking ContextVars so every model_router
    # call inside this task records its log row tagged with this job +
    # node. The values persist for the rest of this asyncio task; since
    # execute_next_node runs as its own create_task() under
    # execute_all_nodes (and ContextVars are per-task), no manual reset
    # is needed — the task ends when the function returns.
    current_job_id.set(job_id)
    current_node_id.set(str(node_id))

    # Sprint W.4 — prompt-build try/except wrap. The whole assembly path
    # (build → RAG/SearXNG/Milvus injection → upstream stitching → optimize)
    # is wrapped so a failure here marks the node 'failed' with
    # last_verification_reason populated, consistent with the timeout +
    # exec-error paths below. Without this wrap, an exception here bubbles
    # up to execute_all_nodes' generic handler, which forces the node to
    # 'failed' but leaves last_verification_reason NULL — defeating W.1's
    # retry-feedback loop on the subsequent /exec/retry.
    try:
        # Build raw prompt.
        # §17.1250 — the operator's standing constraints reach auto mode too.
        try:
            from app.modules.runbook_inputs import job_environment
            async with async_session() as _edb:
                _node_env = await job_environment(_edb, job_id)
        except Exception as exc:
            logger.warning("job_environment_unreadable job=%s err=%r", job_id, exc)
            _node_env = {}
        raw_prompt = _build_prompt(node_snapshot, brief, _node_env)
        # §17.1042 — the optimizer may rewrite the TASK only. Grounding blocks
        # and the upstream block are attached VERBATIM after it: live (parallel
        # run 2e74196b) the "minimum tokens" rewrite of the whole assembled
        # prompt dropped the mandatory upstream outputs and the dated sources —
        # a 7 KB prompt became 1 KB, the report node wrote "upstream outputs
        # were not present", and the validator node graded a report it never
        # saw. Serial runs with skip_optimize had the block; every Run-tab run
        # (parallel frontier, optimizer on by default) did not.
        _task_prompt = raw_prompt
        _grounding_blocks: list[str] = []
        # §17.1481 — a step that documents or validates the build is given the build, read off the machines;
        # attached verbatim after the optimizer like every grounding block, and counted as a source below.
        from app.modules import inventory_report as _ir
        async with async_session() as _idb:
            _inventory_text = await _ir.block_for(node_snapshot, _idb)
        if _inventory_text:
            _grounding_blocks.append(_inventory_text.strip())

        # Grounding is gathered here and attached after the optimizer.
        project_goal = " ".join(brief.get("goals", [])) if brief else ""
        rag_query = f"{project_goal}: {title}" if project_goal else title
        job_domain = brief.get("domain") if brief else None
        # §17.517 — general grounding fans out across all domains by default so
        # research ingested under a different (heuristic) partition than the
        # job's domain is still found. The cosine floor + reranker filter noise.
        grounding_domain = None if settings.execution_grounding_cross_domain else job_domain

        # §17.1039 — the task as an information need; the sources this node
        # is given are collected so its output can be verified against them.
        _node_need = node_need(node_snapshot, brief)
        _node_sources: list[dict] = []
        if tool_lower == "milvus":
            rag_block = await _milvus_search(title, node_key=node_key, domain=node_snapshot.get("domain"))
            if rag_block:
                _grounding_blocks.append("\n\n## Knowledge Base Results\n" + _fenced_kb_block(rag_block))
                logger.info("milvus_context_injected: chars=%d node='%s'", len(rag_block), title)
                _node_sources.append({"kind": "milvus", "query": title, "text": rag_block})
        elif tool_lower == "searxng":
            # §17.1039 — page content for the need-derived query, ranked and
            # dated (was: snippets for the bare title).
            _tc = node.get("tool_config")
            _tc = json.loads(_tc) if isinstance(_tc, str) else (_tc or {})
            _node_sources = await web_sources(
                _node_need, node_key=node_key, domain=node_snapshot.get("domain"),
                urls=[u for u in (_tc.get("urls") or []) if isinstance(u, str)] if isinstance(_tc, dict) else None)
            search_results = render_node_sources(_node_sources) or "No search results found."
            _grounding_blocks.append(f"\n\n## Web Search Results\n{search_results}")
            logger.info("searxng_context_injected: chars=%d sources=%d node='%s'",
                        len(search_results), len(_node_sources), title)
        else:
            rag_context = await _fetch_rag_context(rag_query, top_k=settings.verifier_top_k, domain=grounding_domain)
            if rag_context:
                # §17.2203 — a passage the reranker marked weak is not authoritative.
                _grounding_blocks.append("\n\nGROUND TRUTH (use this as authoritative reference; "
                                         "a passage marked weak match may not apply to this task):\n"
                                         + fence(rag_context, "knowledge base"))   # §17.2163
                logger.info("rag_context_injected: chars=%d node='%s'", len(rag_context), title)
                _node_sources.append({"kind": "milvus", "query": rag_query, "text": rag_context})

        # §17.1224 — the values the operator already gave. Attached as a
        # grounding block, not into the task text, so the optimizer cannot
        # rewrite it away (§17.1042). Shared with the runbook drafter, which is
        # the sibling that had it first and alone.
        try:
            from app.modules.supervised_runs import stored_values_block
            _stored = await stored_values_block(
                for_commands=(tool or "").lower() in ("shell", "mcp"))
            if _stored:
                _grounding_blocks.append(_stored)
        except Exception as exc:
            logger.warning("stored_values_block_failed job=%s node=%s err=%r",
                           job_id, node_key, exc)
        # §17.1749 — a step writing code for the engine itself is shown the engine (conventions, the modules every
        # change uses with their real signatures, the package layout); live, job 2772acae's steps guessed
        # `app.clients.searxng` and `engine.secrets_store`. Attached after the optimizer like every grounding block.
        if tool_lower == "codegen":
            try:
                from app.modules import engine_source as _es
                if _es.targets_the_engine(brief):
                    async with async_session() as _esdb:
                        _own_mods, _ = await _es.job_code(_esdb, job_id, except_node=node_key)
                        # §17.1786 — and the job's tables, as its finished migration makes them
                        _done = [r for r in await _es.code_rows(_esdb, job_id)      # §17.1811
                                 if r.get("status") == "done" and r.get("node_key") != node_key]
                        from app.modules import engine_schema as _esch
                        _live = await _esch.live_tables(_esdb)                       # §17.1990
                    from app.modules.engine_contracts import step_targets as _step_targets
                    _grounding_blocks.append(_es.block_for(
                        node_snapshot, _own_mods,
                        tables=_esch.tables_in_code([str(r.get("output_text") or "") for r in _done]),
                        written=set(_es.sibling_definitions(_done)),          # §17.1787
                        modules=_es.sibling_definitions(_done),               # §17.1796
                        first=_step_targets(                                  # §17.1851
                            " ".join(str(node_snapshot.get(k) or "") for k in ("title", "prompt_template")),
                            {_es.step_module(node_snapshot)} - {""},
                            {m: c for m, (_p, c, _k) in _es.current_sources(_done).items()},
                            set(node_snapshot.get("prior_imports") or []),
                            tested=_es.tested_modules(_done)),                  # §17.1862
                        fks=_esch.foreign_keys_in_code([str(r.get("output_text") or "") for r in _done]),  # §17.1789
                        rules=_esch.column_rules_in_code([str(r.get("output_text") or "") for r in _done]),  # §17.1794
                        live=_live, brief=json.dumps(brief, default=str) if isinstance(brief, dict) else str(brief or "")))
            except Exception as exc:
                logger.warning("engine_source_block_failed job=%s node=%s err=%r", job_id, node_key, exc)
        # §17.1812 — a step of a follow-up job, reading or fixing, is shown the code its earlier job finished
        if tool_lower in ("llm", "codegen"):
            try:
                from app.modules import engine_source as _es
                async with async_session() as _cbdb:
                    _code = await _es.code_rows(_cbdb, job_id)
                _carried = [r for r in _code if _es.is_carried(r)]
                if _carried:
                    _grounding_blocks.append(_es.carried_block(
                        _carried, node_snapshot,
                        budget=40000 if tool_lower == "codegen" else settings.max_report_upstream_chars,
                        rewritten=_es.rewritten_here(_code),                               # §17.1830
                        current=_es.current_sources(_code)))                               # §17.1832
                # §17.1839 — and, for a code step, the names through which the job's modules leave the engine
                if tool_lower == "codegen":
                    from app.modules.engine_contracts import outside_block
                    _ob = outside_block({m: c for m, (_p, c, _k) in _es.current_sources(
                        [r for r in _code if r.get("node_key") != node_key]).items()})
                    if _ob:
                        _grounding_blocks.append(_ob)
                    # §17.1849 — and a passing test that runs the modules it must run through for real
                    from app.modules.engine_contracts import real_data_examples
                    from app.sandbox.engine_tests import files_of as _files_of
                    _rx_rows = [r for r in _code if r.get("node_key") != node_key and r.get("status") == "done"]
                    _rx_tests: dict[str, str] = {}
                    for _r in _rx_rows:
                        _rx_tests.update({p: c for p, c in _files_of(_r).items() if p.startswith("tests/")})
                    _rx = real_data_examples(
                        " ".join(str(node_snapshot.get(k) or "") for k in ("title", "prompt_template")),
                        _es._written_modules(str(node.get("output_text") or "")) | ({_es.step_module(node_snapshot)} - {""}),
                        {m: c for m, (_p, c, _k) in _es.current_sources(_rx_rows).items()}, _rx_tests)
                    if _rx:
                        _grounding_blocks.append(_rx)
                    # §17.1851 — and what the finished functions it runs through say they do
                    from app.modules.engine_contracts import contracts_block
                    _cb = contracts_block(
                        " ".join(str(node_snapshot.get(k) or "") for k in ("title", "prompt_template")),
                        _es._written_modules(str(node.get("output_text") or "")) | ({_es.step_module(node_snapshot)} - {""}),
                        {m: c for m, (_p, c, _k) in _es.current_sources(_rx_rows).items()},
                        set(node_snapshot.get("prior_imports") or []))
                    if _cb:
                        _grounding_blocks.append(_cb)
                # §17.1832 — a step that edits a module in place sees that module as it is now; §17.1983 -- an
                # operator's "Fix <module>" as well as the engine's own fix steps (`tool_config.fixes_module`)
                _sibling_rows = [r for r in _code if r.get("node_key") != node_key]
                _fm = _es.fixed_module({**node_snapshot, "tool_config": node.get("tool_config")},
                                       {_es.step_module(r) for r in _sibling_rows} - {""})
                if _fm:
                    _eb = (_es.edited_module_block(_sibling_rows, _fm)
                           + _es.rendered_templates_block(_sibling_rows, _fm))               # §17.2006 its pages
                    if _eb:
                        _grounding_blocks.append(_eb)
                    _grounding_blocks += _blocks_that_say(_es.module_tests_block(node_snapshot.get("module_tests")))  # §17.1992
            except Exception as exc:
                logger.warning("carried_code_block_failed job=%s node=%s err=%r", job_id, node_key, exc)
        # §17.2005 — a check after the delivery reads the lab's pages as the running engine serves them
        try:
            # §17.2579 — its own short session: the Phase-1 `db` closed at the marker above, and a query on it began a
            # new transaction nothing closed -- a pooled connection idle-in-transaction through the whole generation
            async with async_session() as _lp_db:
                _lp = await _check_step_blocks(_lp_db, job_id,
                                               {**node, "node_key": node_key, "title": title, "tool": tool})
            if _lp:
                _grounding_blocks.append(_lp)
        except Exception as exc:
            logger.warning("lab_pages_block_failed job=%s node=%s err=%r", job_id, node_key, exc)
        # §17.3600 — work sent back from an approval revises the draft the operator reviewed, not a blank page
        # (one line, no branch: this function is at pyright's complexity limit)
        from app.modules import decision_pause as _dp
        _grounding_blocks.extend(filter(None, [await _dp.reviewed_draft_grounding(
            job_id, node_key, _task_prompt, superseded=bool(node_snapshot.get("prior_draft")),     # §17.3720
            inputs=str(node_snapshot.get("inputs_sig") or ""), tool=tool_lower)]))                 # §17.3750/§17.3810/§17.3930
        raw_prompt = _task_prompt + "".join(_grounding_blocks)

        # Inject upstream outputs (size-managed + confidence-weighted, §17.477).
        _upstream_block = _format_upstream_block(upstream_outputs, node_key, finished=_upstream_finished,
                                                 labels=_upstream_labels,
                                                 budget=_up_budget,
                                                 primary=list(depends_on) if _reports else None)   # §17.1688
        if _upstream_block:
            raw_prompt = _upstream_block + raw_prompt

        # Optimize prompt (now sees grounded content). The inner try/except
        # below is intentionally narrower than the outer W.4 wrap — optimizer
        # failures fall back to raw_prompt rather than failing the node, while
        # exceptions raised before this point reach the W.4 outer handler.
        # §17.809 — quick mode skips this per-node LLM optimize pass (~6 s/node).
        # §17.1483 — and never for a step given the inventory: live, T38's task was rewritten into "Document that
        # /etc/pve/firewall/groups/ does not exist and security groups still need creation" — an instruction that
        # outranked the inventory below it (every guest's firewall on, its own rules file).
        # §17.1567 — nor for a step that FORMATS upstream results: the optimizer rewrote T8's task and dropped
        # the engine's own "formats what came before" / "decide and state" instructions with it.
        # §17.1845 — the reviewer's refusal is not the optimizer's to rewrite. Live (5b4880c0 T6U10, 2026-10-27):
        # "`tests/...:28` deletes from `signal`, an append-only table ... Drop it" went in and "Never issue DELETE
        # statements against append-only tables" came out -- the lines and the fact of the refusal gone -- and four
        # attempts in a row were refused for the same deletes. It is put back verbatim in front of the rewrite.
        _fb = _format_reviewer_feedback(node_snapshot)
        _kept = _fb if _fb and _task_prompt.startswith(_fb) else ""
        # §17.1881 — nor for code written for the engine itself: the gates and the index are keyed to the task's own
        # words. Live (5b4880c0 T5, 2026-10-30/31): the rewrite restated the step's "mock `async_session`" where the
        # sandbox provides a real one and the gate refuses the fake, and twice returned nothing at all (its 4096
        # tokens spent on reasoning) -- two model calls a run for a prompt the engine then threw away
        from app.modules import engine_source as _es0
        _engine_code = (tool or "").lower() == "codegen" and _es0.targets_the_engine(brief)
        # §17.3570 — nor for a step carrying the operator's review (a redraft, or work sent back from an approval):
        # their words are the instruction this attempt exists for, and §17.1845 showed the rewrite drops such text
        from app.modules.decision_pause import REVIEW_HEAD as _REVIEW_HEAD
        _reviewed = _REVIEW_HEAD in _task_prompt
        if (not skip_optimize and settings.execution_optimize_enabled and not _inventory_text and not _engine_code
                and not formats_what_came_before(dict(node) if hasattr(node, "keys") else {})
                and not _reviewed):
            try:
                _rw = await _rewritten_task(_task_prompt, _kept, skip_verify=skip_verify,
                                            model_overrides=model_overrides, node_key=node_key, job_id=job_id)
                if _rw is None:
                    raise _NothingToOptimize()
                _opt_body, opt_result = _rw
                # §17.1042 — context re-attached verbatim around the rewritten task.
                exec_prompt = _upstream_block + _opt_body + "".join(_grounding_blocks)
                logger.info("Prompt optimized: %d -> %d tokens (task only; context verbatim: upstream=%d grounding=%d chars)",
                            opt_result.token_count_before, opt_result.token_count_after,
                            len(_upstream_block), sum(len(b) for b in _grounding_blocks))
            except _NothingToOptimize:
                exec_prompt = raw_prompt
            except Exception as e:
                logger.warning("Prompt optimization failed, using raw: %s", e)
                exec_prompt = raw_prompt
        else:
            exec_prompt = raw_prompt
    except Exception as build_exc:
        err_msg = f"prompt build error: {build_exc}"
        logger.exception(
            "node_prompt_build_failed: node='%s' job=%s error=%s",
            title, job_id, build_exc,
        )
        async with async_session() as _err_db:
            await _set_node_status(
                _err_db, node_id, "failed",
                verification_reason=err_msg, expected_status="running",
            )
            await _log_execution(_err_db, job_id, node_id, "error", err_msg)
        return {
            "status": "failed",
            "node_key": node_key,
            "title": title,
            "error": err_msg,
            "verification_reason": err_msg,
            "reason": "prompt_build_error",
            "message": "Prompt build failed. Review brief, RAG sources, or upstream outputs; retry when fixed.",
        }

    # §17.578 — best-of-N eligibility: deliverable text node with upstream
    # evidence to judge against. Fetch is_deliverable only when the valve is on
    # (no cost otherwise). Gates the N-candidate generate below.
    _best_of_n_eligible = False
    if (settings.best_of_n_enabled and _upstream_block
            # §17.613 (audit #24) — case-insensitive, else a hand-edited
            # tool='codegen'/'shell' row slips past and has its code CoVe-rewritten.
            and (tool or "").lower() not in ("codegen", "shell")):
        try:
            async with async_session() as _dbn:
                _r = await _dbn.execute(
                    text(
                        "SELECT COALESCE(is_deliverable, FALSE) "
                        "OR COALESCE(is_output_node, FALSE) "
                        "FROM dag_nodes WHERE id = :id"
                    ),
                    {"id": node_id},
                )
                _best_of_n_eligible = bool(_r.scalar())
        except Exception:
            _best_of_n_eligible = False

    # §17.1547 — a VERIFICATION step (title opens with an observe verb, or a verify/checkpoint node_type)
    # that reached the runbook tool gets the verify addendum: check existing state, never build or ask a
    # design question. Live: T22v2 "Verify health returns JSON…" drew a design question and stalled the job.
    _verify_add = ""
    if tool_lower == "shell":
        from app.modules.step_classify import _LEADING_OBSERVE_RE
        _vn = dict(node) if hasattr(node, "keys") else {}
        _vtitle = str(_vn.get("title") or "")
        _vtype = str(_vn.get("node_type") or "").lower()
        if _LEADING_OBSERVE_RE.match(_vtitle) or _vtype in ("verify", "check", "checkpoint", "validation"):
            _verify_add = EXECUTION_SYSTEM_VERIFY_ADDENDUM
            logger.info("runbook_verify_mode job=%s node=%s", job_id, node_key)

    # §17.1792 — the output budget: code for the engine itself (a module and its tests) gets its own, larger one;
    # and an output that stops AT the budget was cut off, which the gate below says instead of judging half a file
    _gen_budget = settings.node_generation_max_tokens
    _cut_off: dict = {"at": 0}
    # §17.1986 — a step's reply is used whole: redrawn once larger when cut at its limit, refused when still cut.
    # §17.3950 — prose too: a step's output is a finished piece of work that later steps and the deliverable are built
    # from, not a guide read once. Live (job 62bcf026 T16, 2026-12-27 22:53): the final package's three draws all used
    # 8192 of 8192 tokens; the third, cut inside engine.py mid-line with its fence open, was kept, and the finished
    # files and documents appended after it rendered inside that open code block.
    _whole = True
    try:
        from app.modules import engine_source as _es_b
        if tool_lower == "codegen" and _es_b.targets_the_engine(brief if isinstance(brief, dict) else {}):
            _gen_budget = max(_gen_budget, settings.engine_codegen_max_tokens)
    except Exception as exc:
        logger.warning("engine_budget_check_failed node=%s err=%r", node_key, exc)

    # Execute with timeout guard.
    _node_t0 = time.monotonic()
    try:
        async def _run_inference():
            system_prompt = _system_for_tool(tool) + _verify_add
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": exec_prompt},
            ]
            # §17.465 — route through the shared empty-guard with a generous
            # token budget. The bare model_router.chat() default (max_tokens=4096)
            # starves a thinking model: num_predict is a shared reasoning+content
            # budget, so a long chain of thought returns empty/truncated content
            # that the verifier rejects — and the W.1 retry loop re-runs at the
            # same 4096 cap, so it can never recover (this blocked job 4e3b8f01's
            # T3/T5). node_generation_max_tokens (8192) gives both room to
            # coexist; chat_until_nonempty re-draws the occasional empty draw
            # here, before spending a verifier call or a retry_count slot.
            resp = await chat_until_nonempty(
                model_router.chat,
                messages,
                # §17.1986 — code and a runbook's commands are only usable whole: a cut draw is redrawn at a larger
                # budget, and one still cut comes back refused (cut_at) instead of as a success
                {"role": exec_role, "overrides": exec_overrides, **({"whole": True} if _whole else {})},
                temperature=0.7,
                max_tokens=_gen_budget,
                draws=settings.node_generation_max_draws,
                label=f"node-exec {node_key}",
                    think_off_rescue=True,   # §17.1483 — a partial answer cut off by reasoning is redrawn
            )
            # §17.1986 — this read `resp.completion_tokens`, a field ModelResponse does not have (it is
            # `tokens_completion`), so §17.1792's cut-off gate never fired outside its mock
            _at = _cut_reply.cut_at(resp) or (_gen_budget if _cut_reply.reply_was_cut(resp, _gen_budget) else 0)
            if _at and tool_lower == "codegen":
                _cut_off["at"] = _at
                return (resp.text or "").strip()
            if not resp.success:
                raise RuntimeError(resp.error or "Model returned failure")
            return resp.text.strip()

        async def _run_inference_streaming():
            # §17.776 — token-streaming variant of _run_inference. Streams
            # content deltas via model_router.stream_chat and pushes one
            # pre-formatted `node_token` SSE frame per chunk onto token_q; the
            # caller drains it into the live SSE stream. Mirrors the assist-guide
            # streamed-walkthrough pattern (§17.493): stream for UX, then fall
            # back through the non-stream chat_until_nonempty when the stream
            # yielded nothing — that preserves BOTH the §17.465 empty-guard AND
            # cost tracking (stream_chat does not _record_call; chat does). A
            # mid-stream provider error is swallowed here so the empty-guard
            # fallback re-runs the draw on the recorded path.
            system_prompt = _system_for_tool(tool) + _verify_add
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": exec_prompt},
            ]
            chunks: list[str] = []
            _stop: dict = {}   # §17.1986b — the stream's final stop reason
            try:
                async for delta in model_router.stream_chat(
                    messages,
                    role=exec_role,
                    overrides=exec_overrides,
                    temperature=0.7,
                    max_tokens=_gen_budget,
                    stop_info=_stop,
                ):
                    if delta:
                        chunks.append(delta)
                        await token_q.put(_sse_event("node_token", {
                            "job_id": job_id, "node_key": node_key, "delta": delta,
                        }))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "node_token_stream_failed: node=%s error=%s (falling back to chat)",
                    node_key, exc,
                )
            text_out = "".join(chunks).strip()
            # §17.1986b — code / commands streamed to the limit are cut: the operator saw the stream, but what is
            # kept is the non-streamed whole=True draw (redrawn larger, refused if still cut), as for _run_inference
            _cut_stream = bool(text_out) and _whole and _cut_reply.stream_was_cut(_stop, _gen_budget)
            if _cut_stream:
                logger.warning("node_token_stream_cut: node=%s budget=%d chars=%d — redrawn whole (§17.1986b)",
                               node_key, _gen_budget, len(text_out))
            if not text_out or _cut_stream:
                resp = await chat_until_nonempty(
                    model_router.chat,
                    messages,
                    {"role": exec_role, "overrides": exec_overrides, **({"whole": True} if _whole else {})},
                    temperature=0.7,
                    max_tokens=_gen_budget,
                    draws=settings.node_generation_max_draws,
                    label=f"node-exec-stream-fallback {node_key}",
                    think_off_rescue=True,   # §17.1483 — a partial answer cut off by reasoning is redrawn
                )
                _at = _cut_reply.cut_at(resp) or (
                    _gen_budget if _whole and _cut_reply.reply_was_cut(resp, _gen_budget) else 0)
                if _at and tool_lower == "codegen":
                    _cut_off["at"] = _at          # §17.1792 — refused as cut, not judged as a whole
                    return (resp.text or "").strip()
                if not resp.success:
                    raise RuntimeError(resp.error or "Model returned failure")
                text_out = resp.text.strip()
            return text_out

        _stream_eligible = (
            settings.node_token_streaming_enabled and token_q is not None
        )
        if _best_of_n_eligible:
            # §17.578 — generate N candidates, keep the best-grounded one.
            # (No token streaming: N parallel candidates would interleave.)
            output = await asyncio.wait_for(
                _best_of_n_inference(_run_inference, _upstream_block, node_key),
                timeout=settings.node_timeout_seconds,
            )
        elif _stream_eligible:
            output = await asyncio.wait_for(
                _run_inference_streaming(), timeout=settings.node_timeout_seconds
            )
        else:
            output = await asyncio.wait_for(_run_inference(), timeout=settings.node_timeout_seconds)
    except asyncio.TimeoutError:
        elapsed = round(time.monotonic() - _node_t0, 1)
        timeout_msg = (
            f"Node '{node_key}' timed out after {elapsed}s "
            f"(limit: {settings.node_timeout_seconds}s)"
        )
        logger.warning(
            "node_timeout",
            extra=dict(
                event="node_timeout",
                node_key=node_key,
                tool=tool,
                elapsed_s=elapsed,
                timeout_s=settings.node_timeout_seconds,
            ),
        )
        async with async_session() as db:
            # Sprint W.1: surface the timeout as the rejection reason so a
            # retry's prompt explains "the previous attempt timed out".
            await _set_node_status(
                db, node_id, "failed",
                output=timeout_msg, optimized_prompt=exec_prompt,
                verification_reason=timeout_msg, expected_status="running",
            )
            await _log_execution(db, job_id, node_id, "error", timeout_msg)
        # §17.294 — operator-actionable message. Pre-§17.294 this was
        # a generic one-liner with no context. The structured fields
        # (`node_key`, `error`) already carried the data, but the
        # `message` is the surface the chat / CLI renders inline — so
        # the recovery command + timeout setting name now live here
        # too. (`execution_node_timeout_seconds` in the audit text was
        # a typo for `node_timeout_seconds`, verified in
        # app/config.py:379; using the real name so a `make doctor` /
        # env-grep lands on the right knob.)
        return {
            "status": "failed",
            "node_key": node_key,
            "title": title,
            "error": timeout_msg,
            "reason": "timeout",
            "message": (
                f"Node `{node_key}` timed out after "
                f"{settings.node_timeout_seconds}s. "
                f"Retry with `/exec retry {job_id} {node_key}` or raise "
                f"`node_timeout_seconds`."
            ),
        }
    except Exception as e:
        logger.error("node_execution_failed: node='%s' error=%s", title, e)
        async with async_session() as db:
            await _set_node_status(
                db, node_id, "failed",
                optimized_prompt=exec_prompt,
                verification_reason=f"execution error: {e}", expected_status="running",
            )
            await _log_execution(db, job_id, node_id, "error", str(e))
        return {
            "status": "failed",
            "node_key": node_key,
            "title": title,
            "error": str(e),
            "message": "Node failed. Review error and retry or skip.",
        }

    # Verify (LLM call — still outside DB session).
    # §17.1039 — verify the output against what this node was given BEFORE
    # the verifier scores it, so the persisted text and its confidence agree.
    # Unsupported values are reported (execution log + result), never written
    # into output_text.
    _evidence_summary: dict = {"checked": False}
    try:
        async def _regen_node(notice: str, temperature: float = 0.7) -> str:
            _messages = [
                {"role": "system", "content": _system_for_tool(tool) + _verify_add},
                {"role": "user", "content": exec_prompt + notice},
            ]
            _resp = await asyncio.wait_for(
                chat_until_nonempty(
                    model_router.chat, _messages,
                    {"role": exec_role, "overrides": exec_overrides, **({"whole": True} if _whole else {})},  # §17.1986
                    temperature=temperature, max_tokens=_gen_budget,   # §17.1792; §17.3720 hotter on a repeat
                    draws=settings.node_generation_max_draws,
                    label=f"node-exec-regen {node_key}",
                    think_off_rescue=True,   # §17.1483
                ),
                timeout=settings.node_timeout_seconds,
            )
            return _resp.text.strip() if _resp.success else ""

        output = await _redraw_if_unchanged(output, tool=tool, node_snapshot=node_snapshot, regen=_regen_node,
                                            node_key=node_key, job_id=job_id)     # §17.3650 / §17.3820
        output, _evidence_report = await verify_node_output(
            output, need=_node_need, sources=_node_sources, brief=brief,
            input_text=job.get("input_text"), task_text=node_task_text_for(node_snapshot),
            environment=await _node_ledger(job_id, job),   # §17.1175/§17.1480 — the real ledger
            upstream_text=(_inventory_text or "") + "\n".join(
                (v[0] if isinstance(v, tuple) else str(v)) for v in upstream_outputs.values()),
            upstream_flagged=_upstream_flagged, tool=tool, node_key=node_key,
            regenerate=_regen_node,
        )
        _evidence_summary = evidence_summary(_evidence_report)
    except Exception as exc:
        logger.warning("node_output_verification_failed node=%s err=%r", node_key, exc)

    # §17.1801 — code for the engine that left out its required test file is asked for that file alone, once, with
    # the module in hand -- before any gate spends a check or the attempt is lost on the omission (§17.1860 moved the
    # draw into `_complete_required_tests`: its one more branch put `execute_next_node` past pyright's limit)
    if (tool or "").lower() == "codegen" and output:
        output = await _complete_required_tests(
            output, tool=tool, node_snapshot=node_snapshot, brief=brief, exec_prompt=exec_prompt,
            exec_role=exec_role, exec_overrides=exec_overrides, gen_budget=_gen_budget,
            job_id=job_id, node_key=node_key)

    verify_status: Literal["pass", "fail", "skipped"]
    # §17.1235 — a step that says, in its own words, that it cannot be carried
    # out yet must not be recorded as finished. Live, ADD98 ("Prove it end to
    # end: ask for one film and watch it") was `done` and opened with "This
    # proof is blocked until the download client decision from ADD102 is
    # resolved and ADD97 steps 1-2 are complete." No command ran. It counted
    # toward the job's finished total, which is the dishonesty about "finished"
    # that §17.1208/1214-1216 exist to stop — and the one signal nothing read
    # was the step's own sentence. Checked before every verifier, because a
    # verifier that reads "contains what the task requested, even partially"
    # passes a well-written description of being stuck.
    _self_blocked = None
    try:
        from app.modules.supervised_runs import declares_itself_blocked
        _self_blocked = declares_itself_blocked(output)
    except Exception as exc:
        logger.warning("self_blocked_check_failed node=%s err=%r", node_key, exc)
    # §17.1236 — and a step that forbade asking must not answer with a question.
    _asked_anyway = None
    try:
        from app.modules.step_constraints import violation as _constraint_violation
        _asked_anyway = _constraint_violation(
            " ".join(str(node_snapshot.get(k) or "") for k in
                     ("description", "prompt_template", "title")),
            output)
    except Exception as exc:
        logger.warning("step_constraint_check_failed node=%s err=%r", node_key, exc)
    # §17.1259 — instructions for a machine the engine can reach are not work.
    _only_instructions = None
    try:
        from app.modules.supervised_runs import wrote_instructions_instead_of_doing_it
        async with async_session() as _idb:
            _only_instructions = await wrote_instructions_instead_of_doing_it(
                output, node_snapshot, _idb)
    except Exception as exc:
        logger.warning("instructions_not_work_check_failed node=%s err=%r", node_key, exc)
    # §17.1987 — bound on every path: the `-> failed` log reads it, and the skip/instruction branches never reach the
    # codegen block that sets it (UnboundLocalError in tests/integration/test_codegen_golden_live.py, 7 of 7)
    _passed_tests: dict = {}
    if _self_blocked:
        logger.warning("node_declares_itself_blocked node=%s sentence=%r", node_key, _self_blocked)
        verify_status = "fail"
        reason, confidence = (
            f"the step's own output says it cannot be carried out yet: \"{_self_blocked}\" — "
            "nothing was executed, so it is not finished", 0.0)
    elif _only_instructions:
        logger.warning("node_wrote_instructions_not_work node=%s", node_key)
        verify_status = "fail"
        reason, confidence = _only_instructions, 0.0
    elif _asked_anyway:
        logger.warning("node_asked_when_told_not_to node=%s", node_key)
        verify_status = "fail"
        reason, confidence = _asked_anyway, 0.0
    elif skip_verify:
        verify_status = "skipped"
        reason, confidence = "verification skipped", 0.0
    else:
        # §17.428 — deterministic Python-syntax gate for CodeGen nodes,
        # BEFORE the LLM verifier. The verifier (VERIFY_SYSTEM) passes output
        # that "contains what the task requested, even partially" — it cannot
        # catch code that does not parse. ast.parse each ```python fenced
        # block; a SyntaxError short-circuits to fail without spending a
        # verifier call, and the reason flows into the W.1 retry loop verbatim
        # (persisted as verification_reason → _format_reviewer_feedback).
        # Fail-open: any exception in the gate lets the node proceed to the
        # LLM verifier — only a genuine SyntaxError can block.
        syntax_reason: str | None = None
        _test_syntax: list[str] = []
        if settings.codegen_syntax_gate_enabled and (tool or "").lower() == "codegen":
            try:
                _findings = check_python_syntax(output)
                if _findings:
                    syntax_reason = format_syntax_reason(_findings)
                    # §17.1869 — a test file that does not compile is a test-file finding (§17.1859): the file is
                    # asked for again, not the attempt spent. Live (5b4880c0 T5, 2026-10-30): the last attempt's
                    # 72-test file had `async def def` on one line and the §17.428 refusal took the attempt.
                    from app.modules import engine_source as _es_syn
                    if _es_syn.targets_the_engine(brief) and _es_syn.syntax_only_in_tests(output):
                        _test_syntax = _es_syn.test_syntax_findings(output)
                        syntax_reason = None
            except Exception as exc:
                logger.warning(
                    "codegen_syntax_gate_error: node='%s' error=%s", title, exc,
                )
        # §17.1749 — code for the engine itself may reach only for what the engine has: its modules and their
        # names, its settings fields, its installed packages, or what this job's own steps write. The sandbox
        # cannot see this (the engine's package is not in it, so a missing `app.*` import is a skip, §17.434).
        engine_reason: str | None = None
        if syntax_reason is None and (tool or "").lower() == "codegen":
            try:
                from app.modules import engine_source as _es
                if _es.targets_the_engine(brief):
                    # §17.1759–1760 — and its SQL against the tables that exist, its migration against the
                    # engine's history, and no sample value or note handing its unfinished work on
                    # §17.1991 — a defect the engine's own copy of the file already has is not the step's: kept
                    # out of its refusals, told to it as not its own, and surfaced to the operator
                    _refs, _inherited = await _engine_findings_split(job_id, node_key, output, _test_syntax, title)
                    # §17.1922 — a kept test the gates refuse is dropped, and the gates read the output again
                    output, _refs = await _drop_refused_kept_tests(output, _refs, _test_syntax, node_snapshot,
                                                                   job_id, node_key)
                    # §17.1852 — a stand-in in the tests, and nothing else wrong: the module passed every check, so
                    # the test file is asked for again, alone, with the module in hand and the rows to insert named
                    # -- before this attempt is spent on it. §17.1859 — every finding that is about the test file's
                    # own lines (a patch of a name the module lacks, a module run into a secret, a made-up id, …)
                    from app.modules import engine_contracts as _ec
                    if _refs and _ec.findings_in_tests(_refs) == _refs:
                        async def _ask_tests(_path: str, _refusal: str, _current: str,
                                             only: list[str] | None = None) -> str:
                            # §17.1854 — the assistant turn is the output the refusal is about (the current candidate),
                            # never the attempt's original: a second redraw must see the first redraw's file
                            # §17.1877 — `only`: the definitions the findings name, asked for alone and spliced in by
                            # name -- a whole-file rewrite of 97 tests churned 1,935 lines, dropped tests, repeated itself
                            _what = (f"\nWrite again ONLY these definitions of `{_path}`, each complete with its decorators, "
                                     f"in one ```python block and nothing else (no file header, no other test): "
                                     + ", ".join(f"`{n}`" for n in only) +
                                     ". Everything else in the file stays exactly as it is -- do not repeat it. A helper "
                                     "or an import the fix needs goes in the same block. Fix each line named above as it "
                                     "says: a stand-in ") if only else (
                                     f"\nWrite only `{_path}` again: one ```python block whose first line is "
                                     f"`# {_path}`. Keep every test" + _kept_note(node_snapshot, _path)
                                     + ". Fix each line named above as it says: a stand-in ")
                            _r = await asyncio.wait_for(chat_until_nonempty(
                                model_router.chat,
                                [{"role": "system", "content": _system_for_tool(tool)},
                                 {"role": "user", "content": exec_prompt},
                                 {"role": "assistant", "content": _current},
                                 {"role": "user", "content": (
                                     "Your module passed every check; your test file did not. The verifier refused "  # noqa: S608 — prompt text, not SQL
                                     "these lines of it:\n" + _refusal + _what +
                                     "for a finished module becomes a call to the real one (insert the rows it reads "
                                     "first, with the writer named, or `INSERT INTO` through `text`, and assert on "
                                     "what it returns and the rows it wrote); a patch names only a name the module "
                                     "has, where the code looks it up; a module that reads an operator secret gets "
                                     "`values_for` patched on that module, returning a test value under each secret's "
                                     "own name (the index shows them as `[secrets: …]`); a child row takes the id "
                                     "its parent's writer returned, never a number; no DELETE from the job's tables; "
                                     "JSON columns take `json.dumps` with a CAST; a parent row inserted in the test's "
                                     "session is committed before a writer with its own session; a `db` is the real "
                                     "`async with async_session() as db`, never a MagicMock; a fake does what the index "
                                     "shows the function does with it (`p{get()->{json(): dict}}`), and a class is "
                                     "replaced by a plain `def` or a `MagicMock`, never an `async def`; the file must "
                                     "compile. Mock only what reaches outside the "
                                     "engine -- the broker, the network, model calls, the clock.")}],
                                {"role": exec_role, "overrides": exec_overrides, "whole": True},   # §17.1986
                                temperature=0.4, max_tokens=_gen_budget, draws=settings.node_generation_max_draws,
                                label=f"node-tests-redraw {node_key}", think_off_rescue=True),
                                timeout=settings.node_timeout_seconds)
                            _answer = (_r.text or "").strip() if getattr(_r, "success", False) else ""
                            # §17.1899 — a whole-file answer gets the kept tests back before anything reads it: the
                            # model was told to leave them out (a1 re-emitted all 93 for 28k tokens), and one it
                            # re-emits changed would otherwise replace the version that passed
                            return _splice_kept_tests(_answer, node_snapshot, node_key) if _answer and not only else _answer

                        async def _check_tests(_cand: str) -> list[str]:
                            if check_python_syntax(_cand) and not _es.syntax_only_in_tests(_cand):
                                return ["the module block does not compile"]       # not a test-file finding: stops
                            async with async_session() as _cdb:
                                return _es.test_syntax_findings(_cand) + await _es.engine_findings(_cdb, job_id, node_key, _cand)

                        _before = len(_refs)
                        from app.sandbox.engine_tests import files_of as _fo, is_test as _is_test
                        _tests_only = bool(_fo({"output_text": output})) and all(
                            _is_test(p) for p in _fo({"output_text": output}))             # §17.1874
                        output, _refs = await _ec.redraw_faked_tests(output, _refs, ask=_ask_tests, check=_check_tests,
                                                                     tests_only=_tests_only)
                        output = _splice_kept_tests(output, node_snapshot, node_key)        # §17.1899 backstop
                        (logger.info if not _refs else logger.warning)(
                            "engine_tests_redrawn: node='%s' test_findings=%d left=%d", title, _before, len(_refs))
                    if _refs:
                        engine_reason = _es.unresolved_reason(_refs, _inherited)
                    # §17.1788 — the steps whose modules this one imports become its dependencies
                    try:
                        async with async_session() as _esdb:
                            _adopted = await _es.adopt_imported_siblings(_esdb, job_id, node_key, output)
                        if _adopted:
                            logger.warning("engine_step_dependency_adopted job=%s node=%s added=%s", job_id,
                                           node_key, _adopted)
                    except Exception as exc:
                        logger.warning("engine_dependency_adopt_failed node='%s' error=%r", title, exc)
            except Exception as exc:
                # §17.1873 — loud, with the frame: a silent gate sends the attempt to the sandbox unchecked
                import traceback as _tb
                _at = next((f"{fr.filename.rsplit('/', 1)[-1]}:{fr.lineno} in {fr.name}"
                            for fr in reversed(_tb.extract_tb(exc.__traceback__)) if "/app/" in fr.filename), "?")
                logger.error("engine_source_gate_error: node='%s' error=%r at=%s -- every §17.1749+ check skipped",
                             title, exc, _at)
        # §17.1765 — and it is RUN: its tests, or an import of its module, in the engine-test sandbox with this job's
        # finished modules written in. A skip (sandbox off / unreachable / another engine) is logged, never a pass.
        engine_test_reason: str | None = None
        _passed_tests = {}                                       # §17.1891 what passed, kept for the next attempt
        if syntax_reason is None and engine_reason is None and (tool or "").lower() == "codegen":
            try:
                from app.modules import engine_source as _es
                if _es.targets_the_engine(brief):
                    from app.sandbox import engine_tests as _et
                    async with async_session() as _etdb:
                        _rows = await _es.code_rows(_etdb, job_id)                  # §17.1811
                    _me = next((r for r in _rows if r["node_key"] == node_key), {"node_key": node_key})
                    _et_res = await _et.check(output, _me, _rows)
                    (logger.warning if _et_res.verdict == "skip" else logger.info)(
                        "engine_test_check: node='%s' verdict=%s ran=%s reason=%s", title, _et_res.verdict,
                        _et_res.ran, _et_res.reason[:200])
                    _evidence_summary["engine_test"] = _et.record(_et_res)   # §17.1810 — kept, not only logged
                    if _et_res.verdict == "fail":
                        engine_test_reason = _et_res.reason
                        _passed_tests = _kept_after_check(output, _et_res)
            except Exception as exc:
                logger.warning("engine_test_check_error: node='%s' error=%r", title, exc)
        # §17.434 — sandbox exec-smoke, AFTER the syntax gate, BEFORE the LLM
        # verifier. Executes the node's own Python module top-level to catch
        # runtime/module-level errors the ast.parse gate + LLM verifier miss.
        # Fail-soft (codegen_check classifies skip vs fail): only a genuine
        # runtime error in self-contained code yields a reason; unresolved
        # sibling imports / sandbox-off / timeout are SKIP. Gated on the sandbox
        # being configured + opted in, so this is inert by default. Computed
        # only when syntax is clean (no point running code that doesn't parse).
        exec_reason: str | None = None
        _exec_ran = ""                                          # §17.3710 — the sandbox's verdict, for the reviewer
        # §17.1777 — code written for the engine is run by the engine-test sandbox (§17.1765), with the engine and its
        # siblings present; the coderunner (no engine) has nothing to add there but false failures.
        _engine_step = False
        try:
            from app.modules import engine_source as _es2
            _engine_step = _es2.targets_the_engine(brief)
        except Exception:
            _engine_step = False
        if (
            syntax_reason is None
            and engine_reason is None
            and not _engine_step
            and settings.codegen_execution_check_enabled
            and (settings.coderunner_url or "").strip()
            and (tool or "").lower() == "codegen"
        ):
            try:
                _chk = await job_exec_smoke(job_id, node_key, output)       # §17.3640 — with the job's files beside it
                _exec_ran = _chk.verdict
                logger.info(
                    "codegen_exec_smoke: node='%s' verdict=%s reason=%s",
                    title, _chk.verdict, _chk.reason,
                )
                if _chk.verdict == "fail":
                    exec_reason = _chk.reason
            except Exception as exc:
                logger.warning("codegen_exec_smoke_error: node='%s' error=%s", title, exc)

        if _cut_off["at"] and (tool or "").lower() == "codegen":
            # §17.1792 — judged as a whole it is wrong; it is not a whole
            verify_status = "fail"
            reason, confidence = (
                f"§17.1792 the output stopped at the {_cut_off['at']}-token limit, mid-way: what follows the cut "
                "(and any tests after it) was never written. Write it more compactly -- no repeated helpers or "
                "long docstrings, the module first and its tests after -- so all of it fits."), 0.0
            logger.warning("codegen_output_cut_off: node='%s' at=%d", title, _cut_off["at"])
        elif syntax_reason is not None:
            verify_status = "fail"
            reason, confidence = syntax_reason, 0.0
            logger.warning("codegen_syntax_gate_fail: node='%s'", title)
        elif engine_reason is not None:
            verify_status = "fail"
            reason, confidence = engine_reason, 0.0
            logger.warning("engine_source_gate_fail: node='%s'", title)
        elif engine_test_reason is not None:
            verify_status = "fail"
            reason, confidence = engine_test_reason, 0.0
            logger.warning("engine_test_check_fail: node='%s'", title)
        elif exec_reason is not None:
            verify_status = "fail"
            reason, confidence = exec_reason, 0.0
            logger.warning("codegen_exec_smoke_fail: node='%s'", title)
        elif settings.codegen_verifier_strict and (tool or "").lower() == "codegen":
            # §17.429 — CodeGen nodes get the stricter code-reviewer verifier:
            # semantics + completeness + upstream-signature consistency
            # (§17.367) + brief-spec coverage (§17.365). Fed the brief goal and
            # the upstream sibling code (already in scope from the prompt-build
            # session above). Same dispatch/cache/fail-closed path as the
            # generic verifier. Flip codegen_verifier_strict=False to fall back.
            _others: list[str] = []
            _job_mods: list[str] = []
            try:                                     # §17.1790 — what the rest of the plan delivers
                async with async_session() as _vdb:
                    _others = [f"{k}: {t}" for k, t in (await _vdb.execute(text(
                        "SELECT node_key, title FROM dag_nodes WHERE job_id = :j AND node_key <> :k "
                        "ORDER BY execution_order"), {"j": job_id, "k": node_key})).all()]
                    # §17.1914 — and the modules that already exist, with their public names
                    from app.modules import engine_source as _es_v
                    _vcode = [r for r in await _es_v.code_rows(_vdb, job_id) if r.get("node_key") != node_key]
                    _job_mods = _reviewer_job_modules(_es_v, _vcode, brief, node_key, output)       # §17.3710
            except Exception as exc:
                logger.warning("verify_other_steps_failed node='%s' err=%r", title, exc)
            vstatus, reason, confidence = await _verify_codegen_output(
                title, output,
                brief_goal=extract_brief_goal(brief),
                upstream_code=collect_upstream_code(upstream_outputs),
                overrides=model_overrides,
                step_text=str(node_snapshot.get("prompt_template") or node_snapshot.get("description") or ""),
                other_steps=_others,
                job_modules=_job_mods,
                ran=_exec_ran,                                  # §17.3710 — what the sandbox just saw
                upstream_work=collect_upstream_work(upstream_outputs, _up_budget),        # §17.3760
                refused=node_snapshot.get("prior_refusals"),                              # §17.3840
                changed=await _review_changed_check(job_id, node_key),                    # §17.4120
            )
            verify_status = vstatus
            if verify_status == "fail":
                logger.warning("node_verification_failed: node='%s' reason=%s", title, reason)
        else:
            vstatus, reason, confidence = await _verify_output(
                title, output, overrides=model_overrides,
                files=node_snapshot.get("operator_files"),            # §17.4000 — checked against them
                changed=await _review_changed_check(job_id, node_key),  # §17.4120
            )
            verify_status = vstatus
            if verify_status == "fail":
                logger.warning("node_verification_failed: node='%s' reason=%s", title, reason)

    # §17.376 — validation-citation guard. Four mdsplit retries showed the
    # prompt-layer rule (§17.366 → §17.368 → §17.373) plateaued at "cite
    # the last 3 upstreams" — T2 and T3 stayed uncited even with §17.373's
    # mechanical "scan the report" instruction. The runtime guard moves
    # the check from prompt-time to verify-time: scan the validation
    # output for T_N tokens, compare to the code-bearing upstream set,
    # downgrade verify_status to fail if any are missing so the W.1
    # retry loop surfaces the gap to the next attempt's prompt.
    if (
        verify_status == "pass"
        and _is_validation_llm_node(node_type_value, tool, title)
    ):
        try:
            async with async_session() as _cite_db:
                _cite_rows = await _cite_db.execute(
                    text(
                        "SELECT node_key, depends_on, tool, status FROM dag_nodes "
                        "WHERE job_id = :jid ORDER BY execution_order"
                    ),
                    {"jid": job_id},
                )
                # §17.1755 — the code this validator checks (its upstream), not every CodeGen step in the job
                codegen_keys = upstream_codegen_keys(
                    node_key, [dict(r) for r in _cite_rows.mappings().all()])
            # §17.377 — per-claim coverage check supersedes §17.376's
            # substring-presence check. The fifth mdsplit retry showed
            # the model gaming substring-presence by adding "decision
            # node (T2 or T3)" as a passing aside; the per-claim check
            # requires each upstream to appear in a MET / NOT MET /
            # UNKNOWN line, not just anywhere in the prose.
            missing = check_validation_citation_coverage(output, codegen_keys)
            if missing:
                # §17.381 — the sixth mdsplit retry showed the model
                # oscillating between subsets (attempt 1: cite T4/T5/T6,
                # attempt 2: cite T2/T3 but drop T4/T5/T6, attempt 3: back
                # to T4/T5/T6, …). The W.1 retry loop carries only the
                # most recent verification_reason, so each attempt sees
                # "missing X" and patches X while dropping what the
                # previous attempt cited correctly. The reason text now
                # names the PREVIOUSLY CITED set explicitly so the model
                # has both halves of the union it needs to maintain. The
                # union itself is asserted as the target — model treats
                # the report as accumulative, not patch-by-patch.
                missing_set = set(missing)
                cited = sorted([k for k in codegen_keys if k not in missing_set])
                union = sorted(codegen_keys)
                verify_status = "fail"
                reason = (
                    f"§17.377 validation-coverage guard: code-bearing "
                    f"upstreams were not cited inside MET/NOT MET/"
                    f"UNKNOWN claim lines.\n\n"
                    f"PREVIOUSLY CITED (KEEP THESE — do not drop): "
                    f"{cited}\n"
                    f"MISSING (ADD THESE): {missing}\n"
                    f"TARGET UNION (all of these must appear in "
                    f"MET/NOT MET/UNKNOWN lines): {union}\n\n"
                    f"§17.381 — the W.1 retry loop only shows you THIS "
                    f"feedback, not your prior attempt's text. Re-emit "
                    f"a single report whose claim lines cite every "
                    f"upstream in the TARGET UNION above. Do NOT drop "
                    f"any upstream from PREVIOUSLY CITED when adding "
                    f"the MISSING ones. A passing reference like "
                    f"'decision node (T2 or T3)' outside any verdict "
                    f"line does NOT count — each upstream needs a "
                    f"dedicated MET/NOT MET/UNKNOWN line citing it by "
                    f"name with quoted evidence (e.g., 'parser/CLI "
                    f"separation: MET — T2 lines 5-15 contain no "
                    f"argparse or main()')."
                )
                logger.warning(
                    "validation_citation_guard_fail: node='%s' "
                    "missing=%s cited=%s union=%s",
                    title, missing, cited, union,
                )
        except Exception as exc:
            # Fail-open: any DB error in the guard must not block a
            # verify_status='pass' that has otherwise cleared. Logged for
            # operators; the validation node passes through.
            logger.warning(
                "validation_citation_guard_error: node='%s' error=%s",
                title, exc,
            )

    verified = (verify_status == "pass")
    db_confidence = confidence if (verify_status != "skipped" and confidence > 0.0) else None

    # §17.570 — per-node grounding loop (opt-in, default OFF): on a passing,
    # groundable node (non-CodeGen/Shell, with upstream evidence) score the
    # output against the evidence it was given and CoVe-revise IN PLACE if it
    # drifted, so the corrected text is what gets persisted (line below) +
    # consumed by downstream nodes. Fail-soft + no-op when the valve is off.
    # §17.613 (audit #24) — case-insensitive CodeGen/Shell exclusion (see best-of-N gate above).
    if verify_status == "pass" and _upstream_block and (tool or "").lower() not in ("codegen", "shell"):
        output = await _maybe_node_grounding(
            job_id, node_id, output, _upstream_block, tool=tool,
        )

    # ---- Phase 3 (fast session): persist + atomic autocomplete ----
    job_complete = False
    async with async_session() as db:
        final_status = "done" if verify_status in ("pass", "skipped") else "failed"
        # Sprint W.1: persist verifier rejection reason on fail so retry can
        # surface it. On pass/skipped we pass None — _set_node_status COALESCEs
        # so historical reasons stay readable in audits but aren't re-injected
        # (the retry-time read path is gated by retry_count).
        # §17.1480 — a pass CLEARS the failure reason: COALESCE kept the PREVIOUS attempt's rejection, so T38 showed
        # "The output contains no documentation … the required deliverable is completely missing" while recorded
        # done at confidence 0.92. Every reader treats this column as WHY IT FAILED (retry feedback, the run page's
        # failure_reason), so "" — which COALESCE keeps and every reader reads as none — not a pass note.
        verify_reason_for_db = reason if final_status == "failed" else ""
        # §17.854 (audit A1) — only persist if the node is STILL 'running'. An
        # orphaned serial executor (its run outlived a client-disconnect cancel)
        # would otherwise overwrite the cleanup task's 'running → failed' mark
        # with a stale 'done', which then trips autocomplete on a cancelled job.
        node_written = await _set_node_status(
            db, node_id, final_status,
            output=output,
            optimized_prompt=exec_prompt,
            verification_reason=verify_reason_for_db,
            confidence=db_confidence,
            set_confidence=True,
            expected_status="running",
        )
        if not node_written:
            # The node was reclaimed/failed out from under us (cancel, reaper,
            # or operator reset). Do not autocomplete or compile — abandon this
            # stale result and let the current owner drive the node.
            logger.warning(
                "stale_node_write_skipped: job=%s node=%s (no longer 'running')",
                job_id, node_key,
            )
            return {
                "status": "stale",
                "job_id": job_id,
                "node_key": node_key,
                "message": "node no longer running — stale executor result discarded",
            }
        await _withdraw_stale_frame(db, job_id)              # §17.1989 — a step settled; is the parked one still asked?
        await reopen_stale_importers(db, job_id, node_key, tool=tool, status=final_status)   # §17.4100
        await _log_execution(
            db, job_id, node_id, "info" if verified else "warning",
            f"Node '{title}' -> {final_status}",
            {"model": exec_model, "confidence": confidence, "reason": reason,
             # §17.1851 — and the job modules the attempt imported: a retry clears its output, and the next attempt
             # is shown what those modules' functions say they do
             "imports": _ec_module_imports(str(output or "")),
             # §17.1864 — and the tests it wrote, by file: the next attempt keeps every one
             "tests": _ec_written_tests(str(output or "")),
             # §17.1891 — and the source of the ones that passed: the next attempt gets them back as they are
             **({"passed_tests": _passed_tests} if _passed_tests else {}),
             # §17.1974 — and the draft itself, as it was judged: the node row and the trace do not keep it
             **draft_of_a_failure(final_status, output),
             # §17.3630 — and what the attempt read: a later attempt on other inputs does not carry it
             "inputs": node_snapshot.get("inputs_sig")},
        )
        if _evidence_summary.get("checked") or _evidence_summary.get("engine_test"):
            # §17.1039 — the evidence report is durable here; downstream nodes
            # read `unsupported` from it so a flagged value is not credited by
            # the upstream text it sits in.
            await _log_execution(
                db, job_id, node_id, "warning" if _evidence_summary.get("unsupported") else "info",
                f"Node '{title}' evidence: unsupported={len(_evidence_summary.get('unsupported') or [])} "
                f"plan_only={len(_evidence_summary.get('plan_only') or [])} "
                f"regenerated={_evidence_summary.get('regenerated')}",
                {"evidence": _evidence_summary},
            )
            # §17.1040 — and on the node row, where the status endpoint, the
            # SPA Run tab, the CLI and downstream nodes read it.
            await db.execute(
                text("UPDATE dag_nodes SET evidence = CAST(:ev AS jsonb) WHERE id = :nid"),
                {"ev": json.dumps(_evidence_summary), "nid": str(node_id)},
            )
            await db.commit()
        logger.info(
            "verification_complete",
            extra=dict(
                event="verification_complete",
                node_key=node_key,
                verified=verified,
                confidence=db_confidence,
            ),
        )

        # §17.281 — Use _all_nodes_done (NOT IN ('done','skipped')) instead of
        # the inline `status='pending'` count. The old query missed `running`,
        # `failed`, and `blocked` nodes, so a DAG that finished with any
        # surviving failure would still flip the job to 'completed'. Path #2
        # at L644 already uses this helper; sharing semantics across the two
        # autocomplete paths.
        #
        # §17.2069 — the step that verified was the last one: the job completes through the one finisher
        # (`_complete_finished_job`), not a copy of it. The copy never ran the flywheel hook and had its own rule for a
        # job with nothing to compile.
        if await _all_nodes_done(db, job_id):
            if await _complete_finished_job(db, job_id, reason="last_step_verified"):  # §17.854 (A1) guarded flip
                job_complete = True
                logger.info("job_autocompleted: job=%s", job_id)

    return {
        "status": final_status,
        "job_id": job_id,
        "node_key": node_key,
        "title": title,
        "output": output,
        "verified": verified,
        "verification_reason": reason,
        "confidence": confidence,
        "model_used": exec_model,
        "prompt_used": exec_prompt,
        "verify_status": verify_status,
        "evidence": _evidence_summary,
        "awaiting_approval": True,
        "job_complete": job_complete,
        "tool": tool,               # §17.1930 — what the loops' after-step hooks read (`_add_review_fixes`)
    }

#: §17.2065 — a skip never reopens or rewrites a job the operator finished or cancelled.
SKIP_REFUSED_JOB_STATUSES: frozenset[str] = frozenset({"completed", "cancelled"})
#: §17.2065 — the statuses a skip may settle: a job ready to run, held on a failed step, or stopped by one. A
#: `running` job belongs to its executor (it re-reads the plan and settles itself); an assist-owned status belongs
#: to the assist session; a parked one (`awaiting_decision`) is first settled by withdrawing its frame.
SKIP_SETTLES_FROM: tuple[str, ...] = ("blocked", "executing", "failed")
#: the statuses a skip leaves as they are by design: its refused transition there is the guard working (INFO)
_SKIP_LEAVES: frozenset[str] = JOB_STATUSES - frozenset(SKIP_SETTLES_FROM)


async def skip_node(job_id: str, node_key: str, db: AsyncSession, *,
                    reason: str | None = None, by: str | None = None) -> dict:
    """Mark a specific node as skipped, and settle the job it belonged to.

    §17.2065 — the skip used to stop at the node row: skipping the last open step (live, job 0fb4ea7f: RDV41, LM5,
    CL2, all failed) left the job `blocked` until an unrelated /execute/all pass found nothing to do and finalized
    it, and the skip recorded neither why nor who. Now, in one pass:

      * the node goes to `skipped`, its `last_verification_reason` says "skipped by <who>: <why>", and the
        pre-image (status + the reason it carried) goes to `dag_node_edits` (op `skip`) -- a failed step's reason
        is not lost to the overwrite;
      * a parked frame that asked about a step now settled is withdrawn (`_withdraw_stale_frame`, the one path
        every settled step takes: `awaiting_decision` -> `blocked`);
      * every step finished (`every_step_finished`, the cleanup's rule) -> `completed` with its deliverable
        (`_store_completion_deliverable`, the run's own completion);
      * otherwise a job held `blocked`/`failed` by the failed step just skipped, with no other step failed or
        running, goes to `executing` -- what a retry sets when it clears the step in the way.

    Every job write is `job_state.transition` with `expected_from=SKIP_SETTLES_FROM`, so a job an executor is
    running, or one cancelled/completed meanwhile, is never moved by the skip."""
    from app.modules.node_editor import _audit
    job_status = (await db.execute(
        text("SELECT status FROM jobs WHERE id = :j"), {"j": job_id})).scalar()
    if job_status in SKIP_REFUSED_JOB_STATUSES:
        return {"status": "error", "job_id": job_id, "node_key": node_key,
                "message": f"Job is {job_status}; its steps are not skipped"}
    row = await db.execute(
        text("SELECT id, status, last_verification_reason FROM dag_nodes "
             "WHERE job_id = :job_id AND node_key = :key"),
        {"job_id": job_id, "key": node_key},
    )
    r = row.mappings().first()
    if not r:
        return {"status": "error", "message": f"Node '{node_key}' not found"}
    who = (by or "").strip() or "operator"
    why = " ".join((reason or "").split())[:500] or "no reason given"
    note = f"skipped by {who}: {why}"
    # §17.1107 — a 'done' node is never skipped over; a running one may be
    # (the executor's own terminal write is guarded on 'running' and loses).
    if not await _set_node_status(db, r["id"], "skipped", verification_reason=note,
                                  expected_status=("pending", "running", "failed")):
        return {"status": "error", "message": f"Node '{node_key}' is already done; nothing to skip"}
    await _audit(db, job_id, node_key, "skip",
                 {"status": r["status"], "last_verification_reason": r["last_verification_reason"]},
                 {"status": "skipped", "last_verification_reason": note}, who)
    await db.commit()
    logger.info("node_skipped job=%s node=%s by=%s reason=%s", job_id, node_key, who, why)

    await _withdraw_stale_frame(db, job_id)              # §17.1989 — a step settled; is the parked one still asked?
    settled = await _settle_after_skip(db, job_id, node_key, skipped_from=str(r["status"]))
    now = (await db.execute(text("SELECT status FROM jobs WHERE id = :j"), {"j": job_id})).scalar()
    return {"status": "skipped", "job_id": job_id, "node_key": node_key,
            "message": f"Skipped {node_key} ({why}); the job is {now}" + (f" ({settled})" if settled else "")}


async def _settle_after_skip(db: AsyncSession, job_id: str, node_key: str, *, skipped_from: str) -> str:
    """§17.2065 — the job status a skip leaves behind (see `skip_node`). Returns what moved, or ""."""
    if await every_step_finished(db, job_id):
        prior = await transition(db, job_id, to="completed", expected_from=SKIP_SETTLES_FROM,
                                 reason=f"skip_node:{node_key}:every_step_finished",
                                 refusal_expected_when=_SKIP_LEAVES)
        await db.commit()
        if prior is None:
            return ""
        await _job_became_completed(db, job_id, reason=f"skip_node:{node_key}")  # §17.2069 — the one completion
        await db.commit()
        logger.info("job_autocompleted: job=%s (skip of %s)", job_id, node_key)
        return f"{prior} -> completed: every step finished"
    if skipped_from != "failed":
        return ""
    stuck = (await db.execute(text(
        "SELECT count(*) FROM dag_nodes WHERE job_id = :j AND status IN ('failed', 'running')"),
        {"j": job_id})).scalar()
    if int(stuck or 0) > 0:
        return ""
    prior = await transition(db, job_id, to="executing", expected_from=("blocked", "failed"),
                             reason=f"skip_node:{node_key}:failed_step_cleared",
                             refusal_expected_when=_SKIP_LEAVES | {"executing"})
    if prior:
        # §17.2069b — what a retry does when it readies the job, the skip does too: the PARTIAL deliverable cached
        # while the job was blocked is withdrawn (the same column set), so the next block compiles the steps that
        # finish from here instead of serving the old text.
        await retract_deliverable(db, job_id)  # §17.2071 — and its artifact rows
    await db.commit()
    return f"{prior} -> executing: the failed step is out of the way" if prior else ""

# §17.299 — `retry_failed_node` lives in `execution_retry`. The auto-
# retry budget consumption in `execute_all_nodes` below imports it
# under this name; the `/exec/retry` endpoint in
# `app/routers/workflow.py` imports it from
# `app.modules.execution_agent` via this re-export. Both call sites
# keep working byte-for-byte.
from app.modules.execution_retry import retry_failed_node

# ---------------------------------------------------------------------------
# Full-DAG auto-execution (SSE streaming)
# ---------------------------------------------------------------------------
async def _build_pipeline_summary(
    job_id: str,
    node_results: list[dict],
    elapsed_ms: int,
    async_session,
    extra_fields: dict | None = None,
) -> dict:
    """Build the pipeline_complete SSE payload. Used by both terminal paths."""
    passed = sum(1 for r in node_results if r.get("verified"))
    failed_count = len(node_results) - passed
    is_partial = failed_count > 0
    failed_node_details = [
        {
            "node_key": r.get("node_key"),
            "status": r.get("status", "failed"),
            "reason": r.get("error") or r.get("verification_reason", "unknown"),
        }
        for r in node_results if not r.get("verified")
    ]
    summary = {
        "job_id": job_id,
        "total_nodes": len(node_results),
        "passed": passed,
        "failed": failed_count,
        "duration_ms": elapsed_ms,
        "compile_status": "partial" if is_partial else "complete",
    }
    if extra_fields:
        summary.update(extra_fields)
    # FB-3: Include compiled_output in SSE payload
    async with async_session() as db:
        _co_row = await db.execute(
            text("SELECT compiled_output FROM jobs WHERE id = :jid"),
            {"jid": job_id},
        )
        _co_val = str(_co_row.scalar() or "")
    if len(_co_val) <= settings.compile_output_gate_chars:
        summary["compiled_output"] = _co_val
    else:
        summary["compiled_output_available"] = True
    if is_partial:
        summary["failed_nodes"] = failed_node_details
    return summary

async def _peek_next_node(job_id: str) -> dict | None:
    """Read-only snapshot of the next dep-satisfied pending node.

    Used by execute_all_nodes for SSE node_start preview. The actual atomic
    claim still happens inside execute_next_node via _get_next_node.
    """
    async with async_session() as db:
        rows = await db.execute(
            text("""
                SELECT node_key, title, tool, node_type, depends_on, execution_order,
                       description, prompt_template, tool_config
                FROM dag_nodes
                WHERE job_id = :jid AND status = 'pending'
                ORDER BY execution_order ASC
            """),
            {"jid": job_id},
        )
        cands = [dict(r) for r in rows.mappings()]
        if not cands:
            return None
        done = await db.execute(
            text("SELECT node_key FROM dag_nodes WHERE job_id = :jid AND status IN ('done','skipped')"),
            {"jid": job_id},
        )
        done_keys = {r[0] for r in done}
    for c in cands:
        deps = c.get("depends_on") or []
        if all(d in done_keys for d in deps):
            return c
    return None


async def _assist_session_live(db: AsyncSession, job_id: str) -> bool:
    """§17.1230 — is an assist session still driving this job?

    Anything but a finished session counts as live, so the executor never takes
    a job out from under one. Fail-soft to True: on a read error the assist
    branch keeps the job, which is the behaviour that existed before.
    """
    try:
        async with savepoint(db):   # §17.2578 — a failure here leaves the session usable
            row = (await db.execute(
                text("SELECT 1 FROM assist_sessions WHERE job_id = :j "
                     "AND COALESCE(status, '') NOT IN ('completed', 'handed_off', 'cancelled', 'failed') "
                     "LIMIT 1"),
                {"j": job_id})).first()
            return row is not None
    except Exception as exc:
        logger.warning("assist_session_liveness_unreadable job=%s err=%r", job_id, exc)
        return True


def _order_of(node: dict) -> float:
    """§17.1231 — a node's place in the plan, for comparing two pause candidates.
    A missing order sorts LAST so it never jumps a step that has one."""
    try:
        v = node.get("execution_order")
        return float(v) if v is not None else float("inf")
    except (TypeError, ValueError):
        return float("inf")


async def unmet_dependencies(db, job_id: str, node: dict) -> list[str]:
    """§17.1407 — the dependencies of `node` that are not done or skipped NOW (read fresh)."""
    deps = [str(d) for d in (node or {}).get("depends_on") or []]
    if not deps:
        return []
    rows = await db.execute(
        text("SELECT node_key FROM dag_nodes WHERE job_id = :jid AND node_key = ANY(:keys) "
             "AND status IN ('done', 'skipped')"), {"jid": job_id, "keys": deps})
    done = {r[0] for r in rows}
    return [d for d in deps if d not in done]


def _log_parked(job_id: str, run_node: dict, frame: dict) -> None:
    """§17.2061 — parking a clean draft for approval is the normal flow (INFO); a draft with refusals warns."""
    logger.log(logging.WARNING if frame.get("refused") else logging.INFO,
               "supervised_run_parked job=%s node=%s reason=%s commands=%d refused=%d runner=%s",
               job_id, run_node.get("node_key"), run_node.get("hands_on_reason"), len(frame.get("commands") or []),
               len(frame.get("refused") or []), frame.get("runner"))


async def _pause_for_decision(job_id: str, _depth: int = 0) -> dict | None:
    """§17.1184 — if the next claimable step is a decision the operator has not
    delegated, frame it, park the job in ``awaiting_decision`` and return the
    SSE payload; else None. Called by BOTH execute paths before a claim, so a
    decision node is never handed to the model unasked. The job leaves
    'running' here, which makes the outer finally's cleanup a no-op (same
    mechanism as the §17.624 park)."""
    from app.modules import decision_pause, supervised_runs, upstream_defects
    node = run_node = None
    ch: tuple | None = None
    _upstream_asked = await upstream_defects.pause_if_any(job_id) if _depth == 0 else None    # §17.3800
    if _upstream_asked is not None:
        return _upstream_asked
    try:
        async with async_session() as db:
            if decision_pause.enabled():
                node = await decision_pause.pending_decision(db, job_id)
            # §17.1186 — is the next step one that changes a machine, with a
            # runner able to carry it out?
            ch = await supervised_runs.channel(db)
            if ch is not None:
                run_node = await supervised_runs.pending_hands_on(db, job_id)
            # §17.1458 — a step whose remaining work is the OPERATOR's (tagged human, an account or app only
            # they can open, or the rest of one the engine did its half of) is a walkthrough the run waits on.
            from app.modules import operator_steps as _ops
            op_node = await _ops.pending_operator_step(db, job_id)
            if op_node is not None and all(c is None or _order_of(op_node) <= _order_of(c) for c in (node, run_node)):
                node = run_node = None
            else:
                op_node = None
            if node is None and run_node is None and op_node is None:
                return None
            # §17.1231 — ask about whichever comes FIRST in the plan. A decision
            # used to win unconditionally, so a hands-on step the operator had
            # already approved could be claimed, handed back and never asked
            # about: live, ADD50 was handed back twice while ADD99 (a decision
            # 49 steps later) was parked instead, and the step they had just
            # said yes to could not be reached from any surface. Plan order is
            # the only ordering either of them has.
            if node is not None and run_node is not None:
                _d, _r = _order_of(node), _order_of(run_node)
                if _r < _d:
                    logger.info("pause_order_hands_on_first job=%s run=%s(%s) decision=%s(%s)",
                                job_id, run_node.get("node_key"), _r, node.get("node_key"), _d)
                    node = None
                else:
                    run_node = None
            elif node is not None:
                run_node = None
            target = op_node or node or run_node
            job = await _get_job(db, job_id)
            brief = _brief_text(job)
            brief_full = (job or {}).get("refined_brief") or {}
            upstream = await _fetch_upstream_outputs(db, job_id, target.get("depends_on") or [])
            upstream_fin = await _fetch_upstream_finished(db, job_id, target.get("depends_on") or [])   # §17.1566
    except Exception as exc:
        # The LOOK-UP failing must not sink the run — but it is logged as an
        # error, not a debug line: a silent miss here means the model decides
        # for the operator (feedback: fail-soft hides the first-run defect).
        logger.error("decision_pause_check_failed job=%s err=%s", job_id, exc)
        return None
    up_block = _format_upstream_block(upstream, target.get("node_key") or "", finished=upstream_fin) if upstream else ""
    if op_node is not None:
        # §17.1464 — what the engine learned, and the operator's other steps in the same place (one trip)
        from app.modules.runbook_inputs import job_environment
        async with async_session() as db:
            _op_env = await job_environment(db, job_id)
            _also = await _ops.same_place_steps(db, job_id, op_node)
        frame = await _ops.frame_operator(op_node, upstream=up_block, facts=(_op_env or {}).get("facts"),
                                          also=_also)          # §17.1458
        logger.info("operator_step_parked job=%s node=%s engine_half=%s checks=%d", job_id,
                    op_node.get("node_key"), bool(op_node.get("engine_half")), len(frame.get("verify") or []))
        async with async_session() as db:
            return await decision_pause.park_awaiting_decision(db, job_id, op_node, frame)
    _still = ""
    if node is not None and _depth == 0:
        # §17.1933 — the delivery question waits until the job's tests pass together, as the engine's CI runs them
        from app.modules import engine_plan as _ep_d
        if _ep_d._DELIVER_QUESTION_RE.match(str(node.get("title") or "")):
            from app.modules.lab_together import (clear_still_open, import_fix_steps, lint_fix_steps, note_still_open,
                                                  review_fix_steps, stale_test_steps, still_open_note)
            clear_still_open(job_id)                                                         # §17.2026
            try:
                if await review_fix_steps(job_id):                                           # §17.1941
                    return None
                if await stale_test_steps(job_id, str(node.get("node_key"))):
                    return None                     # the steps read again come first; the run claims them now
                if await import_fix_steps(job_id, str(node.get("node_key"))):                # §17.2027
                    return None
                if await lint_fix_steps(job_id, str(node.get("node_key"))):                  # §17.1936
                    return None
            except Exception as exc:
                logger.error("lab_tests_together_failed job=%s err=%r", job_id, exc)
                note_still_open(job_id, f"the checks before delivery stopped on an error: {exc!r}"[:400])
            _still = still_open_note(job_id)
    if node is not None:
        frame = await decision_pause.frame_decision(node, brief=brief, upstream=up_block)
        # §17.2026 — what the checks before delivery left open is in the question, not only in the log
        if _still:
            frame["detail"] = (str(frame.get("detail") or "").rstrip() + "\n\n" + _still).strip()
            logger.warning("deliver_question_carries_open job=%s node=%s lines=%d", job_id, node.get("node_key"),
                           _still.count("\n- ") + 1)
    else:
        if ch is None or run_node is None:      # the branch above guarantees both; typed for the checker
            return None
        spec, policy = ch
        _brief = brief_full if isinstance(brief_full, dict) else brief
        # §17.1188 — pins, system map, facts. §17.1250 — and the operator's
        # standing constraints, which every draft below must see, so it is read
        # BEFORE the first one rather than after it.
        from app.modules.runbook_inputs import job_environment
        async with async_session() as db:
            _env = await job_environment(db, job_id)
        # §17.1213 — ask the host whether this block can work at all, before
        # offering it. ADD21 ran `pct exec 111` against a stopped container and
        # ADD82 ran `pct exec 106` against a VM; one `pct list` + `qm list`
        # answers both, through the channel the engine was already using.
        # §17.1288f — the inventory is read ONCE; every draft (the redrafts, the
        # coverage and verify passes) is judged against it, files included --
        # the first draft's preconditions said nothing about a script the
        # third draft wrote.
        _inv: dict | None = None
        _eaddr: str | None = None
        _plan_rows: list[dict] = []
        try:
            from app.modules.runbook_preconditions import read_inventory, unmet
            async with async_session() as db:
                async with savepoint(db):            # §17.1132 — optional read, swallowed on failure
                    # §17.1334 — `description` and the ORDER are part of this read, not
                    # an extra: `step_decomposition.already_split` (the guard that stops a
                    # step being split twice) looks for the `[Engine split of X — n of N]`
                    # stamp in a row's description, and these rows had none, so the guard
                    # could never fire. A consumer's field is this query's business.
                    # §17.1966 — and `depends_on`: a split's first child stands on no skipped step
                    _plan = (await db.execute(
                        text("SELECT node_key, title, description, status, completed_at, execution_order, "
                             "last_verification_reason, depends_on FROM dag_nodes WHERE job_id = :j "
                             "ORDER BY execution_order"),
                        {"j": job_id})).mappings().all()
            _plan_rows = [dict(r) for r in _plan]
            _inv = await read_inventory(spec)
            # §17.1401 — the addresses the engine already holds, so a literal IP maps to its guest
            if _inv is not None:
                from app.modules.runbook_preconditions import addresses_the_engine_holds
                _inv["addresses"] = addresses_the_engine_holds(
                    (_env or {}).get("substitutions"), _inv.get("names"))
        except Exception as exc:
            logger.warning("preconditions_failed job=%s node=%s err=%r",
                           job_id, run_node.get("node_key"), exc)
        # §17.1346 — and the SERVICES on the machines this step touches, measured
        # once: which guest each app lives in, its port, its user, its config, and
        # whether it rewrites that config itself. Every draft gets them as facts.
        _services: list = []
        # §17.1363 — one record of what this pause actually READ, and what it could
        # not. It travels into the facts (so the drafter is told not to invent a
        # value for a gap), into the frame (so the operator sees it beside
        # `refused`), and into the record (so the judge does not read silence as
        # proof). Six of §17.1352–1362b were a narrow reading asserted as a
        # complete one; this is the thing that makes the narrowness visible.
        from app.modules.measured import Reading
        _reading = Reading()
        if _inv is None:
            _reading.gap("the host's own inventory",
                         "`pct list` / `qm list` could not be read — no guest state, "
                         "no disks, no ISOs")
        else:
            _reading.note("the guests on the host",
                          f"{len((_inv or {}).get('cts') or {})} container(s), "
                          f"{len((_inv or {}).get('vms') or {})} VM(s)"
                          + (f"; NOT read: {', '.join((_inv or {}).get('unread'))}" if (_inv or {}).get("unread") else ""))   # §17.1575
        try:
            from app.modules import machine_truth as _mt0
            from app.modules import runbook_templates as _rt
            from app.modules import service_truth as _st
            _touch = sorted(_rt.guests_the_host_is_told_to_touch(run_node))
            _subj = _mt0.subject_guest(run_node, _inv)
            _cts = (_inv or {}).get("cts") or {}
            _vms = (_inv or {}).get("vms") or {}       # §17.1402 — VMs are measured too
            # §17.1356 — and the guest each service the step NAMES actually lives in.
            # Measuring only the subject guest is how ADD132 ("Make Radarr and Sonarr
            # actually drive qBittorrent") was measured in 103 alone: of the eleven
            # drafter prompts that followed, ONE carried `qbittorrent-nox` and none
            # carried its config path, so the draft said `systemctl restart
            # qbittorrent` against `/var/lib/qbittorrent/…` and the engine refused
            # its own block for facts it had never been given. One `ss -tlnp` per
            # running container finds them; no guest NAME would have (qBittorrent's
            # container is called `download-client`).
            _named = _st.names_in(run_node)
            _where = (await _st.guests_of_the_named_services(spec, _named, _cts, reading=_reading, vms=_vms,
                                                             guest_names=(_inv or {}).get("names"))
                      if _named else {})
            # the step's own guest first, then the guests its services are in
            _order = ([_subj] if _subj else []) + [_where[n] for n in _named if n in _where] + _touch
            # §17.1538 — a develop/CodeGen node ("Create CSS variables", "Restyle UI components")
            # names no guest, so the measurement above finds no service and the develop flow has no
            # host to deploy to — the code is generated and verified but the container is never
            # written (live: control-panel job ae721781, every CodeGen node, CT 111 untouched). For
            # a CodeGen node, also measure the JOB's deploy-target guest: the one the brief names
            # with a deploy/restart/rebuild verb. Prepended so it survives the [:4] cap, and
            # host_for (§17.1537) then resolves the build target among the measured services.
            if str((run_node or {}).get("tool") or "").strip().lower() in ("codegen", "code"):
                _bt = deploy_target_guest(str(_brief or ""))
                if _bt:
                    _order = [_bt] + _order
            _touch = list(dict.fromkeys(g for g in _order if g))
            for _g in _touch[:4]:
                _state = _cts.get(_g) or _vms.get(_g)
                if _state != "running" and _g:
                    _reading.gap(f"the services in guest {_g}",
                                 f"the step touches it and it is {_state or 'not a guest on this host'}")
                if _state == "running":
                    # `units` was always None: the inventory carries no unit list.
                    # The listeners on the guest and the names the step mentions are
                    # what `read_services` goes on.
                    _services += await _st.read_services(spec, _g, mentioned=_named,
                                                        reading=_reading, vm=_g in _vms and _g not in _cts) or []
            # §17.1591 — the engine's own deploys (Docker inside CT 107/108) are services the step may name
            _own = supervised_runs.engine_deployed_services(_named, _services, _inv, _env)
            if _own:
                _services += _own
                logger.info("services_from_engine_deploys job=%s names=%s", job_id, [s.name for s in _own])
        except Exception as exc:
            logger.warning("service_truth_failed job=%s err=%r", job_id, exc)
        # §17.1334 — a split's own numbering, and any sibling that states how many
        # capability steps there are, are reconciled against the plan BEFORE this
        # step is drafted: the draft reads the step's text, so a stale count is how
        # a capability the operator asked for goes missing with nothing refused.
        _split_fixed: list[str] = []
        try:
            from app.modules import step_decomposition as _sd0
            _parent_key = _sd0.parent_of(run_node)
            if _parent_key and _plan_rows:
                _split_fixed = await _sd0.reconcile_split(job_id, _plan_rows, _parent_key)
                if _split_fixed:
                    logger.warning("split_reconciled job=%s node=%s parent=%s did=%s",
                                   job_id, run_node.get("node_key"), _parent_key, _split_fixed)
                    if any(str(run_node.get("node_key")) in d for d in _split_fixed) and _depth < 6:
                        return await _pause_for_decision(job_id, _depth + 1)   # this step's own text changed
        except Exception as exc:
            logger.warning("split_reconcile_skipped job=%s err=%r", job_id, exc)
        # §17.1289 — and the guest the step is ABOUT is measured once, here,
        # before any draft: what the plan, the step text and the facts say is
        # reconciled against it below, not rediscovered one gate at a time.
        _truth = None
        try:
            from app.modules import machine_truth
            # §17.1333 — and where this engine itself sits on the operator's
            # network, measured from the machine it drives (one read per pause).
            _eaddr = await machine_truth.engine_address(spec)
            _gid = machine_truth.subject_guest(run_node, _inv)      # §17.1316 — by id, or by name against the inventory
            if _gid:
                # §17.3220 — and, when the step reaches the engine by its LAN name, whether the guest resolves it
                _truth = await machine_truth.read_guest_truth(spec, _gid, _inv, _plan_rows,
                                                              engine_name=machine_truth.engine_name_needed(run_node))
            if _truth is not None:
                _reading.absorb(getattr(_truth, "reads", {}) or {},
                                prefix=f"guest {getattr(_truth, 'gid', '?')} · ")
            elif _gid:
                _reading.gap(f"guest {_gid}", "the step is about it and it could not be read")
        except Exception as exc:
            logger.warning("machine_truth_failed job=%s node=%s err=%r", job_id, run_node.get("node_key"), exc)
            _reading.gap("the step's own guest", f"the measurement raised {type(exc).__name__}")
        # §17.1357 — the units the unit-name gate judges against: the subject guest's
        # list AND every unit the engine measured on the step's other guests. Live,
        # ADD132's draft said `systemctl is-active qbittorrent-nox.service` against
        # guest 105 -- correct, measured, LoadState=loaded -- and was refused with
        # "`qbittorrent-nox` is not a unit anything the engine holds names", because
        # 103's list does not have it. Computed ONCE: eight frame_run call sites read
        # it, and eight copies of an expression is how they drift (§17.854/975).
        _units = (_truth.units if _truth is not None else None)
        _units_by_guest: dict = {}
        try:
            from app.modules import service_truth as _st3
            _units_by_guest = _st3.measured_units_by_guest(_services)
            # the subject guest's own full list is better than the two or three
            # services measured in it, so it wins where both exist
            if _subj and _units:
                _units_by_guest[_subj] = list(dict.fromkeys(list(_units)
                                                            + _units_by_guest.get(_subj, [])))
        except Exception as exc:
            logger.warning("measured_units_failed job=%s err=%r", job_id, exc)
        # §17.1366 — a step that FAILED before is drafted with what failed and why.
        # ADD132 drafted seven times; the engine diagnosed the sixth failure
        # correctly in a 51 KB call ("send the full existing client object back
        # with PUT, so configContract and priority stay intact") and the next
        # drafter prompt, 17 KB, carried none of it -- `reset` NULLs the report,
        # having audited it first, so the knowledge was kept and never read.
        try:
            from app.modules import previous_attempt as _pa
            async with async_session() as _db_pa:
                _before = await _pa.carry_forward(_db_pa, job_id,
                                                  str(run_node.get("node_key") or ""),
                                                  reading=_reading)
            if _before:
                up_block = (up_block + "\n\n" + _before).strip()
                logger.info("previous_attempt_carried job=%s node=%s chars=%d",   # §17.2061
                            job_id, run_node.get("node_key"), len(_before))
        except Exception as exc:
            logger.warning("previous_attempt_skipped job=%s err=%r", job_id, exc)
        # §17.1694 — the *arr API shapes the step reads, so the draft uses the real field names
        try:
            from app.modules import arr_api_shapes as _aas
            _shapes = _aas.drafter_block(run_node)
            if _shapes:
                up_block = (up_block + "\n\n" + _shapes).strip()
        except Exception as exc:
            logger.warning("arr_api_shapes_skipped job=%s err=%r", job_id, exc)
        # §17.1611 — what earlier steps of this job read on the same guest (not only the declared upstream)
        try:
            from app.modules import guest_evidence as _ge
            async with async_session() as _db_ge:
                _ev = await _ge.earlier_reads(_db_ge, job_id, run_node, _inv)
            if _ev:
                up_block = (up_block + "\n\n" + _ev).strip()
                logger.info("guest_evidence_carried job=%s node=%s chars=%d", job_id, run_node.get("node_key"), len(_ev))
        except Exception as exc:
            logger.warning("guest_evidence_skipped job=%s err=%r", job_id, exc)
        # §17.1290 — the first draft comes from a template when one owns this shape (the truth says which)
        if _services or _reading:          # §17.1346 — facts, in place of prose
            from app.modules import service_truth as _st2
            up_block = (up_block + "\n\n" + _st2.table(_services, _reading)).strip()
        # §17.1644 — a fix step that runs "only if" named checks found failures, when every one of them passed, has
        # nothing to fix: recorded skipped from the plan's own record, before anything is drafted.
        if _depth < 6:
            from app.modules.conditional_steps import unmet_condition
            _unmet = unmet_condition(run_node, _plan_rows)
            if _unmet:
                from datetime import datetime as _dt, timezone as _tz
                _nk = run_node.get("node_key")
                async with async_session() as db:
                    _upd = await db.execute(
                        text("UPDATE dag_nodes SET status = 'skipped', output_text = :out, completed_at = NOW(), "
                             "updated_at = NOW(), last_verification_reason = :why, status_reason = :why "   # §17.2208
                             "WHERE job_id = :jid AND node_key = :nk AND status = 'pending'"),
                        {"jid": job_id, "nk": _nk, "out": "## Skipped — nothing to fix\n\n" + _unmet, "why": _unmet})
                    if _upd.rowcount:
                        await db.execute(
                            text("UPDATE jobs SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{decisions}', "
                                 "COALESCE(metadata->'decisions', '{}'::jsonb) || CAST(:patch AS jsonb)) WHERE id = :jid"),
                            {"jid": job_id, "patch": json.dumps({_nk: {"by": "engine", "at": _dt.now(_tz.utc).isoformat(),
                                                                       "result": "condition_unmet"}})})
                    await db.commit()
                if _upd.rowcount:
                    logger.warning("conditional_step_skipped job=%s node=%s why=%s", job_id, _nk, _unmet[:200])
                    return await _pause_for_decision(job_id, _depth + 1)
        # §17.1412 — a step that writes SOFTWARE in a measured service's directory is
        # DEVELOPED against the real files, not drafted as one blind shell block.
        from app.modules import develop
        # §17.1551 — a runner-write MCP node is not developed or drafted: its command IS the plan.
        # Render it into a ``## Run this`` runbook so frame_run offers it and the approved supervised
        # path mints the engine↔runner approval and runs it (it never ran deterministically — that
        # carried no approval). brief_full is the refined brief for ${brief.*} placeholders.
        _mcp_runbook = supervised_runs.mcp_write_runbook(run_node, upstream, brief_full)
        if _mcp_runbook is not None:
            _dev_host, _developed, runbook = None, False, _mcp_runbook
        else:
            try:
                # §17.1537 — pass the brief so a build node that names no host of its own deploys to the
                # job's single named build target (else its files are developed but never written out).
                _dev_host = develop.host_for(run_node, _services, brief=str(_brief or ""))
            except Exception as exc:
                logger.warning("develop_host_failed job=%s node=%s err=%r", job_id, run_node.get("node_key"), exc)
                _dev_host = None
            _developed = _dev_host is not None
            runbook = ""
            if not _developed:
                # §17.1641 — a check of a measured service's API calls the routes its own code registers, with the
                # login the engine holds; the model guessed both (T26: five made-up routes, no login, on a panel with 17)
                try:
                    from app.modules import api_route_check as _arc
                    _api_svc = _arc.checked_service(run_node, _services)
                    if _api_svc is not None:
                        _ws = await develop.read_workspace(spec, develop.Host(
                            guest=str(_api_svc.guest), vm=False, workdir=str(_api_svc.workdir).rstrip("/"),
                            unit=str(_api_svc.unit), name=str(_api_svc.name)))
                        _routes = _arc.registered_routes(_ws)
                        _reads: dict = {}
                        if _arc.asks_about_sections(run_node):
                            # §17.1651 — the page the service SERVES (its static dir is often a sibling of the unit's
                            # WorkingDirectory: /opt/control-panel-ui beside -backend), read so its sections are known
                            from app.modules import rehearsal as _rh
                            for _pg in develop.served_entries(_ws)[:3]:
                                if _pg not in _ws:
                                    _body = await _rh._cat(spec, str(_api_svc.guest), False, _pg)
                                    if _body:
                                        _ws[_pg] = _body
                            _reads = _arc.section_reads(_ws)
                        if _reads:          # §17.1651 — the page's sections: each route AND the fields it reads
                            runbook = _arc.sections_runbook(_api_svc, _reads,
                                                            _arc.login_for(_api_svc, (policy or {}).get("held_logins")))
                            logger.warning("api_section_check job=%s node=%s service=%s sections=%d", job_id,
                                           run_node.get("node_key"), _api_svc.name, len(_reads))
                        elif _routes:
                            runbook = _arc.runbook(_api_svc, _routes,
                                                   _arc.login_for(_api_svc, (policy or {}).get("held_logins")))
                            logger.warning("api_route_check job=%s node=%s service=%s routes=%d", job_id,
                                           run_node.get("node_key"), _api_svc.name, len(_routes))
                except Exception as exc:
                    logger.warning("api_route_check_skipped job=%s node=%s err=%r", job_id, run_node.get("node_key"), exc)
            if not _developed and not runbook:
                runbook = await supervised_runs.draft_runbook(run_node, _brief, up_block, spec=spec, environment=_env, truth=_truth, services=_services)
        # §17.1641 — a frame the engine composed as a check is final: no model redraft replaces it, and its run is the check
        from app.modules.api_route_check import run_is_the_check as _run_is_the_check
        _engine_check = _run_is_the_check(runbook)

        # §17.1409 — a step that promises a settings round trip is REHEARSED: its draft
        # runs against copies of the real files in the rehearsal sandbox before it is
        # offered. The copies are read once per pause; every redraft reuses them.
        from app.modules import rehearsal
        try:
            _rh_target = rehearsal.roundtrip_target(run_node, _services)
        except Exception as exc:
            logger.warning("rehearsal_target_failed job=%s node=%s err=%r", job_id, run_node.get("node_key"), exc)
            _rh_target = None
        _rh_seeds: list = []
        _rh_reports: dict = {}             # §17.1411 — runbook -> its rehearsal report, for scoring
        # §17.1417 — a developed step whose own check is a request to its service's route is rehearsed
        # too: the sandbox starts the service with the version's files and sends that request.
        # §17.1419 — every one of the step's own loopback checks, a read (ADD124's GET) as much as a write
        _rh_accept = (rehearsal.acceptance_requests(develop.own_checks(run_node))
                      if _developed and not _rh_target else [])

        async def _rehearse_or_nothing(rb: str, files: list) -> list[dict]:
            if not _rh_target and not _rh_accept:
                return []
            if not (rb or "").strip() and not files:
                # §17.1496 — a developed step's runbook is EMPTY until a version exists; the
                # first frame used to rehearse that nothing (a sandbox run, up to 41 reads,
                # and a "nothing serves that route" refusal about a version not yet drafted).
                return []
            try:
                if not _rh_seeds:
                    if _rh_target:
                        _rh_seeds.extend(await rehearsal.seeds_for(spec, _rh_target, _services))
                    elif _dev_host is not None:
                        _rh_seeds.extend({"path": p, "content": c}
                                         for p, c in (await develop.read_workspace(spec, _dev_host)).items())
                        _rh_seeds.extend(rehearsal.stand_in_keys(_services))
                report = await rehearsal.rehearse(supervised_runs.runbook_commands(rb), files, _rh_target, _rh_seeds,
                                                  known_units=[str(getattr(s, "unit", "")) for s in _services or []
                                                               if getattr(s, "unit", "")],
                                                  users=[{"user": s.user, "uid": s.uid, "group": s.group or s.user,
                                                          "gid": s.gid} for s in _services or []
                                                         if getattr(s, "user", "") and getattr(s, "uid", "")],
                                                  accept=_rh_accept)
                _rh_reports[rb] = report
                refused = rehearsal.refusal_from(report)
                _ran = bool(report) and not report.get("error")
                # §17.2061 — a passed rehearsal is routine (INFO); refused / could-not-run warns
                logger.log(logging.INFO if (_ran and not refused) else logging.WARNING,
                           "rehearsal_done job=%s node=%s outcome=%s seeds=%d secs=%s",
                           job_id, run_node.get("node_key"),
                           ("refused" if refused else "passed") if _ran else "could_not_run",
                           len(_rh_seeds), (report or {}).get("seconds"))
                return refused
            except Exception as exc:
                logger.warning("rehearsal_failed job=%s node=%s err=%r", job_id, run_node.get("node_key"), exc)
                return []

        async def _develop_the_step(host, empty_frame: dict) -> dict:
            """§17.1412 — rounds of: the model returns whole files -> the engine renders the
            delivery -> every gate, the machine and the rehearsal judge it -> the evidence
            and the best version go back to the model."""
            from app.modules import service_truth as _st_dev
            _nk_dev = str(run_node.get("node_key") or "")
            workspace = await develop.read_workspace(spec, host)
            # §17.1592 — the directory the backend SERVES joins the workspace (read, and writable), so a UI step can
            # read the page it is about and the page check can be derived
            host, _widened = develop.widen_to_served(host, workspace)
            if _widened:
                logger.info("develop_served_dirs_added job=%s node=%s dirs=%s", job_id, _nk_dev, _widened)
                workspace = await develop.read_workspace(spec, host)
            # §17.1592 — a proxy the service's own files name is a service in play, named by the step or not
            _ws_proxies = supervised_runs.engine_deployed_services(develop.proxies_in_workspace(workspace), _services, _inv, _env)
            if _ws_proxies:
                _services.extend(_ws_proxies)
                logger.info("services_from_engine_deploys_by_workspace job=%s node=%s names=%s", job_id, _nk_dev, [s.name for s in _ws_proxies])
            # §17.1582 — a check the step's text never named, read off the service's own routes
            _port = develop.service_port(host, _services)
            _derived = develop.derived_checks(run_node, host, workspace, _port)
            if not _derived:        # §17.1591 — say why, so an empty derivation is not a silent stuck
                logger.warning("develop_no_derived_check job=%s node=%s port=%r files=%d html=%d services=%s", job_id, _nk_dev, _port,
                               len(workspace), sum(1 for p in workspace if p.endswith((".html", ".htm"))),
                               [(str(getattr(s, "name", "")), str(getattr(s, "guest", "")), tuple(getattr(s, "ports", ()) or ())) for s in _services or []][:6])
            if _derived:
                logger.warning("develop_checks_derived job=%s node=%s checks=%s", job_id, _nk_dev, [c[-60:] for c in _derived])
            _no_check = develop.own_check_refusal(run_node, host, _derived)      # §17.1418 — no check, no run
            if _no_check:
                logger.warning("develop_no_own_check job=%s node=%s", job_id, _nk_dev)
                return {**empty_frame, "refused": list(empty_frame.get("refused") or []) + _no_check,
                        "suggested": "myself"}
            checks = develop.with_journal(develop.done_checks(run_node, host, _derived), host)   # §17.1586
            kit = develop.kit_for(host, workspace)            # §17.1413 — engine-owned building blocks
            # §17.1426/§17.1427 — the runner's own secrets file AND the engine's encrypted store (`held`): the
            # operator's PANEL_PASSWORD went to the store, and reading `secrets` alone never offered it
            creds = develop.credentials_for(_services, list((policy or {}).get("secrets") or [])
                                            + list((policy or {}).get("held") or []), run_node, inventory=_inv)   # §17.1587
            # §17.1583 — a credential the workspace carries in the clear travels to the model as its mark
            _ws_raw = dict(workspace)
            workspace, _marked, creds = develop.mark_held_credentials(
                workspace, creds, list((policy or {}).get("secrets") or []) + list((policy or {}).get("held") or []))
            _marked_paths = sorted(p for p in workspace if workspace.get(p) != _ws_raw.get(p))
            # §17.1587 — a marked name the step never named still gets the machine's own read when the engine has one
            for _n in _marked:
                if creds.get(_n) == develop.RUNNER_HELD:
                    creds[_n] = develop.machine_read_for(_n, _services, _inv) or develop.RUNNER_HELD
            if _marked:
                logger.warning("develop_credentials_marked job=%s node=%s names=%s paths=%s", job_id, _nk_dev, _marked, _marked_paths)
            kit_text = (develop.kit_doc(host, kit) + "\n\n" + develop.credentials_doc(creds, _services)).strip()
            facts = _st_dev.table(_services, _reading)
            _edoc = develop.engine_doc(run_node, _truth, _plan_rows)   # §17.1418 — the engine's own address; §17.3220 measured
            if _edoc:
                facts = f"{facts}\n\n{_edoc}"
            if develop.machines_doc(spec):                      # §17.1598 — and where the Proxmox host is
                facts = f"{facts}\n\n{develop.machines_doc(spec)}"
            # §17.1598 — the addresses the engine measured: never probed, never refused
            from app.modules import lan_presence as _lan_presence   # §17.3165 — the host's address today
            _held_addrs = ([str(getattr(s, "address", "") or "") for s in _services or []]
                           + [develop.host_address(spec), _eaddr, _lan_presence.current_address()]
                           + [a for v in ((_inv or {}).get("addresses") or {}).values() for a in v])
            _addr_probes: dict = {}
            _served = develop.served_entries(workspace)                # §17.1546 — what the browser actually gets
            _served_doc = develop.served_files_doc(_served)
            if _served_doc:
                facts = f"{facts}\n\n{_served_doc}"
                logger.info("develop_served job=%s node=%s served=%s", job_id, _nk_dev, ",".join(_served)[:300])
            status = await develop.read_status(spec, _services)       # §17.1422 — what each probed path answers
            apis = await develop.read_apis(spec, _services, status)   # §17.1416 — what the called APIs hold now
            if apis:
                facts = f"{facts}\n\n{apis}"
                logger.info("develop_apis job=%s node=%s %s", job_id, _nk_dev, " | ".join(apis.splitlines()[1:])[:600])
            best = None                            # (score, frame, files)
            current: dict | None = None
            evidence = ""
            for round_no in range(1, develop.ROUNDS + 1):
                files, summary = await develop.propose(
                    develop.build_prompt(run_node, host, facts, workspace, current, evidence, round_no, kit_text,
                                         develop.test_contract(_rh_target)))
                if not files:
                    evidence = f"- {summary}"
                    logger.warning("develop_no_files job=%s node=%s round=%d why=%s", job_id, _nk_dev, round_no, summary)
                    continue
                outside = [p for p in files if not develop.allowed_path(p, host, run_node)]
                if outside:
                    current, evidence = files, (f"- these paths are outside {host.workdir} and every directory the "
                                                f"step names, so the engine will not write them: {', '.join(outside)}")
                    logger.warning("develop_paths_refused job=%s node=%s round=%d paths=%s", job_id, _nk_dev, round_no, outside)
                    continue
                # the kit is the engine's: delivered with every version, never the model's to rewrite
                files = {p: c for p, c in files.items() if p not in kit}
                # §17.1588 — a mark the MODEL wrote for a held name the step never named: resolved here, not failed at
                # delivery ("the engine cannot read RADARR_API_KEY on any machine" — live T5, with Radarr's read in hand)
                for _n in develop.marks_in(files):
                    if _n not in creds:
                        _held_names = list((policy or {}).get("secrets") or []) + list((policy or {}).get("held") or [])
                        _r = develop.machine_read_for(_n, _services, _inv) or (develop.RUNNER_HELD if _n in _held_names else "")
                        if _r:
                            creds[_n] = _r
                            logger.warning("develop_mark_resolved job=%s node=%s name=%s via=%s", job_id, _nk_dev, _n, "machine" if _r != develop.RUNNER_HELD else "runner")
                # §17.1587 — the files that hold a copy of a held credential are delivered with the live value
                files, _refreshed = develop.refresh_credential_copies(files, workspace, _marked_paths, host, run_node)
                if _refreshed:
                    logger.warning("develop_credential_copies_refreshed job=%s node=%s paths=%s", job_id, _nk_dev, _refreshed)
                # §17.1590 — a config named after a measured service that points it elsewhere is delivered with the measured address
                files, _readdr = develop.refresh_address_copies(files, workspace, _services, host, run_node)
                if _readdr:
                    logger.warning("develop_address_copies_refreshed job=%s node=%s paths=%s", job_id, _nk_dev, _readdr)
                # §17.1584 — the routes the CHANGED files define are this delivery's feature; the word-derived
                # permit (§17.1582) stands in only when they define none (a UI file)
                _own = develop.derived_from_files(host, files, _port) if _derived else []
                _checks = develop.with_journal(develop.done_checks(run_node, host, _own), host) if _own else checks
                rb = develop.render_delivery(run_node, host, {**files, **kit}, _checks,
                                             develop.acceptance_checks(run_node), creds)
                fr = await asyncio.to_thread(supervised_runs.frame_run, run_node, rb, spec, policy, env=_env,
                                               preconditions=await _pre_for(rb), upstream=up_block,
                                               units=_units, units_by_guest=_units_by_guest, reading=_reading,
                                               inventory=_inv, engine_address=_eaddr, services=_services)
                # §17.1596 — the paths THIS version calls on an engine-deployed proxy are probed too, so a 404 is caught here
                status = await develop.probe_called_paths(spec, files, _services, status)
                _dead = (develop.stale_service_addresses(files, _services)   # §17.1590
                         + develop.timeouts_shorter_than_measured(files, status)   # §17.1594
                         + develop.calls_a_dead_path(files, status)         # §17.1422
                         + develop.values_put_into_html_attributes(files)   # §17.1424
                         + develop.a_secret_written_in_the_clear(files, creds)   # §17.1427
                         + develop.blocks_the_event_loop(files, workspace, host, kit)   # §17.1598
                         + develop.page_reads_what_no_route_returns(files, workspace)   # §17.1599
                         + develop.writes_a_secret_file(files)                          # §17.1603c
                         + await develop.addresses_that_do_not_answer(spec, files, workspace, host, _held_addrs,
                                                                      kit, _addr_probes)   # §17.1598
                         + develop.restyle_missed_the_served_file(run_node, files, _served, workspace))  # §17.1546
                if _dead:
                    fr = {**fr, "refused": list(fr.get("refused") or []) + _dead, "suggested": "myself"}
                sc = develop.score(fr, _rh_reports.get(rb))
                logger.warning("develop_round job=%s node=%s round=%d files=%d score=%s best=%s why=%r",
                               job_id, _nk_dev, round_no, len(files), sc, best[0] if best else None,
                               develop.evidence_of(fr)[:400])
                if best is None or sc <= best[0]:          # a tie goes to the newer version
                    best = (sc, fr, files)
                if sc == 0:
                    break
                # §17.1583 — the same refusal twice running is a round the model cannot change (live, T4: eight
                # rounds, each refused for the ENGINE'S OWN held-login check — `IFS= read` on the verify channel —
                # a shape no file of the model's touches). Nothing new to show it: stop, and park with the reason.
                _this_ev = develop.evidence_of(fr)
                if develop.stalled(evidence, _this_ev):
                    logger.warning("develop_rounds_stalled job=%s node=%s round=%d why=%r", job_id, _nk_dev, round_no, _this_ev[:300])
                    break
                current, evidence = best[2], develop.evidence_of(best[1])
            if best is None:
                logger.warning("develop_gave_nothing job=%s node=%s why=%s", job_id, _nk_dev, evidence[:300])
                # §17.1496 — the frame says WHY there is nothing to run; it used to park with
                # no commands and no refusal, the reasons living only in these log lines.
                empty_frame["refused"] = list(empty_frame.get("refused") or []) + develop.nothing_refusal(evidence)
                return empty_frame
            logger.info("develop_done job=%s node=%s score=%s", job_id, _nk_dev, best[0])
            return best[1]

        async def _pre_for(rb: str) -> list[dict]:
            # §17.1359 — a TypeError here is a PROGRAMMING error, not a machine the
            # engine could not read, and `except Exception` turned one into "no
            # contradictions". `services=` was added to this call in §17.1346 and
            # never to `unmet`'s signature, so every frame for a day came back with
            # an empty `preconditions` list and ONE swallowed warning:
            #   preconditions_failed … err=TypeError("unmet() got an unexpected
            #   keyword argument 'services'")
            # That silently disabled the whole machine-contradiction layer -- the
            # stopped guest, the VM-vs-container tool, the missing ssh key, the
            # measured address, the resolver, §17.1343's section rule and §17.1353's
            # inert edit. It is re-raised so it can never be mistaken for blindness.
            _f = supervised_runs.file_writes(rb) if (policy or {}).get("can_write_files") else []
            _args = dict(plan=_plan_rows, files=_f, node=run_node, inventory=_inv,
                         truth=_truth, services=_services,
                         verify=supervised_runs.verify_commands(rb), reading=_reading)
            try:
                _pre = await unmet(supervised_runs.runbook_commands(rb), spec, **_args)
                # §17.1409 — only a draft nothing else refused is worth a rehearsal
                return _pre or await _rehearse_or_nothing(rb, _f or supervised_runs.file_writes(rb))
            except TypeError as exc:
                if "unmet()" in str(exc):
                    logger.error("preconditions_signature_mismatch job=%s node=%s err=%r",
                                 job_id, run_node.get("node_key"), exc)
                    raise
                logger.warning("preconditions_failed job=%s node=%s err=%r",
                               job_id, run_node.get("node_key"), exc)
                return []
            except Exception as exc:
                # §17.1363 — the layer not running is a GAP, not "nothing
                # contradicts this block". §17.1359 made the signature mismatch
                # loud; this makes every other failure visible in the frame.
                logger.warning("preconditions_failed job=%s node=%s err=%r",
                               job_id, run_node.get("node_key"), exc)
                _reading.gap("what the machine contradicts",
                             f"the precondition layer raised {type(exc).__name__} and judged nothing")
                return []
        frame = await asyncio.to_thread(supervised_runs.frame_run, run_node, runbook, spec, policy, env=_env,
                                          preconditions=await _pre_for(runbook), upstream=up_block, units=_units, units_by_guest=_units_by_guest, reading=_reading, inventory=_inv,
                                                    engine_address=_eaddr, services=_services)
        if _developed and _dev_host is not None:
            frame = await _develop_the_step(_dev_host, frame)
        # §17.1289 — reconcile the record from the measurement: a durable fact
        # about the machine goes to the ledger; a finished step whose effect
        # the machine does not show is reopened (no cascade) unless a pending
        # step already covers it. What was done is said on the frame.
        if _split_fixed:                 # §17.1334 — said on the frame, like every other correction
            frame["engine_fixed"] = list(frame.get("engine_fixed") or []) + \
                [f"the split of {_parent_key}: {d}" for d in _split_fixed]
        if _truth is not None:
            try:
                _needs = machine_truth.step_needs(run_node, frame.get("commands") or [], frame.get("files") or [], gid=_gid)
                _did = await machine_truth.reconcile_from_truth(job_id, run_node, _truth, _needs, _plan_rows)
                if _did:
                    frame["engine_fixed"] = list(frame.get("engine_fixed") or []) + [f"measured {_truth.kind or 'guest'} {_truth.gid}: {d}" for d in _did]
                    logger.warning("machine_truth_reconciled job=%s node=%s did=%s", job_id, run_node.get("node_key"), _did)
                    # §17.1309 — a reopened step this one now waits for is asked about FIRST:
                    # this frame would park a step whose guest the reopened one starts.
                    if any(" now waits for " in d for d in _did) and _depth < 6:     # §17.1309 reopen, §17.1313 insert
                        logger.warning("decision_pause_restart_after_reopen job=%s node=%s did=%s", job_id, run_node.get("node_key"), _did)
                        return await _pause_for_decision(job_id, _depth + 1)
            except Exception as exc:
                logger.warning("machine_truth_reconcile_failed job=%s node=%s err=%r", job_id, run_node.get("node_key"), exc)
        # §17.1288n — the gate just contradicted the step's own text about how
        # its guest is reached ("no way in … done at the console"); the text is
        # the engine's earlier judgment, so the engine corrects it -- appended,
        # with the pre-image in dag_node_edits -- and every draft from here,
        # this chain's and every later reask's, starts from the corrected spec.
        _corr = supervised_runs.step_text_correction(run_node, frame, env=_env)
        if _corr:
            _before = str(run_node.get("description") or "")
            run_node["description"] = _before.rstrip() + "\n\n" + _corr
            try:
                from app.modules import node_editor
                async with async_session() as db:
                    async with savepoint(db):            # §17.1132 — optional work, its own SAVEPOINT
                        _ed = await node_editor.edit_node(job_id, str(run_node.get("node_key") or ""),
                                                          {"description": run_node["description"]},
                                                          edited_by="engine:§17.1288n", db=db)
                    await db.commit()
                logger.warning("step_text_reconciled job=%s node=%s persisted=%s", job_id,
                               run_node.get("node_key"), _ed.get("status") == "ok")
            except Exception as exc:
                logger.warning("step_text_reconcile_failed job=%s node=%s err=%r",
                               job_id, run_node.get("node_key"), exc)
        # §17.1196 — the engine wrote a block its OWN gate refuses, and handed
        # the operator the dead end: "the runner is active but the run button is
        # greyed out?? how do we continue?" A SHAPE refusal is the engine's
        # mistake, not a decision for anyone — `for i in $(seq 1 12)` is a form
        # the channel cannot carry however much is allowed. Redraft once with
        # the refusal quoted back, the way a compiler error feeds the next
        # attempt, and only ask when the second try is still not runnable.
        fix = supervised_runs.shape_retry_note(frame)
        if fix and not _developed:          # §17.1412 — a developed frame is not redrafted
            logger.warning("supervised_run_redraft job=%s node=%s refusals=%s", job_id,
                           run_node.get("node_key"), "; ".join(r["why"] for r in frame["refused"])[:200])
            retry = await supervised_runs.draft_runbook(run_node, _brief, up_block, retry_note=fix, spec=spec, environment=_env, truth=_truth, services=_services)
            if retry:
                second = await asyncio.to_thread(supervised_runs.frame_run, run_node, retry, spec, policy, env=_env,
                                                   preconditions=await _pre_for(retry), upstream=up_block, units=_units, units_by_guest=_units_by_guest, reading=_reading, inventory=_inv,
                                                    engine_address=_eaddr, services=_services)
                if second["commands"] and not second["refused"]:
                    logger.info("supervised_run_redraft_clean job=%s node=%s commands=%d",
                                job_id, run_node.get("node_key"), len(second["commands"]))
                    frame = second
                else:
                    # §17.1381 — PROGRESS IS NOT A REASON TO STOP. This branch
                    # used to split: a redraft with FEWER refusals became the
                    # frame and the chain ended there, while one with no progress
                    # went on to a third and fourth draft. So the drafter was cut
                    # off exactly when it was improving. MEASURED over every
                    # retained log (1,794 `supervised_run_*` events, 91
                    # redrafts): 29 came back clean, 40 were rejected and could
                    # try again, and 22 went straight to park on this branch --
                    # SEVEN of them ADD132, half of that step's fourteen drafts,
                    # each one a draft the engine knew how to correct and an
                    # operator cycle spent instead. Live, the seventh: the draft
                    # had every lesson of §17.1343-1379 right and carried no
                    # Verify section, which is a refusal the drafter can act on.
                    # The better draft is still the frame; it is just no longer
                    # the end of the chain, which stays bounded at four drafts.
                    # The first draft is kept by name: once `frame` becomes the
                    # better draft below, "what came before" is no longer `frame`,
                    # and the retry note needs the draft this one IMPROVED ON.
                    _first = frame
                    _closer = bool(second["commands"]) and len(second["refused"]) < len(frame["refused"])
                    k1, k2 = supervised_runs.refusal_kinds(_first), supervised_runs.refusal_kinds(second)
                    if _closer:
                        logger.warning("supervised_run_redraft_closer job=%s node=%s was=%d now=%d refusals=%s",
                                       job_id, run_node.get("node_key"), len(frame["refused"]),
                                       len(second["refused"]),
                                       "; ".join(r["why"] for r in second.get("refused") or [])[:800])
                        frame = second                        # the better of the two, and we go on
                    else:
                        # §17.1277 — the rejected redraft's reasons, in full: they are
                        # otherwise invisible (the frame keeps the first draft).
                        logger.warning("supervised_run_redraft_rejected job=%s node=%s refusals=%s", job_id,
                                       run_node.get("node_key"),
                                       "; ".join(r["why"] for r in second.get("refused") or [])[:800])
                    # A redraft refused for something DIFFERENT fixed what it was
                    # shown and broke what the first draft had right (live: draft 1
                    # hang-safe + unbatched, draft 2 batched + not hang-safe). That
                    # is progress, not a loop -- one more try, told both. Bounded
                    # here: a third refusal parks on the best frame we have.
                    # §17.1288e — and a redraft refused for EXACTLY the same kinds
                    # followed the step text over the refusal (live: "done at the
                    # console" twice). One more, told the note outranks the text.
                    # Still bounded: the third draft is the last either way.
                    if supervised_runs.redraft_again(_first, second):
                        fix2 = supervised_runs.shape_retry_note(second, previous=_first, repeated=(k2 == k1))
                        if fix2:
                            logger.warning("supervised_run_redraft_again job=%s node=%s first=%s second=%s same=%s",
                                           job_id, run_node.get("node_key"), sorted(k1), sorted(k2), k2 == k1)
                            again = await supervised_runs.draft_runbook(run_node, _brief, up_block, retry_note=fix2,
                                                                        spec=spec, environment=_env, truth=_truth, services=_services)
                            if again:
                                third = await asyncio.to_thread(supervised_runs.frame_run, run_node, again, spec, policy, env=_env,
                                                                  preconditions=await _pre_for(again), upstream=up_block, units=_units, units_by_guest=_units_by_guest, reading=_reading, inventory=_inv,
                                                    engine_address=_eaddr, services=_services)
                                if third["commands"] and not third["refused"]:
                                    logger.info("supervised_run_redraft_again_clean job=%s node=%s commands=%d",
                                                job_id, run_node.get("node_key"), len(third["commands"]))
                                    frame = third
                                elif third["commands"] and len(third["refused"]) < min(len(frame["refused"]),
                                                                                       len(second["refused"])):
                                    frame = third                 # closer than either; show the best
                                else:
                                    logger.warning("supervised_run_redraft_again_rejected job=%s node=%s refusals=%s",
                                                   job_id, run_node.get("node_key"),
                                                   "; ".join(r["why"] for r in third.get("refused") or [])[:800])
                                    # §17.1288i — three drafts, each fixing what it was told and
                                    # refused for something NEW, is a ladder with one rung left,
                                    # not a loop: live, draft 3 of ADD82 satisfied every shape
                                    # rule and was refused only because VM 106 is stopped. One
                                    # last draft, told everything; then the best frame by
                                    # refusals, a later draft winning a tie (it has every note).
                                    k3 = supervised_runs.refusal_kinds(third)
                                    if (third["commands"] or third.get("files")) and k3 and not (k3 & (k1 | k2)):
                                        fix3 = supervised_runs.shape_retry_note(third, previous=second)
                                        if fix3:
                                            logger.warning("supervised_run_redraft_last job=%s node=%s third=%s",
                                                           job_id, run_node.get("node_key"), sorted(k3))
                                            last = await supervised_runs.draft_runbook(run_node, _brief, up_block,
                                                                                       retry_note=fix3, spec=spec,
                                                                                       environment=_env, truth=_truth, services=_services)
                                            if last:
                                                fourth = await asyncio.to_thread(supervised_runs.frame_run, run_node, last, spec, policy, env=_env,
                                                                                   preconditions=await _pre_for(last), upstream=up_block, units=_units, units_by_guest=_units_by_guest, reading=_reading, inventory=_inv,
                                                    engine_address=_eaddr, services=_services)
                                                if fourth["commands"] and not fourth["refused"]:
                                                    logger.info("supervised_run_redraft_last_clean job=%s node=%s commands=%d",
                                                                job_id, run_node.get("node_key"), len(fourth["commands"]))
                                                    frame = fourth
                                                else:
                                                    logger.warning("supervised_run_redraft_last_rejected job=%s node=%s refusals=%s",
                                                                   job_id, run_node.get("node_key"),
                                                                   "; ".join(r["why"] for r in fourth.get("refused") or [])[:800])
                                                    cands = [f for f in (fourth, third, second, frame) if f.get("commands")]
                                                    frame = min(cands, key=lambda f: len(f.get("refused") or []))
                                    elif third["commands"] and len(third["refused"]) <= len(frame["refused"]) and not (k3 & k1):
                                        frame = third             # a tie, but it fixed what the first was refused for
        # §17.1411 — a draft refused ONLY by the rehearsal climbs from its best attempt.
        # Live, 2026-10-07: three reask rounds of ADD122 went "122 -> 122, only the
        # header lost", then a missing directory, then a Python crash. The chain above
        # ranks by refusal COUNT (always one here), stops once the refusal KIND repeats
        # (always the rehearsal's), and never shows a draft its predecessor -- so the
        # near-miss was discarded every round. Here each repair is shown the best draft
        # so far VERBATIM with its evidence, ranked by the evidence itself, and the best
        # is kept on the job so the next pause resumes from it.
        def _rehearsal_only(fr: dict) -> bool:
            refs = fr.get("refused") or []
            return bool(refs) and all(rehearsal.MARK in str(r.get("why") or "") for r in refs)

        def _full_runbook(fr: dict) -> str:
            # `frame["runbook"]` is DISPLAY text (cut at 12 000 chars with a note); the
            # rehearsed drafts are kept whole -- find the one this frame was rendered from
            for _rb0 in _rh_reports:
                if str(fr.get("runbook") or "").endswith(supervised_runs._runbook_for_display(_rb0, fr.get("commands") or [])):   # §17.1577 — or follows the engine's block
                    return _rb0
            return str(fr.get("runbook") or "")

        if _rh_target and _rehearsal_only(frame) and not _developed:
            _nk = str(run_node.get("node_key") or "")
            _rb_full = _full_runbook(frame)
            _best = {"frame": frame, "runbook": _rb_full, "score": rehearsal.score(_rh_reports.get(_rb_full)),
                     "why": "; ".join(str(r.get("why") or "") for r in frame["refused"])}
            try:
                async with async_session() as _db:
                    _kept = await rehearsal.best_so_far(_db, job_id, _nk)
                if _kept and int(_kept.get("score", 10_000)) < _best["score"]:
                    _best.update({"frame": None, "runbook": _kept["runbook"], "score": int(_kept["score"]),
                                  "why": str(_kept.get("why") or "")})
                    # §17.1411d — re-rehearse what was kept, so its evidence is TODAY's sandbox
                    # speaking. Live: a best kept before §17.1411c carried no express.json() note,
                    # and every repair was shown that stale evidence.
                    _fresh = await _rehearse_or_nothing(_best["runbook"],
                                                        supervised_runs.file_writes(_best["runbook"]))
                    if _fresh:
                        _best["why"] = "; ".join(str(r.get("why") or "") for r in _fresh)
                        _best["score"] = rehearsal.score(_rh_reports.get(_best["runbook"]))
                    logger.warning("rehearsal_resume job=%s node=%s score=%s", job_id, _nk, _best["score"])
            except Exception as exc:
                logger.warning("rehearsal_best_unreadable job=%s node=%s err=%r", job_id, _nk, exc)
            for _attempt in range(rehearsal.REPAIRS):
                _rb = await supervised_runs.draft_runbook(
                    run_node, _brief, up_block, retry_note=rehearsal.repair_note(_best["runbook"], _best["why"]),
                    spec=spec, environment=_env, truth=_truth, services=_services)
                if not _rb:
                    continue
                _fr = await asyncio.to_thread(supervised_runs.frame_run, run_node, _rb, spec, policy, env=_env,
                                                preconditions=await _pre_for(_rb), upstream=up_block,
                                                units=_units, units_by_guest=_units_by_guest, reading=_reading,
                                                inventory=_inv, engine_address=_eaddr, services=_services)
                if _fr["commands"] and not _fr["refused"]:
                    logger.info("rehearsal_repair_clean job=%s node=%s attempt=%d", job_id, _nk, _attempt + 1)
                    frame, _best = _fr, None
                    break
                _sc = rehearsal.score(_rh_reports.get(_rb)) if _rehearsal_only(_fr) else 20_000
                logger.warning("rehearsal_repair job=%s node=%s attempt=%d score=%s best=%s",
                               job_id, _nk, _attempt + 1, _sc, _best["score"])
                # §17.1411d — a TIE goes to the newer attempt: it carries the newest evidence
                # (live: five repairs tied at 3330 and the note never advanced past the stale one)
                if _sc <= _best["score"]:
                    _best = {"frame": _fr, "runbook": _rb, "score": _sc,
                             "why": "; ".join(str(r.get("why") or "") for r in _fr["refused"])}
            try:
                async with async_session() as _db:
                    await rehearsal.remember_best(
                        _db, job_id, _nk,
                        None if _best is None else {"runbook": _best["runbook"], "score": _best["score"],
                                                    "why": _best["why"][:3000]})
            except Exception as exc:
                logger.warning("rehearsal_best_unwritable job=%s node=%s err=%r", job_id, _nk, exc)
            if _best is not None and _best.get("frame") is not None:
                frame = _best["frame"]        # the closest attempt is what the operator is shown

        # §17.1227 — a draft with NOTHING to run is the worst outcome of all, and
        # neither trigger above catches it: the shape pass needs a refusal (there
        # is none — there is nothing to refuse) and the coverage pass only
        # replaces a draft with a complete one. Name the remedy — usually the
        # HTTP API the draft's own Verify section is already calling.
        if not frame.get("commands") and not _developed:
            try:
                _nc = supervised_runs.no_commands_retry_note(
                    " ".join(str(run_node.get(k) or "") for k in ("description", "prompt_template", "title")),
                    runbook)
                if _nc:
                    logger.warning("supervised_run_no_commands_redraft job=%s node=%s runbook_chars=%d",
                                   job_id, run_node.get("node_key"), len(runbook or ""))
                    _api = await supervised_runs.draft_runbook(run_node, _brief, up_block, retry_note=_nc, spec=spec, environment=_env, truth=_truth, services=_services)
                    if _api:
                        _apif = await asyncio.to_thread(supervised_runs.frame_run, run_node, _api, spec, policy, env=_env,
                                                          preconditions=await _pre_for(_api), upstream=up_block, units=_units, units_by_guest=_units_by_guest, reading=_reading, inventory=_inv,
                                                    engine_address=_eaddr, services=_services)
                        # §17.1211's lesson: only ever trade UP. An empty frame
                        # must never replace an empty frame's better sibling.
                        if _apif.get("commands"):
                            frame = _apif
                            logger.info("supervised_run_no_commands_redraft_clean job=%s node=%s commands=%d refused=%d",
                                        job_id, run_node.get("node_key"),
                                        len(_apif["commands"]), len(_apif.get("refused") or []))
            except Exception as exc:
                logger.warning("no_commands_redraft_failed job=%s node=%s err=%r", job_id,
                               run_node.get("node_key"), exc)
        # §17.1265 — and can the step be CHECKED? A draft whose Verify section
        # the channel cannot run is approved with nothing judging it: live,
        # ADD115 parked with three correct checks and `verify: []`, because each
        # was one 227-character line with a `$(...)` in it. The run commands are
        # kept; only the checks are redrawn.
        try:
            # §17.1269 — and only when the block can run at all. A frame already
            # carrying a shape refusal has a bigger problem than its checks, and
            # redrafting for the checks swapped a correct budget refusal for a
            # draft of invalid Python: two unrunnable frames, the second one less
            # informative. The refusal path above owns that case.
            _nv = "" if (frame.get("expects") or frame.get("refused") or _developed) else supervised_runs.verify_not_runnable(runbook)   # §17.1577
            if _nv:
                logger.warning("supervised_run_verify_redraft job=%s node=%s verify=%d",
                               job_id, run_node.get("node_key"), len(frame.get("verify") or []))
                _vb = await supervised_runs.draft_runbook(run_node, _brief, up_block,
                                                         retry_note=_nv, spec=spec, environment=_env, truth=_truth, services=_services)
                if _vb:
                    _vf = await asyncio.to_thread(supervised_runs.frame_run, run_node, _vb, spec, policy, env=_env,
                                                   preconditions=await _pre_for(_vb), upstream=up_block, units=_units, units_by_guest=_units_by_guest, reading=_reading, inventory=_inv,
                                                    engine_address=_eaddr, services=_services)
                    # §17.1211's rule — only ever trade UP: the redraft must keep
                    # the commands AND actually gain a runnable check.
                    # §17.1269 — never trade a runnable block for a refused one.
                    if _vf.get("commands") and _vf.get("verify") and not _vf.get("refused"):
                        frame = _vf
                        logger.info("supervised_run_verify_redraft_clean job=%s node=%s commands=%d verify=%d",
                                    job_id, run_node.get("node_key"),
                                    len(_vf["commands"]), len(_vf["verify"]))
        except Exception as exc:
            logger.warning("verify_check_failed job=%s node=%s err=%r", job_id,
                           run_node.get("node_key"), exc)
        # §17.1254 — and does the block CHANGE anything? A draft of pure reads
        # for a step that must change something would be approved, run cleanly
        # and mark the step done having done nothing.
        try:
            # §17.1577 — a frame a capability drafted (`expects`, §17.1570g) is the engine's own shape: never redrafted by the model
            _ro = "" if (_developed or frame.get("expects") or _engine_check) else supervised_runs.all_reads_for_a_changing_step(frame.get("commands") or [], run_node)
            if _ro:
                logger.warning("supervised_run_all_reads_redraft job=%s node=%s commands=%d",
                               job_id, run_node.get("node_key"), len(frame.get("commands") or []))
                _wr = await supervised_runs.draft_runbook(run_node, _brief, up_block,
                                                          retry_note=_ro, spec=spec, environment=_env, truth=_truth, services=_services)
                if _wr:
                    _wrf = await asyncio.to_thread(supervised_runs.frame_run, run_node, _wr, spec, policy, env=_env,
                                                     preconditions=await _pre_for(_wr), upstream=up_block, units=_units, units_by_guest=_units_by_guest, reading=_reading, inventory=_inv,
                                                    engine_address=_eaddr, services=_services)
                    # only trade UP: a redraft that still only reads is no better
                    if _wrf.get("commands") and not supervised_runs.all_reads_for_a_changing_step(
                            _wrf["commands"], run_node):
                        frame = _wrf
                        logger.info("supervised_run_all_reads_redraft_clean job=%s node=%s commands=%d",
                                    job_id, run_node.get("node_key"), len(_wrf["commands"]))
        except Exception as exc:
            logger.warning("all_reads_check_failed job=%s node=%s err=%r", job_id,
                           run_node.get("node_key"), exc)
        # §17.1215 — and does the block actually DO the step? The gate judges
        # shape and §17.1213 judges the machine; neither notices a draft that
        # quietly leaves out what the step spelled out. One redraft with the
        # omissions quoted back, the same move §17.1196 makes for a refusal.
        try:
            from app.modules.runbook_coverage import coverage_retry_note, uncovered
            _step_text = " ".join(str(run_node.get(k) or "") for k in
                                  ("description", "prompt_template", "title"))
            _missing = [] if (_developed or frame.get("expects") or _engine_check) else uncovered(_step_text, frame.get("commands") or [], frame.get("files") or [])   # §17.1577
            if _missing:
                logger.warning("runbook_coverage_redraft job=%s node=%s missing=%s", job_id,
                               run_node.get("node_key"), "; ".join(_missing)[:200])
                _again = await supervised_runs.draft_runbook(
                    run_node, _brief, up_block, retry_note=coverage_retry_note(_missing), spec=spec, environment=_env, truth=_truth, services=_services)
                if _again:
                    _third = await asyncio.to_thread(supervised_runs.frame_run, run_node, _again, spec, policy,
                                                       env=_env, preconditions=await _pre_for(_again), upstream=up_block, units=_units, units_by_guest=_units_by_guest, reading=_reading, inventory=_inv,
                                                    engine_address=_eaddr, services=_services)
                    # §17.1211's lesson in miniature: never replace a working
                    # block with an empty one.
                    # §17.1287 — and never a RUNNABLE block for a refused one: live, this
                    # swapped a clean six-command ssh script for the refused host-side
                    # block because the latter "covered" the step's quoted commands.
                    _no_worse = len(_third.get("refused") or []) <= len(frame.get("refused") or [])
                    if _third.get("commands") and not uncovered(_step_text, _third["commands"], _third.get("files") or []) and _no_worse:
                        frame = _third
                        logger.info("runbook_coverage_redraft_clean job=%s node=%s", job_id,
                                    run_node.get("node_key"))
        except Exception as exc:
            logger.warning("runbook_coverage_failed job=%s node=%s err=%r", job_id,
                           run_node.get("node_key"), exc)
        # §17.1212 — anything the machine itself can answer, read rather than
        # ask. Runs after the redraft so it fills the commands actually parked.
        if frame.get("inputs"):
            try:
                from app.modules.runbook_discovery import discover_inputs
                frame["inputs"] = await discover_inputs(
                    frame["inputs"], frame.get("commands") or [], spec)
            except Exception as exc:
                logger.warning("runbook_discovery_failed job=%s node=%s err=%r",
                               job_id, run_node.get("node_key"), exc)
        # §17.1302 — is the step ALREADY done? Read its own verify checks off the
        # machine first; when every one confirms the goal, record the step done
        # with that evidence and ask about the NEXT step instead of this one.
        # Bounded: a plan of already-met steps is walked, not recursed forever.
        # §17.1426 — a DEVELOPED step is code; `systemctl is-active`/`is-enabled` is the same whether the code
        # exists or not. Live, ADD127 ("add authentication and wire the systemd service") was recorded already
        # met from those two reads alone while the panel answered 200 with no credential.
        _state_only = not supervised_runs.may_be_already_met(run_node, frame, _developed, _engine_check)  # §17.1426/1641/1692
        if _depth < 6 and not _state_only:
            try:
                _met = await supervised_runs.already_met(spec, run_node, frame, _env, policy=policy)   # §17.2051
            except Exception as exc:
                logger.warning("already_met_check_failed job=%s node=%s err=%r", job_id,
                               run_node.get("node_key"), exc)
                _met = None
            if not _met:
                # §17.2059 — a read only the approval can make runnable runs after it, before the block's commands
                try:
                    _after = supervised_runs.check_after_approval(run_node, frame, policy)
                except Exception as exc:
                    logger.warning("check_after_approval_failed job=%s node=%s err=%r", job_id,
                                   run_node.get("node_key"), exc)
                    _after = ""
                if _after:
                    frame["check_after_approval"] = _after
            if _met:
                from datetime import datetime as _dt, timezone as _tz
                _nk = run_node.get("node_key")
                logger.info("supervised_run_already_met job=%s node=%s checks=%d verdicts=%s", job_id, _nk,
                            _met["checks"], [str(v.get("verdict")) for v in _met["verdicts"]])
                _rec = supervised_runs.already_met_record(run_node, frame["runner"], _met)
                async with async_session() as db:
                    _upd = await db.execute(
                        text("UPDATE dag_nodes SET status = 'done', output_text = :out, completed_at = NOW(), "
                             "started_at = COALESCE(started_at, NOW()), updated_at = NOW(), "
                             "last_verification_reason = :why "
                             "WHERE job_id = :jid AND node_key = :nk AND status = 'pending'"),
                        {"jid": job_id, "nk": _nk, "out": _rec,
                         "why": f"already met: {_met['checks']} verify check(s) read off {frame['runner']} before the run confirm the goal"})
                    if _upd.rowcount:
                        await db.execute(
                            text("UPDATE jobs SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{decisions}', "
                                 "COALESCE(metadata->'decisions', '{}'::jsonb) || CAST(:patch AS jsonb)) WHERE id = :jid"),
                            {"jid": job_id, "patch": json.dumps({_nk: {"by": "engine", "at": _dt.now(_tz.utc).isoformat(),
                                                                       "result": "already_met", "checks": _met["checks"]}})})
                    await db.commit()
                if _upd.rowcount:
                    await machine_truth.after_step_done(job_id, run_node)       # §17.1315
                    return await _pause_for_decision(job_id, _depth + 1)
        # §17.1330 — the step does not FIT in one block (§17.1312 cut its content). Refusing is
        # right and stopping there is not: the engine splits it into steps it can carry, chains
        # them, makes this one wait for the last, and asks about the first. Once per step.
        # §17.1423 — never a DEVELOPED step: its one delivery carries any number of whole files, so
        # "one block of commands per step" is not its limit. Live, ADD126 developed to score 0 and was
        # then split ("2 deliverables: a frontend, a page" -- one thing) into five runbook steps, two of
        # which split again; the passing version was thrown away.
        if _depth < 6 and not _developed:
            try:
                from app.modules import step_decomposition as _sd
                _why = _sd.too_large(frame, run_node)
                if _why:
                    _machine = (f"{'VM' if (_truth and _truth.kind == 'vm') else 'container'} {_truth.gid}"
                                if _truth is not None and _truth.gid else "")
                    _split = await _sd.split_step(job_id, run_node, _plan_rows, _brief, _env,
                                                  upstream=up_block, reason=_why, machine=_machine)
                    if _split:
                        frame["engine_fixed"] = list(frame.get("engine_fixed") or []) + _split
                        logger.warning("step_split_restart job=%s node=%s did=%s", job_id,
                                       run_node.get("node_key"), _split)
                        return await _pause_for_decision(job_id, _depth + 1)
            except Exception as exc:
                logger.warning("step_split_failed job=%s node=%s err=%r", job_id, run_node.get("node_key"), exc)
        # §17.1548b — a step the engine drafted into NOTHING (no command, no check,
        # no refusal) is a dead park: decide:run returns `not_runnable` 409 every
        # time and the job hangs on a decision that can never be taken. Live, job
        # ae721781: the degenerate split-fragment verifies T22v2/T23v2 ("Verify
        # that the served HTML", empty descriptions) re-drafted empty every round
        # and 409-looped the driver. A VERIFY step fails clean (it verified
        # nothing, §17.1547); any other empty-and-unrefused step gets a stated
        # refusal so it parks as a real myself/skip/redraft decision, never a dead
        # `run`. The disposition is decided in one tested place.
        _disp = supervised_runs.empty_frame_disposition(frame, run_node)
        if _disp is not None and _disp[0] == "fail":
            async with async_session() as db:
                await db.execute(
                    text("UPDATE dag_nodes SET status = 'failed', completed_at = NOW(), "
                         "started_at = COALESCE(started_at, NOW()), updated_at = NOW(), "
                         "last_verification_reason = :why "
                         "WHERE job_id = :jid AND node_key = :nk AND status = 'pending'"),
                    {"jid": job_id, "nk": run_node.get("node_key"), "why": _disp[1]})
                await db.commit()
            logger.warning("supervised_run_empty_verify_failed job=%s node=%s title=%r",
                           job_id, run_node.get("node_key"), run_node.get("title"))
            # §17.1548b — the step is settled (failed); move to the NEXT decision the
            # way §17.1302's already-met path does — RECURSE, don't return None. A
            # None here is read by the serial loop as "a step settled, re-peek and
            # start the next node", which then runs the next hands-on node outside
            # its pause and the clean exit flips the job to 'failed' (live: T22v2
            # failed clean, then T17 was mis-started and the run ended failed).
            return await _pause_for_decision(job_id, _depth + 1) if _depth < 6 else None
        if _disp is not None and _disp[0] == "refuse":
            frame["refused"] = list(frame.get("refused") or []) + [_disp[1]]
            frame["suggested"] = "myself"
        _log_parked(job_id, run_node, frame)
        # §17.1194 — a prefix a REAL step was refused for is the honest way to
        # widen the allow-list: the recommendation is read off the plan's words,
        # the runbook reaches for more. Recorded, never acted on.
        try:
            async with async_session() as db:
                await supervised_runs.record_wanted_prefixes(db, job_id, {**frame, "node_key": run_node.get("node_key")})
        except Exception as exc:
            logger.warning("wanted_prefixes_record_failed job=%s err=%r", job_id, exc)
    # §17.1407 — a draft takes a minute, and the plan can move under it. Live,
    # 2026-10-06: ADD122 was recorded done, the executor rightly picked ADD123 and
    # began drafting it, and ADD122 was reset (its done was false) while that draft
    # ran. ADD123 was parked anyway, waiting for approval on top of a step that was
    # no longer done. Re-read the dependencies now, at the moment of asking.
    async with async_session() as db:
        _unmet = await unmet_dependencies(db, job_id, target)
    if _unmet:
        logger.warning("decision_pause_upstream_moved job=%s node=%s unmet=%s",
                       job_id, target.get("node_key"), _unmet)
        return await _pause_for_decision(job_id, _depth + 1) if _depth < 6 else None
    async with async_session() as db:
        parked = await decision_pause.park_awaiting_decision(db, job_id, target, frame)
    # §17.2307 — a hands-on step the job's auto-run level and the frame's own commands prove safe is approved
    # on the operator's behalf AFTER it is parked: same frame, same record, same run path as their Run click
    if parked is not None and run_node is not None and target is run_node:
        from app.modules import auto_run
        await auto_run.after_park(job_id, parked)
    return parked


async def _decision_is_stale(db: AsyncSession, job_id: str, node_key: str, entry: dict) -> bool:
    """§17.1245 — delegates to `supervised_runs.decision_is_stale`.

    The rule lived here and only this file used it, while `pending_hands_on` in
    supervised_runs skipped decided nodes without ever asking whether the
    decision was spent. Name kept for the callers and tests that reference it.
    """
    from app.modules.supervised_runs import decision_is_stale
    return await decision_is_stale(db, job_id, node_key, entry)


async def _sandbox_or_hand_back(db: AsyncSession, job_id: str, node: dict, tool: str) -> dict | None:
    """§17.4130 — a Shell step that runs the job's own program in the engine's sandbox is run there and settled here;
    any other goes back for the operator's approval (§17.1186)."""
    from app.modules.sandbox_step import run_sandbox_step
    try:
        ran = await run_sandbox_step(db, job_id, node)
    except Exception as exc:                       # noqa: BLE001 — the step is handed back as before
        logger.warning("sandbox_step_failed job=%s node=%s err=%r", job_id, node.get("node_key"), exc)
        ran = None
    if ran is None:
        return await _hand_back_for_approval(db, job_id, node, tool)
    node_id = str(node.get("id"))
    await _set_node_status(db, node_id, ran.status, output=ran.output, verification_reason=ran.reason,
                           expected_status="running")
    await db.commit()
    await _log_execution(db, job_id, node_id, "info" if ran.status == "done" else "warning",
                         f"Sandbox run: {ran.reason} -> {ran.status}")
    ok = ran.status == "done"
    return {"status": ran.status, "node_key": node.get("node_key"), "title": node.get("title"), "output": ran.output,
            "passed": ok, "verified": ok, "reason": ran.reason, "confidence": 1.0 if ok else 0.0,
            "model_used": "none (engine sandbox)", "tool": tool}


async def _hand_back_for_approval(db: AsyncSession, job_id: str, node: dict, tool: str) -> dict | None:
    """§17.1186 — a claimed hands-on step, with a runner whose write channel is
    open and no decision recorded for it, goes back to ``pending`` (``started_at``
    cleared) and the worker reports ``needs_approval``; the loop holds it out of
    the refill and the drained loop asks the operator. None when the step
    should run the old way (no channel, or already decided)."""
    from app.modules import supervised_runs as _sr
    node_key = node.get("node_key")
    try:
        _ch = await _sr.channel(db)
        if _ch is None:
            # §17.1685 — "no runner" and "a runner that does not answer" are different facts. Live (job c2518102,
            # 2026-10-19 23:00): the Proxmox host went down mid-run, channel() answered None, and three Shell
            # measurement steps (M1–M3) took the ordinary path -- their RUNBOOK written as output and marked done --
            # so the research steps after them "researched" with no data. A registered runner that cannot be
            # reached HOLDS the step (pending, needs_approval): the work waits for the machine, nothing is faked.
            # §17.2017 — whether a runner is REGISTERED, not whether it answers: a registered runner holds the step
            # either way (§17.2014: a cached failure the runner has since overturned is asked like any hands-on
            # step), so asking it cost every held step a connect while the host was down, and decided nothing.
            _state, _why = await _sr.runner_registered(db)
            if _state != "registered":
                # §17.2039 (#110) — no runner at all: nothing can carry the step out, so it is the OPERATOR's.
                # It used to take the ordinary path -- the runbook written as the step's output and recorded `done`,
                # under a job reported `completed` -- whenever the plan was below the hands-on gate's majority.
                # Handed back and marked, the drained loop parks it as `kind: "yours"` (operator_steps).
                from app.modules import operator_steps as _ops_nr
                await _ops_nr.mark_without_runner(db, job_id, str(node_key or ""))
                await db.execute(
                    text("UPDATE dag_nodes SET status = 'pending', started_at = NULL, updated_at = NOW() "
                         "WHERE id = :id AND status = 'running'"), {"id": str(node.get("id"))})
                await db.commit()
                logger.info("hands_on_step_without_runner job=%s node=%s runner=%s", job_id, node_key, _state)
                return {"status": "needs_approval", "node_key": node_key, "title": node.get("title"), "tool": tool}
            logger.warning("supervised_run_held_runner_unreachable job=%s node=%s why=%s", job_id, node_key, _why)
            # §17.2556 — held, and the RUN waits too. Handing the step back `needs_approval` with the job still
            # running gave it no terminal: the serial loop re-peeked, claimed the same step and handed it back again
            # with no sleep until the host returned (a hot spin), and the parallel terminal turned the hold into an
            # `error` and failed the job. The job is blocked on its runner the way the start gate blocks it.
            await db.execute(
                text("UPDATE dag_nodes SET status = 'pending', started_at = NULL, updated_at = NOW() "
                     "WHERE id = :id AND status = 'running'"), {"id": str(node.get("id"))})
            return await _block_job_on_runner(db, job_id, node, tool, _why)
        # §17.1200 — a decision is consumed by the attempt it authorised. It is
        # recorded to stop ONE pending node being asked twice in a single pass;
        # it must not silence the ask for a node that has since run and been
        # put back. Live: ADD65 was approved, its supervised run FAILED on a
        # privilege error, the node was reopened to retry — and this early
        # return sent it down the ordinary path, where a hands-on step is
        # "completed" with the runbook as prose and marked done. A step that
        # changes a machine was recorded as finished having executed nothing,
        # which is the precise outcome §17.1183–1186 exist to prevent.
        decided = _sr._as_dict((await db.execute(
            text("SELECT metadata->'decisions' FROM jobs WHERE id = :jid"), {"jid": job_id})).scalar())
        entry = decided.get(node_key)
        if entry is not None and not await _decision_is_stale(db, job_id, node_key, entry):
            return None
    except Exception as exc:
        # §17.2578 — the failed transaction is rolled back so the caller's session stays usable (a savepoint
        # cannot span the commits in the body).
        from app.utils.best_effort import rollback_quietly
        await rollback_quietly(db, where="supervised_run_seam", log=logger)
        logger.error("supervised_run_seam_failed job=%s node=%s err=%s", job_id, node_key, exc)
        return None
    await db.execute(
        text("UPDATE dag_nodes SET status = 'pending', started_at = NULL, updated_at = NOW() "
             "WHERE id = :id AND status = 'running'"), {"id": str(node.get("id"))})
    await db.commit()
    logger.info("supervised_run_needs_approval job=%s node=%s", job_id, node_key)
    return {"status": "needs_approval", "node_key": node_key, "title": node.get("title"), "tool": tool}


RUNNER_UNREACHABLE = "runner_unreachable"

# §17.3740 — set in a parallel worker: the job is blocked on its runner by the loop once the steps that do not need the
# runner have run, not by the worker that found the runner down (a task's ContextVar is its own copy; nothing leaks).
_RUNNER_BLOCK_DEFERRED: contextvars.ContextVar[bool] = contextvars.ContextVar("runner_block_deferred", default=False)


async def _block_job_now(db: AsyncSession, job_id: str) -> None:
    """Block the job on its runner (re-enterable, §17.1211), stamp the wait so a restart keeps it (§17.2020), commit,
    and start the watcher that runs the job again once the runner answers (§17.2019)."""
    from app.modules import job_state as _js
    from app.modules import supervised_runs as _sr
    prior = await _js.transition(db, job_id, to="blocked", expected_from=("running", "executing"),
                                 reason="hands_on_step:runner_unreachable", refusal_expected_when=("blocked",))
    if prior is not None:
        await _sr.mark_waiting_for_runner(db, job_id)
    await db.commit()
    if prior is not None:
        _sr.resume_when_runner_answers(job_id)


async def _block_job_on_runner(db: AsyncSession, job_id: str, node: dict, tool: str, why: str) -> dict:
    """§17.2556 — a hands-on step reached while its registered runner does not answer: block the job on the runner
    -- the same path the start gate takes. Returns the ``runner_unreachable`` result every executor loop treats as a
    terminal ``warning``.

    §17.3740 — in a parallel worker the block waits for the loop (``_RUNNER_BLOCK_DEFERRED``). Live (job 62bcf026,
    2026-12-26 17:44): T12, a runner step, became ready beside T7; the runner was down, the worker blocked the job,
    and the frontier stopped claiming. T7's first attempt failed after that, its retry went back to pending, the run
    ended -- and nothing ran T7 again: claims need a running job, and the watcher waits for a runner T7 does not use."""
    from app.modules import supervised_runs as _sr
    if _RUNNER_BLOCK_DEFERRED.get():
        await db.commit()
        logger.info("runner_block_deferred job=%s node=%s", job_id, node.get("node_key"))
    else:
        await _block_job_now(db, job_id)
    node_key = node.get("node_key")
    return {
        "status": RUNNER_UNREACHABLE, "reason": RUNNER_UNREACHABLE, "job_id": job_id,
        "node_key": node_key, "title": node.get("title"), "tool": tool,
        "message": (f"{why or 'The runner'} could not be reached, so step {node_key} -- which changes a machine -- "
                    f"cannot be carried out. Nothing was faked: the step is waiting and the job is blocked; the "
                    f"engine starts it again by itself once the machine answers (it checks every "
                    f"{_sr.RESUME_POLL_SECONDS:g} s for {_sr.RESUME_WINDOW_SECONDS / 60:g} minutes), and Run "
                    f"starts it sooner."),
    }


async def _hand_back_for_operator(db: AsyncSession, job_id: str, node: dict, tool: str) -> dict | None:
    """§17.1461 — a claimed step whose remaining work is the OPERATOR's goes back to pending, reported
    ``needs_approval`` like a hands-on step, so the loop holds it and the pause asks them. None otherwise."""
    from app.modules import operator_steps as _ops
    node_key = node.get("node_key")
    try:
        async with savepoint(db):   # §17.2578 — a failure here leaves the session usable
            decided = _ops._as_dict_md((await db.execute(
                text("SELECT metadata->'decisions' FROM jobs WHERE id = :jid"), {"jid": job_id})).scalar())
            entry = decided.get(node_key) if isinstance(decided, dict) else None
            half = isinstance(entry, dict) and entry.get("result") == _ops.ENGINE_HALF_DONE
            if not (half or _ops.is_wholly_operators(dict(node) if hasattr(node, "keys") else {})):
                return None
    except Exception as exc:
        logger.error("operator_step_seam_failed job=%s node=%s err=%s", job_id, node_key, exc)
        return None
    await db.execute(
        text("UPDATE dag_nodes SET status = 'pending', started_at = NULL, updated_at = NOW() "
             "WHERE id = :id AND status = 'running'"), {"id": str(node.get("id"))})
    await db.commit()
    logger.info("operator_step_handed_back job=%s node=%s engine_half=%s", job_id, node_key, half)
    return {"status": "needs_approval", "node_key": node_key, "title": node.get("title"), "tool": tool}


async def _hands_on_peek(node: dict, job_id: str = "") -> bool:
    """§17.1186 — the peeked node does host work (never a `human` node, which
    the executor skips on its own).

    §17.1539 — reads the job's refined brief so a CodeGen build node in a deploy job is recognised
    as hands-on (it must be routed to the develop path, not the sandbox). Cheap: one read, only when
    a job_id is given and the node is CodeGen."""
    from app.modules import supervised_runs
    # §17.2039 — a step the executor handed to the operator for want of a runner (it may have rerouted an LLM step
    # this peek does not see as hands-on) is asked before a claim, or the serial loop would claim it again and again.
    if job_id:
        from app.modules import operator_steps as _ops_nr
        try:
            async with async_session() as _db:
                if str((node or {}).get("node_key") or "") in await _ops_nr.marked_without_runner(_db, job_id):
                    return True
        except Exception as exc:
            logger.error("hands_on_peek_marker_failed job=%s err=%r", job_id, exc)
    brief = ""
    if job_id and str((node or {}).get("tool") or "").strip().lower() == "codegen":
        try:
            async with async_session() as _db:
                brief = str((await _db.execute(
                    text("SELECT refined_brief FROM jobs WHERE id = :jid"), {"jid": job_id})).scalar() or "")
        except Exception:
            brief = ""
    return supervised_runs.is_hands_on_node(node, brief=brief)


def _brief_text(job: dict | None) -> str:
    """The refined brief as prose for the framing prompt (fail-soft to '').

    §17.4190 — and the operator's answers and the brief's constraints (`_brief_essentials`, what every task prompt
    carries). Live (job c937f020 T3, 2027-01-01 23:10): the rule-allocation question was framed from the brief's
    description alone; none of its three options honoured answer 4a ("all 20 new") -- all were built on job 62bcf026's
    old set, which T2 had just read as a format reference, called "the frozen, operator-approved 20-question set"."""
    import json as _json
    rb = (job or {}).get("refined_brief")
    if isinstance(rb, str):
        try:
            rb = _json.loads(rb)
        except (ValueError, TypeError):
            return rb[:2000]
    if isinstance(rb, dict):
        from app.modules.prompt_assembly import _brief_essentials, brief_items
        desc = str(rb.get("description") or rb.get("summary") or rb.get("goal") or _json.dumps(rb)[:2000])
        essentials = _brief_essentials(rb)
        # §17.4191 — and the goals: T3's rerun framed two of three options with 9 "no-rule" questions, against the goal
        # "exactly one wrong option per question is the tempting rule-breaker" -- a goal, not an answer
        goals = brief_items(rb.get("goals"))
        return (desc + (f"\n\nGoals (what the job must achieve — bind every option):\n{goals}" if goals else "")
                + (f"\n\n{essentials}" if essentials else ""))
    return str((job or {}).get("input_text") or "")[:2000]


async def _add_review_fixes(job_id: str, result: dict) -> list[str]:
    """§17.1818 — a review step that finished adds the fix steps its findings call for, now. §17.1914 — called by
    BOTH loops: it lived in the serial loop alone, and live (5b4880c0, 2026-11-04 23:3x UTC, parallel frontier) five
    API audits finished -- API_REDDIT_AUDIT with nine NOT MET findings -- and no fix step was opened. Returns the
    steps inserted."""
    try:
        from app.modules import engine_plan as _ep
        if not _ep._REVIEW_STEP_RE.match(str(result.get("title") or "")):
            return []
        tool = result.get("tool")
        if not tool and result.get("node_key"):
            # §17.1930 — a result that does not carry its tool is looked up: the step's own result never carried it
            # (only the skip paths did), so this returned before every review that ran -- live (5b4880c0, 2026-11-05
            # 12:05–12:13 UTC) five API audits found 12 NOT MET lines, no fix step opened, and the job went on to
            # DELIVER; the morning's fix steps had all come from a hand-run complete-plan
            async with async_session() as _tdb:
                tool = (await _tdb.execute(text(
                    "SELECT tool FROM dag_nodes WHERE job_id = :j AND node_key = :k"),
                    {"j": job_id, "k": result["node_key"]})).scalar()
        if (tool or "").lower() != "llm":
            return []
        async with async_session() as _rdb:
            _rf = await _ep.apply_to_job(_rdb, job_id, edited_by="engine:review_fixes", only_reviews=True)
        if _rf.get("inserted"):
            logger.warning("review_fixes_added job=%s %s", job_id, _rf["inserted"])
        return list(_rf.get("inserted") or [])
    except Exception as exc:
        logger.warning("review_fixes_failed job=%s node=%s err=%r", job_id, result.get("node_key"), exc)
        return []


def _quota_hit(error) -> bool:
    """§17.1889 — a node failure whose cause is the model account's usage limit (see `model_router.quota_exhausted`).
    §17.1945 — given a step's result, its `error` OR its `verification_reason`: the limit is reached by whichever call
    comes next, and a verifier's 429 lands in the reason. Live (5b4880c0 API_REDDIT_AUDIT, 2026-11-05 11:16 UTC):
    "verifier response error: … HTTP 429 … session usage limit" recorded the step failed, an attempt spent, and the
    run went on drawing other steps into the same limit instead of blocking."""
    from app.model_router import quota_exhausted
    if isinstance(error, dict):
        return any(quota_exhausted(str(error.get(k) or "")) for k in ("error", "verification_reason"))
    return quota_exhausted(error if isinstance(error, str) else str(error or ""))


async def _block_for_quota(job_id: str, node_key: str, res: dict):
    """§17.1889 — the model account's usage limit was reached mid-run: no retry can draw the step, so the job is
    BLOCKED with the reason (re-enterable: Run again once the limit resets or credits are added) instead of three
    retries each failing the same way, or -- as live (5b4880c0 T5, 2026-10-31 12:49 UTC) -- a silent fallback to
    the local CPU model that drew for 30 minutes until the operator cancelled. Mirrors the hands-on gate's shape:
    `node_failed` (retries exhausted), the status write, a `warning` the operator's page renders."""
    from app.modules import job_state as _js
    msg = str(res.get("error") or "")
    if not _quota_hit(msg):                                       # §17.1945 the limit named in the verifier's reason
        msg = str(res.get("verification_reason") or msg)
    yield _sse_event("node_failed", {
        "job_id": job_id, "node_key": node_key, "title": res.get("title"), "error": msg,
        "verification_reason": res.get("verification_reason"), "model_used": res.get("model_used"),
        "retries_exhausted": True, "quota_exhausted": True,
    })
    async with async_session() as db:
        await _js.transition(db, job_id, to="blocked", expected_from=("running", "executing"),
                             set_columns={"error_summary": msg}, reason="model_quota_exhausted")
        await db.commit()
    logger.error("model_quota_blocked_job job=%s node=%s", job_id, node_key)
    yield _sse_event("warning", {
        "message": (f"Step {node_key} could not be drawn: {msg} The job is blocked -- nothing about the work "
                    f"changed; press Run again once the model account's limit resets or credits are added."),
        "job_id": job_id, "reason": "model_quota_exhausted", "node_key": node_key})


async def _release_claims(job_id: str, keys: list[str]) -> int:
    """§17.1919 — put back to pending the steps a run claimed and did not finish (its worker cancelled), keeping
    nothing they wrote: a step left `running` with no worker is invisible to every later run. Returns how many."""
    try:
        async with async_session() as db:
            res = await db.execute(text(
                "UPDATE dag_nodes SET status = 'pending', started_at = NULL, updated_at = NOW() "
                "WHERE job_id = :j AND node_key = ANY(:keys) AND status = 'running'"), {"j": job_id, "keys": keys})
            await db.commit()
        n = int(getattr(res, "rowcount", 0) or 0)
        if n:
            logger.warning("claims_released job=%s keys=%s", job_id, keys)
        return n
    except Exception as exc:
        logger.error("claims_release_failed job=%s keys=%s err=%r", job_id, keys, exc)
        return 0


async def _run_parallel_frontier(
    job_id: str,
    *,
    model_overrides: dict | None,
    t0: float,
    retry_budget: int,
) -> AsyncGenerator[str, None]:
    """§17.568 — parallel-frontier executor (valve `parallel_execution_enabled`,
    code default ON; pinned OFF on this host — see the dispatch in
    ``execute_all_nodes``).

    Runs the ready frontier (dep-satisfied pending nodes) concurrently, bounded
    by ``parallel_execution_max_inflight``. The LOOP atomically claims nodes
    (``_claim_ready_nodes``) and owns the terminal/finalize decision; per-node
    work runs in worker tasks via ``execute_next_node(preclaimed_node=...)``
    (each its own session). SSE events stream as workers complete; ordering
    interleaves across nodes (consumers key on node_key). On cancellation the
    finally cancels all inflight workers so none leak onto a dying job (R8).
    """
    _sse = _sse_event
    cap = settings.parallel_execution_max_inflight
    sem = asyncio.Semaphore(cap)
    results_q: asyncio.Queue = asyncio.Queue()
    inflight: set[asyncio.Task] = set()
    claimed_by: dict[asyncio.Task, str] = {}   # §17.1919 — the step each worker holds
    held: set[str] = set()     # §17.1186 — hands-on nodes handed back for approval this run
    runner_wait: dict | None = None   # §17.2556 — a worker blocked the job on its unreachable runner
    node_results: list[dict] = []
    # §17.811 — progress + ETA (parallel path). Emitted ONLY from the drain loop
    # body below, never from `_worker` — the loop owns all SSE ordering, and one
    # emit site keeps the throttle state single-writer. None when disabled/trivial.
    _prog = await _make_dag_progress_tracker(job_id)
    _prog_thr = EmitThrottle(settings.progress_emit_min_interval_seconds)
    _prog_done: list[str] = []

    async def _worker(node: dict) -> None:
        _RUNNER_BLOCK_DEFERRED.set(True)                                  # §17.3740 — the loop blocks the job
        async with sem:
            try:
                res = await execute_next_node(
                    job_id, model_overrides=model_overrides, preclaimed_node=node,
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                res = {
                    "status": "failed", "node_key": node.get("node_key"),
                    "title": node.get("title"), "error": f"worker error: {e}",
                }
            await results_q.put(res)

    def _reap() -> None:
        for t in [t for t in inflight if t.done()]:
            inflight.discard(t)

    try:
        while True:
            # 1. Refill the frontier up to the cap.
            free = cap - len(inflight)
            if free > 0:                         # §17.3740 — a step waiting on its runner holds only itself
                claimed = await _claim_frontier(job_id, free, held)
                for n in claimed:
                    yield _sse("node_start", {
                        "job_id": job_id, "node_key": n["node_key"],
                        "title": n["title"], "tool": n.get("tool", "LLM"),
                    })
                    _t = asyncio.create_task(_worker(n))
                    claimed_by[_t] = str(n["node_key"])
                    inflight.add(_t)

            # 2. Terminal — ONLY the loop finalizes, only when nothing is
            #    running and nothing was claimable. Decide all-done DIRECTLY:
            #    the last worker's idempotent autocomplete may have already
            #    flipped the job to 'completed' (+ compiled), and a no-preclaim
            #    execute_next_node call would then hit its 'not executable'
            #    status guard and wrongly return 'error' instead of complete
            #    (caught by the §17.568 live diamond probe). For the not-all-done
            #    (blocked) case the job is still 'running', so execute_next_node
            #    runs its terminal/partial-compile + blocked-cause logic.
            if not inflight and runner_wait is not None:
                async with async_session() as _rw_db:                     # §17.3740 — every other step has run
                    await _block_job_now(_rw_db, job_id)
                yield _sse("warning", runner_wait)                            # §17.2556
                return
            if not inflight:
                # §17.1184 — nothing running and nothing claimable: is that
                # because the next step is the operator's to decide?
                _asked = await _pause_for_decision(job_id)
                if _asked is not None:
                    yield _sse("awaiting_decision", _asked)
                    return
                from app.modules.lab_together import take_reset
                if take_reset(job_id):
                    continue                    # §17.1933 the pause check reset steps (the delivery waits): claim them
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                async with async_session() as _term_db:
                    all_done = await _all_nodes_done(_term_db, job_id)
                    if all_done:
                        # §17.2066 — the last worker's autocomplete is not the only way here: a run that claimed
                        # nothing (an approval already settled the last step) ran no worker. Finish the job here;
                        # idempotent when a worker already did.
                        await _complete_finished_job(_term_db, job_id, reason="no_step_left")
                if all_done:
                    summary = await _build_pipeline_summary(
                        job_id, node_results, elapsed_ms, async_session,
                        extra_fields={"status": "completed"},
                    )
                    logger.info(
                        "pipeline_completed(parallel): job=%s total=%s passed=%s "
                        "failed=%s duration_ms=%s", job_id, summary["total_nodes"],
                        summary["passed"], summary["failed"], elapsed_ms,
                    )
                    if _prog is not None:  # §17.811 — force terminal 100% snapshot
                        yield _sse("progress", {
                            "job_id": job_id,
                            **_prog.tick(_prog.total, done_items=_prog_done),
                        })
                    yield _sse("pipeline_complete", summary)
                    return
                # Not all done → blocked. Job is still 'running' (no worker
                # autocompleted), so execute_next_node runs its blocked-cause +
                # partial-compile terminal path and returns 'blocked'/'error'.
                fin = await execute_next_node(job_id, model_overrides=model_overrides)
                status = fin.get("status", "unknown")
                fin["nodes_completed"] = len(node_results)
                fin["duration_ms"] = elapsed_ms
                if status == RUNNER_UNREACHABLE:                              # §17.2556 — waits, not failed
                    yield _sse("warning", fin)
                    return
                yield _sse(status if status in ("blocked", "error") else "error", fin)
                return

            # 3. Drain one worker result; keepalive on idle.
            try:
                res = await asyncio.wait_for(
                    results_q.get(), timeout=settings.sse_keepalive_seconds,
                )
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
                _reap()
                continue
            _reap()

            # 4. Emit + auto-retry. A retried node resets to 'pending' and is
            #    re-claimed on the next refill (no pop/continue needed).
            status = res.get("status", "unknown")
            if status == RUNNER_UNREACHABLE:
                # §17.2556 — the step waits for its runner; §17.3740 — held out of the refill, while every step that
                # does not need it (a retry too) still runs; the drained branch above blocks the job and warns.
                held.add(str(res.get("node_key") or ""))
                runner_wait = res
                continue
            if status == "needs_approval":
                # §17.1186 — the worker handed the step back (pending); hold it
                # out of the refill so the drained loop can ask the operator.
                held.add(str(res.get("node_key") or ""))
                continue
            if status == "stale":
                # §17.854 (audit A1) — the node changed status under the worker
                # (reset/cancel); its result was discarded server-side. Drop it
                # here too — the refill loop re-claims whatever is actually ready.
                logger.info("parallel_stale_result_dropped: job=%s node=%s",
                            job_id, res.get("node_key"))
                continue
            if status == "done":
                node_results.append(res)
                _done_tool = (res.get("tool") or "").lower()
                yield _sse("node_done", {
                    "job_id": job_id,
                    "node_key": res.get("node_key"),
                    "title": res.get("title"),
                    "output": res.get("output"),
                    "verified": res.get("verified"),
                    "confidence": res.get("confidence"),
                    "model_used": res.get("model_used"),
                    "tool": res.get("tool"),
                    "runbook_only": _done_tool == "shell" and not settings.shell_tool_enabled,
                    "evidence": res.get("evidence"),  # §17.1040
                })
                await _add_review_fixes(job_id, res)                          # §17.1914 — the serial loop's too
                if _prog is not None:  # §17.811
                    _prog_done.append(res.get("title") or res.get("node_key") or "step")
                    snap = _prog.tick(done_items=_prog_done)
                    if _prog_thr.ready():
                        yield _sse("progress", {"job_id": job_id, **snap})
            elif status == "failed":
                _failed_key = res.get("node_key", "")
                _retried = False
                if _quota_hit(res):                              # §17.1889
                    async for _qev in _block_for_quota(job_id, _failed_key, res):
                        yield _qev
                    return
                if retry_budget > 0:
                    try:
                        async with async_session() as _retry_db:
                            rr = await retry_failed_node(job_id, _failed_key, _retry_db)
                            if rr.get("status") == "reset":
                                _retried = True
                                retry_budget -= 1
                                yield _sse("node_retry", {
                                    "job_id": job_id, "node_key": _failed_key,
                                    "title": res.get("title"),
                                    "retry_count": rr.get("retry_count", 0),
                                    "budget_remaining": retry_budget,
                                    "message": "Auto-retrying failed node",
                                })
                    except Exception as _retry_exc:
                        logger.warning("auto_retry_failed(parallel): node=%s error=%s",
                                       _failed_key, _retry_exc)
                if not _retried:
                    node_results.append(res)
                    yield _sse("node_failed", {
                        "job_id": job_id, "node_key": _failed_key,
                        "title": res.get("title"), "error": res.get("error"),
                        "verification_reason": res.get("verification_reason"),
                        "model_used": res.get("model_used"),
                        "retries_exhausted": not _retried,
                    })
                    if _prog is not None:  # §17.811 — terminal failure = completed unit
                        _prog_done.append((res.get("title") or _failed_key or "step") + " (failed)")
                        snap = _prog.tick(done_items=_prog_done)
                        if _prog_thr.ready():
                            yield _sse("progress", {"job_id": job_id, **snap})
            elif status == "budget_exhausted":
                # §17.777 — a worker hit the per-job budget gate; the job is
                # already flipped to 'failed'. Surface the terminal frame and
                # stop refilling. The finally block cancels inflight workers.
                res["nodes_completed"] = len(node_results)
                yield _sse("budget_exhausted", res)
                return
            elif status == "error":
                # §17.2137 — the job stopped being executable under the worker (cancelled, failed, gone): the
                # worker gave its step back and the run is over. It used to be recorded like a skipped step while
                # the loop claimed more.
                res["nodes_completed"] = len(node_results)
                res.setdefault("job_id", job_id)
                yield _sse("error", res)
                return
            else:
                # skipped / unexpected per-node status — record, keep going.
                node_results.append(res)
                logger.info("parallel_node_status=%s job=%s node=%s",
                            status, job_id, res.get("node_key"))
    finally:
        # R8 — cancel any inflight workers so none keep writing to a dying job.
        cut = [claimed_by[t] for t in inflight if not t.done() and t in claimed_by]
        for t in list(inflight):
            t.cancel()
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)
        # §17.1919 — and the step a cancelled worker held goes back to pending: live (5b4880c0, 2026-11-05 00:48 UTC)
        # the quota block ended the loop while API_SEC_EDGAR_AUDITF2's worker was drawing; the worker was cancelled,
        # the step stayed `running` with no model call behind it under a `blocked` job
        if cut:
            await _release_claims(job_id, cut)


async def execute_all_nodes(
    job_id: str,
    model_overrides: dict | None = None,
) -> AsyncGenerator[str, None]:
    """
    Execute every pending DAG node in sequence, yielding Server-Sent Events.

    Auto-generates the DAG if none exists. On verification failure the node
    is recorded as failed and the loop continues to the next actionable node.
    Nodes whose dependencies include a failed node are naturally blocked.

    Each database operation uses a short-lived session to avoid holding a
    connection for the full pipeline duration (15-30+ min on CPU hardware).

    Abnormal exit (exception, client disconnect) is caught by an outer
    try/except/finally. The finally block transitions the job from 'running'
    to a terminal status ('failed' or 'cancelled') so the 30-minute stale-job
    reaper doesn't have to. CancelledError is re-raised after cleanup so the
    async framework knows the stream was cancelled (#2).

    SSE event types:
        dag_generated       — DAG was auto-created (includes task_count, strategy)
        node_start          — node execution beginning (includes node_key, title)
        node_done           — node passed verification
        node_failed         — node failed execution or verification (skipped)
        node_retry          — failed node being auto-retried
        pipeline_complete   — all actionable nodes processed (summary)
        execution_failed    — abnormal exit via exception (#2)
        execution_cancelled — abnormal exit via client disconnect (best-effort, #2)
        error               — fatal error, pipeline halted
        blocked             — no actionable nodes, dependencies not satisfied
        budget_exhausted    — §17.777 per-job token/cost budget cap reached;
                              job hard-stopped ('failed') before the next node
        awaiting_assist     — §17.624 hands-on gate parked the job as a plan
                              (predominantly Shell/human DAG); run /assist
        awaiting_decision   — §17.1184 the next step is a decision node; the
                              job waits for POST /jobs/{id}/decide
    """

    def _sse(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"

    t0 = time.monotonic()
    node_results: list[dict] = []

    # ---- Sprint X.24: process-wide concurrency cap ----
    # Acquired before any DB work so a queued run does not flip the job to
    # 'running' (which would fool both observability and the stale-job
    # reaper). Released at every exit path: each early `return` below calls
    # ``_release_slot()`` explicitly, and the main-loop ``finally`` calls
    # it before re-raising. Idempotent — safe to call more than once.
    _slot_sem = _get_execution_slot_sem()
    _slot_acquired = False

    def _release_slot() -> None:
        nonlocal _slot_acquired
        if _slot_acquired:
            _slot_sem.release()
            _slot_acquired = False

    if _slot_sem.locked():
        yield _sse("queued", {
            "job_id": job_id,
            "cap": settings.execution_global_concurrency,
            "timeout_seconds": settings.execution_queue_timeout_seconds,
        })
    # §17.282 — Cancellation safety of this acquire relies on CPython 3.10+'s
    # `asyncio.Semaphore.acquire` releasing its slot back on cancellation
    # (the `except CancelledError` branch at the bottom of `acquire`'s body
    # does `self._value += 1; self._wake_up_next(); raise`). Under that
    # guarantee, the wait_for+acquire combo here cannot leak a slot under
    # any cancellation timing — neither wait_for's internal timeout cancel
    # nor an outer-task cancel reaching us mid-acquire. The contract is
    # pinned by tests/test_execution_agent_slot_leak.py; if a future Python
    # release or third-party Semaphore swap regresses it, those tests fail.
    try:
        _q_timeout = settings.execution_queue_timeout_seconds or None
        await asyncio.wait_for(_slot_sem.acquire(), timeout=_q_timeout)
        _slot_acquired = True
    except asyncio.TimeoutError:
        yield _sse("error", {
            "message": "Execution queue timeout — too many concurrent runs",
            "job_id": job_id,
            "cap": settings.execution_global_concurrency,
            "http_status": 503,
        })
        return

    # ---- Cleanup state for the wider try/except/finally below ----
    # X.24 (post-live-verification fix): the cleanup wrap now covers Sessions
    # 1-3 too, not just the main loop. Cancellation during Session 3's
    # auto-DAG-generation (a slow LLM call) used to escape the function
    # without releasing the slot or flipping the job out of 'running'.
    # ``_owns_job_running`` gates DB cleanup so a Session 1 guard rejection
    # (where another runner legitimately owns the row) does not corrupt
    # that runner's job.
    # §17.2066 — "finished" when the run emitted pipeline_complete (every step finished); None = any other
    # clean return (a park, a block, a refusal), which leaves the cleanup its safety default.
    exit_reason: str | None = None
    exit_exception: BaseException | None = None
    retry_budget = settings.execution_global_retry_cap
    _owns_job_running = False

    try:
        # ---- Session 1: concurrent execution guard (atomic check-and-set) ----
        # #17: guard excludes 'completed' so finished jobs can't be re-executed.
        async with async_session() as db:
            # §17.2136 — only a plan that is ready to run is started (RUN_STARTS_FROM). The raw guard here moved ANY
            # status but running/completed to `running`: a brief still awaiting confirmation was planned and run
            # unconfirmed, an aggregating umbrella got a DAG, an assist-driven job got the autonomous executor.
            _claimed = await transition(
                db, job_id, to="running", expected_from=RUN_STARTS_FROM,
                reason="execute_all_nodes:start",
                refusal_expected_when=("running", "completed"),
            )
            if _claimed is None:
                await db.rollback()
                job_check = await _get_job(db, job_id)
                if not job_check:
                    yield _sse("error", {"message": f"Job {job_id} not found"})
                elif job_check["status"] == "completed":
                    yield _sse("error", {
                        "message": "Job already completed; cannot re-execute",
                        "job_id": job_id,
                        "http_status": 409,
                    })
                elif job_check["status"] != "running":
                    yield _sse("error", {
                        "message": f"Job status is '{job_check['status']}' — not a plan ready to run",
                        "job_id": job_id,
                        "current_status": job_check["status"],
                        "http_status": 409,
                        "next": RUN_REFUSAL_NEXT.get(job_check["status"], ""),
                    })
                else:
                    # Enrich the 409 with orphan-reap diagnostics so the
                    # operator can decide between waiting for the reaper
                    # (Stage 0 of reap_stale_jobs auto-resets a running
                    # node past node_orphan_threshold_minutes) and
                    # forcing it via POST /jobs/cleanup. Fail-soft: any
                    # diagnostic-query failure must not mask the 409.
                    try:
                        diag = await _orphan_diagnostic(db, job_id)
                    except Exception as e:
                        logger.warning("orphan_diagnostic_failed: job=%s err=%s", job_id, e)
                        diag = {
                            "node_orphan_threshold_minutes": settings.node_orphan_threshold_minutes,
                            "cleanup_interval_seconds": settings.cleanup_interval_seconds,
                            "running_nodes": [],
                            "oldest_started_at": None,
                            "suggested_action": "wait_or_inspect",
                            "cleanup_endpoint": "POST /jobs/cleanup",
                        }
                    yield _sse("error", {
                        "message": "Job is already executing",
                        "job_id": job_id,
                        "http_status": 409,
                        **diag,
                    })
                return  # finally releases slot; _owns_job_running=False skips DB cleanup
            await db.commit()
            _owns_job_running = True

        # ---- Session 2: validate job ----
        async with async_session() as db:
            job = await _get_job(db, job_id)
        if not job:
            yield _sse("error", {"message": f"Job {job_id} not found"})
            return
        # Allowlist: only 'running' (set by Session 1 guard above) or 'executing'.
        # 'refining' and 'planning' are not executable here — callers should finish
        # those phases and flip status before streaming /execute/all.
        if job["status"] not in ("running", "executing"):
            yield _sse("error", {
                "message": f"Job status is '{job['status']}' — not executable",
            })
            return

        # ---- Session 3: auto-generate DAG if missing ----
        async with async_session() as db:
            row = await db.execute(
                text("SELECT COUNT(*) FROM dag_nodes WHERE job_id = :id"),
                {"id": job_id},
            )
            dag_exists = row.scalar() > 0
            if not dag_exists:
                try:
                    from app.modules.dag_generator import generate_dag as _gen_dag
                    dag_result = await _gen_dag(job_id, db)
                    yield _sse("dag_generated", {
                        "job_id": job_id,
                        "task_count": dag_result.get("task_count", 0),
                        "strategy": dag_result.get("strategy", "unknown"),
                    })
                except Exception as exc:
                    logger.error("auto_dag_generation_failed: job=%s error=%s", job_id, exc)
                    yield _sse("error", {"message": f"DAG generation failed: {exc}"})
                    return

        # §17.624 — hands-on assist gate (A). A freshly-planned DAG that is
        # predominantly non-autonomously-executable (Shell steps with no shell
        # backend, or human steps) would only fabricate runbook "done" output
        # and then mislead with a 'completed' status. Park it as a plan in
        # 'awaiting_assist' (nodes left pending) so /assist drives real
        # execution. Runs after DAG-gen (tools assigned) and before BOTH the
        # parallel and serial execute paths. Setting the job away from 'running'
        # here makes the finally-block cleanup a no-op (status != 'running').
        if settings.hands_on_assist_gate_enabled:
            async with async_session() as db:
                # §17.2014 — the runner is read (fresh, when its cached probe failed) BEFORE the steps are classified:
                # the classifier reads the cached channel, and a failure cached during the engine's own rebuild
                # must not make every hands-on step count as the operator's.
                from app.modules import supervised_runs as _sr_chan
                _ch_state, _ch_why = await _sr_chan.channel_state(db)
                _cls = await _classify_dag_executability(db, job_id)
                # §17.1369 — an UNREACHABLE runner is not a hand-off. Live,
                # 2026-10-05: the Proxmox host went off the LAN (`no route to
                # host`), `write_policy` raised `McpError: All connection attempts
                # failed`, `channel()` answered None like it does for "no runner
                # registered", and this gate reclassified 151 of 169 steps and
                # parked the whole job in `awaiting_assist` -- handing the operator
                # a plan to carry out by hand because one probe had failed.
                # Absence of a reading rendered as a conclusion: §17.1363's shape
                # at the job level. The engine waits for the machine instead.
            if _cls["hands_on"] and _ch_state == "unreachable":
                logger.warning(
                    "hands_on_gate_held job=%s nonexec=%d/%d runner_unreachable=%s",
                    job_id, _cls["nonexec"], _cls["total"], _ch_why)
                # §17.1211 — `blocked` is NOT terminal and is re-enterable, which
                # is exactly right here: the work has not changed, only what can be
                # read. Setting it away from 'running' also makes the finally-block
                # cleanup a no-op, the same reason the hand-off path sets a status.
                # §17.1119 — every job-status write goes through
                # `job_state.transition()`; the raw-site ratchet in
                # tests/test_job_state.py refused the first cut of this, correctly.
                from app.modules import job_state as _js
                async with async_session() as db:
                    await _js.transition(db, job_id, to="blocked",
                                         expected_from=("running", "executing"),
                                         reason="hands_on_gate:runner_unreachable")
                    await _sr_chan.mark_waiting_for_runner(db, job_id)     # §17.2020 — survives a restart
                    await db.commit()
                # §17.2019 — the gate no longer waits for the runner; the engine starts the job again itself once
                # the runner answers (a machine still coming up, or a host back from its reboot).
                _sr_chan.resume_when_runner_answers(job_id)
                # §17.1369 — `warning` is the name the operator's page already
                # renders, and it is the honest one: something is wrong with what
                # can be READ, and nothing about the work has changed. `blocked` is
                # declared legacy in the SSE inventory and the SPA renders no such
                # event, so emitting it would say this to nobody.
                yield _sse("warning", {
                    "message": (f"{_ch_why} could not be reached, so the engine cannot tell which of "
                                f"these {_cls['total']} steps it can carry out itself. It has NOT handed "
                                f"the plan over — nothing about the work changed, only what can be read "
                                f"right now. The job is blocked; the engine starts it again by itself "
                                f"once the machine answers (it checks every "
                                f"{_sr_chan.RESUME_POLL_SECONDS:g} s for "
                                f"{_sr_chan.RESUME_WINDOW_SECONDS / 60:g} minutes), and Run starts it "
                                f"sooner."),
                    "job_id": job_id, "reason": "runner_unreachable",
                    "hands_on_nodes": _cls["nonexec"], "total_nodes": _cls["total"]})
                return
            if _cls["hands_on"]:
                async with async_session() as db:
                    parked = await _park_job_awaiting_assist(db, job_id, _cls)
                yield _sse("awaiting_assist", parked)
                return

        # §17.568 — parallel-frontier path (valve `parallel_execution_enabled`,
        # code default ON; this host pins it OFF via PARALLEL_EXECUTION_ENABLED
        # in docker-compose.dev.yml). When off, the serial loop below runs
        # unchanged (byte-identical). The
        # branch shares this function's outer try/except/finally (slot release +
        # cleanup); _run_parallel_frontier cancels its own inflight workers.
        if settings.parallel_execution_enabled:
            async for _ev in _run_parallel_frontier(
                job_id, model_overrides=model_overrides, t0=t0,
                retry_budget=retry_budget,
            ):
                if _ev.startswith(_PIPELINE_COMPLETE_FRAME):
                    exit_reason = "finished"                                 # §17.2066
                yield _ev
            return

        # §17.811 — progress + ETA tracker (serial path). Per-run state; emit is
        # throttled so a burst of fast nodes can't spam the stream. None when the
        # valve is off / DAG is trivial.
        _prog = await _make_dag_progress_tracker(job_id)
        _prog_thr = EmitThrottle(settings.progress_emit_min_interval_seconds)
        _prog_done: list[str] = []

        # ---- Main execute loop (serial) ----
        _last_held = ""          # §17.2556 — the step the last iteration handed back
        while True:
            # ---- Session 4 (short peek only; execute_next_node owns its own sessions) ----
            node = await _peek_next_node(job_id)
            if node is not None and (str(node.get("node_type") or "") == "decision"
                                     or (settings.execution_supervised_runs_enabled and await _hands_on_peek(node, job_id))):
                # §17.1184 — the operator's call, not the model's: ask and stop.
                # §17.1186 — or a step that changes a machine: ask for approval.
                _asked = await _pause_for_decision(job_id)
                if _asked is not None:
                    yield _sse("awaiting_decision", _asked)
                    return
                # §17.1337 — the pause can settle THIS step (§17.1302 records an
                # already-met step done), reopen another, insert a prerequisite or
                # reorder the plan. The peek above is stale by now, and telling the
                # UI that a step started when it will never run leaves it on screen
                # as "running" for good: `node_start` marks it, and only `node_done`
                # or `node_failed` clears it.
                node = await _peek_next_node(job_id)
            if node is not None:
                yield _sse("node_start", {
                    "job_id": job_id,
                    "node_key": node["node_key"],
                    "title": node["title"],
                    "tool": node.get("tool", "LLM"),
                })
                # §17.811 — live progress at node_start: completions so far +
                # the node now running. No tick (no new completion) — snapshot only.
                if _prog is not None:
                    _prog.current_item = node["title"]
                    if _prog_thr.ready():
                        yield _sse("progress", {"job_id": job_id, **_prog.snapshot()})

            # Spawn keepalive so the SSE stream doesn't look dead during long LLM calls.
            keepalive_stop = asyncio.Event()
            _node_start_t = time.monotonic()

            async def _keepalive_loop(keepalive_stop=keepalive_stop, node=node, _node_start_t=_node_start_t):
                # §17.261 — progress watchdog. Each keepalive tick, log a
                # "still_running" line carrying job_id + node_key + elapsed
                # so a hung exec_task is visible in logs without waiting
                # for the 30-min orphan-reset sweep (node_orphan_threshold).
                # Pure observability; does not touch exec_task lifecycle.
                while not keepalive_stop.is_set():
                    try:
                        await asyncio.wait_for(
                            keepalive_stop.wait(),
                            timeout=settings.sse_keepalive_seconds,
                        )
                    except asyncio.TimeoutError:
                        logger.info(
                            "exec_node_still_running: job=%s node=%s elapsed_s=%.1f",
                            job_id,
                            (node["node_key"] if node else "unknown"),
                            time.monotonic() - _node_start_t,
                        )

            keepalive_queue: asyncio.Queue[str] = asyncio.Queue()

            async def _heartbeat_producer(keepalive_stop=keepalive_stop, keepalive_queue=keepalive_queue):
                while not keepalive_stop.is_set():
                    try:
                        await asyncio.wait_for(
                            keepalive_stop.wait(),
                            timeout=settings.sse_keepalive_seconds,
                        )
                    except asyncio.TimeoutError:
                        await keepalive_queue.put(": keepalive\n\n")

            hb_task = asyncio.create_task(_heartbeat_producer())
            ka_task = asyncio.create_task(_keepalive_loop())  # §17.261
            # §17.776 — reuse keepalive_queue as the token sink: it already
            # carries pre-formatted SSE strings drained by the beat loop below,
            # so node_token frames interleave with keepalives on one queue and
            # flush the moment the drain's get() unblocks. token_q=None when the
            # valve is off → execute_next_node takes the non-stream path,
            # byte-identical to pre-§17.776.
            _token_sink = (
                keepalive_queue if settings.node_token_streaming_enabled else None
            )
            exec_task = asyncio.create_task(
                execute_next_node(
                    job_id, model_overrides=model_overrides, token_q=_token_sink,
                )
            )
            try:
                while not exec_task.done():
                    try:
                        beat = await asyncio.wait_for(keepalive_queue.get(), timeout=0.5)
                        yield beat
                    except asyncio.TimeoutError:
                        continue
                # Drain any queued beats produced between last get() and task done.
                while not keepalive_queue.empty():
                    yield keepalive_queue.get_nowait()
                result = await exec_task
            finally:
                keepalive_stop.set()
                hb_task.cancel()
                ka_task.cancel()  # §17.261
                # §17.854 (audit A1/D2) — cancel the node executor too. On a
                # client disconnect a GeneratorExit unwinds this generator while
                # exec_task is mid-LLM; without this the serial path left it
                # running detached (the parallel frontier already cancels its
                # inflight workers at R8), and its late writes would overwrite the
                # cleanup task's cancel marks and could flip the job to
                # 'completed'. On the normal path exec_task is already done, so
                # this is a no-op. Mirror of the §17.812 M1 swallow.
                if not exec_task.done():
                    from app.utils.best_effort import reap_task   # §17.3290 — an error it died of is logged
                    await reap_task(exec_task, where="execute_all_serial_exec_task", log=logger)
                # §17.812 (audit M1) — swallow the children's own cancellation but
                # re-raise a cancel delivered to THIS task (see helper docstring).
                await _await_keepalives_cancelled(hb_task, ka_task)
            status = result.get("status", "unknown")

            # -- terminal: all nodes done --
            if status == "complete":
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                summary = await _build_pipeline_summary(
                    job_id, node_results, elapsed_ms, async_session,
                    extra_fields={"status": "completed"},
                )
                logger.info(
                    "pipeline_completed: job=%s total=%s passed=%s failed=%s duration_ms=%s",
                    job_id, summary["total_nodes"], summary["passed"],
                    summary["failed"], elapsed_ms,
                )
                # §17.811 — force-emit the terminal 100% snapshot (bypass throttle)
                # so a client always sees the run land at complete.
                if _prog is not None:
                    _prog.current_item = None
                    yield _sse("progress", {
                        "job_id": job_id,
                        **_prog.tick(_prog.total, done_items=_prog_done),
                    })
                exit_reason = "finished"                                     # §17.2066
                yield _sse("pipeline_complete", summary)
                return

            # -- terminal: fatal error, blocked, or budget-exhausted (§17.777) --
            if status in ("error", "blocked", "budget_exhausted"):
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                result["nodes_completed"] = len(node_results)
                result["duration_ms"] = elapsed_ms
                yield _sse(status, result)
                return

            # §17.854 (audit A1) — the node was reclaimed/reset out from under
            # this executor (its 'running' write was rejected). Don't append it
            # to node_results or emit a frame; re-loop to claim whatever is next
            # (or fall through to the terminal blocked/complete path).
            # §17.2556 — the step's runner does not answer: the job is blocked on it and the watcher restarts it.
            if status == RUNNER_UNREACHABLE:
                yield _sse("warning", result)
                return

            if status in ("stale", "needs_approval"):
                # §17.2556 (defensive) — a hand-back the pause above did not park comes straight back to this loop,
                # which would claim the same step again with no sleep. The second consecutive hold of one step
                # blocks the job instead of spinning.
                _held_key = str(result.get("node_key") or "")
                if status == "needs_approval" and _held_key and _held_key == _last_held:
                    logger.error("serial_loop_hold_repeated job=%s node=%s", job_id, _held_key)
                    from app.modules import job_state as _js_h
                    async with async_session() as _hdb:
                        await _js_h.transition(_hdb, job_id, to="blocked", expected_from=("running", "executing"),
                                               reason=f"hands_on_step:held_twice:{_held_key}")
                        await _hdb.commit()
                    yield _sse("warning", {
                        "job_id": job_id, "node_key": _held_key, "reason": "held_twice",
                        "message": (f"Step {_held_key} was handed back twice without being asked about, so the "
                                    f"run stopped instead of claiming it again. The job is blocked; Run starts "
                                    f"it again.")})
                    return
                _last_held = _held_key if status == "needs_approval" else ""
                continue
            _last_held = ""

            # -- node executed --
            node_results.append(result)

            if status == "done":
                # §17.509 — a Shell node with no real backend only generated a
                # runbook; flag it so the live ticker doesn't render "✅ complete"
                # for work that was never executed (matches the §17.506 banner).
                _done_tool = (result.get("tool") or "").lower()
                yield _sse("node_done", {
                    "job_id": job_id,
                    "node_key": result.get("node_key"),
                    "title": result.get("title"),
                    "output": result.get("output"),
                    "verified": result.get("verified"),
                    "confidence": result.get("confidence"),
                    "model_used": result.get("model_used"),
                    "tool": result.get("tool"),
                    "runbook_only": _done_tool == "shell" and not settings.shell_tool_enabled,
                    "evidence": result.get("evidence"),  # §17.1040
                })
                # §17.1818 — a review of the earlier job's code adds the fix steps its findings call for, now
                await _add_review_fixes(job_id, result)
                if _prog is not None:  # §17.811
                    _prog_done.append(result.get("title") or result.get("node_key") or "step")
                    snap = _prog.tick(done_items=_prog_done)
                    if _prog_thr.ready():
                        yield _sse("progress", {"job_id": job_id, **snap})
            elif status == "failed":
                _failed_key = result.get("node_key", "")
                _retried = False
                if _quota_hit(result):                           # §17.1889
                    async for _qev in _block_for_quota(job_id, _failed_key, result):
                        yield _qev
                    return
                if retry_budget <= 0:
                    logger.warning(
                        "auto_retry_budget_exhausted: job=%s node=%s cap=%s",
                        job_id, _failed_key, settings.execution_global_retry_cap,
                    )
                else:
                    try:
                        async with async_session() as _retry_db:
                            retry_result = await retry_failed_node(
                                job_id, _failed_key, _retry_db
                            )
                            if retry_result.get("status") == "reset":
                                _retried = True
                                retry_budget -= 1
                                yield _sse("node_retry", {
                                    "job_id": job_id,
                                    "node_key": _failed_key,
                                    "title": result.get("title"),
                                    "retry_count": retry_result.get("retry_count", 0),
                                    "budget_remaining": retry_budget,
                                    "message": "Auto-retrying failed node",
                                })
                                node_results.pop()
                                continue
                    except Exception as _retry_exc:
                        logger.warning(
                            "auto_retry_failed: node=%s error=%s",
                            _failed_key, _retry_exc,
                        )
                yield _sse("node_failed", {
                    "job_id": job_id,
                    "node_key": _failed_key,
                    "title": result.get("title"),
                    "error": result.get("error"),
                    "verification_reason": result.get("verification_reason"),
                    "model_used": result.get("model_used"),
                    "retries_exhausted": not _retried,
                })
                if _prog is not None:  # §17.811 — a terminal failure is a completed unit
                    _prog_done.append(
                        (result.get("title") or _failed_key or "step") + " (failed)"
                    )
                    snap = _prog.tick(done_items=_prog_done)
                    if _prog_thr.ready():
                        yield _sse("progress", {"job_id": job_id, **snap})
            else:
                logger.warning(
                    "Unexpected node status '%s' in execute_all", status
                )
                yield _sse("error", {
                    "message": f"Unexpected status '{status}'",
                    "result": result,
                })
                return

            # -- early exit: auto-completion fired on last node --
            if result.get("job_complete"):
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                early_summary = await _build_pipeline_summary(
                    job_id, node_results, elapsed_ms, async_session,
                )
                if _prog is not None:  # §17.811 — terminal snapshot
                    yield _sse("progress", {
                        "job_id": job_id,
                        **_prog.tick(_prog.total, done_items=_prog_done),
                    })
                exit_reason = "finished"                                     # §17.2066
                yield _sse("pipeline_complete", early_summary)
                return

    except asyncio.CancelledError as _cancelled:
        # Client disconnect / stream aclose(). Cleanup in finally, then re-raise.
        # X.24 post-live-verification: do NOT yield ``execution_cancelled``
        # here. In production, CancelledError only fires on real client
        # disconnect (the consumer is gone), and yielding suspends the
        # generator until garbage collection — which delays cleanup
        # arbitrarily and leaves the slot + DB row leaked. The docstring's
        # ``execution_cancelled`` event becomes effectively dead in production
        # but harmless; the SSE stream is closed at the disconnect anyway.
        # §17.2131 — a graceful restart (run_broker.shutdown_all) is not a cancel: name it, and the cleanup leaves
        # the job `running` for the next boot's crash-resume instead of stranding it as `cancelled`.
        from app.modules import run_broker as _rb
        exit_reason = "shutdown" if _rb.stopped_for_shutdown(job_id) else "cancelled"
        exit_exception = _cancelled
        logger.info("execute_all_nodes_cancelled: job=%s reason=%s", job_id, exit_reason)
    except Exception as _exc:
        # Unexpected runtime error. Emit SSE (best-effort), cleanup in finally.
        exit_reason = "exception"
        exit_exception = _exc
        logger.exception("execute_all_nodes_failed: job=%s", job_id)
        try:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            yield _sse("execution_failed", {
                "job_id": job_id,
                "status": "failed",
                "message": f"Execution failed: {_exc}",
                "nodes_completed": len(node_results),
                "duration_ms": elapsed_ms,
            })
        except Exception as sse_exc:  # stream may already be closed
            from app.utils.best_effort import note_swallowed
            note_swallowed("execution_failed_frame_not_sent", sse_exc, log=logger, job=job_id)
    finally:
        # Cleanup is gated on ``_owns_job_running`` — a Session 1 guard
        # rejection means the row's 'running' status belongs to another
        # runner, and flipping it would corrupt that runner's job. Clean
        # exits (return inside main loop) already set 'completed'/'blocked'
        # via execute_next_node, so the cleanup is a no-op for them
        # (current_status != 'running').
        #
        # Spawned as a detached task because awaits inside this finally
        # were interrupted by re-entrant cancellation in live verification,
        # leaving the DB cleanup half-done and the slot leaked. The
        # detached task is independent of the cancelled request task
        # and runs to completion. Tests use ``drain_cleanup_tasks()``.
        if _owns_job_running:
            _spawn_cleanup_task(job_id, exit_reason)

        # X.24: release the process-wide slot before any re-raise so a
        # queued run can pick up immediately. Always reached because the
        # outer try wraps Sessions 1-3 + main loop. Sync release is safe
        # under cancellation; the spawned cleanup task above is async.
        _release_slot()

        # Re-raise CancelledError so the framework knows we were cancelled.
        if exit_reason in ("cancelled", "shutdown") and exit_exception is not None:
            raise exit_exception
