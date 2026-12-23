"""Assistant Mode — human-in-the-loop DAG step walker.

Walks a job's DAG one node at a time, captures human-supplied output
(text, command output, file diffs, etc.) as the node's `output_text`,
and gates downstream nodes on dependency satisfaction the same way the
autonomous executor does.

Authoritative state lives in two tables:
- `assist_sessions`  — one row per active human-driven walk
- `assist_steps`     — one row per (session, node_key)

On commit, the human's evidence is mirrored to `dag_nodes.output_text`
in the same transaction, which is what makes the existing
`_compile_output`, `_fetch_upstream_outputs`, and downstream RAG
grounding paths Just Work without any awareness of assist mode.

See OVERVIEW.md §9 ("Assist Mode") for the design.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid as _uuid
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Optional

from sqlalchemy import text

from app.database import async_session
from app.utils.savepoint import savepoint
from app.modules.assist_inventory import topology_of as _topology_of  # §17.1083b
from app.modules.prompt_assembly import (
    StepContext,
    assemble_job_digest,
    assemble_step_context,
)

logger = logging.getLogger("scaffold.assist")


# ── Session lifecycle ────────────────────────────────────────────────────


_VALID_START_STATUSES = (
    "planning", "executing", "blocked", "failed",
    # §17.624 — the hands-on assist gate parks a predominantly-Shell/human job
    # here specifically so the operator drives it via /assist; its nodes are
    # already 'pending', so start seeds steps directly (no re-open reset needed).
    "awaiting_assist",
    # §17.1433 — a job parked on a decision can still be walked through: the operator chose to do the
    # remaining steps themselves, guided. Refusing it left the router walkthrough unreachable.
    "awaiting_decision",
    # Allow re-entry from an existing assist status — start_assist_session
    # is idempotent on (job_id) via the UNIQUE constraint.
    "assisted_executing", "assisted_running", "assisted_paused",
)

# §17.623 — a job that already ran to a terminal state can be RE-OPENED into
# assist mode for a hands-on redo. The trigger case: a hardware/infra job (e.g.
# a home-lab build) that decomposed and ran autonomously, fabricating per-node
# "done" evidence, then refused `/assist` with a confusing "already completed"
# 409. Re-open resets every DAG node to pending so the assist session seeds a
# full walkthrough; the job-level compiled_output is left as the archive and is
# regenerated when the assist session finalizes.
_TERMINAL_REOPEN_STATUSES = ("completed", "cancelled")


async def start_assist_session(
    *,
    job_id: str,
    handoff_policy: str = "manual",
    replan_policy: str = "context_only",
    db,
) -> dict:
    """Promote a job into assist mode.

    Idempotent on job_id (UNIQUE in the schema). If a session already
    exists, return its id without re-seeding steps.

    Umbrella jobs and any job with 0 DAG nodes return early with
    ``{"assist_unavailable": True, ...}`` and NO side effects (§17.561).

    A job in a terminal ``completed``/``cancelled`` status is RE-OPENED
    (§17.623): its DAG nodes are reset to pending, prior per-node output is
    cleared, and the job returns to ``assisted_executing`` for a hands-on redo.
    The return dict carries ``reopened: True`` in that case.

    Side effects (all in one transaction) for assistable jobs:
      - INSERT assist_sessions row (or no-op if it exists)
      - (re-open only) reset dag_nodes -> pending, clearing output_text
      - UPDATE jobs.status -> 'assisted_executing'
      - INSERT one assist_steps row per `dag_nodes` row in pending status
      - (re-open only) reset any pre-existing assist_steps -> pending
    """
    # §17.521 — validate job_id is a UUID BEFORE it reaches the query. A
    # non-UUID (e.g. a pasted job TITLE like "DeFruscio HomeLab") otherwise
    # hits asyncpg's uuid cast and surfaces as a raw HTTP 500 DBAPIError
    # ("invalid input for query argument $1 … invalid UUID"). Raise a clean
    # ValueError → the endpoint maps it to a friendly 4xx with a helpful hint.
    try:
        _uuid.UUID(str(job_id))
    except (ValueError, AttributeError, TypeError):
        raise ValueError(
            f"invalid job_id {job_id!r}: not a job id (expected a UUID). "
            f"Job titles aren't accepted — find the id with /jobs."
        ) from None

    # 1. Validate job state.
    row = (await db.execute(
        text("""
            SELECT j.id, j.status, j.job_type, j.error_summary,
                   (SELECT COUNT(*) FROM dag_nodes WHERE job_id = j.id)
                       AS node_count,
                   (SELECT s.status FROM assist_sessions s WHERE s.job_id = j.id)
                       AS prior_session_status
              FROM jobs j WHERE j.id = :id
        """),
        {"id": job_id},
    )).mappings().first()
    if not row:
        raise ValueError(f"job not found: {job_id}")

    # §17.561 — umbrella / 0-node guard. Umbrella jobs (multi-part
    # decompositions) intentionally have NO DAG nodes of their own — the work
    # runs in autonomous component children. Before the gate, starting assist
    # on one seeded an empty session and `/assist next` rendered the cryptic
    # "⏳ No step ready right now." Detect it BEFORE creating any session row
    # and return structured guidance the router surfaces as a friendly 200
    # ("components run automatically; watch with /results"), not an error.
    # Runs ahead of the status check so an 'aggregating' umbrella also gets the
    # guidance rather than a confusing 409.
    if row["job_type"] == "umbrella" or row["node_count"] == 0:
        children: list[dict] = []
        if row["job_type"] == "umbrella":
            child_rows = (await db.execute(
                text("""
                    SELECT id, title, status, component_index
                      FROM jobs WHERE parent_job_id = :u
                     ORDER BY component_index
                """),
                {"u": job_id},
            )).mappings().all()
            children = [{
                "job_id": str(c["id"]),
                "title": c["title"],
                "status": c["status"],
                "component_index": c["component_index"],
            } for c in child_rows]
        reason = "umbrella" if row["job_type"] == "umbrella" else "no_dag"
        logger.info(
            "assist_unavailable job_id=%s reason=%s job_type=%s nodes=%d",
            job_id, reason, row["job_type"], row["node_count"],
        )
        return {
            "assist_unavailable": True,
            "reason": reason,
            "job_id": job_id,
            "job_type": row["job_type"],
            "job_status": row["status"],
            "children": children,
            "children_total": len(children),
        }

    # §17.2491 — a job the IDLE REAPER cancelled (cleanup._REAP_ABANDONED_ASSIST_SQL: session 'abandoned', job
    # 'cancelled', "Assist session abandoned") was never finished — the operator walked away for a week. Reopening
    # it is a RESUME like assisted_paused: the §17.623 redo below used to NULL every done node's output and every
    # step's evidence, restarting a 40-step walkthrough at T1.
    resuming_reaped = row["status"] == "cancelled" and (
        str(row.get("prior_session_status") or "") == "abandoned"
        or str(row.get("error_summary") or "").startswith("Assist session abandoned"))
    reopening = row["status"] in _TERMINAL_REOPEN_STATUSES and not resuming_reaped
    # §17.682 — reconnecting to a PAUSED job (job='assisted_paused', session
    # 'paused') is a RESUME, not a redo: reactivate in place, never reset work.
    resuming_paused = row["status"] == "assisted_paused"
    if not reopening and not resuming_reaped and row["status"] not in _VALID_START_STATUSES:
        raise ValueError(
            f"job {job_id} is in status {row['status']!r}; "
            f"assist mode requires one of "
            f"{_VALID_START_STATUSES + _TERMINAL_REOPEN_STATUSES}"
        )

    # 2. Idempotent insert. ON CONFLICT collapses concurrent starts.
    sess_row = (await db.execute(
        text("""
            INSERT INTO assist_sessions
                (job_id, handoff_policy, replan_policy, status)
            VALUES (:jid, :hp, :rp, 'active')
            ON CONFLICT (job_id) DO UPDATE
                SET last_activity_at = NOW()
            RETURNING id, job_id, status, handoff_policy, replan_policy,
                      (xmax = 0) AS inserted
        """),
        {"jid": job_id, "hp": handoff_policy, "rp": replan_policy},
    )).mappings().first()
    session_id = str(sess_row["id"])

    # §17.723 — seed a NEW component session's environment from its most
    # recently active sibling under the same umbrella. The facts ledger /
    # substitutions / execution profile live per-SESSION, but the components of
    # one umbrella run against the SAME physical system — pre-§17.723 every
    # component started blind and the operator had to re-teach known state
    # ("we are using a zfspool, it should be in your notes"). Only fires on a
    # brand-new session (never overwrites state a session already gathered).
    if sess_row.get("inserted"):
        sibling = (await db.execute(
            text("""
                SELECT s.metadata->'environment' AS env
                  FROM assist_sessions s
                  JOIN jobs sj ON sj.id = s.job_id
                 WHERE sj.parent_job_id = (
                           SELECT parent_job_id FROM jobs WHERE id = :jid
                       )
                   AND sj.parent_job_id IS NOT NULL
                   AND s.job_id <> :jid
                   AND s.metadata ? 'environment'
                 ORDER BY s.last_activity_at DESC
                 LIMIT 1
            """),
            {"jid": job_id},
        )).mappings().first()
        if sibling and sibling["env"]:
            env = sibling["env"]
            if isinstance(env, str):
                env = json.loads(env)
            if isinstance(env, dict) and any(
                env.get(k) for k in ("profile", "facts", "substitutions")
            ):
                await db.execute(
                    text("""
                        UPDATE assist_sessions
                           SET metadata = COALESCE(metadata, '{}'::jsonb)
                                          || CAST(:patch AS jsonb)
                         WHERE id = :sid
                    """),
                    {"sid": session_id, "patch": json.dumps({"environment": env})},
                )
                logger.info(
                    "assist_env_seeded_from_sibling session_id=%s job_id=%s "
                    "facts=%d subs=%d",
                    session_id, job_id, len(env.get("facts") or []),
                    len(env.get("substitutions") or {}),
                )

    # §17.623 — re-open reset. The job already ran to a terminal state; reset
    # every non-pending DAG node so the assist session seeds a full redo. Clear
    # the fabricated per-node output_text so it can't pollute the assist
    # upstream-context (the job-level compiled_output stays as the archive).
    if reopening:
        # §17.2491 — the redo discards finished work: keep its pre-image (status, output, the step's evidence)
        # in the node edit ledger first, so a reset can be inspected and undone.
        await db.execute(
            text("""
                INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by)
                SELECT d.job_id, d.node_key, 'reset',
                       jsonb_build_object(
                           'status', d.status, 'output_text', d.output_text,
                           'step_evidence', (SELECT st.evidence FROM assist_steps st
                                              WHERE st.job_id = d.job_id AND st.node_key = d.node_key
                                              ORDER BY st.updated_at DESC NULLS LAST LIMIT 1)),
                       jsonb_build_object('status', 'pending'),
                       'assist_reopen'
                  FROM dag_nodes d
                 WHERE d.job_id = :jid AND d.status NOT IN ('pending', 'running')
            """),
            {"jid": job_id},
        )
        await db.execute(
            text("""
                UPDATE dag_nodes
                   SET status = 'pending', output_text = NULL,
                       started_at = NULL, completed_at = NULL,
                       retry_count = 0, updated_at = NOW()
                 WHERE job_id = :jid AND status NOT IN ('pending', 'running')
            """),
            {"jid": job_id},
        )

    # 3. Job status transition (idempotent). Includes the re-open statuses
    # (completed/cancelled → §17.623) AND awaiting_assist (§17.624 hands-on
    # gate) so the job moves into assisted_executing; without awaiting_assist
    # here the job stays parked through the whole walkthrough and
    # _maybe_finalize_session (WHERE status IN assisted_*) can never mark it
    # 'completed'. §17.682 — assisted_paused too, so reconnecting a paused job
    # resumes it (mirrors resume_session's job flip). completed_at is cleared
    # (harmless no-op for the non-terminal start paths). §17.2108 — the failure
    # that blocked/failed the job is over once assist takes it: error_summary goes.
    await db.execute(
        text("""
            UPDATE jobs
               SET status = 'assisted_executing', completed_at = NULL,
                   error_summary = NULL, updated_at = NOW()
             WHERE id = :id
               AND status IN ('planning', 'executing', 'blocked', 'failed',
                              'completed', 'cancelled', 'awaiting_assist',
                              'assisted_paused')
        """),
        {"id": job_id},
    )

    # 4. Seed assist_steps from dag_nodes (idempotent via UNIQUE).
    await db.execute(
        text("""
            INSERT INTO assist_steps (session_id, job_id, node_key, status)
            SELECT :sid, :jid, node_key, 'pending'
              FROM dag_nodes
             WHERE job_id = :jid AND status NOT IN ('done', 'skipped')
            ON CONFLICT (session_id, node_key) DO NOTHING
        """),
        {"sid": session_id, "jid": job_id},
    )

    # §17.623 — re-open of a job that had a PRIOR assist session (session row
    # reused via ON CONFLICT): the INSERT above no-ops on existing (session,
    # node) rows, so reset any non-pending step back to pending for a clean redo.
    if reopening:
        await db.execute(
            text("""
                UPDATE assist_steps
                   SET status = 'pending', evidence = NULL, evidence_kind = NULL,
                       presented_at = NULL, submitted_at = NULL,
                       committed_at = NULL, divergence = FALSE,
                       replan_triggered = FALSE, updated_at = NOW()
                 WHERE session_id = :sid AND status <> 'pending'
            """),
            {"sid": session_id},
        )
        # §17.681 — the ON CONFLICT above only bumps last_activity_at; it does
        # NOT touch status. A prior session that finished (completed) or was
        # reaped (abandoned/cancelled) therefore stayed terminal, so the reopened
        # session yielded NO steps: get_next_step bails on status != 'active' and
        # _maybe_finalize_session only finalizes active|paused. Force it live so
        # the deliberate hands-on redo actually works.
        await db.execute(
            text("""
                UPDATE assist_sessions
                   SET status = 'active', completed_at = NULL, updated_at = NOW()
                 WHERE id = :sid AND status <> 'active'
            """),
            {"sid": session_id},
        )

    # §17.2491 — a reaper-abandoned session resumes where it stopped: live again, nothing reset.
    if resuming_reaped:
        await db.execute(
            text("""
                UPDATE assist_sessions
                   SET status = 'active', completed_at = NULL, last_activity_at = NOW(), updated_at = NOW()
                 WHERE id = :sid AND status <> 'active'
            """),
            {"sid": session_id},
        )
        logger.info("assist_session_resumed_after_reap job_id=%s session_id=%s", job_id, session_id)

    # §17.682 — reconnecting to a PAUSED job resumes it. The ON CONFLICT above
    # left the reused session 'paused' and the job flip above moved the job back
    # to assisted_executing; mirror resume_session on the session row so
    # get_next_step (which requires status='active') hands out the next step.
    # Unlike the reopen path this must NOT reset nodes/steps — paused work
    # continues exactly where the operator left off.
    if resuming_paused:
        await db.execute(
            text("""
                UPDATE assist_sessions
                   SET status = 'active', last_activity_at = NOW(), updated_at = NOW()
                 WHERE id = :sid AND status = 'paused'
            """),
            {"sid": session_id},
        )

    # §17.1434 — a job with OPEN steps whose walkthrough session already finished. Live, 2026-10-08: ADD4
    # (the router walkthrough) was reopened on a `blocked` job; "Walk me through it" returned the job's
    # session from 2026-08-27 -- still `completed`, its ADD4 step still `committed`, the cursor on ADD65 --
    # so the operator got a finished session with no Guide me button. Bring it back to life on exactly the
    # steps whose plan node is pending again, through the same mirrored reopen ↩ Back a step uses (FSM
    # oracle, both tables, cached guidance dropped, the cursor moved) -- latest first, so the EARLIEST open
    # step ends up as the cursor. A failed plan node is not revived: a pending step must sit next to a
    # pending node (the mirror invariant).
    if not reopening:
        _revive = (await db.execute(
            text("""
                SELECT s.node_key
                  FROM assist_steps s
                  JOIN dag_nodes d ON d.job_id = s.job_id AND d.node_key = s.node_key
                 WHERE s.session_id = :sid AND d.status = 'pending'
                   AND s.status IN ('committed', 'skipped', 'handed_off', 'escalated')
                 ORDER BY d.execution_order DESC NULLS FIRST, s.node_key DESC
            """),
            {"sid": session_id},
        )).scalars().all()
        if _revive:
            await db.execute(
                text("UPDATE assist_sessions SET status = 'active', completed_at = NULL, updated_at = NOW() "
                     "WHERE id = :sid AND status <> 'active'"),
                {"sid": session_id},
            )
            for _nk in _revive:
                await _reopen_step_mirrored(db=db, job_id=job_id, session_id=session_id, node_key=_nk,
                                            preserve_guidance=False)
            logger.info("assist_session_revived session_id=%s job_id=%s steps=%s", session_id, job_id, list(_revive))

    total = (await db.execute(
        text("SELECT COUNT(*) FROM assist_steps WHERE session_id = :sid"),
        {"sid": session_id},
    )).scalar()
    pending = (await db.execute(
        text("""
            SELECT COUNT(*) FROM assist_steps
             WHERE session_id = :sid AND status = 'pending'
        """),
        {"sid": session_id},
    )).scalar()

    # §17.1052 — a session whose every step is terminal but which never got
    # finalized (the completion transaction was lost — a compile-time
    # self-deadlock did exactly that) is stranded: 'active' with nothing to
    # hand out. Finish it here so reopening the tab completes the job instead
    # of showing the last step forever. _maybe_finalize_session is idempotent
    # and no-ops on any non-terminal step, on 'completed', and on a reopen.
    if total and not pending and not reopening:
        await _maybe_finalize_session(session_id=session_id, db=db)
        fin = (await db.execute(
            text("SELECT status FROM assist_sessions WHERE id = :sid"),
            {"sid": session_id},
        )).scalar()
        if fin == "completed":
            logger.info(
                "assist_session_finalize_resumed session_id=%s job_id=%s",
                session_id, job_id,
            )

    await db.commit()
    logger.info(
        "assist_session_started session_id=%s job_id=%s total_steps=%d "
        "pending=%d reopened=%s prev_status=%s",
        session_id, job_id, total, pending, reopening, row["status"],
    )
    return {
        "session_id": session_id,
        "job_id": job_id,
        # §17.681/682 — on reopen (terminal) or resume (paused) we forced the
        # session back to 'active' above; sess_row was RETURNED from the pre-reset
        # ON CONFLICT, so report the live status, not the stale one.
        "status": "active" if (reopening or resuming_paused) else sess_row["status"],
        "handoff_policy": sess_row["handoff_policy"],
        "replan_policy": sess_row["replan_policy"],
        "total_steps": total,
        "pending_steps": pending,
        # §17.623 — True when this start re-opened a terminal (completed/
        # cancelled) job for a hands-on redo. The pipeline surfaces a banner so
        # the operator knows the prior autonomous output was archived.
        "reopened": reopening,
    }


#  §17.811 — terminal assist step statuses (a step that has moved on).
_ASSIST_STEP_TERMINAL = frozenset({"committed", "skipped", "handed_off", "escalated"})


def _restorable_steps(metadata) -> list[dict]:
    """§17.1180 — the steps that have a reopen pre-image, latest per key.

    Shaped for a picker: `{node_key, ts, evidence_chars}`. Fail-soft — a
    malformed metadata blob yields an empty list, and the verb then says there
    is nothing to restore rather than opening an empty prompt."""
    import json as _json
    meta = metadata
    if isinstance(meta, str):
        try:
            meta = _json.loads(meta)
        except (ValueError, TypeError):
            return []
    if not isinstance(meta, dict):
        return []
    latest: dict[str, dict] = {}
    for p in meta.get("reopen_preimages") or []:
        if not isinstance(p, dict):
            continue
        nk = str(p.get("node_key") or "").strip()
        if not nk:
            continue
        prev = latest.get(nk)
        if prev is None or str(p.get("ts") or "") >= str(prev.get("ts") or ""):
            latest[nk] = {
                "node_key": nk,
                "ts": p.get("ts"),
                "evidence_chars": len(str(p.get("evidence") or "")),
            }
    return [latest[k] for k in sorted(latest)]


def _assist_step_progress(step_counts: dict, out: Optional[dict] = None) -> Optional[dict]:
    """Derive a count/pct progress block from an assist step roll-up.

    No time ETA: assist is human-gated between steps, so wall-clock remaining is
    meaningless. Returns None for a trivial (<2 step) session.

    §17.1216 — `out` is `job_outstanding.outstanding()`, and when it is present
    it WINS. The step roll-up counts `handed_off` as terminal, which is true of
    the session (there is nothing left to ask) and false of the work: the
    autonomous executor owns those steps and its verdict is in `dag_nodes`.
    Counting them as finished is what printed "131/131 steps · 100%" over a job
    with 3 failed and 14 pending. §17.1208 fixed this arithmetic for the job
    status and this was one of the three siblings still doing it the old way.
    """
    from app.config import settings

    if not settings.progress_eta_enabled:
        return None
    total = sum(int(v) for v in step_counts.values())
    if total < 2:
        return None
    if out and out.get("known") and out.get("total"):
        total = int(out["total"])
        done = int(out.get("done") or 0)
    else:
        done = sum(int(v) for k, v in step_counts.items() if k in _ASSIST_STEP_TERMINAL)
    pct = int(round(100.0 * done / total)) if total else None
    return {
        "phase": "assisted_executing",
        "label": "Assisted steps",
        "unit": "steps",
        "completed": done,
        "total": total,
        "pct": pct,
        "eta_ms": None,
        "eta_human": None,
        "current_item": None,
        "summary": f"{done}/{total} steps · {pct}%",
        "soft": False,
    }


async def get_session(*, session_id: str, db) -> Optional[dict]:
    """Return session + step roll-up. None if not found."""
    sess = (await db.execute(
        text("""
            SELECT id, job_id, status, current_node_key, handoff_policy,
                   replan_policy, started_at, last_activity_at, completed_at,
                   notes, metadata
              FROM assist_sessions WHERE id = :sid
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        return None
    rollup = (await db.execute(
        text("""
            SELECT status, COUNT(*) AS cnt FROM assist_steps
             WHERE session_id = :sid GROUP BY status
        """),
        {"sid": session_id},
    )).mappings().all()
    # §17.617 (audit #13) — surface the divergence flag maybe_replan writes. The
    # context_only DEFAULT replan_policy fire-and-forgets a verifier LLM call per
    # submit that sets assist_steps.divergence=TRUE on major divergence, but NO
    # production read consumed it — the run paid for a write-only flag. Now the
    # session roll-up reports how many steps diverged so an operator can see it.
    divergence_count = (await db.execute(
        text("""
            SELECT COUNT(*) FROM assist_steps
             WHERE session_id = :sid AND divergence = TRUE
        """),
        {"sid": session_id},
    )).scalar() or 0
    # §17.710d — surface the session memory facts in the roll-up (drop the raw
    # metadata blob from the response; expose only the distilled facts).
    sess_dict = dict(sess)
    raw_meta = sess_dict.pop("metadata", None)
    env = _environment_from_metadata(raw_meta)
    step_counts = {r["status"]: r["cnt"] for r in rollup}
    # §17.1216 — the one answer to "is this finished", read off the table that
    # records the WORK. Every surface reads this instead of counting steps.
    try:
        from app.modules.job_outstanding import headline, outstanding as _out
        _o = await _out(db, str(sess_dict.get("job_id")))
        _o["headline"] = headline(_o)
    except Exception as exc:
        logger.warning("assist_outstanding_failed sid=%s err=%r", session_id, exc)
        _o = {"finished": False, "known": False}
    return {
        "outstanding": _o,
        **{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in sess_dict.items()},
        "step_counts": step_counts,
        # §17.811 — step progress. Assist is human-gated between steps, so there
        # is no honest wall-clock ETA; report completed/total/pct only.
        "progress": _assist_step_progress(step_counts, _o),
        "divergence_count": int(divergence_count),
        "memory_facts": env.get("facts") or [],
        # §17.1180 (audit U6) — the ↶ Restore verb asked the operator, through a
        # native `window.prompt`, to RECALL AND TYPE a step key ("e.g. T3") that
        # the engine already holds: `metadata.reopen_preimages` names every step
        # a confirmed re-plan or state check reopened. Metadata itself stays out
        # of this payload (§17.710d), so the keys are surfaced on their own.
        # Restorability is still decided by `restore_reopened_step` — it also
        # refuses once the operator has worked on the step — so this is the
        # candidate list, not a promise.
        "restorable_steps": _restorable_steps(raw_meta),
    }


# ── Step retrieval ───────────────────────────────────────────────────────


