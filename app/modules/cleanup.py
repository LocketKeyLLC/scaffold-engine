"""
cleanup.py — Periodic stale-job reaper.

Runs every `settings.cleanup_interval_seconds`, marks stuck jobs terminal.
State-aware thresholds:
  - running (a run owns it; §17.1728)         -> settings.stale_threshold_minutes (default 30)  -> failed
  - researching / refining (jobs)             -> settings.long_phase_stale_minutes (default 45)  -> failed
  - planning (jobs)                           -> settings.planning_stale_minutes (default 60)    -> cancelled
  - research_sessions pending/running         -> settings.stale_threshold_minutes               -> failed
  - research_sessions paused past expiry      -> immediate                                       -> cancelled
One eager sweep runs at task start before entering the sleep loop.

§17.422 — ``planning`` is deliberately NOT in the long-phase ``failed``
sweep: it has its own ``planning_stale_minutes`` threshold and ends
``cancelled`` (a softer outcome than ``failed``). Pre-§17.422 ``planning``
WAS in the long-phase IN-list, and since ``_REAP_LONG_PHASE`` runs before
``_REAP_PLANNING`` in the same transaction, it shadowed the planning reaper
under every sane config (default 45<60; live 1440==1440) — planning jobs
silently went ``failed`` and ``planning_stale_minutes`` was inert.
"""
import asyncio
import logging
from typing import Set

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import async_session
from app.modules.node_liveness import last_beat_sql
from app.utils.staleness import sweep_expired

logger = logging.getLogger(__name__)

_background_tasks: Set[asyncio.Task] = set()


# §17.2135 — a step is orphaned when its executor stopped BEATING, not when it started long ago. This read
# `started_at` alone, so every step running past the threshold (30 min) went back to `pending` under a live executor
# -- and this host lets one node run 24 h (NODE_TIMEOUT_SECONDS=86400): the serial loop's final write was refused
# (`stale`) and it claimed the step again, forever; the parallel frontier ran it twice, Shell side effects included.
# `execute_next_node` now touches its job's running steps every node_liveness.NODE_HEARTBEAT_SECONDS; a dead
# executor's step ages out exactly as before.
_REAP_ORPHAN_NODES_SQL = f"""
    UPDATE dag_nodes
    SET status = 'pending',
        updated_at = NOW()
    WHERE status = 'running'
      AND started_at IS NOT NULL
      AND {last_beat_sql()} < NOW() - make_interval(mins => :threshold_min)
    RETURNING id, job_id, node_key
"""  # noqa: S608 — last_beat_sql() constant

_REFRESH_PARENT_JOBS_SQL = """
    UPDATE jobs
    SET updated_at = NOW()
    WHERE id = ANY(CAST(:job_ids AS uuid[]))
      AND status IN ('running', 'executing')
    RETURNING id
"""

# §17.1728 — only a job a run OWNS (`running`) can be stuck in one; `executing` is a plan waiting for the
# operator (a plan-only approval, a finished decision step) and failing it after the threshold failed the
# operator's own unreviewed plan. Same vocabulary as the startup sweeps (execution_resume.MID_RUN_STATUSES).
_REAP_RUNNING_SQL = """
    UPDATE jobs
    SET status = 'failed',
        error_summary = :msg,
        updated_at = NOW()
    WHERE status IN ('running')
      AND updated_at < NOW() - make_interval(mins => :threshold_min)
      AND NOT EXISTS (
          SELECT 1 FROM dag_nodes
          WHERE dag_nodes.job_id = jobs.id
            AND dag_nodes.status = 'running'
      )
    RETURNING id
"""

