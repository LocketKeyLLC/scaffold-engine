"""Scaffold Engine -- RAG pipeline module.

#118 Canonical field names (schema migration in progress):
  - canonical_text  (legacy alias: content)
  - title           (legacy alias: topic)
  - source_url      (legacy alias: source)
  - domain_tags     (legacy alias: tags)

#116 Milvus expression safety:
  pymilvus expr= accepts interpolated literals, not bind params.
  Keyword terms are restricted to ASCII alphanumeric (strips LIKE
  wildcards % _, backslash, quotes). Domain strings have " and \\
  escaped. Do not add quotes around int/bool values.

Domain contract (no silent defaults):
  - domain=None   → no partition filter (searches all partitions)
  - domain=""     → ValueError
  - domain="eng"  → filter to that partition

Query flow:
  1. Embed query
  2. Vector ANN + keyword search in parallel
  3. RRF fusion (dataclasses.replace — no mutation)
  4. Cross-encoder rerank (with empty-items fallback)
  5. Confidence filter + dynamic top-k
  6. Post-query supersedes sweep (drops superseded ancestors)
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import Any, TYPE_CHECKING, cast

from pymilvus import MilvusClient

if TYPE_CHECKING:
    from app.modules._rag_protocol import IngestStatsDict, RagMetadataDict, RagResponseDict
from app.utils.milvus_utils import (
    embedder_model_id, get_client, hit_entry_id, with_derived_fields,
)
from app.modules import rag_dedup as _rag_dedup
from app.utils.rag_result_cache import get_rag_result_cache
from app.rerankers import rerank as cross_encoder_rerank

from app import model_router
from app.config import settings, VALID_DOMAINS
from app.utils.staleness import compute_expires_at
from app.utils.embedding_cache import get_cache, truncate_and_normalize, normalize_cache_text
from app.modules.provenance import (
    confidence_for,
    get_provenance_batch,
    write_provenance_batch,
)

from sqlalchemy import text
from app.database import async_session

logger = logging.getLogger("scaffold.rag")

COLLECTION_NAME = "toon_v2"
EMBED_DIM = 512
DEFAULT_TOP_K = 10
MAX_TOP_K = 100  # #119
CONFIDENCE_THRESHOLD = 0.8
RRF_K = 60

# Reranker tuning lives in app.config.settings (rerank_max_candidates, etc.)

# Max hops for version-chain walk-forward (cycle protection).
_VERSION_CHAIN_WALK_MAX = 8

# #109/#111
KEYWORD_MAX_TERMS = 5
_KEYWORD_TERM_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset({
    "the", "and", "for", "are", "but", "not", "you", "all", "can",
    "has", "was", "one", "our", "out", "how", "what", "when",
    "where", "which", "who", "why", "with", "this", "that", "from", "into",
})


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------

@dataclass
class RagResult:
    content: str = ""
    title: str = ""
    tags: str = ""
    source_url: str = ""
    entry_id: str = ""
    domain: str = ""
    vector_score: float = 0.0
    keyword_score: float = 0.0
    rrf_score: float = 0.0
    rerank_score: float = 0.0
    final_score: float = 0.0
    version: int = 1
    supersedes_id: str = ""
    confidence_score: float = 0.0
    source_type: str = ""
    # §17.2203 — True when the CrossEncoder scored this row. A row past the
    # rerank shortlist keeps its RRF score (~0.015), which is NOT a relevance
    # score — it must neither outrank a scored row nor read as one downstream.
    reranked: bool = False


def _rank_key(r: "RagResult") -> tuple[bool, float]:
    """§17.2203 — sort key: every scored row above every unscored one, then score.

    Logged (11-20..12-04): on 21 of 32 execution-node retrievals the top row was
    an UNSCORED shortlist-tail row — its RRF score (~0.0152) beat every reranked
    score (<0.015), so the mixed-scale sort put a row the reranker never read
    first, and the below-threshold top-3 fallback served it as the best match.
    """
    return (r.reranked, r.final_score)


# §17.591 — `collection` locals below now hold a MilvusClient (see get_client);
# the toon_v2 name is passed per-call as collection_name=COLLECTION_NAME.
_get_client = get_client


# ---------------------------------------------------------------------------
# Domain expression helper
# ---------------------------------------------------------------------------

def _escape_literal(s: str) -> str:
    """Escape \\ and \" for safe interpolation into Milvus expr literals."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _normalize_entry(entry: dict) -> dict:
    """Map an entry dict's loose alias keys onto the canonical names.

    Delegates to the typed ``IngestEntry`` model in ``_rag_entry.py``.
    The model centralizes the TOON↔Milvus dual-name conversion as the
    single source of truth — TOON LLM outputs use short keys
    (``topic``, ``content``, ``tags``, ``source``); Milvus storage uses
    long keys (``canonical_text``, ``domain_tags``, ``source_url``);
    the model accepts both with first-non-empty-wins semantics matching
    this function's prior behavior. Audit item 6.

    Returned shape (canonical names) — caller may treat as a typed dict:
        content (str), title (str), domain_tags (list[str]), source_url
        (str), source_type (str), confidence (float).
    """
    from app.modules._rag_entry import IngestEntry
    return IngestEntry.from_input(entry).to_canonical_dict()


def _domain_expr(domain: str | None) -> str | None:
    """Translate a single-domain arg → Milvus expr clause.

    None → None  (caller is responsible for fan-out across VALID_DOMAINS)
    ""   → ValueError (no silent default)
    else → 'domain == "<escaped>"'
    """
    if domain == "":
        raise ValueError('domain="" is not allowed; pass None to search all partitions')
    if domain is None:
        return None
    return f'domain == "{_escape_literal(domain)}"'


def _iter_search_domains(
    domain: str | None,
    *,
    hint: str | None = None,
) -> list[str]:
    """Expand a user-supplied domain arg into the list of domains to fan out to.

    Milvus partition-key isolation rejects both "no expr" and "IN" exprs, so a
    caller asking for domain=None is served by running one == search per
    configured partition and merging the results.

    §17.188 — ``hint`` is a softer alternative to ``domain``: when ``domain``
    is None AND a valid ``hint`` is provided, fan out only to
    ``{hint, "llm"}`` instead of every partition. The audit (AUDIT.md 2.6)
    flagged the all-partitions fan-out as a scaling concern as VALID_DOMAINS
    grows; the hint path keeps a small cross-domain fallback open without
    paying the full N-search cost. Has no effect when ``domain`` is set
    (strict mode wins). An invalid hint is logged + ignored — falls through
    to the full-fan-out fallback rather than throwing, so a typo never
    breaks retrieval.
    """
    if domain == "":
        raise ValueError('domain="" is not allowed; pass None to search all partitions')
    if domain is not None:
        return [domain]
    if hint is not None:
        if hint not in VALID_DOMAINS:
            logger.warning(
                "invalid_domain_hint_ignored: hint=%r valid=%s; "
                "falling back to all-partition fan-out",
                hint, sorted(VALID_DOMAINS),
            )
            return sorted(VALID_DOMAINS)
        # Always include "llm" as the generic-knowledge fallback so a
        # cross-domain hit still surfaces. When the hint IS "llm" the
        # set collapses to just ["llm"] — no duplicate work.
        return sorted({hint, "llm"})
    return sorted(VALID_DOMAINS)


# ---------------------------------------------------------------------------
# Embedding helpers
# ---------------------------------------------------------------------------

async def _embed_query(
    query: str, *, query_intent: str = "general",
) -> list[float] | None:
    """Embed query — delegates to app.utils.embedding.embed_query.

    §17.767 (Phase 2) — fail LOUD on a dimension mismatch. MRL truncation
    (`truncate_and_normalize`) slices to the first `embedding_dim` values with no
    padding, so an embedder producing FEWER than `embedding_dim` dims yields a
    short vector that Milvus then silently rejects inside the per-partition search
    (→ 0 results, status 'ok'). Detect it here and return None so `query_rag`
    takes its existing embed-failure path (status='error') instead of a misleading
    empty success. The production embedder is 768-d (slices cleanly ≥ 512), so
    this never fires on the current config — it only converts a future silent-fail
    into a loud, correct error.
    """
    from app.utils.embedding import embed_query as _public_embed_query
    vec = await _public_embed_query(query, query_intent=query_intent)
    if vec is not None and len(vec) < settings.embedding_dim:
        logger.error(
            "embed_dim_mismatch: query embedding has %d dims, expected %d "
            "(embedder misconfigured?) — treating as embed failure",
            len(vec), settings.embedding_dim,
        )
        return None
    return vec


async def _embed_content(content: str) -> list[float] | None:
    """Embed content (no instruction prefix), MRL truncation, cache."""
    cache = get_cache()
    cached = await cache.get(content)
    if cached:
        return cached

    embeddings = await model_router.embed(content, role="model_embedder_pipeline")
    if not embeddings or not embeddings[0]:
        return None

    truncated = truncate_and_normalize(embeddings[0])
    await cache.put(content, truncated)
    return truncated


async def _embed_contents_batch(texts: list[str]) -> list[list[float] | None]:
    """Batch embed texts, honoring cache. Falls back to serial if model_router
    rejects list input or returns mismatched length.
    """
    cache = get_cache()
    out: list[list[float] | None] = [None] * len(texts)
    misses: list[tuple[int, str]] = []

    for i, t in enumerate(texts):
        if not t:
            continue
        hit = await cache.get(t)
        if hit is not None:
            out[i] = hit
        else:
            misses.append((i, t))

    batch = max(1, int(settings.embedding_batch_size))
    for start in range(0, len(misses), batch):
        chunk = misses[start : start + batch]
        chunk_texts = [t for _, t in chunk]
        embs = None
        try:
            embs = await model_router.embed(
                chunk_texts, role="model_embedder_pipeline",
            )
        except Exception as e:
            logger.info("batch embed not supported or failed (%s); falling back to serial", e)

        if embs and len(embs) == len(chunk):
            for (idx, txt), vec in zip(chunk, embs, strict=True):
                if not vec:
                    continue
                truncated = truncate_and_normalize(vec)
                await cache.put(txt, truncated)
                out[idx] = truncated
        else:
            for idx, txt in chunk:
                try:
                    ev = await model_router.embed(txt, role="model_embedder_pipeline")
                    if ev and ev[0]:
                        truncated = truncate_and_normalize(ev[0])
                        await cache.put(txt, truncated)
                        out[idx] = truncated
                except Exception as e:
                    logger.warning("serial embed failed for idx=%d: %s", idx, e)

    return out


