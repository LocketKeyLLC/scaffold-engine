"""§17.868 — the server-side assist turn loop.

One night of live operator testing (§17.861–867) proved a structural fact:
composing the conversational loop CLIENT-side — capture, gates, decide,
dispatch, claim, premise check, guidance, each a separate HTTP call sequenced
by browser JavaScript with shared abort state — fails at every seam. An
impatient click kills an invisible in-flight chain; a reload orphans a
result; each seam failure looks like "the assistant stopped working".

This module moves the WHOLE loop server-side. ``run_turn`` is an async
generator: the client opens one stream per operator turn and renders events;
it never sequences anything. Every stage yields a status frame first, so
there is no silent phase, and state mutations (capture, notes, submits,
claims) commit inside their own stages — a client disconnect stops the
*display*, not the state machine's already-completed work.

Reuses the per-action building blocks exactly as the HTTP endpoints compose
them — the endpoint functions themselves are called where they are clean to
call, so behavior cannot drift from the documented per-verb surfaces.
"""
from __future__ import annotations

import logging

from app.config import settings
from typing import AsyncIterator

from app.modules import assist_policy
from app.sse_events import (
    ASSIST_ANSWER,
    ASSIST_TURN_PULSE,
    ASSIST_GUIDE_DELTA,
    ASSIST_GUIDE_DONE,
    ASSIST_GUIDE_REPLACE,
    ASSIST_NOTE_RECORDED,
    ASSIST_REPLAN_PROPOSAL,
    ASSIST_STEP_OUTCOME,
    ASSIST_TURN_DONE,
    ASSIST_TURN_ROUTED,
    ASSIST_TURN_STATUS,
)

_TURN_TASKS: set = set()  # §17.888 — strong refs for detached drivers

logger = logging.getLogger("scaffold.assist")

_Event = tuple[str, dict]


def _ev(name: str, data: dict) -> _Event:
    return (name, data)


def _cancel_if_pending(task) -> None:
    """§17.2147 — a turn's sub-task (runner look-up, state-check build, probe
    batch) dies with the turn. The generator polls it between yields; when the
    generator is closed mid-poll (the driver failed, the run was torn down) the
    task kept running unowned — still writing to the session and the operator's
    machine after the turn that started it was gone. Called from each poll
    loop's ``finally``."""
    if task is not None and not task.done():
        task.cancel()


# ── §17.869 — detached turn runs ─────────────────────────────────────────────
# The §17.868 loop still died with the browser: a multi-minute turn (decide →
# verify → premise → guide) was killed mid-flight when the operator reloaded
# during a slow stage — the disconnect watch cancelled the generator, and the
# remaining stages silently never ran (the live 02:09 incident). The loop now
# runs as a BACKGROUND task appending every frame to ``assist_turn_runs``;
# clients tail the row from frame 0, so a reload replays what was missed and
# resumes live. The turn ALWAYS completes server-side. (Same detachment the
# research agent got in §17.454/820.)

import asyncio
import time
import json as _json

from sqlalchemy import text as _sqltext
from app.utils.savepoint import savepoint  # §17.2578
from app.utils.cost_tracking import current_job_id


class TurnAlreadyRunning(RuntimeError):
    """§17.2145 — the session already has a turn running; ``run_id`` is it."""

    def __init__(self, run_id: str | None):
        self.run_id = str(run_id) if run_id else None
        super().__init__(f"a turn is already running for this session (run {self.run_id})")


# §17.2202 — a rapid duplicate send attaches to the run its first copy started.
# §17.2145 already refuses a SECOND run while one is live (409 + its run id),
# but the refusal reads "your message was not sent" — wrong when the message
# IS the one being worked on — and nothing caught the same text arriving just
# after a fast turn finished: it started a second, identical turn. Keyed per
# session on the whitespace-normalised text of the last started message turn,
# in process memory (one orchestrator process; a restart forgets it, which
# only means one duplicate runs as before).
_DUPLICATE_SEND_WINDOW_S = 10.0
_RECENT_SENDS: dict[str, tuple[str, str, float]] = {}   # sid → (run_id, text, monotonic start)


def _send_key(message: str | None) -> str:
    return " ".join((message or "").split())


def note_turn_started(session_id: str, run_id: str, message: str | None, command: str) -> None:
    """Remember the message turn just started (``start_turn_run`` calls this)."""
    now = time.monotonic()
    for sid in [s for s, rec in _RECENT_SENDS.items() if now - rec[2] > _DUPLICATE_SEND_WINDOW_S]:
        _RECENT_SENDS.pop(sid, None)
    key = _send_key(message)
    if command == "message" and key:
        _RECENT_SENDS[str(session_id)] = (str(run_id), key, now)
    else:
        _RECENT_SENDS.pop(str(session_id), None)


def duplicate_send_run(session_id: str, message: str | None, command: str,
                       *, active_run_id: str | None = None) -> str | None:
    """The run an identical message from this session already started, else
    None: the same text while that run is still the live one, or within
    ``_DUPLICATE_SEND_WINDOW_S`` of its start. A different text, a command
    (Guide / state check), or the same text sent again later is a new turn."""
    key = _send_key(message)
    rec = _RECENT_SENDS.get(str(session_id))
    if command != "message" or not key or not rec or rec[1] != key:
        return None
    if active_run_id and str(active_run_id) == rec[0]:
        return rec[0]
    if time.monotonic() - rec[2] <= _DUPLICATE_SEND_WINDOW_S:
        return rec[0]
    return None


async def start_turn_run(
    *, session_id: str, message: str | None, command: str,
    node_key: str | None, history: list[dict],
) -> str:
    """Create the durable run row and spawn the background driver. Returns the
    run id immediately — the caller tails it. (= `reserve_turn_run` +
    `drive_reserved_run`.)"""
    run_id = await reserve_turn_run(session_id)
    drive_reserved_run(run_id, session_id=session_id, message=message, command=command,
                       node_key=node_key, history=history)
    return run_id


async def reserve_turn_run(session_id: str) -> str:
    """Insert the session's ONE running turn row, or raise `TurnAlreadyRunning`.

    §17.2521 — split out of `start_turn_run` so /run can hold the session
    BEFORE it executes an approved block (it used to run the block first and
    reserve after, so a concurrent /run ran the writes twice, or the post-run
    start 409'd and the record of what ran was lost). The caller either hands
    the row to `drive_reserved_run` or closes it with `release_reserved_run`.

    §17.2145 — ONE running turn per session. Nothing stopped a second one:
    Stop only detaches the tail, /run could start a turn while /message's
    was live, and the SPA and the OWUI pipeline can both drive one session —
    two drivers then interleaved claims, submits and guides on the same
    cursor. A live run refuses the new one (`TurnAlreadyRunning` → 409 with
    its run id, which the clients re-attach to); the partial unique index
    `uq_assist_turn_runs_one_running` (Alembic 0011) makes the check atomic
    where two starts race past it. A run older than the zombie age
    (`queue_zombie_run_max_age_minutes`, the periodic sweep's own criterion)
    is closed here rather than locking the session out until the next sweep."""
    from app.database import async_session
    from sqlalchemy.exc import IntegrityError

    for _attempt in (0, 1):
        async with async_session() as db:
            active = (await db.execute(
                _sqltext("SELECT id, created_at < now() - make_interval(mins => :mins) AS stale "
                         "FROM assist_turn_runs WHERE session_id = :sid AND status = 'running' "
                         "ORDER BY created_at DESC LIMIT 1"),
                {"sid": session_id, "mins": int(settings.queue_zombie_run_max_age_minutes)},
            )).mappings().first()
            if active and not active["stale"]:
                raise TurnAlreadyRunning(active["id"])
            if active and _attempt == 0:
                await sweep_zombie_runs(older_than_minutes=int(settings.queue_zombie_run_max_age_minutes))
                continue
            try:
                run_id = (await db.execute(
                    _sqltext("INSERT INTO assist_turn_runs (session_id) VALUES (:sid) RETURNING id"),
                    {"sid": session_id},
                )).scalar()
                await db.commit()
            except IntegrityError:
                await db.rollback()
                raise TurnAlreadyRunning(await get_active_run(session_id)) from None
        break
    return str(run_id)


def drive_reserved_run(
    run_id: str, *, session_id: str, message: str | None, command: str,
    node_key: str | None, history: list[dict],
) -> None:
    """Spawn the background driver on a row `reserve_turn_run` created."""
    note_turn_started(session_id, run_id, message, command)   # §17.2202
    # §17.888 (audit #13) — hold a STRONG reference: a bare create_task can be
    # GC'd mid-turn (never reaching its finalizer → §17.875-style zombie run).
    task = asyncio.create_task(_drive_turn_run(
        run_id=run_id, session_id=session_id, message=message,
        command=command, node_key=node_key, history=history,
    ))
    _TURN_TASKS.add(task)
    task.add_done_callback(_TURN_TASKS.discard)


async def release_reserved_run(run_id: str, detail: str) -> None:
    """§17.2521 — close a reserved row no driver will take (the approved block
    raised before its record existed): an honest error + done frame, so tails
    end and the session is free again. Never raises."""
    from app.database import async_session
    frames = _json.dumps([{"e": "error", "d": {"detail": detail}},
                          {"e": ASSIST_TURN_DONE, "d": {"handled": "run_block_failed"}}])
    try:
        async with async_session() as db:
            await db.execute(
                _sqltext("UPDATE assist_turn_runs SET status = 'error', finished_at = now(), "
                         "frames = frames || CAST(:f AS jsonb) WHERE id = :rid AND status = 'running'"),
                {"rid": run_id, "f": frames})
            await db.commit()
    except Exception:
        logger.exception("turn_run_release_failed run_id=%s", run_id)


# §17.2521 — an approval sent twice (double-click, a client retry) attaches to the run the first one reserved instead
# of executing the block again. Keyed per session on the block's hash; process memory, like _RECENT_SENDS.
_RECENT_BLOCKS: dict[str, tuple[str, str, float]] = {}   # sid → (run_id, block hash, monotonic start)


def note_block_run(session_id: str, block_key: str, run_id: str) -> None:
    now = time.monotonic()
    for sid in [s for s, rec in _RECENT_BLOCKS.items() if now - rec[2] > _DUPLICATE_SEND_WINDOW_S]:
        _RECENT_BLOCKS.pop(sid, None)
    _RECENT_BLOCKS[str(session_id)] = (str(run_id), block_key, now)


def duplicate_block_run(session_id: str, block_key: str) -> str | None:
    """The run the same approval of this block already reserved, within the duplicate window, else None."""
    rec = _RECENT_BLOCKS.get(str(session_id))
    if rec and rec[1] == block_key and time.monotonic() - rec[2] <= _DUPLICATE_SEND_WINDOW_S:
        return rec[0]
    return None


async def _append_frames(run_id: str, frames: list[_Event], db,
                         stamps: list[int] | None = None) -> None:
    # §17.1109 — ``t`` = ms since the turn started, stamped at yield time (the
    # driver passes ``stamps``); frames read back without it are pre-§17.1109.
    if stamps is not None and len(stamps) == len(frames):
        payload = _json.dumps([{"e": n, "d": d, "t": t}
                               for (n, d), t in zip(frames, stamps, strict=True)])
    else:
        payload = _json.dumps([{"e": n, "d": d} for n, d in frames])
    try:
        await db.execute(
            _sqltext("UPDATE assist_turn_runs SET frames = frames || CAST(:f AS jsonb) WHERE id = :rid"),
            {"rid": run_id, "f": payload},
        )
        await db.commit()
    except Exception:
        # somewhere upstream may have poisoned the shared transaction
        # (InFailedSQLTransactionError); one rollback + retry saves the frame —
        # and with it the generated answer — instead of erroring the whole run.
        await db.rollback()
        await db.execute(
            _sqltext("UPDATE assist_turn_runs SET frames = frames || CAST(:f AS jsonb) WHERE id = :rid"),
            {"rid": run_id, "f": payload},
        )
        await db.commit()


async def _append_note_detached(run_id: str, text_value: str, *, t: int | None = None) -> None:
    """§17.1082 — a progress note from deep code (model retry) lands on the run
    row through its OWN short session, with a lock timeout: the driver's
    session never holds this row between its committed appends, but a bounded
    wait is the guard against ever waiting on it (§17.1052's lesson).

    §17.2201 — stamped with ``t`` (ms since the turn started) like the driver's
    own frames, so the gap measurement and the pulse's stage age can read it."""
    from app.database import async_session
    _f: dict = {"e": ASSIST_TURN_STATUS, "d": {"text": text_value}}
    if t is not None:
        _f["t"] = t
    payload = _json.dumps([_f])
    try:
        async with async_session() as db:
            await db.execute(_sqltext("SET LOCAL lock_timeout = '2s'"))
            await db.execute(
                _sqltext("UPDATE assist_turn_runs SET frames = frames || CAST(:f AS jsonb) WHERE id = :rid"),
                {"rid": run_id, "f": payload},
            )
            await db.commit()
    except Exception as exc:
        logger.warning("turn_note_append_failed run_id=%s err=%r", run_id, exc)


async def _drive_turn_run(
    *, run_id: str, session_id: str, message: str | None, command: str,
    node_key: str | None, history: list[dict],
) -> None:
    """Run the loop to completion on its OWN session (§17.621 pattern),
    appending frames as they happen. Guide deltas are coalesced (~0.7s) so a
    long walkthrough doesn't hammer the row with per-token commits."""
    from app.database import async_session
    from app.utils.progress import reset_turn_note_sink, set_turn_note_sink
    from app.utils import turn_timing

    status = "done"
    # §17.1109 (ledger L-1) — every operator-facing status frame opens a
    # timed stage; model calls made inside it accrue to it (cost_tracking
    # reads the ContextVar). The record lands on the run row at finalize.
    timer = turn_timing.TurnTimer()
    _timer_token = turn_timing.current_turn_timer.set(timer)
    # §17.1140 (ledger O-1) — attribute every model call in this turn to the
    # session's JOB: llm_call_logs / llm_traces / cost rollups were job-less
    # for assist turns (only the executor set the ContextVar), so a captured
    # assist prompt could not be found from the job's Traces tab.
    _job_token = None
    try:
        async with async_session() as _jdb:
            _jid = (await _jdb.execute(
                _sqltext("SELECT job_id FROM assist_sessions WHERE id = :sid"), {"sid": session_id},
            )).scalar()
        if _jid:
            _job_token = current_job_id.set(str(_jid))
    except Exception as exc:
        logger.debug("assist_turn_job_attribution_failed sid=%s err=%r", session_id, exc)
    # §17.1082 — deep code (the model router's retry loop) can say one line to
    # the operator's status line while this driver is blocked inside the loop.
    _note_tasks: set[asyncio.Task] = set()
    # §17.2201 — notes are now several per stage (research progress, each fix
    # re-draft), so they must land in the order they were said: each append
    # waits for the one before it, and the driver drains them before it
    # appends a frame of its own (below) — a late "Researching: 3 of 4…" must
    # never land after the answer it led to.
    _last_note: dict[str, asyncio.Task | None] = {"t": None}

    def _sink(text_value: str) -> None:
        prev, stamp = _last_note["t"], timer.elapsed_ms()

        async def _ordered() -> None:
            if prev is not None:
                await asyncio.gather(prev, return_exceptions=True)
            await _append_note_detached(run_id, text_value, t=stamp)
        t = asyncio.create_task(_ordered())
        _last_note["t"] = t
        _note_tasks.add(t)
        t.add_done_callback(_note_tasks.discard)
    _sink_token = set_turn_note_sink(_sink)
    try:
        async with async_session() as db:
            buf: list[_Event] = []
            stamps: list[int] = []
            last_flush = asyncio.get_event_loop().time()
            async for ev in run_turn(
                session_id=session_id, message=message, command=command,
                node_key=node_key, history=history, db=db,
            ):
                if ev[0] == ASSIST_TURN_STATUS:
                    timer.mark((ev[1] or {}).get("text"))
                elif ev[0] == ASSIST_TURN_ROUTED:
                    timer.annotate("action", (ev[1] or {}).get("action"))
                buf.append(ev)
                stamps.append(timer.elapsed_ms())
                now = asyncio.get_event_loop().time()
                if ev[0] != ASSIST_GUIDE_DELTA or (now - last_flush) >= 0.7:
                    if _note_tasks:   # §17.2201 — notes said before this frame land before it
                        await asyncio.gather(*list(_note_tasks), return_exceptions=True)
                    await _append_frames(run_id, buf, db, stamps=stamps)
                    buf, stamps, last_flush = [], [], now
            if buf:
                if _note_tasks:   # §17.2201
                    await asyncio.gather(*list(_note_tasks), return_exceptions=True)
                await _append_frames(run_id, buf, db, stamps=stamps)
    except asyncio.CancelledError:
        # §17.2526 — CancelledError is a BaseException: it skipped `except Exception`, so a turn cut by a
        # shutdown was finalized 'done' with no terminal frame — the startup zombie sweep skipped it, a tail
        # ended on nothing, and the wait medians counted the truncated run. It is an error, said honestly.
        status = "error"
        logger.warning("turn_run_cancelled run_id=%s (engine stopping mid-turn)", run_id)
        try:
            await asyncio.shield(_append_dead_frames(
                run_id, "The engine restarted mid-turn — please resend your message.", "cancelled"))
        except BaseException as dead_exc:   # noqa: BLE001 — the cancel below is re-raised whatever happened here
            # §17.3290 — the turn then ends on no terminal frame (the zombie sweep is the backstop): said.
            from app.utils.best_effort import note_swallowed
            note_swallowed("turn_dead_frame_lost", dead_exc, level=logging.WARNING, log=logger, run_id=run_id)
        raise
    except Exception as exc:
        status = "error"
        logger.exception("turn_run_failed run_id=%s", run_id)
        try:
            async with async_session() as db:
                await _append_frames(run_id, [("error", {"detail": str(exc)})], db)
        except Exception as frame_exc:
            # §17.3290 — the error frame never reached the run: a tail of it ends on nothing. Said.
            from app.utils.best_effort import note_swallowed
            note_swallowed("turn_error_frame_lost", frame_exc, level=logging.WARNING, log=logger, run_id=run_id)
    finally:
        reset_turn_note_sink(_sink_token)
        if _note_tasks:
            await asyncio.gather(*_note_tasks, return_exceptions=True)
        turn_timing.current_turn_timer.reset(_timer_token)
        if _job_token is not None:
            current_job_id.reset(_job_token)  # §17.1140
        timings = timer.finish()
        logger.info("assist_turn_timing: run_id=%s session_id=%s status=%s %s",
                    run_id, session_id, status, timer.summary_line(timings))
        try:
            await asyncio.shield(_finalize_run(run_id, status, timings))
        except BaseException:
            logger.exception("turn_run_finalize_failed run_id=%s", run_id)


