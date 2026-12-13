"""§17.2796 — what the end of a run stream means, said once for every client.

``POST /execute/all`` and ``POST /jobs/{id}/resume`` stream a run. The run ends
on ONE of the frames in ``RUN_TERMINAL_EVENTS`` (``app/sse_events.py`` names
them; ``app/modules/execution_agent.py`` emits them), or the stream simply
closes (a runner-unreachable ``warning``, a dropped connection). Before this
module the CLI knew two of the eight endings and printed ``status=unknown`` for
a run parked on a decision, and the OWUI pipeline printed "All steps
completed" for every ending it did not recognise. ``describe_run_end`` maps an
ending (and, when the client could read it, the job's real ``job_status`` from
``/exec/status``) to one state + headline + next step. The job's status wins
over the frame: a run is called completed only when the job says so.

This file is vendored byte-equal to ``pipelines/_vendor/_run_outcome.py``
(``make sync-run-outcome`` / ``make check-run-outcome``) because the OWUI
pipelines container does not ship the SDK. Keep it dependency-free.
"""
from __future__ import annotations

from typing import Any

# Every frame after which the engine sends nothing more for this run.
RUN_TERMINAL_EVENTS = frozenset({
    "pipeline_complete",   # all steps done; the job is completed
    "done",                # legacy completion name some streams still send
    "execution_failed",    # the executor crashed
    "error",               # the job stopped being executable (cancelled/failed/gone)
    "blocked",             # nothing claimable and not all done
    "budget_exhausted",    # §17.777 the job's cost cap; the job is already failed
    "awaiting_assist",     # §17.624 hands-on plan parked for Assist Mode
    "awaiting_decision",   # §17.1184/§17.1186 the run stopped to ask the operator
})

# state, headline, CLI next step, chat next step ({job} is filled in)
_BY_EVENT: dict[str, tuple[str, str, str, str]] = {
    "pipeline_complete": ("completed", "All steps completed.",
                          "scaffold jobs status {job}", "/results {job}"),
    "done": ("completed", "All steps completed.",
             "scaffold jobs status {job}", "/results {job}"),
    "awaiting_decision": ("waiting", "The run stopped to ask you a decision — nothing more runs until you answer.",
                          "scaffold jobs status {job}    # the question and how to answer it",
                          "/results {job}"),
    "awaiting_assist": ("waiting", "This plan is hands-on: the job is parked for Assist Mode, not executed.",
                        "scaffold assist start {job}", "/assist start {job}"),
    "budget_exhausted": ("failed", "The job's cost budget ran out; it stopped before the next step.",
                         "scaffold jobs status {job}", "/results {job}"),
    "execution_failed": ("failed", "Execution failed.", "scaffold logs {job}", "/results {job}"),
    "error": ("failed", "The run stopped on an error.", "scaffold logs {job}", "/results {job}"),
    "blocked": ("blocked", "The run is blocked — some steps cannot start.",
                "scaffold logs {job}", "/results {job}"),
}

# The job's own status (``/exec/status`` → ``job_status``) → the ending it means.
_BY_JOB_STATUS: dict[str, str] = {
    "completed": "pipeline_complete",
    "awaiting_decision": "awaiting_decision",
    "awaiting_assist": "awaiting_assist",
    "failed": "execution_failed",
    "blocked": "blocked",
}

# Job statuses in which the run is still going on the server.
_STILL_RUNNING = frozenset({"executing", "running", "planning", "assisted_executing", "assisted_running"})


def job_status_of(status_body: Any) -> str | None:
    """§17.2805 — the job's status from a ``GET /exec/status/{job_id}`` body.

    That route's top level carries ``job_status`` (``status`` exists only on
    each node), so a consumer reading ``status`` saw ``?`` for every job —
    ``/assist done`` warned "Session is terminal but job is still ?" on every
    finished session. Every /exec/status consumer reads it through here."""
    if not isinstance(status_body, dict):
        return None
    value = status_body.get("job_status")
    return str(value) if value else None


def _detail(event: str, data: Any) -> str:
    d = data if isinstance(data, dict) else {}
    if event == "awaiting_decision":
        return str(d.get("question") or d.get("title") or "").strip()
    if event == "awaiting_assist":
        n, total = d.get("hands_on_nodes"), d.get("total_nodes")
        return f"{n} of {total} steps are yours to carry out." if n is not None and total else ""
    if event == "pipeline_complete":
        passed, total = d.get("passed"), d.get("total_nodes") or d.get("total")
        return f"{passed}/{total} steps passed." if passed is not None and total else ""
    return str(d.get("message") or d.get("error") or d.get("detail") or d.get("reason") or "").strip()


def describe_run_end(event: str | None, data: Any = None, *, job_id: str = "",
                     job_status: str | None = None) -> dict[str, Any]:
    """Return ``{state, event, headline, detail, cli_hint, chat_hint, completed}``.

    ``event`` is the last terminal frame the client saw (None when the stream
    closed without one). ``job_status`` is the job's status read afterwards
    (None when it could not be read). ``state`` is one of ``completed``,
    ``waiting``, ``failed``, ``blocked``, ``cancelled``, ``running`` or
    ``unknown``; ``completed`` is True only for ``completed``."""
    status = (job_status or "").strip() or None
    ev = event if event in RUN_TERMINAL_EVENTS else None
    if status in _BY_JOB_STATUS:
        status_ev = _BY_JOB_STATUS[status]
        # the job's status wins; keep the frame's payload when it says the same thing
        if ev is None or _BY_EVENT[ev][0] != _BY_EVENT[status_ev][0]:
            ev, data = status_ev, (data if ev == status_ev else None)
    job = job_id or "<job_id>"
    if ev is None or (status is not None and status not in _BY_JOB_STATUS):
        if status == "cancelled":
            return {"state": "cancelled", "event": event, "headline": "The job was cancelled.",
                    "detail": "", "cli_hint": f"scaffold jobs status {job}", "chat_hint": f"/results {job}",
                    "completed": False}
        if status in _STILL_RUNNING:
            return {"state": "running", "event": event,
                    "headline": f"The run is still going on the server (status {status}).",
                    "detail": "", "cli_hint": f"scaffold jobs status {job}", "chat_hint": f"/results {job}",
                    "completed": False}
        why = (f"the job's status is {status}" if status else "the job's status could not be read")
        return {"state": "unknown", "event": event,
                "headline": f"The run stream ended without a final result — {why}.",
                "detail": _detail(event, data) if event else "",
                "cli_hint": f"scaffold jobs status {job}", "chat_hint": f"/results {job}", "completed": False}
    state, headline, cli_hint, chat_hint = _BY_EVENT[ev]
    return {"state": state, "event": ev, "headline": headline, "detail": _detail(ev, data),
            "cli_hint": cli_hint.format(job=job), "chat_hint": chat_hint.format(job=job),
            "completed": state == "completed"}