# ---------------------------------------------------------------------------
# Vector search
# ---------------------------------------------------------------------------

async def _vector_search(
    collection: "MilvusClient",
    query_embedding: list[float],
    top_k: int,
    domain: str | None = None,
    *,
    domain_hint: str | None = None,
) -> tuple[list[RagResult], list[str]]:
    """ANN search in Milvus (off event loop).

    Fans out one search per partition when domain is None. Under partition-key
    isolation Milvus rejects both "no expr" and "IN" over the partition key,
    so per-partition == exprs are the only safe path.

    §17.188 — ``domain_hint`` narrows the fan-out from "all partitions" to
    ``{hint, "llm"}`` when ``domain`` is None. See ``_iter_search_domains``.
    """
    domains = _iter_search_domains(domain, hint=domain_hint)

    def _search_one(d: str) -> tuple[list[RagResult], str | None]:
        # §17.542 — one partition per executor thread so the fan-out runs
        # concurrently (vector+keyword legs already prove same-Collection
        # concurrent search is safe; this is more of the same). Per-domain
        # try/except isolates a failing partition without aborting the rest.
        # §17.767 — return the domain name when the search RAISED (not just an
        # empty hit list) so query_rag can flag degraded/partial retrieval.
        if collection is None:
            return [], None
        hits: list[RagResult] = []
        try:
            search_kwargs: dict[str, Any] = dict(
                collection_name=COLLECTION_NAME,
                data=[query_embedding],
                anns_field="dense_vector",
                search_params={"metric_type": "COSINE", "params": {"ef": 128, "refine_k": 2}},
                limit=top_k,
                filter=f'domain == "{_escape_literal(d)}"',
                output_fields=[
                    "canonical_text", "title", "domain_tags", "source_url",
                    "entry_id", "domain", "confidence_score", "version",
                    "supersedes_id", "source_type",
                ],
            )
            results = collection.search(**search_kwargs)
            for hit in results[0]:
                entity = hit["entity"]
                tags_list = entity.get("domain_tags", [])
                tags_str = ", ".join(tags_list) if isinstance(tags_list, list) else str(tags_list)
                hits.append(RagResult(
                    content=entity.get("canonical_text", ""),
                    title=entity.get("title", ""),
                    tags=tags_str,
                    source_url=entity.get("source_url", ""),
                    entry_id=hit_entry_id(hit),  # §17.2094
                    domain=entity.get("domain", ""),
                    vector_score=float(hit["distance"]),
                    version=entity.get("version", 1),
                    supersedes_id=entity.get("supersedes_id", ""),
                    confidence_score=float(entity.get("confidence_score", 0.0) or 0.0),
                    source_type=entity.get("source_type", ""),
                ))
        except Exception as e:
            logger.warning("Vector search failed (domain=%s): %s", d, e)
            return hits, d
        return hits, None

    if collection is None:
        return [], []
    loop = asyncio.get_running_loop()
    per_domain = await asyncio.gather(
        *[loop.run_in_executor(None, _search_one, d) for d in domains]
    )
    # Merge across partitions: sort by score desc, keep top_k. §17.767 — collect
    # partitions whose search RAISED so query_rag distinguishes a true-empty
    # result from a degraded (partial/total-failure) one.
    all_hits = [h for hits, _ in per_domain for h in hits]
    failed = [d for _, d in per_domain if d is not None]
    all_hits.sort(key=lambda r: r.vector_score, reverse=True)
    return all_hits[:top_k], failed


# ---------------------------------------------------------------------------
# Keyword search — §17.431 BM25 sparse (preferred) with LIKE-scan fallback
# ---------------------------------------------------------------------------

# §17.597 — cache BM25-field presence per client so the keyword-search
# dispatcher doesn't fire a synchronous describe_collection gRPC on the event
# loop for every query. Presence only changes via a schema migration (which
# requires a restart), so a per-client memo is safe. Keyed by id(client);
# tests clear it via the routed fixture.
_bm25_present_cache: dict[int, bool] = {}


async def _collection_has_bm25_cached(collection: "MilvusClient") -> bool:
    key = id(collection)
    cached = _bm25_present_cache.get(key)
    if cached is not None:
        return cached
    from app.utils.milvus_utils import collection_has_bm25
    try:
        # Off-loop: describe_collection is a blocking PyMilvus gRPC call.
        present = await asyncio.to_thread(collection_has_bm25, collection)
    except Exception as e:
        # §17.812 (audit M18) — do NOT memoize an error-derived answer: a
        # transient describe failure would otherwise pin keyword search to the
        # LIKE fallback for the client's whole lifetime. Fall back to LIKE for
        # THIS query only and re-check on the next call.
        logger.warning("bm25_presence_check_failed_uncached: err=%s", e)
        return False
    _bm25_present_cache[key] = present  # only a DEFINITIVE result is memoized
    return present


async def _keyword_search(
    collection: "MilvusClient",
    query: str,
    top_k: int,
    domain: str | None = None,
    *,
    domain_hint: str | None = None,
) -> tuple[list[RagResult], list[str]]:
    """Dispatch the hybrid keyword leg: Milvus BM25 sparse search when enabled
    AND the collection is migrated (has the sparse field), else the substring
    LIKE scan. Both return RagResult lists with keyword_score set; the score
    SCALE differs but _rrf_fuse is rank-based so fusion is unaffected (§17.431).
    """
    if (
        settings.rag_bm25_enabled
        and collection is not None
        and await _collection_has_bm25_cached(collection)
    ):
        return await _bm25_search(
            collection, query, top_k, domain, domain_hint=domain_hint,
        )
    return await _keyword_search_like(
        collection, query, top_k, domain, domain_hint=domain_hint,
    )


async def _bm25_search(
    collection: "MilvusClient",
    query: str,
    top_k: int,
    domain: str | None = None,
    *,
    domain_hint: str | None = None,
) -> tuple[list[RagResult], list[str]]:
    """Milvus 2.5 native BM25 sparse search (off event loop).

    Queries the ``sparse_bm25`` field with the RAW query text — Milvus
    tokenizes + scores via the BM25 Function. Per-partition fan-out mirrors
    _vector_search (partition-key isolation rejects IN / unfiltered exprs).
    keyword_score = BM25 relevance (higher = better); feeds the rank-based RRF.
    """
    from app.utils.milvus_utils import BM25_SPARSE_FIELD

    if not (query or "").strip():
        return [], []
    domains = _iter_search_domains(domain, hint=domain_hint)

    def _search_one(d: str) -> tuple[list[RagResult], str | None]:
        # §17.542 — per-partition executor fan-out (see _vector_search).
        # §17.767 — signal a RAISED partition (see _vector_search).
        if collection is None:
            return [], None
        hits: list[RagResult] = []
        try:
            results = collection.search(
                collection_name=COLLECTION_NAME,
                data=[query],
                anns_field=BM25_SPARSE_FIELD,
                search_params={"metric_type": "BM25"},
                limit=top_k,
                filter=f'domain == "{_escape_literal(d)}"',
                output_fields=[
                    "canonical_text", "title", "domain_tags", "source_url",
                    "entry_id", "domain", "version", "supersedes_id",
                    "confidence_score", "source_type",
                ],
            )
            for hit in results[0]:
                entity = hit["entity"]
                tags_list = entity.get("domain_tags", [])
                tags_str = ", ".join(tags_list) if isinstance(tags_list, list) else str(tags_list)
                hits.append(RagResult(
                    content=entity.get("canonical_text", ""),
                    title=entity.get("title", ""),
                    tags=tags_str,
                    source_url=entity.get("source_url", ""),
                    entry_id=hit_entry_id(hit),  # §17.2094
                    domain=entity.get("domain", ""),
                    keyword_score=float(hit["distance"]),
                    version=entity.get("version", 1),
                    supersedes_id=entity.get("supersedes_id", ""),
                    confidence_score=float(entity.get("confidence_score", 0.0) or 0.0),
                    source_type=entity.get("source_type", ""),
                ))
        except Exception as e:
            logger.warning("BM25 search failed (domain=%s): %s", d, e)
            return hits, d
        return hits, None

    if collection is None:
        return [], []
    loop = asyncio.get_running_loop()
    per_domain = await asyncio.gather(
        *[loop.run_in_executor(None, _search_one, d) for d in domains]
    )
    all_hits = [h for hits, _ in per_domain for h in hits]
    failed = [d for _, d in per_domain if d is not None]
    all_hits.sort(key=lambda r: r.keyword_score, reverse=True)
    return all_hits[:top_k], failed


async def _keyword_search_like(
    collection: "MilvusClient",
    query: str,
    top_k: int,
    domain: str | None = None,
    *,
    domain_hint: str | None = None,
) -> tuple[list[RagResult], list[str]]:
    """Keyword search via substring LIKE scan (off event loop) — the pre-§17.431
    fallback used when BM25 is disabled or the collection isn't migrated.

    Tokens are restricted to [a-z0-9]+ via _KEYWORD_TERM_RE — eliminates
    LIKE wildcards, escape chars, and quotes from the interpolation path.

    Fans out one query per partition when domain is None (partition-key
    isolation rejects IN and unfiltered exprs).

    §17.188 — ``domain_hint`` narrows fan-out; see ``_iter_search_domains``.
    """
    tokens = _KEYWORD_TERM_RE.findall(query.lower())
    words = [t for t in tokens if len(t) >= 3 and t not in _STOPWORDS]
    if not words:
        return [], []

    conditions: list[str] = []
    for word in words[:KEYWORD_MAX_TERMS]:
        conditions.append(f'canonical_text like "%{word}%"')
        conditions.append(f'title like "%{word}%"')
    keyword_expr = " or ".join(conditions)

    domains = _iter_search_domains(domain, hint=domain_hint)

    def _search_one(d: str) -> tuple[list[RagResult], str | None]:
        # §17.542 — per-partition executor fan-out (see _vector_search).
        # §17.767 — signal a RAISED partition (see _vector_search).
        if collection is None:
            return [], None
        hits: list[RagResult] = []
        expr = f'domain == "{_escape_literal(d)}" and ({keyword_expr})'
        try:
            results = collection.query(
                collection_name=COLLECTION_NAME,
                filter=expr,
                output_fields=[
                    "canonical_text", "title", "domain_tags", "source_url",
                    "entry_id", "domain", "version", "supersedes_id",
                    "confidence_score", "source_type",
                ],
                limit=top_k,
            )
            for r in results:
                content_lower = r.get("canonical_text", "").lower()
                title_lower = r.get("title", "").lower()
                match_count = sum(1 for w in words if w in content_lower or w in title_lower)
                score = match_count / len(words) if words else 0.0
                tags_list = r.get("domain_tags", [])
                tags_str = ", ".join(tags_list) if isinstance(tags_list, list) else str(tags_list)
                hits.append(RagResult(
                    content=r.get("canonical_text", ""),
                    title=r.get("title", ""),
                    tags=tags_str,
                    source_url=r.get("source_url", ""),
                    entry_id=r.get("entry_id", ""),
                    domain=r.get("domain", ""),
                    keyword_score=score,
                    version=r.get("version", 1),
                    supersedes_id=r.get("supersedes_id", ""),
                    confidence_score=float(r.get("confidence_score", 0.0) or 0.0),
                    source_type=r.get("source_type", ""),
                ))
        except Exception as e:
            logger.warning("Keyword search failed (domain=%s): %s", d, e)
            return hits, d
        return hits, None

    if collection is None:
        return [], []
    loop = asyncio.get_running_loop()
    per_domain = await asyncio.gather(
        *[loop.run_in_executor(None, _search_one, d) for d in domains]
    )
    all_hits = [h for hits, _ in per_domain for h in hits]
    failed = [d for _, d in per_domain if d is not None]
    all_hits.sort(key=lambda r: r.keyword_score, reverse=True)
    return all_hits[:top_k], failed


