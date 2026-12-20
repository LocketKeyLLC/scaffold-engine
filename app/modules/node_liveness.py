"""§17.2135 — whether a `running` step still has an executor behind it.

A step goes `running` when an executor claims it and leaves `running` when that
executor writes its result. Before this module nothing recorded that the
executor was still THERE in between: the reaper (``cleanup._REAP_ORPHAN_NODES_SQL``)
read only ``started_at``, so any step running longer than
``node_orphan_threshold_minutes`` (30) went back to ``pending`` while its
executor was mid-call -- and this host lets one node run for
``NODE_TIMEOUT_SECONDS=86400``. The serial loop then saw its own final write
refused (``stale``) and claimed the step again, forever; the parallel frontier
ran it twice, Shell side effects included.

The heartbeat is ``dag_nodes.updated_at`` (kept by ``trg_dag_nodes_updated_at``
on every write, and bumped here explicitly): while ``execute_next_node`` works a
job, :func:`beating` touches every `running` step of that job every
``NODE_HEARTBEAT_SECONDS``. A crashed executor stops beating, so its step ages
out exactly as before; a live one never does, however long its node runs.

The same reading answers the node editor (:func:`owned_running`): a reset of a
step a live executor holds is refused instead of handing it to a second worker.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("scaffold")

#: How often a live executor proves it is alive. Far below every reap threshold (>= 5 min).
NODE_HEARTBEAT_SECONDS: float = 60.0

#: A `running` step whose last write is younger than this has a live executor (three missed beats of slack).
OWNER_FRESH_SECONDS: float = 3 * NODE_HEARTBEAT_SECONDS


def last_beat_sql(alias: str = "") -> str:
    """The time of a running step's last sign of life: its claim, or any write since (the heartbeat among them)."""
    p = f"{alias}." if alias else ""
    return f"GREATEST({p}started_at, COALESCE({p}updated_at, {p}started_at))"

_BEAT_SQL = "UPDATE dag_nodes SET updated_at = NOW() WHERE job_id = :j AND status = 'running'"

# job_id -> [beat task, number of executors in this process working the job]
_beats: dict[str, list] = {}


async def _beat(job_id: str) -> None:
    from app.database import async_session
    while True:
        await asyncio.sleep(NODE_HEARTBEAT_SECONDS)
        try:
            async with async_session() as db:
                await db.execute(text(_BEAT_SQL), {"j": job_id})
                await db.commit()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a missed beat is retried next tick; three in a row and the step may be reaped
            logger.warning("node_heartbeat_failed job=%s err=%r", job_id, exc)


@contextlib.asynccontextmanager
async def beating(job_id: str) -> AsyncIterator[None]:
    """Keep the job's `running` steps alive while the body runs. One beat task per job however many executors
    (parallel workers) are inside; it stops when the last one leaves."""
    key = str(job_id)
    slot = _beats.get(key)
    if slot is None or slot[0].done():
        slot = [asyncio.get_running_loop().create_task(_beat(key), name=f"node-heartbeat-{key[:8]}"), 0]
        _beats[key] = slot
    slot[1] += 1
    try:
        yield
    finally:
        slot[1] -= 1
        if slot[1] <= 0:
            slot[0].cancel()
            if _beats.get(key) is slot:
                _beats.pop(key, None)


def beating_jobs() -> list[str]:
    """The jobs an executor in this process is working right now (test + diagnostics read)."""
    return [k for k, (task, n) in _beats.items() if n > 0 and not task.done()]


async def owned_running(db: AsyncSession, job_id: str, keys: list[str] | set[str]) -> list[str]:
    """The steps among ``keys`` that are `running` under a live executor: the job's run is live (job `running`, or a
    detached run in this process), or the step's last beat is younger than ``OWNER_FRESH_SECONDS``. A step left
    `running` by a run that is over (a cancel, a crash) is not owned and may be reset."""
    keys = sorted({str(k) for k in keys})
    if not keys:
        return []
    from app.modules import run_broker
    run_live = run_broker.is_running(str(job_id))
    rows = (await db.execute(text(
        "SELECT n.node_key FROM dag_nodes n JOIN jobs j ON j.id = n.job_id "  # noqa: S608 — last_beat_sql() constant
        "WHERE n.job_id = :j AND n.node_key = ANY(:keys) AND n.status = 'running' "
        f"  AND (:run_live OR j.status = 'running' OR {last_beat_sql('n')} > NOW() - make_interval(secs => :fresh)) "
        "ORDER BY n.node_key"),
        {"j": str(job_id), "keys": keys, "run_live": run_live, "fresh": float(OWNER_FRESH_SECONDS)},
    )).mappings().all()
    return [str(r["node_key"]) for r in rows]
