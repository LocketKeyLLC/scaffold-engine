"""
Step 21: Execution Handler Module
Interactive execution control — status, next-node identification, retry, resume.
"""

import logging
from typing import Literal
from uuid import UUID
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.modules.recovery import next_actions_for

logger = logging.getLogger("scaffold.execution_handler")


#: §17.1214 — past this an ETA carries no information; the surface says nothing.
_ETA_MAX_MS = 7 * 24 * 60 * 60 * 1000

_TERMINAL_JOB_STATUSES = {"completed", "failed", "cancelled", "blocked"}


def _compute_read_progress(rows, job_status: str | None = None) -> dict | None:
    """§17.811 — derive a progress + ETA snapshot from ``dag_nodes`` timestamps.

    Compute-on-read (NO persistence, no write-race): mean wall-clock duration of
    nodes that recorded ``started_at``+``completed_at``, times the remaining node
    count. Returns None for trivial (<2 node) DAGs. The shape mirrors
    ``app.utils.progress.ProgressTracker.snapshot()`` so read + live consumers
    share one contract. ETA is None until at least one node has a duration and
    while work remains but no rate is known yet, and is suppressed once the job
    is terminal (a finished job must not advertise "time left").
    """
    from app.utils.progress import humanize_ms

    total = len(rows)
    if total < 2:
        return None
    terminal = {"done", "failed", "skipped"}
    completed = sum(1 for r in rows if r.status in terminal)
    # §17.812 (audit M2) — elapsed-RATE ETA, concurrency-correct. The old
    # mean-node-duration × remaining ignored parallelism: under the parallel
    # frontier it over-estimated by ~inflight-cap× and diverged (by ~cap×) from
    # the live SSE ETA for the SAME job. The wall-clock SPAN of the timed nodes ÷
    # their count is the effective per-node wall time (already ÷ concurrency);
    # × remaining. Uses only DB timestamps (no now()/tz mix).
    starts, ends, done_timed = [], [], 0
    for r in rows:
        _s = getattr(r, "started_at", None)
        _c = getattr(r, "completed_at", None)
        if _s and _c and _c >= _s:
            starts.append(_s)
            ends.append(_c)
            done_timed += 1
    remaining = max(0, total - completed)
    is_terminal = job_status in _TERMINAL_JOB_STATUSES
    eta_ms = None
    if done_timed > 0 and remaining > 0 and not is_terminal:
        # §17.1214 — the BUSY wall time, not the calendar span.
        #
        # §17.812 replaced mean-duration × remaining with the span from the
        # first start to the last finish, because that is concurrency-correct.
        # It is also idle-correct only if the work never stopped. On an assist
        # job the operator executes steps over DAYS with sleep in between, and
        # the span swallows every gap: live, 117 timed nodes across ~5 days and
        # 15 remaining produced "~1540h 53m left" — 64 days, printed next to a
        # progress bar, which is worse than printing nothing.
        #
        # Merging the node intervals keeps §17.812's property (overlapping work
        # counts once) and drops the gaps between them.
        merged_ms, cur_s, cur_e = 0.0, None, None
        for st_, en_ in sorted(zip(starts, ends, strict=True)):   # appended in one loop
            if cur_e is None or st_ > cur_e:
                if cur_e is not None:
                    merged_ms += (cur_e - cur_s).total_seconds() * 1000.0
                cur_s, cur_e = st_, en_
            else:
                cur_e = max(cur_e, en_)
        if cur_e is not None:
            merged_ms += (cur_e - cur_s).total_seconds() * 1000.0
        if merged_ms > 0:
            eta_ms = int(merged_ms / done_timed * remaining)
        # Beyond a week it is not an estimate, it is a number. Say nothing.
        if eta_ms is not None and eta_ms > _ETA_MAX_MS:
            eta_ms = None
    pct = int(round(100.0 * completed / total))
    running = next((r.title for r in rows if r.status == "running"), None)
    eta_human = ("~" + humanize_ms(eta_ms)) if eta_ms is not None else None
    summary = f"{completed}/{total} nodes · {pct}%"
    if eta_human:
        summary += f" · {eta_human} left"
    return {
        "phase": "executing",
        "label": "Executing DAG",
        "unit": "nodes",
        "completed": completed,
        "total": total,
        "pct": pct,
        "eta_ms": eta_ms,
        "eta_human": eta_human,
        "current_item": running,
        "summary": summary,
        "soft": False,
    }


