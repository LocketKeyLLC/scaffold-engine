"""
Ground Truth Browser — read-only Milvus queries for TOON v2 entry browsing.

Endpoints: /gt/list, /gt/search, /gt/detail/{entry_id}, /gt/stats.
"""

import asyncio
import functools
import logging
import re

from fastapi import HTTPException
from pymilvus import MilvusClient

from app.config import settings, VALID_DOMAINS
from app.utils.embedding import embed_query
from app.utils.milvus_utils import get_client, hit_entry_id

logger = logging.getLogger(__name__)

COLLECTION_NAME = "toon_v2"
OUTPUT_FIELDS = [
    "entry_id", "title", "domain_tags", "canonical_text",
    "source_url", "domain", "confidence_score", "source_type",
    "supersedes_id",
]

def _milvus_safe(fn):
    """Convert unexpected Milvus errors into HTTP 503 structured responses."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("milvus_call_failed in %s", fn.__name__)
            raise HTTPException(
                status_code=503,
                detail=f"milvus unavailable: {exc.__class__.__name__}",
            ) from exc
    return wrapper


_ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def validate_entry_id(s: str) -> str:
    """Reject anything that could escape a Milvus expression string."""
    if not isinstance(s, str) or not _ENTRY_ID_RE.match(s):
        raise HTTPException(status_code=400, detail="invalid entry_id")
    return s


def validate_domain(s: str | None) -> str | None:
    """Allowlist-validate a domain against ``VALID_DOMAINS``.

    §17.285 — pre-§17.285 this was a regex sanitizer that rejected
    control chars + ``"`` + ``\\``. That made injection-proofness depend on
    the regex catching every char Milvus's expression parser would
    mis-interpret — a fragile contract. Switched to a strict
    membership check against ``VALID_DOMAINS`` (the same frozenset
    used by partition-key fan-out at ``gt_search`` and by
    ``rag_pipeline._iter_search_domains``). Any input that's not one
    of the 7 known partitions is now a hard 400 — quotes, backslashes,
    and entire injection clauses are rejected by virtue of not being
    in the allowlist.
    """
    if s is None:
        return None
    if not isinstance(s, str) or s not in VALID_DOMAINS:
        raise HTTPException(status_code=400, detail="invalid domain")
    return s


def _get_client() -> "MilvusClient":
    """Connect to Milvus and return the shared client (§17.591)."""
    return get_client(raise_on_missing=True)  # type: ignore[return-value]


def _domain_expr_clause(d: str) -> str:
    """Build a single-domain Milvus expression clause.

    §17.285 — formatter-boundary re-check. ``validate_domain`` runs at
    the request edge; this helper guards against a future refactor that
    routes a domain string into the expression without going through
    that path. If ``d`` isn't in ``VALID_DOMAINS`` (the same allowlist
    the validator uses), raise rather than emit a string that Milvus
    might misparse. Belt-and-braces against drift.
    """
    if d not in VALID_DOMAINS:
        raise HTTPException(status_code=400, detail="invalid domain")
    return f'domain == "{d}"'


def _q(s: str) -> str:
    """Escape a string for a Milvus double-quoted expression literal."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


# §17.854 (audit E1) — safety cap on the global superseded-id scan. A corpus
# with more distinct chains than this could leak a few stale entries into the
# default view (never the reverse — over-inclusion, not the old inversion).
_SUPERSEDED_SCAN_CAP = 4096


def _fetch_superseded_id_set(col) -> set[str]:
    """entry_ids that some NEWER row supersedes — i.e. the stale ancestors.

    An entry is stale iff another row points at it via ``supersedes_id``. The
    latest version of every chain is exactly the row whose id is NOT in this
    set. Mirrors the post-query sweep in rag_pipeline._lookup_superseded, but
    computed collection-wide so the browse filter (and its count/pagination)
    can be expressed as a single ``entry_id not in [...]`` predicate.
    """
    try:
        rows = col.query(
            collection_name=COLLECTION_NAME,
            filter='supersedes_id != ""',
            output_fields=["supersedes_id"],
            limit=_SUPERSEDED_SCAN_CAP,
        )
    except Exception as e:  # fail-open: better to show everything than to invert
        logger.warning("gt_superseded_scan_failed: %s", e)
        return set()
    if len(rows) >= _SUPERSEDED_SCAN_CAP:
        logger.warning(
            "gt_superseded_scan_cap_fired: rows=%d cap=%d — a few stale entries "
            "may remain visible in the default view", len(rows), _SUPERSEDED_SCAN_CAP,
        )
    return {r.get("supersedes_id", "") for r in rows if r.get("supersedes_id")}