# Assist Mode: jobs in 'assisted_*' statuses are user-driven and not
# touched by the running/long-phase reapers above (their WHERE clauses
# already exclude assisted_* implicitly because the IN-list is
# whitelisted). This separate reaper finalises ABANDONED assist sessions
# only — those whose `last_activity_at` is older than
# settings.assist_idle_threshold_days. The owning job is moved to
# 'cancelled' with an explicit error_summary.
_REAP_ABANDONED_ASSIST_SQL = """
    WITH stale AS (
        SELECT s.id AS session_id, s.job_id
        FROM assist_sessions s
        WHERE s.status IN ('active', 'paused')
          AND s.last_activity_at < NOW() - make_interval(days => :threshold_days)
    ),
    closed_sessions AS (
        UPDATE assist_sessions
        SET status = 'abandoned',
            completed_at = NOW(),
            updated_at = NOW()
        WHERE id IN (SELECT session_id FROM stale)
        RETURNING id
    )
    UPDATE jobs
    SET status = 'cancelled',
        error_summary = COALESCE(error_summary,
            'Assist session abandoned (idle > threshold)'),
        updated_at = NOW()
    WHERE id IN (SELECT job_id FROM stale)
      AND status IN ('assisted_executing', 'assisted_running', 'assisted_paused')
    RETURNING id
"""

_REAP_LONG_PHASE_SQL = """
    UPDATE jobs
    SET status = 'failed',
        error_summary = :msg,
        updated_at = NOW()
    WHERE status IN ('researching', 'refining')
      AND updated_at < NOW() - make_interval(mins => :threshold_min)
    RETURNING id
"""

# §17.422 — dedicated 'planning' reaper. MUST NOT add 'planning' to
# _REAP_LONG_PHASE's IN-list above: that reaper runs first in the same
# transaction, so it would set the job 'failed' before this 'cancelled'
# UPDATE could match (the shadow this entry fixes). Planning gets a softer
# 'cancelled' outcome on its own planning_stale_minutes threshold.
_REAP_PLANNING_SQL = """
    UPDATE jobs
    SET status = 'cancelled',
        error_summary = COALESCE(error_summary,
            'Stale planning state — exceeded planning_stale_minutes'),
        updated_at = NOW()
    WHERE status = 'planning'
      AND updated_at < NOW() - make_interval(mins => :threshold_min)
    RETURNING id
"""

_REAP_AWAITING_CONFIRMATION_SQL = """
    UPDATE jobs
    SET status = 'cancelled',
        error_summary = 'Awaiting confirmation gate timeout (no user reply)',
        updated_at = NOW()
    WHERE status = 'awaiting_confirmation'
      AND updated_at < NOW() - make_interval(mins => :threshold_min)
    RETURNING id
"""

_REAP_RESEARCH_SESSIONS_SQL = """
    UPDATE research_sessions
    SET status = 'failed',
        error_message = COALESCE(error_message, :msg),
        updated_at = NOW(),
        completed_at = NOW()
    WHERE status IN ('pending', 'running')
      AND last_activity_at < NOW() - make_interval(mins => :threshold_min)
    RETURNING id
"""
# Sprint X.5 — switched from `updated_at` to `last_activity_at` so a metadata
# touch (rename, reaper-bump, pre-migration-sweep) doesn't mask a genuinely
# idle research session. Migration 028 added the column + a partial index
# (status, last_activity_at DESC) WHERE status IN ('pending','running').
# The listing endpoint still ORDERs by `updated_at DESC` (different
# semantic: "last touched" for the UI vs. "last meaningful activity" for
# the reaper) — both indexes are kept.

_REAP_PAUSED_RESEARCH_SQL = """
    UPDATE research_sessions
    SET status = 'cancelled',
        error_message = COALESCE(error_message, :msg),
        updated_at = NOW(),
        completed_at = NOW()
    WHERE status = 'paused_awaiting_reply'
      AND pause_expires_at IS NOT NULL
      AND pause_expires_at < NOW()
    RETURNING id
"""


