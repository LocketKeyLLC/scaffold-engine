"""§17.1007 — detach a run from the HTTP response that started it.

The problem
-----------
``POST /execute/all`` returned ``StreamingResponse(execute_all_nodes(...))``, so
the SSE response *was* the run: Starlette cancels the generator when the client
goes away, ``execute_all_nodes``'s ``finally`` sees ``CancelledError`` and marks
the job cancelled. That is deliberate and it is documented — and it means a
10–25 minute autonomous run is hostage to a browser tab.

The console did what it could with that: a ``beforeunload`` guard, a nav guard
on every hub tab, a confirm dialog. Every one of those is a correct response to
the constraint, and none of them addresses it. Past roughly ten seconds
attention leaves a task and does not come back on its own, so the design
contract has to change from "wait" to "go away, we will tell you" — which is
impossible while leaving destroys the work. The console ends up asking for
twenty minutes of sustained monitoring of a process that almost never needs
intervention, and the operator looks away regardless.

What this does
--------------
The run becomes a background task that owns the generator; the HTTP response
becomes a *subscriber* to its output. Disconnecting drops the subscriber and
leaves the task running. Reconnecting attaches a new subscriber to the same
task — the theater already re-seeds durable node state from ``/exec/status`` on
mount, so a fresh tab shows the truth and then tails live frames.

Cancelling is now something the operator does on purpose, through
``POST /jobs/{id}/cancel``, rather than something that happens because they
closed a tab.

Scope and limits, stated plainly
--------------------------------
* **In-process.** Uvicorn runs single-worker here (``app/run_server.py`` calls
  ``uvicorn.run`` with no ``workers``), so one process owns every run and a
  module-level registry is sufficient. If this ever runs multi-worker, a
  subscriber could land on a worker that does not host the run — it would see
  the durable node state and no live frames. Redis pub/sub is the upgrade path.
* **A restart still kills the run** — the task dies with the process, and
  nothing can resurrect it. Two consequences used to follow from that, and
  neither does now.

  The row it left said ``running`` with no task behind it, invisible as such
  until the stale-job reaper noticed — and on this host the reaper's threshold
  is hours, not the 30 minutes the defaults suggest. ``reconcile_on_startup()``
  settles those rows at boot (§17.1008), so "running" means running.

  And the event log died with the buffer, so the operator got "failed:
  interrupted by a restart" and no account of what the run had actually done.
  §17.1009 mirrors every frame into Redis (capped, expiring, fail-soft) and
  serves it from ``GET /exec/events/{job_id}``, so the record survives even
  though the run does not. Redis being down costs the replay and nothing else:
  every path below works exactly as it did without it.
* **The only entry (§17.2130).** ``start_job`` / ``run_job`` are how a job's
  ``execute_all_nodes`` runs; a ratchet test forbids naming it anywhere else.
  A graceful shutdown (§17.2131) leaves its runs ``running`` for crash-resume.
* **Resumable streams (§17.2134).** Each data frame carries ``id: <epoch>-<seq>``;
  ``subscribe(last_event_id=...)`` resumes after the client's Last-Event-ID.
* **Bounded.** ``MAX_FRAMES`` per run, and finished runs are evicted after
  ``RETAIN_AFTER_END_S`` so a late attacher still sees the terminal frame.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from typing import AsyncGenerator, AsyncIterator, Callable, Iterable

logger = logging.getLogger("scaffold")

#: Redis key holding a run's frames. §17.1009 — the durable half of the buffer.
_REDIS_KEY = "runframes:{job_id}"

#: How long a persisted event log outlives its run. Long enough that an
#: operator returning the next morning to a restart-killed job can still read
#: what it did; short enough that the engine is not a log store.
REPLAY_TTL_S = 86_400

# A long run emits a few frames per node plus progress ticks; 2000 covers a
# 40-node run with room to spare, and caps a runaway producer's memory.
MAX_FRAMES = 2000

# How long a finished run's frames stay attachable. Long enough that a client
# reconnecting through a blip still sees `pipeline_complete`, short enough that
# a busy engine doesn't accumulate dead buffers.
RETAIN_AFTER_END_S = 300.0

# How long a cancel waits for the generator to unwind before returning. The
# operator is holding an HTTP request open on this.
CANCEL_WAIT_S = 10.0


def _is_comment(frame: str) -> bool:
    """A frame of SSE comment lines only (``: keepalive``) — no event, no data.

    §17.2134 — these are transport, not record: the generator's keepalives used
    to be stored in the replay buffer beside real events, so they filled it,
    wrapped it, and threw off every count a reconnecting client made. A
    subscriber gets its keepalives from ``subscribe`` itself now."""
    lines = [ln for ln in frame.splitlines() if ln.strip()]
    return bool(lines) and all(ln.startswith(":") for ln in lines)


class _Run:
    """One detached run: the task, its frames, and whoever is listening.

    §17.2133 — frames carry a sequence number and every subscriber reads them
    through its own cursor. There used to be a bounded queue per subscriber,
    and a subscriber that fell ``MAX_FRAMES`` behind was dropped from the set
    with nothing on its queue: ``subscribe`` then waited on ``queue.get()``
    forever and the tab showed "running" until it was closed. A cursor cannot
    overflow; a subscriber that falls off the back of the buffer is told how
    many frames it missed and carries on from the oldest one kept.
    """

    __slots__ = ("job_id", "task", "frames", "seq", "epoch", "subscribers",
                 "done", "ended_at", "cancelling", "owner")

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        self.task: asyncio.Task | None = None
        self.frames: deque[tuple[int, str]] = deque(maxlen=MAX_FRAMES)
        self.seq = 0
        # §17.2134 — event ids are ``<epoch>-<seq>``. The epoch tells a
        # reconnecting client's Last-Event-ID from another run of the same job
        # (a later run, or one after an engine restart), whose sequence starts
        # again at 1 and must be replayed whole rather than skipped.
        self.epoch = uuid.uuid4().hex[:8]
        self.subscribers: set[asyncio.Event] = set()
        self.done = asyncio.Event()
        self.ended_at: float | None = None
        self.cancelling = False
        #: §17.3033 — the identity of the caller who started this job run (None: the engine's own restart)
        self.owner: str | None = None

    def publish(self, frame: str) -> None:
        if _is_comment(frame):
            return
        self.seq += 1
        framed = f"id: {self.epoch}-{self.seq}\n{frame}"
        self.frames.append((self.seq, framed))
        _persist(self.job_id, framed)
        self._wake()

    def finish(self) -> None:
        self.ended_at = time.monotonic()
        self.done.set()
        self._wake()

    def _wake(self) -> None:
        for wake in list(self.subscribers):
            wake.set()

    def cursor_after(self, last_event_id: str | None) -> int:
        """The sequence a subscriber resumes after: the one in its Last-Event-ID
        when that id belongs to THIS run, else 0 (replay everything kept)."""
        if not last_event_id:
            return 0
        epoch, _, seq = str(last_event_id).strip().partition("-")
        if epoch != self.epoch or not seq.isdigit():
            return 0
        return min(int(seq), self.seq)


_runs: dict[str, _Run] = {}

# ── Durable mirror (§17.1009) ─────────────────────────────────────────
# Best-effort by construction: every entry point swallows its own errors and
# the in-memory path never waits on Redis. A broker that could be broken by a
# cache being down would be a worse broker than one with no cache.
_persist_tasks: set[asyncio.Task] = set()


_redis_client = None
_redis_failed = False


def _redis():
    """One shared client, lazily opened.

    The first version built a NEW client per frame and closed it again. On a
    40-node run that is a few hundred connect/close cycles against Redis to
    write a few hundred short strings — pure churn, on the executor's own loop,
    for a mirror that is supposed to be free. `redis.asyncio.from_url` already
    manages a connection pool; one client for the process is what it is for.

    A single failure to construct the client disables persistence for the
    process rather than retrying on every frame: if Redis is misconfigured, the
    right cost is losing the replay, not paying a failed connect per event.
    """
    global _redis_client, _redis_failed
    if _redis_failed:
        return None
    if _redis_client is not None:
        return _redis_client
    try:
        import redis.asyncio as aioredis

        from app.config import settings

        _redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
        return _redis_client
    except Exception as exc:
        _redis_failed = True
        # §17.3290 — the replay is off for the life of the process from here: said once, not discovered later.
        from app.utils.best_effort import note_swallowed
        note_swallowed("run_broker_replay_disabled", exc, level=logging.WARNING, log=logger)
        return None


#: §17.2375 — ONE writer per event loop, fed in publish order: ``{loop: (queue, task)}``
_writers: dict = {}


def _persist(job_id: str, frame: str) -> None:
    """Mirror one frame to Redis without blocking the run.

    Fire-and-forget: `publish` is called from the executor's own loop, and a
    slow or unreachable Redis must never hold up node execution.

    §17.2375 — through one writer task fed by a queue, so the list is written in PUBLISH order. One task per
    frame raced: each awaited its own pipeline on a pooled client, and when the pool had to open a connection the
    awaits completed out of creation order, so a burst could land in Redis reordered and a replay showed a run's
    events out of sequence.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no running loop (unit tests calling publish directly)
    wkey = (loop, job_id)
    entry = _writers.get(wkey)
    if entry is None or entry[1].done():
        q: asyncio.Queue = asyncio.Queue(maxsize=MAX_FRAMES)
        task = loop.create_task(_writer(wkey, q))
        _persist_tasks.add(task)
        task.add_done_callback(_persist_tasks.discard)
        entry = _writers[wkey] = (q, task)
    try:
        entry[0].put_nowait(frame)
    except asyncio.QueueFull:
        pass                       # a mirror Redis cannot keep up with drops frames; the run itself never waits


