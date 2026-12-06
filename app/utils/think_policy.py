"""§17.1111 (Phase 1 ledger L-3) — adaptive think-off for budget-starving models.

A reasoning model's ``num_predict`` is a SHARED thinking+content budget. The
ledger measured ``deepseek-v4-pro:cloud`` (model_general) landing EXACTLY on
its budget in 13 % of calls (1024/2048/2500/3000/8192 — every caller's cap)
with nothing usable back: ``done_reason='length'``, empty or truncated
content. Each such draw is 10–25 s of wall time for nothing. The §17.1053
tool-call rescue and the §17.876 generate/chat rescue already switch to
``think=False`` — but only AFTER a starved draw, on that one call, so every
call pays the wasted draw again. 116 capped calls on 2026-09-18 alone.

This module remembers. ``note_starved_draw(model)`` records the event;
``think_default(model)`` answers ``False`` once the call site has starved
``settings.think_off_after_starved_draws`` times inside
``settings.think_off_window_minutes``, and ``None`` (model default) otherwise.
Callers that pass an explicit ``think`` are never overridden; the policy fills
in only when the caller left it to the model. The window decays, so a site
that stops starving (a tuning change, a different model behind the role) gets
its chain-of-thought back without a restart.

§17.2236 — the memory is per CALL SITE: the key is ``(call_kind, model)``, the
call_kind being ``cost_tracking.resolve_call_kind()`` — the same resolver the
call log uses, so a policy key and a call-log row name a call site the same
way. And it outlives a restart: every draw is a row in ``llm_call_logs`` with
``starved`` / ``done_reason`` (§17.2238); ``hydrate()`` reads the window's rows
back once per process. Before, one site's starvation turned thinking off at
every site of that model, and a restart (or the 60-minute window) forgot it.

§17.2237 — the same memory for a reply CUT at its budget with content:
``note_cut_draw`` / ``budget_for``. A site whose structured or whole replies
keep being cut draws its first draw at the §17.1986 redraw budget, instead of
paying a cut draw before every redraw.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any

from app.config import settings

logger = logging.getLogger("scaffold.think_policy")

_LOCK = threading.Lock()
Key = tuple[str, str]                 # (call_kind or "", model)
_STARVED: dict[Key, deque[float]] = {}
_FLIPPED: dict[Key, float] = {}       # key → when think-off first took effect
_CUT: dict[Key, deque[float]] = {}
_RAISED: set[Key] = set()             # keys whose first draw is currently raised
_HYDRATED = False                     # §17.2236 — the call log's window has been read back


def _threshold() -> int:
    return max(1, int(getattr(settings, "think_off_after_starved_draws", 2) or 2))


def _cut_threshold() -> int:
    return max(1, int(getattr(settings, "cut_budget_after_cut_draws", 2) or 2))


def _window_s() -> float:
    return max(60.0, float(getattr(settings, "think_off_window_minutes", 1440) or 1440) * 60.0)


def _prune(store: dict[Key, deque[float]], key: Key, now: float) -> deque[float]:
    q = store.setdefault(key, deque())
    cutoff = now - _window_s()
    while q and q[0] < cutoff:
        q.popleft()
    return q


def _key(model: str) -> Key:
    """The call site: the calling code's call_kind (the call log's own resolver) and the model."""
    try:
        from app.utils.cost_tracking import resolve_call_kind
        kind = resolve_call_kind() or ""
    except Exception:
        kind = ""
    return (kind, model.strip())


def _label(key: Key) -> str:
    kind, model = key
    return f"{model} @ {kind}" if kind else model


def enabled() -> bool:
    return bool(getattr(settings, "think_off_adaptive_enabled", True))


def cut_enabled() -> bool:
    return bool(getattr(settings, "cut_budget_adaptive_enabled", True))


def note_starved_draw(model: str | None, *, where: str = "", budget: int | None = None) -> bool:
    """Record one starved draw for ``model`` at the calling site. Returns True when this event is
    the one that flips the site to think-off."""
    if not enabled() or not (model or "").strip():
        return False
    key = _key(model or "")
    now = time.time()
    with _LOCK:
        q = _prune(_STARVED, key, now)
        q.append(now)
        n = len(q)
        flipped_now = n >= _threshold() and key not in _FLIPPED
        if flipped_now:
            _FLIPPED[key] = now
    if flipped_now:
        logger.warning(
            "think_policy_flipped: model=%s call_kind=%s think=False starved_draws=%d window_min=%d "
            "where=%s budget=%s (§17.1111/§17.2236 — reasoning was eating the budget at this call site; "
            "its callers that leave think unset now get think=False on the FIRST draw)",
            key[1], key[0] or "-", n, int(_window_s() // 60), where or "-",
            budget if budget is not None else "-",
        )
    else:
        logger.info("think_policy_starved_draw: model=%s call_kind=%s count=%d/%d where=%s budget=%s",
                    key[1], key[0] or "-", n, _threshold(), where or "-",
                    budget if budget is not None else "-")
    return flipped_now


def think_default(model: str | None) -> bool | None:
    """``False`` while the calling site of ``model`` is inside its think-off window, else ``None``."""
    if not enabled() or not (model or "").strip():
        return None
    key = _key(model or "")
    now = time.time()
    with _LOCK:
        q = _prune(_STARVED, key, now)
        if len(q) >= _threshold():
            return False
        if key in _FLIPPED:
            # the window drained — give the chain-of-thought back, say so once
            del _FLIPPED[key]
            restored = True
        else:
            restored = False
    if restored:
        logger.info("think_policy_restored: model=%s call_kind=%s (no starved draws in the last %d min)",
                    key[1], key[0] or "-", int(_window_s() // 60))
    return None


def resolve(model: str | None, think: bool | None) -> bool | None:
    """The value to send: the caller's explicit choice wins; ``None`` asks the
    policy."""
    return think if think is not None else think_default(model)


def note_cut_draw(model: str | None, *, where: str = "", budget: int | None = None) -> None:
    """§17.2237 — record one reply of ``model`` at the calling site that stopped at its budget with content."""
    if not cut_enabled() or not (model or "").strip():
        return
    key = _key(model or "")
    now = time.time()
    with _LOCK:
        n = len(_prune(_CUT, key, now)) + 1
        _CUT[key].append(now)
    logger.info("cut_budget_cut_draw: model=%s call_kind=%s count=%d/%d where=%s budget=%s",
                key[1], key[0] or "-", n, _cut_threshold(), where or "-",
                budget if budget is not None else "-")


def budget_for(model: str | None, budget: int) -> int:
    """§17.2237 — the first-draw budget for a structured / whole reply at the calling site: the caller's, or the
    §17.1986 redraw budget while this site's replies keep being cut (``cut_budget_after_cut_draws`` inside the
    window). Never lowers a budget; never above ``cut_reply_redraw_max_tokens``."""
    if not cut_enabled() or not (model or "").strip() or not budget:
        return budget
    key = _key(model or "")
    now = time.time()
    with _LOCK:
        n = len(_prune(_CUT, key, now))
        raise_it = n >= _cut_threshold()
        first = raise_it and key not in _RAISED
        if raise_it:
            _RAISED.add(key)
        else:
            _RAISED.discard(key)
    if not raise_it:
        return budget
    from app.utils import cut_reply
    bigger = cut_reply.redraw_budget(budget, budget, int(getattr(settings, "cut_reply_redraw_max_tokens", 16384)))
    if first and bigger > budget:
        logger.warning(
            "cut_budget_raised: model=%s call_kind=%s budget=%d->%d cut_draws=%d window_min=%d (§17.2237 — this "
            "call site's replies keep stopping at their budget; the first draw now gets the redraw budget)",
            key[1], key[0] or "-", budget, bigger, n, int(_window_s() // 60),
        )
    return bigger


async def hydrate() -> None:
    """§17.2236 — read the window's starved and cut draws back from ``llm_call_logs``, once per process, so a
    restart does not forget a call site's policy. Fail-soft: a missing table or column leaves the in-memory policy
    as it is (empty), and it is not retried."""
    global _HYDRATED
    if _HYDRATED or not (enabled() or cut_enabled()):
        return
    _HYDRATED = True
    try:
        from sqlalchemy import text as _text
        from app.database import async_session
        async with async_session() as db:
            rows = (await db.execute(_text(
                "SELECT COALESCE(call_kind, ''), model, EXTRACT(EPOCH FROM created_at)::float8, starved "
                "FROM llm_call_logs "
                "WHERE created_at > now() - make_interval(secs => :w) "
                "  AND (starved OR done_reason IN ('length', 'max_tokens')) "
                "ORDER BY created_at"
            ), {"w": _window_s()})).all()
    except Exception as exc:
        logger.info("think_policy_hydrate_skipped: %s", str(exc)[:200])
        return
    load(rows)


def load(rows: Any) -> None:
    """Fold ``(call_kind, model, epoch_seconds, starved)`` rows into the policy (``hydrate``'s reader)."""
    n_starved = n_cut = 0
    now = time.time()
    with _LOCK:
        for kind, model, ts, starved in rows:
            if not (model or "").strip():
                continue
            key = ((kind or "").strip(), model.strip())
            if starved:
                _prune(_STARVED, key, now).append(float(ts))
                n_starved += 1
            else:
                _prune(_CUT, key, now).append(float(ts))
                n_cut += 1
        for store in (_STARVED, _CUT):
            for k in list(store):
                store[k] = deque(sorted(store[k]))
        flipped = [k for k, q in _STARVED.items() if len(_prune(_STARVED, k, now)) >= _threshold()]
        for k in flipped:
            _FLIPPED.setdefault(k, now)
    if n_starved or n_cut:
        logger.info("think_policy_hydrated: starved_draws=%d cut_draws=%d think_off_sites=%s",
                    n_starved, n_cut, ",".join(_label(k) for k in flipped) or "-")


def is_starved(resp: Any) -> bool:
    """A draw that hit the token limit and came back with nothing usable — no
    tool call, empty content — OR (§17.877) truncated content with a
    non-empty ``thinking`` field (reasoning ran past the budget). Defensive on
    every field; never raises."""
    try:
        raw = getattr(resp, "raw", None) or {}
        if not isinstance(raw, dict) or raw.get("done_reason") != "length":
            return False
        msg = raw.get("message") or {}
        parsed = getattr(resp, "tool_calls", None)
        if msg.get("tool_calls") or (isinstance(parsed, list) and parsed):
            return False                      # §17.2236 — a call read out of the text is a usable reply too
        content = (msg.get("content") or "") or (getattr(resp, "text", "") or "")
        if not str(content).strip():
            return True
        thinking = raw.get("thinking") or msg.get("thinking") or ""
        return bool(str(thinking).strip())
    except Exception:
        return False


def state() -> dict[str, Any]:
    """Snapshot for logs/health: call sites currently forced to think=False or a raised first budget."""
    now = time.time()
    with _LOCK:
        out: dict[str, Any] = {}
        for k in list(_STARVED):
            q = _prune(_STARVED, k, now)
            if q:
                out[_label(k)] = {"starved_draws": len(q), "think_off": len(q) >= _threshold()}
        for k in list(_CUT):
            q = _prune(_CUT, k, now)
            if q:
                out.setdefault(_label(k), {}).update(
                    {"cut_draws": len(q), "budget_raised": len(q) >= _cut_threshold()})
    return {"enabled": enabled(), "threshold": _threshold(),
            "window_minutes": int(_window_s() // 60), "models": out}


def reset(*, hydrated: bool = True) -> None:
    """Test hook. ``hydrated=True`` (the default) keeps a test's policy in memory only: the process never reads
    the call log back unless a test asks for it."""
    global _HYDRATED
    with _LOCK:
        _STARVED.clear()
        _FLIPPED.clear()
        _CUT.clear()
        _RAISED.clear()
        _HYDRATED = hydrated
