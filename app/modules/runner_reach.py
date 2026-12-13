"""§17.2313 — does the engine actually reach its runner? Asked, not assumed.

Live, 2026-12-12: the console's Machines page and Home tile both said "Connected" for a week while the host
runner answered every request ``401 {"error":"bad token"}`` -- the engine's copy of its token had been
overwritten on 12-05. "Connected" was computed from the registry row and a feature flag, with no call to the
machine; the Machines page did probe on open and then printed "connected as pve-runner" over the answer. The
server redeploy, the reboot-clock check, the Systems page, auto-run and keep-checking all failed meanwhile, each
saying only "could not be read", and nothing told the operator.

So: one cached answer to "does it answer, with this token?" -- the same probe the Test button runs
(`engine_setup.diagnose_runner_path`) -- read by every surface that says connected, refreshed by a sweep that
pushes ONE alert when the runner starts refusing the engine and one when it answers again.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text

from app.config import settings

logger = logging.getLogger("scaffold")

DOWN = "runner.down"
RECOVERED = "runner.recovered"
#: the probe's classes -> what the operator is told. §17.2767 (review-1212 clients3-25) — only "ok" is ok:
#: `stale_helper` used to map to "ok", so after the Machines page reloaded its line read "connected — …
#: answered" and the probe's "an older helper is running there" diagnosis was gone. A class with no entry
#: here is "error" (fail closed). The SPA's twin is vocab.REACH_STATES (tests/ui/reach_states.test.mjs).
STATES = {
    "ok": "ok",
    "stale_helper": "stale_helper",
    "not_runner": "not_runner",
    "token": "token_rejected",
    "port_closed": "unreachable", "port_filtered": "unreachable", "host_down": "unreachable",
}
#: states in which the runner ANSWERED the engine (an older helper still runs commands): no "down" alert,
#: and a DOWN episode ends with RECOVERED. They are still not "ok" on any surface.
ANSWERING = frozenset({"ok", "stale_helper"})
LABELS = {
    "ok": "Connected",
    "stale_helper": "Older helper",
    "not_runner": "Not the runner",
    "token_rejected": "Token rejected",
    "unreachable": "Unreachable",
    "error": "Not answering",
    "checking": "Checking…",
    "paused": "Paused",
    "unregistered": "Not set up",
}
#: how long a page waits for a check before showing the last answer (the probe of a down host takes ~8 s)
WAIT_S = 6.0

_cache: dict[str, dict[str, Any]] = {}          # fingerprint -> last answer
_inflight: dict[str, asyncio.Task] = {}
_bad_since: dict[str, float] = {}               # runner name -> monotonic of the first bad answer this episode
_last_sent: dict[str, str] = {}                 # runner name -> DOWN | RECOVERED (fallback when no alert store)


def fingerprint(spec: Any) -> str:
    """What a check's answer depends on: the endpoint and the token. A new token is a new question."""
    raw = json.dumps([getattr(spec, "name", None), getattr(spec, "endpoint", None),
                      sorted((getattr(spec, "headers", None) or {}).items())], default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def state_of(diag_class: Optional[str]) -> str:
    return STATES.get(diag_class or "", "error")


def summary(rec: Optional[dict], *, registered: bool, paused: bool) -> dict:
    """Pure: the ``reach`` block a surface shows. ``connected`` is earned: only a check that answered."""
    if not registered:
        return {"state": "unregistered", "label": LABELS["unregistered"], "detail": "", "checked_at": None, "ok": False}
    if paused:
        return {"state": "paused", "label": LABELS["paused"], "detail": "", "checked_at": None, "ok": False}
    if not rec:
        return {"state": "checking", "label": LABELS["checking"], "detail": "", "checked_at": None, "ok": False}
    st = rec.get("state") or "error"
    return {"state": st, "label": LABELS.get(st, st), "detail": rec.get("detail") or "",
            "class": rec.get("class"), "checked_at": rec.get("checked_at"), "ok": st == "ok"}


async def check(spec: Any) -> dict:
    """Ask the runner now; store and return ``{state, detail, class, checked_at}``. Never raises."""
    from app.modules import engine_setup as _es
    try:
        diag = await _es.diagnose_runner_path(spec)
        cls, detail = diag.get("class"), diag.get("detail") or ""
    except Exception as exc:                          # noqa: BLE001 — a status read must not fail the page
        cls, detail = "unknown", f"the check itself failed: {exc!r}"[:300]
    return record(spec, cls, detail)


def record(spec: Any, diag_class: Optional[str], detail: str = "") -> dict:
    """Store one probe's answer (the Test button's probe lands here too, so the page and the button agree)."""
    rec = {"state": state_of(diag_class), "class": diag_class, "detail": detail,
           "checked_at": datetime.now(timezone.utc).isoformat(), "at": time.monotonic()}
    _cache[fingerprint(spec)] = rec
    return rec


async def current(spec: Any, *, max_age: Optional[float] = None) -> Optional[dict]:
    """The last answer when it is fresh; otherwise ask (one check shared by concurrent callers), waiting at most
    ``WAIT_S`` before returning the previous answer (or None) while the check finishes in the background."""
    max_age = settings.runner_reach_max_age_seconds if max_age is None else max_age
    fp = fingerprint(spec)
    rec = _cache.get(fp)
    if rec and time.monotonic() - rec["at"] < max_age:
        return rec
    task = _inflight.get(fp)
    if task is None or task.done():
        task = asyncio.ensure_future(check(spec))
        _inflight[fp] = task
        task.add_done_callback(lambda t, fp=fp: _inflight.pop(fp, None) if _inflight.get(fp) is t else None)
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=WAIT_S)
    except asyncio.TimeoutError:
        return rec