# §17.527 — umbrella-finalize sweep (task decomposition). An umbrella stays
# 'aggregating' while children run; normally a child rolls it up on finish
# (decomposition._rollup_umbrella). This is the SAFETY NET for when a child is
# terminated by the reaper above (which doesn't call the rollup) — and a
# backstop for any missed rollup write. Runs AFTER the child reapers in the same
# transaction so children failed this cycle already read as terminal. Umbrellas
# are otherwise inert: 'aggregating' is in NO other reaper whitelist by design.
_REAP_STALE_UMBRELLA_SQL = """
    UPDATE jobs u
    SET status = CASE
            WHEN EXISTS (
                SELECT 1 FROM jobs c
                WHERE c.parent_job_id = u.id AND c.status = 'completed'
            ) THEN 'completed' ELSE 'failed' END,
        updated_at = NOW()
    WHERE u.job_type = 'umbrella'
      AND u.status = 'aggregating'
      AND (
          -- normal: has children and they're all terminal -> finalize now
          (EXISTS (SELECT 1 FROM jobs c WHERE c.parent_job_id = u.id)
           AND NOT EXISTS (
               SELECT 1 FROM jobs c
               WHERE c.parent_job_id = u.id
                 AND c.status NOT IN ('completed', 'failed', 'cancelled', 'blocked')
           ))
          -- §17.532 — orphan: ZERO children (e.g. all detached via the 053
          -- ON DELETE SET NULL FK) and stale -> 'failed' instead of hanging forever
          OR (NOT EXISTS (SELECT 1 FROM jobs c WHERE c.parent_job_id = u.id)
              AND u.updated_at < NOW() - make_interval(mins => :stale_min))
      )
    RETURNING id
"""

# §17.532 — stranded-component sweep. A component child whose driving background
# task died (process restart) sits in an early phase with nothing advancing it.
# The generic reapers only catch these at 26-72h; this fails them far sooner
# (decompose_component_stale_minutes, default 180) so the umbrella sweep — which
# runs right after — can finalize the umbrella promptly. 'running'/'executing'
# are deliberately excluded (the orphan-node + running reapers handle those).
_REAP_STRANDED_COMPONENT_SQL = """
    UPDATE jobs
    SET status = 'failed',
        error_summary = COALESCE(error_summary,
            'component stranded in early phase (likely process restart); reaped'),
        updated_at = NOW()
    WHERE job_type = 'component'
      AND status IN ('refining', 'awaiting_confirmation', 'researching', 'planning')
      AND updated_at < NOW() - make_interval(mins => :stale_min)
    RETURNING id
"""