async def _finalize_run(run_id: str, status: str, timings) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(
            _sqltext("UPDATE assist_turn_runs SET status = :st, finished_at = now(), "
                     "timings = CAST(:tm AS jsonb) WHERE id = :rid"),
            {"rid": run_id, "st": status, "tm": _json.dumps(timings)},
        )
        await db.commit()


async def _append_dead_frames(run_id: str, detail: str, handled: str) -> None:
    """§17.2526 — the error + terminal done frame a run that will never finish gets (own session)."""
    from app.database import async_session
    async with async_session() as db:
        await _append_frames(run_id, [("error", {"detail": detail}), (ASSIST_TURN_DONE, {"handled": handled})], db)


def frame_event_id(run_id: str, n: int) -> str:
    """§17.2735 — the SSE id of a run's n-th persisted frame (1-based): ``<run_id>:<n>``. The run id scopes
    it, so a Last-Event-ID from another run can never skip this run's frames (run_broker's <epoch>-<seq>)."""
    return f"{run_id}:{n}"


def cursor_after(run_id: str, last_event_id: str | None) -> int:
    """§17.2735 — how many of this run's frames a reconnecting client already has: the n in its
    Last-Event-ID when that id belongs to THIS run, else 0 (replay everything)."""
    if not last_event_id:
        return 0
    rid, _, n = str(last_event_id).strip().rpartition(":")
    if rid != str(run_id) or not n.isdigit():
        return 0
    return int(n)


async def tail_turn_run(run_id: str, *, session_id: str) -> AsyncIterator[_Event]:
    """Yield the run's frames from the beginning, then follow until the run
    finishes (``tail_turn_run_ids`` without the ids)."""
    async for _id, name, data in tail_turn_run_ids(run_id, session_id=session_id):
        yield _ev(name, data)


async def tail_turn_run_ids(run_id: str, *, session_id: str,
                            after: int = 0) -> AsyncIterator[tuple[str | None, str, dict]]:
    """Yield ``(sse_id, event, data)`` for the run's frames after the first ``after``, then follow until
    the run finishes. Every poll uses its own short session — a slow tail must not pin
    a connection. Reload-safe by construction: a fresh tail replays history.

    §17.2735 — each persisted frame carries ``frame_event_id(run_id, n)``; a reconnect that sends it
    as Last-Event-ID (``after=cursor_after(...)``) resumes after it instead of replaying, and
    re-appending, every frame. Synthetic frames (started, pulse, stall) carry no id.

    §17.2126 — the run must belong to ``session_id`` (the session the caller
    was ownership-checked for). Keyed on run_id alone, a key that owns session
    A could replay session B's frames through ``/assist/A/message/<B's run>/tail``.
    Required keyword so no caller can forget it."""
    from app.database import async_session

    yield (None, *_ev("assist_turn_started", {"run_id": run_id}))
    sent = max(0, int(after or 0))
    started = last_growth = asyncio.get_event_loop().time()
    last_pulse = started
    stage = _PulseStage()   # §17.2201
    while True:
        # §17.2530 — read only the frames this tail has not sent (the database slices the array): the
        # whole JSONB was re-read every 0.6 s per open tail, O(n²) bytes over a long streamed guide.
        async with async_session() as db:
            row = (await db.execute(
                _sqltext("SELECT status, jsonb_array_length(COALESCE(frames, '[]'::jsonb)) AS n, "
                         "COALESCE((SELECT jsonb_agg(t.e ORDER BY t.i) "
                         "            FROM jsonb_array_elements(COALESCE(frames, '[]'::jsonb)) "
                         "                 WITH ORDINALITY AS t(e, i) WHERE t.i > :sent), '[]'::jsonb) AS fresh, "
                         "CAST(EXTRACT(EPOCH FROM (now() - created_at)) * 1000 AS bigint) AS age_ms "
                         "FROM assist_turn_runs "
                         "WHERE id = :rid AND session_id = :sid"),
                {"rid": run_id, "sid": session_id, "sent": sent},
            )).mappings().first()
        if not row:
            yield (None, *_ev("error", {"detail": f"turn run not found: {run_id}"}))
            return
        fresh = row["fresh"] or []
        if isinstance(fresh, str):
            fresh = _json.loads(fresh)
        if fresh:
            last_growth = asyncio.get_event_loop().time()
        _polled = asyncio.get_event_loop().time()
        for k, f in enumerate(fresh, start=1):
            stage.see(f, _polled)
            yield (frame_event_id(run_id, sent + k), f.get("e") or "error", f.get("d") or {})
        sent += len(fresh)
        if row["status"] != "running":
            return
        # §17.1082 — liveness pulse: the row is still 'running' and nothing
        # new has landed for a while. Not persisted; a quiet 105 s research
        # pass looked like a dead page (live, 2026-09-15).
        _now = asyncio.get_event_loop().time()
        if (_now - last_growth) >= _PULSE_AFTER_S and (_now - last_pulse) >= _PULSE_EVERY_S:
            last_pulse = _now
            yield (None, *_ev(ASSIST_TURN_PULSE, {"running_s": int(_now - started), "quiet_s": int(_now - last_growth),
                                                  **stage.pulse_fields(_now, row.get("age_ms"))}))
        # §17.875 — stall cap: never follow a wedged run forever.
        if (asyncio.get_event_loop().time() - last_growth) > _TAIL_STALL_SECONDS:
            yield (None, *_ev("error", {"detail": "This turn has gone quiet for over 6 minutes — it may still finish in the background (check the transcript later), but I'm releasing your screen. You can resend your message."}))
            yield (None, *_ev(ASSIST_TURN_DONE, {"handled": "stalled_tail"}))
            return
        await asyncio.sleep(0.6)


