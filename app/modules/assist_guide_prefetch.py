"""§17.2190 — write the NEXT step's walkthrough while the operator works on this one.

Measured (session 613dd1df, 69 timed turns, 2026-09-20..10-10): "Preparing the walkthrough for <step>" was 39% of
all the time the operator spent waiting on the engine — 43 occurrences, 32 s each — because a step's guide was
only started once the operator reached it. The operator then spends minutes on the current step, during which
the engine sits idle.

What is pre-written, and when it may be served:

  * Only the step the engine will claim NEXT (same dep gate and order as ``get_next_step``'s claim, with the
    step in progress counted as done) — and only when that step does NOT depend on the one in progress. A step
    built on the current step's result cannot be written before that result exists (52% of consecutive steps
    in the measured session).
  * At most one pre-write per step: a step that already has a cached walkthrough is left alone.
  * Never while the model account is at its usage limit (``model_router.quota_hit_recently``) — a pre-write is
    a convenience and must not spend the last of a cloud quota.
  * Stored in the ordinary guide cache with ``guidance_meta.prefetch = {fp, at, after}``. ``fp`` fingerprints
    what the walkthrough was written FROM: the step's own text, its upstream outputs, the session's recorded
    environment (facts, profile, system state, ruled-out values …) and the operator's notes. When the step is
    reached, both cache readers recompute it (``prefetch_is_stale``); any difference regenerates as before.
    Excluded on purpose: ``sourced_values`` (grows with every guide, so it would invalidate every pre-write),
    the retrieval grounding and the project digest/dialogue — the existing cache already serves a walkthrough
    across those changes (§17.877 only invalidates on operator work on the step itself).
  * The write is conditional on the step still being ``pending`` (``only_if_pending``): if the operator reaches
    it while the pre-write is in flight, the walkthrough they were shown is never overwritten.

Fail-soft throughout: any error is logged and the step is simply guided on arrival, as before.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import text

logger = logging.getLogger("scaffold")

#: environment keys a walkthrough is NOT invalidated by (see module docstring)
_FP_IGNORED_ENV_KEYS = frozenset({"sourced_values"})

#: strong refs so in-flight tasks are not garbage-collected; also what ``drain()`` awaits
_TASKS: set[asyncio.Task] = set()
#: one pre-write in flight per session
_IN_FLIGHT: set[str] = set()


def fingerprint(*, ctx, node_description: Optional[str], environment: Optional[dict],
                operator_notes: Optional[list]) -> str:
    """What a walkthrough was written from. Stable across processes (sha256 of canonical JSON)."""
    env = {k: v for k, v in (environment or {}).items() if k not in _FP_IGNORED_ENV_KEYS}
    material = {
        "title": getattr(ctx, "title", None),
        "tool": getattr(ctx, "tool", None),
        "base_prompt": getattr(ctx, "base_prompt", None),
        "system_prompt": getattr(ctx, "system_prompt", None),
        "upstream_outputs": getattr(ctx, "upstream_outputs", None) or {},
        "description": node_description or "",
        "environment": env,
        "notes": operator_notes or [],
    }
    blob = json.dumps(material, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def prefetched_after(cached: Optional[dict]) -> Optional[str]:
    """The step a PRE-WRITTEN walkthrough was written during (§17.2197), or None for an ordinary one."""
    pre = ((cached or {}).get("guidance_meta") or {}).get("prefetch")
    if not isinstance(pre, dict) or not pre.get("fp"):
        return None
    return str(pre.get("after") or "") or None


def prefetch_is_stale(cached: Optional[dict], *, ctx, node_description: Optional[str],
                      environment: Optional[dict], operator_notes: Optional[list]) -> bool:
    """A PRE-WRITTEN walkthrough whose inputs changed since it was written. Never True for an ordinary one."""
    pre = ((cached or {}).get("guidance_meta") or {}).get("prefetch")
    if not isinstance(pre, dict) or not pre.get("fp"):
        return False
    now = fingerprint(ctx=ctx, node_description=node_description, environment=environment,
                      operator_notes=operator_notes)
    if now != pre["fp"]:
        logger.info("assist_guide_prefetch_stale node_key=%s after=%s", getattr(ctx, "node_key", None),
                    pre.get("after"))
        return True
    logger.info("assist_guide_prefetch_hit node_key=%s after=%s", getattr(ctx, "node_key", None), pre.get("after"))
    return False


# The claim query of ``assist_agent.get_next_step`` with the step in progress (:cur) counted as done, so it names
# the step that will be claimed once :cur is committed. Read-only (no FOR UPDATE).
_NEXT_AFTER_SQL = text("""
    SELECT s.node_key, d.depends_on, d.description, s.guidance_status
      FROM assist_steps s
      JOIN dag_nodes d ON d.job_id = s.job_id AND d.node_key = s.node_key
     WHERE s.session_id = :sid
       AND s.status = 'pending'
       AND s.node_key <> :cur
       AND NOT EXISTS (
           SELECT 1 FROM unnest(d.depends_on) dep_key
            WHERE dep_key <> :cur
              AND NOT EXISTS (
                  SELECT 1 FROM dag_nodes ud
                   WHERE ud.job_id = s.job_id AND ud.node_key = dep_key
                     AND ud.status IN ('done', 'skipped')))
     ORDER BY d.execution_order NULLS LAST, s.node_key
     LIMIT 1