async def execution_status(job_id: UUID, db: AsyncSession) -> dict:
    """Get current execution state: job status + all nodes with actionable next."""
    # Job info
    # Sprint X.2 — `compiled_output_synthesized` surfaces whether the
    # stored compiled_output is the LLM-synthesized narrative (W.7) or
    # the raw heuristic body. Lets clients render a "synthesized by LLM"
    # badge when appropriate.
    # Sprint X.6 — `compile_synthesis_override` surfaces the current per-
    # job opt-in knob (NULL = inherit settings.compile_synthesis_enabled).
    # Distinct semantic from `synthesized` above: the override describes
    # the decision *for the next compile*, while `synthesized` records
    # what *the last compile actually did*.
    job_result = await db.execute(
        text(
            "SELECT id, title, status, compiled_output, "
            "       compiled_output_synthesized, "
            "       compile_synthesis_override, "
            "       error_summary, completed_at, job_type "
            "FROM jobs WHERE id = :job_id"
        ),
        {"job_id": str(job_id)}
    )
    job = job_result.fetchone()
    if not job:
        return {"error": f"Job {job_id} not found"}

    # §17.528 — an umbrella (task decomposition) has no DAG; report the
    # rollup of its component children instead of an empty node view.
    if getattr(job, "job_type", "legacy") == "umbrella":
        return await _umbrella_status(job_id, job, db)

    # All nodes
    nodes_result = await db.execute(
        text("""
            SELECT node_key, title, status, execution_order, depends_on,
                   assigned_model, last_verification_reason,
                   COALESCE(is_deliverable, FALSE) AS is_deliverable,
                   confidence, tool, started_at, completed_at, evidence
            FROM dag_nodes
            WHERE job_id = :job_id
            ORDER BY execution_order
        """),
        {"job_id": str(job_id)}
    )
    rows = nodes_result.fetchall()

    # #7.6 — "skipped" nodes satisfy downstream deps_met; otherwise skipping
    # a single node would lock the whole downstream chain forever.
    satisfied_keys = {r.node_key for r in rows if r.status in ("done", "skipped")}
    nodes = []
    next_node = None

    for r in rows:
        deps = r.depends_on or []
        deps_met = all(d in satisfied_keys for d in deps)
        # #7.7 — only "pending" is actionable via /execute. Failed nodes
        # require an explicit /exec/retry — "actionable" must mean "something
        # /execute will pick up," and /execute never re-picks failed without
        # explicit retry.
        is_actionable = r.status == "pending" and deps_met

        node = {
            "node_key": r.node_key,
            "title": r.title,
            "status": r.status,
            "execution_order": r.execution_order,
            "depends_on": deps,
            "deps_met": deps_met,
            "actionable": is_actionable,
            "assigned_model": r.assigned_model,
            # §17.450 (Phase B / B3) — surface WHY a node failed to the web +
            # CLI exec-status consumers (dag_nodes.last_verification_reason).
            "failure_reason": r.last_verification_reason,
            # §17.1040 — the §17.1039 evidence report (unsupported / plan-only
            # values, command shape, citation score, regenerated). Rendered
            # by the SPA Run tab and the CLI; NULL before the node ran.
            "evidence": r.evidence,
            # §17.480 — surface the node-overhaul signals to the web detail
            # page: the §17.475 deliverable marker, §17.477 verifier
            # confidence, and the tool so the UI can badge each node.
            "is_deliverable": bool(r.is_deliverable),
            "confidence": r.confidence,
            "tool": r.tool,
            # §17.811 — per-node timing, previously captured but never surfaced.
            # Feeds the compute-on-read ETA below and lets the web/CLI show
            # per-node durations. getattr so a SimpleNamespace mock row that omits
            # the columns degrades to None (mirrors the job.* access pattern below).
            "started_at": (
                _s.isoformat() if (_s := getattr(r, "started_at", None)) else None
            ),
            "completed_at": (
                _c.isoformat() if (_c := getattr(r, "completed_at", None)) else None
            ),
        }
        nodes.append(node)

        if is_actionable and next_node is None:
            next_node = node

    counts = {}
    for r in rows:
        counts[r.status] = counts.get(r.status, 0) + 1

    # Audit item 10: surface the per-status next-action registry as a
    # structured field in the response. Pick the most informative
    # node_key for substitution — failed nodes drive retry/skip
    # suggestions; blocked next; running last as a stuck-node hint.
    failed_node = next(
        (n["node_key"] for n in nodes if n["status"] == "failed"), None,
    )
    blocked_node = next(
        (n["node_key"] for n in nodes
         if n["status"] == "pending" and not n["deps_met"]), None,
    )
    running_node = next(
        (n["node_key"] for n in nodes if n["status"] == "running"), None,
    )
    # §17.599 — for assisted_* statuses, resolve the real assist session id so
    # the {session_id} recovery links don't point at the job id (they differ,
    # so the job-id link 404s). Only queried on the assist branch.
    session_id = None
    if str(job.status).startswith("assisted_"):
        session_id = (await db.execute(
            text(
                "SELECT id FROM assist_sessions WHERE job_id = :jid "
                "AND status IN ('active', 'paused') "
                "ORDER BY last_activity_at DESC LIMIT 1"
            ),
            {"jid": str(job_id)},
        )).scalar()
    actions = next_actions_for(
        job.status,
        str(job_id),
        failed_node_key=failed_node,
        blocked_node_key=blocked_node,
        running_node_key=running_node,
        error_summary=getattr(job, "error_summary", None),
        session_id=str(session_id) if session_id else None,
    )

    # Sprint J.3.b — surface a lightweight cost/latency totals block.
    # Single SUM query against llm_call_logs; zero shape if telemetry
    # hasn't recorded anything for this job yet (fail-open). The
    # detailed per-(provider, model) breakdown lives at the dedicated
    # /jobs/{id}/costs endpoint; /exec/status keeps it summary-only so
    # the hot status path stays cheap.
    from app.modules.cost_rollup import get_job_cost_totals
    cost_totals = await get_job_cost_totals(str(job_id), db)

    return {
        "job_id": str(job_id),
        "job_title": job.title,
        "job_status": job.status,
        "error_summary": getattr(job, "error_summary", None),
        # §17.467 — surface the §17.466 completion timestamp to the web detail
        # page + SDK/CLI. None until the job reaches a terminal state (the
        # trg_jobs_completed_at invariant); ISO-8601 string when set. getattr
        # (not job.completed_at) mirrors the error_summary access above so a
        # SimpleNamespace mock row that omits the column degrades to None
        # instead of AttributeError.
        "completed_at": (
            _completed_at.isoformat()
            if (_completed_at := getattr(job, "completed_at", None))
            else None
        ),
        "compiled_output": job.compiled_output,
        "synthesized": bool(job.compiled_output_synthesized),
        "synthesis_override": job.compile_synthesis_override,
        "counts": counts,
        "total_nodes": len(nodes),
        "next_node": next_node,
        "next_actions": actions,
        "nodes": nodes,
        "costs": cost_totals,
        # §17.811 — compute-on-read progress + ETA (from dag_nodes timestamps).
        # None for trivial DAGs / when the valve is off; reconnecting clients and
        # pollers read ETA here without any persisted snapshot.
        "progress": (
            _compute_read_progress(rows, job.status)
            if settings.progress_eta_enabled else None
        ),
    }