def _latest_only_clause(superseded_ids: set[str]) -> str:
    """Milvus fragment that keeps only the LATEST version of each chain.

    §17.854 (audit E1) — the old ``_supersede_clause`` returned
    ``supersedes_id == ""``, which keeps v1 ROOTS and hides every correction,
    so ``/gt`` served the STALEST version by default (the exact inverse of
    intent). Latest = an entry no newer row supersedes, i.e. ``entry_id`` not in
    the pointed-at set. Empty set (or include_history) → no filter.
    """
    if not superseded_ids:
        return ""
    quoted = ", ".join(f'"{_q(s)}"' for s in sorted(superseded_ids))
    return f"entry_id not in [{quoted}]"


def _join_expr(*parts: str) -> str:
    """AND-join non-empty expression fragments."""
    return " && ".join(p for p in parts if p)


def _count_entries(col, expr: str = "") -> int:
    """Accurate row count via count(*) query (vs col.num_entities which lags flush).

    §17.611 (audit #8) — accepts the SAME filter ``expr`` the listing applies so
    ``total``/``total_pages`` reflect the VISIBLE rows. The default ``expr=""``
    (unfiltered grand total) is retained for gt_stats.
    """
    res = col.query(collection_name=COLLECTION_NAME, filter=expr, output_fields=["count(*)"])
    if res and isinstance(res, list):
        return int(res[0].get("count(*)", 0))
    return 0


async def gt_list(
    page: int = 1,
    per_page: int = 20,
    include_history: bool = False,
    domain: str | None = None,
) -> dict:
    """Paginated list of TOON entries.

    By default hides superseded (version-chained) entries; pass
    ``include_history=True`` to see all versions. Optional ``domain``
    filter provides parity with gt_search.
    """
    domain = validate_domain(domain)

    @_milvus_safe
    def _sync() -> dict:
        col = _get_client()
        offset = (page - 1) * per_page

        superseded = set() if include_history else _fetch_superseded_id_set(col)
        expr = _join_expr(
            "entry_id != ''",
            _domain_expr_clause(domain) if domain else "",
            _latest_only_clause(superseded),
        )
        # §17.611 (audit #8) — count with the SAME filter as the page, else
        # total/total_pages overstate visible rows (superseded versions in the
        # default view, or a domain filter) and paginate phantom empty pages.
        total = _count_entries(col, expr)

        results = col.query(
            collection_name=COLLECTION_NAME,
            filter=expr,
            output_fields=OUTPUT_FIELDS,
            limit=per_page,
            offset=offset,
        )

        entries = []
        for r in results:
            content = r.get("canonical_text", "") or ""
            tags_list = r.get("domain_tags", [])
            tags_str = ", ".join(tags_list) if isinstance(tags_list, list) else str(tags_list)
            entries.append({
                "entry_id": r.get("entry_id", ""),
                "title": r.get("title", ""),
                "domain": r.get("domain", ""),
                "tags": tags_str,
                "snippet": content[:120] + "…" if len(content) > 120 else content,
                "confidence": r.get("confidence_score", 0.0),
                "source_type": r.get("source_type", ""),
            })

        return {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": (total + per_page - 1) // per_page,
            "include_history": include_history,
            "entries": entries,
        }

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _sync)


async def gt_search(
    query: str,
    top_k: int = 10,
    domain: str | None = None,
    include_history: bool = False,
) -> dict:
    """Semantic search against TOON entries.

    Milvus 2.5 partition-key isolation rejects searches without a
    `domain == "..."` clause. When domain=None we fan out across all
    VALID_DOMAINS and merge by score (mirrors rag_pipeline pattern).
    By default hides superseded (version-chained) entries.
    """
    domain = validate_domain(domain)
    vector = await embed_query(query)
    if vector is None:
        raise RuntimeError("Empty embedding returned")

    domains_to_search = sorted(VALID_DOMAINS) if domain is None else [domain]

    @_milvus_safe
    def _sync() -> dict:
        col = _get_client()
        search_params = {"metric_type": "COSINE", "params": {"ef": 128, "refine_k": 2}}
        superseded = set() if include_history else _fetch_superseded_id_set(col)
        latest_clause = _latest_only_clause(superseded)
        merged: dict[str, dict] = {}
        for d in domains_to_search:
            expr = _join_expr(
                _domain_expr_clause(d),
                latest_clause,
            )
            results = col.search(
                collection_name=COLLECTION_NAME,
                data=[vector],
                anns_field="dense_vector",
                search_params=search_params,
                limit=top_k,
                output_fields=OUTPUT_FIELDS,
                filter=expr,
            )
            for hits in results:
                for hit in hits:
                    entity = hit["entity"]
                    eid = hit_entry_id(hit)  # §17.2094
                    score = round(hit["distance"], 4)
                    if eid in merged and merged[eid]["score"] >= score:
                        continue
                    tags_list = entity.get("domain_tags", [])
                    tags_str = ", ".join(tags_list) if isinstance(tags_list, list) else str(tags_list)
                    merged[eid] = {
                        "entry_id": eid,
                        "title": entity.get("title", ""),
                        "domain": entity.get("domain", ""),
                        "tags": tags_str,
                        "snippet": (entity.get("canonical_text", "") or "")[:200],
                        "score": score,
                        "confidence": entity.get("confidence_score", 0.0),
                    }
        entries = sorted(merged.values(), key=lambda x: x["score"], reverse=True)[:top_k]
        return {
            "query": query,
            "top_k": top_k,
            "include_history": include_history,
            "domains_searched": domains_to_search,
            "results": entries,
        }

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _sync)


