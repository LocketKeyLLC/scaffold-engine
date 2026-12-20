"""§17.3290 — one place a swallowed exception is still SAID.

ruff S110/S112 found ~116 ``try/except: pass|continue`` sites in app/ and pipelines/. Most guard work nothing
depends on (a metric, a socket close, a progress line); some hid real failures — a safety screen that read an
error as "safe", a task that died with an error while being reaped, a replay write that never happened, a submit
step that failed with no line anywhere. The rule this repo learned the hard way ("a swallowed error is the stuck",
"fail-soft hides the first-run defect") is that a failure may be absorbed but never made invisible.

- ``best_effort(event, level=...)`` — a ``with`` block whose ``Exception`` is absorbed and logged (DEBUG by default,
  WARNING where the fallback is something an operator or a later step relies on). ``CancelledError`` and other
  ``BaseException``s are NOT caught: a cancel always propagates.
- ``note_swallowed(event, exc, ...)`` — the same line, for an ``except`` clause that must ``continue`` or return.
- ``rollback_quietly(db, where=...)`` — the rollback in an error handler (the handler already logged the real
  failure; a dead connection's rollback raising is said at DEBUG).
- ``reap_task(task, where=...)`` — cancel a task (if still running) and await it: its own cancellation is expected,
  an exception it died of is logged at WARNING instead of disappearing.

The text logged is ``describe_exc`` (type + message, URL credentials masked) run through the engine's secret
redactor and cut to 300 characters — never the raw payload. Deliberately free of engine imports beyond those two
leaf helpers, so host-side static tests can import the modules that use it.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterator

_LOG = logging.getLogger("scaffold")
_MAX_ERR = 300


def _redacted(text: str) -> str:
    try:
        from app.modules.redaction import redact_secrets
        return redact_secrets(text)[0]
    except Exception:  # noqa: BLE001 — a redactor failure logs nothing rather than the raw text
        return "<unloggable>"


def _err_text(exc: BaseException) -> str:
    try:
        from app.utils.exc_text import describe_exc
        text = describe_exc(exc)
    except Exception:  # noqa: BLE001 — describing a failure must never raise
        text = type(exc).__name__
    try:
        from app.modules.redaction import redact_secrets
        text = redact_secrets(text)[0]
    except Exception:  # noqa: BLE001 — the type name alone is safe to log
        text = type(exc).__name__
    return text[:_MAX_ERR]


def note_swallowed(event: str, exc: BaseException, *, level: int = logging.DEBUG,
                   log: logging.Logger | None = None, **fields: object) -> None:
    """Log one absorbed exception: ``event="<event>" k=v … error=<Type: message>``."""
    lg = log or _LOG
    if not lg.isEnabledFor(level):
        return
    extra = _redacted("".join(f" {k}={v!r}" for k, v in fields.items()))   # fields are redacted like the error
    lg.log(level, 'event="%s"%s error=%s', event, extra, _err_text(exc))


@contextlib.contextmanager
def best_effort(event: str, *, level: int = logging.DEBUG, log: logging.Logger | None = None,
                **fields: object) -> Iterator[None]:
    """``with best_effort("x_failed"):`` — the block's ``Exception`` is absorbed and logged at ``level``."""
    try:
        yield
    except Exception as exc:
        note_swallowed(event, exc, level=level, log=log, **fields)


async def rollback_quietly(db, *, where: str, log: logging.Logger | None = None) -> None:
    """Roll back after a failure the caller already logged; a rollback that itself fails is said at DEBUG."""
    try:
        await db.rollback()
    except Exception as exc:
        note_swallowed("rollback_failed", exc, where=where, log=log)


async def reap_task(task: asyncio.Task | None, *, where: str, level: int = logging.WARNING,
                    log: logging.Logger | None = None) -> None:
    """Cancel ``task`` if it is still running, then await it. The task's own cancellation is the expected outcome
    and is absorbed (as every call site did before); an exception the task died of is logged at ``level``."""
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        # the outcome this asked for — unless the CALLER is being cancelled too: that cancel must go on up
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
    except Exception as exc:
        note_swallowed("reaped_task_failed", exc, level=level, log=log, where=where)