# ---------------------------------------------------------------------------
# RRF fusion
# ---------------------------------------------------------------------------

def _rrf_fuse(
    vector_results: list[RagResult],
    keyword_results: list[RagResult],
    k: int = RRF_K,
) -> list[RagResult]:
    """Reciprocal Rank Fusion.

    Uses dataclasses.replace for accumulator updates so upstream RagResult
    instances from vector_results / keyword_results are never mutated.
    """
    merged: dict[str, RagResult] = {}

    def _key(result: RagResult) -> str:
        # entry_id is the canonical identity. The content[:200] fallback
        # exists for the rare case where an upstream search returned a row
        # without entry_id; collisions are possible there (two distinct
        # rows sharing a 200-char prefix), but accepting that occasional
        # over-merge is preferable to dropping the result entirely.
        return result.entry_id or result.content[:200]

    for rank, result in enumerate(vector_results):
        key = _key(result)
        base = merged.get(key, result)
        merged[key] = replace(
            base,
            rrf_score=base.rrf_score + 1.0 / (k + rank + 1),
            vector_score=max(base.vector_score, result.vector_score),
        )

    sorted_kw = sorted(keyword_results, key=lambda r: r.keyword_score, reverse=True)
    for rank, result in enumerate(sorted_kw):
        key = _key(result)
        base = merged.get(key, result)
        merged[key] = replace(
            base,
            rrf_score=base.rrf_score + 1.0 / (k + rank + 1),
            keyword_score=max(base.keyword_score, result.keyword_score),
        )

    return sorted(merged.values(), key=lambda r: r.rrf_score, reverse=True)


# ---------------------------------------------------------------------------
# Cross-encoder reranking
# ---------------------------------------------------------------------------

async def _rerank(
    query: str,
    results: list[RagResult],
    top_k: int,
    *,
    max_candidates: int | None = None,
    doc_truncate: int | None = None,
) -> tuple[list[RagResult], dict[str, Any]]:
    """Rerank via CrossEncoder. Returns (ranked_full, meta).

    §17.834 — returns the FULL sorted list (was ``[:top_k]``); the single
    caller (query_rag) slices after the supersedes sweep so swept rows can
    be backfilled. ``top_k`` is still used for the cap-honesty warning.

    meta contains: backend, skipped_rerank, warnings (list[str]), and
    rerank_capped_at (int) when top_k exceeded the scored shortlist.

    §17.234 — ``max_candidates`` overrides ``settings.rerank_max_candidates``
    per call. When None, the config default applies (post-§17.233: 10).
    §17.252 — ``doc_truncate`` overrides ``settings.rerank_doc_truncate``
    per call. When None, the config default applies (post-§17.235: 500).
    """
    meta: dict[str, Any] = {"backend": None, "skipped_rerank": False, "warnings": []}

    if not results:
        return [], meta

    max_cand = int(max_candidates if max_candidates is not None else settings.rerank_max_candidates)
    doc_trunc = int(doc_truncate if doc_truncate is not None else settings.rerank_doc_truncate)
    warn_ms = int(settings.rerank_warn_ms)
    error_ms = int(settings.rerank_error_ms)

    # §17.834 (plan 8.4 / audit M9) — cap honesty. When the caller asks for
    # more results than the CrossEncoder shortlist scores, the tail beyond
    # max_cand keeps RRF-scale scores (~0.01–0.03 vs the head's 0–1), so the
    # downstream confidence threshold silently drops it and the caller gets
    # ≤ max_cand rows with no explanation. Batched reranking is deliberately
    # NOT the fix on this host (CrossEncoder is CPU-saturated, ~6s/query warm
    # — §17.704); we annotate instead so callers/UI can say "top_k capped by
    # reranker".
    if top_k > max_cand and len(results) > max_cand:
        meta["warnings"].append("rerank_cap_truncation")
        meta["rerank_capped_at"] = max_cand
        logger.warning(
            "rerank_cap_truncation: top_k=%d > rerank_max_candidates=%d "
            "(results=%d) — tail beyond the shortlist keeps RRF-scale scores "
            "and is typically dropped by the confidence threshold",
            top_k, max_cand, len(results),
        )

    docs = [r.content[:doc_trunc] for r in results[:max_cand]]

    loop = asyncio.get_running_loop()
    # §17.608 — pass max_pairs=len(docs) so the CrossEncoder scores the WHOLE
    # shortlist we just built. Previously the reranker used its internal
    # _MAX_PAIRS=20 default, so any max_cand > 20 was silently truncated to 20
    # items; the len(rr.items) < len(docs) guard below then misread that healthy
    # truncation as a partial-failure and disabled reranking entirely (rebuilding
    # every result on the RRF scale) while still paying the CrossEncoder cost.
    # The config/schema le=512 bound on rerank_max_candidates is the authoritative
    # ceiling; the reranker now honors it end-to-end.
    rr = await loop.run_in_executor(None, cross_encoder_rerank, query, docs, len(docs), len(docs))

    meta["backend"] = getattr(rr, "backend", None)

    # Reranker contract (post-§17.260): for N docs in, return exactly N
    # items out. Both anomalies are unrecoverable for a stable sort:
    #   - items == [] : reranker silently produced nothing.
    #   - 0 < len(items) < len(docs) : partial result. Indices not in
    #     score_map would fall back to rrf_score, mixing two score scales
    #     in the final sort → undefined order. Bug found in §17.258 audit.
    # Recovery for both: rebuild every result with rerank_score = rrf_score
    # and sort by that — guarantees single-scale ordering.
    # Uses dataclasses.replace to honor _rrf_fuse's no-mutation contract:
    # callers may hold references to results that pre-date this rerank.
    # §17.854 (audit E2) — a DEAD CrossEncoder falls back to RRF *inside*
    # rerank(), returning len(docs) items (so the partial guard never fires)
    # with RRF-scale scores (~0.016). The confidence filter (0.8) then empties
    # and silently truncates to top-3 while metadata still claims reranked:true.
    # Treat an RRF backend as unavailability: take the same full-degraded path so
    # the confidence gate steps aside (skipped_rerank), the response is honest +
    # uncacheable (a warning), and the caller still gets a full top_k.
    rrf_backend = str(meta["backend"] or "").upper() == "RRF"
    if docs and (rrf_backend or len(rr.items) < len(docs)):
        warning_kind = (
            "reranker_unavailable" if rrf_backend
            else "reranker_returned_no_items" if not rr.items
            else f"reranker_returned_partial_{len(rr.items)}_of_{len(docs)}"
        )
        logger.warning(
            "rerank_fallback: backend=%s returned %d items for %d docs (%s); "
            "falling back to RRF order to avoid mixed-scale sort",
            meta["backend"], len(rr.items), len(docs), warning_kind,
        )
        meta["skipped_rerank"] = True
        meta["warnings"].append(warning_kind)
        rebuilt = [replace(r, rerank_score=r.rrf_score, final_score=r.rrf_score) for r in results]
        rebuilt.sort(key=lambda r: r.final_score, reverse=True)
        # §17.834 — return the FULL sorted list; the (single) caller slices to
        # top_k after the supersedes sweep so swept rows can be backfilled.
        return rebuilt, meta

    score_map = {item.index: item.score for item in rr.items}
    rebuilt: list[RagResult] = []
    for i, r in enumerate(results[:max_cand]):
        score = score_map.get(i, r.rrf_score)
        rebuilt.append(replace(r, rerank_score=score, final_score=score,
                               reranked=i in score_map))  # §17.2203
    for r in results[max_cand:]:
        rebuilt.append(replace(r, rerank_score=r.rrf_score, final_score=r.rrf_score))
    results = rebuilt

    scores = [item.score for item in rr.items]
    _log_reranker = (
        logger.error if rr.latency_ms > error_ms
        else logger.warning if rr.latency_ms > warn_ms
        else logger.info
    )
    _log_reranker(
        "reranker_decision",
        extra=dict(
            query=query[:200],
            backend=rr.backend,
            n_candidates=len(docs),
            top_score=round(max(scores), 4) if scores else 0.0,
            min_score=round(min(scores), 4) if scores else 0.0,
            score_spread=round(max(scores) - min(scores), 4) if scores else 0.0,
            latency_ms=round(rr.latency_ms, 1),
            # §17.254 — log the EFFECTIVE knob values (per-call override
            # or settings fallback) so an operator grepping journald
            # for `reranker_decision` sees what shortlist depth + doc
            # truncate the call ran at, without parsing the per-result
            # JSON payload. The §17.253 metadata echo serves the
            # response-side caller; these two fields serve the
            # operator-side log-tailer.
            rerank_max_candidates=max_cand,
            rerank_doc_truncate=doc_trunc,
        ),
    )
    # §17.256 — Prometheus histogram keyed on the same effective knobs
    # the log line above carries. Same hot-path-safe shape as
    # record_llm_call / record_http_request: never raises.
    from app.observability.metrics import record_reranker_call
    record_reranker_call(
        max_candidates=max_cand,
        doc_truncate=doc_trunc,
        latency_ms=rr.latency_ms,
    )

    results.sort(key=_rank_key, reverse=True)  # §17.2203 — scored rows first
    # §17.834 — full sorted list (see the fallback branch note): query_rag
    # slices to top_k after the supersedes sweep, enabling backfill.
    return results, meta


