#!/usr/bin/env python3
"""§17.3100 — copy toon_v2 from one Milvus to another (the 2.5 → 2.6 LOGICAL migration), then prove the copy.

Milvus 2.6 cannot safely take over a 2.5 data volume in place (a rehearsal on a copy of the live volume: after one
write and a container recreate, 2.6 never started again — "MixCoord starts error: etcdserver: leader changed"). So the
upgrade is a copy between two servers: the old one on the old volume, a fresh 2.6 on a new volume.

    python scripts/milvus_migrate.py --source http://milvus-old:19530 --target http://milvus-standalone:19530

What it does, in order:
  1. Reads the source collection's layout. It must be one the engine's own schema builder makes (with or without
     BM25); anything else stops with exit 2.
  2. Creates the collection on the target with the ENGINE'S code (``milvus_utils.create_toon_v2_collection``: the
     same schema, indexes, partition count and isolation the engine's auto-create uses), or checks an existing one
     has the same fields.
  3. Copies every row (every schema column except the derived ones: ``search_text`` is rebuilt by
     ``with_derived_fields``, the BM25 Function regenerates ``sparse_bm25``) in batches, by upsert on the primary
     key. A rerun copies only rows that are missing or differ, so an interrupted run is resumed by running it again.
  4. Verifies, and exits 1 on any difference: row counts; a checksum over (entry_id, content_hash); a digest of
     every copied column of every row; reference searches — dense searches seeded from stored vectors and BM25
     searches on stored titles, ``--seeds`` per domain, each domain-filtered — must return the same top-10 ids
     on both sides.

The source is only read: the client for it is wrapped so that any call outside a read allow-list raises.
``--verify-only`` skips steps 2–3. Run it from the dev image on the network both servers are on.
"""
from __future__ import annotations

import argparse
import hashlib
import struct
import sys
import time
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.utils.milvus_utils import (  # noqa: E402
    BM25_SPARSE_FIELD,
    COLLECTION_NAME,
    DERIVED_FIELDS,
    PRIMARY_FIELD,
    SEARCH_TEXT_FIELD,
    VECTOR_FIELD,
    build_toon_v2_schema,
    create_toon_v2_collection,
    escape_milvus_literal,
    with_derived_fields,
)

TOP_K = 10
#: Dense reference searches use a wide beam so an HNSW graph built in a different order still returns the exact
#: neighbours; the comparison is of the data, not of two graphs' approximation error.
DENSE_SEARCH_PARAMS = {"metric_type": "COSINE", "params": {"ef": 512}}
BM25_SEARCH_PARAMS = {"metric_type": "BM25"}


class ReadOnlyClient:
    """A MilvusClient that can only read. Allow-list: a method not named here raises before it reaches the server."""

    ALLOWED = frozenset({
        "describe_collection", "has_collection", "list_collections", "get_collection_stats", "get_load_state",
        "list_indexes", "describe_index", "query", "query_iterator", "search", "close",
    })

    def __init__(self, client: Any):
        self._client = client

    def __getattr__(self, name: str) -> Any:
        if name not in self.ALLOWED:
            raise PermissionError(f"the migration source is read-only: {name}() is not allowed")
        return getattr(self._client, name)


def _field_names(desc: dict) -> list[str]:
    return [str(f.get("name")) for f in desc.get("fields", [])]


def expected_fields(bm25: bool) -> list[str]:
    return [f.name for f in build_toon_v2_schema(bm25=bm25).fields]


def copy_fields(bm25: bool) -> list[str]:
    """Every column a copy carries: the engine's schema minus what Milvus or the engine derives."""
    return [n for n in expected_fields(bm25) if n not in DERIVED_FIELDS]


def _normalize(row: dict, fields: list[str]) -> dict:
    out = {k: row.get(k) for k in fields}
    if out.get(VECTOR_FIELD) is not None:
        out[VECTOR_FIELD] = [float(x) for x in out[VECTOR_FIELD]]
    if out.get("domain_tags") is not None:
        out["domain_tags"] = [str(x) for x in out["domain_tags"]]
    return out