#: §17.3290 — the replay mirror's write health. A failed batch used to vanish (`except Exception: pass`): a tab that
#: reattached replayed a run with holes and nothing said why. The FIRST failure after a success is a WARNING (with
#: the job and the frame count); while Redis stays down the rest are DEBUG, and the recovery is one INFO line.
_replay_failing = False


def _replay_write_ok() -> None:
    global _replay_failing
    if _replay_failing:
        _replay_failing = False
        logger.info('event="run_broker_replay_write_recovered"')


def _replay_write_failed(job_id: str, exc: BaseException, frames: int) -> None:
    global _replay_failing
    from app.utils.best_effort import note_swallowed
    note_swallowed("run_broker_replay_write_failed", exc, level=logging.DEBUG if _replay_failing else logging.WARNING,
                   log=logger, job=job_id, frames_lost=frames)
    _replay_failing = True


async def _writer(wkey: tuple, q: "asyncio.Queue") -> None:
    """§17.2375 — one job's frames, in order: everything waiting goes in one pipeline (per-frame RPUSHes in publish
    order, then LTRIM/EXPIRE). One writer per JOB, so a slow write for one run never delays another's; it exits
    when its queue is empty (the check and the exit have no await between them, so `_persist` cannot slip a frame
    into a queue nobody drains). Never raises; a failed write loses that batch only."""
    key = _REDIS_KEY.format(job_id=wkey[1])
    while True:
        batch = [q.get_nowait()]
        while not q.empty():
            batch.append(q.get_nowait())
        client = _redis()
        if client is not None:
            try:
                pipe = client.pipeline()
                for frame in batch:
                    pipe.rpush(key, frame)
                pipe.ltrim(key, -MAX_FRAMES, -1)
                pipe.expire(key, REPLAY_TTL_S)
                await pipe.execute()
                _replay_write_ok()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _replay_write_failed(wkey[1], exc, len(batch))
        if q.empty():
            if _writers.get(wkey, (None, None))[1] is asyncio.current_task():
                _writers.pop(wkey, None)
            return