class _PulseStage:
    """§17.2201 — what the pulse says the turn is doing. The §17.1082 pulse
    carried only ``running_s``/``quiet_s``: a client could say "working… 40 s"
    but not WHAT. It now also carries the last status line the run wrote
    (``stage``), how long that stage has run (``stage_s``) and how long the
    whole turn has run (``turn_s``, from the row, so a tail opened mid-turn
    after a reload still reads the real age). Same frame type; extra fields."""

    def __init__(self) -> None:
        self.text: str | None = None
        self.t_ms: int | None = None      # the frame's own stamp (ms since the turn started)
        self.seen_at: float | None = None  # when THIS tail read it (fallback for unstamped frames)

    def see(self, frame: dict, polled_at: float) -> None:
        if (frame or {}).get("e") != ASSIST_TURN_STATUS:
            return
        txt = str(((frame.get("d") or {}).get("text")) or "").strip()
        if not txt:
            return
        self.text = txt[:160]
        t = frame.get("t")
        self.t_ms = int(t) if isinstance(t, (int, float)) else None
        self.seen_at = polled_at

    def pulse_fields(self, now: float, age_ms) -> dict:
        out: dict = {}
        _age = int(age_ms) if isinstance(age_ms, (int, float)) else None
        if _age is not None:
            out["turn_s"] = max(0, _age // 1000)
        if self.text is None:
            return out
        out["stage"] = self.text
        if self.t_ms is not None and _age is not None:
            out["stage_s"] = max(0, (_age - self.t_ms) // 1000)
        elif self.seen_at is not None:
            out["stage_s"] = max(0, int(now - self.seen_at))
        return out


async def sweep_zombie_runs(*, older_than_minutes: int | None = None) -> int:
    """§17.875 — called at startup: any row still 'running' predates this boot
    (the drivers died with the old process) and can never finish. Mark it dead
    with an honest terminal frame so tails end and resume skips it.

    §17.1078 — with ``older_than_minutes`` (the queue's periodic sweep) only
    runs older than that are closed, with wording that says what happened:
    the turn stalled, the engine did not restart."""
    from app.database import async_session

    detail = ("The engine restarted mid-turn — please resend your message." if older_than_minutes is None
              else f"This turn stalled for more than {older_than_minutes} minutes and was closed — please resend your message.")
    dead_frames = _json.dumps([
        {"e": "error", "d": {"detail": detail}},
        {"e": ASSIST_TURN_DONE, "d": {"handled": "died"}},
    ])
    where = "WHERE status = 'running'"
    params: dict = {"f": dead_frames}
    if older_than_minutes is not None:
        where += " AND created_at < now() - make_interval(mins => :mins)"
        params["mins"] = int(older_than_minutes)
    async with async_session() as db:
        res = await db.execute(
            _sqltext("UPDATE assist_turn_runs SET status = 'error', finished_at = now(), "  # noqa: S608 — literal WHERE, int bound
                     "frames = frames || CAST(:f AS jsonb) " + where),
            params,
        )
        await db.commit()
    return res.rowcount or 0


# §17.875 — tail stall cap: the longest legitimate frame gap is a research/
# guide model call (~2-3 min). A tail that sees NO new frames for this long on
# a still-'running' row is following something wedged — end honestly rather
# than spin forever (the run may yet finish; its output lands in the
# transcript via the §17.873 captures).
_TAIL_STALL_SECONDS = 360
# §17.1082 — pulse cadence: after 10 s of silence, one pulse every 10 s.
_PULSE_AFTER_S = 10
_PULSE_EVERY_S = 10


async def get_active_run(session_id: str) -> str | None:
    """The newest still-running turn for the session, for resume-on-load."""
    from app.database import async_session

    async with async_session() as db:
        return (await db.execute(
            _sqltext("SELECT id FROM assist_turn_runs WHERE session_id = :sid "
                     "AND status = 'running' ORDER BY created_at DESC LIMIT 1"),
            {"sid": session_id},
        )).scalar()


def _mask_operator_text(text_: str | None, *, session_id: str) -> str | None:
    """§17.2557 — the operator-paste funnel (``redact_operator_text``) on the text the turn itself works on."""
    if not text_ or not isinstance(text_, str):
        return text_
    from app.modules.redaction import redact_operator_text
    return redact_operator_text(text_, where="run_turn", session_id=session_id)


async def run_turn(
    *, session_id: str, message: str | None, command: str,
    node_key: str | None, history: list[dict], db,
) -> AsyncIterator[_Event]:
    """Drive one operator turn end-to-end, yielding (event_name, data) frames.

    ``command='guide'`` skips capture/decide and goes straight to
    claim-and-guide (the Guide / Re-show buttons). ``command='message'``
    runs the full loop on ``message``. The terminal ASSIST_TURN_DONE frame is
    emitted OUTSIDE the work generator — yielding from a ``finally`` raises
    RuntimeError when a disconnected client closes the generator
    (GeneratorExit), which would mask the real teardown.
    """
    handled = {"v": "none"}
    # §17.1150 — the connected local runner carries the engine's own read-only
    # look-ups: when the reply this turn ends on asks the operator to run a
    # purely read-only block and report back, the engine runs it through the
    # runner, the output re-enters the loop as the paste would have, and the
    # turn continues — at most MAX_AUTO_ROUNDS times per operator turn.
    from app.modules import assist_runner_lookup as _rl
    # §17.2557 — the turn works on the MASKED paste. ingest_turn masked only the stored copy; the raw text went on
    # to the decide/fix/research models, llm_traces and the search query. The client-sent history is masked too
    # (model_router masks every request again, by shape, as the backstop).
    message = _mask_operator_text(message, session_id=session_id)
    history = [({**h, "content": _mask_operator_text(h.get("content"), session_id=session_id)}
                if isinstance(h, dict) and isinstance(h.get("content"), str) else h) for h in (history or [])]
    msg, cmd, rounds = message, command, 0
    capture_nk: str | None = None      # §17.1166 — set only on a runner re-entry
    ran: set = set()      # §17.1152 — a look-up already run this turn is not run again (the model repeating itself ends the loop)
    while True:
        tail = _rl.ReplyTail()
        async for e in _run_turn_inner(
            session_id=session_id, message=msg, command=cmd,
            node_key=node_key, history=history, db=db, handled=handled,
            capture_node_key=capture_nk,
        ):
            tail.feed(e[0], e[1])
            yield e
        if rounds >= _rl.MAX_AUTO_ROUNDS:
            break
        record = None
        diverted = False
        async for e in _auto_lookup(session_id, tail.text(), db, ran):
            if e[0] == "_record":
                record, diverted = e[1].get("text"), bool(e[1].get("diverted"))
            else:
                yield e
        if diverted:
            handled["v"] = handled["v"] + "+helper_refresh"
            break
        if not record:
            break
        # §17.1447 — the record answers the reply that asked for it; without that reply in `history` the
        # re-entry's signals read the turn BEFORE it (live ADD4: the fix that asked for `ip a` was invisible
        # to the routing of `ip a`'s output).
        _asked = tail.text()
        if _asked:
            history = [*(history or []), {"role": "assistant", "kind": tail.kind(), "content": _asked}]
        record = _mask_operator_text(record, session_id=session_id)                     # §17.2557
        msg, cmd, rounds = record, "message", rounds + 1
        # §17.1166 — ROUTING still resolves from the pointer (a repair commit
        # re-points, §17.1152), but the look-up turn must still be FILED
        # somewhere: `node_key=None` wrote every `[local-runner]` turn with a
        # NULL node_key (live ADD65: 3100/3104/3112/3114/3119/3121), putting
        # the engine's own findings outside the step's history, outside the
        # §17.973 per-step "already tried" harvest and outside the Follow
        # pane's step filter (§17.1160). Attribution is the reply's own step
        # (§17.1149 stamps it), else the session pointer.
        capture_nk = tail.node_key() or await _current_node_key(db, session_id)
        node_key = None
    if rounds:
        handled["v"] = handled["v"] + "+lookup" * rounds
    # §17.2202 — the turn is over: a later /submit on this session is a new input.
    from app.modules.assist_turns import clear_turn_capture
    clear_turn_capture(db)
    yield _ev(ASSIST_TURN_DONE, {"handled": handled["v"]})


async def _claim_first_step(session_id: str, db) -> str | None:
    """§17.2284 — claim the session's next step when it has none yet, so a
    first message is decided against a step. A session that already points
    at a step is left alone (None). Fail-soft: None keeps the old routing."""
    if await _current_node_key(db, session_id):
        return None
    from app.modules import assist_agent
    try:
        step = await assist_agent.get_next_step(session_id=session_id, db=db)
    except Exception as exc:
        logger.warning("turn_loop_first_claim_failed sid=%s err=%r", session_id, exc)
        return None
    nk = (step or {}).get("node_key") if isinstance(step, dict) else None
    if nk:
        logger.info("turn_loop_first_message_claimed sid=%s nk=%s", session_id, nk)
    return nk


async def _current_node_key(db, session_id: str) -> str | None:
    """§17.1166 — the session's pointer, so a turn the engine itself appends
    is filed against the step it belongs to. Fail-soft: None keeps the old
    behaviour rather than breaking the loop."""
    from sqlalchemy import text as _t
    try:
        async with savepoint(db):
            row = (await db.execute(
                _t("SELECT current_node_key FROM assist_sessions WHERE id = :sid"),
                {"sid": session_id})).mappings().first()
        return (row or {}).get("current_node_key")
    except Exception as exc:
        logger.warning("current_node_key_failed sid=%s err=%r", session_id, exc)
        return None


async def _auto_lookup(session_id: str, reply_text: str, db, ran: set | None = None) -> AsyncIterator[_Event]:
    """§17.1150 — run the reply's read-only look-up through the local runner.
    Yields status frames + an ephemeral note, then a private ``_record`` frame
    carrying the operator turn the output becomes. Yields nothing when there
    is no runner, no block, or the block is not purely read-only."""
    import asyncio
    from app.modules import assist_runner_lookup as _rl
    if not (reply_text or "").strip():
        return                    # nothing was said; no decision was taken, so nothing to report
    commands = _rl.is_lookup(reply_text)
    if not commands:
        # §17.1170 — the sibling of §17.1169's silent return, and the branch I
        # could not rule out from the logs during that hour-long hunt. Two very
        # different decisions hide here: the reply asked for nothing runnable,
        # or it asked for a block the engine WON'T run because something in it
        # writes — the latter is a real choice to hand the work to the operator.
        # (`lookup_blocks` logs runner_lookup_stop_at_write with the offending
        # command when the scan stops at a write; this says which case it was.)
        logger.info("runner_lookup_not_a_lookup sid=%s reason=%s", session_id,
                    "no_block" if not _rl.first_lookup_block(reply_text) else "not_read_only")
        return
    # §17.1152 — the block must be meant for the RUNNER'S machine. Live: "Open
    # the Proxmox web UI console for VM 110 and type `ip a`" ran `ip a` on
    # the host, and the model then reasoned over the host's interfaces.
    try:
        from app.modules import engine_setup as _es
        _ctx = await _es.recipe_context(db, session_id)
        _where = _rl.block_location(reply_text)
        if not _rl.location_is_runner_host(_where, host=_ctx.get("target_host"), ip=_ctx.get("target_ip"),
                                           user=_ctx.get("target_user")):
            logger.info("runner_lookup_skipped_location sid=%s where=%r", session_id, (_where or "")[:100])
            return
    except Exception as exc:
        # §17.2532 — fail CLOSED: a location that could not be checked may be a guest console.
        logger.warning("runner_lookup_location_check_failed sid=%s err=%r (look-up skipped)", session_id, exc)
        return
    if ran is not None:
        key = tuple(commands)
        if key in ran:
            logger.info("runner_lookup_skipped_repeat sid=%s first=%r", session_id, commands[0][:80])
            return
        ran.add(key)
    # §17.1182 — the gate KNEW `pct exec 106 …` addressed a VM (§17.898 flagged
    # it in the reply's caution) and the runner ran it anyway: "Configuration
    # file 'nodes/pve/lxc/106.conf' does not exist" then re-entered the loop as
    # a finding. A look-up the engine can already tell is wrong is not run.
    try:
        from app.modules.assist_environment import get_environment as _get_env
        from app.modules.assist_draft import resource_kinds_from_facts, find_resource_kind_violations
        _env = await _get_env(session_id=session_id, db=db)
        _bad = find_resource_kind_violations("```\n" + "\n".join(commands) + "\n```",
                                             resource_kinds_from_facts(_env if isinstance(_env, dict) else None))
        if _bad:
            logger.info("runner_lookup_skipped_wrong_kind sid=%s cmd=%r id=%s used=%s correct=%s",
                        session_id, _bad[0]["command"][:80], _bad[0]["id"], _bad[0]["used"], _bad[0]["correct"])
            return
    except Exception as exc:
        # §17.2532 — fail CLOSED: an unchecked resource kind may be the §17.1182 wrong-kind look-up.
        logger.warning("runner_lookup_kind_check_failed sid=%s err=%r (look-up skipped)", session_id, exc)
        return
    try:
        from app.modules import assist_local_runner as _lr
        spec = await _lr.runner_spec(db)
    except Exception as exc:
        logger.warning("runner_lookup_spec_failed sid=%s err=%r", session_id, exc)
        return
    if spec is None:
        # §17.1169 — say so. This was the ONLY early return in _auto_lookup with
        # no log line, and it cost an hour of log archaeology on a red E2E: the
        # engine simply produced nothing, with no trace of why. A feature that
        # is off should still be legible when it declines to act.
        logger.info("runner_lookup_no_runner sid=%s commands=%d (no configured or tagged runner)",
                    session_id, len(commands))
        return
    # §17.1151 — an older helper refuses forms the engine allows; a look-up
    # through it feeds the model refusals. The refresh is a plan step: insert
    # (or find) it, guide it, and end this turn there.
    try:
        from app.modules import engine_setup as _es
        _refresh = await _es.ensure_helper_refresh_step(db, session_id, None)
    except Exception as exc:
        logger.warning("helper_refresh_check_failed sid=%s err=%r", session_id, exc)
        _refresh = None
    if _refresh:
        yield _ev(ASSIST_TURN_STATUS, {"text": _refresh["note"]})
        try:
            from app.modules import assist_agent as _aa
            await _aa.capture_assistant_reply(session_id=session_id, node_key=_refresh["node_key"], kind="note",
                                              content=_refresh["note"], db=db)
        except Exception:
            logger.warning("helper_refresh_note_capture_failed sid=%s", session_id)
        async for e in _claim_and_guide(session_id, _refresh["node_key"], [], db, orient=False):
            yield e
        yield ("_record", {"text": None, "diverted": True})
        return
    yield _ev(ASSIST_TURN_STATUS, {"text": f"🔁 Your local runner is connected — running that read-only look-up myself through {spec.name}…"})
    q: asyncio.Queue = asyncio.Queue()
    async def _p(i: int, n: int) -> None:
        await q.put(f"🔁 Local runner: {i} of {n} commands done…")
    task = asyncio.create_task(_rl.run_lookup(spec, commands, on_progress=_p))
    try:
        while not task.done():
            try:
                yield _ev(ASSIST_TURN_STATUS, {"text": await asyncio.wait_for(q.get(), timeout=1.0)})
            except asyncio.TimeoutError:
                continue
    finally:
        _cancel_if_pending(task)
    try:
        pasted, executed = task.result()
    except Exception as exc:
        logger.warning("runner_lookup_failed sid=%s err=%r", session_id, exc)
        yield _ev(ASSIST_TURN_STATUS, {"text": f"🔁 The local runner could not run that ({str(exc)[:120]}) — run it yourself and paste what it shows."})
        return
    if not executed:
        # §17.1170 — the runner was reached and ran nothing: every command was
        # re-gated away by `run_probes`' belt-and-braces `read_only_command`
        # check. Silent, this is indistinguishable from "no runner".
        logger.info("runner_lookup_nothing_executed sid=%s commands=%d (all re-gated away)",
                    session_id, len(commands))
        return
    logger.warning("runner_lookup_executed sid=%s commands=%d ok=%d", session_id, len(executed),
                   sum(1 for e in executed if e.get("ok")))
    yield _ev(ASSIST_ANSWER, {"kind": "note", "text": _rl.render_note(spec.name, executed, pasted)})
    yield ("_record", {"text": _rl.record_text(spec.name, executed, pasted)})


async def _run_turn_inner(
    *, session_id: str, message: str | None, command: str,
    node_key: str | None, history: list[dict], db, handled: dict,
    capture_node_key: str | None = None,   # §17.1166 — attribution only, never routing
) -> AsyncIterator[_Event]:
    from app.modules import assist_agent

    if command == "verify_state":  # §17.1050 — the 🩺 button
        # §17.1104 — reconcile the PENDING plan against confirmed facts +
        # system map FIRST (complete already-done steps, propose dropping
        # obsolete/duplicate ones), so the state check runs on a clean plan.
        async for e in _reconcile_plan(session_id, node_key, db):
            yield e
        async for e in _start_state_check(session_id, node_key, db):
            yield e
        handled["v"] = "verify_state"
        return
    if command == "guide":
        # §17.950 — "Guide me" used to go STRAIGHT to claim-and-guide, with
        # no notion of whether the step was already finished. So an operator
        # who completed a step and pressed Guide me expecting to move on got
        # the same walkthrough back, forever.
        #
        # It now reuses the message path's gates EXACTLY — no weaker: the
        # operator's OWN most recent words on this step must carry a §17.891
        # advancement signal, AND the tracker must independently judge the
        # step done above the confidence threshold. A Guide press is not
        # itself evidence of anything, so a step with no such message behind
        # it re-guides exactly as before.
        _adv_msg = await _recent_advance_message(session_id, node_key, db)
        if _adv_msg:
            async for e in _track_then_continue(
                    session_id, _adv_msg, node_key, history, db):
                yield e
            handled["v"] = "guide_advanced"
            return
        async for e in _claim_and_guide(session_id, node_key, history, db,
                                        orient=False):
            yield e
        handled["v"] = "guide"
        return

    text_ = (message or "").strip()
    if not text_:
        handled["v"] = "empty"
        return  # the outer generator emits the single TURN_DONE frame

    # 1. Unconditional capture (§17.710a) — fail-soft, never blocks.
    yield _ev(ASSIST_TURN_STATUS, {"text": "Reading that…"})
    try:
        await assist_agent.ingest_turn(
            session_id=session_id, role="operator", kind="message",
            content=text_, node_key=capture_node_key or node_key, db=db,
            turn_message=True,   # §17.2202 — a submit/note of this text re-labels this row
        )
    except Exception as exc:
        logger.warning("turn_loop_capture_failed sid=%s err=%r", session_id, exc)

    # 1a′. §17.1050 — a pending state check: the operator pasted the probe
    # script's output (the `== id ==` markers attribute it), or asked for
    # one by phrase. Anything else clears the pending check and continues.
    try:
        from app.modules import assist_state_check as _sc
        if _sc.STATE_CHECK_PHRASE_RE.search(text_) and settings.assist_state_check_enabled:
            async for e in _start_state_check(session_id, node_key, db):
                yield e
            handled["v"] = "verify_state"
            return
        _pending_sc = await _sc.get_pending_state_check(db=db, session_id=session_id)
        if _pending_sc and _sc.looks_like_probe_output(text_):
            async for e in _resolve_state_check(session_id, node_key, text_, history, db):
                yield e
            handled["v"] = "state_check_resolved"
            return
        if _pending_sc and _sc.STATE_CHECK_SKIP_RE.search(text_):
            # §17.1138 — "skip the rest": finish with what was answered so far
            async for e in _resolve_state_check(session_id, node_key, "", history, db, finish=True):
                yield e
            handled["v"] = "state_check_finished"
            return
        if _pending_sc:
            await _sc.clear_pending_state_check(db=db, session_id=session_id)
    except Exception as exc:
        logger.warning("state_check_route_failed sid=%s err=%r", session_id, exc)
    # §17.2196 — "unpark T37": a parked step comes back, with a fresh walkthrough (it was parked because
    # something outside the operator's control changed, so the old one may no longer fit).
    from app.modules import assist_park as _park
    _unpark = _park.unpark_target(text_)
    if _unpark:
        async for e in _unpark_flow(session_id, _unpark, history, db):
            yield e
        handled["v"] = "unpark"
        return
    # §17.1159 — a paste whose SHAPE cannot be judged is answered plainly, before
    # any model call: a hung `>` continuation prompt, a command with no output and
    # no returned prompt (still running), or the command block copied back unrun.
    try:
        from app.modules import assist_paste as _ap
        _issued_texts = (await db.execute(_sqltext("""
            SELECT content FROM assist_turns WHERE session_id = :sid AND role = 'assistant'
               AND kind IN ('guide', 'fix') ORDER BY created_at DESC LIMIT 2
        """), {"sid": session_id})).scalars().all() or []
        _issued = _ap.find_issued_block(list(_issued_texts), _ap.parse_paste(text_)) if _ap.parse_paste(text_).entries else None
        if _issued is None and _issued_texts:
            _blocks = _ap.blocks_in(_issued_texts[0])
            _issued = _blocks[0] if _blocks else None
        _shape = _ap.shape_guard(text_, _issued)
    except Exception as exc:
        logger.warning("paste_shape_guard_failed sid=%s err=%r", session_id, exc)
        _shape = None
    if _shape:
        yield _ev(ASSIST_TURN_ROUTED, {"action": "ask", "override": "paste_shape"})
        yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": _shape})
        try:
            await assist_agent.capture_assistant_reply(session_id=session_id, node_key=node_key, kind="ask", content=_shape, db=db)
        except Exception:
            logger.warning("paste_shape_capture_failed sid=%s", session_id)
        logger.info("paste_shape_guard sid=%s node_key=%s", session_id, node_key)
        handled["v"] = "paste_shape"
        return

    # 1b. §17.951 — resolve a pending completion confirmation.
    #
    # Runs BEFORE the decision layer on purpose: a bare "yes" or "confirm"
    # carries no intent the classifier could route sensibly, and the ONLY
    # thing that makes reading it as a completion is that the engine just
    # asked. Scoping it to a staged offer is what makes a loose affirmative
    # safe — outside that window "yes" is just a word.
    try:
        from app.modules import assist_notes

        _offer = await assist_notes.get_pending_completion_confirm(
            session_id=session_id, db=db)
    except Exception as exc:
        logger.warning("completion_confirm_probe_failed sid=%s err=%r",
                       session_id, exc)
        _offer = None
    if _offer:
        _onk = _offer.get("node_key")
        # §17.970 — accept the claim wherever the operator put it. The
        # anchored `looks_like_confirmation` misses "based on the previous
        # commands i believe it is done, as well as the following: <paste>",
        # which is how they actually answered — three times, each of which
        # SUPERSEDED the offer instead of resolving it. Scoped to the staged
        # window, so §17.890's narrow bare claim still governs elsewhere.
        if (assist_policy.looks_like_confirmation(text_)
                or assist_policy.claims_completion_in_prose(text_)):
            yield _ev(ASSIST_TURN_STATUS, {
                "text": "Marking this step complete on your word…"})
            await _clear_completion_confirm(session_id, db)
            from app.routers.assist import AssistSubmitInput, assist_submit
            try:
                # The operator's affirmation IS the evidence (§17.890): a
                # bare claim is exempt from the verify hard-block, so this
                # commits rather than looping back through the same veto
                # that produced the offer.
                res = await assist_submit(
                    session_id,
                    AssistSubmitInput(
                        node_key=_onk,
                        output=(f"Operator confirmed this step is complete: "
                                f"{text_.strip()[:200]}"),
                        # §17.971 — say so as DATA. The text above embeds
                        # their message (paste and all), so re-deriving the
                        # §17.890 exemption from it fails exactly when the
                        # operator answers with evidence attached.
                        operator_affirmed=True,
                        action="submit", history=history),
                    db=db,
                ) or {}
                if res.get("committed"):
                    yield _ev(ASSIST_STEP_OUTCOME,
                              {"node_key": _onk, "status": "committed"})
                    logger.info(
                        "assist_completion_confirmed session_id=%s node_key=%s",
                        session_id, _onk)
                    async for e in _reconciliation_note(session_id, _onk, res, db):
                        yield e
                    async for e in _claim_and_guide(session_id, None, history,
                                                    db, orient=False):
                        yield e
                    handled["v"] = "completion_confirmed"
                    return
                logger.warning(
                    "completion_confirm_not_committed sid=%s nk=%s res=%r",
                    session_id, _onk, str(res)[:200])
            except Exception as exc:
                logger.error("completion_confirm_commit_failed sid=%s err=%r",
                             session_id, exc)
                yield _ev(ASSIST_TURN_STATUS, {
                    "text": f"Couldn't close the step out ({exc}) — it stays open."})
        elif assist_policy.looks_like_decline(text_):
            # Not done after all: drop the offer and carry on normally, so
            # the "no" is answered as a message rather than re-asked.
            await _clear_completion_confirm(session_id, db)
            logger.info("assist_completion_confirm_declined session_id=%s nk=%s",
                        session_id, _onk)
        else:
            # Anything else supersedes the offer — the operator has moved on
            # to something new and a stale "confirm?" must not linger.
            await _clear_completion_confirm(session_id, db)

    # 2a. §17.899 — "that wasn't actually done". Runs BEFORE the decision
    # layer and before orientation, because every downstream step reads the
    # completed-work digest: while a step is wrongly `done`, the decision
    # model, the guide, and the verifier are all reasoning from a false
    # premise. Deterministic + tightly bounded (see reopen_denied_step);
    # a no-op returns None and the turn continues normally.
    reopened = await assist_agent.reopen_denied_step(
        session_id=session_id, message=text_, db=db,
    )
    if reopened:
        yield _ev(ASSIST_TURN_ROUTED, {"action": "reopen", "override": "denial"})
        yield _ev(ASSIST_STEP_OUTCOME, {
            "node_key": reopened["node_key"], "status": "reopened",
        })
        yield _ev(ASSIST_TURN_STATUS, {"text": (
            f"↩︎ Got it — I'd marked **{reopened['node_key']}: "
            f"{reopened['title']}** done, and you're telling me it wasn't. "
            "Reopening it and picking that step back up."
        )})
        # node_key=None so the claim path resolves the (now reopened) step.
        async for e in _claim_and_guide(session_id, None, history, db,
                                        orient=False):
            yield e
        handled["v"] = "reopen"
        return

    # 2a. §17.1144/§17.1145 — a question about the ENGINE's own capabilities
    # is answered from the recipe registry, never from the web. Live: "please
    # assist me in setting up the local runner on the proxmox server" was
    # researched as "SAX1V1K ES2251 node Proxmox local runner setup…" and
    # answered as a plan to build a CI-runner VM. Runs ahead of the decision
    # layer because the classifier has no action for "about the engine"; its
    # yes/no is a STAGED offer (scoped, like the completion offer), and a
    # "yes" adds the recipe's steps to THIS plan and guides the first one —
    # the operator is never sent to the dashboard or a separate job (§17.1145:
    # the first cut opened a walkthrough job; "It should just assist within
    # the plan").
    from app.modules import engine_setup as _es
    _setup_offer = await _es.get_pending_setup_offer(session_id=session_id, db=db)
    if _setup_offer:
        if assist_policy.looks_like_confirmation(text_):
            _rid = _setup_offer["recipe_id"]
            _recipe = _es.BY_ID[_rid]
            await _es.clear_pending_setup_offer(session_id=session_id, db=db)
            yield _ev(ASSIST_TURN_STATUS, {"text": "➕ Adding its steps to this plan…"})
            try:
                _added = await _es.add_recipe_to_plan(db, session_id, _recipe, before_node_key=node_key,
                                                      replace=bool(_setup_offer.get("replace")))
                _steps = (_added or {}).get("steps") or []
                _lines = "\n".join(f"- **{st.get('node_key')}**: {st.get('title')}" for st in _steps)
                _anchor = f" before **{node_key}**" if node_key else ""
                _retired = (_added or {}).get("retired") or []
                _pre = f"⏩ Retired the older steps {', '.join(_retired)}.\n" if _retired else ""
                _kn = (_added or {}).get("known") or {}
                _filled = ", ".join(k.replace("_", " ") for k, v in _kn.items() if v)
                _post = (f"\nFilled in from what I already know: {_filled}." if _filled else "")
                if (_added or {}).get("registered"):
                    _post += " The engine has registered the runner on its side already."
                yield _ev(ASSIST_TURN_STATUS, {
                    "text": (f"{_pre}➕ Added {len(_steps)} steps{_anchor}, in order:\n{_lines}\n"
                             f"Starting with the first; we return to your step after.{_post}")})
                logger.info("engine_capability_steps_added sid=%s recipe=%s steps=%d first=%s",
                            session_id, _rid, len(_steps), (_added or {}).get("node_key"))
                async for e in _claim_and_guide(session_id, (_added or {}).get("node_key"), history, db, orient=False):
                    yield e
                handled["v"] = "setup_recipe_added"
                return
            except Exception as exc:
                logger.warning("setup_offer_add_failed sid=%s recipe=%s err=%r", session_id, _rid, exc)
                _reply = (f"I could not add the steps ({str(exc)[:160]}). Tell me again and I will try once more.")
                yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": _reply})
                try:
                    await assist_agent.capture_assistant_reply(
                        session_id=session_id, node_key=node_key, kind="ask", content=_reply, db=db)
                except Exception:
                    logger.warning("setup_offer_capture_failed sid=%s", session_id)
                handled["v"] = "setup_recipe_add_failed"
                return
        if assist_policy.looks_like_decline(text_):
            await _es.clear_pending_setup_offer(session_id=session_id, db=db)
            _reply = "Understood — leaving it off. Ask again whenever you want it added to the plan."
            yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": _reply})
            try:
                await assist_agent.capture_assistant_reply(
                    session_id=session_id, node_key=node_key, kind="ask", content=_reply, db=db)
            except Exception:
                logger.warning("setup_offer_capture_failed sid=%s", session_id)
            handled["v"] = "setup_recipe_declined"
            return
        # anything else supersedes the offer — the operator has moved on
        await _es.clear_pending_setup_offer(session_id=session_id, db=db)
    _recipe = _es.match_recipe(text_)
    if _recipe is not None:
        yield _ev(ASSIST_TURN_ROUTED, {"action": "ask", "override": "engine_capability"})
        _status, _detail = "off", ""
        try:
            for _r in await _es.list_recipes(db):
                if _r["id"] == _recipe.id:
                    _status, _detail = _r["status"], _r["status_detail"]
        except Exception as exc:
            logger.warning("engine_capability_status_failed recipe=%s err=%r", _recipe.id, exc)
        _in_plan = await _es.plan_has_recipe(db, session_id, _recipe.id)
        _reply = _es.capability_answer(_recipe, status=_status, detail=_detail, in_plan=_in_plan,
                                       current_step=node_key)
        if _status != "on" and (not _in_plan or _in_plan.get("stale")):
            await _es.stage_setup_offer(session_id=session_id, recipe_id=_recipe.id, db=db,
                                        replace=bool(_in_plan and _in_plan.get("stale")))
        logger.info("engine_capability_answered sid=%s recipe=%s status=%s in_plan=%s",
                    session_id, _recipe.id, _status, bool(_in_plan))
        yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": _reply})
        try:
            await assist_agent.capture_assistant_reply(
                session_id=session_id, node_key=node_key, kind="ask", content=_reply, db=db)
        except Exception:
            logger.warning("engine_capability_capture_failed sid=%s", session_id)
        handled["v"] = "engine_capability"
        return

    # 2b. §17.903 — the operator is BLOCKED, not merely erroring. This runs
    # ahead of the decision layer because being unable to reach the step at
    # all is the dominant fact of the turn: the plan's premise is broken, so
    # any walkthrough for the current step is answering the wrong question.
    # Live failure: "i hit the reboot now and its still hung up" while the
    # pointer sat on "Install PalWorld server" — the next guide opened with
    # `sudo apt update` on a VM whose own Prerequisites said it must be
    # "fully installed and reachable", the exact thing just reported broken.
    if assist_policy.looks_like_blocked(text_):
        async for e in _blocked_flow(session_id, text_, node_key, history, db):
            yield e
        handled["v"] = "blocked"
        return

    # 2. Deterministic orientation (§17.867) — zero model calls.
    if assist_policy.looks_like_whats_next(text_):
        yield _ev(ASSIST_TURN_ROUTED, {"action": "status", "override": "whats_next"})
        async for e in _claim_and_guide(session_id, node_key, history, db,
                                        orient=True):
            yield e
        handled["v"] = "status"
        return

    # 3a. §17.2284 — a session's FIRST message arrives before any step is
    # claimed (the session row starts with no pointer), and the decision
    # needs a step: with none it returned its `no_current_step` fallback
    # before any routing rule ran, so a pasted error fell through to the
    # tracker and the plain walkthrough, and nothing read the paste (live
    # 2026-12-08, session fde3ad18). Claim the step the walkthrough would
    # claim anyway, first, so the paste is decided against it.
    if not node_key:
        node_key = await _claim_first_step(session_id, db) or node_key

    # 3. The unified decision (§17.771 + §17.855 overrides run inside).
    yield _ev(ASSIST_TURN_STATUS, {"text": "Deciding how to act on that…"})
    d: dict = {}
    try:
        from app.modules import assist_decide
        d = await assist_decide.decide_turn(
            session_id=session_id, message=text_, node_key=node_key,
            history=history, db=db,
        ) or {}
    except Exception as exc:
        logger.warning("turn_loop_decide_failed sid=%s err=%r", session_id, exc)
    action = (d.get("action") or "").strip()
    confident = (d.get("confidence") or "low") != "low"
    yield _ev(ASSIST_TURN_ROUTED, {
        "action": action or "fallback",
        "override": d.get("override"),
    })
    impact = (d.get("plan_impact") or "none").strip()
    nk = (str(d.get("node_key") or "").strip() or node_key)

    # 4. Dispatch — mirrors the pipeline's `_dispatch_decision` semantics.
    # §17.1053b — add_step IS the plan change; a reshape tag on it must
    # not divert the turn to the note path (live: "add a step for this"
    # routed add_step + reshape → filed as a note, nothing added).
    if confident and (action == "note" or (impact == "reshape" and action != "add_step")):
        _nout: dict = {}
        async for e in _note(session_id, d, text_, nk, db, out=_nout):
            yield e
        if _resets_current(_nout, nk):
            # §17.1452 — the correction cleared this step's walkthrough: write the corrected one now, rather
            # than leave the operator on a step with nothing to follow (live ADD128 after the .26→.127 note).
            async for e in _claim_and_guide(session_id, nk, history, db, orient=False):
                yield e
        # §17.903 — recording is not answering. A pivot framed as a QUESTION
        # was overridden ask→note, filed, and the turn ENDED — the operator's
        # direct "delete this VM and start over?" got no reply at all, and
        # they pressed Guide out of the silence, straight into a walkthrough
        # whose premise was already broken. The note still gets recorded (the
        # plan impact matters); it just no longer swallows the answer.
        q = (d.get("answer_query") or "").strip()
        if q:
            async for e in _answer(session_id, q, nk, history, db,
                                   status_text="Recorded that — now answering your question…"):
                yield e
        handled["v"] = "note"
        return
    if confident and action == "submit":
        done = False
        blocked_reason = None
        recipe_blocked = False
        recipe_exhausted = False
        elsewhere = False   # §17.1101 — the paste completed other pending step(s)
        _sub: dict = {}
        async for e in _submit(session_id, d, text_, nk, history, db, out=_sub):
            if e[0] == ASSIST_STEP_OUTCOME:
                if e[1].get("status") == "committed":
                    done = True
                elif e[1].get("status") == "committed_elsewhere":
                    elsewhere = True
                elif e[1].get("status") in ("step_incomplete", "verification_failed",
                                            "step_unverified"):  # §17.1016
                    blocked_reason = e[1].get("verify_reason") or "the step's goal isn't met yet"
                    if e[1].get("recipe"):
                        recipe_blocked = True   # §17.1148 — answered by the recipe already
                        recipe_exhausted = bool(e[1].get("exhausted"))   # §17.1149
            yield e
        if done:
            await _clear_completion_confirm(session_id, db)
            async for e in _claim_and_guide(session_id, None, history, db,
                                            orient=False):
                yield e
        elif elsewhere:
            # §17.1101 — the matched steps are committed; re-present the step
            # in focus so the operator continues where they were.
            async for e in _claim_and_guide(session_id, nk, history, db, orient=True):
                yield e
        elif recipe_blocked:
            # §17.1148 — the engine itself established the step is not done
            # (it re-probed the runner / read the installer's verdict) and has
            # already said what to run and paste. No "reply confirm" offer —
            # the engine is not guessing. §17.1149 — when its own knowledge is
            # EXHAUSTED (the same failure after the repair it named), it
            # continues into the fix flow so the model reads the paste for the
            # next thing to check; otherwise the diagnosis stands on its own.
            # ⏩ Skip remains the operator's override.
            if recipe_exhausted:
                async for e in _fix_flow(
                    session_id, nk,
                    (f"{text_}\n\n[The engine re-checked from its own host after this: {blocked_reason}] "
                     "The step is NOT done. From the output above, work out the next thing to check or change "
                     "on the target so the engine host can reach the runner's port — use the concrete values "
                     "it contains."),
                    history, db,
                    status_text="The engine still can't get through — reading what you pasted for the next thing to check…",
                ):
                    yield e
                handled["v"] = "submit_recipe_exhausted"
                return
            handled["v"] = "submit_recipe_blocked"
            return
        elif blocked_reason is not None:
            # §17.951 — OFFER the operator the commit on their word.
            # §17.890 already honours a BARE claim, but the common real
            # shape — evidence plus an assertion, or a long report ending
            # "all of that was downloaded" — takes the evidence path,
            # verifies `incomplete`, and the operator got another fix
            # instead of being asked. Staged BEFORE the fix flow so the
            # invitation leads; they still get the help underneath it if it
            # genuinely is not done.
            _offer_made = False
            # §17.1014 — if the operator just told us they cannot tell,
            # leading with "reply `confirm`" hands the question back to the
            # one person who has already said they cannot answer it. Live
            # (ADD3/T35, 2026-09-11 02:03–02:11): "i believe it is done but
            # am unsure" and "all i could do was add a security group i am
            # unsure where dmz came from" were each answered with the
            # confirm offer, twice, and the operator reported the engine
            # could not help them CHECK. The step's own `## Verify` section
            # is the answer to their actual question and is already stored.
            _check = ""
            if assist_policy.expresses_uncertainty(text_ or ""):
                try:
                    from app.modules import assist_guide  # deferred: cycle-safe
                    _check = await assist_guide.how_to_check_block(
                        session_id=session_id, node_key=nk, db=db)
                except Exception as exc:
                    logger.warning("how_to_check_failed sid=%s err=%r",
                                   session_id, exc)
            _confirm_offer_text = (
                (f"I couldn't verify this step myself — {blocked_reason}\n\n"
                 + _check + "\n\n"
                 "Once you can see the result, paste it and I'll take it "
                 "from there. **If you'd rather I take your word for it, "
                 "reply `confirm`** and I'll mark it complete and move on.")
                if _check else
                (f"I couldn't verify this step myself — {blocked_reason}\n\n"
                 "**If it IS done, reply `confirm`** and I'll mark it "
                 "complete on your word and move to the next step. You "
                 "know your machine; I only see what you paste.\n\n"
                 "If something is still outstanding, here's where I'd "
                 "look next:"))
            # §17.1446 — the "evidence" is the engine's OWN read-only look-up, run through the local runner
            # (`[local-runner] ran the walkthrough's read-only look-up …`): the operator claimed nothing, so
            # there is nothing to take on their word. Live (ADD4 turn 3149): `pct exec 120 -- ip a` came back,
            # was judged "not done", and the operator was told "If it IS done, reply confirm" mid-step.
            # §17.1447 — likewise a paste that ANSWERS the engine's own fix ("run this and tell me what it
            # shows"): 25 of 60 clean post-fix pastes on the native surface were answered "If it IS done,
            # reply confirm" — to output the engine had asked for, not a claim.
            from app.modules.assist_runner_lookup import is_own_lookup
            # §17.2200 — the offer is a question, asked when there is one: the operator said it is done, or
            # the verifier has said "incomplete" twice running on this step (then once per step). An
            # operator's own claim is answered even right after a fix (§17.1447 is about a paste that
            # ANSWERS the fix — it claims nothing).
            _claimed = (assist_policy.claims_completion_in_prose(text_)
                        or assist_policy.hedged_completion_report(text_))
            _own_lookup = is_own_lookup(text_) or (not _claimed and bool(
                assist_policy._compute_signals(text_ or "", history)["last_assistant_was_fix"]))
            _run, _offered = await _confirm_offer_state(session_id, nk, db)
            _worth_asking = assist_policy.should_offer_completion_confirm(
                claimed=_claimed, incomplete_run=_run, offered_on_step=_offered)
            if _own_lookup:
                logger.info("completion_confirm_offer_skipped_answers_engine sid=%s nk=%s", session_id, nk)
            elif not _worth_asking:
                logger.info("completion_confirm_offer_skipped_not_asked sid=%s nk=%s incomplete_run=%d "
                            "offered_on_step=%s", session_id, nk, _run, _offered)
            else:
                try:
                    from app.modules import assist_notes
                    await assist_notes.stage_completion_confirm(
                        session_id=session_id, node_key=nk,
                        reason=blocked_reason, db=db)
                    yield _ev(ASSIST_ANSWER,
                              {"kind": "ask", "text": _confirm_offer_text})
                except Exception as exc:
                    logger.warning("completion_confirm_offer_failed sid=%s err=%r",
                                   session_id, exc)
                else:
                    # §17.952 — the offer is a QUESTION awaiting an answer, so it
                    # has to survive a reload like every other substantive reply
                    # (§17.873). It did not: staging recorded THAT the engine
                    # asked (session metadata), the transcript never recorded
                    # WHAT it asked. The SPA renders the streamed bubble into
                    # `ephemeralTail` only, and rebuilds from `assist_turns` on
                    # every reload — so the invitation evaporated and the
                    # operator was left reading a run of fixes, with no sign the
                    # engine had ever offered to take their word. Live on
                    # 2026-09-06: staged three times (T29 11:37, T29 11:40,
                    # T31 12:09), present in ZERO of the session's 584 turns;
                    # the operator gave up and forced T29 with the Done button.
                    try:
                        await assist_agent.capture_assistant_reply(
                            session_id=session_id, node_key=nk, kind="ask",
                            content=_confirm_offer_text, db=db,
                        )
                    except Exception:
                        logger.warning(
                            "completion_confirm_capture_failed sid=%s", session_id)
                    _offer_made = True
            # §17.884 — a blocked submit must NEVER dead-end. Live incident:
            # the operator ran the discovery command the engine asked for,
            # pasted the ground truth back, the verifier (correctly) said
            # "step not complete" — and the turn ENDED, discarding the very
            # information the engine had requested. Continue into the fix
            # flow seeded with the evidence + the verifier's reason: the
            # pasted values are now provenance-legal grounding, so the next
            # command can use them directly.
            # §17.953 — the offer leads (for anyone reading top-down) and a
            # one-liner closes the reply, where the eye actually lands in a
            # chat pinned to its bottom. §17.1056 — that closer is the fix's
            # last line, not a third bubble.
            _nudge = ("↩︎ Or — if this step is in fact already done on "
                      "your machine, reply `confirm` and I'll mark it "
                      "complete and move to the next one.") if _offer_made else None
            # §17.2200 — without the offer, a step with a goal ledger closes on what is still missing.
            from app.modules import assist_goal_ledger as _gl
            _verdict = _sub.get("verdict") or {}
            _ledger = _verdict.get("goal_ledger") if isinstance(_verdict.get("goal_ledger"), dict) else None
            if _nudge is None and _ledger:
                _nudge = _gl.progress_line(_ledger) or None
            # §17.2200 — an 'incomplete' verdict on a paste that PROVED a new goal of a multi-goal step is
            # answered from the ledger: what is proven, what is left, and the verifier's own next move. A
            # full fix pass (research + diagnosis, ~32 s and ~7 model calls measured) runs on a 'failed'
            # verdict, or when an incomplete paste moved nothing.
            _new = [g for g in (_verdict.get("goals_proven_now") or []) if isinstance(g, str)]
            _left = _gl.missing(_ledger)
            if _verdict.get("outcome") == "incomplete" and _ledger and _left and _new:
                _reply = ledger_progress_reply(nk, _ledger, _new, _verdict.get("suggestion") or "")
                if _offer_made and _nudge:
                    _reply = _reply.rstrip() + "\n\n---\n" + _nudge
                yield _ev(ASSIST_ANSWER, {"kind": "verify", "text": _reply})
                try:   # §17.873 — answers outlive the run row
                    await assist_agent.capture_assistant_reply(
                        session_id=session_id, node_key=nk, kind="verify", content=_reply, db=db)
                except Exception:
                    logger.warning("ledger_progress_capture_failed sid=%s", session_id)
                logger.info("assist_incomplete_answered_from_ledger sid=%s nk=%s new=%d left=%d",
                            session_id, nk, len(_new), len(_left))
                handled["v"] = "submit_ledger_progress"
                return
            async for e in _fix_flow(
                session_id, nk,
                (f"{text_}\n\n[Progress noted, but the step is not complete "
                 f"yet — verifier: {blocked_reason}] Continue from the "
                 "output above: use the concrete values it contains."),
                history, db,
                status_text="Good progress — the step isn't finished yet, so I'm working out your next move from what you just pasted…",
                trailer=_nudge,
            ):
                yield e
        handled["v"] = "submit"
        return
    if confident and action == "skip" and d.get("park"):   # §17.2196
        async for e in _park_flow(session_id, nk, history, db, request=text_):
            yield e
        handled["v"] = "park"
        return
    if confident and action == "skip":
        # §17.886(#2) — explicit skip was silently answered with a re-guide.
        from app.routers.assist import AssistSubmitInput, assist_submit
        try:
            yield _ev(ASSIST_TURN_STATUS, {"text": "⏩ Skipping this step (recorded — you can revisit it later)…"})
            _skip_res = await assist_submit(
                session_id,
                AssistSubmitInput(node_key=nk, output=text_, action="skip",
                                  history=history),
                db=db,
            )
            # §17.2522 — report what HAPPENED: under auto_on_skip / auto_all_remaining the skip is a handoff
            if (_skip_res or {}).get("status") == "auto_handoff":
                _all = _skip_res.get("handoff_mode") == "all_remaining"
                yield _ev(ASSIST_STEP_OUTCOME, {"node_key": nk, "status": "handed_off"})
                yield _ev(ASSIST_TURN_STATUS, {"text": (
                    f"🤝 This session's handoff policy is **{_skip_res.get('handoff_policy')}**, so skipping "
                    + ("handed **the rest of the plan** to the engine to run on its own." if _all else
                       f"handed **{nk}** to the engine to run on its own; I'll pick up with you after it.")
                    + " Say **pause** if that is not what you wanted.")})
                if _all:
                    handled["v"] = "skip"
                    return
            else:
                yield _ev(ASSIST_STEP_OUTCOME, {"node_key": nk, "status": "skipped"})
            async for e in _claim_and_guide(session_id, None, history, db, orient=False):
                yield e
        except Exception as exc:
            yield _ev(ASSIST_TURN_STATUS, {"text": f"Couldn't skip that step ({exc}). It stays open."})
        handled["v"] = "skip"
        return
    if confident and action in ("advance", "finalize"):
        # §17.886(#2) — run the tracker reconcile, then honor EVERY result
        # action (the old code matched only 'advanced', so 'finalized' and
        # 'added_step' re-guided the stale node).
        async for e in _track_then_continue(session_id, text_, nk, history, db):
            yield e
        handled["v"] = action
        return
    if confident and action == "pause":
        from app.routers.assist import assist_pause
        try:
            await assist_pause(session_id, db=db)
            yield _ev(ASSIST_TURN_STATUS, {"text": "⏸ Session paused — say \"resume\" whenever you're ready and we'll pick up exactly here."})
        except Exception as exc:
            yield _ev(ASSIST_TURN_STATUS, {"text": f"Couldn't pause ({exc})."})
        handled["v"] = "pause"
        return
    if confident and action == "add_step":
        from app.routers.assist import AssistAddStepInput, assist_add_step
        try:
            yield _ev(ASSIST_TURN_STATUS, {"text": "➕ Adding that as its own step…"})
            res = await assist_add_step(
                session_id, AssistAddStepInput(request=text_, before_node_key=nk), db=db,
            )
            new_nk = (res or {}).get("node_key")
            # §17.1053 — name what was inserted (one step or a chain), so a
            # proposal of several fixes reads as several steps, not as the
            # first one silently swallowing the rest.
            _steps = (res or {}).get("steps") or []
            # §17.2195 — a step already open in the plan is used, not added again; say which.
            _was = lambda st: " _(already in your plan — using it)_" if st.get("reused") else ""  # noqa: E731
            if _steps and all(st.get("reused") for st in _steps):
                yield _ev(ASSIST_TURN_STATUS, {
                    "text": ("↪ That's already in your plan: "
                             + ", ".join(f"**{st.get('node_key')}** ({st.get('title')})" for st in _steps)
                             + f" — doing it first, then back to **{nk}**.")})
            elif len(_steps) > 1:
                _lines = "\n".join(
                    f"- **{st.get('node_key')}**: {st.get('title')}{_was(st)}" for st in _steps)
                yield _ev(ASSIST_TURN_STATUS, {
                    "text": (f"➕ Added {len(_steps)} steps before **{nk}**, in order:\n"
                             f"{_lines}\nStarting with the first.")})
            elif _steps:
                yield _ev(ASSIST_TURN_STATUS, {
                    "text": (f"➕ Added a step: **{_steps[0].get('title')}** — we'll do "
                             f"this first, then return to **{nk}**.")})
            async for e in _claim_and_guide(session_id, new_nk, history, db, orient=False):
                yield e
        except Exception as exc:
            yield _ev(ASSIST_TURN_STATUS, {"text": f"Couldn't add the step ({exc}) — tell me again with a bit more detail."})
        handled["v"] = "add_step"
        return
    if confident and action == "handoff":
        yield _ev(ASSIST_TURN_STATUS, {"text": "🤝 To hand this step to the engine, press the step's Handoff button in the panel — chat-initiated handoff isn't wired yet, and I'd rather tell you that than pretend."})
        handled["v"] = "handoff"
        return
    if confident and action == "explain_plan":
        # §17.2517 — the plan is the session's STEPS (list_steps: title + status, plan order). This read
        # the inputs checklist under keys it never had ('steps'/'checklist' — it returns 'items', and only
        # decision/gather rows), so the answer was always the bare header.
        from app.modules import assist_agent as _aa_plan
        try:
            steps = await _aa_plan.list_steps(session_id=session_id, db=db)
            yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": render_plan(steps, nk)})
        except Exception as exc:
            yield _ev(ASSIST_TURN_STATUS, {"text": f"Couldn't render the plan ({exc})."})
        handled["v"] = "explain_plan"
        return
    if confident and action in ("set_env", "set_verbosity"):
        import re as _re2
        from app.routers.assist import AssistEnvInput, assist_set_env
        subs = dict(_re2.findall(r"(?<!\w)[^\W_A-Za-z]*([A-Za-z_]\w*)=(\S+)", text_))
        verb = ("terse" if "terse" in text_.lower() else
                "detailed" if "detail" in text_.lower() else
                "normal" if action == "set_verbosity" else None)
        if not subs and verb is None:
            # §17.1450 — a fact stated in prose ("caddy (ct 120) is at 192.168.50.127, not 192.168.50.26.")
            # carries no KEY=value to pin and no verbosity: there is nothing for set_env to set. It is a
            # note — recorded, and its correction applied to the steps ahead (§17.1045). Live (ADD128,
            # turn 3165): it reached here, `substitutions=None` failed AssistEnvInput's validation, and
            # the operator read "Couldn't update the environment (1 validation error …)".
            _replied = False
            _nout: dict = {}
            async for e in _note(session_id, {**d, "note_kind": d.get("note_kind") or "note"}, text_, nk, db,
                                 out=_nout):
                _replied = _replied or (e[0] == ASSIST_ANSWER)
                yield e
            if _resets_current(_nout, nk):
                async for e in _claim_and_guide(session_id, nk, history, db, orient=False):  # §17.1452
                    yield e
            if not _replied:
                # the operator must see an answer that survives a reload, not only a status line
                async for e in _durable_note(session_id, nk, "📝 Noted — recorded for this step. Nothing in the "
                                             "steps ahead needed changing.", db):
                    yield e
            handled["v"] = "set_env_as_note"
            return
        try:
            _env_res = await assist_set_env(
                session_id,
                AssistEnvInput(substitutions=subs, verbosity=verb),
                db=db,
            )
            yield _ev(ASSIST_TURN_STATUS, {"text": "Noted — environment updated."})
            async for e in _reconciliation_note(session_id, nk, _env_res, db):  # §17.1046
                yield e
        except Exception as exc:
            logger.warning("turn_set_env_failed sid=%s err=%r", session_id, exc)
            async for e in _durable_note(session_id, nk, "⚠️ I couldn't save that to the environment — nothing "
                                         "was changed. Say it again in a sentence and I'll record it as a note.", db):
                yield e
        handled["v"] = "set_env"
        return
    if confident and action == "fix":
        # §17.874 — fixes are RESEARCH-BACKED, unconditionally. The live
        # incident: two consecutive fixes cycled GUESSED Servarr repo URLs
        # from training memory while the operator's paste showed the
        # keyring downloading as ASCII text (an error page) — the current
        # correct apt instructions are a fact only live research can
        # supply. The operator's standing requirement: unsure → research →
        # derive from up-to-date information. Costs ~a minute; the status
        # frame carries it.
        _stuck, _prev = await _stuck_signal(session_id, nk, text_, db)   # §17.2196
        if d.get("override") == "different_approach":   # §17.2200 — the operator took the offered choice
            text_ = (text_ + "\n\n[Engine note (§17.2200): the operator asked for a DIFFERENT APPROACH after "
                     "this step's fixes went round in circles. Do not continue the previous line of commands "
                     "or a variation of it; work the step's goal by another mechanism or route, and say in one "
                     "line why the earlier one could not get there.]")
        async for e in _fix_flow(
            session_id, nk, text_ + (_park.engine_note(_stuck) if _stuck else ""),  # §17.886(#4) — full paste
            history, db,
            status_text="Diagnosing the error — researching current, up-to-date fixes for it (this can take a minute or two)…",
            park=(_stuck, _prev) if _stuck else None,
            circles_ok=d.get("override") != "different_approach",   # §17.2200
        ):
            yield e
        if impact == "surface":
            async for e in _surface(session_id, d, text_, nk, db):
                yield e
        handled["v"] = "fix"
        return
    if confident and action in ("ask", "question"):
        yield _ev(ASSIST_TURN_STATUS, {"text": "Researching your question against the project's current state — this can take a minute or two…"})
        _stuck, _prev = await _stuck_signal(session_id, nk, text_, db)   # §17.2196
        _q = text_ + _park.engine_note(_stuck) if _stuck else text_
        res = await assist_agent.run_step_research(
            session_id=session_id, node_key=nk,
            question=_q, history=history, db=db,  # §17.886(#4)
            capture_reply=False,  # §17.1136 — persisted once, below, under the resolved key
        )
        answer = (res or {}).get("answer") or ""
        if answer.strip() and _stuck and nk:
            answer, _rep = _park.with_offer(answer, node_key=nk, previous_reply=_prev)
            logger.info("assist_park_offered sid=%s nk=%s kind=%s repeated_lead=%s path=ask",
                        session_id, nk, _stuck["kind"], _rep)
        if answer.strip():
            yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": answer})
            try:  # §17.873 — durable transcript capture (dedupe-safe)
                await assist_agent.capture_assistant_reply(
                    session_id=session_id, node_key=(res or {}).get("node_key") or nk, kind="ask",
                    content=answer, db=db,
                )
            except Exception:
                logger.warning("turn_loop_ask_capture_failed sid=%s", session_id)
        else:
            yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": "I couldn't put together a useful answer for that — try rephrasing, or ask me to guide the current step."})
        if impact == "surface":
            async for e in _surface(session_id, d, text_, nk, db):
                yield e
        handled["v"] = "ask"
        return
    if confident and action == "status":
        async for e in _claim_and_guide(session_id, nk, history, db, orient=True):
            yield e
        handled["v"] = "status"
        return

    # 5a. §17.869 (operator requirement) — UNSURE about a question means
    # RESEARCH, not a walkthrough rerun. When the decision layer couldn't
    # confidently route a question-shaped message, obtain the information
    # instead of guessing: the job-aware research path (§17.650) grounds
    # the answer in the project's own state + retrieval.
    import re as _re
    _questionish = _re.search(
        r"\?\s*$|^(can|could|how|what|why|where|which|who|should|is|are|do|does|will|would)\b",
        text_, _re.IGNORECASE)
    if _questionish:
        yield _ev(ASSIST_TURN_STATUS, {"text": "I'm not certain how to act on that — researching it against the project's current state…"})
        try:
            res = await assist_agent.run_step_research(
                session_id=session_id, node_key=nk, question=text_,
                history=history, db=db,
                capture_reply=False,  # §17.1136
            )
            answer = (res or {}).get("answer") or ""
            if answer.strip():
                yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": answer})
                try:  # §17.873 — durable transcript capture (dedupe-safe)
                    await assist_agent.capture_assistant_reply(
                        session_id=session_id, node_key=(res or {}).get("node_key") or nk, kind="ask",
                        content=answer, db=db,
                    )
                except Exception:
                    logger.warning("turn_loop_research_capture_failed sid=%s", session_id)
                handled["v"] = "research_fallback"
                return
        except Exception as exc:
            logger.warning("turn_loop_research_fallback_failed sid=%s err=%r",
                           session_id, exc)

    # 5b. Fallback (low confidence / unhandled action): the progress
    # tracker, then guidance — the pre-§17.771 default, server-side.
    async for e in _track_then_continue(session_id, text_, nk, history, db):
        yield e
    handled["v"] = "fallback"


_PLAN_DONE = {"committed": "✅", "skipped": "⏭", "handed_off": "🤝"}


def render_plan(steps: list[dict], current: str | None, *, limit: int = 40) -> str:
    """§17.2517 — the 'show me the plan' answer: every step in plan order, its title, done/current marks."""
    if not steps:
        return "**The plan so far:** no steps yet."
    lines = []
    for st in steps[:limit]:
        k = st.get("node_key")
        mark = "👉" if k == current else _PLAN_DONE.get(str(st.get("step_status") or ""), "·")
        lines.append(f"- {mark} {k}: {(st.get('title') or '')[:70]}")
    done = sum(1 for st in steps if st.get("step_status") in _PLAN_DONE)
    more = f"\n…and {len(steps) - limit} more" if len(steps) > limit else ""
    return f"**The plan so far** ({done} of {len(steps)} done):\n" + "\n".join(lines) + more


def _resets_current(out: dict, nk) -> bool:
    """§17.1452 — did this turn's correction clear the walkthrough of the step the operator is on?"""
    rec = ((out or {}).get("res") or {}).get("reconciliation") or {}
    return bool(nk) and nk in (rec.get("guidance_resets") or [])


async def _note(session_id: str, d: dict, text_: str, nk, db, out: dict | None = None) -> AsyncIterator[_Event]:
    yield _ev(ASSIST_TURN_STATUS, {"text": "Recording that and checking whether it changes the plan…"})
    from app.routers.assist import AssistNoteInput, assist_note
    kind = d.get("note_kind") or ("decision" if (d.get("plan_impact") == "reshape") else "note")
    res = await assist_note(
        session_id,
        AssistNoteInput(text=text_, kind=kind, node_key=nk),  # §17.886(#4) — reset-intent regexes need the original words
        db=db,
    )
    if out is not None:
        out["res"] = res
    yield _ev(ASSIST_NOTE_RECORDED, {
        "kind": kind,
        "retracted": len(res.get("retracted_facts") or []),
        "has_proposal": bool(res.get("replan_proposal")),
    })
    async for e in _reconciliation_note(session_id, nk, res, db):  # §17.1045
        yield e
    if res.get("replan_proposal"):
        yield _ev(ASSIST_REPLAN_PROPOSAL, {"proposal": res["replan_proposal"]})


async def _surface(session_id: str, d: dict, text_: str, nk, db) -> AsyncIterator[_Event]:
    """plan_impact=surface, actionable (§17.863): record + impact pass; only a
    concrete proposal surfaces — silence stays silent."""
    try:
        async for e in _note(session_id, d, text_, nk, db):
            if e[0] != ASSIST_TURN_STATUS:  # keep surface quiet unless material
                yield e
    except Exception as exc:
        logger.warning("turn_loop_surface_failed sid=%s err=%r", session_id, exc)



async def _clear_completion_confirm(session_id: str, db) -> None:
    """§17.951 — drop any staged confirmation. Called wherever a step actually
    moves, so a stale "confirm?" can never attach itself to a step the operator
    has since left."""
    try:
        from app.modules import assist_notes
        await assist_notes.clear_pending_completion_confirm(
            session_id=session_id, db=db)
    except Exception as exc:
        logger.warning("completion_confirm_clear_failed sid=%s err=%r", session_id, exc)


async def _recent_advance_message(session_id: str, node_key, db) -> str | None:
    """§17.950 — the operator's most recent words on this step, IF they carry an
    advancement signal.

    Returns None otherwise, which is the common case and keeps Guide me behaving
    exactly as it always has. Deliberately narrow:

      * only the LATEST operator turn on this step is considered — an
        advancement signal from earlier in a long troubleshooting thread has
        already been superseded by whatever came after it;
      * only `message`/`submit` kinds, never a `note`;
      * the signal is `assist_policy.has_advancement_signal`, the same §17.891
        gate the message path uses, so this cannot advance on anything the
        typed path would not.

    Fail-soft: any error returns None and Guide me re-guides.
    """
    if not node_key:
        return None
    try:
        row = (await db.execute(
            _sqltext("""
                SELECT content FROM assist_turns
                 WHERE session_id = :sid AND node_key = :nk
                   AND role = 'operator' AND kind IN ('message', 'submit')
                 ORDER BY created_at DESC, id DESC LIMIT 1
            """),
            {"sid": session_id, "nk": node_key},
        )).mappings().first()
        msg = (row or {}).get("content") or ""
        if msg.strip() and assist_policy.has_advancement_signal(msg):
            logger.info(
                "turn_loop_guide_advance_candidate sid=%s nk=%s msg=%r",
                session_id, node_key, msg[:120])
            return msg
    except Exception as exc:
        logger.warning("guide_advance_probe_failed sid=%s err=%r", session_id, exc)
    return None


async def _track_then_continue(session_id: str, text_: str, nk, history, db) -> AsyncIterator[_Event]:
    """§17.886(#2) — tracker reconcile honoring EVERY result action. A
    `finalize` decision reaches here too: the tracker's own verdict decides
    whether the plan is complete (its `finalized` action), so there is no
    separate flag to pass (§17.1059 — vulture found the one that was)."""
    from app.modules import assist_agent
    from app.routers.assist import AssistInterpretInput, assist_track
    tr = {}
    try:
        yield _ev(ASSIST_TURN_STATUS, {"text": "Checking step progress…"})
        tr = await assist_track(
            session_id, AssistInterpretInput(message=text_, node_key=nk, history=history),
            db=db,
        ) or {}
    except Exception as exc:
        logger.error("turn_loop_track_failed sid=%s err=%r", session_id, exc)
    act = tr.get("action")
    # §17.2144 — a committed outcome names the step the tracker ACTUALLY
    # retired; never the operator's step by default (a refused retire is no
    # commit, and the frame told the SPA it was).
    if act in ("advanced", "finalized") and tr.get("retired_prior_step"):
        yield _ev(ASSIST_STEP_OUTCOME, {
            "node_key": tr["retired_prior_step"], "status": "committed",
        })
    if act == "finalized":
        yield _ev(ASSIST_TURN_STATUS, {"text": "🎉 That was the last step — the project is complete! Compiling the summary is available via the session's Done view."})
        return
    if act == "added_step":
        async for e in _claim_and_guide(session_id, tr.get("node_key"), history, db,
                                        orient=False):
            yield e
        return
    async for e in _claim_and_guide(
        session_id, None if act in ("advanced",) else nk, history, db, orient=False,
    ):
        yield e


async def _answer(session_id: str, question: str, nk, history, db,
                  *, status_text: str) -> AsyncIterator[_Event]:
    """§17.903 — the shared "answer the operator's question" tail.

    Extracted because more than one branch now needs it: a recorded note that
    also asked something, and the blocked flow. Every path that reaches an
    operator turn must leave them with an answer — a branch that records and
    returns is the shape that produced the silent dead end."""
    from app.modules import assist_agent
    yield _ev(ASSIST_TURN_STATUS, {"text": status_text})
    res = None  # §17.1136 — the capture below reads the resolved key even when the helper raised
    try:
        res = await assist_agent.run_step_research(
            session_id=session_id, node_key=nk, question=question,
            history=history, db=db,
            capture_reply=False,  # §17.1136 — persisted once, below, under the resolved key
        )
        answer = (res or {}).get("answer") or ""
    except Exception as exc:
        logger.warning("turn_loop_answer_failed sid=%s err=%r", session_id, exc)
        answer = ""
    if not answer.strip():
        # §17.876 posture — an honest, actionable fallback beats silence, which
        # is the whole point of this function existing.
        answer = ("I couldn't put together a grounded answer for that just now. "
                  "Tell me what you're seeing on screen right now and I'll pick "
                  "it up from there.")
    yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": answer})
    try:  # §17.873 — answers must outlive the run row
        await assist_agent.capture_assistant_reply(
            session_id=session_id, node_key=(res or {}).get("node_key") or nk, kind="ask", content=answer, db=db,
        )
    except Exception:
        logger.warning("turn_loop_answer_capture_failed sid=%s", session_id)


async def _blocked_flow(session_id: str, text_: str, node_key, history, db
                        ) -> AsyncIterator[_Event]:
    """§17.903 — the operator can't reach the current step; work the BLOCKER.

    Three things happen, in this order, and the order is the point:
      1. Say plainly that the step's premise is broken. The operator had been
         handed guidance that assumed the opposite; naming the contradiction is
         what turns "the engine isn't listening" back into a conversation.
      2. Diagnose the blocker itself (research-backed fix flow), seeded with the
         blocker text rather than the step's task — the step is not the problem.
      3. Record it as a plan-affecting note so §17.677 can SURFACE a plan change
         for approval. Operator-confirmed: work the blocker in place, never
         mutate the plan unasked (the §17.891 lesson).
    """
    from app.modules import assist_agent
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    nk = node_key or (sess or {}).get("current_node_key")
    title = ""
    if nk:
        try:
            from sqlalchemy import text as _text
            title = (await db.execute(_text(
                "SELECT n.title FROM dag_nodes n JOIN assist_sessions s "
                "ON s.job_id = n.job_id WHERE s.id = :sid AND n.node_key = :nk"),
                {"sid": session_id, "nk": nk})).scalar() or ""
        except Exception:
            title = ""

    step_label = f"**{nk}: {title}**" if title else (f"**{nk}**" if nk else "this step")
    yield _ev(ASSIST_ANSWER, {"kind": "track", "text": (
        f"⚠️ You're blocked, so {step_label} can't move yet — its starting point "
        f"isn't true right now. I'm working the blocker itself, not the step.")})

    async for e in _fix_flow(
        session_id, nk, text_, history, db,
        status_text="Diagnosing what's actually blocking you — researching current fixes for it (this can take a minute or two)…",
    ):
        yield e

    # The plan may well need to change (a rebuild, an inserted step). Surface it
    # for approval rather than applying it — see the docstring.
    try:
        from app.routers.assist import AssistNoteInput, assist_note
        res = await assist_note(
            session_id,
            # "constraint" is the closest kind the AssistNoteInput Literal
            # allows — a blocker genuinely constrains what the plan can do next,
            # and it rides the same §17.677 impact pass. ("blocker" is not in
            # the enum; passing it would 422 the whole turn.)
            AssistNoteInput(text=text_, kind="constraint", node_key=nk),
            db=db,
        )
        if res.get("replan_proposal"):
            yield _ev(ASSIST_REPLAN_PROPOSAL, {"proposal": res["replan_proposal"]})
    except Exception as exc:
        logger.warning("turn_loop_blocked_note_failed sid=%s err=%r", session_id, exc)


async def _start_state_check(session_id: str, nk, db) -> AsyncIterator[_Event]:
    """§17.1050 — probe phase: one read-only script, staged as pending."""
    from app.modules import assist_agent, assist_state_check as _sc
    yield _ev(ASSIST_TURN_STATUS, {"text": "🩺 Working out what the plan believes about your system and how to check each part (this can take a minute)…"})
    # §17.1051 — a long session has dozens of claims → several model calls;
    # the browser must not sit on one status line for two minutes.
    progress_q: asyncio.Queue = asyncio.Queue()

    async def _progress(batch_i: int, batches: int, so_far: int) -> None:
        await progress_q.put(f"🩺 Building the checks… batch {batch_i} of {batches} ({so_far} so far)")

    # §17.2146 — the build runs CONCURRENTLY with this generator, whose frames
    # the driver flushes on the turn's own session (`_append_frames`); one
    # AsyncSession used by two tasks at once is asyncpg's "another operation
    # is in progress". The build gets its own session (it commits its own
    # staged check), the turn's stays the driver's.
    async def _build_on_own_session() -> dict:
        from app.database import async_session
        async with async_session() as _scdb:
            return await _sc.start_state_check(db=_scdb, session_id=session_id, node_key=nk,
                                               on_progress=_progress)

    task = asyncio.create_task(_build_on_own_session())
    try:
        while not task.done():
            try:
                msg = await asyncio.wait_for(progress_q.get(), timeout=1.0)
                yield _ev(ASSIST_TURN_STATUS, {"text": msg})
            except asyncio.TimeoutError:
                continue
        res = task.result()
    except Exception as exc:
        yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": f"I couldn't start the state check ({exc}). Tell me in your own words what is and is not working."})
        return
    finally:
        _cancel_if_pending(task)
    # §17.1077 — the opt-in local runner closes the loop: run the probes,
    # record them as the operator turn a paste would have been, judge.
    try:
        from app.modules import assist_local_runner as _lr
        _spec = await _lr.runner_spec(db)
    except Exception as exc:
        logger.warning("local_runner_lookup_failed sid=%s err=%r", session_id, exc)
        _spec = None
    if _spec is not None and res.get("probes"):
        yield _ev(ASSIST_TURN_STATUS, {"text": f"🩺 Running {len(res['probes'])} read-only checks through your local runner ({_spec.name})…"})
        _pq: asyncio.Queue = asyncio.Queue()
        async def _lp(i: int, n: int) -> None:
            await _pq.put(f"🩺 Local runner: {i} of {n} checks done…")
        _t = asyncio.create_task(_lr.run_probes(_spec, res["probes"], on_progress=_lp))
        try:
            while not _t.done():
                try:
                    yield _ev(ASSIST_TURN_STATUS, {"text": await asyncio.wait_for(_pq.get(), timeout=1.0)})
                except asyncio.TimeoutError:
                    continue
        finally:
            _cancel_if_pending(_t)
        while not _pq.empty():          # frames the fast tail of the loop left behind
            yield _ev(ASSIST_TURN_STATUS, {"text": _pq.get_nowait()})
        pasted, executed = _t.result()
        if executed:
            record = _lr.transcript_record(executed, pasted)
            _rnk = nk or res.get("node_key")
            try:
                await assist_agent.ingest_turn(session_id=session_id, role="operator", kind="message",
                                               content=record, node_key=_rnk, db=db)
            except Exception:
                logger.warning("local_runner_record_failed sid=%s", session_id)
            logger.warning("local_runner_executed sid=%s node_key=%s probes=%d ok=%d",
                           session_id, _rnk, len(executed), sum(1 for e in executed if e["ok"]))
            # §17.1152 — EVERY batch runs through the runner. Live (23:04 UTC):
            # the runner ran the first 23 of 48 probes and the engine handed the
            # remaining 25 to the operator to paste, in three scripts, over
            # twelve minutes. The per-script budget exists for a human's clipboard.
            # §17.1204 — with ONE exception, and it is not a weakening of that:
            # a probe the runner has already REFUSED. It cannot run there, so the
            # operator's shell is the only thing left; everything the runner can
            # still run, it runs.
            from app.modules import assist_state_check as _sc
            _batches = 1
            # §17.1204 — what the runner could not run, and why. These are
            # missing from the paste for a reason the engine KNOWS, so they keep
            # the check open and go to the operator instead of being re-sent to
            # a runner that has already refused them.
            _blocked = {e["id"]: e.get("why") or "it did not run"
                        for e in executed if not e.get("ran", True)}
            while True:
                _res = await _sc.resolve_state_check(db=db, session_id=session_id, pasted=pasted,
                                                     blocked=_blocked)
                _pend = await _sc.get_pending_state_check(db=db, session_id=session_id) if _res.get("pending") else None
                if not _pend or not _pend.get("probes") or _batches >= 12:
                    break
                # §17.1204 — a probe the runner already refused will not run any
                # better on the next pass; re-sending it costs a round trip and
                # ends in the same refusal. When nothing is left that it CAN
                # run, stop: the pending message is already the paste request.
                _todo = [p for p in _pend["probes"] if p["id"] not in _blocked]
                if not _todo:
                    break
                _batches += 1
                yield _ev(ASSIST_TURN_STATUS, {"text": f"🩺 Batch {_batches}: running {len(_todo)} more read-only checks through your local runner…"})
                _t2 = asyncio.create_task(_lr.run_probes(_spec, _todo, on_progress=_lp))
                try:
                    while not _t2.done():
                        try:
                            yield _ev(ASSIST_TURN_STATUS, {"text": await asyncio.wait_for(_pq.get(), timeout=1.0)})
                        except asyncio.TimeoutError:
                            continue
                finally:
                    _cancel_if_pending(_t2)
                while not _pq.empty():
                    yield _ev(ASSIST_TURN_STATUS, {"text": _pq.get_nowait()})
                pasted, executed = _t2.result()
                if not executed:
                    break
                _blocked.update({e["id"]: e.get("why") or "it did not run"
                                 for e in executed if not e.get("ran", True)})
                try:
                    await assist_agent.ingest_turn(session_id=session_id, role="operator", kind="message",
                                                   content=_lr.transcript_record(executed, pasted), node_key=_rnk, db=db)
                except Exception:
                    logger.warning("local_runner_record_failed sid=%s", session_id)
                logger.warning("local_runner_executed sid=%s node_key=%s probes=%d ok=%d batch=%d",
                               session_id, _rnk, len(executed), sum(1 for e in executed if e["ok"]), _batches)
            # the last resolve's message (final result, or the paste request for what the runner could not run)
            if _res.get("message"):
                yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": _res["message"]})
                try:
                    await assist_agent.capture_assistant_reply(
                        session_id=session_id, node_key=nk, kind="ask", content=_res["message"], db=db)
                except Exception:
                    logger.warning("state_check_result_capture_failed sid=%s", session_id)
            if _res.get("proposal"):
                yield _ev(ASSIST_REPLAN_PROPOSAL, {"proposal": _res["proposal"]})
            return
        yield _ev(ASSIST_TURN_STATUS, {"text": "🩺 The local runner executed nothing — falling back to the paste."})
    # §17.1081 — the paste request is where the operator feels the cost; say
    # once, here, that the engine can carry it (no line when a runner is set).
    _msg = res["message"]
    if res.get("probes"):
        from app.modules.engine_setup import runner_nudge
        _msg = _msg + runner_nudge()
    yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": _msg})
    try:
        await assist_agent.capture_assistant_reply(
            session_id=session_id, node_key=nk, kind="ask", content=_msg, db=db)
    except Exception:
        logger.warning("state_check_capture_failed sid=%s", session_id)


async def _resolve_state_check(session_id: str, nk, pasted: str, history, db,
                               finish: bool = False) -> AsyncIterator[_Event]:
    """§17.1050 — judge phase: verdicts, retractions, staged repairs.
    §17.1138 — a partial paste keeps the check pending (the reply carries the
    next script); ``finish`` closes it with what was answered."""
    from app.modules import assist_agent, assist_state_check as _sc
    yield _ev(ASSIST_TURN_STATUS, {"text": "🩺 Reading the checks against what the plan believes…"})
    res = await _sc.resolve_state_check(db=db, session_id=session_id, pasted=pasted, finish=finish)
    if res.get("message"):
        yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": res["message"]})
        try:
            await assist_agent.capture_assistant_reply(
                session_id=session_id, node_key=nk, kind="ask", content=res["message"], db=db)
        except Exception:
            logger.warning("state_check_result_capture_failed sid=%s", session_id)
    if res.get("proposal"):
        yield _ev(ASSIST_REPLAN_PROPOSAL, {"proposal": res["proposal"]})


async def _reconcile_plan(session_id: str, node_key, db) -> AsyncIterator[_Event]:
    """§17.1104 — run the fact/system-map reconciliation and surface it: a note
    for the steps auto-completed (already done per a confirmed fact), and a
    plan-change proposal for the obsolete/duplicate steps to drop (confirmed)."""
    from app.modules import assist_agent
    try:
        res = await assist_agent.reconcile_plan_against_facts(session_id=session_id, db=db)
    except Exception as exc:
        logger.warning("plan_reconcile_failed sid=%s err=%r", session_id, exc)
        return
    comp = res.get("completed") or []
    if comp:
        lines = "\n".join(f"- ✅ **{c['node_key']}** — {c['title']}" for c in comp)
        msg = ("Reconciled against your confirmed facts — "
               f"{'this step was' if len(comp) == 1 else f'{len(comp)} steps were'} already done, "
               f"marked complete:\n\n{lines}")
        yield _ev(ASSIST_ANSWER, {"kind": "note", "text": msg})
        try:
            await assist_agent.capture_assistant_reply(
                session_id=session_id, node_key=node_key, kind="note", content=msg, db=db)
        except Exception:
            logger.warning("plan_reconcile_note_capture_failed sid=%s", session_id)
    prop = res.get("proposals")
    if prop and prop.get("proposals"):
        yield _ev(ASSIST_REPLAN_PROPOSAL, {"proposal": prop})


async def _stuck_signal(session_id: str, nk, text_: str, db) -> tuple[dict | None, str | None]:
    """§17.2196 — does the operator's message say this can't be done, or repeat one already sent on this
    step? Returns ``(signal, previous_reply)``; fail-soft ``(None, None)``."""
    if not nk:
        return None, None
    from app.modules import assist_park as _park
    try:
        # §17.2202 — every kind the operator's words are stored under (a message the turn submitted is a
        # `submit` row now, not a second copy), legacy double records collapsed.
        from app.modules.assist_turns import recent_operator_words
        async with savepoint(db):
            earlier = await recent_operator_words(session_id=session_id, node_key=nk, limit=10, db=db)
        if earlier and (earlier[0] or "").strip() == text_.strip():
            earlier = earlier[1:]                    # this very message, captured at the top of the turn
        sig = _park.signal(text_, earlier[:8])
        if not sig:
            return None, None
        async with savepoint(db):
            prev = (await db.execute(_sqltext("""
                SELECT content FROM assist_turns
                 WHERE session_id = :sid AND node_key = :nk AND role = 'assistant' AND kind IN ('fix', 'ask', 'guide')
                 ORDER BY id DESC LIMIT 1
            """), {"sid": session_id, "nk": nk})).scalar()
        logger.info("assist_operator_stuck sid=%s nk=%s kind=%s", session_id, nk, sig["kind"])
        return sig, prev
    except Exception as exc:
        logger.warning("assist_stuck_signal_failed sid=%s err=%r", session_id, exc)
        return None, None


async def _park_flow(session_id: str, nk, history, db, request: str = "") -> AsyncIterator[_Event]:
    """§17.2196 — set the step aside: the ordinary skip (dependents may proceed) plus WHY, kept on the step
    and in its friction trail, and a durable reply that says how to bring it back."""
    from app.modules import assist_agent
    from app.modules import assist_park as _park
    from app.routers.assist import AssistSubmitInput, submit_impl
    reason = _park.park_reason(request) or ""   # §17.2204 — a reason given with the request wins
    if not reason:
        try:
            async with savepoint(db):
                from app.modules.assist_turns import recent_operator_words   # §17.2202 — every kind, one per input
                rows = await recent_operator_words(session_id=session_id, node_key=nk, limit=12, db=db)
            reason = next((r.strip() for r in rows if _park.says_not_possible(r or "")), "")
        except Exception as exc:
            logger.warning("assist_park_reason_failed sid=%s err=%r", session_id, exc)
    reason = (reason or "set aside by the operator — it depends on something outside their control")[:400]
    try:
        yield _ev(ASSIST_TURN_STATUS, {"text": f"⏸ Parking {nk}…"})
        # §17.2522 — a park is a skip whatever the handoff policy (never the autonomous executor)
        res = await submit_impl(session_id, AssistSubmitInput(node_key=nk, output=f"Parked: {reason}", action="skip",
                                                              history=history), db=db, auto_handoff=False)
        if (res or {}).get("status") not in ("skipped", None) and not (res or {}).get("no_op"):
            raise RuntimeError(f"the skip came back {res.get('status')!r}, not skipped")
        marked = await db.execute(_sqltext("""
            UPDATE assist_steps SET evidence_meta = evidence_meta || CAST(:m AS jsonb), updated_at = NOW()
             WHERE session_id = :sid AND node_key = :nk AND status = 'skipped'
        """), {"m": _json.dumps({"parked": {"reason": reason}}), "sid": session_id, "nk": nk})
        if getattr(marked, "rowcount", 1) == 0:
            raise RuntimeError("the step is not skipped")
        await assist_agent.record_friction(session_id=session_id, node_key=nk, note=f"parked: {reason}", db=db)
        await db.commit()
        logger.info("assist_step_parked sid=%s nk=%s", session_id, nk)
    except Exception as exc:
        logger.warning("assist_park_failed sid=%s nk=%s err=%r", session_id, nk, exc)
        from app.utils.best_effort import rollback_quietly   # §17.2578 — discard the park's failed writes
        await rollback_quietly(db, where="assist_park", log=logger)
        yield _ev(ASSIST_TURN_STATUS, {"text": f"Couldn't park {nk} ({exc}). It stays open."})
        return
    yield _ev(ASSIST_STEP_OUTCOME, {"node_key": nk, "status": "skipped"})
    async for e in _durable_note(session_id, nk, (
            f"⏸ **Parked {nk}** — {reason}\n\nThe steps that don't need it carry on. When it's unblocked, reply "
            f"**unpark {nk}** and I'll bring it back with a fresh walkthrough."), db):
        yield e
    async for e in _claim_and_guide(session_id, None, history, db, orient=False):
        yield e


async def _unpark_flow(session_id: str, nk: str, history, db) -> AsyncIterator[_Event]:
    """§17.2196 — reopen a PARKED step (only a parked one: "unpark" is not a general reopen) and guide it."""
    from app.modules import assist_agent
    meta = (await db.execute(_sqltext(
        "SELECT status, evidence_meta FROM assist_steps WHERE session_id = :sid AND node_key = :nk"),
        {"sid": session_id, "nk": nk})).mappings().first()
    em = (meta or {}).get("evidence_meta") or {}
    if isinstance(em, str):
        try:
            em = _json.loads(em)
        except Exception:
            em = {}
    if not meta or meta["status"] != "skipped" or not isinstance(em, dict) or not em.get("parked"):
        async for e in _durable_note(session_id, nk, (
                f"**{nk}** isn't parked, so there's nothing to unpark. (Parked steps are the ones you set aside "
                "with **park this**.)"), db):
            yield e
        return
    res = await assist_agent.step_back(session_id=session_id, node_key=nk, db=db)
    if not res:
        async for e in _durable_note(session_id, nk, f"I couldn't bring **{nk}** back just now — try again.", db):
            yield e
        return
    logger.info("assist_step_unparked sid=%s nk=%s", session_id, nk)
    yield _ev(ASSIST_TURN_STATUS, {"text": f"↩ {nk} is back — writing a fresh walkthrough for it…"})
    try:   # it was parked because something changed outside; the stored walkthrough may not fit any more
        async with savepoint(db):
            await db.execute(_sqltext("""
            UPDATE assist_steps SET guidance = NULL, guidance_status = 'none', guidance_generated_at = NULL
                 WHERE session_id = :sid AND node_key = :nk
            """), {"sid": session_id, "nk": nk})
        await db.commit()
    except Exception as exc:
        logger.warning("assist_unpark_guidance_reset_failed sid=%s err=%r", session_id, exc)
    async for e in _claim_and_guide(session_id, nk, history, db, orient=False):
        yield e


async def _fix_flow(session_id: str, nk, error_text: str, history, db,
                    *, status_text: str, trailer: str | None = None,
                    park: tuple | None = None, circles_ok: bool = True) -> AsyncIterator[_Event]:
    """§17.874/884 — the research-backed fix sequence, shared by the fix
    dispatch branch and the incomplete-submit continuation."""
    from app.modules import assist_agent
    # §17.1154 — an ssh failure to a GUEST is answered from the host FIRST:
    # the engine probes (status, guest agent, neighbour/FDB tables for the
    # MAC, ping, the port) through the runner, states the finding, and turns
    # it into the plan step it names (start it / install its OS / enable
    # sshd). Deterministic; the model fix runs only when this has nothing to say.
    try:
        from app.modules import assist_guest_reach as _gr
        _reach = await _gr.check_and_act(db=db, session_id=session_id, node_key=nk, error_text=error_text)
    except Exception as exc:
        logger.warning("guest_reach_failed sid=%s err=%r", session_id, exc)
        _reach = None
    if _reach:   # persisted by the check itself (§17.1099 — one persist per path)
        yield _ev(ASSIST_ANSWER, {"kind": "fix", "text": _reach["text"]})
        if _reach.get("step"):
            async for e in _claim_and_guide(session_id, _reach["step"], history, db, orient=False):
                yield e
        return
    # §17.2200 — the step's fix streak BEFORE this fix (run_step_fix is told not to persist, so the new
    # one is not in it yet). Fail-soft 0.
    _streak = 0
    if nk:
        try:
            _streak, _ = await assist_agent._fix_failure_streak(session_id=session_id, node_key=nk, db=db)
        except Exception as exc:
            logger.warning("fix_streak_read_failed sid=%s err=%r", session_id, exc)
    # §17.1050 — after several fixes on one step, offer the state check BEFORE
    # yet another fix (never forced: the fix still follows).
    try:
        if settings.assist_state_check_enabled and nk:
            from app.modules import assist_state_check as _sc
            if _streak >= settings.assist_state_check_after_fixes and \
                    not await _sc.state_check_done_on_step(db=db, session_id=session_id, node_key=nk):
                _offer = _sc.offer_text(_streak)
                yield _ev(ASSIST_ANSWER, {"kind": "note", "text": _offer})
                logger.info("state_check_offered sid=%s node_key=%s streak=%d", session_id, nk, _streak)
    except Exception as exc:
        logger.warning("state_check_offer_failed sid=%s err=%r", session_id, exc)
    yield _ev(ASSIST_TURN_STATUS, {"text": status_text})
    fix = await assist_agent.run_step_fix(
        session_id=session_id, node_key=nk, error=error_text,
        history=history, research=True,
        capture_reply=False,   # §17.1099 — _fix_flow persists the final (trailer-augmented) copy below; run_step_fix must not also persist, or the fix appears twice
        db=db,
    )
    # §17.876 — honest, actionable fallback (never a silent dead end).
    fix_text = (fix or {}).get("fix") or (
        "I couldn't produce a fix this time — the model returned no "
        "usable answer after several attempts. This is a generation "
        "hiccup, not a verdict on your problem. Press Send again to "
        "retry (research is re-run fresh), or paste just the last "
        "~50 lines of the error output to tighten the context."
    )
    # §17.2200 — going round in circles. Measured: 28% of fixes carried the "Check before you run this"
    # banner and the next reply was another fix 48% of the time (50% without it) — the banner changed
    # nothing; 75 of the 90 were the two classes below, which survive the regeneration exactly when the
    # model has no other route in view. Once the step has burned `assist_fix_streak_threshold` fixes, such a
    # draft is not sent: the operator chooses how to go on. Below the streak, today's banner stands; the
    # gates themselves are untouched (they still decide what is a repeat).
    # Never twice running, and never on the fix the operator asked for by choosing "different approach":
    # the choice is offered once, and the operator's answer to it is honoured.
    _choice = circles_choice(nk, (fix or {}).get("guidance_meta") or {}, _streak) \
        if (circles_ok and (fix or {}).get("fix")) else None
    if _choice and CIRCLES_MARK in (await _last_reply_on_step(session_id, nk, db)):
        _choice = None
    _kind = "fix"
    if _choice:   # it replaces the draft (and its trailer / park line — the choice carries the park offer)
        logger.info("assist_fix_circles_choice sid=%s nk=%s streak=%d", session_id, nk, _streak)
        fix_text, _kind, trailer, park = _choice, "ask", None, None
    if (trailer or "").strip():
        # §17.1056 — the §17.953 closing nudge rides INSIDE the fix (its last
        # line) instead of a third bubble; same words, same place the eye
        # lands, one less message per blocked paste.
        fix_text = fix_text.rstrip() + "\n\n---\n" + trailer.strip()
    if park and nk and (fix or {}).get("fix"):   # §17.2196 — the operator said it can't be done / said it again
        from app.modules import assist_park as _park
        fix_text, _rep = _park.with_offer(fix_text, node_key=nk, previous_reply=park[1])
        logger.info("assist_park_offered sid=%s nk=%s kind=%s repeated_lead=%s path=fix",
                    session_id, nk, park[0]["kind"], _rep)
    yield _ev(ASSIST_ANSWER, {"kind": _kind, "text": fix_text})
    try:  # §17.873 — answers must outlive the run row
        await assist_agent.capture_assistant_reply(
            session_id=session_id, node_key=nk, kind=_kind,
            content=fix_text, db=db,
        )
    except Exception:
        logger.warning("turn_loop_fix_capture_failed sid=%s", session_id)


#: §17.2200 — the opening words of the going-round-in-circles choice (its own repeat guard reads them).
CIRCLES_MARK = "We're going round in circles on"


async def _last_reply_on_step(session_id: str, nk, db) -> str:
    """The engine's most recent reply on this step (fail-soft "")."""
    try:
        async with savepoint(db):
            v = (await db.execute(_sqltext("""
                SELECT content FROM assist_turns
                 WHERE session_id = :sid AND node_key = :nk AND role = 'assistant'
                 ORDER BY id DESC LIMIT 1
            """), {"sid": session_id, "nk": nk})).scalar()
        return v if isinstance(v, str) else ""
    except Exception as exc:
        logger.warning("last_reply_on_step_failed sid=%s err=%r", session_id, exc)
        return ""


def circles_choice(nk, meta: dict, streak: int) -> str | None:
    """§17.2200 — the reply that replaces a fix whose integrity banner says it repeats what this step already
    tried, or re-asks for output the engine already has, once the step's fix streak has reached
    ``assist_fix_streak_threshold``. None otherwise (the fix is sent as before)."""
    if not nk or streak < settings.assist_fix_streak_threshold:
        return None
    repeats = [str(h) for h in (meta.get("repeat_violations") or []) if h]
    reasks = [h for h in (meta.get("redundant_discovery_violations") or [])
              if isinstance(h, dict) and h.get("kind") != "dead_channel" and h.get("command")]
    if not repeats and not reasks:
        return None
    why = []
    if repeats:
        why.append(f"repeat `{repeats[0][:80]}`, which was already tried here without fixing it")
    if reasks:
        why.append(f"ask you to re-run `{str(reasks[0]['command'])[:80]}`, whose answer I already have")
    from app.modules.assist_park import park_offer
    return (
        f"🔁 **{CIRCLES_MARK} {nk}.** After {streak} fixes on this step, my next one would "
        + " and ".join(why) + " — so I'm not sending it. How do you want to go on?\n\n"
        "- reply **different approach** — I drop this line of commands and work the step's goal by another "
        "route;\n"
        f"- {park_offer(nk).removeprefix('⏸ ')}\n"
        "- reply **add a step to** followed by what's in the way (for example \"add a step to fix DNS in the "
        "container\") — the blocker becomes its own step, done first, and then we come back here."
    )


def _is_must_claim_first(exc) -> bool:
    """§17.878 — recognize the recoverable submit refusal (step never claimed)."""
    detail = getattr(exc, "detail", None)
    return "must_claim_first" in (
        str(detail) if detail is not None else str(exc)
    )


async def _submit(session_id: str, d: dict, text_: str, nk, history, db,
                  out: dict | None = None) -> AsyncIterator[_Event]:
    """``out['verdict']`` receives the verifier's verdict (§17.2200 — the blocked-submit reply reads its
    outcome, suggestion and goal ledger)."""
    yield _ev(ASSIST_TURN_STATUS, {"text": "Recording the result and verifying the step…"})
    from app.routers.assist import AssistSubmitInput, assist_submit, assist_next

    async def _try_submit():
        return await assist_submit(
            session_id,
            AssistSubmitInput(node_key=nk, output=text_,  # §17.886(#4) — verbatim, never the decide paraphrase
                              action="submit", history=history),
            db=db,
        )

    try:
        try:
            res = await _try_submit()
        except Exception as exc:
            # §17.878 — SELF-HEAL the unclaimed-step trap. Live incident: the
            # tracker committed T13 and moved the session pointer to T14 without
            # a formal claim (presented_at NULL); guide/fix flowed all day off
            # the pointer, then the operator's SUCCESSFUL install evidence hit
            # the one endpoint that enforces the claim and was refused (409
            # must_claim_first) — the step never committed and the walkthrough
            # replayed ("it backlogged again"). must_claim_first is trivially
            # recoverable: claim (assist_next presents the earliest claimable
            # pending step — the pointer step) and retry ONCE. Any other
            # refusal keeps the §17.863 explain-and-continue behavior.
            if not _is_must_claim_first(exc):
                raise
            yield _ev(ASSIST_TURN_STATUS, {
                "text": "The step wasn't formally claimed (a bookkeeping hiccup, not your result) — claiming it now and recording your result…",
            })
            await assist_next(session_id, db=db)
            res = await _try_submit()
        _sv = (res or {}).get("success_verdict") or {}
        if out is not None:
            out["verdict"] = _sv
        yield _ev(ASSIST_STEP_OUTCOME, {
            "node_key": nk, "status": (res or {}).get("status") or "recorded",
            # §17.884 — the verifier's reason rides the outcome frame so the
            # dispatch can CONTINUE a blocked submit instead of dead-ending.
            "verify_reason": (_sv.get("reason") or ""),
            "recipe": _sv.get("recipe") or "",   # §17.1148 — the ENGINE established this verdict
            "exhausted": bool(_sv.get("exhausted")),   # §17.1149 — …and has nothing further of its own to say
        })
        if _sv.get("recipe") and (res or {}).get("status") in ("step_incomplete", "verification_failed"):
            # §17.1148 — the reason IS the troubleshooting (what the engine
            # checked, the block to paste on the target); say it durably.
            _rtxt = f"⚠ Not done yet — {_sv.get('reason') or _sv.get('summary') or ''}"
            yield _ev(ASSIST_ANSWER, {"kind": "verify", "text": _rtxt})
            try:
                from app.modules import assist_agent as _aa
                await _aa.capture_assistant_reply(
                    session_id=session_id, node_key=nk, kind="verify", content=_rtxt, db=db)
            except Exception:
                logger.warning("recipe_verify_capture_failed sid=%s", session_id)
        # §17.1101 — the paste completed OTHER pending step(s) (the cursor had
        # drifted). Say which, durably, and let the branch re-guide this step.
        if (res or {}).get("status") == "committed_elsewhere":
            _mc = (res or {}).get("matched_commits") or []
            _lines = "\n".join(f"- ✅ **{m['node_key']}** — {m['title']}" for m in _mc)
            _msg = ("That output didn't match the step in focus, but it completes "
                    f"{'this step' if len(_mc) == 1 else f'{len(_mc)} steps'} elsewhere in your "
                    f"plan — marked done:\n\n{_lines}\n\nBack to the current step:")
            yield _ev(ASSIST_ANSWER, {"kind": "note", "text": _msg})
            try:
                from app.modules import assist_agent as _aa
                await _aa.capture_assistant_reply(
                    session_id=session_id, node_key=nk, kind="note", content=_msg, db=db)
            except Exception:
                logger.warning("evidence_match_note_capture_failed sid=%s", session_id)
        async for e in _reconciliation_note(session_id, nk, res, db):  # §17.1043
            yield e
        # §17.889(#3) — a deliberating decision step computed a needs-input
        # question and THREW IT AWAY (rendered as a bare toast). Surface +
        # capture it like any other engine answer.
        dm = (res or {}).get("decision_message") or ""
        if dm.strip() and (res or {}).get("status") == "deliberating":
            yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": dm})
            # §17.1136 (ledger D-4) — NOT captured here: `decision_message` is the
            # deliberation reply run_step_decision already persisted (kind
            # "deliberation") on the way through the submit endpoint. A second
            # capture under the turn's key was the helper-and-caller double persist.
    except Exception as exc:
        # §17.889(#11) — durable answer (status lines vanish at turn end) and an
        # actual continuation instead of a dangling "Continuing…".
        msg = (f"I recorded what you pasted, but the step wouldn't accept it as a "
               f"submission ({exc}). Here's where things stand instead:")
        yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": msg})
        try:
            async for e in _claim_and_guide(session_id, nk, history, db, orient=True):
                yield e
        except Exception:
            logger.warning("turn_loop_refused_submit_orient_failed sid=%s", session_id)


#: §17.2200 — the words every completion offer carries (the bubble and its closing nudge).
CONFIRM_OFFER_MARK = "reply `confirm`"


async def _confirm_offer_state(session_id: str, nk, db) -> tuple[int, bool]:
    """§17.2200 — ``(incomplete verdicts in a row on this step, offer already made on this step)``, read from
    what is already recorded: the step's friction trail (the submit endpoint writes each verdict there before
    the turn loop decides) and the transcript. Fail-soft ``(0, False)`` — the offer is then not made
    unprompted."""
    if not nk:
        return 0, False
    try:
        async with savepoint(db):
            note = (await db.execute(_sqltext(
                "SELECT friction_note FROM assist_steps WHERE session_id = :sid AND node_key = :nk"),
                {"sid": session_id, "nk": nk})).scalar()
            offered = (await db.execute(_sqltext("""
                SELECT EXISTS (SELECT 1 FROM assist_turns
                                WHERE session_id = :sid AND node_key = :nk AND role = 'assistant'
                                  AND position(:mark in content) > 0)
            """), {"sid": session_id, "nk": nk, "mark": CONFIRM_OFFER_MARK})).scalar()
    except Exception as exc:
        logger.warning("completion_confirm_state_failed sid=%s nk=%s err=%r", session_id, nk, exc)
        return 0, False
    return (assist_policy.trailing_incomplete_verdicts(note if isinstance(note, str) else ""),
            offered is True)


def ledger_progress_reply(nk, ledger: dict, proven_now: list, suggestion: str) -> str:
    """§17.2200 — the reply to an incomplete verdict that made progress: what this paste proved, where the
    step stands (the ledger's own line), and ONE next move — the verifier's suggestion, else the first goal
    still to show."""
    from app.modules import assist_goal_ledger as _gl
    left = _gl.missing(ledger)
    nxt = (suggestion or "").strip() or (f"paste the output that shows: {left[0]}." if left else "")
    return (f"✅ **Progress on {nk}** — this paste proved: {'; '.join(proven_now)}.\n\n"
            f"{_gl.progress_line(ledger)}\n\n"
            f"👉 **Next:** {nxt}")


async def _durable_note(session_id: str, nk, text_: str, db) -> AsyncIterator[_Event]:
    """§17.1450 — a reply the transcript keeps. A status frame is never persisted, so a turn that ended on one
    showed the operator nothing after a reload (live ADD128, turn 3165: only their own message remained)."""
    yield _ev(ASSIST_ANSWER, {"kind": "note", "text": text_})
    try:
        from app.modules import assist_agent as _aa
        await _aa.capture_assistant_reply(session_id=session_id, node_key=nk, kind="note", content=text_, db=db)
    except Exception:
        logger.warning("turn_durable_note_capture_failed sid=%s", session_id)


async def _reconciliation_note(session_id: str, nk, res, db) -> AsyncIterator[_Event]:
    """§17.1043 — when a committed step's confirmed fix was applied to the
    plan, say so in the transcript: what changed, in which steps."""
    from app.modules.plan_reconcile import render_note
    rec = (res or {}).get("reconciliation") or {}
    note = render_note(rec)
    if note:
        yield _ev(ASSIST_ANSWER, {"kind": "note", "text": note})
    if rec.get("replan_proposal"):  # §17.1044/1048 — proposals the operator confirms
        yield _ev(ASSIST_REPLAN_PROPOSAL, {"proposal": rec["replan_proposal"]})
    if not note:
        return
    try:
        from app.modules import assist_agent as _aa
        await _aa.capture_assistant_reply(
            session_id=session_id, node_key=nk, kind="note", content=note, db=db)
    except Exception:
        logger.warning("plan_reconcile_note_capture_failed sid=%s", session_id)


async def _claim_and_guide(
    session_id: str, node_key, history, db, *, orient: bool,
) -> AsyncIterator[_Event]:
    """Claim (when needed) → premise-verify → stream the walkthrough. The one
    sequence whose client-side composition caused every 'stuck' report."""
    from app.modules import assist_agent
    from app.routers.assist import assist_next

    sess = await assist_agent.get_session(session_id=session_id, db=db)
    nk = node_key or (sess or {}).get("current_node_key")
    if nk:
        # §17.878/880 — pointer sanity at the guide chokepoint. Two live-hit
        # stale-pointer shapes, both from paths that move state without full
        # bookkeeping:
        #   'pending'  — pointer moved without a formal claim → later submits
        #                409 must_claim_first (§17.878: T14 ran a day unclaimed).
        #                Repair: claim it.
        #   terminal   — step retired (tracker advance / commit race) but the
        #                pointer stayed → every Guide/Done press re-walks the
        #                FINISHED step ("this node is done", §17.880 live
        #                incident). Repair: announce + heal forward into the
        #                normal claim path below (which claims the next step
        #                and re-points the session).
        # generate_step_guidance_stream's §17.639 guard can't cover this: we
        # pass it an explicit node_key, which it honors by contract.
        # Fail-soft: repair must never block the walkthrough.
        try:
            from sqlalchemy import text as _text
            st = (await db.execute(_text(
                "SELECT status FROM assist_steps"
                " WHERE session_id = :sid AND node_key = :nk"),
                {"sid": session_id, "nk": nk})).scalar()
            if st == "pending":
                logger.info("turn_loop_claim_repair sid=%s nk=%s", session_id, nk)
                # §17.1452 — guide the step the claim actually took. The pointer can sit on a step whose
                # dependencies are not done (after ADD4 committed it moved to ADD49, next by plan order);
                # the claim is dependency-gated and took ADD128 — the pointer followed, but this local `nk`
                # stayed ADD49, so ADD49's walkthrough streamed while the session was on ADD128 and the
                # runner's `qm status 110` was then judged against ADD128 ("unrelated").
                _claimed = await assist_next(session_id, db=db)
                _ck = (_claimed or {}).get("node_key")
                if _ck and _ck != nk:
                    logger.info("turn_loop_claim_repair_moved sid=%s from=%s to=%s", session_id, nk, _ck)
                    nk = _ck
            elif st in assist_agent._TERMINAL_STEP_STATUSES:
                logger.info("turn_loop_terminal_pointer_heal sid=%s nk=%s st=%s",
                            session_id, nk, st)
                yield _ev(ASSIST_TURN_STATUS, {
                    "text": f"✅ Step {nk} is already done — moving on to the next step…",
                })
                nk = None
        except Exception as exc:
            # §17.2147 — the repair ran on the TURN'S session; a failure inside
            # it (a raised claim, a lock error) left that transaction aborted,
            # and every later statement of the turn — the guide, the frame
            # flushes — failed with it. The repair commits its own work, so a
            # rollback discards only what failed.
            from app.utils.best_effort import rollback_quietly
            await rollback_quietly(db, where="turn_loop_claim_repair", log=logger)
            logger.warning("turn_loop_claim_repair_failed sid=%s err=%r", session_id, exc)
    if not nk:
        yield _ev(ASSIST_TURN_STATUS, {"text": "Finding the next step and verifying it against what we know…"})
        nxt = await assist_next(session_id, db=db)
        nk = (nxt or {}).get("node_key")
        pc = (nxt or {}).get("premise_check") or {}
        if pc.get("stale"):
            yield _ev(ASSIST_TURN_STATUS, {"text": f"⚠ Before we walk into step {nk}: {pc.get('reason') or 'its premise may be out of date.'}"})
        if not nk:
            # §17.889(#9) — say WHICH terminal state, not a shrug.
            st = (nxt or {}).get("status") or ""
            if st == "completed":
                # §17.955 — same class as §17.952: the single most consequential
                # "you are done" the engine ever emits, and it was streamed into
                # `ephemeralTail` only. On any reload the transcript ended on the
                # last fix, so the one message confirming the project was
                # finished simply was not there.
                _done_text = ("🎉 **Every step in this plan is done — the project is complete.** "
                              "The deliverable has been compiled: open the job's **Output** tab to read it, "
                              "or the **Plan** tab to review what changed along the way. Nothing further "
                              "is waiting on you here.")
                yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": _done_text})
                try:
                    await assist_agent.capture_assistant_reply(
                        session_id=session_id, node_key=None, kind="ask",
                        content=_done_text, db=db,
                    )
                except Exception:
                    logger.warning("project_complete_capture_failed sid=%s",
                                   session_id)
            elif st == "paused":
                yield _ev(ASSIST_TURN_STATUS, {"text": "⏸ This session is paused — say \"resume\" to pick up where you left off."})
            else:
                try:
                    from app.modules.assist_notes import get_pending_replan
                    pend = await get_pending_replan(session_id=session_id, db=db)
                except Exception:
                    pend = None
                if pend:
                    yield _ev(ASSIST_TURN_STATUS, {"text": "A plan-change proposal is waiting for your decision (see the card above) — answer it and we'll continue."})
                else:
                    yield _ev(ASSIST_TURN_STATUS, {"text": "No claimable step right now — a step may be mid-verification; try again in a moment or press Done if you believe the plan is finished."})
            return
    if orient:
        counts = (sess or {}).get("step_counts") or {}
        done = counts.get("committed") or 0
        total = sum(v for v in counts.values() if isinstance(v, int))
        yield _ev(ASSIST_TURN_STATUS, {
            "text": f"📍 You're on step {nk}" + (f" ({done}/{total} done)" if total else "") + ". Here's the current walkthrough:",
        })
    yield _ev(ASSIST_TURN_STATUS, {"text": f"Preparing the walkthrough for {nk}…"})
    async for ev in assist_agent.generate_step_guidance_stream(
        session_id=session_id, node_key=nk, history=history, db=db,
    ):
        if ev.get("type") == "delta":
            yield _ev(ASSIST_GUIDE_DELTA, {"text": ev.get("text") or ""})
        elif ev.get("type") == "replace":   # §17.1165
            yield _ev(ASSIST_GUIDE_REPLACE, {"text": ev.get("text") or "", "reason": ev.get("reason") or ""})
        else:
            if ev.get("status") not in ("ready", "presented", None):
                # §17.889(#12) — a failed generation rendered NOTHING in the
                # SPA ("pressed Guide, saw nothing"). Honest fallback frame.
                yield _ev(ASSIST_ANSWER, {"kind": "ask", "text": "I couldn't generate the walkthrough just now (the model returned nothing usable). Press Guide again to retry — nothing is stuck."})
            yield _ev(ASSIST_GUIDE_DONE, {
                "status": ev.get("status"), "node_key": ev.get("node_key") or nk,   # §17.1149
                "guidance_meta": ev.get("guidance_meta") or {},
                "cached": ev.get("cached", False),
            })