async def _umbrella_status(job_id: UUID, job, db: AsyncSession) -> dict:
    """§17.528 — rollup view for an umbrella (decomposition parent): its
    component children and their live statuses. Keeps the standard
    ``execution_status`` keys (nodes=[], counts={}, …) so existing SDK/pipeline
    readers don't KeyError, and adds ``job_type='umbrella'`` + ``children``."""
    rows = (await db.execute(
        text("""
            SELECT id, title, status, component_index
            FROM jobs WHERE parent_job_id = :u
            ORDER BY component_index
        """),
        {"u": str(job_id)},
    )).fetchall()
    children = [{
        "job_id": str(r.id),
        "title": r.title,
        "status": r.status,
        "component_index": r.component_index,
    } for r in rows]
    return {
        "job_id": str(job_id),
        "job_title": job.title,
        "job_status": job.status,
        "job_type": "umbrella",
        "error_summary": getattr(job, "error_summary", None),
        "completed_at": (
            _completed_at.isoformat()
            if (_completed_at := getattr(job, "completed_at", None))
            else None
        ),
        # §17.533 — the assembled umbrella deliverable (set by _rollup_umbrella
        # on completion); None until the umbrella finalizes to 'completed'.
        "compiled_output": getattr(job, "compiled_output", None),
        "synthesized": False,
        "synthesis_override": None,
        "children": children,
        "children_total": len(children),
        "children_completed": sum(1 for c in children if c["status"] == "completed"),
        "counts": {},
        "total_nodes": 0,
        "next_node": None,
        "next_actions": [],
        "nodes": [],
    }