async def reach_for(db) -> dict:
    """The ``reach`` block for the registered runner (paused and unregistered included)."""
    from app.modules import assist_local_runner as _lr
    try:
        spec = await _lr.runner_spec(db, include_disabled=True)
    except Exception as exc:                          # noqa: BLE001
        logger.warning("runner_reach_lookup_failed err=%r", exc)
        spec = None
    if spec is None:
        return summary(None, registered=False, paused=False)
    if not getattr(spec, "enabled", True):
        return summary(None, registered=True, paused=True)
    return summary(await current(spec), registered=True, paused=False)


def forget(spec: Any = None) -> None:
    """Drop stored answers (all, or one spec's): the runner was re-pointed, re-tokened or paused."""
    if spec is None:
        _cache.clear()
    else:
        _cache.pop(fingerprint(spec), None)


def decide(state: str, last_kind: Optional[str], bad_for_s: float, grace_s: float) -> Optional[str]:
    """Pure: which alert, if any, this answer calls for.

    One DOWN per episode and one RECOVERED after it. A rejected token is not transient -- it alerts at once;
    an unreachable host waits out ``grace_s`` (the host reboots on a schedule and is back within minutes)."""
    if state in ANSWERING:
        return RECOVERED if last_kind == DOWN else None
    if last_kind == DOWN:
        return None
    if state == "token_rejected" or bad_for_s >= grace_s:
        return DOWN
    return None


def alert_message(name: str, state: str, detail: str) -> tuple[str, str]:
    """Pure: (title, message) for a DOWN alert."""
    if state == "token_rejected":
        return ("Runner refuses the engine",
                f"{name} rejected the engine's token, so nothing can run on that machine (checks, approved steps, "
                f"redeploys). Paste the runner's token in Settings → Machines. {detail}".strip())
    return (f"Runner {LABELS.get(state, state).lower()}",
            f"The engine cannot reach {name}, so nothing can run on that machine. {detail}".strip())


async def _last_kind(db, name: str) -> Optional[str]:
    try:
        row = (await db.execute(text(
            "SELECT kind FROM system_alerts WHERE kind = ANY(:k) AND payload->>'runner' = :n "
            "ORDER BY created_at DESC LIMIT 1"), {"k": [DOWN, RECOVERED], "n": name})).first()
        if row:
            return row[0]
    except Exception as exc:                          # noqa: BLE001 — fall back to this process's memory
        logger.debug("runner_reach_last_kind_failed err=%r", exc)
        await db.rollback()
    return _last_sent.get(name)


async def tick() -> dict[str, Any]:
    """One sweep: ask the runner, alert on a change. Never raises (a scheduler tick must not die)."""
    if not settings.runner_reach_alerts_enabled:
        return {"skipped": "runner_reach_alerts_enabled=false"}
    from app.database import async_session
    from app.modules import assist_local_runner as _lr
    from app.observability import alerts
    try:
        async with async_session() as db:
            spec = await _lr.runner_spec(db)          # None when unregistered or paused: nothing to watch
            if spec is None:
                return {"skipped": "no runner in use"}
            name = spec.name
            rec = await check(spec)
            if rec["state"] in ANSWERING:
                _bad_since.pop(name, None)
                bad_for = 0.0
            else:
                bad_for = time.monotonic() - _bad_since.setdefault(name, time.monotonic())
            last = await _last_kind(db, name)
        act = decide(rec["state"], last, bad_for, settings.runner_reach_grace_seconds)
        if act is None:
            return {"state": rec["state"], "sent": None}
        if act == DOWN:
            title, msg = alert_message(name, rec["state"], rec["detail"])
            sev = "critical" if rec["state"] == "token_rejected" else "warning"
        else:
            title, msg, sev = "Runner answering again", f"{name} answers the engine again.", "info"
        res = await alerts.emit(kind=act, severity=sev, message=msg,
                                payload={"runner": name, "state": rec["state"], "title": title,
                                         "href": "#/settings/machines"},
                                dedup_key=f"runner:{name}:{act}:{rec['checked_at']}", cooldown_seconds=0)
        if res.get("emitted"):
            _last_sent[name] = act
        logger.warning('event="runner_reach_alert" runner=%s kind=%s state=%s emitted=%s',
                       name, act, rec["state"], bool(res.get("emitted")))
        return {"state": rec["state"], "sent": act if res.get("emitted") else None}
    except Exception as exc:                          # noqa: BLE001
        logger.error('event="runner_reach_tick_failed" err=%r', exc)
        return {"error": repr(exc)}
