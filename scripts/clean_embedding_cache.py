#!/usr/bin/env python3
"""§17.2232 — list (and with --apply, unlink) embedding-cache keys the engine can never read.

The cache reads only ``embedv4:{pipeline model}:d{dim}:*``
(``app.utils.embedding_cache.current_key_prefix``). Every other key of the
family -- ``embed:``, ``embedv2:``, ``embedv3:``, or ``embedv4:`` for another
embedder or dim -- is dead weight; keys written before the cache had a TTL
(the pre-§17.83 ``embed:qwen3-embedding-8b-mrl512:*`` keys, 546 live on
2026-12-06) never expire on their own. Keys outside the family are never
touched.

  (default)  DRY RUN: SCAN, report stale keys by prefix and how many never
             expire. Deletes nothing.
  --apply    UNLINK the stale keys (batches of 500), then report what is left.

Run inside the orchestrator container (it reads REDIS_URL from the app settings):
    docker exec scaffold-orchestrator python scripts/clean_embedding_cache.py
    docker exec scaffold-orchestrator python scripts/clean_embedding_cache.py --apply
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.utils.embedding_cache import (  # noqa: E402
    current_key_prefix,
    is_stale_embedding_key,
)

_BATCH = 500


def _group(key: str) -> str:
    """``family:model`` -- the first two segments, for the report."""
    return ":".join(key.split(":")[:2])


def find_stale(r, prefix: str) -> tuple[list[str], int]:
    """(stale keys, family keys scanned). SCAN only."""
    stale: list[str] = []
    seen = 0
    for raw in r.scan_iter(match="embed*", count=1000):
        key = raw.decode() if isinstance(raw, bytes) else str(raw)
        if not key.startswith("embed"):
            continue
        seen += 1
        if is_stale_embedding_key(key, prefix):
            stale.append(key)
    return stale, seen


def main(argv: list[str] | None = None, client=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="unlink the stale keys (default: dry run)")
    ap.add_argument("--redis-url", default="")
    args = ap.parse_args(argv)
    if client is None:
        import redis
        client = redis.Redis.from_url(args.redis_url or settings.redis_url)
    prefix = current_key_prefix()
    stale, seen = find_stale(client, prefix)
    never = sum(1 for k in stale if client.ttl(k) == -1)
    print(f"current prefix: {prefix}  (the only keys the cache reads)")
    print(f"embedding-cache keys scanned: {seen}; stale: {len(stale)} ({never} without a TTL)")
    for g, n in Counter(_group(k) for k in stale).most_common():
        print(f"  {n:6d}  {g}:*")
    if not args.apply:
        print("\nDRY RUN — nothing deleted. Re-run with --apply to unlink them.")
        return 0
    done = 0
    for i in range(0, len(stale), _BATCH):
        done += int(client.unlink(*stale[i:i + _BATCH]) or 0)
    left, _ = find_stale(client, prefix)
    print(f"\nunlinked {done}; stale keys left: {len(left)}")
    return 0 if not left else 1


if __name__ == "__main__":
    raise SystemExit(main())