# ---------------------------------------------------------------------------
# Supersedes sweep
# ---------------------------------------------------------------------------

async def _lookup_superseded(
    collection: "MilvusClient", entry_ids: list[str],
    warnings: list[str] | None = None,
) -> set[str]:
    """Return the subset of entry_ids that are superseded by some other row.

    Queries: supersedes_id IN (entry_ids). A hit means some newer row points
    at one of our ids → that id is stale. Closes overview issue #7.

    §17.188 — limit is capped at ``settings.max_supersedes_lookup_results``
    (default 128) so a brief-flood scenario can't unboundedly inflate the
    Milvus query. When the cap fires a structured log line surfaces so an
    operator can decide whether to raise the cap.

    §17.854 (audit E3b) — on a Milvus error the sweep returns ``set()`` (so
    superseded ancestors would be silently SERVED). When a ``warnings`` list is
    passed, a ``supersedes_sweep_failed`` entry is appended so the caller can
    mark the response degraded and uncacheable (matching every other
    degradation). Default None keeps the old callers/tests byte-compatible.
    """
    if not entry_ids:
        return set()

    quoted = [f'"{_escape_literal(eid)}"' for eid in entry_ids]
    expr = f"supersedes_id in [{', '.join(quoted)}]"

    proposed_limit = max(1, len(entry_ids) * 4)
    effective_limit = min(proposed_limit, settings.max_supersedes_lookup_results)
    if proposed_limit > effective_limit:
        logger.warning(
            "supersedes_lookup_cap_fired: entry_ids=%d proposed_limit=%d "
            "effective_limit=%d (settings.max_supersedes_lookup_results)",
            len(entry_ids), proposed_limit, effective_limit,
        )

    def _sync() -> set[str]:
        try:
            rows = collection.query(
                collection_name=COLLECTION_NAME,
                filter=expr,
                output_fields=["supersedes_id"],
                limit=effective_limit,
            )
            return {r.get("supersedes_id", "") for r in rows if r.get("supersedes_id")}
        except Exception as e:
            logger.warning("supersedes_lookup_failed: %s", e)
            if warnings is not None and "supersedes_sweep_failed" not in warnings:
                warnings.append("supersedes_sweep_failed")
            return set()

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _sync)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def query_rag(
    query: str,
    *,
    domain: str | None = None,
    domain_hint: str | None = None,
    top_k: int = DEFAULT_TOP_K,
    confidence_threshold: float = CONFIDENCE_THRESHOLD,
    skip_rerank: bool = False,
    include_history: bool = False,
    query_intent: str = "general",
    max_candidates: int | None = None,
    doc_truncate: int | None = None,
    rerank_query: str | None = None,
) -> "RagResponseDict":
    """Full RAG pipeline: embed → search → fuse → rerank → filter → supersede-sweep.

    §17.2270 — ``rerank_query`` is what the CrossEncoder scores the shortlist
    against when it differs from the SEARCH query (the assist ask path searches
    with the question + a project hint but reranks on the question). None →
    ``query``, so every existing caller is unchanged.

    ``query_intent`` selects the embedder instruction template (§17.118).
    See ``EMBED_QUERY_TEMPLATES`` in ``app/utils/embedding.py`` for the
    supported intents (``general`` / ``code`` / ``qa`` / ``paper``).

    §17.188 — ``domain`` is strict (None searches every partition; a string
    searches that one only). ``domain_hint`` is a softer signal applied
    only when ``domain is None``: search ``{hint, "llm"}`` instead of the
    full all-partition fan-out so a caller that knows its likely domain
    can opt out of the linear-in-VALID_DOMAINS round-trip cost while still
    getting the "llm" generic-knowledge fallback. Has no effect when
    ``domain`` is set; an invalid hint is logged + ignored.
    """
    top_k = max(1, min(top_k, MAX_TOP_K))
    t0 = time.monotonic()

    warnings: list[str] = []

    # Result-cache lookup. Skipped when settings.cache_rag_results is False.
    # On hit, the response is returned with metadata.cache_hit=True so
    # callers can distinguish cached from fresh retrievals (e.g. for
    # latency dashboards). The cached metadata.latency_ms is the ORIGINAL
    # retrieval's latency, not the cache-hit time — cache-hit time is sub-
    # millisecond and not interesting to track.
    rerank_query = rerank_query if (rerank_query or "").strip() and rerank_query != query else None
    # §17.2270 — a different rerank query is a different result: it joins the cache key.
    cache_query = query if rerank_query is None else f"{query}\n\x1frerank:{rerank_query}"
    rag_cache = get_rag_result_cache()
    cached = await rag_cache.get(
        cache_query, domain, top_k, confidence_threshold,
        skip_rerank, include_history, query_intent,
        max_candidates=max_candidates,
        doc_truncate=doc_truncate,
        domain_hint=domain_hint,  # §17.604 — part of the cache key
    )
    if cached is not None:
        # §17.264 — defensive shallow copy. The current Redis-backed
        # rag_cache.get() round-trips through json.loads, so each call
        # yields a fresh dict and shared-ref leakage is impossible today.
        # Copying anyway locks in the no-shared-state invariant so a
        # future in-process LRU in front of Redis (or any caller that
        # passes the same dict through twice) can't leak cache_hit=True
        # into a sibling response. The metadata sub-dict is copied too —
        # we mutate one of its keys.
        response = cast("RagResponseDict", dict(cached))
        md = cast("RagMetadataDict", dict(response.get("metadata") or {}))
        md["cache_hit"] = True
        response["metadata"] = md
        return response

    loop = asyncio.get_running_loop()
    collection = await loop.run_in_executor(None, _get_client)
    if collection is None:
        return {
            "status": "error",
            "error": f"Collection '{COLLECTION_NAME}' not available",
            "results": [],
            "metadata": {"warnings": ["collection_unavailable"], "reranker_backend": None},
        }

    query_embedding = await _embed_query(query, query_intent=query_intent)
    if query_embedding is None:
        return {
            "status": "error",
            "error": "Failed to generate query embedding",
            "results": [],
            "metadata": {"warnings": ["embed_failed"], "reranker_backend": None},
        }

    (vector_results, vec_failed), (keyword_results, kw_failed) = await asyncio.gather(
        _vector_search(
            collection, query_embedding, top_k * 2,
            domain=domain, domain_hint=domain_hint,
        ),
        _keyword_search(
            collection, query, top_k * 2,
            domain=domain, domain_hint=domain_hint,
        ),
    )
    # §17.767 — partitions whose search RAISED (not just returned empty).
    # Surfaced in metadata so callers can distinguish a true-empty result from a
    # degraded (partial/total-failure) one instead of reading 0 results as
    # "nothing exists". Additive: empty on the happy path.
    partitions_failed = sorted(set(vec_failed) | set(kw_failed))
    if partitions_failed:
        warnings.append("partition_search_failed")

    logger.info(
        "search_executed: vector_hits=%d keyword_hits=%d query='%s'",
        len(vector_results), len(keyword_results), query[:50],
    )

    fused = _rrf_fuse(vector_results, keyword_results)

    rerank_meta: dict[str, Any] = {"skipped_rerank": False, "backend": None, "warnings": []}
    # §17.834 (plan 8.4 / audit M9) — ``ranked_pool`` is the FULL sorted list;
    # ``ranked`` is the top_k head the response is built from. The pool exists
    # so the supersedes sweep below can BACKFILL: pre-§17.834 the sweep ran on
    # the already-sliced head, so every superseded row it dropped simply
    # shrank the response below top_k with no replacement.
    if skip_rerank or not fused:
        # §17.409 (arch-review R6) — use replace() for uniformity with the rest
        # of this module's immutable-RagResult discipline (these are fresh
        # _rrf_fuse objects, so in-place was already safe; this is consistency).
        fused = [replace(r, final_score=r.rrf_score) for r in fused]
        ranked_pool = fused
        ranked = fused[:top_k]
        if skip_rerank:
            rerank_meta["skipped_rerank"] = True
    else:
        ranked_pool, rerank_meta = await _rerank(rerank_query or query, fused, top_k,
                                                 max_candidates=max_candidates, doc_truncate=doc_truncate)
        ranked = ranked_pool[:top_k]

    warnings.extend(rerank_meta.get("warnings", []))
    backend = rerank_meta.get("backend")
    skipped_rerank = rerank_meta.get("skipped_rerank", False)

    below_threshold = False
    fell_back_to_top3 = False
    if skip_rerank or skipped_rerank or confidence_threshold <= 0.0:
        filtered = ranked
    else:
        filtered = [r for r in ranked if r.final_score >= confidence_threshold]
        if len(filtered) == 0 and len(ranked) > 0:
            below_threshold = True
            fell_back_to_top3 = True
            filtered = ranked[:min(3, top_k)]
            warnings.append("below_threshold")
            warnings.append("fell_back_to_top3")

    # Post-query supersedes sweep (Milvus lookup on all returned entry_ids)
    superseded_dropped = 0
    superseded_backfilled = 0
    if not include_history and filtered:
        entry_ids = [r.entry_id for r in filtered if r.entry_id]
        if entry_ids:
            superseded = await _lookup_superseded(collection, entry_ids, warnings)
            if superseded:
                pre_sweep_len = len(filtered)
                filtered = [r for r in filtered if r.entry_id not in superseded]
                superseded_dropped = pre_sweep_len - len(filtered)
                # §17.834 (audit M9) — backfill the swept slots from the rest
                # of the ranked pool so a query whose head is full of
                # superseded ancestors still returns top_k rows. Candidates
                # must clear the same threshold the head cleared (unless the
                # run already fell back below-threshold), and get their own
                # one-shot supersedes check — no loop; if the batch is also
                # superseded we return short and say so in the metadata.
                have = {r.entry_id for r in filtered}
                candidates = [
                    r for r in ranked_pool
                    if r.entry_id and r.entry_id not in have
                    and r.entry_id not in superseded
                ]
                if not (skip_rerank or skipped_rerank
                        or confidence_threshold <= 0.0 or fell_back_to_top3):
                    candidates = [
                        r for r in candidates
                        if r.final_score >= confidence_threshold
                    ]
                candidates = candidates[:superseded_dropped + 8]
                if candidates:
                    sup2 = await _lookup_superseded(
                        collection, [r.entry_id for r in candidates],
                    )
                    for r in candidates:
                        if len(filtered) >= pre_sweep_len:
                            break
                        if r.entry_id not in sup2:
                            filtered.append(r)
                            superseded_backfilled += 1
                    filtered.sort(key=_rank_key, reverse=True)  # §17.2203

    # Batch-fetch provenance for the final result set. Entries ingested
    # without a provenance dict won't have a row; the map lacks those
    # entry_ids and the per-result lookup yields None.
    prov_map: dict[str, dict[str, Any]] = {}
    if filtered:
        final_ids = [r.entry_id for r in filtered if r.entry_id]
        if final_ids:
            try:
                async with async_session() as session:
                    prov_map = await get_provenance_batch(session, final_ids)
            except Exception as e:
                # Failed lookup → empty map → results carry provenance=None.
                # §17.834 (audit M9) — DO warn now: "DB unreachable" also
                # zeroes every §17.120 quality bump for this response, which
                # "row absent" doesn't do at scale. The API shape per-result
                # is the same; the response-level warning is the tell.
                logger.warning("provenance_fetch_failed: %s", e)
                warnings.append("provenance_fetch_failed")

    # §17.120 — quality-signal-weighted rerank. Apply a per-result
    # multiplicative bump based on quality_signal from provenance; re-sort
    # by the bumped final_score. Bumps cap at ×1.20; embedding similarity
    # remains the primary signal. Entries with no provenance row get 1.0.
    #
    # §17.197 — use ``dataclasses.replace`` to build the bumped result
    # objects instead of mutating final_score in place. The earlier
    # ``_rerank`` and ``_rrf_fuse`` paths already use replace() to keep
    # RagResult immutable from a caller's perspective; the in-place bump
    # broke that invariant. Currently practically safe (filtered doesn't
    # escape the function), but the moment a future change caches the
    # RagResult list rather than the response dict, the bump would
    # double-apply on a cache hit. Locking the no-mutation contract now.
    quality_bumps: dict[str, float] = {}
    if filtered:
        from app.modules.quality_rerank import quality_bump
        for r in filtered:
            prov = prov_map.get(r.entry_id)
            qs = (prov or {}).get("quality_signal")
            quality_bumps[r.entry_id] = quality_bump(r.source_type, qs)
        filtered = [
            replace(r, final_score=r.final_score * quality_bumps[r.entry_id])
            for r in filtered
        ]
        filtered.sort(key=_rank_key, reverse=True)  # §17.2203 — a bump never lifts an unscored row

    latency_ms = round((time.monotonic() - t0) * 1000, 1)
    top_score = round(filtered[0].final_score, 4) if filtered else 0.0
    logger.info(
        "retrieval_completed: query='%s' domain=%s n_results=%d top_score=%.4f latency_ms=%.1f",
        query[:200], domain if domain is not None else "all", len(filtered), top_score, latency_ms,
    )

    result_dicts = []
    for r in filtered:
        result_dicts.append({
            "content": r.content,
            "title": r.title,
            "tags": r.tags,
            "source_url": r.source_url,
            "entry_id": r.entry_id,
            "domain": r.domain,
            "version": r.version,
            "supersedes_id": r.supersedes_id,
            "confidence_score": r.confidence_score,
            "source_type": r.source_type,
            "provenance": prov_map.get(r.entry_id),
            # §17.2203 — what a consumer needs to say how much to trust the row:
            # whether the reranker scored it, and whether it is only here
            # because nothing cleared the confidence threshold.
            "reranked": r.reranked,
            "below_threshold": fell_back_to_top3,
            "scores": {
                "vector": round(r.vector_score, 4),
                "keyword": round(r.keyword_score, 4),
                "rrf": round(r.rrf_score, 4),
                "rerank": round(r.rerank_score, 4),
                "final": round(r.final_score, 4),
                "quality_bump": round(quality_bumps.get(r.entry_id, 1.0), 4),
            },
        })

    response: RagResponseDict = {
        "status": "ok",
        "query": query,
        "result_count": len(result_dicts),
        "results": result_dicts,
        "metadata": {
            "vector_hits": len(vector_results),
            "keyword_hits": len(keyword_results),
            "fused_count": len(fused),
            "confidence_threshold": confidence_threshold,
            "threshold_relaxed": fell_back_to_top3,
            "below_threshold": below_threshold,
            "fell_back_to_top3": fell_back_to_top3,
            "reranked": not (skip_rerank or skipped_rerank),
            "skipped_rerank": skipped_rerank or skip_rerank,
            "reranker_backend": backend,
            # §17.834 (audit M9) — non-None when top_k exceeded the reranker
            # shortlist (warning `rerank_cap_truncation` fires alongside).
            "rerank_capped_at": rerank_meta.get("rerank_capped_at"),
            # §17.834 — supersedes-sweep accounting: rows dropped as
            # superseded and rows backfilled from the ranked pool. A short
            # response with dropped > backfilled is explained here.
            "superseded_dropped": superseded_dropped,
            "superseded_backfilled": superseded_backfilled,
            "warnings": warnings,
            # §17.767 — partitions that RAISED during search (always present; []
            # on success). `degraded` = a suspect empty result: a failure
            # coincided with zero results, so 0 may be a failure, not real absence.
            "partitions_failed": partitions_failed,
            "degraded": bool(partitions_failed) and len(result_dicts) == 0,
            "latency_ms": latency_ms,
            # §17.253 — surface the EFFECTIVE reranker knobs used for
            # this call so an operator passing a per-request override
            # (§17.234 max_candidates, §17.252 doc_truncate) can
            # confirm it was applied. None override → settings default;
            # explicit value → that value. Both shown as the resolved
            # int even when None was passed, so the operator always
            # sees the actual numbers the reranker ran with.
            "rerank_max_candidates": int(
                max_candidates if max_candidates is not None
                else settings.rerank_max_candidates
            ),
            "rerank_doc_truncate": int(
                doc_truncate if doc_truncate is not None
                else settings.rerank_doc_truncate
            ),
        },
    }
    await rag_cache.put(
        cache_query, domain, top_k, confidence_threshold,
        skip_rerank, include_history, query_intent,
        response,
        max_candidates=max_candidates,
        doc_truncate=doc_truncate,
        domain_hint=domain_hint,  # §17.604 — part of the cache key
    )
    return response


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------