async def reap_stale_jobs(db: AsyncSession) -> dict:
    """Unified stale-job reaper. Returns counts of reaped jobs.

    Replaces SQLAlchemy `rowcount` (driver-dependent for UPDATE...RETURNING on
    asyncpg) with an explicit `len(await r.fetchall())`.
    """
    base_min = settings.stale_threshold_minutes
    long_min = settings.long_phase_stale_minutes
    plan_min = settings.planning_stale_minutes
    awaiting_min = settings.awaiting_confirmation_stale_minutes
    orphan_min = settings.node_orphan_threshold_minutes

    # Stage 0 — reset orphaned dag_nodes (executor died mid-run).
    # Must run BEFORE the job reapers: _REAP_RUNNING_SQL refuses to fail a
    # job with a running node, so an orphaned node permanently locks its
    # parent. Reset → 'pending' lets /execute/all resume on next invocation.
    r0 = await db.execute(
        text(_REAP_ORPHAN_NODES_SQL),
        {"threshold_min": orphan_min},
    )
    orphan_rows = r0.fetchall()
    orphan_nodes_reset = len(orphan_rows)

    if orphan_nodes_reset:
        # Touch parent jobs so the next reap cycle doesn't immediately fail
        # the freshly-recovered job (which still sits in 'executing').
        affected_job_ids = list({str(row.job_id) for row in orphan_rows})
        await db.execute(
            text(_REFRESH_PARENT_JOBS_SQL),
            {"job_ids": affected_job_ids},
        )
        for row in orphan_rows:
            logger.warning(
                "orphan_node_reset job_id=%s node_key=%s threshold_min=%d",
                row.job_id, row.node_key, orphan_min,
            )


    r1 = await db.execute(
        text(_REAP_RUNNING_SQL),
        {
            "msg": f"Job timed out after {base_min} minutes of inactivity",
            "threshold_min": base_min,
        },
    )
    running_failed = len(r1.fetchall())

    r2 = await db.execute(
        text(_REAP_LONG_PHASE_SQL),
        {
            "msg": f"Long-phase job timed out after {long_min} minutes of inactivity",
            "threshold_min": long_min,
        },
    )
    long_phase_failed = len(r2.fetchall())

    r3 = await db.execute(
        text(_REAP_PLANNING_SQL),
        {"threshold_min": plan_min},
    )
    planning_cancelled = len(r3.fetchall())

    r3b = await db.execute(
        text(_REAP_AWAITING_CONFIRMATION_SQL),
        {"threshold_min": awaiting_min},
    )
    awaiting_cancelled = len(r3b.fetchall())
    r4 = await db.execute(
        text(_REAP_RESEARCH_SESSIONS_SQL),
        {
            "msg": f"Research session timed out after {base_min} minutes of inactivity",
            "threshold_min": base_min,
        },
    )
    research_failed = len(r4.fetchall())

    r5 = await db.execute(
        text(_REAP_PAUSED_RESEARCH_SQL),
        {"msg": "Pause expired before user reply received"},
    )
    paused_cancelled = len(r5.fetchall())

    # Assist Mode idle sweep — long-threshold cancellation of abandoned
    # sessions. Defaults to 7 days; configurable via settings.
    assist_threshold_days = getattr(settings, "assist_idle_threshold_days", 7)
    r6 = await db.execute(
        text(_REAP_ABANDONED_ASSIST_SQL),
        {"threshold_days": assist_threshold_days},
    )
    assist_abandoned = len(r6.fetchall())

    # Stage 6.5 — fail stranded component children (process-restart recovery)
    # BEFORE the umbrella sweep so their umbrellas finalize the same cycle.
    component_stale_min = settings.decompose_component_stale_minutes
    r6b = await db.execute(
        text(_REAP_STRANDED_COMPONENT_SQL),
        {"stale_min": component_stale_min},
    )
    components_reaped = len(r6b.fetchall())

    # Stage 7 — finalize umbrellas whose children are now all terminal (covers
    # the reaped-child case the per-child rollup can't reach) + orphan umbrellas
    # with zero children. Runs last so the child reapers above are reflected.
    r7 = await db.execute(
        text(_REAP_STALE_UMBRELLA_SQL),
        {"stale_min": component_stale_min},
    )
    umbrellas_finalized = len(r7.fetchall())

    await db.commit()

    if (orphan_nodes_reset or running_failed or long_phase_failed
            or planning_cancelled or awaiting_cancelled or research_failed
            or paused_cancelled or assist_abandoned or components_reaped
            or umbrellas_finalized):
        logger.info(
            "stale_jobs_reaped orphan_nodes_reset=%d running_to_failed=%d "
            "long_phase_to_failed=%d planning_to_cancelled=%d "
            "awaiting_to_cancelled=%d "
            "research_to_failed=%d paused_to_cancelled=%d "
            "assist_abandoned=%d components_reaped=%d umbrellas_finalized=%d",
            orphan_nodes_reset, running_failed, long_phase_failed,
            planning_cancelled, awaiting_cancelled, research_failed,
            paused_cancelled, assist_abandoned, components_reaped,
            umbrellas_finalized,
        )

    return {
        "orphan_nodes_reset": orphan_nodes_reset,
        "running_to_failed": running_failed,
        "long_phase_to_failed": long_phase_failed,
        "planning_to_cancelled": planning_cancelled,
        "awaiting_to_cancelled": awaiting_cancelled,
        "research_to_failed": research_failed,
        "paused_to_cancelled": paused_cancelled,
        "assist_abandoned": assist_abandoned,
        "components_reaped": components_reaped,
        "umbrellas_finalized": umbrellas_finalized,
    }


async def sweep_llm_traces(db: AsyncSession) -> int:
    """§17.1140 (ledger O-1) — delete `llm_traces` rows older than
    ``settings.trace_retention_days`` (0 = keep forever). The capture valve
    is on in the deployment now; without this the table would grow ~7.5 MB a
    day on this box with nothing ever reading the old rows."""
    days = int(getattr(settings, "trace_retention_days", 14) or 0)
    if days <= 0:
        return 0
    res = await db.execute(
        text("DELETE FROM llm_traces WHERE created_at < NOW() - make_interval(days => :d)"),
        {"d": days},
    )
    await db.commit()
    n = int(getattr(res, "rowcount", 0) or 0)
    if n:
        logger.info("llm_traces_swept deleted=%d older_than_days=%d", n, days)
    return n


