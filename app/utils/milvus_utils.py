"""Shared Milvus collection accessor with auto-creation for toon_v2."""
from __future__ import annotations

import logging
import threading
import time

from pymilvus import (
    MilvusClient, DataType, Function, FunctionType,
)

from app.config import settings
from app.utils.exc_text import describe_exc  # §17.2084

logger = logging.getLogger("scaffold.milvus_utils")

COLLECTION_NAME = "toon_v2"
DIM = 512
PRIMARY_FIELD = "entry_id"
VECTOR_FIELD = "dense_vector"
# §17.431 — BM25 sparse field + Function (added only when bm25 is enabled).
BM25_SPARSE_FIELD = "sparse_bm25"
BM25_FUNCTION_NAME = "bm25_canonical_text"
# §17.2226 — the BM25 input. The first BM25 layout (§17.431) fed the Function
# canonical_text alone, so a keyword the entry carries only in its title could
# never score: on the live corpus (5,245 rows, 2026-12-06) 77.6% of rows have a
# title token that is not in the body ("Blutopia is private HD movies/TV
# tracker", "encode/httpx: docs/advanced/event-hooks.md#prose-2"). The current
# layout feeds the Function ``search_text`` = title + body. ``search_text`` is
# DERIVED: written by ``with_derived_fields`` on every write path, never exported
# (a restore recomputes it).
#
# The analyzer is the standard one (what canonical_text had), chosen by
# measurement, not the english one: on a copy of the live corpus in a throwaway
# Milvus, the 42 golden queries (golden_set + golden_set_corpus), production
# fusion + CrossEncoder rerank of the top 10:
#   body only, standard (live today)   hit@5 39/42  MRR 0.796  nDCG@10 0.731
#   title+body, standard (this layout) hit@5 40/42  MRR 0.800  nDCG@10 0.749
#   title+body, english                hit@5 37/42  MRR 0.778  nDCG@10 0.720
#   body only, english                 hit@5 39/42  MRR 0.785  nDCG@10 0.725
# The BM25 leg alone: MRR 0.739 -> 0.802 with titles. English stemming let the
# ~170 one-line "<tracker> is a private ... tracker" facts outrank the target on
# tracker questions.
SEARCH_TEXT_FIELD = "search_text"
BM25_SEARCH_TEXT_FUNCTION_NAME = "bm25_search_text"
BM25_ANALYZER_PARAMS = {"type": "standard"}
#: Columns a writer never supplies from a backup: the Function's sparse output
#: and the derived search text. Export leaves them out; restore regenerates them.
DERIVED_FIELDS = frozenset({BM25_SPARSE_FIELD, SEARCH_TEXT_FIELD})
#: Milvus VARCHAR max_length is in bytes; the derived text is capped to fit.
_VARCHAR_MAX_BYTES = 65535


# ---------------------------------------------------------------------------
# get_client() cache (#40, #41)
# has_collection/load RPCs are redundant after first success.
# Cache the MilvusClient for CACHE_TTL seconds, invalidate on any error.
# Double-checked locking prevents thundering herd on cold load.
#
# §17.591 — migrated off the deprecated ORM API (connections/utility/
# Collection, removed in PyMilvus 3.1) to the MilvusClient API. The client is
# itself the connection handle, so the cache holds one shared client (the ORM
# path shared a "default" connection alias + a cached Collection; same shape).
# ---------------------------------------------------------------------------
_CACHE_TTL_S = 30.0
_cached_client: "MilvusClient | None" = None
_verified_at: float = 0.0
_cache_lock = threading.Lock()


def escape_milvus_literal(s: str) -> str:
    """Escape ``\\`` and ``"`` for safe interpolation into a Milvus expr literal.

    §17.409 (arch-review R3) — shared home for the escape that
    ``rag_pipeline._escape_literal`` also performs, so layers that can't import
    the `modules` package (e.g. ``app.utils.staleness``) still build expr
    literals through the documented contract instead of raw f-string interpolation.
    """
    return s.replace("\\", "\\\\").replace('"', '\\"')