async def query_rag_multi(
    queries: list[str],
    *,
    rerank_query: str,
    top_k: int = 5,
    per_query_candidates: int | None = None,
    union_candidates: int | None = None,
    domain: str | None = None,
    confidence_threshold: float = CONFIDENCE_THRESHOLD,
) -> "RagResponseDict":
    """§17.1110 (ledger L-1b) — retrieve for SEVERAL queries, fuse, rerank ONCE.

    The assist guide pre-pass runs 2–4 expansion queries of one step and used
    to call ``query_rag`` per query, each reranking its own 10-doc shortlist —
    three concurrent CrossEncoder calls at ~30 s each on this CPU (§17.1109).
    Here every query's RRF shortlist (``per_query_candidates`` deep,
    ``skip_rerank=True`` so the per-query path is embed + Milvus only) is
    fused by summing RRF scores across queries (a doc two queries agree on
    rises), the top ``union_candidates`` of the union are reranked once
    against ``rerank_query`` (the step text the queries were derived from),
    and the usual confidence gate + top-3 fallback apply. Same response shape
    as ``query_rag``; ``metadata.queries/union_size/rerank_candidates`` say
    what happened. Per-query supersede sweeps have already run inside
    ``query_rag``, so the union carries no superseded rows.
    """
    t0 = time.monotonic()
    warnings: list[str] = []
    qs = [q for q in (queries or []) if (q or "").strip()]
    empty: RagResponseDict = {  # type: ignore[typeddict-item]
        "status": "ok", "query": rerank_query, "result_count": 0, "results": [],
        "metadata": {"queries": 0, "union_size": 0, "rerank_candidates": 0,
                     "reranked": False, "reranker_backend": None, "warnings": warnings,
                     "latency_ms": 0.0},
    }
    if not qs:
        return empty
    per_k = int(per_query_candidates if per_query_candidates is not None
                else settings.assist_rerank_max_candidates)
    union_k = int(union_candidates if union_candidates is not None
                  else settings.assist_rerank_union_candidates)

    responses = await asyncio.gather(
        *[query_rag(q, domain=domain, top_k=per_k, skip_rerank=True) for q in qs],
        return_exceptions=True,
    )
    union: dict[str, RagResult] = {}
    fused_rrf: dict[str, float] = {}
    hits: dict[str, int] = {}
    # §17.2161 — each query's failure is carried, not dropped: a raised query,
    # an error response (collection unavailable, embed failed) and a partition
    # that raised. Before, a Milvus outage came back status=ok with 0 results
    # and the guide told the model "No knowledge base results found."
    failed_queries = 0
    errors: list[str] = []
    partitions_failed: set[str] = set()
    for q, resp in zip(qs, responses, strict=True):
        if isinstance(resp, BaseException):
            warnings.append("query_failed")
            failed_queries += 1
            errors.append(repr(resp)[:200])
            logger.warning("rag_multi_query_failed: query=%r err=%r", q[:80], resp)
            continue
        q_md = resp.get("metadata") or {}
        for w in (q_md.get("warnings") or []):
            if w not in warnings:
                warnings.append(w)
        partitions_failed.update(q_md.get("partitions_failed") or [])
        if resp.get("status") == "error":
            failed_queries += 1
            errors.append(str(resp.get("error") or "error")[:200])
            continue
        for d in (resp.get("results") or []):
            key = d.get("entry_id") or hashlib.sha1((d.get("content") or "").encode("utf-8"),
                                                     usedforsecurity=False).hexdigest()  # §17.3326 — a fusion key
            rrf = float((d.get("scores") or {}).get("rrf", 0.0) or 0.0)
            fused_rrf[key] = fused_rrf.get(key, 0.0) + rrf
            hits[key] = hits.get(key, 0) + 1
            if key not in union:
                union[key] = RagResult(
                    content=d.get("content") or "", title=d.get("title") or "",
                    tags=d.get("tags") or "", source_url=d.get("source_url") or "",
                    entry_id=key, domain=d.get("domain") or "",
                    vector_score=float((d.get("scores") or {}).get("vector", 0.0) or 0.0),
                    keyword_score=float((d.get("scores") or {}).get("keyword", 0.0) or 0.0),
                    version=int(d.get("version") or 1), supersedes_id=d.get("supersedes_id") or "",
                    confidence_score=float(d.get("confidence_score") or 0.0),
                    source_type=d.get("source_type") or "",
                )
    failure_md = {
        "failed_queries": failed_queries,
        "partitions_failed": sorted(partitions_failed),
    }
    if not union:
        _md = dict(empty["metadata"])  # §17.1141 — pyright: item assignment into the TypedDict
        _md["queries"] = len(qs)
        _md["latency_ms"] = round((time.monotonic() - t0) * 1000, 1)
        _md.update(failure_md)
        # Zero results alongside a failure is not absence (§17.767's `degraded`).
        _md["degraded"] = bool(failed_queries or partitions_failed)
        empty["metadata"] = _md  # type: ignore[typeddict-item]
        if failed_queries == len(qs):
            empty["status"] = "error"  # type: ignore[typeddict-item]
            empty["error"] = "; ".join(dict.fromkeys(errors)) or "every query failed"  # type: ignore[typeddict-item]
        return empty

    ordered = [replace(union[k], rrf_score=fused_rrf[k], final_score=fused_rrf[k])
               for k in sorted(union, key=lambda k: (fused_rrf[k], hits[k]), reverse=True)]
    candidates = ordered[:union_k]
    ranked, rerank_meta = await _rerank(rerank_query, candidates, top_k, max_candidates=union_k)
    warnings.extend(rerank_meta.get("warnings") or [])
    skipped_rerank = bool(rerank_meta.get("skipped_rerank"))
    fell_back_to_top3 = False
    if skipped_rerank or confidence_threshold <= 0.0:
        filtered = list(ranked)
    else:
        filtered = [r for r in ranked if r.final_score >= confidence_threshold]
        if not filtered and ranked:
            filtered, fell_back_to_top3 = list(ranked[:3]), True
            warnings.append("threshold_relaxed_to_top3")
    filtered = filtered[:top_k]

    result_dicts = [{
        "content": r.content, "title": r.title, "tags": r.tags, "source_url": r.source_url,
        "entry_id": r.entry_id, "domain": r.domain, "version": r.version,
        "supersedes_id": r.supersedes_id, "confidence_score": r.confidence_score,
        "source_type": r.source_type, "provenance": None,
        "reranked": r.reranked, "below_threshold": fell_back_to_top3,  # §17.2203
        "scores": {"vector": round(r.vector_score, 4), "keyword": round(r.keyword_score, 4),
                   "rrf": round(r.rrf_score, 4), "rerank": round(r.rerank_score, 4),
                   "final": round(r.final_score, 4), "quality_bump": 1.0,
                   "query_hits": hits.get(r.entry_id, 1)},
    } for r in filtered]
    latency_ms = round((time.monotonic() - t0) * 1000, 1)
    top_score = round(filtered[0].final_score, 4) if filtered else 0.0
    logger.info(
        "retrieval_union_completed: queries=%d union=%d reranked=%d n_results=%d "
        "top_score=%.4f latency_ms=%.1f",
        len(qs), len(union), len(candidates), len(filtered), top_score, latency_ms,
    )
    return {  # type: ignore[return-value]
        "status": "ok", "query": rerank_query, "result_count": len(result_dicts),
        "results": result_dicts,
        "metadata": {
            "queries": len(qs), "union_size": len(union), "rerank_candidates": len(candidates),
            "reranked": not skipped_rerank, "reranker_backend": rerank_meta.get("backend"),
            "fell_back_to_top3": fell_back_to_top3, "warnings": warnings,
            "confidence_threshold": confidence_threshold,  # §17.2203 — what "weak" is measured against
            "latency_ms": latency_ms,
            **failure_md, "degraded": False,
        },
    }


