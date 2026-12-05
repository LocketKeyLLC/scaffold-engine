"""Create the toon_v2 collection with 512d HNSW_SQ8 and partition key isolation.

Dev/bootstrap script. Reuses schema + index builders from app.utils.milvus_utils
so there is a single source of truth (#42).

§17.2179 — it used to DROP the collection unconditionally before creating it, and OVERVIEW.md points people here
("creates the collection with this schema"): one run on a live engine deleted the whole corpus. Now:

    python scripts/create_toon_v2.py                 # creates it when missing; an existing one is left alone
    python scripts/create_toon_v2.py --force-drop    # prints its row count, asks you to type the name, then drops
                                                     # and recreates it
"""
from __future__ import annotations

import argparse
import sys


def _rows(client, name: str) -> str:
    try:
        stats = client.get_collection_stats(name)
        return str(stats.get("row_count", "?"))
    except Exception as exc:              # a count that cannot be read is said, not guessed
        return f"unknown ({type(exc).__name__})"


def main(argv: list[str] | None = None, *, client=None, ask=input) -> int:
    ap = argparse.ArgumentParser(description="Create the toon_v2 Milvus collection when it is missing.")
    ap.add_argument("--force-drop", action="store_true",
                    help="drop an existing collection first (asks you to type its name; deletes every row)")
    a = ap.parse_args(argv)

    from app.config import settings
    from app.utils.milvus_utils import (
        COLLECTION_NAME as COLLECTION,
        build_toon_v2_index_params,
        build_toon_v2_schema,
    )
    if client is None:
        from pymilvus import MilvusClient
        client = MilvusClient(settings.milvus_uri)

    if client.has_collection(COLLECTION):
        if not a.force_drop:
            print(f"{COLLECTION} already exists ({_rows(client, COLLECTION)} rows): left as it is. "
                  f"Re-run with --force-drop to delete and recreate it.")
            return 0
        rows = _rows(client, COLLECTION)
        print(f"--force-drop: {COLLECTION} holds {rows} rows at {settings.milvus_uri}. Dropping it deletes all of them.")
        typed = ask(f"Type the collection name ({COLLECTION}) to drop it: ").strip()
        if typed != COLLECTION:
            print("Not confirmed: nothing was dropped.")
            return 1
        client.drop_collection(COLLECTION)
        print(f"Dropped {COLLECTION} ({rows} rows)")

    schema = build_toon_v2_schema()
    print(f"Schema: {len(schema.fields)} fields")
    index_params = build_toon_v2_index_params(client)
    client.create_collection(
        collection_name=COLLECTION,
        schema=schema,
        index_params=index_params,
        num_partitions=settings.milvus_num_partitions,
        properties={"partitionkey.isolation": "true"},
    )
    print(f"Created {COLLECTION} with HNSW_SQ8 + partition key isolation")
    info = client.describe_collection(COLLECTION)
    print(f"Collection: {info['collection_name']}, fields: {len(info['fields'])}")
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
