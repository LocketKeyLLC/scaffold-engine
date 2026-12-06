#!/usr/bin/env python3
"""scripts/purge_raw_fallback_rows.py — find (and, with --apply, delete) the corpus rows the
research extract-failure fallback ingested unread.

§17.2216 stopped the fallback: when the extract model returned nothing, topic and URL mode used to
ingest each fetched chunk as-is (``source_type="community"``, ``tags=""``) — GitHub's "You signed in
with another tab…" chrome, forum timestamps, code cut mid-word. The rows it left are still in the
corpus. They are recognised by exactly what the fallback wrote and nothing an extracted entry carries:
``source_type == "community"`` AND no ``domain_tags`` (an extracted community entry is tagged; on the
live corpus 2026-12-06: 213 untagged community rows, median 3,564 chars, vs 315 tagged, median 132).

``--match TEXT`` narrows the plan to rows whose title, text or source URL contains TEXT
(case-insensitive), for an operator who approved one topic's rows at a time.

Usage (inside the orchestrator container):
    docker exec -w /code scaffold-orchestrator python scripts/purge_raw_fallback_rows.py [--match jellyfin]
    docker exec -w /code scaffold-orchestrator python scripts/purge_raw_fallback_rows.py --match jellyfin \\
        --apply --backup /var/log/scaffold/raw_fallback_backup.jsonl

Dry-run (default) deletes nothing. ``--apply`` needs ``--backup PATH`` (a new file): every planned row
is written there in full first (the vector included; the BM25 sparse field is left out — the collection
regenerates it), then the rows are deleted by ``entry_id``, flushed, and cached RAG results for the
touched domains are dropped. A backup line restores with ``client.upsert``.

Exit codes: 0 nothing to delete or --apply deleted the plan; 1 dry-run found rows; 2 refused (--apply
without --backup, or the backup path exists); 3 Milvus error or the backup write failed (nothing deleted).
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dedup_backfill import _default_invalidate, _trunc, delete_rows, write_backup  # noqa: E402

RAW_SOURCE_TYPE = "community"
SAMPLE = 12


def load_candidates(client: Any, collection: str) -> list[dict]:
    """Every ``community`` row with every stored field the collection lets a query return."""
    from app.utils.milvus_utils import BM25_SPARSE_FIELD, collection_field_names
    fields = [f for f in collection_field_names(client, collection) if f != BM25_SPARSE_FIELD]
    rows: list[dict] = []
    it = client.query_iterator(collection_name=collection, filter=f'source_type == "{RAW_SOURCE_TYPE}"',
                               output_fields=fields, batch_size=500)
    try:
        while True:
            batch = it.next()
            if not batch:
                break
            rows.extend(dict(r) for r in batch)
    finally:
        it.close()
    return rows


def _untagged(tags: Any) -> bool:
    if isinstance(tags, str):
        return not tags.strip()
    return not any(str(t).strip() for t in (tags or []))


def is_raw_fallback(row: dict) -> bool:
    return row.get("source_type") == RAW_SOURCE_TYPE and _untagged(row.get("domain_tags"))


def matches(row: dict, needle: str) -> bool:
    if not needle:
        return True
    hay = " ".join(str(row.get(k) or "") for k in ("title", "canonical_text", "source_url")).lower()
    return needle.lower() in hay


def plan(rows: list[dict], needle: str = "") -> list[dict]:
    return sorted((r for r in rows if is_raw_fallback(r) and matches(r, needle)), key=lambda r: r["entry_id"])


def run(*, apply: bool, backup: str | None, match: str = "", client: Any = None, collection: str | None = None,
        invalidate: Callable[[set[str]], None] | None = None, out: Callable[[str], None] = print) -> int:
    if apply and not backup:
        out("refused: --apply needs --backup PATH (every deleted row is written there first)")
        return 2
    if apply and os.path.exists(backup or ""):
        out(f"refused: backup path {backup} already exists; pick a new one")
        return 2
    try:
        if client is None:
            from app.utils.milvus_utils import get_client
            client = get_client()
        if collection is None:
            from app.utils.milvus_utils import COLLECTION_NAME as collection
        rows = load_candidates(client, collection)
    except Exception as exc:
        out(f"error: could not read the corpus: {exc}")
        return 3
    raw_all = [r for r in rows if is_raw_fallback(r)]
    doomed = plan(rows, match)
    out(f"community rows: {len(rows)}; raw-fallback (untagged): {len(raw_all)}; "
        f"planned{f' (match {match!r})' if match else ''}: {len(doomed)}")
    if doomed:
        out(f"  median length {statistics.median(len(r.get('canonical_text') or '') for r in doomed):.0f} chars; "
            f"domains {dict(Counter(r.get('domain') for r in doomed))}")
        step = max(1, len(doomed) // SAMPLE)
        for r in doomed[::step][:SAMPLE]:
            out(f"  {_trunc(r['entry_id'], 44)} '{_trunc(r.get('title'), 50)}' "
                f"{_trunc((r.get('canonical_text') or '').replace(chr(10), ' '), 60)!r}")
    if not doomed:
        return 0
    if not apply:
        out("dry-run: nothing deleted (pass --apply --backup PATH to delete these rows)")
        return 1
    try:
        write_backup(backup, doomed)
    except Exception as exc:
        out(f"error: backup write to {backup} failed, nothing deleted: {exc}")
        return 3
    out(f"backup: {len(doomed)} row(s) -> {backup}")
    try:
        delete_rows(client, collection, [r["entry_id"] for r in doomed])
    except Exception as exc:
        out(f"error: delete failed (the backup at {backup} holds every planned row): {exc}")
        return 3
    (invalidate or _default_invalidate)({str(r.get("domain")) for r in doomed if r.get("domain")})
    out(f"deleted {len(doomed)} raw-fallback row(s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--match", default="", help="only rows whose title/text/source URL contains this (case-insensitive)")
    ap.add_argument("--apply", action="store_true", help="delete the planned rows (default: dry-run)")
    ap.add_argument("--backup", help="new file to write every to-be-deleted row to first (required with --apply)")
    a = ap.parse_args(argv)
    return run(apply=a.apply, backup=a.backup, match=a.match)


if __name__ == "__main__":
    sys.exit(main())