def hit_entry_id(hit) -> str:
    """The primary key (``entry_id``) of one MilvusClient search hit, or ``""``.

    §17.2094 — a pymilvus search ``Hit`` is keyed by the collection's
    primary-field NAME (``{"entry_id": pk, "distance": d, "entity": {...}}``);
    there is no ``"id"`` key (``Hit.id`` is a property; ``hit["id"]`` raises
    KeyError). The ingest dedup read ``hit["entity"].get("entry_id",
    str(hit["id"]))`` — the default is evaluated eagerly, so every near-
    duplicate raised and was inserted as a fresh v1. Read the pk from the hit,
    then from its entity; never index a key that may be absent.
    """
    if not hasattr(hit, "get"):
        return ""
    v = hit.get(PRIMARY_FIELD)
    if v in (None, ""):
        ent = hit.get("entity")
        v = ent.get(PRIMARY_FIELD) if hasattr(ent, "get") else None
    return "" if v in (None, "") else str(v)


def _close_client(client: "MilvusClient | None") -> None:
    """Best-effort close of a MilvusClient (releases its gRPC channel)."""
    if client is None:
        return
    try:
        client.close()
    except Exception as e:
        logger.debug("MilvusClient.close() failed: %s", e)


def close_client() -> None:
    """Drop + close the cached MilvusClient. Called at lifespan shutdown."""
    global _cached_client, _verified_at
    with _cache_lock:
        _close_client(_cached_client)
        _cached_client = None
        _verified_at = 0.0


def _invalidate_cache() -> None:
    """Drop cached client so next get_client() re-verifies.

    Caller MUST NOT hold _cache_lock (threading.Lock is non-reentrant).
    """
    close_client()


def _bm25_default(bm25: bool | None) -> bool:
    """Resolve the bm25 flag: explicit arg wins, else settings.rag_bm25_enabled."""
    return settings.rag_bm25_enabled if bm25 is None else bm25


def build_search_text(title: str | None, canonical_text: str | None) -> str:
    """§17.2226 — the BM25 input for one row: the title, then the body.

    Capped to the VARCHAR byte limit on a character boundary (a long body loses
    its tail, never the title)."""
    t = (title or "").strip()
    body = canonical_text or ""
    text_ = f"{t}\n{body}" if t else body
    raw = text_.encode("utf-8")
    if len(raw) <= _VARCHAR_MAX_BYTES:
        return text_
    return raw[:_VARCHAR_MAX_BYTES].decode("utf-8", errors="ignore")


def build_toon_v2_schema(*, bm25: bool | None = None, search_text: bool = True):
    """Build the canonical toon_v2 TOON schema (16 fields, 512d vector).

    §17.431 — when ``bm25`` (or settings.rag_bm25_enabled) is True, also adds a
    ``sparse_bm25`` SPARSE_FLOAT_VECTOR field and a BM25 ``Function`` that
    auto-generates the sparse vector on insert. Default (flag off) is the
    unchanged 16-field schema.

    §17.2226 — with BM25 on, the Function reads ``search_text`` (title + body,
    standard analyzer, see BM25_ANALYZER_PARAMS): 18 fields + 1 function. ``search_text=False`` builds the
    §17.431 layout (analyzer on canonical_text, Function over canonical_text,
    17 fields) — what a collection created before §17.2226 carries; kept so a
    test or a rollback can build it.
    """
    use_bm25 = _bm25_default(bm25)
    use_search_text = use_bm25 and search_text
    schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("entry_id", DataType.VARCHAR, max_length=128, is_primary=True)
    schema.add_field("title", DataType.VARCHAR, max_length=512)
    # §17.431 — BM25 requires an analyzer on the text input field.
    schema.add_field(
        "canonical_text", DataType.VARCHAR, max_length=65535,
        **({"enable_analyzer": True} if use_bm25 and not use_search_text else {}),
    )
    schema.add_field("domain", DataType.VARCHAR, max_length=128, is_partition_key=True)
    schema.add_field("domain_tags", DataType.ARRAY, element_type=DataType.VARCHAR,
                     max_capacity=20, max_length=64)
    schema.add_field("confidence_score", DataType.FLOAT)
    schema.add_field("source_type", DataType.VARCHAR, max_length=64)
    schema.add_field("source_url", DataType.VARCHAR, max_length=2048)
    schema.add_field("content_hash", DataType.VARCHAR, max_length=64)
    schema.add_field("model_id", DataType.VARCHAR, max_length=128)
    schema.add_field("version", DataType.INT32)
    schema.add_field("supersedes_id", DataType.VARCHAR, max_length=128)
    schema.add_field("created_at", DataType.INT64)
    schema.add_field("updated_at", DataType.INT64)
    schema.add_field("expires_at", DataType.INT64)
    schema.add_field("dense_vector", DataType.FLOAT_VECTOR, dim=DIM)
    if use_search_text:
        schema.add_field(
            SEARCH_TEXT_FIELD, DataType.VARCHAR, max_length=_VARCHAR_MAX_BYTES,
            enable_analyzer=True, analyzer_params=dict(BM25_ANALYZER_PARAMS),
        )
    if use_bm25:
        schema.add_field(BM25_SPARSE_FIELD, DataType.SPARSE_FLOAT_VECTOR)
        schema.add_function(Function(
            name=BM25_SEARCH_TEXT_FUNCTION_NAME if use_search_text else BM25_FUNCTION_NAME,
            input_field_names=[SEARCH_TEXT_FIELD if use_search_text else "canonical_text"],
            output_field_names=[BM25_SPARSE_FIELD],
            function_type=FunctionType.BM25,
        ))
    return schema