async def node_outputs(job_id: UUID, db: AsyncSession) -> dict:
    """Per-node output text for a job — backs ``GET /exec/nodes/{job_id}``.

    §17.471 — ``/exec/status`` is deliberately summary-only (the hot
    status path: counts + node statuses, no output bodies), and the
    compiled deliverable can omit most nodes: ``execution_compile``
    Strategy 0 joins only the ``is_output_node`` DAG leaves, so a 10-node
    job whose leaf-set is ``{T4, T10}`` produces a ``compiled_output``
    containing just those two. Operators who wanted every node's full
    work product (T1..Tn) had no way to retrieve it from chat — neither
    ``/results`` (compiled deliverable) nor ``/exec status`` (status
    table, no bodies) surfaced it.

    This returns each node's ``output_text`` verbatim plus its
    ``is_output_node`` flag (which ``/exec/status`` also omits) so the
    ``scaffold_router`` ``/results <job_id> nodes`` view can render each
    node individually and mark which ones fed the compiled deliverable.
    """
    job_result = await db.execute(
        text("SELECT id, title, status FROM jobs WHERE id = :job_id"),
        {"job_id": str(job_id)},
    )
    job = job_result.fetchone()
    if not job:
        return {"error": f"Job {job_id} not found"}

    nodes_result = await db.execute(
        text("""
            SELECT node_key, title, status, execution_order,
                   is_output_node, COALESCE(is_deliverable, FALSE) AS is_deliverable,
                   output_text
            FROM dag_nodes
            WHERE job_id = :job_id
            ORDER BY execution_order, node_key
        """),
        {"job_id": str(job_id)},
    )
    rows = nodes_result.fetchall()

    nodes = []
    for r in rows:
        out = r.output_text or ""
        nodes.append({
            "node_key": r.node_key,
            "title": r.title,
            "status": r.status,
            "execution_order": r.execution_order,
            "is_output_node": bool(r.is_output_node),
            # §17.475 — the model-asserted deliverable marker; lets the
            # /results <id> nodes view distinguish THE deliverable from leaves.
            "is_deliverable": bool(r.is_deliverable),
            "output_text": out,
            "output_len": len(out),
        })

    return {
        "job_id": str(job_id),
        "job_title": job.title,
        "job_status": job.status,
        "total_nodes": len(nodes),
        "nodes": nodes,
    }


# ---------------------------------------------------------------------------
# Resume — cancelled → executing
# ---------------------------------------------------------------------------

ResumeOutcome = Literal["resumed", "not_found", "wrong_status"]


async def resume_cancelled_job(
    job_id: UUID, db: AsyncSession,
) -> dict:
    """Atomically transition a cancelled job back to ``executing``.

    The UPDATE is gated on ``status = 'cancelled'``; two concurrent
    callers cannot both win because the WHERE clause matches at most
    one row state. Returns:

    - ``{"outcome": "resumed", "job_id": str, "prior_status": "cancelled"}`` on success
    - ``{"outcome": "wrong_status", "job_id": str, "current_status": str}`` when the
      job exists but is not cancelled (already executing, completed,
      failed, etc.)
    - ``{"outcome": "not_found", "job_id": str}`` when no row matches the ID

    Resumption is intentionally idempotent at the data layer:
    ``execute_all_nodes`` is already idempotent over completed nodes (it
    uses their outputs as upstream context for downstream nodes), so the
    caller can re-fire ``/execute/all`` after this returns ``resumed``
    and pick up from the last pending node.
    """
    result = await db.execute(
        text(
            "UPDATE jobs "
            "SET status = 'executing', error_summary = NULL, updated_at = NOW() "  # §17.2108
            "WHERE id = :job_id AND status = 'cancelled' "
            "RETURNING id"
        ),
        {"job_id": str(job_id)},
    )
    row = result.fetchone()
    if row is not None:
        await db.commit()
        logger.info("job_resumed job_id=%s", job_id)
        return {
            "outcome": "resumed",
            "job_id": str(job_id),
            "prior_status": "cancelled",
        }

    # No row updated. Two reasons: (a) job doesn't exist, (b) job exists
    # but isn't cancelled. Distinguish so the caller can emit the right
    # HTTP status.
    await db.rollback()
    status_result = await db.execute(
        text("SELECT status FROM jobs WHERE id = :job_id"),
        {"job_id": str(job_id)},
    )
    current = status_result.fetchone()
    if current is None:
        return {"outcome": "not_found", "job_id": str(job_id)}
    return {
        "outcome": "wrong_status",
        "job_id": str(job_id),
        "current_status": current.status,
    }


# ---------------------------------------------------------------------------
# §17.322 — operator-driven job cancellation (symmetric to resume above)
# ---------------------------------------------------------------------------

