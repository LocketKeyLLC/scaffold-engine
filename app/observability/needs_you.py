"""§17.2308 — push "a job needs you" to the operator's phone, and remind while it waits.

Live, 2026-12-11: job 5b4880c0 had waited 40 days on one question; two other jobs ran 41 and 45 days.
The engine already pushes alerts to ntfy, but all 13 alert kinds were about the engine itself (disk,
backups, evals) — none for the one thing only the operator can do. The browser notifies only while the
tab is open.

A sweep, not a hook on every status write: once a minute it reads the jobs parked on the operator
(the SPA's "Needs you" bucket, vocab.js NEEDS_YOU) that have waited at least the grace period — so a
step auto_run (§17.2307) approves within seconds never pings — and emits one alert per waiting
episode (job · status · step), then a reminder every `needs_you_remind_hours` while it still waits.
Dedup is the alert sink's own cooldown on those keys.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text

from app.config import settings
from app.database import async_session

logger = logging.getLogger("scaffold")

KIND = "job.needs_you"
REMIND_KIND = "job.needs_you_reminder"
# the SPA's "Needs you" bucket (app/ui/static/vocab.js NEEDS_YOU) — the operator's queue
NEEDS_YOU = ("awaiting_confirmation", "awaiting_assist", "awaiting_decision", "assisted_paused", "blocked", "failed")
EPISODE_COOLDOWN = 30 * 24 * 3600     # one first alert per waiting episode
# reminders go only to a job waiting on an ANSWER; a failed or blocked job stays that way until the
# operator retries or cancels it, so a daily reminder would never end — it gets its one alert
REMINDED = ("awaiting_confirmation", "awaiting_assist", "awaiting_decision", "assisted_paused")


def what_it_needs(status: str, asked: Optional[dict], error: str = "") -> str:
    """Pure: the one line the notification says, in the operator's words."""
    a = asked or {}
    step = f"step {a.get('node_key')}" if a.get("node_key") else "a step"
    if status == "awaiting_decision":
        if a.get("kind") == "run":
            return f"Approve {step}: {a.get('title') or 'a change on a machine'}"
        if a.get("kind") == "yours":
            return f"Your part of {step}: {a.get('title') or ''}".rstrip(": ")
        return f"Answer: {a.get('question') or a.get('title') or 'a question about ' + step}"
    if status == "awaiting_confirmation":
        return "Approve the plan so the engine can start"
    if status == "awaiting_assist":
        return "Start the walkthrough"
    if status == "assisted_paused":
        return "The walkthrough is paused"
    if status == "blocked":
        return "The run is blocked" + (f": {error}" if error else "")
    if status == "failed":
        return "The run failed" + (f": {error}" if error else "")
    return status.replace("_", " ")


def waited_for(since: datetime, now: datetime) -> str:
    secs = max(0, int((now - since).total_seconds()))
    if secs >= 86400:
        d = secs // 86400
        return f"{d} day{'s' if d != 1 else ''}"
    if secs >= 3600:
        h = secs // 3600
        return f"{h} hour{'s' if h != 1 else ''}"
    return f"{max(1, secs // 60)} min"


def plan(rows: list[dict], now: datetime, *, grace_s: int, remind_h: int) -> list[dict]:
    """Pure: the alerts this tick should attempt — ``[{kind, dedup_key, message, payload, cooldown}]``.
    The sink's cooldown on `dedup_key` decides whether each one is actually sent."""
    out = []
    for r in rows:
        since = r["updated_at"]
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        age = (now - since).total_seconds()
        if age < grace_s:
            continue
        asked = r.get("asked") if isinstance(r.get("asked"), dict) else None
        node = (asked or {}).get("node_key") or "-"
        episode = f"{r['id']}:{r['status']}:{node}"
        title = str(r.get("title") or "A job")[:120]
        need = what_it_needs(r["status"], asked, str(r.get("error_summary") or "")[:160])
        payload = {"job_id": str(r["id"]), "status": r["status"], "node_key": node if node != "-" else None,
                   "title": f"Needs you: {title}"[:180], "href": f"/ui/#/job/{r['id']}"}
        out.append({"kind": KIND, "dedup_key": f"{KIND}:{episode}", "cooldown": EPISODE_COOLDOWN,
                    "message": need, "payload": payload})
        if remind_h and r["status"] in REMINDED and age >= remind_h * 3600:
            out.append({"kind": REMIND_KIND, "dedup_key": f"{REMIND_KIND}:{episode}",
                        "cooldown": max(60, remind_h * 3600 - 300),
                        "message": f"Still waiting {waited_for(since, now)} — {need}",
                        "payload": {**payload, "title": f"Still waiting: {title}"[:180]}})
    return out


async def tick(now: Optional[datetime] = None) -> dict[str, Any]:
    """One sweep. Never raises (a scheduler tick must not die)."""
    if not settings.needs_you_push_enabled:
        return {"skipped": "needs_you_push_enabled=false"}
    from app.observability import alerts
    now = now or datetime.now(timezone.utc)
    sent: list[str] = []
    try:
        async with async_session() as db:
            rows = [dict(r) for r in (await db.execute(text(
                "SELECT id, title, status, updated_at, error_summary, metadata->'awaiting_decision' AS asked "
                "FROM jobs WHERE status = ANY(:st) ORDER BY updated_at"), {"st": list(NEEDS_YOU)})).mappings()]
        for a in plan(rows, now, grace_s=settings.needs_you_grace_seconds, remind_h=settings.needs_you_remind_hours):
            res = await alerts.emit(kind=a["kind"], severity="warning", message=a["message"], payload=a["payload"],
                                    dedup_key=a["dedup_key"], cooldown_seconds=a["cooldown"])
            if res.get("emitted"):
                sent.append(a["dedup_key"])
    except Exception as exc:
        logger.error('event="needs_you_tick_failed" err=%r', exc)
        return {"error": repr(exc)}
    if sent:
        logger.info('event="needs_you_pushed" count=%d keys=%s', len(sent), ",".join(sent))
    return {"sent": sent}