async def replay(job_id: str) -> list[str]:
    """The persisted frames for a job, oldest first.

    This is what makes a restart-killed run legible: the task is gone and
    cannot come back, but what it did before it died is still readable.
    Returns [] when Redis is unavailable or the log has expired — callers must
    treat an empty list as "no record", never as "nothing happened".
    """
    client = _redis()
    if client is None:
        return []
    try:
        frames = await client.lrange(_REDIS_KEY.format(job_id=job_id), 0, -1)
    except Exception:
        return []
    return _in_sequence(list(frames or []))


def _in_sequence(frames: list[str]) -> list[str]:
    """§17.2375 — belt and braces: frames of ONE run (every `id: <epoch>-<seq>` sharing the epoch) in seq order; any
    other mix is returned as stored."""
    keys = []
    for f in frames:
        head = str(f).split("\n", 1)[0]
        epoch, _, seq = head[4:].partition("-") if head.startswith("id: ") else ("", "", "")
        if not seq.isdigit():
            return frames
        keys.append((epoch, int(seq)))
    if len({e for e, _ in keys}) != 1:
        return frames
    return [f for _, f in sorted(zip(keys, frames, strict=True), key=lambda kv: kv[0][1])]


def frames_after(frames: list[str], last_event_id: str | None) -> list[str]:
    """§17.2134 — persisted frames (``replay``) after a client's Last-Event-ID.

    The replay of a run that has ended carries the same ``id: <epoch>-<seq>``
    lines the live stream did, so a client that reconnects just after the run
    ended is not shown again what it already rendered. An id from another run
    (or none) keeps every frame."""
    epoch, _, seq = str(last_event_id or "").strip().partition("-")
    if not epoch or not seq.isdigit():
        return list(frames)
    last = int(seq)
    out: list[str] = []
    for frame in frames:
        head = frame.split("\n", 1)[0]
        if head.startswith("id: "):
            f_epoch, _, f_seq = head[4:].partition("-")
            if f_epoch == epoch and f_seq.isdigit() and int(f_seq) <= last:
                continue
        out.append(frame)
    return out


