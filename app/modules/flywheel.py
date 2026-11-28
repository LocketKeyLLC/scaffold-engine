"""§17.576 — learning flywheel.

Turns the engine's own high-grounding deliverables into retrievable exemplars:
  - ``maybe_ingest_exemplar``: at job completion, if the deliverable's grounding
    score clears ``exemplar_min_grounding``, ingest it into RAG tagged
    ``source_type="exemplar"`` (pollution guarded by the grounding threshold +
    RAG's existing 3-tier dedup).
  - ``retrieve_exemplars``: at DAG-plan time, fetch similar exemplars and format
    them as a few-shot "proven prior solutions" block for the planner prompt.

Both fail-soft (never break completion/planning). Ingest is ON by default
(``exemplar_ingest_enabled``, §17.2058); plan-time retrieval is OFF by default
(``exemplar_retrieval_enabled``). Retrieval post-filters on ``source_type`` rather
than touching the RAG retrieval hot path -- but ORDINARY retrieval (``query_rag``)
filters only on ``domain``, so every exemplar in the corpus is also a source any
retrieval in its partition can return, whatever the valve.

§17.2074 — an exemplar leaves with its job. An exemplar is a job's deliverable,
keyed ``source_type="exemplar"`` + ``source_url="job:<id>"``. Nothing ever took one
out: a deleted job (``DELETE /jobs/{id}``) and a withdrawn deliverable
(``execution_compile.retract_deliverable`` -- retry, reopen, a readying skip, ...)
both left it in ``toon_v2``, and a reopened job that re-completed could hold two.
  - ``withdraw_exemplar``: delete the job's exemplar rows. A deliverable that was
    withdrawn or whose job is gone is no longer a proven solution, so the rows are
    DELETED, not superseded (a superseded row is still stored, still matches the
    dedup search, and nothing replaces it).
  - ``schedule_exemplar_withdrawal`` / ``withdraw_exemplar_after_commit``: run it
    in the background, after the caller's transaction commits, so a Milvus round
    trip never holds the job row's lock and a rolled-back retract withdraws nothing.
  - ``maybe_ingest_exemplar`` withdraws the job's previous exemplar before it
    ingests the new one: one job, at most one exemplar.
  - ``find_orphan_exemplars`` / ``delete_exemplar_entries``: the maintenance path
    for rows left behind before this (``scripts/withdraw_orphan_exemplars.py``).
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from app.config import settings

logger = logging.getLogger("scaffold.flywheel")

EXEMPLAR_SOURCE_TYPE = "exemplar"
EXEMPLAR_SOURCE_URL_PREFIX = "job:"
_EXEMPLAR_QUERY_LIMIT = 16_000  # Milvus' per-query cap; exemplars number in the tens
_PENDING_KEY = "flywheel_exemplar_withdrawals"
_LISTENING_KEY = "flywheel_exemplar_listening"
#: Background withdrawals in flight -- held so the loop does not collect them mid-run.
_background: set[asyncio.Task] = set()


def exemplar_source_url(job_id: str) -> str:
    return f"{EXEMPLAR_SOURCE_URL_PREFIX}{job_id}"


def _job_exemplar_filter(job_id: str, *, created_before: int | None = None) -> str:
    from app.utils.milvus_utils import escape_milvus_literal
    expr = (f'source_type == "{EXEMPLAR_SOURCE_TYPE}" and '
            f'source_url == "{escape_milvus_literal(exemplar_source_url(str(job_id)))}"')
    if created_before is not None:
        expr += f" and created_at <= {int(created_before)}"
    return expr


def _delete_ids_sync(client: Any, entry_ids: list[str]) -> None:
    """Delete rows by primary key (the staleness sweep's IN-list shape) and flush."""
    from app.modules.rag_pipeline import COLLECTION_NAME
    from app.utils.milvus_utils import escape_milvus_literal
    quoted = ",".join(f'"{escape_milvus_literal(e)}"' for e in entry_ids)
    client.delete(collection_name=COLLECTION_NAME, filter=f"entry_id in [{quoted}]")
    client.flush(collection_name=COLLECTION_NAME)


async def _invalidate_cached_results(domains: set[str]) -> None:
    """Drop cached query results that may still carry the deleted rows."""
    if not settings.cache_rag_results:
        return
    try:
        from app.utils.rag_result_cache import get_rag_result_cache
        cache = get_rag_result_cache()
        targets: list[str | None] = list(sorted(domains)) if domains else [None]
        for d in targets:
            await cache.invalidate_domain(d)
    except Exception as exc:  # fail-open, like the cache itself
        logger.warning("exemplar_cache_invalidate_failed: domains=%s err=%s", sorted(domains), exc)


async def withdraw_exemplar(
    job_id: str, *, reason: str = "", created_before: int | None = None,
) -> int | None:
    """§17.2074 — delete every exemplar row of ``job_id`` from the corpus.

    Returns the number of rows removed (0 when the job had none), or None when the
    corpus could not be reached. Fail-soft: a Milvus that is down never breaks the
    delete, retry or re-ingest that called this; the failure is logged at WARNING
    with the job id, and ``scripts/withdraw_orphan_exemplars.py`` finds what it
    left behind. ``created_before`` (epoch seconds) spares rows written after the
    withdraw was asked for -- a background withdraw that runs late must not take
    the exemplar a re-completion ingested in the meantime. A job with nothing to
    withdraw costs one Strong query; delete + flush run only when rows matched."""
    from app.modules import rag_pipeline as rp
    expr = _job_exemplar_filter(job_id, created_before=created_before)
    loop = asyncio.get_running_loop()
    try:
        client = await loop.run_in_executor(None, rp._get_client)
        if client is None:
            logger.warning("exemplar_withdraw_failed: job=%s reason=%s err=collection unavailable",
                           job_id, reason or "-")
            return None

        def _sync() -> list[dict]:
            rows = client.query(
                collection_name=rp.COLLECTION_NAME, filter=expr,
                output_fields=["entry_id", "domain"], limit=_EXEMPLAR_QUERY_LIMIT,
                consistency_level="Strong",  # see the row an ingest wrote a moment ago
            ) or []
            ids = [r["entry_id"] for r in rows if r.get("entry_id")]
            if ids:
                _delete_ids_sync(client, ids)
            return rows

        rows = await loop.run_in_executor(None, _sync)
    except Exception as exc:  # fail-soft — never break a delete / retry / ingest
        logger.warning("exemplar_withdraw_failed: job=%s reason=%s err=%s", job_id, reason or "-", exc)
        return None
    if rows:
        logger.info("exemplar_withdrawn: job=%s reason=%s rows=%d", job_id, reason or "-", len(rows))
        await _invalidate_cached_results({str(r.get("domain")) for r in rows if r.get("domain")})
    return len(rows)


def schedule_exemplar_withdrawal(job_id: str, *, reason: str = "") -> asyncio.Task | None:
    """Run ``withdraw_exemplar`` in the background (the caller has already committed).

    Rows created after this call are spared (``created_before``), so a late run
    cannot take a re-completion's fresh exemplar."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("exemplar_withdraw_failed: job=%s reason=%s err=no running event loop",
                       job_id, reason or "-")
        return None
    task = loop.create_task(
        withdraw_exemplar(job_id, reason=reason, created_before=int(time.time())),
        name=f"exemplar-withdraw-{str(job_id)[:8]}",
    )
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


def _after_commit(session: Any) -> None:
    pending = session.info.pop(_PENDING_KEY, None) or {}
    for job_id, reason in pending.items():
        schedule_exemplar_withdrawal(job_id, reason=reason)


def _after_rollback(session: Any) -> None:
    session.info.pop(_PENDING_KEY, None)


def withdraw_exemplar_after_commit(db: Any, job_id: str, *, reason: str = "") -> bool:
    """Withdraw ``job_id``'s exemplar once ``db``'s transaction COMMITS.

    For a caller inside a transaction it does not commit itself
    (``retract_deliverable``: "Caller commits"). The withdraw is a Milvus round
    trip; doing it inline would hold the job row ``transition`` locked across the
    network, and a caller that then rolls back would have withdrawn an exemplar
    whose deliverable stayed. So it rides SQLAlchemy's ``after_commit`` session
    event (outermost commits only); ``after_rollback`` drops it. Returns False (and
    does nothing) for a ``db`` that is not a real ``AsyncSession`` -- a test double
    never commits."""
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import AsyncSession
    if not isinstance(db, AsyncSession):
        logger.debug("exemplar_withdraw_not_scheduled: job=%s (no real session to ride)", job_id)
        return False
    sync = db.sync_session
    sync.info.setdefault(_PENDING_KEY, {})[str(job_id)] = reason
    if not sync.info.get(_LISTENING_KEY):
        event.listen(sync, "after_commit", _after_commit)
        event.listen(sync, "after_rollback", _after_rollback)
        sync.info[_LISTENING_KEY] = True
    return True


async def drain_exemplar_withdrawals() -> None:
    """Await the background withdrawals in flight (tests; a graceful shutdown)."""
    while _background:
        await asyncio.gather(*list(_background), return_exceptions=True)


def _job_id_of(source_url: str) -> str | None:
    if not (source_url or "").startswith(EXEMPLAR_SOURCE_URL_PREFIX):
        return None
    raw = source_url[len(EXEMPLAR_SOURCE_URL_PREFIX):]
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        return None


async def list_exemplars() -> list[dict]:
    """Every exemplar row in the corpus: entry_id, source_url, domain, created_at, job_id
    (None when ``source_url`` names no job). Raises when Milvus is unreachable -- a
    maintenance read must not report "none" when it could not look."""
    from app.modules import rag_pipeline as rp
    loop = asyncio.get_running_loop()
    client = await loop.run_in_executor(None, rp._get_client)
    if client is None:
        raise RuntimeError(f"collection {rp.COLLECTION_NAME} unavailable")
    rows = await loop.run_in_executor(None, lambda: client.query(
        collection_name=rp.COLLECTION_NAME,
        filter=f'source_type == "{EXEMPLAR_SOURCE_TYPE}"',
        output_fields=["entry_id", "source_url", "domain", "created_at"],
        limit=_EXEMPLAR_QUERY_LIMIT, consistency_level="Strong",
    )) or []
    if len(rows) >= _EXEMPLAR_QUERY_LIMIT:
        logger.warning("list_exemplars: hit the %d-row query cap; more exemplars may exist",
                       _EXEMPLAR_QUERY_LIMIT)
    return [{
        "entry_id": r.get("entry_id"), "source_url": r.get("source_url") or "",
        "domain": r.get("domain"), "created_at": r.get("created_at"),
        "job_id": _job_id_of(r.get("source_url") or ""),
    } for r in rows]


async def find_orphan_exemplars(db: Any, *, include_not_completed: bool = False) -> list[dict]:
    """Exemplar rows whose job no longer exists in ``jobs`` (reason ``job_missing``;
    a ``source_url`` naming no job is ``no_job_id``). With ``include_not_completed``,
    also rows whose job exists but is no longer ``completed`` (reason
    ``job_<status>``). Read-only on both stores."""
    from sqlalchemy import text
    rows = await list_exemplars()
    ids = sorted({r["job_id"] for r in rows if r["job_id"]})
    status: dict[str, str] = {}
    if ids:
        res = await db.execute(
            text("SELECT id::text AS id, status FROM jobs WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": ids},
        )
        status = {str(m["id"]): str(m["status"]) for m in res.mappings().all()}
    orphans: list[dict] = []
    for r in rows:
        jid = r["job_id"]
        if jid is None:
            reason = "no_job_id"
        elif jid not in status:
            reason = "job_missing"
        elif include_not_completed and status[jid] != "completed":
            reason = f"job_{status[jid]}"
        else:
            continue
        orphans.append({**r, "reason": reason})
    return orphans


async def delete_exemplar_entries(entry_ids: list[str]) -> int:
    """Delete exemplar rows by entry_id (the orphan tool's ``--apply``). Raises on a
    Milvus failure -- the operator asked for this delete and must see it fail."""
    from app.modules import rag_pipeline as rp
    ids = [e for e in entry_ids if e]
    if not ids:
        return 0
    loop = asyncio.get_running_loop()
    client = await loop.run_in_executor(None, rp._get_client)
    if client is None:
        raise RuntimeError(f"collection {rp.COLLECTION_NAME} unavailable")
    await loop.run_in_executor(None, _delete_ids_sync, client, ids)
    await _invalidate_cached_results(set())
    return len(ids)


async def maybe_ingest_exemplar(
    *,
    job_id: str,
    compiled_output: str | None,
    deliverable_kind: str | None,
    grounding_score: float | None,
    domain: str = "eng",
) -> bool:
    """Ingest a completed deliverable as a RAG exemplar when it clears the
    grounding bar. Returns True if an ingest was attempted. Gated by
    ``exemplar_ingest_enabled`` (default ON since §17.2058), fail-soft.

    §17.2074 — the job's previous exemplar is withdrawn first, so one job holds at
    most one exemplar: its current deliverable. The ingest then runs its semantic
    dedup at Strong consistency, so it cannot reject the replacement against the
    row just deleted."""
    if not settings.exemplar_ingest_enabled:
        return False
    if grounding_score is None or grounding_score < settings.exemplar_min_grounding:
        return False
    if (deliverable_kind or "") == "plan_only" or not (compiled_output or "").strip():
        return False  # plans aren't proven solutions; empty output is nothing
    try:
        from app.modules.rag_pipeline import ingest_entries
        await withdraw_exemplar(job_id, reason="re_ingest")
        await ingest_entries(
            [{
                "title": f"Exemplar — job {job_id[:8]} ({deliverable_kind or 'report'})",
                "canonical_text": compiled_output,
                "domain_tags": [EXEMPLAR_SOURCE_TYPE, deliverable_kind or "report"],
                "source_type": EXEMPLAR_SOURCE_TYPE,
                "source_url": f"job:{job_id}",
                "confidence_score": grounding_score,
                "provenance": {
                    "job_id": job_id, "grounding_score": grounding_score,
                    "deliverable_kind": deliverable_kind,
                },
            }],
            domain=domain or "eng",
            strong_dedup=True,
        )
        logger.info(
            "exemplar_ingested: job=%s grounding=%.2f kind=%s domain=%s",
            job_id, grounding_score, deliverable_kind, domain,
        )
        return True
    except Exception as exc:  # fail-soft — never break completion
        logger.warning("exemplar_ingest_failed: job=%s err=%s", job_id, exc)
        return False


async def retrieve_exemplars(
    query: str, *, domain: str | None = None, top_k: int | None = None,
) -> str:
    """Return a formatted "proven prior solutions" block from exemplar entries
    similar to ``query``, or "" (none / disabled / error). Over-fetches then
    post-filters on ``source_type`` so the RAG hot path is untouched."""
    if not settings.exemplar_retrieval_enabled or not (query or "").strip():
        return ""
    k = top_k or settings.exemplar_retrieval_top_k
    try:
        from app.modules.rag_pipeline import query_rag
        resp = await query_rag(query, domain=domain, top_k=max(k * 3, k), skip_rerank=False)
        if resp.get("status") != "ok":
            return ""
        ex = [
            r for r in resp.get("results", [])
            if r.get("source_type") == EXEMPLAR_SOURCE_TYPE
        ][:k]
        if not ex:
            return ""
        blocks = []
        for i, r in enumerate(ex, 1):
            score = float(r.get("confidence_score", 0.0) or 0.0)
            body = (r.get("content") or "")[:1500]
            blocks.append(f"### Proven prior solution {i} (grounding {score:.2f})\n{body}")
        return (
            "## Proven prior solutions (high-grounding deliverables from similar "
            "past jobs — use as reference; ADAPT, do not copy):\n"
            + "\n\n".join(blocks)
            + "\n\n---\n\n"
        )
    except Exception as exc:  # fail-soft — never break planning
        logger.warning("exemplar_retrieve_failed: err=%s", exc)
        return ""