async def gt_detail(entry_id: str) -> dict:
    """Full content of a specific TOON entry.

    Raises:
        HTTPException(400): entry_id fails validation.
        HTTPException(404): entry not found.
    """
    entry_id = validate_entry_id(entry_id)

    @_milvus_safe
    def _sync() -> dict:
        col = _get_client()
        results = col.query(
            collection_name=COLLECTION_NAME,
            filter=f'entry_id == "{entry_id}"',
            output_fields=OUTPUT_FIELDS,
        )

        if not results:
            raise HTTPException(
                status_code=404,
                detail=f"entry {entry_id} not found",
            )

        r = results[0]
        tags_list = r.get("domain_tags", [])
        tags_str = ", ".join(tags_list) if isinstance(tags_list, list) else str(tags_list)
        return {
            "found": True,  # retained for backward-compat with UI
            "entry_id": r.get("entry_id", ""),
            "title": r.get("title", ""),
            "domain": r.get("domain", ""),
            "tags": tags_str,
            "content": r.get("canonical_text", ""),
            "source_url": r.get("source_url", ""),
            "confidence": r.get("confidence_score", 0.0),
            "source_type": r.get("source_type", ""),
            "supersedes_id": r.get("supersedes_id", ""),
        }

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _sync)


async def gt_stats() -> dict:
    """Collection summary: count, domain distribution, tag breakdown.

    Uses paginated scans with ``settings.gt_stats_scan_limit`` per page so
    results aren't silently truncated at PyMilvus' 16384 default. When the
    collection size exceeds the scan budget, ``truncated: true`` is returned.
    """
    @_milvus_safe
    def _sync() -> dict:
        col = _get_client()
        total = _count_entries(col)
        limit = settings.gt_stats_scan_limit

        domains: dict[str, int] = {}
        tags_dist: dict[str, int] = {}
        sources: dict[str, int] = {}

        scanned = 0
        offset = 0
        max_offset = 16384  # Milvus hard cap on offset + limit per query
        last_page_short = False
        hit_offset_cap = False

        while True:
            if offset + limit > max_offset:
                logger.warning(
                    "gt_stats_scan_capped: offset+limit would exceed Milvus max %d",
                    max_offset,
                )
                hit_offset_cap = True
                break

            page = col.query(
                collection_name=COLLECTION_NAME,
                filter="entry_id != ''",
                output_fields=["title", "domain", "domain_tags", "source_type"],
                limit=limit,
                offset=offset,
            )
            if not page:
                break

            for entry in page:
                d = entry.get("domain", "unknown") or "unknown"
                domains[d] = domains.get(d, 0) + 1

                raw_tags = entry.get("domain_tags", [])
                if isinstance(raw_tags, list):
                    for tag in raw_tags:
                        if tag:
                            tags_dist[tag] = tags_dist.get(tag, 0) + 1

                src = entry.get("source_type", "unknown") or "unknown"
                sources[src] = sources.get(src, 0) + 1

            scanned += len(page)
            last_page_short = len(page) < limit
            offset += limit
            if last_page_short:
                break

        truncated = hit_offset_cap
        if truncated:
            logger.warning(
                "gt_stats_truncated: scanned=%d of total=%d", scanned, total,
            )

        return {
            "total_entries": total,
            "scanned": scanned,
            "truncated": truncated,
            "domains": dict(sorted(domains.items(), key=lambda x: -x[1])),
            "tags": dict(sorted(tags_dist.items(), key=lambda x: -x[1])),
            "source_types": dict(sorted(sources.items(), key=lambda x: -x[1])),
        }

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _sync)
