"""§17.2086 — a dependency that is late at boot is not a warning.

The host reboots three times a day (02/10/18 ET) and the orchestrator comes up
before its dependencies: Ollama runs on CPU in a separate stack and answers
``/api/tags`` slowly for a while after boot, and milvus-standalone needs its
etcd + minio first (compose gives it a 60 s ``start_period``). Live (server
engine, 2026-11-29 10:00 ET reboot) every boot logged ``ollama_connection_failed``,
``milvus_connection_failed``, ``cloud_role_tags: ollama unreachable`` and an ERROR
``Failed to get Milvus client`` — and then everything recovered on its own. A
warning that fires on every healthy boot teaches the operator to ignore it.

The lifespan keeps its short inline probe (``_STARTUP_PROBE_TIMEOUT_S``) so
/health is served promptly; a dependency that misses it is handed to
``wait_for_dependencies``, a background task that retries within a bounded
window (``settings.startup_dependency_wait_s``, measured from the inline probe):

- ready inside the window → ONE INFO line naming it and ``after_s``;
- still down when the window ends → ONE WARNING naming it, the window and the
  last error (``describe_exc``);
- the startup cloud-role-tag pull (§17.1623) runs once Ollama is ready instead
  of being skipped with a warning.

The lifespan cancels the task on shutdown (CancelledError is BaseException —
it propagates; nothing here swallows it).
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from app.utils.exc_text import describe_exc

logger = logging.getLogger("scaffold")

# One background attempt may take this long (the inline probe is capped at 2 s
# so the lifespan stays fast; a background attempt blocks nobody, and a CPU
# Ollama right after boot answers /api/tags in seconds, not milliseconds).
ATTEMPT_TIMEOUT_S: float = 10.0
# Pause between background attempts (a 300 s window is ~20-30 attempts).
RETRY_INTERVAL_S: float = 5.0


class StartupWindow:
    """While open, a first-use failure of this dependency elsewhere in the
    engine (an early request, a crash-resumed drain, the reaper's eager first
    sweep) is the boot race, not a fault: those sites log at INFO and the
    background wait's own ready / failed line reports the outcome. A monotonic
    deadline, so a wait that never closes it still expires."""

    def __init__(self) -> None:
        self._until = 0.0

    def open(self, seconds: float) -> None:
        self._until = time.monotonic() + seconds if seconds > 0 else 0.0

    def close(self) -> None:
        self._until = 0.0

    def is_open(self) -> bool:
        return time.monotonic() < self._until


OLLAMA_WINDOW = StartupWindow()
MILVUS_WINDOW = StartupWindow()


@dataclass
class Dependency:
    """One startup dependency the background task waits for.

    ``probe`` raises on not-ready and returns a short detail on ready (e.g.
    ``models_available=4``). ``ready_event`` / ``failed_event`` are the log
    event names (kept from the pre-§17.2086 inline probe, so a log search for
    ``ollama_connection_failed`` still finds the real failure). ``target`` names
    where it was looked for (URL, credentials masked). ``on_ready`` runs once
    after the ready line (the cloud-role-tag pull for Ollama)."""

    name: str
    probe: Callable[[], Awaitable[str]]
    ready_event: str
    failed_event: str
    target: str = ""
    on_ready: Callable[[], Awaitable[None]] | None = None
    last_error: str = field(default="", init=False)


def executor_probe(fn: Callable[[], object], detail: str = "") -> Callable[[], Awaitable[str]]:
    """An async probe around a BLOCKING call (pymilvus connect), run in the
    default executor. A timed-out attempt cannot stop its thread, so the next
    attempt waits on the SAME in-flight call instead of starting another one —
    a slow connect never piles up threads (and shutdown's executor join waits
    for at most one)."""
    inflight: list[asyncio.Future] = []

    async def _probe() -> str:
        if inflight and inflight[0].done():
            inflight.pop().result()  # a call that finished after its attempt timed out
            return detail
        if not inflight:
            inflight.append(asyncio.get_running_loop().run_in_executor(None, fn))
        fut = inflight[0]
        try:
            await asyncio.shield(fut)  # the attempt's timeout cancels the shield, not the call
        finally:
            if fut.done() and inflight and inflight[0] is fut:
                inflight.pop()
        return detail

    return _probe


def _where(dep: Dependency) -> str:
    return f"{dep.target} " if dep.target else ""


async def _ready(dep: Dependency, detail: str, started_at: float, *, hook: bool = True) -> None:
    """The one ready line, then the dependency's on_ready hook (fail-soft)."""
    logger.info("%s: %s%safter_s=%d", dep.ready_event, _where(dep),
                f"{detail} " if detail else "", round(time.monotonic() - started_at))
    if hook and dep.on_ready is not None:
        try:
            await dep.on_ready()
        except Exception as exc:
            logger.warning("%s_on_ready_failed: error=%s", dep.name, describe_exc(exc))