async def _run_once() -> dict:
    """One sweep: every pass the cleanup runs. §17.2577 — the ONE list both schedulers run: the in-process loop
    and the queue task (`app.queue.cleanup_sweep`, which had its own copy and dropped the llm_traces retention and
    the cloud role-tag probe). Returns what each pass did. A reap failure raises (the queue retries it); every
    other pass is fail-soft."""
    out: dict = {}
    async with async_session() as db:
        out["reaped"] = await reap_stale_jobs(db)
    try:
        async with async_session() as db:
            out["traces"] = await sweep_llm_traces(db)
    except Exception:
        logger.warning("llm_traces_sweep_failed", exc_info=True)
        out["traces"] = {"error": True}
    # §17.3032 — the audit log's retention (the one DELETE its trigger allows), and the auth-failure counts of
    # every closed aggregation window.
    try:
        from app.modules import audit as _audit
        _audit.flush_auth_failures()
        async with async_session() as db:
            out["audit_events"] = await _audit.sweep(db)
    except Exception:
        logger.warning("audit_events_sweep_failed", exc_info=True)
        out["audit_events"] = {"error": True}
    # §17.2910 — stored Idempotency-Key responses expire after 24 h.
    try:
        from app.modules.idempotency import sweep_idempotency_keys
        async with async_session() as db:
            out["idempotency_keys"] = await sweep_idempotency_keys(db)
    except Exception:
        logger.warning("idempotency_keys_sweep_failed", exc_info=True)
        out["idempotency_keys"] = {"error": True}
    try:
        result = await sweep_expired()
        out["swept"] = result
        if result.get("expired_count", 0) > 0:
            logger.info("staleness_sweep expired=%d", result["expired_count"])
    except Exception:
        # §17.422 — was logger.debug (invisible at default level), so a
        # persistently-broken Milvus TTL sweep failed silently. WARNING +
        # exc_info surfaces it without aborting the reaper cycle.
        logger.warning("staleness_sweep_failed", exc_info=True)
        out["swept"] = {"error": True}
    # §17.2076 — exemplars whose job is gone (self-throttled to its own interval;
    # fail-soft inside, logs its own INFO/WARNING line).
    try:
        from app.modules.flywheel import sweep_orphan_exemplars
        out["exemplar_orphans"] = await sweep_orphan_exemplars()
    except Exception:
        logger.warning("exemplar_orphan_sweep_failed", exc_info=True)
    # §17.1624 — re-probe the cloud role tags (self-throttled to hourly; the
    # eager first sweep is the startup check). A retired model stays LISTED.
    try:
        from app.modules.cloud_role_tags import check_cloud_role_tags
        out["cloud_role_tags"] = await check_cloud_role_tags()
    except Exception:
        logger.warning("cloud_role_tags_check_failed", exc_info=True)
    return out


async def _cleanup_loop() -> None:
    """Eager first sweep, then loop every settings.cleanup_interval_seconds."""
    try:
        await _run_once()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("cleanup_initial_sweep_error")

    while True:
        try:
            await asyncio.sleep(settings.cleanup_interval_seconds)
            await _run_once()
        except asyncio.CancelledError:
            logger.info("cleanup_loop_cancelled")
            raise
        except Exception:
            logger.exception("cleanup_loop_error")


def start_cleanup_task() -> asyncio.Task:
    """Start the cleanup loop with strong-reference protection."""
    task: asyncio.Task = asyncio.create_task(
        _cleanup_loop(), name="stale-job-cleanup"
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    logger.info(
        "cleanup_task_started interval_s=%d base_min=%d long_phase_min=%d planning_min=%d",
        settings.cleanup_interval_seconds,
        settings.stale_threshold_minutes,
        settings.long_phase_stale_minutes,
        settings.planning_stale_minutes,
    )
    return task
