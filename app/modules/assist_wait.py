"""§17.2199 — how long a turn usually takes, from the turns the engine has already run.

The Follow view's status line warned "if this keeps up, press ■ Stop and resend" with no idea what a
normal turn costs. Measured on assist_turn_runs.timings (2026-12-05, 69 timed runs): wall time p50 45 s,
p90 105 s, and it depends on what the turn does — a walkthrough ~31 s, a paste (submit) ~53 s, a fix
~61 s, a state check ~2 min. Telling the operator "usually about a minute for a paste" is what lets them
wait for a healthy turn instead of killing it.

A run is keyed by what the client can know while it waits: the router's ``action`` (the
``assist_turn_routed`` frame, kept in ``timings.annotations.action``) for a typed message or paste, else
the command that started it (``guide`` / ``verify_state``, the first segment of the done frame's
``handled``). ``message`` pools every routed run: what a message takes before the router has spoken.

Pure: the query lives in the router (read-only, fail-soft); this only folds rows.
"""
from __future__ import annotations

from typing import Iterable, Optional

#: fewer runs than this and a median is an anecdote — the key is left out (the client falls back)
MIN_RUNS = 3
#: the overall p50 measured 2026-12-05, used when the engine has too few timed runs of its own
DEFAULT_MS = 45000


def run_key(timings: Optional[dict], handled: Optional[str]) -> str:
    """What this run was, in the vocabulary the client can see while it waits."""
    ann = (timings or {}).get("annotations") or {}
    action = ann.get("action") if isinstance(ann, dict) else None
    if isinstance(action, str) and action.strip():
        return action.strip()
    return (handled or "").split("+", 1)[0].strip()


def _p50(xs: list[int]) -> int:
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) // 2


def expected_wait(rows: Iterable[tuple[Optional[dict], Optional[str]]]) -> dict:
    """``rows`` = (timings, handled) per finished run. Returns
    ``{"p50_ms": {key: ms}, "runs": {key: n}, "default_ms": ms, "source": "measured" | "default"}``.
    ``default_ms`` is the p50 over every run when there are enough, else :data:`DEFAULT_MS`."""
    by: dict[str, list[int]] = {}
    every: list[int] = []
    routed: list[int] = []
    for timings, handled in rows:
        try:
            ms = int((timings or {}).get("total_ms") or 0)
        except (TypeError, ValueError):
            continue
        if ms <= 0:
            continue
        key = run_key(timings, handled)
        every.append(ms)
        if key:
            by.setdefault(key, []).append(ms)
        ann = (timings or {}).get("annotations") or {}
        if isinstance(ann, dict) and ann.get("action"):
            routed.append(ms)
    if routed:
        by.setdefault("message", []).extend(routed)
    p50 = {k: _p50(v) for k, v in by.items() if len(v) >= MIN_RUNS}
    measured = len(every) >= MIN_RUNS
    return {
        "p50_ms": p50,
        "runs": {k: len(v) for k, v in by.items() if k in p50},
        "default_ms": _p50(every) if measured else DEFAULT_MS,
        "source": "measured" if measured else "default",
    }


def default() -> dict:
    """The fail-soft answer when the runs cannot be read."""
    return {"p50_ms": {}, "runs": {}, "default_ms": DEFAULT_MS, "source": "default"}