async def first_probe(dep: Dependency, *, started_at: float, timeout_s: float, window_s: float,
                      run_on_ready: bool = True) -> bool:
    """The short inline probe the lifespan awaits. Ready → the ready line (and
    on_ready unless ``run_on_ready`` is False — the lifespan runs Ollama's later,
    after the overrides replay). Not ready → an INFO line that the background
    wait takes over, or — with no window (``window_s`` 0) — the one WARNING."""
    try:
        detail = await asyncio.wait_for(dep.probe(), timeout=timeout_s)
    except Exception as exc:
        dep.last_error = describe_exc(exc)
        if window_s > 0:
            logger.info("%s_not_ready_at_startup: %swaiting_up_to_s=%d error=%s",
                        dep.name, _where(dep), round(window_s), dep.last_error)
        else:
            logger.warning("%s: %serror=%s", dep.failed_event, _where(dep), dep.last_error)
        return False
    await _ready(dep, detail, started_at, hook=run_on_ready)
    return True


async def wait_for_dependency(dep: Dependency, *, started_at: float, window_s: float) -> bool:
    """Retry ``dep.probe`` until it answers or ``window_s`` (from ``started_at``,
    monotonic) has passed. Logs exactly one line: INFO on ready, WARNING at the
    end of the window. Returns whether it became ready."""
    deadline = started_at + window_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            detail = await asyncio.wait_for(dep.probe(), timeout=min(ATTEMPT_TIMEOUT_S, remaining))
        except Exception as exc:  # CancelledError (shutdown) is BaseException — propagates
            dep.last_error = describe_exc(exc)
        else:
            await _ready(dep, detail, started_at)
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(RETRY_INTERVAL_S, remaining))
    logger.warning("%s: %swindow_s=%d error=%s", dep.failed_event, _where(dep),
                   round(window_s), dep.last_error or "<no attempt finished>")
    return False


async def wait_for_dependencies(deps: list[Dependency], *, started_at: float, window_s: float) -> dict[str, bool]:
    """Wait for every dependency concurrently; {name: became_ready}."""
    results = await asyncio.gather(
        *(wait_for_dependency(d, started_at=started_at, window_s=window_s) for d in deps))
    return {d.name: ok for d, ok in zip(deps, results, strict=True)}


def start_dependency_wait(deps: list[Dependency], *, started_at: float,
                          window_s: float) -> "asyncio.Task[dict[str, bool]] | None":
    """The background task, or None when there is nothing to wait for."""
    if not deps:
        return None
    return asyncio.create_task(
        wait_for_dependencies(deps, started_at=started_at, window_s=window_s),
        name="startup_dependency_wait")


async def stop_dependency_wait(task: "asyncio.Task | None") -> None:
    """Shutdown: cancel the wait and let it unwind (same shape as the §17.1036
    advance-resume stop in the lifespan)."""
    if task is None:
        return
    from app.utils.best_effort import reap_task   # §17.3290 — an error it died of is logged, not dropped
    await reap_task(task, where="dependency_wait", log=logger)