#: §17.2161 — the head of the line ``empty_kb_text`` writes for a failed search.
KB_UNAVAILABLE = "Knowledge base unavailable"


def empty_kb_text(resp: dict) -> str:
    """§17.2161 — what a prompt says when retrieval returned nothing.

    An error response or a ``degraded`` one (a search failed and 0 results
    came back) is NOT evidence that the knowledge base holds nothing; telling
    the model "No knowledge base results found" there turns an outage into a
    confident absence. Shared by the guide pre-pass and execution nodes.
    """
    md = resp.get("metadata") or {}
    if resp.get("status") == "error" or md.get("degraded"):
        why = resp.get("error") or ", ".join(md.get("partitions_failed") or []) or "search failed"
        return (f"{KB_UNAVAILABLE} ({str(why)[:200]}): the search failed, so "
                "an empty result here says nothing about what the knowledge base holds.")
    return "No knowledge base results found."


#: §17.2203 — the head of the line ``render_kb_results`` writes when passages
#: came back but every one scored below the relevance floor. It starts with
#: the empty-KB text so every "no KB source" check already reads it as one.
KB_NOTHING_RELEVANT = ("No knowledge base results found: the knowledge base "
                       "has nothing relevant to this")


def kb_rows_for_prompt(resp: dict, *, floor: float | None = None
                       ) -> tuple[list[tuple[dict, str]], dict]:
    """The retrieved rows that reach a prompt, each with its relevance note --
    the keep/drop rule of ``render_kb_results`` (below), factored out (§17.2228)
    so ``scripts/score_retrieval.py`` scores what a prompt actually receives
    instead of the raw ranking. Returns ``(kept, stats)``."""
    results = list(resp.get("results") or [])
    md = resp.get("metadata") or {}
    stats = {"retrieved": len(results), "kept": 0, "weak": 0,
             "dropped_floor": 0, "dropped_unscored": 0}
    floor = float(settings.rag_relevance_floor if floor is None else floor)
    thr = float(md.get("confidence_threshold") or CONFIDENCE_THRESHOLD)
    scored_resp = bool(md.get("reranked"))
    kept: list[tuple[dict, str]] = []
    for d in results:
        sc_map = d.get("scores") or {}
        score = float(sc_map.get("rerank", sc_map.get("final", 0.0)) or 0.0)
        if scored_resp:
            # A cached pre-§17.2203 row carries no flag; its head was scored.
            if d.get("reranked") is False:
                stats["dropped_unscored"] += 1
                continue
            if score < floor:
                stats["dropped_floor"] += 1
                continue
            if score >= thr and not d.get("below_threshold"):
                note = f"close match, relevance {score:.2f}"
            else:
                note = f"weak match, relevance {score:.2f} — may not apply here"
                stats["weak"] += 1
        else:
            note = "relevance not scored"
        kept.append((d, note))
    stats["kept"] = len(kept)
    return kept, stats


def render_kb_results(resp: dict, *, floor: float | None = None,
                      content_chars: int | None = 500) -> tuple[str, dict]:
    """§17.2203 — the ONE renderer for retrieved KB passages in a prompt.

    Both consumers (execution nodes' ``_milvus_search``, the assist guide's
    ``_kb_union_block``) printed ``[i] title + content[:500]`` with no score,
    so a passage the reranker scored 0.001 — injected by the below-threshold
    top-3 fallback — read exactly like a 0.99 match. Here every passage says
    how well it matched, and passages below ``floor``
    (``settings.rag_relevance_floor``) are left out; when that leaves nothing,
    the block says the knowledge base has nothing relevant instead of handing
    the model distractors.

    * reranked response, scored row ≥ the confidence threshold → "close match"
    * scored row below it (the top-3 fallback) → "weak match — may not apply"
    * scored row below ``floor`` → dropped
    * row the reranker never scored (shortlist tail, RRF score) → dropped: an
      RRF score is not a relevance score, and the scored rows outranked it
    * reranker skipped/unavailable → every row kept, "relevance not scored"

    Returns ``(text, stats)``; ``stats`` counts kept/weak/dropped for the log.
    No results at all → ``empty_kb_text`` (an outage is not an absence).
    """
    results = list(resp.get("results") or [])
    if not results:
        return empty_kb_text(resp), {"retrieved": 0, "kept": 0, "weak": 0,
                                     "dropped_floor": 0, "dropped_unscored": 0}
    floor = float(settings.rag_relevance_floor if floor is None else floor)
    kept, stats = kb_rows_for_prompt(resp, floor=floor)
    lines: list[str] = []
    for d, note in kept:
        body = d.get("content") or ""
        lines.append(f"[{len(lines) + 1}] ({note}) {d.get('title') or 'Unknown'}\n"
                     f"    {body[:content_chars] if content_chars else body}")
    if not lines:
        n = len(results)
        return (f"{KB_NOTHING_RELEVANT} (none of the {n} retrieved "
                f"passage{'s' if n != 1 else ''} reached the relevance floor of "
                f"{floor:g}, so {'they were' if n != 1 else 'it was'} left out)."), stats
    return "\n\n".join(lines), stats


def _build_embedding_text(entry: dict) -> str:
    parts = []
    if entry.get("title"):
        parts.append(entry["title"])
    tags = entry.get("domain_tags", [])
    if tags:
        parts.append(f"Topics: {', '.join(tags)}")
    if entry.get("canonical_text"):
        parts.append(entry["canonical_text"])
    return "\n".join(parts)


def _content_hash(text_: str) -> str:
    return hashlib.sha256(normalize_cache_text(text_).encode()).hexdigest()


def _advisory_lock_key(predecessor_eid: str) -> int:
    """§17.269 — derive a stable 63-bit signed bigint from predecessor_eid.

    Used as the key for `pg_advisory_xact_lock`. Two ingests targeting the
    same predecessor compute the same key → serialize. Different
    predecessors compute different keys → no contention.
    """
    h = hashlib.sha256(predecessor_eid.encode("utf-8")).digest()[:8]
    return int.from_bytes(h, "big", signed=True)