async def _load_presented_step(*, session_id: str, job_id: str, db) -> Optional[dict]:
    """Assemble the (earliest) in-flight presented-but-unsubmitted step for this
    session, or None. Shared by the §17.645 one-in-flight guard and the §17.512
    nothing-else-claimable fallback."""
    presented = (await db.execute(
        text("""
            SELECT s.node_key, s.guidance_status
              FROM assist_steps s
              JOIN dag_nodes d
                ON d.job_id = s.job_id AND d.node_key = s.node_key
             WHERE s.session_id = :sid AND s.status = 'presented'
             ORDER BY d.execution_order NULLS LAST, s.node_key
             LIMIT 1
        """),
        {"sid": session_id},
    )).mappings().first()
    if not presented:
        return None
    node_row, ctx = await _assemble_ctx_for_node(
        db=db, job_id=job_id, node_key=presented["node_key"],
    )
    return {
        "session_id": session_id,
        "job_id": job_id,
        "node_key": ctx.node_key,
        "title": ctx.title,
        "description": node_row.get("description"),
        "tool": ctx.tool,
        "domain": ctx.domain,
        "depends_on": list(node_row.get("depends_on") or []),
        "system_prompt": ctx.system_prompt,
        "base_prompt": ctx.base_prompt,
        "upstream_outputs": ctx.upstream_outputs,
        "upstream_truncated_keys": ctx.upstream_truncated_keys,
        "assembled_prompt": ctx.assembled_prompt,
        "guidance_status": presented.get("guidance_status") or "none",
        "re_presented": True,
    }


async def _take_divergence_notice(*, session_id: str, db) -> dict | None:
    """§17.699 — pull a not-yet-surfaced divergence-triggered ``pending_replan``
    and flip it to ``surfaced=True`` so /assist next announces it exactly once.

    Only ``note_kind == 'divergence'`` proposals are auto-surfaced here — the
    note (§17.677) and pivot (§17.693) proposals are surfaced synchronously in
    their own turn, so they're left untouched (returning them here would
    double-announce them). Issues the flip as an un-committed UPDATE; the
    caller's transaction commit persists it, keeping flip-and-show atomic.
    Returns the proposal (pre-flip) for rendering, or None."""
    row = (await db.execute(
        text("SELECT metadata FROM assist_sessions WHERE id = :sid"),
        {"sid": session_id},
    )).mappings().first()
    if not row:
        return None
    pr = _pending_replan_from_metadata(row.get("metadata"))
    if not pr or pr.get("note_kind") != "divergence" or pr.get("surfaced"):
        return None
    flipped = dict(pr)
    flipped["surfaced"] = True
    await db.execute(
        text("""
            UPDATE assist_sessions
               SET metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:patch AS jsonb)
             WHERE id = :sid
        """),
        {"sid": session_id, "patch": json.dumps({"pending_replan": flipped})},
    )
    return pr