def row_digest(row: dict, fields: list[str]) -> str:
    """A digest of one row's copied columns (the vector as float32, what Milvus stores)."""
    h = hashlib.sha256()
    for k in fields:
        v = row.get(k)
        h.update(k.encode() + b"\0")
        if k == VECTOR_FIELD and v is not None:
            h.update(struct.pack(f"<{len(v)}f", *(float(x) for x in v)))
        elif isinstance(v, (list, tuple)):
            h.update(repr([str(x) for x in v]).encode())
        elif isinstance(v, float):
            h.update(struct.pack("<f", v))      # FLOAT columns are float32 on the server
        else:
            h.update(repr(v).encode())
        h.update(b"\1")
    return h.hexdigest()


def iter_rows(client: Any, name: str, fields: list[str], batch_size: int) -> Iterable[list[dict]]:
    it = client.query_iterator(collection_name=name, batch_size=batch_size, output_fields=fields, filter="",
                               consistency_level="Strong")
    try:
        while True:
            batch = it.next()
            if not batch:
                return
            yield [_normalize(r, fields) for r in batch]
    finally:
        it.close()


def count_rows(client: Any, name: str) -> int:
    res = client.query(collection_name=name, filter="", output_fields=["count(*)"], consistency_level="Strong")
    return int(res[0]["count(*)"])


def _id_list(ids: Iterable[str]) -> str:
    return ", ".join(f'"{escape_milvus_literal(i)}"' for i in ids)


def target_digests(client: Any, name: str, ids: list[str], fields: list[str]) -> dict[str, str]:
    if not ids:
        return {}
    res = client.query(collection_name=name, filter=f"{PRIMARY_FIELD} in [{_id_list(ids)}]", output_fields=fields,
                       consistency_level="Strong")
    return {str(r[PRIMARY_FIELD]): row_digest(_normalize(r, fields), fields) for r in res}


def check_source_layout(src: Any, name: str) -> tuple[bool, int]:
    """(has BM25, partition count). Exit-2 territory when the layout is not one the engine builds."""
    if not src.has_collection(name):
        raise SystemExit(f"ERROR: the source has no collection {name!r}")
    desc = src.describe_collection(name)
    have = _field_names(desc)
    bm25 = BM25_SPARSE_FIELD in have
    want = expected_fields(bm25)
    if have != want:
        raise SystemExit(f"ERROR: the source {name!r} is not the engine's current layout "
                         f"(fields {have} != {want}); migrate its layout first (scripts/migrate_toon_v2_search_text.py)")
    return bm25, int(desc.get("num_partitions") or 0)


def ensure_target(dst: Any, name: str, bm25: bool, num_partitions: int) -> str:
    if dst.has_collection(name):
        have = _field_names(dst.describe_collection(name))
        want = expected_fields(bm25)
        if have != want:
            raise SystemExit(f"ERROR: the target already has {name!r} with other fields ({have} != {want})")
        state = "existing"
    else:
        create_toon_v2_collection(dst, name=name, bm25=bm25, num_partitions=num_partitions or None)
        state = "created"
    dst.load_collection(name)
    return state


def copy_all(src: Any, dst: Any, name: str, fields: list[str], batch_size: int, log=print) -> dict[str, int]:
    """Upsert every source row the target lacks or holds differently. Returns counts."""
    seen = written = 0
    for batch in iter_rows(src, name, fields, batch_size):
        seen += len(batch)
        have = target_digests(dst, name, [r[PRIMARY_FIELD] for r in batch], fields)
        todo = [r for r in batch if have.get(r[PRIMARY_FIELD]) != row_digest(r, fields)]
        if todo:
            dst.upsert(collection_name=name, data=with_derived_fields(dst, todo, name))
            written += len(todo)
        log(f"  copied {seen} rows read, {written} written")
    dst.flush(name)
    return {"read": seen, "written": written}


def wait_indexed(dst: Any, name: str, timeout_s: float = 600.0, log=print) -> None:
    """Wait until every index on the target covers every row, so reference searches hit built indexes."""
    deadline = time.monotonic() + timeout_s
    while True:
        pending = 0
        for idx in dst.list_indexes(name):
            d = dst.describe_index(name, idx) or {}
            pending += int(d.get("pending_index_rows") or 0)
            total, done = int(d.get("total_rows") or 0), int(d.get("indexed_rows") or 0)
            pending += max(0, total - done)
        if pending == 0:
            return
        if time.monotonic() > deadline:
            log(f"WARN: indexes still building after {timeout_s:.0f}s ({pending} rows pending)")
            return
        time.sleep(2)