@asynccontextmanager
async def _predecessor_lock(predecessor_eid: str):
    """§17.269 — Postgres advisory lock keyed on a predecessor entry_id.

    Yields the live AsyncSession. Lock is acquired via
    `pg_advisory_xact_lock(key)` and held until the transaction commits
    at `__aexit__`. Two concurrent ingests in the version-chain band
    (cosine 0.90-0.95) targeting the same matched_id serialize through
    this lock; different matched_ids do not contend.

    The lock window MUST span: walk-forward → upsert → commit. The
    re-walk inside the lock sees any prior holder's just-committed
    successor row, so the next ingest links to the new tail (linear
    chain) instead of branching from the stale predecessor.

    Closes the §17.267 race documented in
    `tests/test_dedup_rejection.py::test_concurrent_ingest_branches_version_chain`.
    """
    key = _advisory_lock_key(predecessor_eid)
    async with async_session() as db:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:k)"),
            {"k": key},
        )
        try:
            yield db
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def _walk_to_latest_version(
    collection: "MilvusClient",
    entry_id: str,
    version: int,
    safe_domain: str,
) -> tuple[str, int]:
    """Walk the supersedes chain forward. Cycle-capped at _VERSION_CHAIN_WALK_MAX."""
    current_eid = entry_id
    current_version = version
    loop = asyncio.get_running_loop()

    for _ in range(_VERSION_CHAIN_WALK_MAX):
        safe_eid = _escape_literal(current_eid)

        def _sync(eid=safe_eid) -> list[dict]:
            try:
                return collection.query(
                    collection_name=COLLECTION_NAME,
                    filter=f'supersedes_id == "{eid}" and domain == "{safe_domain}"',
                    output_fields=["entry_id", "version"],
                    limit=1,
                    # §17.812 (audit M5) — Strong consistency: this walk runs INSIDE
                    # the predecessor advisory lock to find the chain tail before an
                    # upsert. The collection default is Bounded (~5s staleness), so a
                    # just-written superseding row could be invisible and the chain
                    # would BRANCH — the exact race the lock exists to prevent. This
                    # read must see its own recent writes.
                    consistency_level="Strong",
                )
            except Exception as e:
                logger.warning("version_walk_query_failed: %s", e)  # §17.812 (M6): was debug
                return []

        rows = await loop.run_in_executor(None, _sync)
        if not rows:
            return current_eid, current_version
        newer = rows[0]
        next_eid = newer.get("entry_id", "")
        next_version = int(newer.get("version", current_version + 1))
        if not next_eid or next_eid == current_eid:
            break
        current_eid = next_eid
        current_version = next_version

    return current_eid, current_version


def _toon_row(p: dict, *, domain: str, version: int, supersedes_id: str,
              now: int, vector: list[float]) -> tuple[str, list[dict]]:
    """The toon_v2 row ingest writes for one prepared entry -- ONE builder for the
    new-entry and version-chain paths (§17.2226; they were two copies)."""
    _slug = re.sub(r"[^a-z0-9]+", "-", p["title"].lower()).strip("-")[:60]
    entry_id = f"scaffold-{_slug or 'untitled'}-{p['ch'][:8]}"
    return entry_id, [{
        "entry_id": entry_id,
        "title": p["title"],
        "canonical_text": p["content"],
        "domain": domain,
        "domain_tags": p["domain_tags"],
        "confidence_score": float(p["confidence"]),
        "source_type": p["source_type"],
        "source_url": p["source_url"],
        "content_hash": p["ch"],
        # §17.854 (E4) / §17.2231 — the ACTUAL vector-producing model, one label.
        "model_id": embedder_model_id(),
        "version": version,
        "supersedes_id": supersedes_id,
        "created_at": now,
        "updated_at": now,
        "expires_at": compute_expires_at(p["source_type"], now),
        "dense_vector": vector,
    }]


def _upsert_rows(collection: "MilvusClient", rows: list[dict]) -> None:
    """Blocking upsert of ingest rows, with the derived columns (§17.2226
    ``search_text``) the collection's layout needs. Run in an executor."""
    collection.upsert(collection_name=COLLECTION_NAME,
                      data=with_derived_fields(collection, rows))