def build_toon_v2_index_params(client: MilvusClient, *, bm25: bool | None = None):
    """Build the canonical toon_v2 index params (HNSW_SQ8 + scalar indexes).

    §17.431 — adds a SPARSE_INVERTED_INDEX (metric BM25) on ``sparse_bm25``
    when bm25 is enabled.
    """
    index_params = client.prepare_index_params()
    index_params.add_index(
        field_name="dense_vector",
        index_type="HNSW_SQ",
        metric_type="COSINE",
        params={
            "M": 16,
            "efConstruction": 256,
            "sq_type": "SQ8",
            "refine": True,
            "refine_type": "BF16",
        },
    )
    index_params.add_index(field_name="content_hash", index_type="INVERTED")
    index_params.add_index(field_name="domain_tags", index_type="INVERTED")
    index_params.add_index(field_name="source_type", index_type="BITMAP")
    index_params.add_index(field_name="confidence_score", index_type="INVERTED")
    index_params.add_index(field_name="created_at", index_type="STL_SORT")
    index_params.add_index(field_name="version", index_type="BITMAP")
    if _bm25_default(bm25):
        index_params.add_index(
            field_name=BM25_SPARSE_FIELD,
            index_type="SPARSE_INVERTED_INDEX",
            metric_type="BM25",
        )
    return index_params


def collection_has_bm25(client: "MilvusClient") -> bool:
    """§17.431 — True if the live collection carries the BM25 sparse field.

    Used by the keyword-search dispatcher to fall back to the LIKE path when
    the flag is on but the collection hasn't been migrated yet (graceful, so
    flipping rag_bm25_enabled before running the migration can't break search).
    """
    try:
        desc = client.describe_collection(COLLECTION_NAME)
        return any(f.get("name") == BM25_SPARSE_FIELD for f in desc.get("fields", []))
    except Exception as e:
        # §17.812 (audit M18) — was a SILENT `return False`, which the caller then
        # MEMOIZED for the client's lifetime, permanently pinning keyword search
        # to the (materially worse, near-random) LIKE fallback after ONE transient
        # describe_collection hiccup. Log + raise so the caller can decline to
        # cache an error-derived answer and re-check next time.
        logger.warning("collection_has_bm25_check_failed: err=%s", describe_exc(e))
        raise