# Statuses where ``cancel`` is a no-op (already in a terminal state where
# transitioning to ``cancelled`` is either wrong or already done).
# ``cancelled`` itself is intentionally NOT here — repeating /cancel on an
# already-cancelled job is idempotent OK, not 409.
_NON_CANCELLABLE_STATUSES: tuple[str, ...] = ("completed", "failed")


#: §17.2207 — the reason a cancel records when the operator gives none
OPERATOR_CANCEL_REASON = "cancelled by the operator (POST /jobs/{id}/cancel)"


async def cancel_active_job(
    job_id: UUID, db: AsyncSession, *, reason: str | None = None, superseded_by: str | None = None,
) -> dict:
    """Atomically transition a non-terminal job to ``cancelled``.

    The UPDATE is gated on ``status NOT IN ('completed','failed','cancelled')``
    so two concurrent /cancel calls cannot both win and so an
    already-terminal job is not mutated. Returns:

    - ``{"outcome": "cancelled", "job_id": str, "status_before": <prior>}``
      on a successful active→cancelled flip
    - ``{"outcome": "already_cancelled", "job_id": str}`` when the job
      was already ``cancelled``; idempotent OK at the data layer (the
      router maps this to 200 with a different message)
    - ``{"outcome": "wrong_status", "job_id": str, "current_status": str}``
      when the job is in a terminal non-cancellable state
      (``completed`` or ``failed``)
    - ``{"outcome": "not_found", "job_id": str}`` when no row matches

    **Why the existing ``_cancel_job`` in ideation_workflow.py isn't reused.**
    That helper is a fire-and-forget UPDATE used only on the Phase-2
    client_disconnect path; it has no status guard, no outcome
    discrimination, and writes ``error_summary``. The operator-driven
    /cancel path needs the three-outcome shape (so the router can map
    400/404/409 + idempotent 200) AND must NOT clobber error_summary on
    jobs that have a real failure reason already stored.

    **Concurrency.** Two concurrent /cancel calls on the same job: only
    one matches the WHERE clause; the other falls through to the
    ``already_cancelled`` branch via the post-rollback status SELECT.
    A /cancel racing an ``/execute/all`` SSE worker: the worker's next
    DB write (status='running' on a node-complete) sees the cancellation
    via the status check at the top of the execution loop — see
    execute_all_nodes' precondition probe.
    """
    # CTE captures the prior status atomically with the UPDATE — needed
    # because UPDATE ... RETURNING reflects the NEW row, not the old.
    # The FOR UPDATE inside the CTE serializes concurrent /cancel calls
    # so the second caller falls through to the already_cancelled branch.
    result = await db.execute(
        text(
            "WITH prior AS ("
            "  SELECT id, status AS prior_status FROM jobs "
            "  WHERE id = :job_id FOR UPDATE"
            ") "
            "UPDATE jobs "
            "SET status = 'cancelled', updated_at = NOW(), "
            "    status_reason = :reason, superseded_by = :superseded_by "   # §17.2207
            "FROM prior "
            "WHERE jobs.id = prior.id "
            "  AND jobs.status NOT IN ('completed','failed','cancelled') "
            "RETURNING jobs.id, prior.prior_status"
        ),
        {"job_id": str(job_id), "reason": (reason or "").strip()[:1000] or OPERATOR_CANCEL_REASON,
         "superseded_by": superseded_by},
    )
    row = result.fetchone()
    if row is not None:
        await db.commit()
        logger.info(
            "job_cancelled job_id=%s prior_status=%s",
            job_id, row.prior_status,
        )
        return {
            "outcome": "cancelled",
            "job_id": str(job_id),
            "status_before": row.prior_status,
            "status_after": "cancelled",
        }

    # No row updated. Three reasons: (a) job doesn't exist, (b) job
    # exists and is already cancelled (idempotent OK), (c) job exists
    # and is in a terminal non-cancellable state. Distinguish via a
    # post-rollback status SELECT.
    await db.rollback()
    status_result = await db.execute(
        text("SELECT status FROM jobs WHERE id = :job_id"),
        {"job_id": str(job_id)},
    )
    current = status_result.fetchone()
    if current is None:
        return {"outcome": "not_found", "job_id": str(job_id)}
    if current.status == "cancelled":
        return {
            "outcome": "already_cancelled",
            "job_id": str(job_id),
            "status_before": "cancelled",
            "status_after": "cancelled",
        }
    # status is 'completed' or 'failed' — terminal, non-cancellable.
    return {
        "outcome": "wrong_status",
        "job_id": str(job_id),
        "current_status": current.status,
    }