async def ingest_entries(
    entries: list[dict], domain: str = "eng",
    *, session_id: str | None = None,
    progress_cb=None,
    strong_dedup: bool = False,
) -> "IngestStatsDict":
    """Embed and upsert knowledge entries into toon_v2.

    Returns: {new, versioned, rejected, skipped_hash, skipped_empty}.
    Upsert is keyed on entry_id, closing the hash-check+insert race where
    two concurrent ingests of the same logical entry would duplicate.

    §17.811 — ``progress_cb(completed, total)`` is an optional synchronous hook
    invoked (throttled) as Pass 3 upserts each prepared entry, so a caller can
    surface ingest progress. ``total`` is the count entering Pass 3 (post
    exact-hash filter). Fail-soft: a raising callback is swallowed, never
    breaking ingest.

    §17.2074 — ``strong_dedup=True`` runs the Pass 3 semantic-dedup search at
    Strong consistency too (the exact-hash pass already does, §17.812). A caller
    that DELETES rows and then re-ingests their replacement (the flywheel
    replacing a job's exemplar) needs it: under the collection's Bounded default
    the search can still see the row deleted a moment ago, score the replacement
    ≥ ``semantic_dedup_threshold`` against that ghost and reject it, leaving the
    job with no exemplar at all. Default off — the bulk ingest paths keep the
    cheaper read.
    """
    stats: IngestStatsDict = {"new": 0, "versioned": 0, "rejected": 0, "skipped_hash": 0, "skipped_empty": 0,
                              "embed_failed": 0, "upsert_failed": 0}
    if not entries:
        return stats
    if domain == "":
        raise ValueError('domain="" is not allowed for ingest')
    # §17.769 (Phase 3 backstop) — a domain outside VALID_DOMAINS lands data in a
    # partition-key value no all-partition search ever queries (silently stranded).
    # The schema validators reject it at the API; coerce+warn here too so any path
    # that bypasses the schema can't strand data. "eng" is the safe default member.
    from app.config import VALID_DOMAINS
    if domain not in VALID_DOMAINS:
        logger.warning(
            "ingest_entries: unknown domain %r not in VALID_DOMAINS %s — coercing "
            "to 'eng' to avoid stranding data", domain, sorted(VALID_DOMAINS),
        )
        domain = "eng"

    loop = asyncio.get_running_loop()
    collection = await loop.run_in_executor(None, _get_client)
    if collection is None:
        logger.error("ingest_entries: collection not available")
        return stats

    now = int(time.time())
    safe_domain = _escape_literal(domain)
    provenance_writes: list[tuple[str, dict, str | None]] = []
    # §17.172 — dedup_log writes deferred + batched. Pre-§17.172 the
    # 'versioned' branch wrote its INSERT in its own session *before* the
    # corresponding Milvus upsert. If the upsert failed, the dedup_log
    # carried a 'versioned' row whose successor never materialized,
    # breaking the audit invariant "if dedup_log says 'versioned',
    # the version chain exists in Milvus." Now: stash all writes here,
    # append the 'versioned' tuple only AFTER the Milvus upsert succeeds,
    # commit once at the end. The 'rejected' path (no follow-up upsert)
    # also flows through this list — equivalent behavior, single commit.
    # Tuple shape: (new_content_hash, existing_entry_id, similarity_score, action).
    dedup_log_writes: list[tuple[str, str, float, str]] = []

    # ---- Pass 1: normalize + exact-hash filter ----
    # §17.616 (audit #31) — all entries in a call share safe_domain, so the
    # exact-hash dedup collapses to ONE `content_hash in [...] and domain == D`
    # query instead of one sequential Milvus round-trip per entry.
    candidates: list[dict] = []
    for entry in entries:
        norm = _normalize_entry(entry)
        content = norm["content"]
        if not content:
            stats["skipped_empty"] += 1
            continue

        title = norm["title"]
        domain_tags = norm["domain_tags"]
        source_url = norm["source_url"]
        source_type = norm["source_type"]
        # _normalize_entry defaults confidence to 0.60, which would mask
        # "caller didn't supply one" — check the raw entry to decide
        # whether to derive from source_type instead.
        explicit_confidence = entry.get("confidence", entry.get("confidence_score"))
        confidence = confidence_for(source_type, explicit_confidence)
        provenance = entry.get("provenance")
        raw_upstream_hash = entry.get("raw_upstream_hash")
        ch = _content_hash(content)

        embed_text = _build_embedding_text({
            "title": title,
            "domain_tags": domain_tags,
            "canonical_text": content,
        })
        candidates.append({
            "title": title, "content": content, "domain_tags": domain_tags,
            "source_url": source_url, "source_type": source_type,
            "confidence": confidence, "ch": ch, "embed_text": embed_text,
            "provenance": provenance,
            "raw_upstream_hash": raw_upstream_hash,
        })

    # One batched exact-hash lookup for the whole call.
    present_hashes: set[str] = set()
    if candidates:
        hashes = list({c["ch"] for c in candidates})
        in_list = ", ".join(f'"{h}"' for h in hashes)
        try:
            existing = await loop.run_in_executor(
                None,
                lambda: collection.query(
                    collection_name=COLLECTION_NAME,
                    filter=f'content_hash in [{in_list}] and domain == "{safe_domain}"',
                    output_fields=["content_hash"],
                    limit=len(hashes),
                    # §17.812 (audit M5) — Strong consistency: the exact-hash
                    # pre-filter must see rows written seconds ago (same ingest
                    # batch / a concurrent one), else near-simultaneous duplicates
                    # slip past it under the collection's Bounded default.
                    consistency_level="Strong",
                ),
            )
            present_hashes = {h for r in (existing or []) if (h := r.get("content_hash"))}
        except Exception as e:
            # §17.812 (audit M6) — was debug (silent). A failed pre-filter means
            # duplicates may slip to the semantic pass; surface it + count it.
            logger.warning("dedup_check_failed: %s", e)
            stats["dedup_errors"] = stats.get("dedup_errors", 0) + 1

    prepared: list[dict] = []
    for c in candidates:
        if c["ch"] in present_hashes:
            logger.debug("dedup_skip: exact hash match for '%s'", c["title"][:50])
            stats["skipped_hash"] += 1
            continue
        prepared.append(c)

    if not prepared:
        return stats

    # ---- Pass 2: batch embed ----
    vectors = await _embed_contents_batch([p["embed_text"] for p in prepared])

    # §17.2094 / §17.2103 — the thresholds the decision reads (app/modules/rag_dedup.py).
    dedup_thresholds = _rag_dedup.Thresholds.from_settings()

    # ---- Pass 3: semantic dedup + version chain + upsert ----
    # §17.811 — throttle progress callbacks so a large batch doesn't spam the
    # caller; the final entry always reports (handled after the loop).
    from app.utils.progress import EmitThrottle as _EmitThrottle

    _ing_total = len(prepared)
    _ing_thr = _EmitThrottle(settings.progress_emit_min_interval_seconds)

    def _emit_ingest_progress(done: int, *, final: bool = False) -> None:
        if progress_cb is None:
            return
        if _ing_thr.ready(final=final):
            from app.utils.best_effort import best_effort
            with best_effort("rag_ingest_progress_failed", log=logger):   # §17.3290 — a progress line only
                progress_cb(done, _ing_total)

    for _idx, (p, vector) in enumerate(zip(prepared, vectors, strict=True)):
        _emit_ingest_progress(_idx)
        if vector is None:
            logger.warning("ingest_embed_failed for title=%s", p["title"])
            stats["embed_failed"] += 1      # §17.2636 — a lost entry is counted, not just logged
            continue

        new_version = 1
        new_supersedes = ""
        # §17.172 — captured in the supersede branch below + read in the
        # post-upsert dedup_log append. 0.0 sentinel = "no supersede happened
        # for this entry"; only consulted when new_supersedes is non-empty.
        version_sim_score: float = 0.0

        try:
            sim_results = await loop.run_in_executor(
                None,
                lambda v=vector: collection.search(
                    collection_name=COLLECTION_NAME,
                    data=[v],
                    anns_field="dense_vector",
                    search_params={"metric_type": "COSINE", "params": {"ef": 32}},
                    limit=_rag_dedup.INGEST_DEDUP_SEARCH_LIMIT,
                    filter=f'domain == "{safe_domain}"',
                    output_fields=_rag_dedup.DEDUP_OUTPUT_FIELDS,
                    **({"consistency_level": "Strong"} if strong_dedup else {}),
                ),
            )
            if sim_results and sim_results[0]:
                # §17.2094 — cosine alone matched sibling facts about different
                # subjects (one tracker's "Prowlarr definition" vs another's at
                # 0.96). Reject / chain only when the texts also overlap.
                # §17.2103 — and never chain onto another chunk of the same
                # document. The decision is app/modules/rag_dedup.decide, the
                # same one scripts/dedup_backfill.py applies.
                decision = _rag_dedup.decide(
                    p["content"], list(sim_results[0]), source_url=p["source_url"],
                    title=p["title"], created_at=now, thresholds=dedup_thresholds,
                )
                top_hit = decision.hit
                sim_score = decision.sim
                if decision.action == _rag_dedup.NEW and decision.same_source:
                    logger.info(
                        "dedup_same_source_kept: title='%s' siblings=%s — a chunk of the "
                        "same document is not a version; stored as new",
                        p["title"][:50], decision.same_source[:3],
                    )
                    stats["kept_same_source"] = stats.get("kept_same_source", 0) + 1
                elif decision.action == _rag_dedup.NEW and decision.low_overlap:
                    logger.info(
                        "dedup_overlap_low: sim=%.4f overlap=%.3f title='%s' "
                        "existing='%s' — stored as new",
                        decision.sim, decision.overlap, p["title"][:50],
                        hit_entry_id(sim_results[0][0]),
                    )
                    stats["kept_low_overlap"] = stats.get("kept_low_overlap", 0) + 1

                if decision.action == _rag_dedup.REJECT:
                    # The Pass 1 exact-hash filter (search above for
                    # "Pass 1: normalize + exact-hash filter") catches identity
                    # matches in serial flow. Concurrent ingests can race past
                    # it (Entry A is mid-pipeline with hash H; Entry B reaches
                    # Pass 1 before A is upserted, also passes Pass 1; Pass 3
                    # sees A already in Milvus). Reject by similarity
                    # unconditionally here so the racing duplicate doesn't slip
                    # into the version-chain branch. §17.265 — replaced the
                    # pre-§17.265 "L738-750" line reference; line numbers rot.
                    # §17.2094 — the pk through hit_entry_id: a pymilvus Hit
                    # has no "id" key, and the old eager .get default raised.
                    existing_eid = decision.entry_id
                    logger.info(
                        "dedup_rejected: sim=%.4f title='%s' existing='%s'",
                        sim_score, p["title"][:50], existing_eid,
                    )
                    # §17.172 — rejected rows have no Milvus follow-up, so
                    # append unconditionally. The batched commit at the end
                    # of ingest_entries persists this alongside all other
                    # dedup_log writes.
                    dedup_log_writes.append((p["ch"], existing_eid, sim_score, "rejected"))
                    stats["rejected"] += 1
                    continue
                elif decision.action == _rag_dedup.CHAIN:
                    # §17.2094 — this includes a ≥ dedup-cosine match whose
                    # texts differ too much to be the same entry but enough
                    # to be the same fact updated.
                    # §17.269 — version-chain entries do walk + upsert
                    # inside the predecessor lock so two concurrent ingests
                    # targeting the same matched_id serialize. The re-walk
                    # inside the lock sees the prior holder's commit, so
                    # the chain stays LINEAR instead of branching.
                    # `continue` at the end of the lock block skips the
                    # common upsert path below; new-entry path falls through.
                    candidate_eid = decision.entry_id  # never "" (decide raises)
                    candidate_version = int((top_hit.get("entity") or {}).get("version", 1) or 1)
                    version_sim_score = sim_score
                    async with _predecessor_lock(candidate_eid):
                        # Authoritative walk happens HERE, inside the lock.
                        # Pre-§17.269 the walk was lockless and the result
                        # raced with concurrent upserts (see §17.267 docs).
                        latest_eid, latest_version = await _walk_to_latest_version(
                            collection, candidate_eid, candidate_version, safe_domain
                        )
                        new_version = latest_version + 1
                        new_supersedes = latest_eid
                        logger.info(
                            "version_chain_linked: v%d supersedes='%s' sim=%.4f title='%s'",
                            new_version, latest_eid, sim_score, p["title"][:50],
                        )
                        entry_id, row = _toon_row(
                            p, domain=domain, version=new_version,
                            supersedes_id=new_supersedes, now=now, vector=vector,
                        )
                        try:
                            await loop.run_in_executor(
                                None, lambda r=row: _upsert_rows(collection, r)
                            )
                            stats["versioned"] += 1
                            # §17.172 — dedup_log 'versioned' append happens
                            # AFTER the upsert succeeds (gated). Tuple shape
                            # mirrors the rejection branch above.
                            dedup_log_writes.append(
                                (p["ch"], new_supersedes, version_sim_score, "versioned")
                            )
                            if p["provenance"] or p["raw_upstream_hash"]:
                                provenance_writes.append(
                                    (entry_id, p["provenance"] or {}, p["raw_upstream_hash"])
                                )
                        except Exception as e:
                            logger.warning("ingest_upsert_failed: %s", e)
                            stats["upsert_failed"] += 1
                    # Lock released; row recorded. Skip the new-entry path.
                    continue
        except Exception as e:
            # §17.812 (audit M6) — was debug (SILENT). A semantic-dedup failure
            # (e.g. a transient Milvus ANN error) drops the entry to the plain
            # new-entry path below, so a blip during a bulk ingest silently
            # accumulates duplicates as fresh v1 rows with `new=N` and an empty
            # dedup_log. Surface + count it so the degradation is visible.
            logger.warning("semantic_dedup_failed: %s", e)
            stats["dedup_errors"] = stats.get("dedup_errors", 0) + 1

        # §17.269 — only NEW entries (no predecessor) reach here. Version-
        # chain entries took the lock + upsert path above and `continue`d.
        entry_id, row = _toon_row(
            p, domain=domain, version=new_version,
            supersedes_id=new_supersedes, now=now, vector=vector,
        )

        try:
            await loop.run_in_executor(
                None, lambda r=row: _upsert_rows(collection, r)
            )
            stats["new"] += 1
            if p["provenance"] or p["raw_upstream_hash"]:
                provenance_writes.append((entry_id, p["provenance"] or {}, p["raw_upstream_hash"]))
        except Exception as e:
            logger.warning("ingest_upsert_failed: %s", e)
            stats["upsert_failed"] += 1

    _emit_ingest_progress(_ing_total, final=True)  # §17.811 — terminal 100%

    inserted = stats["new"] + stats["versioned"]
    if inserted > 0:
        await loop.run_in_executor(None, lambda: collection.flush(collection_name=COLLECTION_NAME))
        logger.info(
            "ingested %d (new=%d versioned=%d rejected=%d hash_skipped=%d) into toon_v2",
            inserted, stats["new"], stats["versioned"], stats["rejected"], stats["skipped_hash"],
        )
        # §17.836 (plan 8.8) — the ragv1 result cache advertised an on-ingest
        # SCAN invalidation workflow that nothing ever called: a cached
        # response could serve pre-ingest results for its full TTL after new
        # knowledge landed in the domain. Invalidate the domain's keys (+ the
        # cross-domain "all" keys) whenever rows actually landed. Fail-open
        # inside the method; gated so a cache-off install pays nothing.
        if settings.cache_rag_results:
            await get_rag_result_cache().invalidate_domain(domain)
    if stats["embed_failed"] or stats["upsert_failed"]:
        logger.warning(
            "ingest_entries_lost: embed_failed=%d upsert_failed=%d of %d prepared (toon_v2)",
            stats["embed_failed"], stats["upsert_failed"], len(prepared),
        )
    # §17.812 (audit M6) — surface dedup-check failures so a bulk ingest that
    # silently accumulated duplicates (dedup errored → entries fell through as
    # new v1) is visible in ops, not just per-entry warnings.
    if stats.get("dedup_errors"):
        logger.warning(
            "ingest_dedup_degraded: dedup_errors=%d — some entries may have been "
            "inserted as new without a dedup check (toon_v2)", stats.get("dedup_errors", 0),
        )

    if provenance_writes:
        try:
            async with async_session() as session:
                # §17.616 (audit #33) — one multi-row INSERT for the whole batch
                # instead of N single-row round-trips.
                await write_provenance_batch(
                    session, provenance_writes, session_id=session_id,
                )
                await session.commit()
        except Exception as e:
            logger.error("provenance_batch_write_failed: %s n=%d", e, len(provenance_writes))

    # §17.172 — batched dedup_log commit. Separate session from the
    # provenance batch above because the failure modes are distinct:
    # dedup_log is the supersede ledger (invariant #9), provenance is
    # the source-URL audit pointer. A failure in one must not roll back
    # the other. Single session inside this block for write-amplification
    # (one round-trip for all rows of either action_taken).
    if dedup_log_writes:
        try:
            async with async_session() as session:
                for ch_hash, eid, score, action in dedup_log_writes:
                    await session.execute(
                        text(
                            "INSERT INTO dedup_log (new_content_hash, existing_entry_id, similarity_score, action_taken) "
                            "VALUES (:hash, :eid, :score, :action)"
                        ),
                        {"hash": ch_hash, "eid": eid, "score": score, "action": action},
                    )
                await session.commit()
        except Exception as e:
            logger.error("dedup_log_batch_write_failed: %s n=%d", e, len(dedup_log_writes))

    return stats