""")


async def pick_next(db, *, session_id: str, current_node_key: str) -> Optional[str]:
    """The step to pre-write after ``current_node_key``, or None (nothing next, it depends on the current step,
    it already has a walkthrough, or it is an engine-recipe step whose guide the engine writes itself)."""
    row = (await db.execute(_NEXT_AFTER_SQL, {"sid": session_id, "cur": current_node_key})).mappings().first()
    if not row:
        return None
    if current_node_key in list(row["depends_on"] or []):
        return None                                   # needs the current step's result
    if row["guidance_status"] == "ready":
        return None                                   # one walkthrough per step
    from app.modules.engine_setup import RECIPE_STEP_MARK
    if RECIPE_STEP_MARK in str(row["description"] or ""):
        return None                                   # §17.1147: recipe steps are guided by the recipe
    return row["node_key"]


async def _prefetch(session_id: str, current_node_key: str) -> None:
    from app.config import settings
    from app.database import async_session
    from app.model_router import quota_hit_recently
    from app.modules import assist_agent, assist_guide
    from app.modules import assist_evidence as _ev

    if quota_hit_recently(settings.assist_guide_prefetch_quota_pause_s):
        logger.info("assist_guide_prefetch_skipped_quota sid=%s", session_id)
        return
    async with async_session() as db:
        sess = (await db.execute(
            text("SELECT id, job_id, status, current_node_key, metadata, notes "
                 "FROM assist_sessions WHERE id = :sid"), {"sid": session_id},
        )).mappings().first()
        if not sess or sess["status"] != "active":
            return
        nk = await pick_next(db, session_id=session_id, current_node_key=current_node_key)
        if not nk:
            return
        job_id = str(sess["job_id"])
        node_row, ctx = await assist_agent._assemble_ctx_for_node(db=db, job_id=job_id, node_key=nk)
        mem = await assist_agent.assemble_generation_memory(session_id=session_id, nk=nk, sess=sess, db=db, ctx=ctx)
        fp = fingerprint(ctx=ctx, node_description=node_row.get("description"),
                         environment=mem.environment, operator_notes=mem.operator_notes)
        started = datetime.now(timezone.utc)
        res = await assist_guide.ensure_guidance(
            session_id=session_id, node_key=nk, ctx=ctx,
            node_description=node_row.get("description"),
            research=settings.assist_guide_research,
            domain=node_row.get("domain"),
            environment=mem.environment, verbosity=mem.verbosity,
            job_digest=mem.job_digest, operator_notes=mem.operator_notes,
            is_decision=assist_agent.is_decision_node(node_row.get("node_type")),
            conversation=mem.conversation,
            operator_conversation=_ev.operator_text(mem.history),
            flagged=_ev.flagged_values([m for m in (mem.history or [])
                                        if isinstance(m, dict) and m.get("role") == "assistant"]),
            extra_meta={"prefetch": {"fp": fp, "at": started.isoformat(), "after": current_node_key}},
            only_if_pending=True,
            db=db,
        )
        # §17.2489 — writing the walkthrough can itself change the environment the fingerprint
        # covers: ensure_guidance → resolve_placeholders auto-pins substitutions_by_node[nk]. A fingerprint taken
        # BEFORE that judged every such pre-write stale on arrival (regenerated, the latency win lost). Re-take it
        # from the environment as it stands after the write, and store that one.
        if res.get("status") == "ready":
            sess2 = (await db.execute(
                text("SELECT id, job_id, status, current_node_key, metadata, notes "
                     "FROM assist_sessions WHERE id = :sid"), {"sid": session_id},
            )).mappings().first() or sess
            mem2 = await assist_agent.assemble_generation_memory(session_id=session_id, nk=nk, sess=sess2, db=db,
                                                                 ctx=ctx)
            fp2 = fingerprint(ctx=ctx, node_description=node_row.get("description"),
                              environment=mem2.environment, operator_notes=mem2.operator_notes)
            if fp2 != fp:
                await db.execute(text("""
                    UPDATE assist_steps
                       SET guidance_meta = jsonb_set(guidance_meta, '{prefetch,fp}', to_jsonb(CAST(:fp2 AS text)))
                     WHERE session_id = :sid AND node_key = :nk
                       AND guidance_meta->'prefetch'->>'fp' = :fp
                """), {"fp2": fp2, "fp": fp, "sid": session_id, "nk": nk})
                await db.commit()
                logger.info("assist_guide_prefetch_refingerprinted sid=%s node_key=%s", session_id, nk)
        logger.info("assist_guide_prefetched sid=%s node_key=%s after=%s status=%s secs=%.1f",
                    session_id, nk, current_node_key, res.get("status"),
                    (datetime.now(timezone.utc) - started).total_seconds())


async def _run(session_id: str, current_node_key: str) -> None:
    try:
        await _prefetch(session_id, current_node_key)
    except Exception as exc:  # noqa: BLE001 — a pre-write is a convenience; the step is guided on arrival
        logger.warning("assist_guide_prefetch_failed sid=%s after=%s err=%r", session_id, current_node_key, exc)
    finally:
        _IN_FLIGHT.discard(session_id)


def schedule(*, session_id: str, current_node_key: Optional[str]) -> Optional[asyncio.Task]:
    """Start the pre-write for whatever follows ``current_node_key``. Returns the task, or None when it did not
    start (valve off, no step, one already in flight for this session, no running loop).

    The task runs in a FRESH context: one inherited from the operator's turn would post the background
    generation's progress notes (``turn_note``) into a turn that has already finished."""
    from app.config import settings
    if not settings.assist_guide_prefetch_enabled or not current_node_key or session_id in _IN_FLIGHT:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    _IN_FLIGHT.add(session_id)
    task = loop.create_task(_run(session_id, current_node_key), context=contextvars.Context())
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


async def drain() -> None:
    """Await every in-flight pre-write (tests)."""
    if _TASKS:
        await asyncio.gather(*list(_TASKS), return_exceptions=True)
