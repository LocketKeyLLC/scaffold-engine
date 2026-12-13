"""§17.2307 — run a parked hands-on step without asking, when its own commands prove it safe.

Live, 2026-12-11: across every auto-mode job the operator pressed Run 578 times
against 60 skips and 5 "I'll do it myself"; ~95% of those runs succeeded and 56
more were already met. The 300-step server move carries 298 decisions. Nearly
all of that clicking approved steps that were always going to be approved.

The rule here is STRUCTURAL and never the model's say-so (feedback: "a redraft
can turn a read into a write" — the judgment is made on the exact commands of
the exact frame that would run). The engine parks the step exactly as before,
so the frame, the audit trail and the run path are the operator's own; then,
when the job's level allows it and every stop condition is clear, the same
`resolve_decision(choice="run")` the Run button calls is made with
`by="policy"` and the detached run is restarted.

Levels: ``off`` (ask every time) · ``reads`` (every command only reads, no
files) · ``allowlisted`` (also writes the runner's allow-list already permits).
It always ASKS for: a question (not a run frame), a frame the engine would not
suggest running, any refusal, a command the engine corrected, values it needs,
secrets it is missing, a reading it could not take, and a step that failed
before in this job.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Optional

from sqlalchemy import text

logger = logging.getLogger("scaffold")

LEVELS = ("off", "reads", "allowlisted")
#: §17.2329 — the scheduled approvals, held: the loop keeps only weak references to a task
_TASKS: set = set()
POLICY = "policy"     # decisions[node].by for a step the engine approved on the operator's behalf


def level_for(metadata: Optional[dict], default: Optional[str] = None) -> str:
    """The job's level: its own `auto_run` if set, else the engine default."""
    if default is None:
        from app.config import settings
        default = settings.auto_run_safe_steps
    lvl = str((metadata or {}).get("auto_run") or default or "off")
    return lvl if lvl in LEVELS else "off"


def qualifies(frame: Optional[dict], level: str, *, failed_before: bool = False) -> tuple[bool, str]:
    """Pure: may this parked frame run without asking at `level`? ``(ok, why)`` —
    `why` names the stop when not, and what made it safe when it is."""
    f = frame or {}
    if level not in LEVELS or level == "off":
        return False, "the job asks before every step"
    if f.get("kind") != "run":
        return False, "a question is always the operator's"
    if f.get("suggested") != "run":
        return False, "the engine does not suggest running it"
    cmds = [c for c in (f.get("commands") or []) if str(c).strip()]
    if not cmds:
        return False, "no command to run"
    if f.get("refused"):
        return False, "the gate refused a command"
    if f.get("engine_fixed"):
        return False, "the engine corrected a command — the operator approves what changed"
    if f.get("inputs"):
        return False, "it needs values"
    if f.get("secrets_missing"):
        return False, "a stored value it needs is missing"
    gap = _a_gap_that_matters(f.get("not_measured") or [], cmds)
    if gap:
        return False, f"the engine could not read {gap}"
    if failed_before:
        return False, "it failed before in this job"
    from app.modules.assist_supervised import catastrophic, read_only
    if any(catastrophic(c) for c in cmds):
        return False, "a command is on the never-run list"
    reads = all(read_only(c)[0] for c in cmds)
    # §17.2327 — a runner that trusts ANY approved command has no allow-list to clear a write against: its whole
    # safety premise is the human approval this level would remove. `allowlisted` falls back to the reads rule there.
    allow = [str(p).strip() for p in (f.get("allow") or []) if str(p).strip()]
    any_runner = level == "allowlisted" and (not allow or "ANY" in allow)
    if level == "reads" or any_runner:
        if any_runner and (f.get("files") or not reads):
            return False, ("the runner trusts ANY approved command; allowlisted needs an explicit allow-list, so "
                           "a write still asks")
        if f.get("files"):
            return False, "it writes files"
        if not reads:
            return False, "a command changes the machine"
        return True, f"all {len(cmds)} command(s) only read"
    # allowlisted: the gate already cleared every command against the runner's allow-list (no refusals)
    return True, ("all commands only read" if reads and not f.get("files")
                  else f"every write is on {f.get('runner') or 'the runner'}'s allow-list")


_GUEST_CMD = re.compile(r"\b(?:pct|qm)\s+(?:exec|enter|set|start|stop|reboot|shutdown|config|status|resize|push|pull)\s+\d+|\bssh\b")


def _a_gap_that_matters(gaps: list, cmds: list) -> str:
    """The first unread thing the commands depend on, else "". A guest or file the engine could not read
    always matters; the host's own guest inventory matters only when a command addresses a guest — a
    host-local command (live: `mkdir -p /tmp/…` on a host with no `pct`) does not stand on it."""
    addresses_a_guest = any(_GUEST_CMD.search(str(c)) for c in cmds)
    for g in gaps:
        what = str((g or {}).get("what") if isinstance(g, dict) else g or "").strip()
        if not what:
            continue
        if what == "the host's own inventory" and not addresses_a_guest:
            continue
        return what
    return ""


