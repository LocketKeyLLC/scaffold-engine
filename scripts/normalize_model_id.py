#!/usr/bin/env python3
"""§17.2231 — relabel toon_v2 rows whose ``model_id`` is an old name of the current embedder.

The live corpus carried two labels for one embedder: 2,953 rows written before
§17.854 (2026-08-28) say ``nomic-embed-text-mrl512`` (the static
``model_embedder_id`` label); 2,292 later rows say ``nomic-embed-text`` (the
model that actually produced the vectors). Same model, same 512-dim MRL
truncation, same document text -- only the label differs. Writers now stamp
``milvus_utils.embedder_model_id()``; this relabels the old rows through
``milvus_utils.LEGACY_MODEL_ID_ALIASES``. Vectors and every other column are
copied verbatim (an upsert rewrites the whole row).

  (default)  DRY RUN: count rows per model_id and what would be relabelled.
  --apply    upsert the relabelled rows (batches of --batch-size), then recount.

Only aliases of the CONFIGURED embedder are relabelled: a row from a different
model is reported, never touched (it needs scripts/reindex.py, not a label).

Run inside the orchestrator container:
    docker exec scaffold-orchestrator python scripts/normalize_model_id.py
    docker exec scaffold-orchestrator python scripts/normalize_model_id.py --apply
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import VALID_DOMAINS, settings  # noqa: E402
from app.utils.milvus_utils import (  # noqa: E402
    COLLECTION_NAME,
    LEGACY_MODEL_ID_ALIASES,
    embedder_model_id,
    with_derived_fields,
)

ROW_FIELDS = [
    "entry_id", "title", "canonical_text", "domain", "domain_tags",
    "confidence_score", "source_type", "source_url", "content_hash",
    "model_id", "version", "supersedes_id", "created_at", "updated_at",
    "expires_at", "dense_vector",
]


def scan(client, name: str, fields: list[str]) -> list[dict]:
    rows: list[dict] = []
    for d in sorted(VALID_DOMAINS):
        it = client.query_iterator(collection_name=name, filter=f'domain == "{d}"',
                                   output_fields=fields, batch_size=500)
        try:
            while True:
                b = it.next()
                if not b:
                    break
                rows.extend(dict(x) for x in b)
        finally:
            it.close()
    return rows


def relabel_plan(rows: list[dict], current: str) -> list[dict]:
    """The rows to rewrite: model_id is an alias of ``current``."""
    return [r for r in rows
            if r.get("model_id") != current
            and LEGACY_MODEL_ID_ALIASES.get(str(r.get("model_id"))) == current]


def main(argv: list[str] | None = None, client=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--collection", default=COLLECTION_NAME)
    ap.add_argument("--batch-size", type=int, default=200)
    args = ap.parse_args(argv)
    if client is None:
        from pymilvus import MilvusClient
        client = MilvusClient(settings.milvus_uri)
    current = embedder_model_id()
    labels = scan(client, args.collection, ["entry_id", "domain", "model_id"])
    by = Counter(str(r.get("model_id")) for r in labels)
    print(f"current embedder label: {current!r}")
    for m, n in by.most_common():
        alias = LEGACY_MODEL_ID_ALIASES.get(m)
        tag = ("current" if m == current else f"alias of {alias!r} -> relabel" if alias == current
               else "OTHER MODEL — not touched (needs scripts/reindex.py)")
        print(f"  {n:6d}  {m!r}  ({tag})")
    todo = relabel_plan(labels, current)
    if not args.apply:
        print(f"\nDRY RUN — would relabel {len(todo)} rows to {current!r}. Nothing written.")
        return 0
    ids = {r["entry_id"] for r in todo}
    full = [r for r in scan(client, args.collection, ROW_FIELDS) if r["entry_id"] in ids]
    for r in full:
        r["model_id"] = current
        r["dense_vector"] = [float(x) for x in r["dense_vector"]]
        r["domain_tags"] = [str(x) for x in (r.get("domain_tags") or [])]
    for i in range(0, len(full), args.batch_size):
        client.upsert(collection_name=args.collection,
                      data=with_derived_fields(client, full[i:i + args.batch_size], args.collection))
    client.flush(args.collection)
    left = relabel_plan(scan(client, args.collection, ["entry_id", "domain", "model_id"]), current)
    print(f"\nrelabelled {len(full)} rows; still on an old label: {len(left)}")
    return 0 if not left else 1


if __name__ == "__main__":
    raise SystemExit(main())