def embedder_model_id() -> str:
    """§17.2231 — the ``model_id`` every toon_v2 writer stamps on a row: the
    model that actually produced the vector (``model_embedder_pipeline``).

    The live corpus carried two labels for one embedder: rows written before
    §17.854 (2026-08-28) say ``nomic-embed-text-mrl512`` (the static
    ``model_embedder_id`` label), later rows ``nomic-embed-text``, and
    ``scripts/reindex.py`` still stamped the static label. Every writer now
    asks here; ``scripts/normalize_model_id.py`` relabels the old rows."""
    return settings.model_embedder_pipeline


#: §17.2231 — earlier labels of the CURRENT embedder: same model, same 512-dim
#: MRL truncation, same document text; only the label differed.
LEGACY_MODEL_ID_ALIASES: dict[str, str] = {
    "nomic-embed-text-mrl512": "nomic-embed-text",
}


def collection_field_names(client: "MilvusClient", name: str = COLLECTION_NAME) -> frozenset[str]:
    """The field names of collection ``name`` (one describe_collection)."""
    desc = client.describe_collection(name)
    return frozenset(str(f.get("name")) for f in desc.get("fields", []))


# §17.2226 — per-(client, collection) memo of "does this collection carry
# search_text". The layout only changes by a migration followed by a restart
# (scripts/migrate_toon_v2_search_text.py says so), so a per-client memo is safe;
# an error is never memoized (describe raises through).
_search_text_present: dict[tuple[int, str], bool] = {}


def collection_has_search_text(client: "MilvusClient", name: str = COLLECTION_NAME) -> bool:
    key = (id(client), name)
    hit = _search_text_present.get(key)
    if hit is None:
        hit = SEARCH_TEXT_FIELD in collection_field_names(client, name)
        _search_text_present[key] = hit
    return hit


def with_derived_fields(client: "MilvusClient", rows: list[dict],
                        name: str = COLLECTION_NAME) -> list[dict]:
    """§17.2226 — the ONE place a row bound for toon_v2 gets its derived columns.

    Every writer (ingest, reindex, restore, chain flattening, the migration)
    passes its rows through here: when the target collection carries
    ``search_text`` each row gets it (title + body, recomputed so an edited
    title or body never leaves a stale one); on a pre-§17.2226 collection any
    ``search_text`` key is dropped (an unknown field fails the insert). The
    Function's sparse output is never supplied. Returns new dicts; the caller's
    rows are not mutated. Blocking (one describe per client on first use) —
    call it off the event loop, as the upsert itself is."""
    has = collection_has_search_text(client, name)
    out: list[dict] = []
    for r in rows:
        row = {k: v for k, v in r.items() if k not in DERIVED_FIELDS}
        if has:
            row[SEARCH_TEXT_FIELD] = build_search_text(r.get("title"), r.get("canonical_text"))
        out.append(row)
    return out


#: §17.3100 — the collection properties every toon_v2 carries (partition-key isolation:
#: a search must name its domain).
TOON_V2_PROPERTIES = {"partitionkey.isolation": "true"}


def create_toon_v2_collection(client: "MilvusClient", *, name: str = COLLECTION_NAME,
                              bm25: bool | None = None, search_text: bool = True,
                              num_partitions: int | None = None) -> None:
    """§17.3100 — the ONE way a toon_v2-shaped collection is created: the canonical
    schema, its indexes, the partition count and partition-key isolation.

    The engine's auto-create, ``scripts/create_toon_v2.py``, the layout migrations and
    the 2.5 → 2.6 logical migration (``scripts/milvus_migrate.py``) all call this, so a
    collection made by a script can never differ from the one the engine would make.
    ``num_partitions`` defaults to ``settings.milvus_num_partitions``; a migration passes
    the source's own count."""
    client.create_collection(
        collection_name=name,
        schema=build_toon_v2_schema(bm25=bm25, search_text=search_text),
        index_params=build_toon_v2_index_params(client, bm25=bm25),
        num_partitions=num_partitions or settings.milvus_num_partitions,
        properties=dict(TOON_V2_PROPERTIES),
    )


def _auto_create_collection() -> None:
    """Create toon_v2 with the canonical TOON schema. Always closes MilvusClient."""
    client = MilvusClient(settings.milvus_uri)
    try:
        create_toon_v2_collection(client)
        logger.info(
            "Auto-created collection '%s' with HNSW_SQ8 + partition key isolation",
            COLLECTION_NAME,
        )
    finally:
        try:
            client.close()
        except Exception as e:
            logger.debug("MilvusClient.close() failed: %s", e)