async def get_next_step(*, session_id: str, db) -> Optional[dict]:
    """Claim the next step for the human to work.

    §17.645 — ONE step in flight at a time. If a step is already presented but
    not yet submitted/skipped, re-present THAT rather than claiming a new one.
    This keeps the human walkthrough linear — finish or skip the current step
    before the next is handed out — so `next` can't jump to an unrelated
    dependency-ready branch (e.g. a standalone doc/summary node) and then bounce
    back to the unfinished step. Only when nothing is in flight does it claim the
    next pending step whose deps are satisfied.

    Returns the step + assembled context, or None when the session is
    complete (no pending steps with satisfied deps remain and nothing is in
    flight).

    Concurrency: an atomic UPDATE with FOR UPDATE SKIP LOCKED prevents
    two readers from claiming the same step. §17.2149 — and the SESSION row is
    locked first: SKIP LOCKED alone let two concurrent /next both pass the
    in-flight check and hand the second caller the NEXT step, leaving two
    steps presented. Every cursor move (claim / goto / submit / tracker
    retire / reopen) takes this lock before touching a step, so they
    serialize per session and always in the same order (session → step).
    """
    # Validate session is active (and take the per-session lock, §17.2149).
    sess = (await db.execute(
        text("""
            SELECT id, job_id, status FROM assist_sessions WHERE id = :sid FOR UPDATE
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        return None
    if sess["status"] != "active":
        await db.commit()   # §17.2149 — release the session lock
        return None
    job_id = str(sess["job_id"])

    # §17.699 — one-time proactive surface of a divergence-triggered plan fix.
    # Flips the staged proposal to surfaced (carried by the transaction's
    # commits below) and returns it so we attach it to whatever step we hand
    # back. Attach on EVERY step-returning path so we never flip-without-show
    # (which would silently swallow the notice forever).
    replan_notice = await _take_divergence_notice(session_id=session_id, db=db)

    # §17.645 — one step in flight at a time. Re-present an already-presented,
    # not-yet-submitted step instead of claiming a new (possibly far) node.
    in_flight = await _load_presented_step(session_id=session_id, job_id=job_id, db=db)
    if in_flight is not None:
        # §17.1103 — re-establish the invariant: a presented step MUST be the
        # cursor. A reopen/drop can null `current_node_key` while a step stays
        # 'presented' (live: ADD58 presented, cursor NULL) — then every turn
        # that grounds on `current_node_key` (classify / guide / verify) has no
        # step and the engine "confuses itself" (guides the wrong step, can't
        # verify a paste). Self-heal it here, idempotently (the claim branch
        # below already sets it on a fresh claim).
        await db.execute(
            text("UPDATE assist_sessions SET current_node_key = :nk, updated_at = NOW() "
                 "WHERE id = :sid AND status IN ('active', 'paused') "
                 "AND current_node_key IS DISTINCT FROM :nk"),
            {"sid": session_id, "nk": in_flight["node_key"]},
        )
        await db.commit()
        if replan_notice:
            in_flight["replan_notice"] = replan_notice
        return in_flight

    # Claim atomically. Dep gating: every node listed in dag_nodes.depends_on
    # must be 'done' or 'skipped' on dag_nodes.
    claimed = (await db.execute(
        text("""
            UPDATE assist_steps
               SET status = 'presented', presented_at = NOW(), updated_at = NOW()
             WHERE id = (
                SELECT s.id FROM assist_steps s
                JOIN dag_nodes d
                  ON d.job_id = s.job_id AND d.node_key = s.node_key
                WHERE s.session_id = :sid
                  AND s.status = 'pending'
                  AND NOT EXISTS (
                      SELECT 1 FROM unnest(d.depends_on) dep_key
                      WHERE NOT EXISTS (
                          SELECT 1 FROM dag_nodes ud
                           WHERE ud.job_id = s.job_id
                             AND ud.node_key = dep_key
                             AND ud.status IN ('done', 'skipped')
                      )
                  )
                ORDER BY d.execution_order NULLS LAST, s.node_key
                FOR UPDATE OF s SKIP LOCKED
                LIMIT 1
             )
             AND status = 'pending'
            RETURNING id, node_key, guidance_status
        """),
        {"sid": session_id},
    )).mappings().first()
    if not claimed:
        await db.commit()
        # §17.512 — no pending step is claimable. Before reporting "nothing to
        # do", re-surface a step already PRESENTED to this user but not yet
        # submitted, so a lost / scrolled-away / reconnect walkthrough is
        # recoverable via `/assist next`. (Post-§17.645 this is normally caught
        # by the in-flight guard above; kept as a belt-and-suspenders fallback
        # for legacy sessions with a presented step but a race on the claim.)
        fallback = await _load_presented_step(session_id=session_id, job_id=job_id, db=db)
        if fallback is not None and replan_notice:
            fallback["replan_notice"] = replan_notice
        return fallback

    node_key = claimed["node_key"]
    await db.execute(
        text("""
            UPDATE assist_sessions
               SET current_node_key = :nk, last_activity_at = NOW(), updated_at = NOW(),
                   status = CASE WHEN status = 'active' THEN 'active' ELSE status END
             WHERE id = :sid
        """),
        {"sid": session_id, "nk": node_key},
    )
    await db.execute(
        # §17.2108 — a live status carries no stale error_summary
        text("UPDATE jobs SET status = 'assisted_running', error_summary = NULL, updated_at = NOW() "
             "WHERE id = :jid AND status = 'assisted_executing'"),
        {"jid": job_id},
    )
    await db.commit()

    # Build the human-facing context (no grounding fetch by default; the
    # human already has the knowledge — pre-fetching just adds noise
    # unless explicitly requested via a future include_grounding flag).
    node_row, ctx = await _assemble_ctx_for_node(
        db=db, job_id=job_id, node_key=node_key,
    )

    return {
        "session_id": session_id,
        "job_id": job_id,
        "node_key": ctx.node_key,
        "title": ctx.title,
        "description": node_row.get("description"),
        "tool": ctx.tool,
        "domain": ctx.domain,
        "depends_on": list(node_row.get("depends_on") or []),
        "system_prompt": ctx.system_prompt,
        "base_prompt": ctx.base_prompt,
        "upstream_outputs": ctx.upstream_outputs,
        "upstream_truncated_keys": ctx.upstream_truncated_keys,
        "assembled_prompt": ctx.assembled_prompt,
        # §17.486 — cache state so the client knows whether a cached
        # walkthrough already exists or one will be generated on demand.
        "guidance_status": claimed.get("guidance_status") or "none",
        # §17.699 — proactive divergence re-plan heads-up (None unless staged).
        "replan_notice": replan_notice,
    }


async def _assemble_ctx_for_node(
    *, db, job_id: str, node_key: str,
) -> tuple[dict, "StepContext"]:
    """Fetch a node + brief and assemble the upstream-last StepContext.

    Shared by ``get_next_step`` (claim path) and ``generate_step_guidance``
    (guidance path) so the two cannot drift in what they consider "the step".
    Returns ``(node_row_dict, ctx)``. ``fetch_grounding=None`` — the human's
    walkthrough is grounded by the assist_guide research pre-pass, not here.
    """
    node_row = (await db.execute(
        text("""
            SELECT node_key, title, description, prompt_template, depends_on,
                   tool, domain, execution_order, node_type
              FROM dag_nodes
             WHERE job_id = :jid AND node_key = :nk
        """),
        {"jid": job_id, "nk": node_key},
    )).mappings().first()
    if not node_row:
        raise ValueError(f"node not found: {job_id}/{node_key}")
    brief = await _post_confirm_brief(db=db, job_id=job_id)

    ctx = await assemble_step_context(
        db=db,
        job_id=job_id,
        node=dict(node_row),
        brief=brief,
        fetch_grounding=None,
    )
    return dict(node_row), ctx


# ── §17.751 — the single session-memory funnel ────────────────────────────


async def _post_confirm_brief(*, db, job_id: str) -> dict:
    """§17.844 — the brief AS CONFIRMED, not as first refined.

    ``research_and_compile`` folds the operator's approval-gate answers into
    ``research_data.brief`` (``user_feedback`` key) but never writes them back
    to ``jobs.refined_brief`` — every assist reader of the stale column was
    structurally blind to the answers (live symptom: the T1 hypervisor
    decision re-asked a question the operator had answered at the gate).
    Prefer the post-confirm copy; fall back to the Phase-1 brief pre-confirm.
    """
    row = (await db.execute(
        text("SELECT refined_brief, research_data FROM jobs WHERE id = :id"),
        {"id": job_id},
    )).mappings().first()
    if not row:
        return {}
    research = row.get("research_data")
    if isinstance(research, str):
        try:
            research = json.loads(research)
        except (ValueError, TypeError):
            research = None
    post = (research or {}).get("brief") if isinstance(research, dict) else None
    if isinstance(post, dict) and post:
        return post
    fallback = row.get("refined_brief")
    if isinstance(fallback, str):
        try:
            fallback = json.loads(fallback)
        except (ValueError, TypeError):
            fallback = None
    return fallback if isinstance(fallback, dict) else {}


def _brief_essentials_block(brief: dict) -> str:
    """§17.844 — the operator-established facts every generation must honor.

    ``build_base_prompt`` renders only ``brief.description``; the inventory
    (``inputs_available``), the constraints, and the approval-gate answers
    never reached assist prompts (live symptoms: guidance blind to the
    hardware list given in the first request; answered questions re-asked).
    Rendered once here and prepended via the ``job_digest`` injection path —
    the §17.753 pattern, zero per-site prompt changes. Capped per section so
    a sprawling brief cannot flood the prompt budget.
    """
    if not brief:
        return ""
    parts: list[str] = []
    desc = (brief.get("description") or "").strip()
    if desc:
        parts.append(f"PROJECT: {desc[:500]}")
    from app.modules.prompt_assembly import brief_items                    # §17.1820 — one rendering for both
    constraints = brief_items(brief.get("constraints"))
    if constraints:
        parts.append("CONSTRAINTS (honor these):\n" + constraints)
    inputs = brief_items(brief.get("inputs_available"))
    if inputs:
        parts.append("AVAILABLE HARDWARE / INPUTS (the operator already has these — use them, don't ask again):\n"
                     + inputs)
    feedback = (brief.get("user_feedback") or "").strip()
    if feedback:
        parts.append("OPERATOR ANSWERS (already given at the approval gate — treat as decided; "
                     "confirm rather than re-ask, and only reopen one if new evidence contradicts it):\n"
                     + feedback[:1600])
    if not parts:
        return ""
    return "── PROJECT BRIEF (operator-established facts) ──\n" + "\n\n".join(parts)


@dataclass
class GenerationMemory:
    """The session-memory bundle EVERY operator-facing generation site injects.

    Assembled in ONE place (``assemble_generation_memory``) so a new or edited
    site cannot silently go memory-blind — the recurring failure mode the log
    closed one site at a time (§17.650 digest, §17.687 history, §17.720 notes on
    ask, §17.726 transcript rebuild, §17.738 recap, §17.745 notes on fix — each
    titled "the LAST blind injection site"). Fields map to the params the
    ``assist_guide.generate_*`` prompts expect; ``conversation`` already has the
    step recap folded in via ``_with_step_recap``."""
    environment: dict
    verbosity: str
    operator_notes: list[dict]
    job_digest: str  # §17.753 — the distilled whole-project recap is prepended here
    history: list[dict]
    recap: str | None  # §17.3410 — None on a fresh pass (no recap yet); every renderer takes None
    conversation: str
    project_recap: str  # §17.753 — the cross-step "living project recap" (raw)


def _brief_text(brief: dict | None) -> str:
    """§17.1037 — the operator-facing text of a refined brief, flattened."""
    if not isinstance(brief, dict):
        return ""
    parts: list[str] = []
    for key in ("title", "description", "goals", "constraints", "expected_outputs",
                "inputs", "available_hardware"):
        v = brief.get(key)
        if isinstance(v, str):
            parts.append(v)
        elif isinstance(v, (list, tuple)):
            parts.extend(str(x) for x in v)
        elif isinstance(v, dict):
            parts.extend(f"{k}: {x}" for k, x in v.items())
    return "\n".join(p for p in parts if p)


async def _drop_previous_pass(history: list[dict] | None, *, session_id: str, nk: str | None,
                              db) -> tuple[list[dict] | None, bool]:
    """§17.1436 — `(history, fresh)`. When the step is unclaimed, its earlier guide/fix replies are from a
    previous pass: drop them from the history (matched by content, so the client's and the transcript's
    history are both covered) and report `fresh` so the caller skips the step's saved recap."""
    if not nk:
        return history, False
    presented = (await db.execute(
        text("SELECT presented_at FROM assist_steps WHERE session_id = :sid AND node_key = :nk"),
        {"sid": session_id, "nk": nk})).scalar()
    if presented is not None:
        return history, False
    old = {str(r).strip() for r in (await db.execute(
        text("SELECT content FROM assist_turns WHERE session_id = :sid AND node_key = :nk "
             "AND role = 'assistant' AND kind IN ('guide', 'fix')"),
        {"sid": session_id, "nk": nk})).scalars().all() if r}
    if not history or not old:
        return history, True
    kept = [h for h in history if not (h.get("role") == "assistant" and str(h.get("content") or "").strip() in old)]
    return kept, True


async def assemble_generation_memory(
    *, session_id: str, nk: str, sess: dict, db,
    ctx: "StepContext | None" = None,
    exclude_tail: str | None = None,
    history: list[dict] | None = None,
    digest_excludes: set[str] | None = None,
    title: str | None = None,
) -> GenerationMemory:
    """§17.751 — assemble the full session-memory bundle for a generation turn.

    The one funnel for the sources generation prompts kept forgetting:
    environment + distilled facts (§17.709), operator notes & additions
    (§17.654), the whole-project completed-work digest (§17.650), the recent
    dialogue — rebuilt from the durable transcript when the client sent none, e.g.
    a cross-chat reconnect (§17.687/726) — and the running step recap (§17.738).
    Every operator-facing generation path (guide / stream / fix / research /
    decision) routes through this, so parity is structural, not per-site
    convention. Fail-soft throughout (each source already degrades to ""/[] on
    error), so the bundle is always safe to thread.

    ``digest_excludes`` defaults to the current node plus its direct upstream (both
    already in ``ctx.assembled_prompt``); pass ``set()`` for a whole-project view
    (the research/ask side-query). ``title`` overrides the recap heading when the
    caller has no ``ctx``.
    """
    from app.modules import assist_guide
    environment = _environment_from_metadata(sess.get("metadata"))
    # §17.757 — cross-component: fold in durable facts learned on SIBLING components
    # of the same umbrella (shared host/network/storage) so a later component isn't
    # blind to what an earlier one established. Deduped against this session's own
    # facts; own facts lead. No-op for a standalone job or when the valve is off.
    sib = await _sibling_facts(job_id=str(sess["job_id"]), db=db)
    if sib:
        own = list(environment.get("facts") or [])
        ownk = {str(f).strip().lower() for f in own}
        environment = {**environment,
                       "facts": own + [f for f in sib if f.strip().lower() not in ownk]}
    verbosity = _verbosity_from_metadata(sess.get("metadata"))
    operator_notes = _coerce_notes(sess.get("notes"))
    if digest_excludes is None:
        digest_excludes = {nk, *(ctx.upstream_outputs.keys() if ctx else ())}
    raw_digest = await _job_digest_for(
        db=db, job_id=str(sess["job_id"]), exclude_node_keys=digest_excludes,
    )
    # §17.753 — lead the project-context section with the distilled whole-project
    # recap (the arc: decisions, remaining, cross-step constraints) so step-N
    # guidance/fix/research isn't limited to raw per-step outputs. Reuses the
    # existing job_digest injection path — no new prompt params at the 5 sites.
    project_recap = await get_project_recap(job_id=str(sess["job_id"]), db=db)
    recap_block = assist_guide.render_project_recap_block(project_recap)
    # §17.844 — brief essentials FIRST: constraints, the operator's hardware
    # inventory, and the approval-gate answers (do-not-re-ask). At step 1 the
    # digest and recap are empty — this block is the only project context.
    # Same valve as the digest (§17.650's job-context concern, default ON).
    from app.config import settings as _settings
    brief_block = ""
    if getattr(_settings, "assist_job_context_enabled", True):
        try:
            _brief = await _post_confirm_brief(db=db, job_id=str(sess["job_id"]))
            brief_block = _brief_essentials_block(_brief)
            # §17.1037 — the brief is the operator's own statement of the
            # project (their domain, their hosts). Hostnames in it are theirs,
            # so a URL on one is not a product claim from memory. Carried on
            # the environment under a leading-underscore key: read by
            # `owned_hosts`, never written back (the reader drops it).
            _bt = _brief_text(_brief)
            if _bt:
                environment = {**environment, "_brief_text": _bt}
        except Exception:
            logger.warning("assist_brief_block_failed job_id=%s", sess.get("job_id"))
            brief_block = ""
    job_digest = "\n\n".join(b for b in (brief_block, recap_block, raw_digest) if b).strip()
    history = await _history_or_transcript(
        history=history, session_id=session_id, db=db, exclude_tail=exclude_tail,
    )
    # §17.1436 — a FRESH pass of a step (unclaimed: no presented_at) is guided from what is true now, not
    # from its previous pass. Live, ADD4 was reset and re-guided, and the stream still opened "📍 Where we
    # are … Next: describe the first screen" and asked the operator to describe it again: its saved recap
    # and the transcript's last turns were the old pass's "describe what you see" guides.
    fresh = False
    try:
        history, fresh = await _drop_previous_pass(history, session_id=session_id, nk=nk, db=db)
    except Exception as exc:
        logger.warning("assist_previous_pass_filter_failed session=%s nk=%s err=%r", session_id, nk, exc)
    recap = None if fresh else await get_step_recap(
        session_id=session_id, node_key=nk,
        title=title or (ctx.title if ctx else None) or nk, db=db,
    )
    conversation = _with_step_recap(_conversation_block_for(history), recap)
    return GenerationMemory(
        environment=environment, verbosity=verbosity, operator_notes=operator_notes,
        job_digest=job_digest, history=history, recap=recap, conversation=conversation,
        project_recap=project_recap,
    )


# ── Guidance generation (§17.486 — human walkthrough per step) ────────────


async def generate_step_guidance(
    *,
    session_id: str,
    node_key: str | None = None,
    refine: str | None = None,
    research: bool | None = None,
    force: bool = False,
    history: list[dict] | None = None,
    db,
) -> dict:
    """Generate (or return cached) the human walkthrough for a step.

    Resolves ``node_key`` from the session's ``current_node_key`` when omitted.
    Delegates generation + caching to ``assist_guide.ensure_guidance``. The
    walkthrough is human-executable instructions (copy-paste commands for
    shell/codegen work, numbered steps for non-coding work), optionally
    grounded by a research pre-pass.
    """
    from app.config import settings
    from app.modules import assist_guide

    sess = (await db.execute(
        text("""
            SELECT id, job_id, status, current_node_key, metadata, notes
              FROM assist_sessions WHERE id = :sid
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        raise ValueError(f"assist session not found: {session_id}")
    if sess["status"] not in ("active", "paused"):
        raise ValueError(f"session status {sess['status']!r} cannot generate guidance")
    job_id = str(sess["job_id"])
    # §17.639 — resolve through the anti-echo guard: an explicit node_key is
    # honored, but an auto-resolved pointer never targets a *finished* step (it
    # self-heals forward instead of re-rendering the committed/handed-off one).
    nk = await _resolve_live_node_key(
        session_id=session_id, node_key=node_key,
        current_node_key=sess["current_node_key"], db=db,
    )
    if not nk:
        raise ValueError(
            "no live step to guide; the session's steps are all finished — "
            "run /assist done to see the result, or /assist next to re-check"
        )

    # §17.1149 — a recipe VERIFY step whose engine-side probe fails is not
    # guided as a ❌ card: the engine inserts (or finds) the repair step and
    # guides THAT. Fail-soft: any error leaves the ordinary path untouched.
    _divert = None
    try:
        from app.modules import engine_setup as _es
        _divert = await _es.prepare_recipe_step(db, session_id, nk)
    except Exception as exc:
        logger.warning("recipe_prepare_failed sid=%s nk=%s err=%r", session_id, nk, exc)
    if _divert:
        nk = _divert["node_key"]
    if research is None:
        research = settings.assist_guide_research

    node_row, ctx = await _assemble_ctx_for_node(db=db, job_id=job_id, node_key=nk)
    # §17.654 — decision nodes get the one-choice-at-a-time, suggest-don't-decide
    # prompt.
    is_decision = is_decision_node(node_row.get("node_type"))
    # §17.751 — single-funnel session memory (env+facts · whole-project digest ·
    # notes · dialogue+transcript fallback · step recap) so this site can't drift
    # memory-blind. Digest excludes this step + its direct parents (already in
    # ctx.assembled_prompt).
    mem = await assemble_generation_memory(
        session_id=session_id, nk=nk, sess=sess, db=db, ctx=ctx,
        exclude_tail=refine, history=history,
    )

    from app.modules import assist_evidence as _ev  # §17.1029
    res = await assist_guide.ensure_guidance(
        session_id=session_id,
        node_key=nk,
        ctx=ctx,
        node_description=node_row.get("description"),
        research=research,
        refine_hint=refine,
        force=force,
        domain=node_row.get("domain"),
        environment=mem.environment,
        verbosity=mem.verbosity,
        job_digest=mem.job_digest,
        operator_notes=mem.operator_notes,
        is_decision=is_decision,
        conversation=mem.conversation,
        operator_conversation=_ev.operator_text(mem.history),  # §17.1029
        flagged=_ev.flagged_values([m for m in (mem.history or [])
                                    if isinstance(m, dict) and m.get("role") == "assistant"]),
        db=db,
    )
    await _record_sourced_values(  # §17.1030
        session_id=session_id, node_key=nk,
        values=(res.get("guidance_meta") or {}).get("sourced_values"), db=db)
    # §17.726/§17.812 — record what the engine told the operator. Cached
    # re-presents are captured too (gap 2): a walkthrough generated before the
    # capture valve was on, or re-shown after intervening turns, was otherwise
    # absent from the durable transcript. capture_assistant_reply dedupes
    # against the node's most recent assistant turn, so a back-to-back replay
    # still writes nothing.
    if (res.get("guidance") or "").strip():
        await capture_assistant_reply(
            session_id=session_id, node_key=nk, kind="guide",
            content=res["guidance"], db=db,
        )
    result = {
        "session_id": session_id,
        "job_id": job_id,
        "node_key": nk,
        "title": ctx.title,
        "tool": ctx.tool,
        **res,
    }
    if _divert:
        result["guidance"] = f"{_divert['note']}\n\n{res.get('guidance') or ''}"
        result["diverted_to"] = {"node_key": nk, "title": _divert["title"], "class": _divert.get("class")}
    # §17.741 — surface the recap to the operator as a "📍 Where we are" panel
    # above the walkthrough (the non-stream path renders result["status_panel"];
    # the stream path yields it as a leading delta — see below).
    if settings.assist_status_panel_enabled:
        panel = assist_guide.render_status_panel(mem.recap)
        if panel:
            result["status_panel"] = panel
    if res.get("status") == "ready":   # §17.2190 — the operator is on nk now: write what follows it
        from app.modules import assist_guide_prefetch
        assist_guide_prefetch.schedule(session_id=session_id, current_node_key=nk)
    return result


async def generate_step_guidance_stream(
    *,
    session_id: str,
    node_key: str | None = None,
    refine: str | None = None,
    research: bool | None = None,
    force: bool = False,
    history: list[dict] | None = None,
    db,
):
    """Streaming sibling of ``generate_step_guidance`` (§17.493).

    Resolves session/node/env (raises ``ValueError`` for a bad session/node so
    the endpoint can map it to HTTP **before** opening the SSE stream), then
    yields the event dicts from ``assist_guide.generate_guidance_stream``.
    """
    from app.config import settings
    from app.modules import assist_guide

    sess = (await db.execute(
        text("""
            SELECT id, job_id, status, current_node_key, metadata, notes
              FROM assist_sessions WHERE id = :sid
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        raise ValueError(f"assist session not found: {session_id}")
    if sess["status"] not in ("active", "paused"):
        raise ValueError(f"session status {sess['status']!r} cannot generate guidance")
    job_id = str(sess["job_id"])
    # §17.639 — resolve through the anti-echo guard: an explicit node_key is
    # honored, but an auto-resolved pointer never targets a *finished* step (it
    # self-heals forward instead of re-rendering the committed/handed-off one).
    nk = await _resolve_live_node_key(
        session_id=session_id, node_key=node_key,
        current_node_key=sess["current_node_key"], db=db,
    )
    if not nk:
        raise ValueError(
            "no live step to guide; the session's steps are all finished — "
            "run /assist done to see the result, or /assist next to re-check"
        )
    # §17.1149 — a recipe VERIFY step whose engine-side probe fails is not
    # guided as a ❌ card: the engine inserts (or finds) the repair step and
    # guides THAT. Fail-soft: any error leaves the ordinary path untouched.
    _divert = None
    try:
        from app.modules import engine_setup as _es
        _divert = await _es.prepare_recipe_step(db, session_id, nk)
    except Exception as exc:
        logger.warning("recipe_prepare_failed sid=%s nk=%s err=%r", session_id, nk, exc)
    if _divert:
        nk = _divert["node_key"]
    if research is None:
        research = settings.assist_guide_research

    node_row, ctx = await _assemble_ctx_for_node(db=db, job_id=job_id, node_key=nk)
    is_decision = is_decision_node(node_row.get("node_type"))  # §17.654
    # §17.751 — single-funnel session memory (see assemble_generation_memory).
    mem = await assemble_generation_memory(
        session_id=session_id, nk=nk, sess=sess, db=db, ctx=ctx,
        exclude_tail=refine, history=history,
    )

    # §17.741 — lead with the operator-facing "📍 Where we are" panel, as a delta
    # so it renders ABOVE the streamed walkthrough. Not teed into _buf: the panel
    # is a derived, ephemeral view of the recap, not part of the guidance text
    # captured to the transcript.
    if settings.assist_status_panel_enabled:
        _panel = assist_guide.render_status_panel(mem.recap)
        if _panel:
            yield {"type": "delta", "text": _panel + "\n\n"}
    if _divert:
        yield {"type": "delta", "text": _divert["note"] + "\n\n"}

    # §17.726 — tee the streamed walkthrough so the assembled reply lands in the
    # transcript once the stream completes.
    from app.modules import assist_evidence as _ev  # §17.1029
    _buf: list[str] = []
    async for ev in assist_guide.generate_guidance_stream(
        session_id=session_id,
        node_key=nk,
        ctx=ctx,
        node_description=node_row.get("description"),
        research=research,
        refine_hint=refine,
        force=force,
        domain=node_row.get("domain"),
        environment=mem.environment,
        verbosity=mem.verbosity,
        job_digest=mem.job_digest,
        operator_notes=mem.operator_notes,
        is_decision=is_decision,
        conversation=mem.conversation,
        operator_conversation=_ev.operator_text(mem.history),  # §17.1029
        flagged=_ev.flagged_values([m for m in (mem.history or [])
                                    if isinstance(m, dict) and m.get("role") == "assistant"]),
        db=db,
    ):
        if ev.get("type") == "delta":
            _buf.append(ev.get("text") or "")
        elif ev.get("type") == "replace":   # §17.1165 — the correction IS the reply
            _buf.clear()
            _buf.append(ev.get("text") or "")
        elif ev.get("type") == "done":  # §17.1030
            await _record_sourced_values(
                session_id=session_id, node_key=nk,
                values=(ev.get("guidance_meta") or {}).get("sourced_values"), db=db)
            ev = {**ev, "node_key": nk}   # §17.1149 — the step actually guided (a repair may have diverted it)
        yield ev
    # §17.812 (gap 2) — cached streams are captured too; the in-capture dedupe
    # keeps back-to-back replays out of the transcript.
    if _buf:
        await capture_assistant_reply(
            session_id=session_id, node_key=nk, kind="guide",
            content="".join(_buf), db=db,
        )
        # §17.2190 — the operator is on nk now: write the walkthrough that follows it
        from app.modules import assist_guide_prefetch
        assist_guide_prefetch.schedule(session_id=session_id, current_node_key=nk)


async def _record_sourced_values(*, session_id: str, node_key: str | None,
                                 values: list | None, db) -> None:
    """§17.1030 — fold the values THIS turn's sources confirmed into the session
    ledger, so later turns credit them without refetching. Fail-soft."""
    items = [{"value": v.get("value"), "kind": v.get("kind"), "node_key": node_key}
             for v in (values or []) if isinstance(v, dict) and v.get("value")]
    if not items:
        return
    try:
        from app.modules.assist_environment import set_environment
        await set_environment(session_id=session_id, sourced_values=items, db=db)
        from app.modules.redaction import redact_secrets   # §17.3310 — a sourced value may be a default password
        logger.info("assist_sourced_values_recorded session_id=%s node_key=%s values=%s",
                    session_id, node_key, redact_secrets(repr([i["value"] for i in items][:6]))[0])
    except Exception as exc:
        logger.warning("assist_sourced_values_record_failed: %s", exc)


def _focus_text(question: str, mem) -> str:
    """§17.1086 — what the turn is about: the operator's words plus the step
    recap's OPEN and NEXT lines (the recap said 'Caddy container … 80/443'
    while the draft said 'e.g., 101 (Jellyfin)')."""
    parts = [question or ""]
    try:
        from app.modules.assist_render import parse_recap
        p = parse_recap(getattr(mem, "recap", None) or "")
        parts.extend(p.get("open") or [])
        if p.get("next"):
            parts.append(p["next"])
    except Exception as exc:   # §17.3290 — the operator's words alone still say what the turn is about
        from app.utils.best_effort import note_swallowed
        note_swallowed("assist_turn_topic_recap_unparsed", exc, log=logger)
    return "\n".join(str(x) for x in parts if x)


async def run_step_research(
    *,
    session_id: str,
    node_key: str | None = None,
    question: str,
    history: list[dict] | None = None,
    capture_reply: bool = True,   # §17.1136 — False when the caller persists the reply itself (one persist per path)
    db,
) -> dict:
    """Confirm an operator-supplied question via the research helpers.

    A side query — not persisted to the step's guidance. Resolves the node's
    domain (when a node is in scope) to bias Milvus retrieval, and (§17.650)
    threads the project's own state — brief, environment, and a digest of the
    work already completed on the job — so the answer relays what THIS project
    established rather than a project-blind web lookup.
    """
    from app.modules import assist_guide

    if not (question or "").strip():
        raise ValueError("research question is empty")
    sess = (await db.execute(
        text("""
            SELECT id, job_id, status, current_node_key, metadata, notes
              FROM assist_sessions WHERE id = :sid
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        raise ValueError(f"assist session not found: {session_id}")
    job_id = str(sess["job_id"])
    nk = node_key or sess["current_node_key"]
    domain = None
    if nk:
        drow = (await db.execute(
            text("SELECT domain FROM dag_nodes WHERE job_id = :jid AND node_key = :nk"),
            {"jid": job_id, "nk": nk},
        )).mappings().first()
        domain = (drow or {}).get("domain")

    # §17.650 — assemble project context the ask/research path was blind to.
    # §17.2488 — the brief AS CONFIRMED (§17.844), like every other assist reader.
    brief = await _post_confirm_brief(db=db, job_id=job_id)
    # §17.751 — same single-funnel session memory as guide/fix. `digest_excludes`
    # is empty here: the ask/research side-query wants the WHOLE-project view
    # (including the current node), not the walkthrough's parents-excluded digest.
    mem = await assemble_generation_memory(
        session_id=session_id, nk=nk or "?", sess=sess, db=db,
        exclude_tail=question, history=history, digest_excludes=set(),
        title=nk or "",
    )
    environment = mem.environment
    context_parts: list[str] = []
    goal = (brief or {}).get("description") or (brief or {}).get("title") or ""
    if isinstance(goal, str) and goal.strip():
        context_parts.append(f"## Project goal\n{goal.strip()}")
    # §17.720 — this path grounded on the bare env block only, so operator NOTES
    # (their decisions/pivots) never reached the answer: a session whose notes
    # said "set up the new Proxmox ISO first" kept getting answers arguing for
    # the brief's in-place plan. Inject the same unified memory (notes + facts,
    # with §17.714 supersession) every other prompt site grounds on.
    context_parts.extend(
        assist_guide._render_memory_or_legacy(mem.environment, mem.operator_notes,
                                              node_key=nk)  # §17.2048 · §17.2487 the resolved step
    )
    if mem.job_digest:
        context_parts.append(mem.job_digest)
    conversation = _conversation_block_for(mem.history)  # §17.687
    # §17.1028 — what may CREDIT a value in the answer: the same context minus
    # the engine's own earlier replies. The full dialogue still reaches the
    # prompt (the model needs it to resolve "that one"); it just cannot vouch
    # for a value the engine itself put there a turn ago.
    from app.modules.assist_evidence import flagged_values, operator_text
    from app.modules.assist_evidence import sourced_values_from_environment as _ev_sourced
    from app.modules.assist_evidence import dominant_products as _ev_products
    from app.modules.assist_evidence import owned_hosts as _ev_owned
    from app.modules.assist_evidence import ledger_text as _ev_ledger
    provenance_parts = list(context_parts)
    _op_text = operator_text(mem.history)
    if _op_text:
        provenance_parts.append("## Operator said\n" + _op_text)
    if conversation:
        context_parts.append(conversation)
    recap_block = assist_guide.render_step_recap_block(mem.recap)  # §17.738
    if recap_block:
        context_parts.append(recap_block)
        provenance_parts.append(recap_block)
    job_context = "\n\n".join(context_parts) or None
    provenance = "\n\n".join(provenance_parts)
    flagged = flagged_values([m for m in (mem.history or [])
                              if isinstance(m, dict) and m.get("role") == "assistant"])

    # §17.1022 — the step's own recap names what the operator is TRYING to do.
    # Their question is a symptom ("I only see two fields"); the goal is in the
    # recap's GOAL/OPEN lines ("router not forwarding ports 80/443 … operator
    # cannot find port forwarding"). Searching the symptom retrieved DNS pages;
    # searching the goal retrieves the port-forwarding guides.
    _recap = ""
    if nk:
        try:
            _rr = (await db.execute(
                text("SELECT progress_recap FROM assist_steps "
                     "WHERE session_id = :sid AND node_key = :nk"),
                {"sid": session_id, "nk": nk},
            )).mappings().first()
            _recap = ((_rr or {}).get("progress_recap") or "").strip()
        except Exception as exc:
            logger.warning("assist_recap_hint_failed: %s", exc)

    res = await assist_guide.research_one(
        question=question, node_key=nk or "?", domain=domain,
        job_context=job_context,
        # §17.1019 — the retrieval side needs the hardware too.
        context_hint=_kb_hint_from(brief, environment, mem.operator_notes,
                                   step_recap=_recap),
        # §17.1021 — and the notes themselves, so the WEB query can enforce the
        # model number rather than ask the query generator to keep it.
        operator_notes=mem.operator_notes,
        goal_terms=_recap_goal_terms(_recap),  # §17.1023 — aim the search at the GOAL
        provenance=provenance, flagged=flagged,  # §17.1028
        sourced=_ev_sourced(mem.environment),  # §17.1030
        owned_hosts=_ev_owned(mem.environment, mem.operator_notes),  # §17.1032
        confirmed=_ev_ledger(mem.environment, mem.operator_notes),  # §17.1034
        topology=_topology_of(mem.environment),  # §17.1083b (assist_inventory.topology_of)
        focus=_focus_text(question, mem),  # §17.1086
        products=_ev_products(mem.environment),  # §17.1088
        prerequisite_env=mem.environment,  # §17.1091
    )
    # §17.1030 — the verifier's report is for the ledger, not the payload.
    _grounding = res.pop("grounding", None) or {}
    await _record_sourced_values(session_id=session_id, node_key=nk,
                                 values=_grounding.get("sourced_now"), db=db)
    # §17.851b — research how-to answers carry commands too: same
    # code-enforced placeholder resolution as walkthroughs and fixes.
    from app.config import settings as _settings
    if (res.get("answer") or "").strip() and _settings.assist_placeholder_resolver_enabled:
        resolved, _rmap = await assist_guide.resolve_placeholders(
            text=res["answer"], session_id=session_id, environment=environment,
            step_title=nk or "", db=db, node_key=nk,  # §17.892 — scoped auto-pin
        )
        res["answer"] = resolved
    # §17.913 — the ask path emits commands too, and it is where the live
    # `qm set 106 --boot order=scsi0;ide2` reached the operator (bash split it).
    # Same two repairs the guide/fix paths get: make it runnable on the box the
    # operator actually has, and flag a command the shell will split.
    if (res.get("answer") or "").strip():
        _fixed, _notes = assist_guide.repair_unavailable_tools(
            res["answer"], environment)
        # §17.957/960 — the ask path hands over file-writing heredocs too, and
        # it had only two of the four paste repairs the guide/fix paths get.
        _fixed, _hx = assist_guide.repair_history_expansion(_fixed)
        _fixed, _esc = assist_guide.repair_unescaped_expansions(_fixed)
        # §17.964/963 — a prompt to come back to, and a paste that fits.
        _fixed, _term = assist_guide.repair_nonterminating_commands(_fixed)
        _fixed, _chunk = assist_guide.split_large_paste_blocks(_fixed)
        _notes = list(_notes) + list(_hx) + list(_esc) + list(_term) + list(_chunk)
        _shell = assist_guide.find_shell_unsafe_commands(_fixed)
        if _shell:
            logger.warning(
                "assist_ask_shell_unsafe session_id=%s node_key=%s token=%r",
                session_id, nk, _shell[0]["token"][:80])
            _notes.append(
                "the shell will SPLIT `" + _shell[0]["token"][:70]
                + "` on an unquoted separator — quote the value or use the "
                  "separator the program expects")
        res["answer"] = _fixed + assist_guide.unavailable_tools_note(_notes)
    # §17.726 — the answer is what the engine told the operator; record it.
    # §17.1136 (ledger D-4) — unless the caller persists it: the turn loop used
    # to capture the same answer again under ITS node key, and when that key was
    # None while this helper had resolved the cursor, the node-scoped dedupe
    # let two rows through.
    if capture_reply and (res.get("answer") or "").strip():
        await capture_assistant_reply(
            session_id=session_id, node_key=nk, kind="ask",
            content=res["answer"], db=db,
        )
    return {"session_id": session_id, "node_key": nk, **res}


# §17.917 — the operator reporting the problem PERSISTS. Distinct from a shell
# error (they may not have run anything) and from a bare complaint about the
# engine: this is an assertion that the step is STILL not achieved, which
# retires whatever was last prescribed for it.
# §17.930 — the §17.917 vocabulary only recognised "still …" phrasings, so the
# plainest possible failure report went unheard. Live (session 613dd1df/T26):
# "neither the first or the 'if that fails' worked" scored False, and
# `qm set 110 --delete hostpci0` was re-prescribed FOUR times over 40 minutes —
# twice BYTE-IDENTICAL — until the operator finally ran it and the shell said
# "cannot delete 'hostpci0' - not set in current configuration!", i.e. it had
# been done long before. Negative-quantifier reports ("neither", "none of
# them", "nothing") are how people actually say a remedy failed.
_STILL_BROKEN_RE = __import__("re").compile(
    r"\bstill\s+(?:not|isn'?t|hasn'?t|haven'?t|won'?t|doesn'?t|does not|"
    r"getting|hung|hangs|stuck|failing|fails|broken|the same)\b"
    r"|\bhave\s+not\s+fixed\b|\bhaven'?t\s+fixed\b|\bnot\s+fixed\b"
    r"|\b(?:didn'?t|did\s+not|does\s+not|doesn'?t|won'?t|will\s+not)"
    r"\s+(?:work|help|fix|boot|start|install)\w*\b"
    r"|\bsame\s+(?:problem|issue|error|result)\b"
    r"|\bno\s+(?:change|difference|luck)\b"
    r"|\bkeeps?\s+(?:hanging|failing|happening)\b"
    # §17.930 — negative quantifiers: "neither/none of/nothing … worked".
    # Bounded gap so it stays within one clause and cannot span a paragraph.
    r"|\bneither\b[^.!?\n]{0,90}\bwork(?:ed|s|ing)?\b"
    r"|\bnone\s+of\s+(?:them|these|those|it|that|the)\b[^.!?\n]{0,60}"
    r"\bwork(?:ed|s|ing)?\b"
    r"|\bnothing\s+(?:worked|works|helped|helps|changed|happened)\b"
    r"|\bnot\s+work(?:ed|ing)\b"
    r"|\bfailed\s+again\b|\bstill\s+broken\b",
    __import__("re").IGNORECASE,
)


def _looks_like_still_broken(msg: str) -> bool:
    """True when the operator asserts the step is STILL not achieved."""
    return bool(_STILL_BROKEN_RE.search(msg or ""))


async def _fix_failure_streak(
    *, session_id: str, node_key: str, db,
) -> tuple[int, str]:
    """§17.881/882 — how many fixes has this step burned without resolving?

    §17.882 counting fix: the first cut counted the LEADING consecutive run of
    kind='fix' assistant turns — so an interleaved Guide press RESET the count
    to zero and the escalation never fired on the live T16 marathon (5 fixes,
    zero escalations). A guide between fixes does not mean the problem changed:
    count EVERY fix turn since the step was claimed (presented_at), and extract
    the fenced commands from ALL of them — each was demonstrably followed by
    the operator returning with another error. Returns
    ``(streak, failed_commands_text)``. Fail-soft → (0, "")."""
    import re as _re
    try:
        async with savepoint(db):  # §17.2494 — a failed read leaves the caller's session usable
            # §17.886 (audit #6) — the streak is NODE-scoped, NOT claim-scoped.
            # The previous `created_at >= presented_at` filter was zeroed every
            # time a §17.878/880 claim-repair re-stamped presented_at mid-marathon,
            # silently disarming the whole §17.881-883 enforcement stack. The
            # node_key scope already isolates the step's troubleshooting history;
            # re-claims of the same node are the same problem context.
            rows = (await db.execute(
                text("""
                    SELECT id, role, kind, content FROM assist_turns
                     WHERE session_id = :sid AND node_key = :nk
                       AND (role = 'operator' OR (role = 'assistant' AND kind = 'fix'))
                     ORDER BY created_at ASC, id ASC
                """),
                {"sid": session_id, "nk": node_key},
            )).mappings().all()

            # §17.916 — "already TRIED" must mean the OPERATOR RAN IT, not that the
            # engine said it. The old query read prescriptions only, so a command
            # the operator never executed counted as an exhausted remedy: it blocked
            # legitimate re-prescription and stapled a false "repeats something
            # already tried" banner above fixes whose content was correct. Proven
            # live — driving the /fix endpoint to verify §17.914 wrote prescriptions
            # the operator never saw, and the very next fix was flagged for them.
            #
            # Evidence of execution, in order of strength:
            #   (a) the operator's paste ECHOES the command (`root@pve:~# qm …`);
            #   (b) the operator's NEXT turn carries a shell ERROR — they ran what
            #       was just handed to them and the shell complained, without
            #       echoing it back.
            # A prescription with neither is not a repeat; the streak still counts
            # it, because burning fixes is itself the escalation signal.
            # §17.1180 — import from where it LIVES. This went through
            # assist_decide, which only re-exports it, and that hop is the
            # sole reason assist_decide had to keep `_SHELL_ERROR_RE` and
            # `_SHELL_PROMPT_LINE_RE` imported-but-unused (pyflakes flagged
            # both). §17.1057's contract wanted the leaf direction; this is
            # the last caller that took the long way round.
            from app.modules.assist_policy import _compute_signals

            prescriptions: list[tuple[int, list[str]]] = []
            operator_turns: list[tuple[int, str, bool]] = []
            streak = 0
            for r in rows:
                content = r.get("content") or ""
                if r.get("role") == "assistant":
                    streak += 1
                    lines: list[str] = []
                    for block in _re.findall(r"```[a-z]*\n(.*?)```", content, _re.S):
                        for ln in block.splitlines():
                            norm = " ".join(ln.split())
                            if norm and not norm.startswith("#"):
                                lines.append(norm)
                    if lines:
                        prescriptions.append((int(r["id"]), lines))
                else:
                    try:
                        err = bool(_compute_signals(content, None)["shell_error"])
                    except Exception:
                        err = False
                    operator_turns.append(
                        (int(r["id"]), " ".join(content.split()), err))

            cmds: list[str] = []
            for pid, lines in prescriptions:
                later = [o for o in operator_turns if o[0] > pid]
                if not later:
                    continue
                echoed = {ln for ln in lines if any(ln in o[1] for o in later)}
                # (b) only the IMMEDIATELY following operator turn, and only when
                # the shell itself reported an error — a vague complaint is not
                # proof they ran anything.
                if not echoed and later[0][2]:
                    echoed = set(lines)
                # (c) §17.917 — the operator saying the problem PERSISTS retires the
                # prescription regardless of execution. §17.916 correctly stopped
                # counting un-run commands as tried, and thereby licensed this:
                # live turn 1446 "You still have not fixed the ubuntu server install
                # and it getting hung up on the install" → turn 1447 re-issued the
                # same `qm set 106 --boot order=scsi0 && qm set 106 --ide2 none &&
                # qm start` it had just given. Whether or not they ran it, they have
                # told us it did not resolve the step; re-offering it is the §17.906
                # loop by another route.
                # §17.930 — scan EVERY later operator turn, not just the
                # immediately-following one. The §17.917 cut read `later[0]` only,
                # so a failure report separated from the prescription by anything
                # at all — a clarifying question, a `note` double-record, an
                # intervening ask — never retired it. That is exactly the live T26
                # shape: the fix landed 23:35, a `note` was recorded 23:36, and the
                # operator's "neither … worked" arrived at 00:07 as later[1]. The
                # prescription stayed "untried" and came back three more times.
                if not echoed and any(_looks_like_still_broken(o[1]) for o in later):
                    echoed = set(lines)
                for ln in lines:
                    if ln in echoed and ln not in cmds:
                        cmds.append(ln)
            # §17.906 — the caller truncates to [:3000] for the PROMPT; the gate
            # reads the full string, so a wide cap here costs no tokens.
            return streak, "\n\n".join(cmds[:40])
    except Exception as e:
        # §17.882b — WARNING, not debug: a swallowed error here silently
        # disables the whole no-repeat enforcement stack (lived it).
        logger.warning("assist_fix_streak_failed session_id=%s err=%r", session_id, e)
        return 0, ""


async def _reopen_step_mirrored(
    *, db, job_id: str, session_id: str, node_key: str,
    preserve_guidance: bool = False, reset_downstream: bool = False,
) -> list[str]:
    """§17.899/§17.901 — put a completed step back in play, on BOTH tables plus
    the session pointer, in ONE commit (mirror invariant §17.286).

    `preserve_guidance` is the difference between the two callers, and it
    matters more than it looks:

      * False (a §17.899 DENIAL) — the project moved on and the cached
        walkthrough was written against a state that no longer holds, so drop
        it and redraw (§17.894).
      * True (a §17.901 BACK-A-STEP) — nothing about the project changed; the
        operator just mis-clicked. Redrawing here is what makes "redo a step"
        land somewhere unrecognisable: a fresh generation is a DIFFERENT
        walkthrough, so the operator is returned to a step they were halfway
        through and handed unfamiliar instructions. Keep the exact text they
        were working from.

    §17.2143 — this is the reopen CHOKE POINT, so it keeps the §17.1056
    pre-image (the step's evidence and the node's output it is about to null)
    exactly as the re-plan reopen does; `restore_reopened_step` had nothing to
    restore after a step-back or a denial. With `reset_downstream` (a denial:
    the work was NOT done) every DONE node downstream of the step is reset too
    — §17.1176's transitive rule, since their results stand on the output
    being withdrawn — each with its own pre-image. Returns the downstream keys
    it reset.
    """
    # §17.1112 — the reopened step becomes the cursor; any OTHER presented
    # step would otherwise win `_load_presented_step` next turn (ledger D-1).
    # The reopen itself goes through the oracle (terminal → pending|presented).
    from app.modules.assist_step_fsm import check as _fsm_check
    from app.modules.assist_replan import capture_preimages, store_preimages
    # §17.2149 — the per-session lock every cursor move takes first (claim /
    # goto / submit / tracker retire / reopen); this reopen commits below.
    await db.execute(text("SELECT 1 FROM assist_sessions WHERE id = :sid FOR UPDATE"), {"sid": session_id})
    _prior = (await db.execute(
        text("SELECT status FROM assist_steps WHERE session_id=:sid AND node_key=:nk"),
        {"sid": session_id, "nk": node_key})).scalar()
    downstream: list[str] = []
    if reset_downstream:
        try:
            from app.modules.assist_replan import downstream_node_keys_many
            _closure = await downstream_node_keys_many(db=db, job_id=job_id, roots=[node_key])
            if _closure:
                downstream = list((await db.execute(
                    text("SELECT node_key FROM dag_nodes WHERE job_id = :jid "
                         "AND node_key = ANY(:keys) AND status = 'done'"),
                    {"jid": job_id, "keys": [k for k in _closure if k != node_key]},
                )).scalars().all())
        except Exception as exc:   # fail-soft: a closure miss must not block the reopen
            logger.warning("reopen_closure_failed session_id=%s node_key=%s err=%r", session_id, node_key, exc)
            downstream = []
    preimages = await capture_preimages(db=db, session_id=session_id, node_keys=[node_key, *downstream])
    await _unclaim_other_presented(db=db, session_id=session_id, keep_node_key=node_key,
                                   site="reopen_step")
    if isinstance(_prior, str) and _prior:
        _fsm_check("reopen_step", src=_prior, dst="presented" if preserve_guidance else "pending",
                   node_status="pending", node_key=node_key,
                   trigger="reopen" if _prior in ("committed", "skipped", "handed_off", "escalated") else None)
    # §17.1119 (ledger S-8) — never reset a node the executor is running (a
    # §17.856 handoff in flight); its own guarded write settles it.
    await db.execute(
        text("UPDATE dag_nodes SET status='pending', output_text=NULL, "
             "completed_at=NULL, updated_at=NOW() "
             "WHERE job_id=:jid AND node_key=:nk AND status <> 'running'"),
        {"jid": job_id, "nk": node_key},
    )
    if preserve_guidance:
        # presented_at is kept too — re-presenting is exactly what we want.
        await db.execute(
            text("UPDATE assist_steps "
                 "SET status='presented', committed_at=NULL, submitted_at=NULL, "
                 "    evidence=NULL, evidence_kind=NULL, updated_at=NOW() "
                 "WHERE session_id=:sid AND node_key=:nk"),
            {"sid": session_id, "nk": node_key},
        )
    else:
        await db.execute(
            text("UPDATE assist_steps "
                 "SET status='pending', committed_at=NULL, submitted_at=NULL, "
                 "    evidence=NULL, evidence_kind=NULL, presented_at=NULL, "
                 "    guidance=NULL, guidance_status='none', "
                 "    guidance_generated_at=NULL, "
                 "    progress_recap=NULL, progress_recap_turns=0, "    # §17.1436 — the old pass's recap
                 "    updated_at=NOW() "
                 "WHERE session_id=:sid AND node_key=:nk"),
            {"sid": session_id, "nk": node_key},
        )
    if downstream:
        # §17.2143 — the apply_note_replan reopen shape (§17.747/§17.1176):
        # guarded on status='done' so nothing else is touched.
        _reset = list((await db.execute(
            text("UPDATE dag_nodes SET status='pending', output_text=NULL, completed_at=NULL, updated_at=NOW() "
                 "WHERE job_id=:jid AND node_key = ANY(:keys) AND status='done' RETURNING node_key"),
            {"jid": job_id, "keys": downstream},
        )).scalars().all())
        for pi in preimages:
            if pi["node_key"] in _reset:
                _fsm_check("reopen_step_downstream", src=pi.get("step_status"), dst="pending",
                           node_status="pending", node_key=pi["node_key"],
                           trigger="reopen" if pi.get("step_status") in ("committed", "skipped", "handed_off",
                                                                          "escalated") else None)
        if _reset:
            await db.execute(
                text("UPDATE assist_steps "
                     "SET status='pending', evidence=NULL, evidence_kind=NULL, "
                     "    evidence_meta='{}'::jsonb, submitted_at=NULL, committed_at=NULL, presented_at=NULL, "
                     "    replan_triggered=TRUE, guidance=NULL, guidance_meta='{}'::jsonb, "
                     "    guidance_status='none', guidance_generated_at=NULL, updated_at=NOW() "
                     "WHERE session_id=:sid AND node_key = ANY(:keys) AND status <> 'skipped'"),
                {"sid": session_id, "keys": _reset},
            )
            logger.info("assist_reopen_transitive session_id=%s root=%s also_reopening=%r "
                        "(their result derives from the output being withdrawn)",
                        session_id, node_key, _reset)
        downstream = _reset
    await store_preimages(db=db, session_id=session_id,
                          preimages=[pi for pi in preimages if pi["node_key"] in (node_key, *downstream)])
    await db.execute(
        text("UPDATE assist_sessions SET current_node_key=:nk, updated_at=NOW() "
             "WHERE id=:sid AND status IN ('active','paused')"),
        {"nk": node_key, "sid": session_id},
    )
    await db.commit()
    return downstream


#: §17.938 — steps a `goto` may present. A terminal step is NOT navigable this
#: way: silently un-completing finished work to satisfy a dropdown selection is
#: a plan mutation nobody asked for. ↩ Back a step is the deliberate reopen and
#: says so in its own copy.
_GOTO_PRESENTABLE = ("pending", "presented", "awaiting_input")


async def list_steps(*, session_id: str, db) -> list[dict]:
    """§17.938 — every step in this session's plan, for the step picker.

    Joins the assist step to its dag node so one call carries both halves the
    operator needs to choose: the TITLE (a bare `T26` means nothing) and both
    statuses. Ordered the way the plan runs, not alphabetically — `T9` must not
    sort after `T35`.
    """
    try:
        async with savepoint(db):  # §17.2494 — a failed read leaves the caller's session usable
            rows = (await db.execute(
                text("""
                    SELECT s.node_key,
                           n.title,
                           s.status              AS step_status,
                           n.status              AS node_status,
                           n.execution_order,
                           n.depends_on,
                           (COALESCE(s.guidance, '') <> '') AS has_guidance,
                           s.presented_at        -- §17.1434: the page's auto-guide counts only this pass's turns
                      FROM assist_steps s
                      JOIN dag_nodes n
                        ON n.job_id = s.job_id AND n.node_key = s.node_key
                     WHERE s.session_id = :sid
                     ORDER BY n.execution_order NULLS LAST,
                              length(s.node_key), s.node_key
                """),
                {"sid": session_id},
            )).mappings().all()
            steps = [dict(r) for r in rows]
            # §17.1007 — annotate each step with its phase, so a 41-step session
            # has a gradient the operator can feel instead of one flat counter.
            # Compute-on-read (§17.811 precedent) and fail-soft: a picker must
            # never break the view, so a phase failure just leaves the plain
            # totals the client already knows how to render.
            try:
                from app.modules.dag_phases import compute_phases
                for key, info in compute_phases(steps).items():
                    for st in steps:
                        if st["node_key"] == key:
                            st.update(info)
                            break
            except Exception as e:
                logger.warning("assist_phase_annotate_failed session_id=%s err=%r", session_id, e)
            return steps
    except Exception as e:
        logger.warning("assist_list_steps_failed session_id=%s err=%r", session_id, e)
        return []


async def _unclaim_other_presented(*, db, session_id: str, keep_node_key: str, site: str) -> list[str]:
    """§17.1112 (Phase 1 ledger D-1) — a session may hold ONE presented step:
    the one the cursor points at. `goto_step` and `_reopen_step_mirrored`
    presented their target and moved the cursor but never un-claimed the step
    the operator left, so `_load_presented_step` (EARLIEST presented) plus the
    §17.1103 self-heal snapped the cursor back one turn later — a forward goto
    lasted exactly one turn. This un-claims every OTHER presented/awaiting_input
    step (FSM trigger `unclaim`: → pending), keeping its guidance and
    presented_at so returning to it re-presents the same walkthrough (§17.901).
    Returns the keys it un-claimed."""
    from app.modules.assist_step_fsm import check as _fsm_check

    others = (await db.execute(
        text("SELECT node_key, status FROM assist_steps "
             " WHERE session_id = :sid AND node_key <> :nk "
             "   AND status IN ('presented', 'awaiting_input')"),
        {"sid": session_id, "nk": keep_node_key},
    )).mappings().all()
    if not others:
        return []
    for o in others:
        _fsm_check(site, src=o["status"], dst="pending", node_status="pending",
                   node_key=o["node_key"], trigger="unclaim")
    await db.execute(
        text("UPDATE assist_steps SET status = 'pending', updated_at = NOW() "
             " WHERE session_id = :sid AND node_key <> :nk "
             "   AND status IN ('presented', 'awaiting_input')"),
        {"sid": session_id, "nk": keep_node_key},
    )
    keys = [o["node_key"] for o in others]
    logger.info("assist_unclaimed_stale_presented site=%s session_id=%s kept=%s unclaimed=%s",
                site, session_id, keep_node_key, keys)
    return keys


async def goto_step(*, session_id: str, node_key: str, db) -> dict:
    """§17.938 — move the operator to `node_key` and present it.

    The operator asked for "a simpler means to jump between the different nodes
    within the chat". Until now the only navigation was ✓ Done (forward one),
    ↩ Back a step (back one, terminal steps only) and ↻ Re-show (stay put) —
    there was no way to reach an arbitrary step at all.

    Deliberately NARROW. It moves the pointer and presents the target; it does
    not un-complete anything (see `_GOTO_PRESENTABLE`), and it PRESERVES an
    existing walkthrough rather than regenerating — §17.901's lesson, that
    redrawing hands the operator different instructions for work they were
    part-way through, applies to arriving at a step exactly as it does to
    returning to one.

    Returns ``{"ok": True, "node_key", "title", "guidance"}`` or
    ``{"ok": False, "reason": ...}`` so the caller can say WHY.
    """
    sess = (await db.execute(
        text("SELECT job_id, status FROM assist_sessions WHERE id = :sid FOR UPDATE"),  # §17.2149 — session lock
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        return {"ok": False, "reason": "no_session"}
    if sess["status"] not in ("active", "paused"):
        await db.commit()   # §17.2149 — release the session lock on every refusal
        return {"ok": False, "reason": "session_terminal"}
    job_id = str(sess["job_id"])

    row = (await db.execute(
        text("""
            SELECT s.status AS step_status, n.status AS node_status, n.title
              FROM assist_steps s
              JOIN dag_nodes n ON n.job_id = s.job_id AND n.node_key = s.node_key
             WHERE s.session_id = :sid AND s.node_key = :nk
        """),
        {"sid": session_id, "nk": node_key},
    )).mappings().first()
    if not row:
        await db.commit()   # §17.2149 — release the session lock on every refusal
        return {"ok": False, "reason": "unknown_step"}
    # §17.936's guard, same reasoning: the executor owns a running node.
    if row["node_status"] == "running":
        await db.commit()
        return {"ok": False, "reason": "executor_running", "title": row["title"]}
    if row["step_status"] not in _GOTO_PRESENTABLE:
        await db.commit()
        return {"ok": False, "reason": "terminal_step",
                "title": row["title"], "step_status": row["step_status"]}

    # §17.1112 — ONE presented step per session: un-claim the one being left,
    # then present the target. Both moves through the FSM oracle (§17.1074).
    from app.modules.assist_step_fsm import check as _fsm_check
    await _unclaim_other_presented(db=db, session_id=session_id, keep_node_key=node_key, site="goto_step")
    _fsm_check("goto_step", src=row["step_status"], dst="presented", node_status=row["node_status"],
               node_key=node_key, trigger="goto")
    # §17.2149 — guarded on the presentable states, and the rowcount read:
    # unguarded, a goto racing a commit of the same step put the COMMITTED
    # step back to 'presented' (its node stayed done — a mirror break).
    _upd = await db.execute(
        text("UPDATE assist_steps "
             "   SET status = 'presented', "
             "       presented_at = COALESCE(presented_at, NOW()), "
             "       updated_at = NOW() "
             " WHERE session_id = :sid AND node_key = :nk "
             "   AND status IN ('pending', 'presented', 'awaiting_input')"),
        {"sid": session_id, "nk": node_key},
    )
    if _upd.rowcount != 1:
        await db.rollback()   # the un-claim above goes with it
        logger.info("assist_goto_refused_raced session_id=%s node_key=%s", session_id, node_key)
        return {"ok": False, "reason": "terminal_step", "title": row["title"]}
    await db.execute(
        text("UPDATE assist_sessions SET current_node_key = :nk, updated_at = NOW() "
             " WHERE id = :sid AND status IN ('active','paused')"),
        {"nk": node_key, "sid": session_id},
    )
    await db.commit()
    guidance = (await db.execute(
        text("SELECT guidance FROM assist_steps "
             " WHERE session_id = :sid AND node_key = :nk"),
        {"sid": session_id, "nk": node_key},
    )).scalar()
    logger.info("assist_goto_step session_id=%s node_key=%s has_guidance=%s",
                session_id, node_key, bool(guidance))
    return {"ok": True, "node_key": node_key,
            "title": row["title"] or node_key, "guidance": guidance or ""}


#: §17.936 — the states ↩ Back a step can return FROM. `handed_off` was
#: missing, so the operator-facing undo 409'd on a step delegated to the
#: engine. Found the hard way: a test-lane write handed off the live T26
#: ("Install AI VM OS") and advanced the operator to T27, and `step_back`
#: could not repair it — the fix had to be hand-written SQL against all three
#: mirrored tables. Every one of these three states moves the pointer FORWARD
#: off a step the operator may not have finished, which is the whole premise
#: of §17.901.
_STEP_BACK_FROM = ("committed", "skipped", "handed_off")


async def step_back(*, session_id: str, node_key: str | None = None, db) -> dict | None:
    """§17.901 — undo the last completed step and return the operator to it.

    The gap this fills: `✓ Done → next step` is a one-way door. A mis-click
    closed a step the operator had NOT finished, and the only nearby verb —
    `↻ Re-show step` — re-presents the step the pointer has already moved TO,
    which is why "redo a step brings it to a weird place": it shows the NEXT
    step, not the one you meant to get back to.

    Unlike §17.899's denial reopen this is deliberately unbounded by time or
    turn count (an operator may notice the mis-click much later) and it
    PRESERVES the walkthrough, because nothing about the project changed.

    Without `node_key`, targets the most recently committed step. Returns
    ``{node_key, title, was}`` or None when there is nothing to step back to.
    """
    try:
        sess = (await db.execute(
            text("SELECT job_id, status, current_node_key FROM assist_sessions "
                 "WHERE id = :sid"),
            {"sid": session_id},
        )).mappings().first()
        if not sess or sess["status"] not in ("active", "paused"):
            return None
        job_id = str(sess["job_id"])
        if node_key:
            row = (await db.execute(
                text("SELECT node_key, status FROM assist_steps "
                     "WHERE session_id=:sid AND node_key=:nk"),
                {"sid": session_id, "nk": node_key},
            )).mappings().first()
            if not row or row["status"] not in _STEP_BACK_FROM:
                return None
            nk = row["node_key"]
            was = row["status"]
        else:
            # Most recent terminal step. Skipped steps count: ⏩ Skip is just as
            # mis-clickable as ✓ Done, and both leave the operator stranded
            # forward of where they meant to be. §17.936 — so does 🤝 Engine
            # does it.
            row = (await db.execute(
                text("SELECT node_key, status FROM assist_steps "
                     "WHERE session_id = :sid AND status = ANY(:states) "
                     "ORDER BY COALESCE(committed_at, updated_at) DESC LIMIT 1"),
                {"sid": session_id, "states": list(_STEP_BACK_FROM)},
            )).mappings().first()
            if not row:
                return None
            nk, was = row["node_key"], row["status"]

        node = (await db.execute(
            text("SELECT title, status FROM dag_nodes "
                 "WHERE job_id=:jid AND node_key=:nk"),
            {"jid": job_id, "nk": nk},
        )).mappings().first()
        # §17.936 — a handed-off step may be IN FLIGHT. `🤝 Engine does it`
        # delegates to the autonomous executor, which claims the node as
        # `running`; reopening underneath it would race a live writer and
        # leave the two tables disagreeing about who owns the step. A
        # committed or skipped step can never be in this state, so the guard
        # is specific to the status §17.936 added.
        if was == "handed_off" and (node or {}).get("status") == "running":
            logger.info(
                "assist_step_back_refused reason=executor_running "
                "session_id=%s node_key=%s", session_id, nk)
            return None
        # Read the preserved walkthrough BEFORE the reopen and hand it back, so
        # the caller can re-render it WITHOUT going through ensure_guidance.
        #
        # This is not an optimization, it is the whole point. The reopen sets
        # dag_nodes.updated_at = NOW(), which makes §17.894's `replanned` probe
        # (n.node_key = :nk AND n.updated_at > :gen) fire — so a guide call
        # after a step-back would judge the cache stale and REGENERATE, handing
        # the operator a different walkthrough for work they were part-way
        # through. That is precisely the "redo a step lands somewhere weird"
        # behavior this endpoint exists to remove.
        guidance = (await db.execute(
            text("SELECT guidance FROM assist_steps "
                 "WHERE session_id=:sid AND node_key=:nk"),
            {"sid": session_id, "nk": nk},
        )).scalar()
        await _reopen_step_mirrored(
            db=db, job_id=job_id, session_id=session_id, node_key=nk,
            preserve_guidance=True,
        )
        logger.info("assist_step_back session_id=%s node_key=%s was=%s has_guidance=%s",
                    session_id, nk, was, bool(guidance))
        return {"node_key": nk, "title": (node or {}).get("title") or nk,
                "was": was, "guidance": guidance or ""}
    except Exception as e:
        # §17.2142 — the reopen writes several statements before it commits; a
        # failure part-way (the strict FSM raising after the un-claim wrote)
        # must not leave them pending on the caller's session to be committed
        # by whatever runs next.
        from app.utils.best_effort import rollback_quietly
        await rollback_quietly(db, where="assist_step_back", log=logger)
        logger.warning("assist_step_back_failed session_id=%s err=%r", session_id, e)
        return None


async def reopen_denied_step(*, session_id: str, message: str, db) -> dict | None:
    """§17.899 — the operator says work the engine closed was not actually done.
    Reopen that step (mirror invariant §17.286) and point the session at it.

    The missing half of §17.890. That change let a completion CLAIM outrank the
    verifier; this handles a claim that was about the wrong thing. Live
    incident: "It worked Ubuntu Server is now downloading!" closed T23 "Install
    PalWorld server" (the claim was about the OS ISO), and 62 seconds later
    "But we have ONLY installed the ubuntu server and have not installed
    anything else" was correctly not-a-claim — and then ignored. T23 stayed
    done, its PalWorld work migrated into T24, and T24 churned for 22 hours
    unable to satisfy its own goal.

    Deterministic and tightly bounded, because reopening is a plan mutation:
      * the message must be an explicit denial (``looks_like_completion_denial``);
      * only the MOST RECENTLY committed step is eligible;
      * it must have been committed within ``assist_denial_reopen_window_s``
        (default 30 min) — a denial hours later is about something else;
      * at most ``assist_denial_reopen_max_turns`` operator turns may have
        happened since that commit (default 3): a correction comes immediately.

    Returns ``{node_key, title, evidence}`` on a reopen, else ``None``. Fail-soft:
    any error logs LOUD (§17.882b) and returns ``None`` so the turn proceeds.
    """
    from app.config import settings
    from app.modules import assist_policy

    if not settings.assist_denial_reopen_enabled:
        return None
    if not assist_policy.looks_like_completion_denial(message or ""):
        return None
    try:
        sess = (await db.execute(
            text("SELECT job_id, status FROM assist_sessions WHERE id = :sid"),
            {"sid": session_id},
        )).mappings().first()
        if not sess or sess["status"] not in ("active", "paused"):
            return None
        job_id = str(sess["job_id"])
        # The most recently COMMITTED step, and only if it is recent enough.
        row = (await db.execute(
            text("""
                SELECT node_key, committed_at,
                       EXTRACT(EPOCH FROM (NOW() - committed_at)) AS age_s
                  FROM assist_steps
                 WHERE session_id = :sid AND status = 'committed'
                   AND committed_at IS NOT NULL
                 ORDER BY committed_at DESC
                 LIMIT 1
            """),
            {"sid": session_id},
        )).mappings().first()
        if not row:
            return None
        if float(row["age_s"] or 0) > settings.assist_denial_reopen_window_s:
            logger.info(
                "assist_denial_reopen_skipped reason=too_old session_id=%s nk=%s age_s=%.0f",
                session_id, row["node_key"], float(row["age_s"] or 0))
            return None
        nk = row["node_key"]
        # §17.2202 — one per operator INPUT. `kind <> 'submit'` dropped the
        # second copy of a message the turn submitted; one input is one row
        # now (a submitted message IS the `submit` row), so that filter would
        # drop the input itself.
        from app.modules.assist_turns import operator_inputs_since
        turns_since = await operator_inputs_since(
            session_id=session_id, since=row["committed_at"], db=db)
        # This turn's own message is already captured, so it counts itself.
        if int(turns_since) > settings.assist_denial_reopen_max_turns:
            logger.info(
                "assist_denial_reopen_skipped reason=too_many_turns session_id=%s "
                "nk=%s turns=%d", session_id, nk, int(turns_since))
            return None

        node = (await db.execute(
            text("SELECT title, output_text FROM dag_nodes "
                 "WHERE job_id = :jid AND node_key = :nk"),
            {"jid": job_id, "nk": nk},
        )).mappings().first()

        _downstream = await _reopen_step_mirrored(
            db=db, job_id=job_id, session_id=session_id, node_key=nk,
            # A denial means the PROJECT moved on, so the cached walkthrough was
            # written against a state that no longer holds (§17.894) — redraw it.
            preserve_guidance=False,
            # §17.2143 — the work was NOT done, so nothing built on it stands
            # (§17.1176 H5b: the reopen is transitive, as the re-plan's is).
            reset_downstream=True,
        )
        logger.warning(  # LOUD: a plan mutation from operator words
            "assist_denial_reopen session_id=%s node_key=%s downstream=%r msg=%r",
            session_id, nk, _downstream, (message or "")[:120])
        return {
            "node_key": nk,
            "title": (node or {}).get("title") or nk,
            "evidence": (node or {}).get("output_text") or "",
            "downstream_reopened": _downstream,
        }
    except Exception as e:
        from app.utils.best_effort import rollback_quietly   # §17.2142 — never leave a half-written reopen
        await rollback_quietly(db, where="assist_denial_reopen", log=logger)
        logger.warning("assist_denial_reopen_failed session_id=%s err=%r",
                       session_id, e)
        return None


# §17.908 — a bolded imperative is a prescription the operator acts on, and
# reversing one silently is the same defect as re-issuing a dead command.
# Anchored to an instruction verb so ordinary emphasis is not swept up.
# `type` and `enter` are excluded on purpose: they are nouns as often as verbs
# here, and **Type of Install:** is a LABEL, not an instruction. A directive also
# has to SAY something — bare **do not** emphasis is not a prescription.
_BOLD_DIRECTIVE_RE = __import__("re").compile(
    r"\*\*((?:select|choose|pick|click|press|use|set|enable|disable|"
    r"skip|avoid|do not|don't|leave|keep|accept|decline)\b[^*]{0,200})\*\*",
    __import__("re").IGNORECASE,
)
_MIN_DIRECTIVE_CHARS = 15


async def _prescribed_commands(*, session_id: str, node_key: str, db) -> str:
    """§17.898 — what the ENGINE told the operator to run on this step.

    The live incident this exists for: on T24 the engine's own guide (turn
    1319) and ask (turn 1308) prescribed ``pct enter 106`` — a CONTAINER
    command — for a resource its own facts ledger records as ``VM 106``. When
    it failed, the fix turn (1330) opened with *"The error happened because YOU
    used `pct enter`"*. The engine had no record of its own prescriptions, so
    it misattributed its mistake to the operator and could not reason "I never
    asked you to start a container."

    §17.881's ``_fix_failure_streak`` already extracts commands, but only from
    ``kind='fix'`` turns — the two turns that actually issued ``pct enter``
    were a guide and an ask, so they were invisible. This reads EVERY
    assistant turn on the step and labels each command with the turn that
    issued it. Fail-soft → "" (self-attribution is grounding, never a blocker).
    """
    import re as _re
    try:
        async with savepoint(db):  # §17.2494 — a failed read leaves the caller's session usable
            rows = (await db.execute(
                text("""
                    SELECT kind, content FROM assist_turns
                     WHERE session_id = :sid AND node_key = :nk AND role = 'assistant'
                     ORDER BY created_at DESC, id DESC LIMIT 40
                """),
                {"sid": session_id, "nk": node_key},
            )).mappings().all()
            # §17.908 — SEPARATE budgets. A single shared cap let commands from the
            # newest turns crowd out prose from older ones: on the live step the
            # contradicted recommendation sat 14 turns back, well inside the row
            # window, but every slot was already spent on commands before the loop
            # reached it. (Third instance of this shape today — see §17.906's
            # cmds[:10] and the LIMIT 12 row window.)
            cmds: list[str] = []
            directives: list[str] = []
            seen: set[str] = set()
            for r in rows:
                kind = r.get("kind") or "reply"
                content = r.get("content") or ""
                for block in _re.findall(r"```[a-z]*\n(.*?)```", content, _re.S):
                    b = block.strip()
                    if b and b not in seen:
                        seen.add(b)
                        cmds.append(f"[{kind}] {b}")
                # §17.908 — PROSE prescriptions, not just commands. Live T23: turn
                # 1362 said **Select "Ubuntu Server" (the full version), NOT the
                # minimized version.**; turn 1382 said **Select "Ubuntu Server
                # (minimized)"** — a straight reversal, unacknowledged, because only
                # fenced COMMANDS were ever fed back and the advice was prose. An
                # installer choice is a prescription exactly like a command is.
                for bold in _BOLD_DIRECTIVE_RE.findall(content):
                    d = " ".join(bold.split())
                    if len(d) >= _MIN_DIRECTIVE_CHARS and d not in seen:
                        seen.add(d)
                        directives.append(f"[{kind} · told the operator] {d}")
            return "\n\n".join(cmds[:14] + directives[:10])
    except Exception as e:
        logger.warning("assist_prescribed_commands_failed session_id=%s err=%r",
                       session_id, e)
        return ""


async def run_step_fix(
    *,
    session_id: str,
    node_key: str | None = None,
    error: str,
    research: bool | None = None,
    history: list[dict] | None = None,
    capture_reply: bool = True,   # §17.1099 — False when the caller persists the final (trailer-augmented) copy itself
    db,
) -> dict:
    """Diagnose an operator-reported error on a step and return corrected steps.

    Resolves the node from ``current_node_key`` when omitted, threads the
    session environment, and auto-records the error to the friction log so
    real blockers are captured for the post-mortem.
    """
    from app.config import settings
    # §17.1154 — the deterministic guest-reachability check runs ahead of the
    # model here too (the SPA's 🔧 Fix button and the CLI reach this directly).
    try:
        from app.modules import assist_guest_reach as _gr
        _reach = await _gr.check_and_act(db=db, session_id=session_id, node_key=node_key, error_text=error,
                                         capture_reply=capture_reply)
    except Exception as exc:
        logger.warning("guest_reach_failed sid=%s err=%r", session_id, exc)
        _reach = None
    if _reach:
        return {"session_id": session_id, "node_key": node_key, "fix": _reach["text"], "status": "ready",
                "guidance_meta": {"deterministic": True, "guest_check": _reach.get("verdict"), "inserted_step": _reach.get("step")},
                "inserted_step": _reach.get("step")}
    from app.modules import assist_guide

    if not (error or "").strip():
        raise ValueError("error text is empty")
    sess = (await db.execute(
        text("""
            SELECT id, job_id, status, current_node_key, metadata, notes
              FROM assist_sessions WHERE id = :sid
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        raise ValueError(f"assist session not found: {session_id}")
    if sess["status"] not in ("active", "paused"):
        raise ValueError(f"session status {sess['status']!r} cannot run fix")
    job_id = str(sess["job_id"])
    # NB: fix does NOT use the §17.639 anti-echo guard — the operator is
    # diagnosing a problem with the step they just did (which may be terminal),
    # so we must target the referenced/current step, not heal forward to an
    # unrelated future one. The guard is scoped to the guidance path (the thing
    # that re-renders a walkthrough and thus echoes).
    nk = node_key or sess["current_node_key"]
    if not nk:
        raise ValueError(
            "no node_key supplied and session has no current step; "
            "claim one with /assist next first"
        )
    if research is None:
        research = settings.assist_guide_research

    node_row, ctx = await _assemble_ctx_for_node(db=db, job_id=job_id, node_key=nk)
    # §17.745/751 — /fix is the most-used assist path and was historically the
    # last memory-blind site; it now injects the SAME single-funnel session memory
    # as /guide (env+facts · digest · notes+§17.714 supersession · dialogue+recap),
    # so an explicit pivot or easiest-tool preference always reaches it.
    mem = await assemble_generation_memory(
        session_id=session_id, nk=nk, sess=sess, db=db, ctx=ctx,
        exclude_tail=error, history=history,
    )
    # §17.881 — repeat-failure escalation: consecutive unresolved fixes on this
    # node mean the current METHOD is failing, not just the last command. The
    # streak + the previously-prescribed commands thread into generate_fix,
    # which (at threshold) demands a materially different approach and floors
    # the research query budget.
    streak, failed_cmds = await _fix_failure_streak(
        session_id=session_id, node_key=nk, db=db,
    )
    # §17.898 — the engine's OWN prescriptions on this step, so a fix can never
    # again blame the operator for a command the engine issued.
    prescribed = await _prescribed_commands(session_id=session_id, node_key=nk, db=db)
    # §17.925 — the recent thread on this step, so generate_fix can tell whether
    # it has been advancing the step's definition of done or yak-shaving. Live:
    # six consecutive replies about `qemu-guest-agent` on a step whose criteria
    # name SSH and a login prompt.
    recent_replies: list[str] = []
    try:
        async with savepoint(db):  # §17.1132 — a failure here rolls back ONLY this optional work
            _rows = (await db.execute(
                text("""
                    SELECT content FROM assist_turns
                     WHERE session_id = :sid AND node_key = :nk
                       AND role = 'assistant' AND kind IN ('fix', 'guide')
                     ORDER BY created_at DESC, id DESC LIMIT 4
                """),
                {"sid": session_id, "nk": nk},
            )).mappings().all()
            recent_replies = [r.get("content") or "" for r in _rows]
    except Exception as e:
        logger.warning("assist_recent_replies_failed session_id=%s err=%r",
                       session_id, e)
    # §17.973 — every cause this step has already tested and eliminated. Derived
    # from the turns on read (no new capture, so it cannot drift), because the
    # engine states each hypothesis under `## Diagnosis` and then forgets it:
    # T34 spent 11 fix turns re-diagnosing "App.jsx is corrupted" four separate
    # times, twice AFTER concluding the file was complete and correct.

    try:
        from app.modules.assist_runner_lookup import recent_lookups as _recent_lookups
        _runner_ledger = await _recent_lookups(db, session_id)
    except Exception as exc:
        logger.warning("runner_ledger_failed sid=%s err=%r", session_id, exc)
        _runner_ledger = []
    hypotheses: dict = {"eliminated": [], "current": ""}
    try:
        from app.modules.assist_hypotheses import harvest
        from app.modules.assist_runner_lookup import find_dead_channel_commands as _dead_cmds
        from app.modules.assist_draft import resource_kinds_from_facts as _kinds_of, find_resource_kind_violations as _wrong_kind
        _kinds_h = _kinds_of(mem.environment)
        _hrows = (await db.execute(
            text("""
                SELECT content FROM assist_turns
                 WHERE session_id = :sid AND node_key = :nk
                   AND role = 'assistant' AND kind = 'fix'
                 ORDER BY created_at ASC, id ASC LIMIT 40
            """),
            {"sid": session_id, "nk": nk},
        )).mappings().all()
        # §17.1182 — a fix whose METHOD could not have worked did not test its
        # cause: one routed through a guest agent the record said was dead, or
        # addressing a VM with `pct`, proves nothing about the diagnosis it
        # stated. Live (ADD65): three such fixes "eliminated" the cause that
        # was RIGHT, and the gate then captioned the correct fix as a repeat.
        _all = [r.get("content") or "" for r in _hrows]
        _testable = [c for c in _all if not _dead_cmds(c, _runner_ledger) and not _wrong_kind(c, _kinds_h)]
        if len(_testable) != len(_all):
            logger.info("assist_hypotheses_untestable node_key=%s skipped=%d of %d",
                        nk, len(_all) - len(_testable), len(_all))
        hypotheses = harvest(_testable)
        hypotheses["subject"] = ctx.title or ""   # §17.1182 — the step's own words carry no signal
        # §17.977 — and what the REST of the project has already disproved.
        # Derived on read like the per-step ledger, so every existing session
        # recovers its whole history the moment this ships: 124 causes across 19
        # nodes in the live session, against 3 in the project playbook.
        from app.modules.assist_hypotheses import (
            cross_step_eliminated, harvest_session)
        _srows = (await db.execute(
            text("""
                SELECT node_key, content FROM assist_turns
                 WHERE session_id = :sid AND node_key IS NOT NULL
                   AND role = 'assistant' AND kind = 'fix'
                 ORDER BY created_at ASC, id ASC LIMIT 400
            """),
            {"sid": session_id},
        )).mappings().all()
        hypotheses["cross_step"] = cross_step_eliminated(
            harvest_session([(r.get("node_key"), r.get("content") or "")
                             for r in _srows]), nk)
        if hypotheses["eliminated"] or hypotheses["cross_step"]:
            logger.info(
                "assist_hypotheses node_key=%s eliminated=%d cross_step=%d",
                nk, len(hypotheses["eliminated"]), len(hypotheses["cross_step"]))
    except Exception as e:
        logger.warning("assist_hypotheses_failed session_id=%s err=%r", session_id, e)
    from app.modules.assist_evidence import operator_text as _operator_text  # §17.1028
    # §17.1158 — what the local runner already ran this session: a fix that asks
    # for one of these again is regenerated with the answer, not re-requested.
    res = await assist_guide.generate_fix(
        ctx=ctx,
        error_text=error,
        hypotheses=hypotheses,  # §17.973
        research=research,
        environment=mem.environment,
        failure_streak=streak,
        failed_commands=failed_cmds,
        prescribed_commands=prescribed,
        recent_replies=recent_replies,  # §17.925
        node_key=nk,
        domain=node_row.get("domain"),
        verbosity=mem.verbosity,
        job_digest=mem.job_digest,
        operator_notes=mem.operator_notes,  # §17.745 — notes + reset supersession
        conversation=mem.conversation,  # §17.687 + §17.738 recap
        step_recap=mem.recap,  # §17.1027 — the OPEN item is the research fallback
        operator_conversation=_operator_text(mem.history),  # §17.1028
        runner_ledger=_runner_ledger,  # §17.1158
        session_id=session_id, db=db,  # §17.1437 — the step's kept sources
    )
    await _record_sourced_values(  # §17.1030
        session_id=session_id, node_key=nk,
        values=(res.get("guidance_meta") or {}).get("sourced_values"), db=db)
    # §17.851b — fix commands get the same code-enforced placeholder
    # resolution as walkthroughs (carry-through: every operator-facing
    # command surface, not just /guide).
    from app.config import settings as _settings
    if (res.get("fix") or "").strip() and _settings.assist_placeholder_resolver_enabled:
        resolved, _rmap = await assist_guide.resolve_placeholders(
            text=res["fix"], session_id=session_id, environment=mem.environment,
            step_title=ctx.title, db=db, node_key=nk,  # §17.892 · §17.2487 the resolved step
        )
        res["fix"] = resolved
    # §17.726 — record the corrective steps the engine gave the operator.
    # §17.1099 — but ONLY when the caller isn't going to persist the final copy
    # itself. `_fix_flow` (the turn-loop path) appends a trailer and captures the
    # augmented version; without this guard BOTH persisted, so every composer
    # fix appeared twice in the web UI (base copy + trailer copy).
    if capture_reply and (res.get("fix") or "").strip():
        await capture_assistant_reply(
            session_id=session_id, node_key=nk, kind="fix",
            content=res["fix"], db=db,
        )
    # Capture the blocker on the friction trail (best-effort).
    try:
        await record_friction(
            session_id=session_id, node_key=nk,
            note=f"hit error: {error.strip()[:200]}", db=db,
        )
    except Exception as exc:  # never fail the fix on a friction-log hiccup
        logger.warning("assist_fix_friction_record_failed: %s", exc)
    out = {"session_id": session_id, "node_key": nk, "title": ctx.title, **res}
    # §17.741 — surface the "📍 Where we are" panel above the fix too, so a long
    # troubleshooting marathon stays oriented for the operator, not just the model.
    if settings.assist_status_panel_enabled:
        panel = assist_guide.render_status_panel(mem.recap)
        if panel:
            out["status_panel"] = panel
    return out


async def classify_session_turn(
    *, session_id: str, message: str, node_key: str | None = None,
    history: list[dict] | None = None, db,
) -> dict:
    """§17.626 — classify an operator's plain-language message against the
    session's current step. Returns ``{intent, evidence, error_text, node_key,
    title}``. Fail-soft: an unresolvable step or classifier error yields
    ``intent='question'`` (the pre-§17.626 guide/refine behavior)."""
    from app.config import settings
    from app.modules import assist_guide

    fallback = {
        "intent": "question", "evidence": "", "error_text": "", "query": "",
        "note_text": "", "note_kind": "note",
        "node_key": node_key, "title": None, "is_decision": False,
        "is_collect": False,
    }
    if not (message or "").strip():
        return fallback
    # §17.626 — master toggle. Off ⇒ every substantive message is a guide/refine
    # turn (pre-§17.626 behavior). The pipeline's deterministic fast-path still
    # handles the obvious verbs (next/skip/pause/finalize) client-side.
    if not settings.assist_nl_turns_enabled:
        return fallback
    sess = (await db.execute(
        text("""
            SELECT id, job_id, status, current_node_key
              FROM assist_sessions WHERE id = :sid
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess or sess["status"] not in ("active", "paused"):
        return fallback
    nk = node_key or sess["current_node_key"]
    if not nk:
        # No current step to ground on — treat substantive text as a question
        # (the caller will fall through to guidance / usage).
        return fallback
    try:
        node_row, ctx = await _assemble_ctx_for_node(
            db=db, job_id=str(sess["job_id"]), node_key=nk,
        )
    except ValueError:
        return fallback
    # §17.689/§17.690 — on a COLLECT step (a decision, or a 'gather' step that
    # asks the operator to provide info), a made/confirmed answer routes to
    # `submit` (→ server-side deliberation). `is_decision` drives the classifier
    # bias; `is_collect` rides back so the pipeline can apply its neutral banner
    # + deterministic confirm backstop to gather steps too.
    kind = _collect_step_kind(node_row.get("node_type"), ctx.base_prompt)
    is_decision = kind == "decision"
    res = await assist_guide.classify_turn(
        message=message, title=ctx.title, task_prompt=ctx.base_prompt,
        tool=ctx.tool, conversation=_conversation_block_for(history),  # §17.687
        is_decision=is_decision,
    )
    res["node_key"] = nk
    res["title"] = ctx.title
    res["is_decision"] = is_decision
    res["is_collect"] = kind is not None
    # §17.771 (Phase 1) — SHADOW: run the unified decision on this real turn and
    # log how it compares to the classifier the pipeline actually uses. Fire-and-
    # forget with its own DB session; no-op unless the valve is on; never blocks
    # or alters the live turn.
    try:
        from app.modules import assist_decide
        assist_decide.fire_shadow_decision(
            session_id=session_id, message=message, node_key=nk,
            history=history, classifier_intent=res.get("intent") or "question",
        )
    except Exception:  # shadow must never surface into the live turn
        logger.debug("assist shadow fire skipped", exc_info=True)
    return res


# §17.626 — statuses from which a job can be stepped through in Assist Mode.
# Mirrors the guard in assist_agent.start_session / the umbrella handling in
# the router; awaiting_assist is a component parked for hands-on work (§17.624),
# and terminal jobs are re-openable for a hands-on redo (§17.623). §17.682 —
# assisted_paused is included so a PAUSED job stays discoverable by cross-chat
# continuity (start_assist_session resumes it in place); it is non-terminal, so
# it also flows into ASSIST_INPROGRESS_STATUSES below.
ASSIST_ELIGIBLE_STATUSES = (
    "planning", "executing", "running", "blocked", "failed",
    "assisted_executing", "assisted_running", "assisted_paused",
    "awaiting_assist", "completed", "cancelled",
)

# §17.681 — the subset that counts as GENUINELY IN-PROGRESS (not terminal).
# The AUTOMATIC cross-chat continuity surfaces (_reconnect_in_progress,
# _in_progress_banner) must draw from THIS set, not the full eligible list:
# a bare "continue" / topic-matching message must never silently re-open a
# job the user already finished OR that the reaper cancelled after abandonment
# (cleanup turns an abandoned assist session into job='cancelled', which — being
# in ASSIST_ELIGIBLE_STATUSES — otherwise lingered as a reconnect candidate
# forever: the reported "reopens something it never finished" bug). Terminal
# re-open for a deliberate hands-on redo stays available via the EXPLICIT
# `/assist <job_id>` path, which never consults this list.
ASSIST_INPROGRESS_STATUSES = tuple(
    s for s in ASSIST_ELIGIBLE_STATUSES if s not in ("completed", "cancelled")
)


async def list_assist_candidates(
    *, db, limit: int = 25, in_progress: bool = False, owner: str | None = None,
) -> list[dict]:
    """§17.626 — jobs a user could step through in Assist Mode, newest first.

    Returns ``[{job_id, title, status, node_count}]``. Excludes umbrella jobs
    with no DAG of their own (they run autonomously through component children)
    and 0-node jobs (nothing to assist). Used by the natural-language 'start'
    path to map a phrase like 'set up proxmox' to an existing job.

    §17.681 — ``in_progress=True`` restricts to non-terminal jobs
    (``ASSIST_INPROGRESS_STATUSES``). The automatic continuity/banner paths pass
    it so a topic match or "continue" can't resurface a completed/cancelled job;
    the explicit-redo default (``False``) keeps the full re-openable list."""
    statuses = ASSIST_INPROGRESS_STATUSES if in_progress else ASSIST_ELIGIBLE_STATUSES
    # §17.810 — scope to the caller's own jobs when an owner is supplied (a
    # non-admin principal); None (admin / single-user) means no restriction.
    owner_clause = " AND j.owner = :owner" if owner is not None else ""
    # §17.721 — thread the live session's last_activity_at through so the
    # pipeline's continuity reconnect can tell "the session the operator is
    # mid-conversation in" apart from a title-similar sibling. Only an
    # active/paused session counts as live activity.
    rows = (await db.execute(
        text(f"""
            SELECT j.id, j.title, j.status, j.job_type,
                   (SELECT COUNT(*) FROM dag_nodes n WHERE n.job_id = j.id) AS node_count,
                   s.last_activity_at
              FROM jobs j
              LEFT JOIN assist_sessions s
                ON s.job_id = j.id AND s.status IN ('active', 'paused')
             WHERE j.status = ANY(:statuses){owner_clause}
             ORDER BY j.created_at DESC
             LIMIT :lim
        """),  # noqa: S608 — literal owner clause
        {"statuses": list(statuses), "lim": limit,
         **({"owner": owner} if owner is not None else {})},
    )).mappings().all()
    out: list[dict] = []
    for r in rows:
        # Umbrella jobs assist via their components, not directly; skip 0-node.
        if (r.get("job_type") or "") == "umbrella":
            continue
        if not r.get("node_count"):
            continue
        la = r.get("last_activity_at")
        out.append({
            "job_id": str(r["id"]),
            "title": r["title"],
            "status": r["status"],
            "node_count": int(r["node_count"]),
            "last_activity_at": la.isoformat() if la is not None else None,
        })
    return out


# ── Environment capture (§17.487 — concrete commands, not placeholders) ────






async def _job_digest_for(
    *, db, job_id: str, exclude_node_keys: set[str] | None = None,
) -> str:
    """§17.650 — the project-wide completed-work digest, gated by settings.

    Returns "" when disabled (``assist_job_context_enabled`` /
    ``assist_job_context_max_chars=0``) or when the job has produced nothing
    yet, so callers can unconditionally thread the result. Fail-soft: a digest
    fetch must never break the guidance/research turn.
    """
    from app.config import settings

    if not settings.assist_job_context_enabled or settings.assist_job_context_max_chars <= 0:
        return ""
    try:
        return await assemble_job_digest(
            db=db,
            job_id=job_id,
            exclude_node_keys=exclude_node_keys,
            max_total_chars=settings.assist_job_context_max_chars,
        )
    except Exception as exc:
        logger.warning("assist_job_digest_failed job_id=%s: %s", job_id, exc)
        return ""


_RECAP_SECTION_RE = __import__("re").compile(
    r"^(GOAL|OPEN)\s*:?\s*$|^(GOAL|OPEN)\s*:", __import__("re").IGNORECASE)


def _recap_goal_terms(step_recap: str | None, limit: int = 220) -> str:
    """§17.1022 — the GOAL and OPEN lines of a step recap, as query terms.

    DONE lines are excluded on purpose: they describe work already finished and
    would steer retrieval at solved problems.
    """
    if not (step_recap or "").strip():
        return ""
    buckets: dict[str, list[str]] = {"OPEN": [], "GOAL": []}
    cur = None
    for ln in step_recap.splitlines():
        st = ln.strip()
        if not st:
            continue
        head = st.split(":", 1)[0].strip().upper()
        if head in ("GOAL", "OPEN", "DONE", "CONSTRAINTS", "NEXT"):
            cur = head if head in buckets else None
            st = st.split(":", 1)[1].strip() if ":" in st else ""
            if not st:
                continue
        if cur:
            item = st.lstrip("-• ").strip()
            # §17.2269 — "OPEN: none." is the recap saying there is nothing open,
            # not a term; it led the KB rerank query of every such step.
            if item.rstrip(".").strip().lower() not in ("none", "n/a", "nothing"):
                buckets[cur].append(item)
    # OPEN before GOAL: OPEN is what is BLOCKING right now ("operator cannot
    # find port forwarding"), GOAL is the whole step ("validate the entire
    # build") and would eat the budget describing work that is already done.
    terms = " ".join(" ".join(buckets["OPEN"] + buckets["GOAL"]).split())
    # §17.1023 — cut on a WORD boundary. A hard slice ended this at "port
    # forwardin", which loses the one phrase the whole query is aimed at —
    # the same mid-word truncation §17.1012 fixed in the blocker query.
    if len(terms) > limit:
        terms = terms[:limit].rsplit(" ", 1)[0]
    return terms.strip()


def _kb_hint_from(brief: dict, environment: dict,
                  operator_notes: list | None = None,
                  step_recap: str | None = None) -> str:
    """A short project-entity string to bias local-KB retrieval (§17.650).

    Pulls the brief goal/title and the environment substitution KEYS (not
    values — the keys name the entities, e.g. HOST_A/HOST_B, without leaking
    concrete secrets into the query). Capped so it augments, not dominates,
    the operator's actual question.

    §17.1019 — and the operator's NAMED HARDWARE, first. This hint anchors
    `_focus_web_query`, whose own note says it "anchors the query on the RIGHT
    stack — without it 'fix the VM' drifted to VirtualBox/VMware instead of
    Proxmox". A model number is the strongest anchor there is, and this builder
    could not see one: it reads the brief and `environment` (facts, profile,
    substitutions), while the operator's router model lives in NOTES.

    Live: asked twice how to set up port forwarding, the engine twice returned
    generic advice ("try 192.168.50.1, look for Advanced or NAT") and closed by
    asking the operator for "the router model number from the sticker" —
    naming SAX1V1K in its own text as one of the possibilities, because
    §17.1018 had put it in the GENERATION prompt while this, the RETRIEVAL
    side of the same turn, still had no idea.
    """
    bits: list[str] = []
    from app.modules.assist_render import hardware_identifiers
    models = hardware_identifiers(operator_notes)
    if models:
        bits.append(" ".join(models))
    # §17.1022 — what the operator is TRYING to do, from the step recap's
    # GOAL/OPEN lines. Placed after the models and before the project title so
    # a 300-char cap keeps the two most retrieval-relevant things.
    goal = _recap_goal_terms(step_recap)
    if goal:
        bits.append(goal)
    goal = (brief or {}).get("description") or (brief or {}).get("title") or ""
    if isinstance(goal, str) and goal.strip():
        bits.append(goal.strip())
    subs = (environment or {}).get("substitutions") or {}
    if isinstance(subs, dict) and subs:
        bits.append(" ".join(str(k) for k in subs.keys()))
    # §17.1023 — 300 was sized before the hint carried hardware + goal; the two
    # most retrieval-relevant things were being trimmed to make room for the
    # project title. Cut on a word boundary, and leave them space.
    hint = " ".join(" ".join(bits).split())
    if len(hint) > 420:
        hint = hint[:420].rsplit(" ", 1)[0]
    return hint.strip()


# §17.856 — the environment concern (accessors + exec-context monitor) moved to
# app/modules/assist_environment.py; re-exported so assist_agent.<NAME>, the wide
# internal use of _environment_from_metadata/_verbosity_from_metadata, and the
# tests keep resolving.
from app.modules.assist_environment import (
    _environment_from_metadata,
    _VERBOSITY_LEVELS,
    _verbosity_from_metadata,
    get_environment,
    set_environment,
    _SHELL_PROMPT_RE,
    _EXEC_CTX_SENTINEL,
    _detect_shell_context,
    _exec_context_profile,
    _CTX_USER_RE,
    _CTX_HOST_RE,
    _apply_shell_context,
    capture_execution_context,
)

# §17.856 — transcript helpers moved to app/modules/assist_turns.py;
# re-exported so assist_agent.<NAME> keeps resolving.
from app.modules.assist_turns import (
    _conversation_block_for,
    _with_step_recap,
    ingest_turn,
    capture_assistant_reply,
    history_from_turns,
    _history_or_transcript,
    list_turns,
    _render_node_transcript,
)

# §17.856 — handoff moved to app/modules/assist_handoff.py; re-exported.
from app.modules.assist_handoff import (
    _sse,
    handoff_step,
    spawn_handoff_background,
    _HANDOFF_BACKGROUND_TASKS,
)

# §17.856 — memory/facts moved to app/modules/assist_memory.py; re-exported
# (incl. _NOTE_KINDS, used by the staying record_note).
from app.modules.assist_memory import (
    _norm_note,
    _derived_recently,
    derive_turn_memory,
    _derive_turn_memory_bg,
    schedule_derive_turn_memory,
    drain_derive_tasks,
    _fact_count_of,
    _apply_fact_merges,
    consolidate_session_facts,
    _consolidate_facts_bg,
    schedule_consolidate_facts,
    drain_consolidate_tasks,
    capture_session_facts,
    learn_from_submit,
    reconcile_on_commit,
    schedule_reconcile_on_commit,
    sweep_superseded_facts,
    _sibling_facts,
    _durable_facts_for_session,
    check_submit_grounding,
    _DERIVE_TASKS,
    _TRIVIAL_TURN,
    _RECENT_DERIVES,
    _RECENT_DERIVE_TTL,
    _CONSOLIDATE_TASKS,
    _CONSOLIDATE_REGROW,
    _NOTE_KINDS,
)

# §17.856 — notes/replan/friction moved to app/modules/assist_notes.py; re-exported.
from app.modules.assist_notes import (
    record_friction,
    list_friction,
    record_note,
    add_step,
    assess_note_impact,
    _stage_replan_proposal,
    detect_reroute,
    _pending_replan_from_metadata,
    _discarded_replans_from_metadata,
    _replan_signature,
    get_pending_replan,
    apply_pending_replan,
    _coerce_notes,
    list_notes,
)


def _note_impact_facts_block(metadata: Any) -> str:
    """§17.752 — the observed-facts block for the note-impact / pivot analyzer,
    gated by ``assist_note_impact_facts_aware``. "" when off or no facts, so
    callers thread it unconditionally."""
    from app.config import settings
    if not settings.assist_note_impact_facts_aware:
        return ""
    from app.modules import assist_guide
    return assist_guide.render_facts_block(_environment_from_metadata(metadata))






async def _note_impact_project_block(job_id: str, db) -> str:
    """§17.753 — the distilled whole-project recap block for the note/pivot
    analyzer, so it judges impact against the arc (what's already built/decided),
    not just the pending list. "" when the project recap is disabled/empty."""
    from app.modules import assist_guide
    return assist_guide.render_project_recap_block(
        await get_project_recap(job_id=job_id, db=db))








# ── Unconditional per-turn derive (§17.715 — review + log EVERY message) ────


















# ── Ledger consolidation (§17.727 — merge redundant same-truth facts) ───────
















# ── Unified session memory (§17.710a — lossless raw capture) ──────────────












# ── Per-step progress recap (§17.738 — coherence over a long step) ──────────




async def get_step_recap(
    *, session_id: str, node_key: str | None, title: str = "", db,
) -> str:
    """§17.738 — return the running progress recap for a step, refreshing it from
    the full node-scoped transcript when it has grown by
    ``assist_step_recap_every`` turns since the last recap (else return the
    cached one). Gated on ``assist_step_recap_enabled``; fail-soft → "" so every
    caller can thread it unconditionally.

    This is what keeps fix/guide/research coherent over a long troubleshooting
    step: the 6-turn window (§17.687) loses the thread; this recap is distilled
    from the WHOLE step transcript (DB-backed, survives restarts) and cached."""
    from app.config import settings
    from app.modules import assist_guide

    # §17.741 — the operator-facing "📍 Where we are" panel is a presentation of
    # this recap, so enabling the panel forces the recap to be computed even when
    # the internal-only recap flag is off.
    if not ((settings.assist_step_recap_enabled or settings.assist_status_panel_enabled) and node_key):
        return ""
    try:
        step = (await db.execute(
            text("""
                SELECT progress_recap, progress_recap_turns
                  FROM assist_steps WHERE session_id = :sid AND node_key = :nk
            """),
            {"sid": session_id, "nk": node_key},
        )).mappings().first()
        if not step:
            return ""
        turns = (await db.execute(
            text("""
                SELECT role, content FROM assist_turns
                 WHERE session_id = :sid AND node_key = :nk AND kind <> 'skip'
                 ORDER BY created_at, id
            """),
            {"sid": session_id, "nk": node_key},
        )).mappings().all()
        n = len(turns)
        cached = (step.get("progress_recap") or "").strip()
        watermark = int(step.get("progress_recap_turns") or 0)
        # Not enough history yet, or not grown enough since the last recap → use
        # the cache (which may be "").
        if n < int(settings.assist_step_recap_min_turns):
            return cached
        if cached and n < watermark + int(settings.assist_step_recap_every):
            return cached
        transcript = _render_node_transcript([dict(t) for t in turns])
        # §17.752 — ground the recap in the durable ledgers too, not just this
        # node's transcript: a constraint the operator stated on an earlier step,
        # or a distilled system fact (§17.709), belongs in CONSTRAINTS/CONTEXT even
        # if it wasn't re-said here. DONE/OPEN/NEXT stay transcript-derived.
        facts_block = notes_block = ""
        if settings.assist_recap_ledger_aware:
            srow = (await db.execute(
                text("SELECT notes, metadata FROM assist_sessions WHERE id = :sid"),
                {"sid": session_id},
            )).mappings().first()
            if srow:
                facts_block = assist_guide.render_facts_block(
                    _environment_from_metadata(srow.get("metadata")))
                notes_block = assist_guide.render_operator_notes_block(
                    _coerce_notes(srow.get("notes")))
        recap = await assist_guide.summarize_step_progress(
            title=title or node_key, transcript=transcript,
            facts_block=facts_block, notes_block=notes_block,
        )
        if not recap:
            return cached
        # §17.812 — persist the cache on its OWN session: this helper runs
        # mid-request inside arbitrary callers (guide/fix/track/note-impact),
        # and committing the CALLER's transaction here silently flushed
        # whatever half-done work the caller had pending — a commit point the
        # caller never chose. The cache write is independent, so isolate it.
        async with async_session() as cache_db:
            await cache_db.execute(
                text("""
                    UPDATE assist_steps
                       SET progress_recap = :r, progress_recap_turns = :n, updated_at = NOW()
                     WHERE session_id = :sid AND node_key = :nk
                """),
                {"r": recap, "n": n, "sid": session_id, "nk": node_key},
            )
            await cache_db.commit()
        logger.info(
            "assist_step_recap_refreshed session_id=%s node_key=%s turns=%d",
            session_id, node_key, n,
        )
        return recap
    except Exception as e:
        logger.debug("get_step_recap_failed session_id=%s err=%r", session_id, e)
        return ""


async def get_project_recap(*, job_id: str, db) -> str:
    """§17.753 — the cross-step "living project recap" (§17.679): a distilled,
    cached, EVOLVING whole-project state board (goal · done phases · in-progress ·
    remaining · decisions · constraints · system facts), refreshed only when the
    count of DONE nodes grows past the watermark since the last recap — so it costs
    ~one LLM call per completed step and is cached across the many turns within a
    step. Gated on ``assist_project_recap_enabled``; fail-soft → "" so every caller
    (the §17.751 funnel, the note/pivot analyzer) can thread it unconditionally.

    Unlike ``assemble_job_digest`` (§17.650, which dumps raw done-node outputs), this
    is a distilled arc: what earlier steps DECIDED, what remains, and the
    project-wide constraints/system facts — the piece step-N guidance/pivot was
    blind to."""
    from app.config import settings
    from app.modules import assist_guide

    if not settings.assist_project_recap_enabled:
        return ""
    try:
        job = (await db.execute(
            text("SELECT project_recap, project_recap_nodes "
                 "FROM jobs WHERE id = :jid"),
            {"jid": job_id},
        )).mappings().first()
        if not job:
            return ""
        nodes = (await db.execute(
            text("""
                SELECT node_key, title, status, output_text, execution_order
                  FROM dag_nodes WHERE job_id = :jid
                 ORDER BY execution_order NULLS LAST, node_key
            """),
            {"jid": job_id},
        )).mappings().all()
        if not nodes:
            return ""
        done_n = sum(1 for n in nodes if n["status"] == "done")
        cached = (job.get("project_recap") or "").strip()
        watermark = int(job.get("project_recap_nodes") or 0)
        # Nothing meaningfully done yet, or no new completions since the last recap
        # → reuse the cache (which may be "").
        if done_n < int(settings.assist_project_recap_min_nodes):
            return cached
        if cached and done_n < watermark + int(settings.assist_project_recap_every):
            return cached
        # Distill the arc from step statuses + a short preview of each DONE output.
        lines: list[str] = []
        for n in nodes:
            head = f"- {n['node_key']} ({n['status']}): {n['title'] or n['node_key']}"
            if n["status"] == "done" and (n["output_text"] or "").strip():
                head += f" — produced: {n['output_text'].strip()[:300]}"
            lines.append(head)
        nodes_block = "\n".join(lines)
        # Cross-step ledgers live on the job's assist session (if any).
        facts_block = notes_block = ""
        srow = (await db.execute(
            text("SELECT notes, metadata FROM assist_sessions WHERE job_id = :jid"),
            {"jid": job_id},
        )).mappings().first()
        if srow:
            facts_block = assist_guide.render_facts_block(
                _environment_from_metadata(srow.get("metadata")))
            notes_block = assist_guide.render_operator_notes_block(
                _coerce_notes(srow.get("notes")))
        brief = await _post_confirm_brief(db=db, job_id=job_id)  # §17.2488
        goal = (brief.get("description") or brief.get("title") or "") if isinstance(brief, dict) else ""
        recap = await assist_guide.summarize_project_progress(
            goal=goal, nodes_block=nodes_block,
            facts_block=facts_block, notes_block=notes_block,
        )
        if not recap:
            return cached
        # §17.812 — own-session cache write, same rationale as get_step_recap:
        # never commit the caller's transaction mid-request.
        async with async_session() as cache_db:
            await cache_db.execute(
                text("UPDATE jobs SET project_recap = :r, project_recap_nodes = :n "
                     "WHERE id = :jid"),
                {"r": recap, "n": done_n, "jid": job_id},
            )
            await cache_db.commit()
        logger.info("assist_project_recap_refreshed job_id=%s done_nodes=%d", job_id, done_n)
        return recap
    except Exception as e:
        logger.debug("get_project_recap_failed job_id=%s err=%r", job_id, e)
        return ""


async def build_reconnect_orientation(*, session_id: str, db) -> dict | None:
    """§17.761 — a compact WHERE-YOU-ARE orientation for the reconnect/start path:
    when the operator picks a job back up (a fresh chat, `/assist <job>`), the
    engine dropped them straight into a step with no sense of the whole project.
    This returns a deterministic snapshot — job title, progress, recently-done
    steps, the current step, and what's next — plus the CACHED §17.753 project
    recap (read-only; NO model call on the start path). Valve-gated; fail-soft to
    ``None`` (caller just omits the orientation)."""
    from app.config import settings
    if not settings.assist_reconnect_orientation_enabled:
        return None
    try:
        async with savepoint(db):  # §17.2494 — a failed read leaves the caller's session usable
            sess = (await db.execute(
                text("SELECT job_id, current_node_key FROM assist_sessions WHERE id = :sid"),
                {"sid": session_id},
            )).mappings().first()
            if not sess:
                return None
            job_id = str(sess["job_id"])
            job = (await db.execute(
                text("SELECT title, project_recap FROM jobs WHERE id = :jid"),
                {"jid": job_id},
            )).mappings().first()
            nodes = (await db.execute(
                text("SELECT node_key, title, status FROM dag_nodes WHERE job_id = :jid "
                     "ORDER BY execution_order NULLS LAST, node_key"),
                {"jid": job_id},
            )).mappings().all()
            if not nodes:
                return None
            cur_key = sess["current_node_key"]
            done = [n for n in nodes if n["status"] in ("done", "skipped")]
            pending = [n for n in nodes if n["status"] == "pending"]
            cur = next((n for n in nodes if n["node_key"] == cur_key), None)
            upcoming = [n["title"] for n in pending if n["node_key"] != cur_key][:3]
            return {
                "job_title": (job or {}).get("title") or "this build",
                "done_n": len(done),
                "total_n": len(nodes),
                "current_title": (cur or {}).get("title"),
                "current_key": cur_key,
                "done_recent": [n["title"] for n in done][-3:],
                "upcoming": upcoming,
                "project_recap": ((job or {}).get("project_recap") or "").strip() or None,
            }
    except Exception as e:
        logger.debug("build_reconnect_orientation_failed session_id=%s err=%r", session_id, e)
        return None


# ── Submit / commit human evidence ───────────────────────────────────────


async def verify_submit_outcome(
    *, session_id: str, node_key: str, evidence: str, db,
) -> Optional[dict]:
    """Judge whether the pasted evidence shows the step succeeded.

    Called by the submit endpoint BEFORE ``submit_step`` so the slow LLM call
    never holds the submit transaction's row lock, and so ``submit_step`` stays
    pure. Reads node + env in a single non-locking query. Returns None when the
    step isn't claimable ('presented') — the endpoint then just calls
    ``submit_step``, which surfaces the real must-claim / no-op path — or a
    verdict dict otherwise. Fail-soft (the underlying verifier never raises).
    """
    row = (await db.execute(
        text("""
            SELECT s.status, ss.metadata, ss.current_node_key,
                   d.title, d.prompt_template, d.tool, d.node_type
              FROM assist_steps s
              JOIN assist_sessions ss ON ss.id = s.session_id
              JOIN dag_nodes d ON d.job_id = s.job_id AND d.node_key = s.node_key
             WHERE s.session_id = :sid AND s.node_key = :nk
        """),
        {"sid": session_id, "nk": node_key},
    )).mappings().first()
    # §17.1148 — a 'pending' step the session POINTS at is claimable too:
    # submit_step auto-claims it (§17.1052), so the verifier must judge it.
    # Live (ADD76, 18:46 UTC): the pointer sat on an unpresented step, this
    # guard returned None, and the paste committed with NO verification.
    if not row or not (row["status"] == "presented"
                       or (row["status"] == "pending" and row.get("current_node_key") == node_key)):
        return None
    return await _judge_step_evidence(session_id=session_id, node_key=node_key, evidence=evidence,
                                      row=row, db=db, keep_ledger=True)


async def _read_goal_ledger(*, session_id: str, node_key: str, db) -> Optional[dict]:
    """§17.2193 — the step's goal ledger (fail-soft: None when unreadable)."""
    try:
        async with db.begin_nested():
            v = (await db.execute(text(
                "SELECT goal_ledger FROM assist_steps WHERE session_id = :sid AND node_key = :nk"),
                {"sid": session_id, "nk": node_key})).scalar()
        return v if isinstance(v, dict) and v else None
    except Exception as exc:
        logger.warning("assist_goal_ledger_read_failed sid=%s nk=%s err=%r", session_id, node_key, exc)
        return None


async def _write_goal_ledger(*, session_id: str, node_key: str, ledger: dict) -> None:
    """§17.2193 — its OWN short transaction: the submit endpoint commits only on the commit path, and a
    ledger kept only when the step commits would keep nothing. ``lock_timeout`` so a row the caller holds
    can never wait this out into a deadlock (it is logged and this paste's proofs are not kept)."""
    from app.database import async_session
    try:
        async with async_session() as s2:
            async with s2.begin():
                await s2.execute(text("SET LOCAL lock_timeout = '2s'"))
                await s2.execute(text(
                    "UPDATE assist_steps SET goal_ledger = CAST(:l AS jsonb) "
                    "WHERE session_id = :sid AND node_key = :nk"),
                    {"l": json.dumps(ledger), "sid": session_id, "nk": node_key})
    except Exception as exc:
        logger.warning("assist_goal_ledger_write_failed sid=%s nk=%s err=%r", session_id, node_key, exc)


async def _apply_goal_ledger(verdict: dict, *, ledger: Optional[dict], evidence: str, title: str,
                             task_prompt: str, session_id: str, node_key: str, keep: bool) -> dict:
    """§17.2193 — fold the verdict's per-goal statuses into the ledger; when every goal is now proven,
    an incomplete/unclear verdict becomes succeeded. The reason carries what is proven and what is left."""
    from app.modules import assist_goal_ledger as _gl
    new, stats = _gl.merge(ledger, verdict.get("goals") or [], evidence=evidence,
                           title=title, task_prompt=task_prompt)
    if not new:
        return verdict
    if stats["unquoted"]:
        logger.info("assist_goal_proof_unquoted sid=%s nk=%s goals=%r", session_id, node_key, stats["unquoted"][:3])
    logger.info("assist_goal_ledger sid=%s nk=%s proven_now=%d failed_now=%d proven=%d of=%d",
                session_id, node_key, len(stats["proven_now"]), len(stats["failed_now"]),
                len(new["proven"]), len(new["goals"]))
    if keep and new != ledger:
        await _write_goal_ledger(session_id=session_id, node_key=node_key, ledger=new)
    out = dict(verdict)
    out["goal_ledger"] = new
    # §17.2200 — what THIS paste added, so the turn loop can answer an incomplete verdict that made progress
    # from the ledger instead of running a full fix pass.
    out["goals_proven_now"] = _gl.newly_proven(ledger, stats["proven_now"])
    if stats["all_proven"] and out.get("outcome") in ("incomplete", "unclear"):
        out["outcome"] = "succeeded"
        out["grounded_by"] = "goal_ledger"
        out["confidence"] = "high"  # §17.2197 — every goal carries a quote checked against the pastes
        out["reason"] = ("Every goal of this step is now proven across your pastes: "
                         + "; ".join(new["goals"]) + ".")
    elif out.get("outcome") != "succeeded":
        line = _gl.progress_line(new)
        if line:
            out["reason"] = (str(out.get("reason") or "").rstrip() + " " + line).strip()
    return out


async def _judge_step_evidence(*, session_id: str, node_key: str, evidence: str, row, db,
                               keep_ledger: bool = False) -> dict:
    """§17.2241 — the verdict of ``_judge_step_inner``, recorded (``_record_verdict``)."""
    verdict = await _judge_step_inner(session_id=session_id, node_key=node_key, evidence=evidence, row=row, db=db,
                                      keep_ledger=keep_ledger)
    _record_verdict(session_id=session_id, node_key=node_key, verdict=verdict, source="judge_step_evidence")
    return verdict


def _record_verdict(*, session_id: str, node_key: str, verdict: dict | None, source: str) -> None:
    """§17.2241 — every step verdict is kept: on the active turn's record (``assist_turn_runs.timings`` ->
    ``annotations.verdicts``) and as one ``assist_step_verdict`` log line (a verdict outside a turn has only the
    line). Fail-soft."""
    try:
        from app.utils import turn_timing
        rec = turn_timing.note_verdict(node_key=node_key, verdict=verdict, source=source) or {}
        logger.info("assist_step_verdict session_id=%s node_key=%s outcome=%s confidence=%s grounded_by=%s source=%s",
                    session_id, node_key, rec.get("outcome"), rec.get("confidence"), rec.get("grounded_by"), source)
    except Exception:
        logger.debug("assist_step_verdict_unrecorded", exc_info=True)


async def _judge_step_inner(*, session_id: str, node_key: str, evidence: str, row, db,
                            keep_ledger: bool = False) -> dict:
    """§17.2141 — THE verdict a paste gets against one step, shared by the
    submit endpoint (`verify_submit_outcome`) and the out-of-cursor evidence
    match (`match_and_commit_evidence`). ``row`` carries the step's dag_node
    (title, prompt_template, tool, node_type) and the session metadata.

    The evidence match had its own weaker copy: no §17.1159 partial-run
    refusal, no environment, no node_key-scoped file ledger — so a paste that
    the submit path would have refused as a partial run could commit a
    DIFFERENT step through the side door."""
    from app.modules import assist_guide
    # §17.1100 — judge against the walkthrough's own "Done when" bar (the finish
    # line the operator was actually told), so a paste that meets it auto-commits.
    done_criteria = ""
    cached = None
    try:
        cached = await assist_guide.read_cached_guidance(
            session_id=session_id, node_key=node_key, db=db)
        if cached:
            done_criteria = assist_guide.extract_done_criterion(cached.get("guidance") or "")
    except Exception:
        done_criteria = ""
    # §17.1159 — the paste is parsed ONCE here: the issued block (the cached
    # walkthrough's fences, newest reply first) tells which commands ran; a
    # partial run is an 'incomplete' verdict BEFORE the model sees anything;
    # a full run hands the model the command → output pairs.
    paste_pairs, run_report = "", ""
    try:
        from app.modules import assist_paste as _ap
        _texts = []
        if cached and cached.get("guidance"):
            _texts.append(cached["guidance"])
        _recent = (await db.execute(text("""
            SELECT content FROM assist_turns WHERE session_id = :sid AND role = 'assistant'
               AND kind IN ('guide', 'fix') ORDER BY created_at DESC LIMIT 3
        """), {"sid": session_id})).scalars().all()
        _texts.extend(_recent or [])
        _pv = _ap.paste_verdict(evidence, _texts)
        if _pv and _pv["outcome"] == "incomplete":
            logger.info("paste_partial_run session_id=%s node_key=%s skipped=%d of=%d",
                        session_id, node_key, len(_pv["match"]["skipped"]), len(_pv["match"]["issued"]))
            return {"outcome": "incomplete", "reason": _pv["reason"], "summary": _pv["summary"],
                    "confidence": "high", "grounded_by": "paste_parser", "skipped_commands": _pv["match"]["skipped"]}
        # §17.1167 — no verdict (no block matched) still gets the best parse the
        # context allows; the plain parse reads a block paste's later commands
        # as the first command's output.
        _p = _pv["paste"] if _pv else _ap.parse_with_context(evidence, _texts)
        if _p.entries:
            paste_pairs = _ap.render_pairs(_p)
        if _pv:
            run_report = _pv["summary"]
    except Exception as exc:
        logger.warning("paste_parse_failed session_id=%s err=%r", session_id, exc)
    _is_decision = is_decision_node(row.get("node_type"))
    _title, _task = row["title"] or node_key, row["prompt_template"] or ""
    # §17.2193 — a multi-goal step keeps what each paste proved (not for a decision: its deliverable
    # is one choice). §17.2194 — a check step is judged on the checks shown.
    from app.modules import assist_goal_ledger as _gl
    from app.modules.assist_check_step import is_check_step
    _ledger = None if _is_decision else _gl.current(
        await _read_goal_ledger(session_id=session_id, node_key=node_key, db=db), title=_title, task_prompt=_task)
    verdict = await assist_guide.verify_step_success(
        title=_title,
        task_prompt=_task,
        tool=row["tool"] or "LLM",
        evidence=evidence,
        paste_pairs=paste_pairs,
        run_report=run_report,
        environment=_environment_from_metadata(row["metadata"]),
        done_criteria=done_criteria,
        node_key=node_key,  # §17.2048 — the file ledger scoped to this step
        # §17.688 — a decision node is judged on the CHOICE, not the downstream
        # concrete artifact (its task text names a table/config later steps apply).
        is_decision=_is_decision,
        goals_block="" if _is_decision else _gl.prompt_block(_ledger),
        check_step=(not _is_decision) and is_check_step(_title),
    )
    if _is_decision:
        return verdict
    try:
        return await _apply_goal_ledger(verdict, ledger=_ledger, evidence=evidence, title=_title, task_prompt=_task,
                                        session_id=session_id, node_key=node_key, keep=keep_ledger)
    except Exception as exc:  # the ledger is an aid; the plain verdict stands without it
        logger.warning("assist_goal_ledger_failed sid=%s nk=%s err=%r", session_id, node_key, exc)
        return verdict


async def _present_and_commit_step(*, session_id: str, node_key: str, evidence: str, db) -> bool:
    """§17.1101 — commit a specific pending step out of cursor order: present it
    (pending→presented) then submit_step it. Guarded so it only ever acts on a
    row that is still 'pending' (the atomic UPDATE's rowcount). The session's
    cursor step is left untouched. Divergence re-plan is skipped — a matched
    completion is a straightforward done, not a plan divergence.

    §17.2141 — present and commit are ONE transaction: the claim used to commit
    on its own first, so a submit that then failed left a second 'presented'
    step behind the operator's cursor (the one-presented-step invariant,
    §17.1112)."""
    from app.modules.assist_step_fsm import check as _fsm_check
    _fsm_check("evidence_match_claim", src="pending", dst="presented", node_status="pending",
               node_key=node_key, trigger="claim")
    # §17.2485 — the dependency gate lives in the CLAIM, so every out-of-order
    # commit inherits it: the step's node must still be pending and every node
    # it depends on done/skipped. reconcile_plan_against_facts used to commit a
    # step whose upstream work had not happened (the side door §17.2141 closed
    # for the evidence match only).
    upd = await db.execute(
        text("""
            UPDATE assist_steps s SET status='presented', presented_at=NOW(), updated_at=NOW()
             WHERE s.session_id = :sid AND s.node_key = :nk AND s.status = 'pending'
               AND EXISTS (
                   SELECT 1 FROM dag_nodes d
                    WHERE d.job_id = s.job_id AND d.node_key = s.node_key AND d.status = 'pending'
                      AND NOT EXISTS (
                          SELECT 1 FROM unnest(d.depends_on) dep_key
                           WHERE NOT EXISTS (
                               SELECT 1 FROM dag_nodes ud
                                WHERE ud.job_id = d.job_id AND ud.node_key = dep_key
                                  AND ud.status IN ('done', 'skipped')))
               )
        """),
        {"sid": session_id, "nk": node_key},
    )
    if upd.rowcount != 1:
        return False   # nothing was written (already claimed, or its dependencies are not done)
    try:
        res = await submit_step(
            session_id=session_id, node_key=node_key, evidence=evidence,
            action="submit", verdict_failed=False, skip_divergence_replan=True,
            advance_cursor=False,   # §17.1103 — never move the operator's cursor for a matched commit
            evidence_meta={"by": "evidence_match"},
            db=db,
        )
    except Exception:
        await db.rollback()   # the claim above is undone with it
        raise
    # submit_step reports success as status='committed' (there is no "committed" key).
    return (res or {}).get("status") in ("committed", "done")


def _confident_success(verdict: dict | None) -> bool:
    """§17.2141 — a verdict the evidence match may commit on its own: the shared
    verdict said 'succeeded', did not lower its own confidence, and is not a
    §17.771 goal-met-via-alternative (that one needs the constraint-adaptation
    flow the submit path runs, not a silent commit)."""
    v = verdict or {}
    return (v.get("outcome") == "succeeded"
            and str(v.get("confidence") or "low").lower() == "high"  # §17.2197 — unstated is not confident
            and not v.get("goal_met_via_alternative"))


async def match_and_commit_evidence(
    *, session_id: str, evidence: str, exclude_node_key: str | None, db,
    max_candidates: int | None = None,
) -> Optional[dict]:
    """§17.1101 — find the pending step this evidence actually completes and
    commit it. Precision by construction: a deterministic pre-filter shortlists
    candidates by shared concrete tokens, each is judged by the SAME verdict a
    submit gets (`_judge_step_evidence`), and only a confident, UNIQUE
    'succeeded' is committed. Returns ``{"committed": [{node_key, title}],
    "considered": n}`` or None.

    §17.2141 — this was a side door around the submit path's checks: it
    offered steps whose dependencies were not done (a commit the claim path
    could never have made), judged with no partial-run refusal, no environment
    and no step-scoped ledger, ignored confidence, and committed EVERY
    candidate that came back 'succeeded' although the module promises only a
    unique one (two matches is ambiguous — the operator is asked, not guessed
    for).
    """
    from app.config import settings
    from app.modules import assist_guide
    from app.modules.assist_evidence_match import shortlist_candidates
    if not (evidence or "").strip():
        return None
    sess = (await db.execute(
        text("SELECT job_id FROM assist_sessions WHERE id=:sid"), {"sid": session_id},
    )).mappings().first()
    if not sess:
        return None
    # Dependency-gated exactly as the claim is (get_next_step): a step whose
    # upstream is not done/skipped cannot be presented, so it cannot be
    # committed from here either.
    rows = (await db.execute(
        text("""
            SELECT s.node_key, d.title, d.prompt_template, d.node_type, d.tool,
                   ss.metadata, ss.current_node_key
              FROM assist_steps s
              JOIN assist_sessions ss ON ss.id = s.session_id
              JOIN dag_nodes d ON d.job_id = s.job_id AND d.node_key = s.node_key
             WHERE s.session_id = :sid AND s.status = 'pending' AND s.node_key != :ex
               AND d.status = 'pending'
               AND NOT EXISTS (
                   SELECT 1 FROM unnest(d.depends_on) dep_key
                    WHERE NOT EXISTS (
                        SELECT 1 FROM dag_nodes ud
                         WHERE ud.job_id = s.job_id
                           AND ud.node_key = dep_key
                           AND ud.status IN ('done', 'skipped')
                    )
               )
        """),
        {"sid": session_id, "ex": exclude_node_key or ""},
    )).mappings().all()
    if not rows:
        return None
    cands = []
    for r in rows:
        cached = await assist_guide.read_cached_guidance(
            session_id=session_id, node_key=r["node_key"], db=db)
        dc = assist_guide.extract_done_criterion((cached or {}).get("guidance") or "")
        cands.append({
            "node_key": r["node_key"], "title": r["title"] or r["node_key"], "row": dict(r),
            "match_text": f"{r['title'] or ''}\n{r['prompt_template'] or ''}\n{dc}",
        })
    cap = max_candidates or settings.assist_evidence_step_match_max_candidates
    short = shortlist_candidates(evidence, cands, top_k=cap, min_score=3)
    if not short:
        return None
    succeeded: list[dict] = []
    confident: list[dict] = []
    for c in short:
        verdict = await _judge_step_evidence(
            session_id=session_id, node_key=c["node_key"], evidence=evidence, row=c["row"], db=db)
        if (verdict or {}).get("outcome") == "succeeded":
            succeeded.append(c)
            if _confident_success(verdict):
                confident.append(c)
    if len(succeeded) != 1 or len(confident) != 1:
        if succeeded:
            logger.info("assist_evidence_match_not_committed sid=%s succeeded=%s confident=%s (cursor=%s) — "
                        "only a confident unique success commits",
                        session_id, [c["node_key"] for c in succeeded],
                        [c["node_key"] for c in confident], exclude_node_key)
        return None
    c = confident[0]
    if not await _present_and_commit_step(
            session_id=session_id, node_key=c["node_key"], evidence=evidence, db=db):
        return None
    logger.info("assist_evidence_matched_commit sid=%s node_key=%s (cursor=%s)",
                session_id, c["node_key"], exclude_node_key)
    return {"committed": [{"node_key": c["node_key"], "title": c["title"]}], "considered": len(short)}


# §17.690 — a GATHER step's task asks the operator to PROVIDE several specific
# pieces of information ("Operator provides: exact model, disk inventory,
# GPU(s), NIC models"). The planner phrases these as "Operator provides /
# supplies / must provide …". Detection is intentionally a touch loose: a false
# match just resolves in one turn like a normal submit (no harm), whereas a miss
# re-opens the reported bug (a partial answer commits with the rest missing).
_GATHER_TASK_RE = re.compile(
    r"operator\s+(?:provides?|supplies|must\s+provide|will\s+provide|"
    r"needs?\s+to\s+provide|to\s+provide)",
    re.I,
)


def is_decision_node(node_type: str | None) -> bool:
    """§17.771 (deferred, now done) — the SINGLE source of truth for "is this a
    decision node". This was a bare ``(node_type or "").lower() == "decision"``
    repeated at ~5 sites; a typo/case-slip at any one silently downgraded a
    decision to the committal noncode guide path (which "states the recommended
    choice, do not leave it hanging" — the opposite posture). Route every
    assist-side check through here so the literal lives in ONE place."""
    return (node_type or "").strip().lower() == "decision"


def _collect_step_kind(node_type: str | None, task_prompt: str) -> Optional[str]:
    """§17.689/§17.690 — classify a step as a COLLECT step whose deliverable the
    operator supplies across one or more turns. Returns ``'decision'`` (a choice
    / concrete artifact), ``'gather'`` (specific requested information), or
    ``None`` (not a collect step — commit normally)."""
    if is_decision_node(node_type):
        return "decision"
    if _GATHER_TASK_RE.search(task_prompt or ""):
        return "gather"
    return None


async def build_inputs_checklist(*, session_id: str, db) -> dict:
    """§17.707 — the operator-input checklist for the session's plan.

    A read-only, LIVE view of what the engine needs FROM the operator across the
    whole component: the decisions they must make (``decision`` nodes) and the
    information they must supply (``gather`` steps, per ``_collect_step_kind``),
    each marked done/open from the node's live status, plus the concrete values
    learned so far (``environment.substitutions``). Because it reflects live
    state, it "fills in" as the operator works — no separate accumulator to drift
    out of sync. Returns ``{session_id, items[], provided{}, open_count, total}``.
    """
    sess = (await db.execute(
        text("SELECT job_id, metadata FROM assist_sessions WHERE id = :sid"),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        raise ValueError(f"assist session not found: {session_id}")
    rows = (await db.execute(
        text("""
            SELECT node_key, node_type, title, prompt_template, status
              FROM dag_nodes WHERE job_id = :jid ORDER BY node_key
        """),
        {"jid": str(sess["job_id"])},
    )).mappings().all()
    items: list[dict] = []
    for r in rows:
        kind = _collect_step_kind(r["node_type"], r["prompt_template"] or "")
        if not kind:
            continue
        items.append({
            "node_key": r["node_key"],
            "kind": kind,  # 'decision' | 'gather'
            "title": r["title"] or r["node_key"],
            "done": (r["status"] or "").lower() == "done",
        })
    env = _environment_from_metadata(sess.get("metadata"))
    return {
        "session_id": session_id,
        "items": items,
        "provided": env.get("substitutions") or {},
        # §17.709 — durable facts learned about the operator's system so far.
        "facts": env.get("facts") or [],
        "open_count": sum(1 for i in items if not i["done"]),
        "total": len(items),
    }


async def run_step_decision(
    *, session_id: str, node_key: str, message: str,
    history: list[dict] | None = None, db,
) -> Optional[dict]:
    """§17.689/§17.690 — one turn of a COLLECT step's deliberation (a decision
    node, or a 'gather' step that asks the operator to provide specific info).

    Called by the submit endpoint BEFORE committing. Returns:
      - ``None`` when deliberation does not apply — the step isn't claimable
        ('presented'), the node isn't a ``decision``, or the deliberation model
        failed/gave an unusable answer — so the caller falls back to the plain
        single-turn commit (a decision is still judged correctly by §17.688).
      - ``{status: 'needs_input', message}`` — do NOT commit; show the message
        and keep the step open for the operator's next turn.
      - ``{status: 'resolved', decision_record, message}`` — commit the
        ``decision_record`` (the complete concrete artifact) as the step output.

    Fail-soft throughout: a deliberation hiccup must never trap the operator.
    """
    from app.config import settings
    if not settings.assist_decision_deliberation_enabled:
        return None
    row = (await db.execute(
        text("""
            SELECT s.status, s.job_id, ss.metadata, ss.notes,
                   d.title, d.prompt_template, d.node_type
              FROM assist_steps s
              JOIN assist_sessions ss ON ss.id = s.session_id
              JOIN dag_nodes d ON d.job_id = s.job_id AND d.node_key = s.node_key
             WHERE s.session_id = :sid AND s.node_key = :nk
        """),
        {"sid": session_id, "nk": node_key},
    )).mappings().first()
    if not row or row.get("status") != "presented":
        return None
    task_prompt = row.get("prompt_template") or ""
    kind = _collect_step_kind(row.get("node_type"), task_prompt)
    if kind is None:
        return None
    # §17.751 — parity with the primary generators (guide/fix/research) via the
    # single memory funnel: rebuild the dialogue from the durable transcript when
    # the client sent none (curl / cross-chat reconnect) and fold in the step
    # recap, so a long multi-turn decision keeps the thread instead of
    # deliberating history-blind, and grounds on env/facts/notes/digest.
    mem = await assemble_generation_memory(
        session_id=session_id, nk=node_key, sess=row, db=db,
        exclude_tail=message, history=history,
        digest_excludes={node_key}, title=row["title"] or node_key,
    )
    from app.modules import assist_guide
    # §17.771 (Phase 3) — evidence-backed commit for a DECISION: research the
    # operator's ACTUAL system so the recommendation is current + system-specific
    # instead of drawn from stale model memory (the audit's "commit path has zero
    # fresh research" gap). Gather steps just collect operator input — no research.
    # Fail-soft, bounded by assist_guide_max_research_queries (0 → skip).
    research_block = ""
    if kind == "decision" and settings.assist_guide_max_research_queries > 0:
        try:
            sources = await assist_guide._research_prepass(
                task_text=task_prompt, tool="LLM",
                role=settings.assist_guide_model_role,
                max_queries=settings.assist_guide_max_research_queries,
                node_key=node_key, domain=None,
                # §17.975 — the playbook belongs in the QUERY, not only the prompt.
                environment_block=assist_guide.render_research_grounding(
                    mem.environment, mem.operator_notes),  # §17.1018
            )
            research_block = assist_guide._render_research_block(sources)
        except Exception as exc:  # research must never trap the commit
            logger.warning("assist_decision_research_failed node=%s err=%r", node_key, exc)
    res = await assist_guide.deliberate_decision(
        title=row["title"] or node_key,
        task_prompt=task_prompt,
        environment=mem.environment,
        job_digest=mem.job_digest,
        operator_notes=mem.operator_notes,
        conversation=mem.conversation,
        latest_message=message,
        kind=kind,
        research_block=research_block,
    )
    status = res.get("status")
    if status == "needs_input" and (res.get("message") or "").strip():
        # §17.726 — the deliberation reply is what the engine told the operator.
        await capture_assistant_reply(
            session_id=session_id, node_key=node_key, kind="deliberation",
            content=res["message"].strip(), db=db,
        )
        return {"status": "needs_input", "message": res["message"].strip(),
                "collect_kind": kind}
    if status == "resolved" and (res.get("decision_record") or "").strip():
        await capture_assistant_reply(
            session_id=session_id, node_key=node_key, kind="deliberation",
            content=(res.get("message") or res["decision_record"]).strip(), db=db,
        )
        return {
            "status": "resolved",
            "decision_record": res["decision_record"].strip(),
            "message": (res.get("message") or "").strip(),
            "collect_kind": kind,
        }
    # error / unusable (e.g. resolved with no record) → plain single-turn commit.
    return None


async def submit_step(
    *,
    session_id: str,
    node_key: str,
    evidence: str,
    evidence_kind: str = "text",
    evidence_meta: dict | None = None,
    action: str = "submit",
    friction_note: str | None = None,
    verdict_failed: bool = False,
    skip_divergence_replan: bool = False,
    advance_cursor: bool = True,   # §17.1103 — False for an out-of-cursor commit (evidence match): commit the step but DON'T move the operator's pointer
    db,
) -> dict:
    """Record human evidence for one step. Mirrors to `dag_nodes.output_text`.

    `action` is "submit" (mark dag_node done) or "skip" (mark skipped).

    `verdict_failed` (§17.708) — the §17.487 success verifier judged this
    evidence a FAILURE (a command errored / non-zero exit / "Connection
    refused"). When True, divergence detection is skipped: a failed step is a
    RECOVER situation (fix + retry), not a semantic divergence that should
    re-plan downstream steps. Passing it prevents the confusing double-signal
    ("⚠️ this may have failed" + "⚠️ your result diverges, re-plan…").

    Concurrency: requires the step's prior status to be 'presented'.
    Double-submit is a no-op.
    """
    if action not in ("submit", "skip"):
        raise ValueError(f"action must be 'submit' or 'skip', got {action!r}")
    if action == "submit" and not evidence:
        raise ValueError("submit requires non-empty evidence")
    from app.modules.redaction import redact_operator_text   # §17.2114 — the stored evidence is masked on every path
    evidence = redact_operator_text(evidence, where="submit_step", session_id=session_id, node_key=node_key)
    evidence_meta = dict(evidence_meta or {})
    evidence_meta.setdefault("by", "human")
    if evidence_kind:
        evidence_meta.setdefault("evidence_kind", evidence_kind)
    meta_json = json.dumps(evidence_meta)

    # Validate session active + step claim-ready.
    step = (await db.execute(
        text("""
            SELECT s.id AS step_id, s.status, s.session_id, s.job_id, s.node_key,
                   ss.current_node_key
              FROM assist_steps s
              JOIN assist_sessions ss ON ss.id = s.session_id
             WHERE s.session_id = :sid AND s.node_key = :nk
               AND ss.status IN ('active', 'paused')
             FOR UPDATE OF ss, s
        """),
        {"sid": session_id, "nk": node_key},
    )).mappings().first()
    if not step:
        raise ValueError(f"step not found or session not active: {session_id}/{node_key}")
    if step["status"] == "pending" and step.get("current_node_key") == node_key:
        # §17.1052 — the session already POINTS at this step (the previous
        # commit advanced the pointer; a goto moved it; the claim-and-guide
        # stream that would have presented it was cut off by a closed tab).
        # The operator sees it as the current step, pastes, presses ✓ — and
        # got a 409 the evidence box swallowed: nothing happened, nothing said
        # ("it became stuck"). The pointer IS the claim; present it and go on.
        await db.execute(
            text("""
                UPDATE assist_steps
                   SET status = 'presented', presented_at = NOW(), updated_at = NOW()
                 WHERE id = :step_id AND status = 'pending'
            """),
            {"step_id": step["step_id"]},
        )
        step = dict(step, status="presented")
        logger.info("assist_submit_autoclaimed session_id=%s node_key=%s", session_id, node_key)
    if step["status"] not in ("presented",):
        # Idempotent: already-committed submits return current state, not error.
        if step["status"] in ("committed", "skipped"):
            await db.commit()
            return {
                "session_id": session_id,
                "node_key": node_key,
                "status": step["status"],
                "no_op": True,
                # §17.286 — no UPDATE happened on the idempotent path, so
                # divergence can't be detected. Always-False keeps the
                # response shape stable across both branches.
                "mirror_divergence": False,
            }
        if step["status"] == "pending":
            raise ValueError(
                f"must_claim_first: step {node_key} is pending; "
                f"call /assist/{session_id}/next to claim it before submitting"
            )
        raise ValueError(
            f"step {node_key} status {step['status']!r} cannot accept submit"
        )

    job_id = str(step["job_id"])
    if action == "skip":
        step_res = await db.execute(
            text("""
                UPDATE assist_steps
                   SET status = 'skipped',
                       submitted_at = NOW(), committed_at = NOW(),
                       evidence_kind = 'none',
                       evidence_meta = evidence_meta || CAST(:meta AS jsonb),
                       friction_note = COALESCE(:fn, friction_note),
                       updated_at = NOW()
                 WHERE id = :id
            """),
            {"id": step["step_id"], "meta": meta_json, "fn": friction_note},
        )
        node_res = await db.execute(
            text("""
                UPDATE dag_nodes
                   SET status = 'skipped', updated_at = NOW(), completed_at = NOW(),
                       status_reason = :why
                 WHERE job_id = :jid AND node_key = :nk
                   AND status NOT IN ('done', 'skipped')
            """),
            {"jid": job_id, "nk": node_key,       # §17.2208 — the operator's skip, with their note when they gave one
             "why": "skipped by the operator in Assist" + (f": {friction_note.strip()[:900]}"
                                                            if (friction_note or "").strip() else "")},
        )
        committed_status = "skipped"
    else:
        # Mirror to dag_nodes.output_text + flip to 'done'. Same transaction.
        step_res = await db.execute(
            text("""
                UPDATE assist_steps
                   SET status = 'committed',
                       submitted_at = NOW(), committed_at = NOW(),
                       evidence = :ev, evidence_kind = :ek,
                       evidence_meta = evidence_meta || CAST(:meta AS jsonb),
                       friction_note = COALESCE(:fn, friction_note),
                       updated_at = NOW()
                 WHERE id = :id
            """),
            {
                "id": step["step_id"],
                "ev": evidence,
                "ek": evidence_kind,
                "meta": meta_json,
                "fn": friction_note,
            },
        )
        node_res = await db.execute(
            text("""
                UPDATE dag_nodes
                   SET output_text = :out,
                       status = 'done',
                       updated_at = NOW(),
                       completed_at = NOW()
                 WHERE job_id = :jid AND node_key = :nk
                   AND status NOT IN ('done', 'skipped')
            """),
            {"jid": job_id, "nk": node_key, "out": evidence},
        )
        committed_status = "committed"

    # Mirror invariant: assist_steps row updated → matching dag_nodes row
    # should also have updated unless it was already terminal. assist_steps
    # is row-locked above so step_res.rowcount is always 1; if dag_nodes
    # rowcount is 0, the corresponding node was already 'done' or 'skipped'
    # from another code path (rare — most likely a stale execute_next_node
    # racing with assist). Log loudly AND surface the divergence in the
    # response dict (§17.286) so the operator can see it without digging
    # through orchestrator logs.
    mirror_divergence = (step_res.rowcount == 1 and node_res.rowcount == 0)
    if mirror_divergence:
        logger.warning(
            "assist_mirror_divergence: session_id=%s node_key=%s "
            "assist_step_status=%s dag_node_already_terminal=true",
            session_id, node_key, committed_status,
        )

    await db.execute(
        text("""
            UPDATE assist_sessions
               SET last_activity_at = NOW(), updated_at = NOW()
             WHERE id = :sid
        """),
        {"sid": session_id},
    )
    await db.commit()
    logger.info(
        "assist_step_%s session_id=%s node_key=%s evidence_kind=%s chars=%d",
        committed_status, session_id, node_key, evidence_kind,
        len(evidence) if evidence else 0,
    )
    # Re-plan check (only on action='submit'; skip evidence is not divergence).
    # §17.708 — and NOT when the step's evidence was judged a failure: a command
    # that errored (e.g. Proxmox `ipcc_send_rec: Connection refused` = pve-cluster
    # down) is a recover-and-retry situation, not a semantic divergence that
    # should re-plan the downstream steps. Detecting "the failed output doesn't
    # meet the task's intent" and proposing to drop later steps is exactly the
    # confusing behavior the operator kept hitting.
    replan_result = None
    # §17.771 — skip the divergence re-plan when the endpoint will run the
    # dedicated constraint-adaptation instead (a goal-met-via-alternative commit):
    # the two would stage conflicting proposals (divergence says "your output
    # differs from the plan", adaptation says "the plan's method was impossible —
    # here's the revision"). The adaptation path is the deliberate, reliable one.
    if action == "submit" and not verdict_failed and not skip_divergence_replan:
        replan_result = await _maybe_replan(
            session_id=session_id, job_id=job_id,
            node_key=node_key, evidence=evidence, db=db,
        )
    elif action == "submit" and verdict_failed:
        logger.info(
            "assist_replan_skipped_failed_verdict session_id=%s node_key=%s",
            session_id, node_key,
        )
    # Detect session completion.
    next_pending = await _next_pending_node_key(session_id=session_id, db=db)
    if next_pending is None:
        await _maybe_finalize_session(session_id=session_id, db=db)
    elif not advance_cursor:
        # §17.1103 — an out-of-cursor commit (evidence matched a DIFFERENT
        # pending step) must NOT move the operator's pointer; leave it where it
        # was so they stay on the step they were working.
        await db.commit()
    else:
        # §17.638 — advance the session pointer off the step we just committed.
        # `current_node_key` was previously moved only by get_next_step (the
        # `/next` claim), so between a commit and the next explicit `/next` it
        # lingered on a *terminal* step. Every conversational turn grounds on
        # `current_node_key` (classify_session_turn / the guide/refine fallback),
        # so the finished step's walkthrough got re-rendered on each turn — the
        # "output is echoing" symptom the operator hit on the homelab job. Point
        # it at the next pending step (computed AFTER _maybe_replan so a
        # selective/full re-plan's resets are reflected) so downstream turns
        # ground on live work. get_next_step re-sets this to the same key when it
        # claims, so the write is idempotent with the claim path.
        await db.execute(
            text(
                "UPDATE assist_sessions SET current_node_key = :nk, "
                "updated_at = NOW() "
                "WHERE id = :sid AND status IN ('active', 'paused')"
            ),
            {"sid": session_id, "nk": next_pending},
        )
        await db.commit()
    # §17.1043 — fix confirmed: a step committed after fix replies applies the
    # confirmed correction to every pending step (task text, cached walkthroughs,
    # ledger fact, job change ledger). Runs LAST, after every other write of
    # this commit is done. Fail-soft inside; None when nothing applied.
    reconciliation = None
    if action == "submit" and not verdict_failed:
        from app.modules.plan_reconcile import reconcile_after_commit
        reconciliation = await reconcile_after_commit(
            db=db, session_id=session_id, job_id=job_id, node_key=node_key,
            evidence=evidence,
        )
    if committed_status == "committed":
        await promote_learned_constraints(session_id=session_id, node_key=node_key, db=db)   # §17.1464
    return {
        "session_id": session_id,
        "node_key": node_key,
        "status": committed_status,
        "no_op": False,
        "next_node_key": next_pending,
        "replan": replan_result,
        # §17.286 — True when the mirror invariant detected dag_nodes was
        # already terminal (race with execute_next_node). assist_steps was
        # still updated, so the request succeeds; the flag tells operator
        # that the dag_nodes row was NOT touched by this call. Always
        # present (default False) so callers can rely on the key.
        "mirror_divergence": mirror_divergence,
        "reconciliation": reconciliation,  # §17.1043
    }


_LEARNED_MAX = 6


async def promote_learned_constraints(*, session_id: str, node_key: str, db) -> list[str]:
    """§17.1464 — what a step learned about the world outlives the step.

    Live (2026-10-10/11): ADD4's walkthrough learned that the operator's Spectrum router app reserves (and so
    port-forwards) only devices the router leased an address to — Caddy had to move to DHCP first — and the rule
    lived only in ADD4's progress recap, under CONSTRAINTS. When the plan later needed a second forward
    (ADD152, the Palworld VM, fixed 192.168.50.106), nothing knew it: the operator hit the same wall ("the app
    isn't showing an ip address for the vm and wont allow me to reserve it. Shouldn't the engine of adjusted its
    plan…?"). On commit, the recap's CONSTRAINTS become session facts ("Learned on ADD4: …"), which every later
    draft, walkthrough and plan reconcile reads. Fail-soft: never breaks the commit it follows."""
    try:
        async with savepoint(db):  # §17.2494 — a failed read leaves the caller's session usable
            row = (await db.execute(text(
                "SELECT progress_recap FROM assist_steps WHERE session_id = :sid AND node_key = :nk"),
                {"sid": session_id, "nk": node_key})).mappings().first()
            recap = str((row or {}).get("progress_recap") or "")
            lines: list[str] = []
            cur = None
            for ln in recap.splitlines():
                st = ln.strip()
                head = st.split(":", 1)[0].strip().upper() if ":" in st else ""
                if head in ("GOAL", "DONE", "OPEN", "CONSTRAINTS", "NEXT", "CONTEXT"):
                    cur = head
                    rest = st.split(":", 1)[1].strip()
                    if cur == "CONSTRAINTS" and rest:
                        lines.append(rest)
                    continue
                if cur == "CONSTRAINTS" and st.startswith(("-", "•", "*")):
                    item = st.lstrip("-•* ").strip()
                    if item:
                        lines.append(item)
            facts = [f"Learned on {node_key}: {ln[:280]}" for ln in lines[:_LEARNED_MAX]]
            if facts:
                await set_environment(session_id=session_id, facts=facts, db=db)
                logger.info("assist_learned_constraints_promoted sid=%s nk=%s n=%d", session_id, node_key, len(facts))
            return facts
    except Exception as exc:
        logger.warning("assist_learned_constraints_failed sid=%s nk=%s err=%r", session_id, node_key, exc)
        return []


async def _maybe_replan(
    *, session_id: str, job_id: str, node_key: str, evidence: str, db,
) -> dict | None:
    """Pull session/node metadata and dispatch to assist_replan.maybe_replan."""
    sess = (await db.execute(
        text("SELECT replan_policy FROM assist_sessions WHERE id = :sid"),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        return None
    policy = sess["replan_policy"]
    if policy == "disabled":
        return None
    node = (await db.execute(
        text("""
            SELECT title, prompt_template, node_type
              FROM dag_nodes WHERE job_id = :jid AND node_key = :nk
        """),
        {"jid": job_id, "nk": node_key},
    )).mappings().first()
    if not node:
        return None
    from app.modules import assist_replan
    return await assist_replan.maybe_replan(
        db=db,
        session_id=session_id,
        job_id=job_id,
        node_key=node_key,
        title=node["title"],
        prompt=node["prompt_template"] or "",
        evidence=evidence,
        policy=policy,
        # §17.688 — a decision node's concise choice is not divergence from its
        # concrete-artifact task text (that artifact is applied by later steps).
        is_decision=is_decision_node(node["node_type"]),
    )


async def adapt_step_to_constraint(
    *, session_id: str, node_key: str, constraint: str, db,
) -> dict | None:
    """§17.771 — a step committed via a valid ALTERNATIVE because a hardware/
    software constraint ruled out the planned method. ADAPT THE PLAN TO REALITY
    (not just wave the step through):

    1. Record the constraint as a durable ``constraint`` note so it feeds forward
       into EVERY later step's guidance (via the memory funnel) — no downstream
       step re-proposes the ruled-out method, and later generation grounds on the
       real capability of this system.
    2. Run the note-impact analyzer over the PENDING steps that ASSUMED the
       impossible method, and stage a surface-and-ask re-plan for any it finds
       (revise/drop) so the plan matches reality instead of lying about it.

    Returns ``{constraint, affected}`` for the caller to surface, or None when
    there's nothing to adapt. Fail-soft throughout — never breaks the commit.
    """
    from app.config import settings
    constraint = (constraint or "").strip()
    if not constraint:
        return None
    sess = (await db.execute(
        text("SELECT job_id, status, metadata FROM assist_sessions WHERE id = :sid"),
        {"sid": session_id},
    )).mappings().first()
    if not sess or sess["status"] not in ("active", "paused"):
        return None
    job_id = str(sess["job_id"])
    # (1) durable constraint note — propagates to every later step's guidance.
    try:
        await record_note(
            session_id=session_id, text_=constraint, kind="constraint",
            node_key=node_key, db=db,
        )
    except Exception as e:
        logger.warning("adapt_constraint_note_failed session_id=%s err=%r", session_id, e)
    out = {"constraint": constraint, "affected": []}
    # (2) revise the PENDING steps that assumed the ruled-out method.
    if not settings.assist_note_replan_enabled:
        return out
    from app.modules import assist_replan
    try:
        impact = await assist_replan.analyze_note_impact(
            db=db, job_id=job_id, note_text=constraint, note_kind="constraint",
            strict=False,  # an explicit, confirmed constraint — flag borderline steps
            facts_block=_note_impact_facts_block(sess.get("metadata")),
            project_recap_block=await _note_impact_project_block(job_id, db),
        )
    except Exception as e:
        logger.warning("adapt_constraint_analyze_failed session_id=%s err=%r", session_id, e)
        return out
    affected = impact.get("affected") or []
    if affected:
        try:
            await _stage_replan_proposal(
                session_id=session_id, note_text=constraint,
                note_kind="constraint", affected=affected, db=db,
            )
            out["affected"] = affected
        except Exception as e:
            logger.warning("adapt_constraint_stage_failed session_id=%s err=%r", session_id, e)
    return out


async def _next_pending_node_key(*, session_id: str, db) -> Optional[str]:
    # §17.693 — order by the DAG's execution_order, NOT the raw node_key. A plain
    # `ORDER BY node_key` sorts lexically, so after T1 the "next" pending step was
    # reported as `T10` ("T1" < "T10" < "T2") — the wrong step, shown in every
    # "Moving on to X" line AND stashed as the remembered node_key. Mirror the
    # ordering get_next_step / _load_presented_step use so the reported next step
    # matches the one actually presented.
    row = (await db.execute(
        text("""
            SELECT s.node_key
              FROM assist_steps s
              JOIN dag_nodes d ON d.job_id = s.job_id AND d.node_key = s.node_key
             WHERE s.session_id = :sid
               AND s.status IN ('pending', 'presented')
             ORDER BY d.execution_order NULLS LAST, s.node_key
             LIMIT 1
        """),
        {"sid": session_id},
    )).mappings().first()
    return row["node_key"] if row else None


# §17.639 — a step in one of these statuses is FINISHED; it must never be
# handed back as the session's "current step" to (re)generate a walkthrough for.
# Re-rendering a finished step is the "output is echoing" class (§17.638): the
# pointer lingers on it and every conversational turn replays its walkthrough.
_TERMINAL_STEP_STATUSES = ("committed", "skipped", "handed_off", "escalated")


async def _resolve_live_node_key(
    *, session_id: str, node_key: Optional[str], current_node_key: Optional[str], db,
) -> Optional[str]:
    """Resolve the node a guidance turn should target — never a finished step.

    - An EXPLICIT ``node_key`` is honored verbatim: the operator asked to (re)view
      that specific step, even a completed one (`/assist guide T1`).
    - Otherwise fall back to ``current_node_key`` — but only if it still points at
      LIVE work. If the pointer lingers on a terminal step (handoff marks a node
      ``handed_off`` without advancing the pointer; a commit/skip race; a
      continuity reconnect landing on a finished node), self-heal it forward to
      the next claimable step and persist the corrected pointer, so no path can
      make a walkthrough echo a finished step (§17.638/§17.639). Returns the
      resolved key, or ``None`` when the session has no live step left.

    This is the single choke point every auto-resolved guidance/turn passes
    through, so the anti-echo invariant holds regardless of which upstream path
    left the pointer stale — proactive per-path advances (submit_step) are an
    optimization on top, not the guarantee.
    """
    if node_key:
        return node_key
    nk = current_node_key
    if nk:
        row = (await db.execute(
            text("SELECT status FROM assist_steps "
                 "WHERE session_id = :sid AND node_key = :nk"),
            {"sid": session_id, "nk": nk},
        )).mappings().first()
        if row and row["status"] not in _TERMINAL_STEP_STATUSES:
            return nk  # pointer is live — use it as-is
    # Pointer missing or finished → heal forward to the next claimable step.
    healed = await _next_pending_node_key(session_id=session_id, db=db)
    if healed and healed != nk:
        await db.execute(
            text("UPDATE assist_sessions SET current_node_key = :nk, "
                 "updated_at = NOW() "
                 "WHERE id = :sid AND status IN ('active', 'paused')"),
            {"sid": session_id, "nk": healed},
        )
        await db.commit()
        logger.info(
            "assist_pointer_healed session_id=%s from=%s to=%s",
            session_id, nk, healed,
        )
    return healed


# §17.702 — assist work is operator-executed on real systems, so it clears the
# exemplar grounding floor by construction (unlike unverified autonomous LLM
# output, which the 0.85 floor exists to filter). High but not 1.0 so a stricter
# floor can still be set to opt assist work out.
# §17.2492 — the assist deliverable's compile (synthesis + grounding + CoVe) is
# bounded: a hung model call must not keep finalization open indefinitely.
_ASSIST_COMPILE_TIMEOUT_S = 900.0
_ASSIST_EXEMPLAR_GROUNDING = 0.9


async def _maybe_finalize_session(*, session_id: str, db) -> None:
    """If all steps are terminal, mark session + job completed."""
    incomplete = (await db.execute(
        text("""
            SELECT COUNT(*) FROM assist_steps
             WHERE session_id = :sid
               AND status NOT IN ('committed', 'skipped', 'handed_off', 'escalated')
        """),
        {"sid": session_id},
    )).scalar()
    if incomplete:
        return
    sess = (await db.execute(
        text("""
            UPDATE assist_sessions
               SET status = 'completed', completed_at = NOW(), updated_at = NOW()
             WHERE id = :sid AND status IN ('active', 'paused')
            RETURNING job_id
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        return
    # §17.1208 — the SESSION being finished is not the JOB being finished.
    #
    # The count above is over `assist_steps`, and `handed_off` is terminal there:
    # it means the operator gave the step to the autonomous executor, not that
    # the work succeeded. Whether it did lives in `dag_nodes`. Live, this job:
    # 61 committed / 47 skipped / 23 handed_off steps — and 61 done / 47 skipped
    # / 21 pending / 2 FAILED nodes. The 23 handed-off steps are exactly the 23
    # unfinished nodes, and the job was marked `completed` with a ✅ deliverable
    # over the top of them. *"fix the completed status too."*
    #
    # The autonomous path has guarded this since §17.281 (`_all_nodes_done`,
    # NOT IN ('done','skipped'), written because a DAG finishing with any
    # surviving failure still flipped to completed). Same rule, same helper —
    # this path simply never asked. When the DAG is not done the job status is
    # left to the executor, which sets `blocked` through its own guarded flip.
    from app.modules.execution_agent import _all_nodes_done
    dag_done = await _all_nodes_done(db, str(sess["job_id"]))
    if not dag_done:
        logger.warning(
            "assist_session_finalized_job_unfinished session_id=%s job=%s "
            "(steps terminal, DAG is not — job status left alone)",
            session_id, sess["job_id"],
        )
    else:
        await db.execute(
            text("""
                UPDATE jobs
                   SET status = 'completed', completed_at = NOW(), updated_at = NOW(),
                       error_summary = NULL  -- §17.2108: a completed job carries no stale failure
                 WHERE id = :jid
                   AND status IN ('assisted_executing', 'assisted_running', 'assisted_paused')
            """),
            {"jid": sess["job_id"]},
        )
    # §17.2492 — COMMIT the completed flip before compiling. The compile below
    # makes model calls (synthesis, faithfulness, CoVe) that take minutes on a
    # slow cloud model; with the UPDATE above uncommitted, this transaction held
    # the jobs row lock for all of it and every other writer to the row (the
    # reaper's single transaction, job_state transitions, metadata writes)
    # waited — the deadlock shape §17.1052 recorded. Now: commit, compile with
    # no lock held (bounded), then write the deliverable in a short transaction.
    await db.commit()
    # §17.516 — synthesize a deliverable from the mirrored per-node evidence so
    # the default /results shows a "here's what you built" summary.
    # assist_completed=True suppresses the §17.506 PLAN-NOT-EXECUTED banner (the
    # operator DID execute these steps) and prepends a positive assist header.
    # Best-effort: a compile failure must not block session finalization.
    compiled = synthesized = kind = None
    try:
        async with savepoint(db):  # §17.1132 — reads only; a failure rolls back ONLY this
            from app.modules.execution_compile import (
                _compile_output, compute_deliverable_kind,
            )
            compiled, synthesized = await asyncio.wait_for(
                _compile_output(str(sess["job_id"]), db, assist_completed=True),
                timeout=_ASSIST_COMPILE_TIMEOUT_S,
            )
            if compiled:
                kind = await compute_deliverable_kind(  # §17.519 → 'assist_completed'
                    str(sess["job_id"]), db, assist_completed=True,
                )
        await db.commit()   # end the read transaction the compile opened
    except Exception as e:  # incl. asyncio.TimeoutError
        compiled = None
        logger.warning(
            "assist_compile_failed session_id=%s job_id=%s err=%r",
            session_id, sess["job_id"], e,
        )
    if compiled:
        try:
            async with savepoint(db):  # §17.1132
                await db.execute(
                    text(
                        "UPDATE jobs SET compiled_output = :co, "
                        "compiled_output_synthesized = :syn, "
                        "deliverable_kind = :dk, updated_at = NOW() "
                        "WHERE id = :jid"
                    ),
                    {"co": compiled, "syn": synthesized,
                     "dk": kind, "jid": sess["job_id"]},
                )
                # §17.565 — persist the assist deliverable as artifact rows.
                from app.modules.artifacts import persist_job_artifacts
                await persist_job_artifacts(
                    str(sess["job_id"]), db, deliverable_kind=kind,
                )
            await db.commit()   # §17.2492 — the row lock is held for this write only
        except Exception as e:
            logger.warning(
                "assist_compile_store_failed session_id=%s job_id=%s err=%r",
                session_id, sess["job_id"], e,
            )
        # §17.702 — feed the learning flywheel from ASSIST too. A component
        # finished in assist mode is OPERATOR-EXECUTED on real systems — the
        # strongest kind of "proven solution" the exemplar corpus wants. Gate on
        # ≥1 committed step so a walk that was entirely skipped isn't learned.
        try:
            async with savepoint(db):  # §17.1132 — a failure here rolls back ONLY this optional work
                committed = (await db.execute(
                    text("SELECT count(*) FROM assist_steps "
                         "WHERE session_id = :sid AND status = 'committed'"),
                    {"sid": session_id},
                )).scalar() or 0
                if committed:
                    _dom = (await db.execute(
                        text("SELECT refined_brief->>'domain' FROM jobs WHERE id = :jid"),
                        {"jid": sess["job_id"]},
                    )).scalar() or "eng"
                    from app.modules.flywheel import maybe_ingest_exemplar
                    await maybe_ingest_exemplar(
                        job_id=str(sess["job_id"]), compiled_output=compiled,
                        deliverable_kind=kind,
                        grounding_score=_ASSIST_EXEMPLAR_GROUNDING, domain=_dom,
                    )
        except Exception as e:
            logger.warning(
                "assist_exemplar_ingest_failed job_id=%s err=%s",
                sess["job_id"], e,
            )
    # §17.701 — a component finished via assist must roll its umbrella up. The
    # umbrella parked at 'awaiting_assist' when its children reached the hands-on
    # gate; without this it stays there forever once every component is done via
    # assist (the cleanup safety net only re-finalizes 'aggregating' umbrellas),
    # so the unified whole-project deliverable would never assemble. Best-effort:
    # a rollup failure must not block the operator's session from finalizing.
    parent_id = (await db.execute(
        text("SELECT parent_job_id FROM jobs WHERE id = :jid"),
        {"jid": sess["job_id"]},
    )).scalar()
    if parent_id:
        try:
            from app.modules.decomposition import _rollup_umbrella
            await _rollup_umbrella(db, str(parent_id))
        except Exception as e:
            logger.warning(
                "assist_umbrella_rollup_failed job_id=%s parent=%s err=%s",
                sess["job_id"], parent_id, e,
            )
    await db.commit()
    logger.info("assist_session_completed session_id=%s job_id=%s",
                session_id, sess["job_id"])


# ── Pause / resume / abandon ─────────────────────────────────────────────


async def pause_session(*, session_id: str, db) -> dict:
    sess = (await db.execute(
        text("""
            UPDATE assist_sessions SET status = 'paused', updated_at = NOW()
             WHERE id = :sid AND status = 'active'
            RETURNING id, job_id
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        raise ValueError(f"session not active: {session_id}")
    await db.execute(
        # §17.2108 — a live status carries no stale error_summary
        text("UPDATE jobs SET status = 'assisted_paused', error_summary = NULL, updated_at = NOW() "
             "WHERE id = :jid AND status IN ('assisted_executing', 'assisted_running')"),
        {"jid": sess["job_id"]},
    )
    await db.commit()
    return {"session_id": session_id, "status": "paused"}


async def resume_session(*, session_id: str, db) -> dict:
    sess = (await db.execute(
        text("""
            UPDATE assist_sessions SET status = 'active', updated_at = NOW(),
                   last_activity_at = NOW()
             WHERE id = :sid AND status = 'paused'
            RETURNING id, job_id
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        raise ValueError(f"session not paused: {session_id}")
    await db.execute(
        # §17.2108 — a live status carries no stale error_summary
        text("UPDATE jobs SET status = 'assisted_executing', error_summary = NULL, updated_at = NOW() "
             "WHERE id = :jid AND status = 'assisted_paused'"),
        {"jid": sess["job_id"]},
    )
    await db.commit()
    return {"session_id": session_id, "status": "active"}


async def abandon_session(*, session_id: str, db) -> dict:
    sess = (await db.execute(
        text("""
            UPDATE assist_sessions SET status = 'abandoned',
                   completed_at = NOW(), updated_at = NOW()
             WHERE id = :sid AND status IN ('active', 'paused')
            RETURNING id, job_id
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess:
        raise ValueError(f"session not active or paused: {session_id}")
    # §17.2495 — abandoning stops a handed-off step that is still running (fail closed)
    try:
        from app.modules.assist_handoff import cancel_handoff
        await cancel_handoff(str(sess["job_id"]))
    except Exception as exc:
        logger.warning("assist_abandon_handoff_cancel_failed session_id=%s err=%r", session_id, exc)
    await db.execute(
        text("""
            UPDATE jobs SET status = 'cancelled',
                   error_summary = COALESCE(error_summary, 'Assist session abandoned'),
                   updated_at = NOW()
             WHERE id = :jid
               AND status IN ('assisted_executing', 'assisted_running', 'assisted_paused')
        """),
        {"jid": sess["job_id"]},
    )
    await db.commit()
    return {"session_id": session_id, "status": "abandoned"}


# ── Friction log ─────────────────────────────────────────────────────────






# ── Notes & additions (§17.654 — capture what the operator raises mid-flow) ─





























# ── Handoff (assist -> autonomous executor for one node or all remaining) ─










async def reconcile_plan_against_facts(*, session_id: str, db) -> dict:
    """§17.1104 — reconcile the PENDING plan against the engine's own confirmed
    facts + system map, so stale/duplicate steps don't accumulate:

    - SATISFIED: a fact shows a pending step's outcome is already achieved →
      verify the step against that fact and, if it passes its own 'Done when',
      COMPLETE it (auto, per-step verified — the safe §17.1101 machinery).
    - OBSOLETE: a fact reversed a step's basis (reverted / replaced / changed
      from X to Y) → PROPOSE dropping it (destructive → operator confirms).
    - DUPLICATE: two pending steps are the same work once machine names are
      resolved via the system map (LXC 111 ≡ control-panel CT 111) → PROPOSE
      dropping the redundant twin.

    Returns ``{"completed": [{node_key,title}], "proposals": {proposals,note_text}}``.
    Auto-completes only what verifies; every removal is a proposal.
    """
    from app.config import settings
    from app.modules import assist_guide
    from app.modules.assist_plan_facts import satisfied_candidates, obsolete_candidates
    from app.modules import assist_inventory

    sess = (await db.execute(text(
        "SELECT job_id, metadata FROM assist_sessions WHERE id=:s"), {"s": session_id})).mappings().first()
    if not sess:
        return {"completed": [], "proposals": None}
    job = sess["job_id"]
    env = (sess["metadata"] or {}).get("environment") or {}
    facts = env.get("facts") or []
    pend = [dict(r) for r in (await db.execute(text(
        "SELECT s.node_key, d.title, d.prompt_template, d.node_type FROM assist_steps s "
        "JOIN dag_nodes d ON d.job_id=s.job_id AND d.node_key=s.node_key "
        "WHERE s.session_id=:s AND s.status='pending'"), {"s": session_id})).mappings().all()]
    if not pend:
        return {"completed": [], "proposals": None}
    by_key = {p["node_key"]: p for p in pend}

    # ── 1. SATISFIED → verify against the fact, complete if it passes ──
    completed: list[dict] = []
    done_keys: set[str] = set()
    for cand in satisfied_candidates(facts, pend):
        for nk in cand["node_keys"]:
            if nk in done_keys or nk not in by_key:
                continue
            step = by_key[nk]
            cached = await assist_guide.read_cached_guidance(session_id=session_id, node_key=nk, db=db)
            dc = assist_guide.extract_done_criterion((cached or {}).get("guidance") or "")
            verdict = await assist_guide.verify_step_success(
                title=step["title"] or nk, task_prompt=step["prompt_template"] or "", tool="shell",
                evidence=cand["fact"], done_criteria=dc, is_decision=is_decision_node(step["node_type"]))
            _record_verdict(session_id=session_id, node_key=nk, verdict=verdict, source="reconcile_fact")
            # §17.2485 — the same bar as the evidence match: a confident success
            # only (high confidence, not goal-met-via-alternative). Anything less
            # stays pending for the operator; the fact is still on file.
            if not _confident_success(verdict):
                if (verdict or {}).get("outcome") == "succeeded":
                    logger.info("assist_plan_reconcile_unconfirmed session_id=%s node_key=%s confidence=%s",
                                session_id, nk, (verdict or {}).get("confidence"))
                continue
            if await _present_and_commit_step(
                    session_id=session_id, node_key=nk, evidence=f"[reconciled from a confirmed fact] {cand['fact']}", db=db):
                completed.append({"node_key": nk, "title": step["title"]})
                done_keys.add(nk)

    # remaining pending (after completions) for drop proposals
    remaining = [p for p in pend if p["node_key"] not in done_keys]

    # ── 2. OBSOLETE → drop proposals ──
    proposals: list[dict] = []
    seen_drop: set[str] = set()
    for cand in obsolete_candidates(facts, [p for p in remaining]):
        for nk in cand["node_keys"][:1]:
            if nk in seen_drop or nk in done_keys:
                continue
            seen_drop.add(nk)
            proposals.append({"node_key": nk, "action": "drop",
                              "current_assumption": (by_key.get(nk, {}) or {}).get("title", ""),
                              "proposed_change": f"A confirmed fact reversed this step's basis — {cand['fact'][:180]}"})

    # ── 3. DUPLICATE (identity-aware) → drop proposals ──
    # Resolve machine-name variants to the canonical id (control-panel → 111),
    # then cluster by TITLE similarity ≥0.8 so two steps that are the SAME action
    # on the same machine merge, but different actions on it (set-IP vs
    # start-backend) do not. (Token overlap alone over-merged on the shared id.)
    # §17.2195 — the comparison is `assist_step_twins.are_twins`, the one `add_step` uses before inserting.
    from app.modules import assist_step_twins as _tw
    alias = _tw.machine_alias(env)
    rem = [p for p in remaining if p["node_key"] not in seen_drop]
    n = len(rem)
    parent = list(range(n))

    def _find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        for j in range(i + 1, n):
            if _tw.are_twins(rem[i]["title"], rem[j]["title"], alias):   # near-identical action after identity resolution
                parent[_find(i)] = _find(j)
    groups: dict[int, list[str]] = {}
    for i, p in enumerate(rem):
        groups.setdefault(_find(i), []).append(p["node_key"])
    for keys in groups.values():
        if len(keys) < 2:
            continue
        keep = sorted(keys)[0]
        for nk in keys:
            if nk == keep or nk in seen_drop:
                continue
            seen_drop.add(nk)
            proposals.append({"node_key": nk, "action": "drop",
                              "current_assumption": (by_key.get(nk, {}) or {}).get("title", ""),
                              "proposed_change": f"Duplicate of {keep} (same work) — drop the redundant step",
                              "superseded_by": keep})          # §17.2207

    # §17.1104b — STAGE the drops as a pending_replan so the operator's "Apply"
    # in the modal applies them through the engine's own /replan/apply →
    # apply_pending_replan (mark skipped; a skipped node satisfies the dep gate,
    # so no re-point needed). Without staging, the modal shows the drops but
    # Apply has nothing to act on. Thrash-suppression is handled by the stager.
    staged = None
    if proposals:
        from app.modules.assist_notes import _stage_replan_proposal
        staged = await _stage_replan_proposal(
            session_id=session_id, note_kind="reconcile", affected=proposals,
            note_text="Reconciling the plan against confirmed facts and the system map.", db=db)
    if completed or proposals:
        logger.info("assist_plan_reconcile session_id=%s completed=%d drop_proposals=%d staged=%s",
                    session_id, len(completed), len(proposals), bool(staged))
    return {"completed": completed, "proposals": staged}