def digests(client: Any, name: str, fields: list[str], batch_size: int) -> tuple[dict[str, str], str]:
    """(entry_id → full-row digest, checksum over sorted (entry_id, content_hash))."""
    rows: dict[str, str] = {}
    pairs: list[tuple[str, str]] = []
    for batch in iter_rows(client, name, fields, batch_size):
        for r in batch:
            rows[r[PRIMARY_FIELD]] = row_digest(r, fields)
            pairs.append((r[PRIMARY_FIELD], str(r.get("content_hash") or "")))
    h = hashlib.sha256()
    for eid, ch in sorted(pairs):
        h.update(f"{eid}\0{ch}\n".encode())
    return rows, h.hexdigest()


def pick_seeds(src: Any, name: str, n: int, batch_size: int) -> list[dict]:
    """``n`` rows per domain, evenly spaced over the sorted ids: deterministic, the same on every run."""
    by_domain: dict[str, list[dict]] = {}
    for batch in iter_rows(src, name, [PRIMARY_FIELD, "domain", "title", VECTOR_FIELD], batch_size):
        for r in batch:
            by_domain.setdefault(str(r["domain"]), []).append(r)
    seeds: list[dict] = []
    for d in sorted(by_domain):
        rows = sorted(by_domain[d], key=lambda r: r[PRIMARY_FIELD])
        step = max(1, len(rows) // max(1, n))
        seeds.extend(rows[::step][:n])
    return seeds


def _hit_ids(res: Any) -> list[str]:
    out = []
    for h in res[0]:
        eid = h.get(PRIMARY_FIELD) if isinstance(h, dict) else None
        if eid is None:
            eid = h.get("id") if isinstance(h, dict) else getattr(h, "id", None)
        if eid is None and isinstance(h, dict):
            eid = (h.get("entity") or {}).get(PRIMARY_FIELD)
        out.append(str(eid))
    return out


def reference_queries(seeds: list[dict], bm25: bool, phrases: list[str]) -> list[dict]:
    qs: list[dict] = []
    domains = sorted({str(s["domain"]) for s in seeds})
    for s in seeds:
        flt = f'domain == "{escape_milvus_literal(str(s["domain"]))}"'
        qs.append({"kind": "dense", "label": f"dense {s[PRIMARY_FIELD]}", "data": [s[VECTOR_FIELD]],
                   "anns_field": VECTOR_FIELD, "search_params": DENSE_SEARCH_PARAMS, "filter": flt})
        if bm25 and (s.get("title") or "").strip():
            qs.append({"kind": "bm25", "label": f"bm25 title of {s[PRIMARY_FIELD]}", "data": [s["title"].strip()],
                       "anns_field": BM25_SPARSE_FIELD, "search_params": BM25_SEARCH_PARAMS, "filter": flt})
    if bm25:
        for p in phrases:
            for d in domains:
                qs.append({"kind": "bm25", "label": f"bm25 {p!r} in {d}", "data": [p],
                           "anns_field": BM25_SPARSE_FIELD, "search_params": BM25_SEARCH_PARAMS,
                           "filter": f'domain == "{escape_milvus_literal(d)}"'})
    return qs


def run_reference_searches(src: Any, dst: Any, name: str, queries: list[dict]) -> list[str]:
    """The labels of the queries whose top-K ids differ between source and target."""
    bad = []
    for q in queries:
        kw = {k: q[k] for k in ("data", "anns_field", "search_params", "filter")}
        a = _hit_ids(src.search(collection_name=name, limit=TOP_K, output_fields=[PRIMARY_FIELD],
                                consistency_level="Strong", **kw))
        b = _hit_ids(dst.search(collection_name=name, limit=TOP_K, output_fields=[PRIMARY_FIELD],
                                consistency_level="Strong", **kw))
        if a != b:
            bad.append(f"{q['label']}: source {a} target {b}")
    return bad


def verify(src: Any, dst: Any, name: str, bm25: bool, batch_size: int, seeds_per_domain: int,
           phrases: list[str], log=print) -> int:
    fields = copy_fields(bm25)
    problems: list[str] = []
    n_src, n_dst = count_rows(src, name), count_rows(dst, name)
    log(f"rows: source {n_src}, target {n_dst}")
    if n_src != n_dst:
        problems.append(f"row counts differ: source {n_src}, target {n_dst}")
    # search_text is derived, but a target row must carry the text the source row carries
    dig_fields = fields + ([SEARCH_TEXT_FIELD] if SEARCH_TEXT_FIELD in expected_fields(bm25) else [])
    s_rows, s_sum = digests(src, name, dig_fields, batch_size)
    d_rows, d_sum = digests(dst, name, dig_fields, batch_size)
    log(f"checksum (entry_id, content_hash): source {s_sum[:16]}, target {d_sum[:16]}")
    if s_sum != d_sum:
        problems.append("the (entry_id, content_hash) checksum differs")
    missing = sorted(set(s_rows) - set(d_rows))
    extra = sorted(set(d_rows) - set(s_rows))
    changed = sorted(k for k in set(s_rows) & set(d_rows) if s_rows[k] != d_rows[k])
    log(f"rows: missing on target {len(missing)}, extra on target {len(extra)}, differing {len(changed)}")
    if missing or extra or changed:
        problems.append(f"row digests differ: missing {missing[:5]}, extra {extra[:5]}, differing {changed[:5]}")
    seeds = pick_seeds(src, name, seeds_per_domain, batch_size)
    queries = reference_queries(seeds, bm25, phrases)
    bad = run_reference_searches(src, dst, name, queries)
    n_dense = sum(q["kind"] == "dense" for q in queries)
    log(f"reference searches: {len(queries)} ({n_dense} dense, {len(queries) - n_dense} BM25) over "
        f"{len({s['domain'] for s in seeds})} domains; {len(queries) - len(bad)} identical, {len(bad)} differ")
    for b in bad[:10]:
        log(f"  DIFF {b}")
    if bad:
        problems.append(f"{len(bad)} reference searches differ")
    if problems:
        for p in problems:
            log(f"MISMATCH: {p}")
        return 1
    log("VERIFIED: the target holds the same rows and answers the reference searches the same.")
    return 0


def main(argv: list[str] | None = None, *, src_client: Any = None, dst_client: Any = None) -> int:
    ap = argparse.ArgumentParser(description="Copy toon_v2 from one Milvus to another and verify the copy.")
    ap.add_argument("--source", required=True, help="URI of the Milvus to copy FROM (only read)")
    ap.add_argument("--target", required=True, help="URI of the Milvus to copy INTO")
    ap.add_argument("--collection", default=COLLECTION_NAME)
    ap.add_argument("--batch-size", type=int, default=500)
    ap.add_argument("--seeds", type=int, default=5, help="reference rows per domain (dense + BM25 searches)")
    ap.add_argument("--phrase", action="append", default=[], help="an extra BM25 phrase searched in every domain")
    ap.add_argument("--verify-only", action="store_true", help="do not create or copy; only verify")
    a = ap.parse_args(argv)
    if a.source.rstrip("/") == a.target.rstrip("/"):
        print("ERROR: --source and --target are the same server", file=sys.stderr)
        return 2
    if src_client is None or dst_client is None:
        from pymilvus import MilvusClient
        src_client = src_client or MilvusClient(a.source)
        dst_client = dst_client or MilvusClient(a.target)
    src = ReadOnlyClient(src_client)
    try:
        bm25, parts = check_source_layout(src, a.collection)
    except SystemExit as e:
        print(e, file=sys.stderr)
        return 2
    print(f"source {a.source}: {a.collection}, bm25={bm25}, partitions={parts}")
    if not a.verify_only:
        try:
            state = ensure_target(dst_client, a.collection, bm25, parts)
        except SystemExit as e:
            print(e, file=sys.stderr)
            return 2
        print(f"target {a.target}: {a.collection} {state}")
        c = copy_all(src, dst_client, a.collection, copy_fields(bm25), a.batch_size)
        print(f"copy: {c['read']} rows read, {c['written']} written")
        wait_indexed(dst_client, a.collection)
    else:
        dst_client.load_collection(a.collection)
    return verify(src, dst_client, a.collection, bm25, a.batch_size, a.seeds, a.phrase)


if __name__ == "__main__":
    raise SystemExit(main())
