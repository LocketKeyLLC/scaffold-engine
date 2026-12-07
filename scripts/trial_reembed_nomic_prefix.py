"""§17.2275 — TRIAL copy of toon_v2 with nomic task-prefixed document vectors.

toon_v2's dense vectors are ``embed(<title>\\nTopics: ...\\n<body>)`` with no
prefix; nomic-embed-text is trained to see ``search_document: `` in front of a
document and ``search_query: `` in front of a query. This script builds a
SEPARATE collection holding the same rows as toon_v2 with only ``dense_vector``
recomputed as ``embed("search_document: " + <the same text>)`` so the two can
be compared side by side on the golden set. It never promotes anything.

Result of the 2026-12-07 trial (§17.2275, 5,032 rows, 36.9 min embed on CPU):
NOT promoted. Through production query_rag (BM25 + dense, CrossEncoder rerank)
the 42 goldens are flat (hit@5 0.881 -> 0.881, MRR 0.778 -> 0.776); the dense
leg alone moves (MRR 0.660 -> 0.692) but the full pipeline masks it, and on 120
real assist asks the re-embedded corpus kept MORE off-topic rows (judged worse).

Safety (each one is enforced in code, not by convention):
  - toon_v2 (the source) is READ only: ``describe_collection``,
    ``describe_index``, ``list_indexes`` and ``query_iterator``. Every write
    call goes through ``_write`` which refuses any collection other than the
    ``--collection`` target.
  - the target must contain "trial", must not be the source or the live
    collection name, and when it already exists it must carry the
    ``scaffold.trial_of`` property this script stamps on creation (an existing
    collection of anyone else is refused, never written).
  - dry run is the default; ``--execute`` writes.

Usage (a throwaway dev container on ai-network, the engine's Ollama endpoint)::

    docker run --rm --network ai-network --env-file <env> \\
        -v <repo>/app:/code/app:ro -v <repo>/scripts:/code/scripts:ro -w /code \\
        scaffold-engine:dev python scripts/trial_reembed_nomic_prefix.py \\
        --collection toon_v2_nomic_trial [--execute] [--concurrency 2]

Drop the trial when done (only the trial)::

    python -c "from pymilvus import MilvusClient; \\
        MilvusClient('http://milvus-standalone:19530').drop_collection('toon_v2_nomic_trial')"
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.utils.embedding_cache import truncate_and_normalize  # noqa: E402
from app.utils.milvus_utils import (  # noqa: E402
    COLLECTION_NAME, DERIVED_FIELDS, VECTOR_FIELD, with_derived_fields,
)

logger = logging.getLogger("scaffold.trial_reembed_nomic_prefix")

#: nomic-embed-text's document task prefix (model card); the query one is "search_query: ".
NOMIC_DOCUMENT_PREFIX = "search_document: "
TRIAL_MARKER_KEY = "scaffold.trial_of"
MAX_CONCURRENCY = 2
#: describe_index keys that are bookkeeping, not build parameters.
_INDEX_META_KEYS = frozenset({
    "index_type", "metric_type", "field_name", "index_name",
    "total_rows", "indexed_rows", "pending_index_rows", "state",
})

EmbedFn = Callable[[list[str]], Awaitable[list[list[float]]]]


class TrialGuardError(RuntimeError):
    """The target is not a collection this script may write."""


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------
def check_target(client: Any, target: str, source: str) -> str:
    """'create' when the target does not exist, 'resume' when it is our own
    trial; raises TrialGuardError for anything else."""
    if not target or target in {source, COLLECTION_NAME}:
        raise TrialGuardError(f"refusing target {target!r}: it is the source/live collection")
    if "trial" not in target:
        raise TrialGuardError(f"refusing target {target!r}: a trial collection name contains 'trial'")
    if not client.has_collection(target):
        return "create"
    props = client.describe_collection(target).get("properties") or {}
    if props.get(TRIAL_MARKER_KEY) != source:
        raise TrialGuardError(
            f"refusing target {target!r}: it exists and is not a trial of {source!r} "
            f"(no {TRIAL_MARKER_KEY} property) — it is someone else's collection")
    return "resume"


class _TrialWriter:
    """The ONLY path to a write call: every method names the target and
    refuses anything else."""

    def __init__(self, client: Any, target: str, source: str) -> None:
        if target in {source, COLLECTION_NAME}:
            raise TrialGuardError(f"refusing writer for {target!r}")
        self._c, self.target, self.source = client, target, source

    def _check(self, name: str) -> None:
        if name != self.target or name in {self.source, COLLECTION_NAME}:
            raise TrialGuardError(f"write to {name!r} refused (target is {self.target!r})")

    def create(self, name: str, **kw: Any) -> None:
        self._check(name)
        self._c.create_collection(collection_name=name, **kw)

    def drop(self, name: str) -> None:
        self._check(name)
        self._c.drop_collection(collection_name=name)

    def insert(self, name: str, rows: list[dict]) -> None:
        self._check(name)
        self._c.insert(collection_name=name, data=with_derived_fields(self._c, rows, name=name))

    def flush(self, name: str) -> None:
        self._check(name)
        self._c.flush(collection_name=name)


# ---------------------------------------------------------------------------
# Schema / index copy (read from the source, programmatically)
# ---------------------------------------------------------------------------
def schema_from_description(desc: dict) -> Any:
    """The source's CollectionSchema (fields + BM25 Function) rebuilt from
    ``describe_collection``; analyzer params come back as a JSON string and
    are turned back into the dict create_collection expects."""
    from pymilvus import CollectionSchema
    schema = CollectionSchema.construct_from_dict(desc)
    for f in schema.fields:
        params = getattr(f, "params", None) or {}
        ap = params.get("analyzer_params")
        if isinstance(ap, str):
            params["analyzer_params"] = json.loads(ap)
        if isinstance(params.get("enable_analyzer"), str):
            params["enable_analyzer"] = params["enable_analyzer"].lower() == "true"
    return schema


def index_specs(client: Any, source: str) -> list[dict]:
    """Every index on the source as {field_name, index_type, metric_type, params}."""
    out = []
    for name in client.list_indexes(source):
        d = client.describe_index(source, name)
        out.append({
            "field_name": d["field_name"], "index_type": d["index_type"],
            "metric_type": d.get("metric_type"),
            "params": {k: v for k, v in d.items() if k not in _INDEX_META_KEYS},
        })
    return out


def _index_params(client: Any, specs: list[dict]) -> Any:
    ip = client.prepare_index_params()
    for s in specs:
        kw = {"field_name": s["field_name"], "index_type": s["index_type"]}
        if s.get("metric_type"):
            kw["metric_type"] = s["metric_type"]
        if s.get("params"):
            kw["params"] = s["params"]
        ip.add_index(**kw)
    return ip


def copy_fields(desc: dict) -> list[str]:
    """The stored (non-derived, non-vector) fields to read from the source."""
    return [f["name"] for f in desc.get("fields", [])
            if f["name"] != VECTOR_FIELD and f["name"] not in DERIVED_FIELDS
            and not f.get("is_function_output")]


# ---------------------------------------------------------------------------
# Embedding
# ---------------------------------------------------------------------------
def document_text(row: dict) -> str:
    """The text ingest embeds (rag_pipeline._build_embedding_text), prefixed."""
    from app.modules.rag_pipeline import _build_embedding_text
    return f"{NOMIC_DOCUMENT_PREFIX}{_build_embedding_text(row)}"


def _default_embed_fn() -> EmbedFn:
    from app import model_router

    async def _embed(texts: list[str]) -> list[list[float]]:
        return await model_router.embed(texts, role="model_embedder_pipeline")
    return _embed


def _read_rows(client: Any, name: str, fields: list[str], batch: int = 500) -> list[dict]:
    it = client.query_iterator(collection_name=name, batch_size=batch,
                               filter='entry_id != ""', output_fields=fields)
    out: list[dict] = []
    try:
        while True:
            page = it.next()
            if not page:
                break
            out.extend(dict(r) for r in page)
    finally:
        it.close()
    return out


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------
async def run(client: Any, *, source: str, target: str, execute: bool, recreate: bool = False,
              batch_size: int = 16, concurrency: int = MAX_CONCURRENCY, limit: int | None = None,
              embed_fn: EmbedFn | None = None) -> dict[str, Any]:
    concurrency = max(1, min(int(concurrency), MAX_CONCURRENCY))
    mode = check_target(client, target, source)
    desc = client.describe_collection(source)
    fields = copy_fields(desc)
    rows = _read_rows(client, source, fields)
    rows.sort(key=lambda r: r.get("entry_id") or "")
    if limit is not None:
        rows = rows[:limit]
    stats: dict[str, Any] = {"mode": mode, "source": source, "target": target,
                             "source_rows": len(rows), "inserted": 0, "already_present": 0,
                             "skipped_empty": 0, "errors": 0, "dry_run": not execute}
    if not execute:
        logger.info("dry_run: %s rows of %s would be re-embedded into %s (%s)",
                    len(rows), source, target, mode)
        return stats

    w = _TrialWriter(client, target, source)
    loop = asyncio.get_running_loop()
    if mode == "resume" and recreate:
        await loop.run_in_executor(None, w.drop, target)
        mode = "create"
    if mode == "create":
        props = dict(desc.get("properties") or {})
        props[TRIAL_MARKER_KEY] = source
        await loop.run_in_executor(None, lambda: w.create(
            target, schema=schema_from_description(desc),
            index_params=_index_params(client, index_specs(client, source)),
            num_partitions=desc.get("num_partitions"), properties=props))
        present: set[str] = set()
    else:
        present = {r["entry_id"] for r in await loop.run_in_executor(
            None, _read_rows, client, target, ["entry_id"])}
    todo = []
    for r in rows:
        if r["entry_id"] in present:
            stats["already_present"] += 1
        elif not document_text(r)[len(NOMIC_DOCUMENT_PREFIX):].strip():
            stats["skipped_empty"] += 1
        else:
            todo.append(r)

    embed = embed_fn or _default_embed_fn()
    sem = asyncio.Semaphore(concurrency)
    t0 = time.monotonic()
    batches = [todo[i:i + batch_size] for i in range(0, len(todo), batch_size)]

    async def _one(batch: list[dict]) -> None:
        async with sem:
            try:
                vecs = await embed([document_text(r) for r in batch])
            except Exception as exc:  # one batch failing never stops the copy
                logger.warning("embed_batch_failed: n=%d %s", len(batch), exc)
                stats["errors"] += len(batch)
                return
        if not vecs or len(vecs) != len(batch):
            stats["errors"] += len(batch)
            return
        out = []
        for r, v in zip(batch, vecs, strict=True):
            if not v:
                stats["errors"] += 1
                continue
            out.append({**r, VECTOR_FIELD: truncate_and_normalize(v)})
        if out:
            await loop.run_in_executor(None, w.insert, target, out)
            stats["inserted"] += len(out)
        done = stats["inserted"] + stats["errors"]
        if done and done % (batch_size * 20) < batch_size:
            logger.info("progress: %d/%d in %.0fs", done, len(todo), time.monotonic() - t0)

    await asyncio.gather(*(_one(b) for b in batches))
    await loop.run_in_executor(None, w.flush, target)
    stats["embed_seconds"] = round(time.monotonic() - t0, 1)
    stats["target_rows"] = (client.get_collection_stats(target) or {}).get("row_count")
    return stats


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--collection", required=True, help="the trial collection to write (must contain 'trial')")
    p.add_argument("--source", default=COLLECTION_NAME, help="read-only source (default toon_v2)")
    p.add_argument("--execute", action="store_true", help="write the trial (default: dry run)")
    p.add_argument("--recreate", action="store_true", help="drop OUR existing trial first (else resume)")
    p.add_argument("--batch-size", type=int, default=16)
    p.add_argument("--concurrency", type=int, default=MAX_CONCURRENCY, choices=[1, 2])
    p.add_argument("--limit", type=int, default=None)
    return p


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from pymilvus import MilvusClient
    from app.config import settings
    from app.utils.http_clients import init_clients
    init_clients()
    client = MilvusClient(settings.milvus_uri)
    try:
        stats = asyncio.run(run(client, source=a.source, target=a.collection, execute=a.execute,
                                recreate=a.recreate, batch_size=a.batch_size,
                                concurrency=a.concurrency, limit=a.limit))
    except TrialGuardError as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    finally:
        client.close()
    print(json.dumps(stats, indent=2))
    return 0 if not stats["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())