def _evict_stale() -> None:
    """Drop finished runs past their retention window. Called on each start —
    no timer to own, and the registry only grows when runs are actually made."""
    now = time.monotonic()
    for job_id, run in list(_runs.items()):
        if run.ended_at is not None and now - run.ended_at > RETAIN_AFTER_END_S:
            _runs.pop(job_id, None)


def live_job_runs_by(identity: str) -> int:
    """§17.3033 — job runs started by ``identity`` that have not ended (the ``concurrent_jobs`` quota's usage)."""
    return sum(1 for r in list(_runs.values()) if r.owner == identity and not r.done.is_set())


def is_running(job_id: str) -> bool:
    run = _runs.get(job_id)
    return bool(run and not run.done.is_set())


def get_run(job_id: str) -> "_Run | None":
    """§17.1120 — the live run for a key (None when none is in flight), so a
    caller outside this module can subscribe without touching `_runs`."""
    run = _runs.get(job_id)
    return run if run is not None and not run.done.is_set() else None


async def _pump(run: _Run, source: AsyncIterator[str]) -> None:
    """Consume the run generator — the ONLY consumer — into the frame buffer."""
    try:
        async for frame in source:
            run.publish(frame)
    except asyncio.CancelledError:
        # An explicit cancel (operator pressed stop, or shutdown). The
        # generator's own finally has already run and settled the job status.
        logger.info("run_broker_cancelled job=%s", run.job_id)
        raise
    except Exception:
        logger.exception("run_broker_pump_failed job=%s", run.job_id)
    finally:
        run.finish()


def start(job_id: str, source_factory: Callable[[], AsyncIterator[str]]) -> _Run:
    """Start a detached run, or return the one already in flight.

    Idempotent by design: two tabs both pressing Run, or a reconnect racing the
    original request, must attach to one run rather than execute the DAG twice.
    """
    _evict_stale()
    existing = _runs.get(job_id)
    if existing is not None and not existing.done.is_set():
        logger.info("run_broker_attach_existing job=%s", job_id)
        return existing

    run = _Run(job_id)
    _runs[job_id] = run
    _stopped_for_shutdown.discard(job_id)
    run.task = asyncio.create_task(_pump(run, source_factory()))
    logger.info("run_broker_started job=%s", job_id)
    return run