async def failed_before(db, job_id: str, node_key: str) -> bool:
    """Did this step fail earlier in the job (a decision result, or a node status change)?"""
    row = (await db.execute(text(
        "SELECT metadata->'decisions'->:nk->>'result' AS res, "
        "EXISTS (SELECT 1 FROM job_events WHERE job_id = :jid AND node_key = :nk AND to_status = 'failed') AS ev "
        "FROM jobs WHERE id = :jid"), {"jid": job_id, "nk": node_key})).mappings().first()
    return bool(row and (row["res"] == "failed" or row["ev"]))


async def after_park(job_id: str, payload: Optional[dict]) -> bool:
    """Called right after a hands-on step is parked. When the job's level and the
    frame allow it, schedule the policy's approval; returns whether it did."""
    if not payload or payload.get("kind") != "run":
        return False
    from app.database import async_session
    nk = str(payload.get("node_key") or "")
    try:
        async with async_session() as db:
            md = (await db.execute(text("SELECT metadata FROM jobs WHERE id = :jid"), {"jid": job_id})).scalar()
            md = md if isinstance(md, dict) else json.loads(md or "{}")
            level = level_for(md)
            if level == "off":
                return False
            ok, why = qualifies(payload, level, failed_before=await failed_before(db, job_id, nk))
    except Exception as exc:
        logger.error("auto_run_check_failed job=%s node=%s err=%r", job_id, nk, exc)
        return False
    if not ok:
        logger.info("auto_run_asks job=%s node=%s level=%s why=%s", job_id, nk, level, why)
        return False
    logger.info("auto_run_scheduled job=%s node=%s level=%s why=%s", job_id, nk, level, why)
    task = asyncio.get_running_loop().create_task(_approve(job_id, nk, payload.get("frame_id"), why, payload))
    _TASKS.add(task)
    task.add_done_callback(_task_done)
    return True


def _task_done(task) -> None:
    _TASKS.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.error("auto_run_task_failed err=%r", task.exception())


async def _approve(job_id: str, node_key: str, frame_id: Optional[str], why: str,
                   payload: Optional[dict] = None) -> None:
    """Wait for the parking run to end, then approve exactly the parked frame and restart the run."""
    from app.database import async_session
    from app.modules import decision_pause, run_broker
    for _ in range(240):                      # the run that parked returns within moments; never race it
        if not run_broker.is_running(job_id):
            break
        await asyncio.sleep(0.5)
    else:
        logger.warning("auto_run_gave_up job=%s node=%s (the parking run never ended)", job_id, node_key)
        return
    try:
        async with async_session() as db:
            current = await decision_pause.parked_frame_id(db, job_id)
            if frame_id and decision_pause.frame_is_stale(frame_id, current):
                logger.info("auto_run_frame_moved job=%s node=%s", job_id, node_key)
                return
            # §17.2594 — the policy acts for the admin: its level is set admin-only (POST /jobs/{id}/auto_run)
            # or is the engine default the operator configured
            from app.authz import ADMIN_PRINCIPAL
            # §17.2328 — the level is read AGAIN here: the operator may have switched the job to `off` (or lowered
            # it) while the parking run unwound; the approval must answer to the level now, not at park time
            md = (await db.execute(text("SELECT metadata FROM jobs WHERE id = :jid"), {"jid": job_id})).scalar()
            md = md if isinstance(md, dict) else json.loads(md or "{}")
            ok, now_why = qualifies(payload or {}, level_for(md),
                                    failed_before=await failed_before(db, job_id, node_key))
            if not ok:
                logger.info("auto_run_level_changed job=%s node=%s why=%s", job_id, node_key, now_why)
                return
            out = await decision_pause.resolve_decision(
                db, job_id, node_key, choice="run", by=POLICY,
                note=f"Run without asking ({why}).", principal=ADMIN_PRINCIPAL)
    except Exception as exc:
        logger.error("auto_run_resolve_failed job=%s node=%s err=%r", job_id, node_key, exc)
        return
    logger.info("auto_run_resolved job=%s node=%s outcome=%s", job_id, node_key, out.get("outcome"))
    if out.get("outcome") in ("ran", "failed", "resolved", "already_met", "skipped", "runbook", "yours"):
        try:
            from app.modules.profiles import resolve_job_overrides
            run_broker.start_job(job_id, model_overrides=await resolve_job_overrides(job_id, None))
        except Exception as exc:              # recorded either way; the operator can press Run
            logger.warning("auto_run_restart_failed job=%s err=%r", job_id, exc)