def _assert_schema_invariants(client: "MilvusClient") -> None:
    """Verify dim and primary key invariants on cold load. Raises on mismatch."""
    desc = client.describe_collection(COLLECTION_NAME)
    fields = desc.get("fields", [])
    primaries = [
        f.get("name") for f in fields
        if f.get("is_primary") or f.get("is_primary_key")
    ]
    if primaries != [PRIMARY_FIELD]:
        raise RuntimeError(
            f"schema invariant violated: expected primary={PRIMARY_FIELD!r}, got {primaries}"
        )
    vec = next((f for f in fields if f.get("name") == VECTOR_FIELD), None)
    if vec is None:
        raise RuntimeError(
            f"schema invariant violated: missing field {VECTOR_FIELD!r}"
        )
    raw_dim = (vec.get("params") or {}).get("dim")
    dim = int(raw_dim) if raw_dim is not None else None
    if dim != DIM:
        raise RuntimeError(
            f"schema invariant violated: expected {VECTOR_FIELD} dim={DIM}, got {dim}"
        )


def get_client(*, raise_on_missing: bool = False) -> "MilvusClient | None":
    """Get a live MilvusClient for toon_v2, auto-creating the collection if missing.

    Uses double-checked locking so only one thread performs the cold load
    (has_collection + load) while others wait on the lock and then pick up the
    cached, verified client.

    ⚠️  With ``raise_on_missing=False`` (default), callers MUST check for
    ``None`` before use.

    §17.591 — replaces the ORM-era ``get_collection()``; returns a MilvusClient
    keyed to ``COLLECTION_NAME`` rather than a bound ``Collection`` handle.
    """
    global _cached_client, _verified_at

    # Fast path — lock-free cache read
    cached = _cached_client
    verified_at = _verified_at
    if cached is not None and (time.monotonic() - verified_at) < _CACHE_TTL_S:
        return cached

    # Slow path — serialize to prevent thundering herd on cold load
    with _cache_lock:
        # Double-check: another thread may have populated the cache while we waited
        if _cached_client is not None and (time.monotonic() - _verified_at) < _CACHE_TTL_S:
            return _cached_client

        client = _cached_client
        try:
            # The client IS the connection; construct once, reuse across refreshes.
            if client is None:
                client = MilvusClient(settings.milvus_uri)

            # Auto-create if missing
            if not client.has_collection(COLLECTION_NAME):
                logger.warning(
                    "Collection '%s' not found — attempting auto-create",
                    COLLECTION_NAME,
                )
                _auto_create_collection()

            # Final presence check
            if not client.has_collection(COLLECTION_NAME):
                msg = f"Collection '{COLLECTION_NAME}' not found and auto-creation failed"
                _close_client(client)
                _cached_client = None
                _verified_at = 0.0
                if raise_on_missing:
                    raise RuntimeError(msg)
                logger.error(msg)
                return None

            # Cold-load schema invariant check (dim==512, primary=='entry_id')
            _assert_schema_invariants(client)

            client.load_collection(COLLECTION_NAME)

            _cached_client = client
            _verified_at = time.monotonic()
            return client
        except RuntimeError:
            _close_client(client)
            _cached_client = None
            _verified_at = 0.0
            raise
        except Exception as e:
            _close_client(client)
            _cached_client = None
            _verified_at = 0.0
            msg = f"Failed to get Milvus client: {e}"
            if raise_on_missing:
                raise RuntimeError(msg) from e
            # §17.2086 — while the startup wait for Milvus is open this is the boot
            # race: INFO, and the wait's milvus_connected / milvus_connection_failed
            # line reports the outcome. Outside that window the ERROR stays.
            from app.startup_deps import MILVUS_WINDOW
            if MILVUS_WINDOW.is_open():
                logger.info("milvus_not_ready_yet_at_startup: %s", msg)
            else:
                logger.error(msg)
            return None