def _keepalive_seconds() -> float:
    try:
        from app.config import settings
        return float(settings.sse_keepalive_seconds)
    except Exception:
        return 15.0


async def subscribe(run: _Run, *, last_event_id: str | None = None,
                    keepalive_s: float | None = None) -> AsyncGenerator[str, None]:
    """Yield the run's frames: the backlog first, then live ones.

    Replaying the backlog is what makes a reconnect useful rather than a blank
    event log. It is bounded by ``MAX_FRAMES``; the authoritative node state a
    client needs on attach comes from ``/exec/status``, not from here.

    §17.2134 — ``last_event_id`` (the client's ``Last-Event-ID``) resumes after
    the last frame that client rendered, so a reconnect neither repeats nor
    skips events. Counting frames on the client could not do this: the buffer
    held keepalive comments the client never counted, and once it wrapped the
    count pointed at the wrong frame. A ``: keepalive`` comment is sent after
    ``keepalive_s`` of quiet so a client can tell a quiet run from a dead
    connection.
    """
    cursor = run.cursor_after(last_event_id)
    wait_s = _keepalive_seconds() if keepalive_s is None else keepalive_s
    wake = asyncio.Event()
    run.subscribers.add(wake)
    try:
        while True:
            wake.clear()
            pending = [(s, f) for s, f in list(run.frames) if s > cursor]
            if cursor and pending and pending[0][0] > cursor + 1:
                # Fell off the back of the bounded buffer (§17.2133): say so in
                # the stream and carry on from the oldest frame kept.
                missed = pending[0][0] - cursor - 1
                logger.warning("run_broker_subscriber_lagged job=%s missed=%d", run.job_id, missed)
                yield f": {missed} earlier frame(s) no longer buffered\n\n"
            for s, frame in pending:
                cursor = s
                yield frame
            if run.done.is_set() and cursor >= run.seq:
                return
            try:
                await asyncio.wait_for(wake.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
    finally:
        # A disconnect lands HERE — dropping this subscriber and nothing else.
        # That is the whole change: the run does not notice.
        run.subscribers.discard(wake)


async def cancel(job_id: str) -> bool:
    """Stop a detached run on purpose. Returns True if one was cancelled.

    With the run no longer tied to the response, closing a tab cannot stop it —
    so stopping needs a verb. This is what ``POST /jobs/{id}/cancel`` calls.

    §17.2132 — the run stays live until its task has actually exited. This used
    to call ``finish()`` after the bounded wait whether or not the task had
    unwound, so ``is_running`` said False while the generator was still doing
    its DB cleanup — and a Run pressed in that window started a SECOND run of
    the job beside the dying one. A slow unwind is now reported as
    ``cancelling`` (``run.cancelling``, ``is_cancelling``) and a start in that
    window attaches to the dying run; ``_pump``'s finally is the only place a
    run ends.
    """
    run = _runs.get(job_id)
    if not run or run.done.is_set() or run.task is None:
        return False
    run.cancelling = True
    run.task.cancel("operator_cancel")   # §17.2646 — the reason the cancelled run records
    try:
        # Bounded: `POST /jobs/{id}/cancel` is a request an operator is waiting
        # on, and the generator's unwind does its own DB work. It cannot hang
        # the response. If the task outlives the wait, the cancellation is
        # already delivered and its cleanup (a detached task in
        # execution_agent, by design) still completes on its own.
        await asyncio.wait_for(asyncio.shield(run.task), timeout=CANCEL_WAIT_S)
    except asyncio.TimeoutError:
        logger.warning("run_broker_cancel_slow job=%s — cancelling, unwinding in background", job_id)
    except asyncio.CancelledError:
        pass          # the expected outcome: the task honoured the cancel
    except Exception as exc:
        # §17.3290 — the run ended with an ERROR, not the cancel: said (the line below reads "cancelled" either way).
        from app.utils.best_effort import note_swallowed
        note_swallowed("run_broker_cancel_task_failed", exc, level=logging.WARNING, log=logger, job=job_id)
    logger.info("run_broker_cancel_requested job=%s state=%s", job_id,
                "cancelled" if run.done.is_set() else "cancelling")
    return True


def is_cancelling(job_id: str) -> bool:
    """§17.2132 — a cancel was delivered and the task has not exited yet."""
    run = _runs.get(job_id)
    return bool(run and run.cancelling and not run.done.is_set())


# ── The one way a job's DAG runs (§17.2130) ───────────────────────────
def start_job(job_id: str, *, model_overrides: dict | None = None) -> _Run:
    """Start (or attach to) the detached run of a job's DAG.

    §17.2130 — every caller that runs ``execute_all_nodes`` goes through here.
    Six call sites used to drive the generator themselves — the resume and
    advance SSE responses, the crash-resume drain, the advance chain, the
    decomposition children, the MCP ``run_job`` tool, the assist all-remaining
    handoff — so a closed tab cancelled their run (§17.1007 again), ``POST
    /jobs/{id}/cancel`` could not stop it, ``shutdown_all`` never saw it, and a
    second start on the same job ran the DAG twice. A ratchet
    (tests/test_run_broker_is_the_only_entry_17_2130.py) keeps it that way.
    """
    from app.modules import audit, execution_agent, quotas

    # §17.3033 — a NEW run counts against its caller's concurrent_jobs quota (attaching to a live one does not);
    # QuotaExceeded is the 429 the route returns. No caller in context (a restart) is not limited.
    existing = _runs.get(job_id)
    caller = audit.caller()
    if existing is None or existing.done.is_set():
        quotas.enforce_run_start(caller)
    run = start(job_id, lambda: execution_agent.execute_all_nodes(job_id, model_overrides=model_overrides))
    if caller is not None and getattr(run, "owner", "") is None:   # a stubbed start may hand back anything
        run.owner = caller.identity
    return run


async def run_job(job_id: str, *, model_overrides: dict | None = None) -> _Run:
    """``start_job`` and wait for the run to end — for background callers that
    used to drain the generator inline. Cancelling the caller does not cancel
    the run (that is ``cancel``'s job)."""
    run = start_job(job_id, model_overrides=model_overrides)
    await run.done.wait()
    return run


async def reconcile_on_startup(*, exclude: Iterable[str] = ()) -> None:
    """§17.1008 — settle jobs the previous process left mid-run.

    §17.1106 — ``exclude`` is the set of job ids crash-resume (§17.774) has
    just claimed for relaunch. Both sweeps select ``running|executing``; before
    this parameter existed the reconcile ran second and failed every job the
    resume had just re-driven, on every restart that caught a run in flight.
    The composition lives in ``execution_resume.settle_interrupted_runs`` —
    call THAT from the lifespan, never this and the resume separately.

    Detaching a run from its response means a restart is now the only way to
    lose one, and the row it leaves says ``running`` while nothing is running.
    Every consumer reads that as live: the reaper waits out its threshold
    (hours on this host), ``/exec/status`` reports ``detached_running: false``
    beside a running status, and the operator is told the engine restarted
    mid-run but the job never leaves the active list.

    Runs in-process at lifespan startup, BEFORE anything can start a new run,
    so there is no window where a fresh run could be mistaken for a stale row.
    Marks the job ``failed`` (not ``cancelled``: nobody chose this) with an
    error_summary that says what happened, and fails any node still claiming to
    be running. Fail-soft — a reconciliation problem must never stop boot.
    """
    from sqlalchemy import text

    from app.database import async_session

    from app.modules.execution_resume import MID_RUN_STATUSES
    from app.modules.job_state import sql_status_list

    excluded = [str(j) for j in exclude]
    # §17.1728 — the same "mid-run" as the crash-resume: an idle `executing` plan is not a run to settle.
    mid_run = sql_status_list(MID_RUN_STATUSES)
    try:
        async with async_session() as db:
            if excluded:
                rows = (await db.execute(text(
                    f"SELECT id FROM jobs WHERE status IN ({mid_run}) "  # noqa: S608 — sql_status_list allow-list
                    "AND NOT (id = ANY(:exclude))"
                ), {"exclude": excluded})).scalars().all()
            else:
                rows = (await db.execute(text(
                    f"SELECT id FROM jobs WHERE status IN ({mid_run})"  # noqa: S608 — sql_status_list allow-list
                ))).scalars().all()
            if not rows:
                return
            job_ids = [str(r) for r in rows]
            await db.execute(
                text(f"""
                    UPDATE jobs
                       SET status = 'failed',
                           error_summary = COALESCE(error_summary, '')
                                         || 'interrupted by an engine restart mid-run',
                           updated_at = NOW()
                     WHERE id = ANY(:ids)
                       AND status IN ({mid_run})
                """),  # noqa: S608 — sql_status_list allow-list
                {"ids": job_ids},
            )
            await db.execute(
                text("""
                    UPDATE dag_nodes SET status = 'failed', completed_at = NOW(),
                           last_verification_reason = COALESCE(
                               last_verification_reason,
                               'The engine restarted while this step was running, so its result was never recorded. Retry it.')
                     WHERE job_id = ANY(:ids) AND status = 'running'
                """),
                {"ids": job_ids},
            )
            await db.commit()
            logger.warning(
                "run_broker_reconciled_on_startup: %d job(s) left mid-run by a "
                "previous process settled to failed: %s",
                len(job_ids), ", ".join(job_ids[:10]),
            )
    except Exception:
        logger.exception("run_broker_reconcile_on_startup_failed")


#: §17.2131 — keys whose run ``shutdown_all`` stopped. Per run, not a process
#: flag: a test (or any lifespan) that shuts down must not turn every later
#: cancel in the same process into a "shutdown"; ``start`` clears the key.
_stopped_for_shutdown: set[str] = set()


def stopped_for_shutdown(job_id: str) -> bool:
    """§17.2131 — True when this job's run is being stopped by a graceful
    restart (``shutdown_all``), not by anyone's choice."""
    return job_id in _stopped_for_shutdown


async def shutdown_all() -> None:
    """Stop every in-flight run at process shutdown — WITHOUT settling it.

    §17.2131 — this used to cancel each run the way an operator does, so the
    generator's cleanup moved the job to ``cancelled``: every deploy stranded
    the runs it caught as cancelled, while a hard crash (no cleanup) left them
    ``running`` and crash-resume (§17.774) relaunched them on boot. A graceful
    restart is now no worse than a crash: each run is marked
    ``stopped_for_shutdown`` before its task is cancelled, ``execute_all_nodes``
    names its exit ``shutdown``, its cleanup leaves the job ``running``, and
    the next boot's crash-resume relaunches it (the boot sweep resets the step
    that was running to pending).

    All runs are cancelled at once and waited on together — one bounded wait,
    not ``CANCEL_WAIT_S`` per run.
    """
    live = [r for r in _runs.values() if r.task is not None and not r.done.is_set()]
    for run in live:
        _stopped_for_shutdown.add(run.job_id)
        run.cancelling = True
        run.task.cancel("shutdown")  # type: ignore[union-attr]  # §17.2646 — the reason it records
    if live:
        _done, pending = await asyncio.wait([r.task for r in live if r.task is not None], timeout=CANCEL_WAIT_S)
        if pending:
            logger.warning("run_broker_shutdown_slow: %d run(s) still unwinding", len(pending))
    _runs.clear()
    global _redis_client
    if _redis_client is not None:
        from app.utils.best_effort import best_effort
        with best_effort("run_broker_redis_close_failed", log=logger):   # §17.3290 — shutdown cleanup
            await _redis_client.aclose()
        _redis_client = None
