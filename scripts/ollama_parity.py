#!/usr/bin/env python3
"""§17.3540 — before/after parity for a host Ollama upgrade.

The corpus (toon_v2) holds vectors the CURRENT Ollama made. A new Ollama that embeds even slightly differently makes
every new query vector drift away from them, and retrieval degrades without an error anywhere. The `:cloud` chat models
also go through the local daemon, so a change in how it passes native tool calls reaches every role.

    # before the upgrade
    python scripts/ollama_parity.py capture --out /out/ollama-parity-before.json --chat-model deepseek-v4.1-flash:cloud
    # after it
    python scripts/ollama_parity.py compare --baseline /out/ollama-parity-before.json

`capture` records, with the engine's own embed path (``model_router.dispatch_embed`` + ``truncate_and_normalize``):
  - the daemon's version, the embedder's digest and the context the engine reads for it (it sets the input cut);
  - the vectors of the golden queries (with the query instruction prefix, as ``embed_query`` sends them) and of
    ``--rows`` corpus rows (title + topics + body, as ingest sends them), with the texts themselves, so `compare`
    embeds exactly the same inputs whatever happened to the corpus since;
  - how far each fresh corpus vector is from the one stored in Milvus (a reading of the current state, not a gate);
  - the top-10 dense search ids of each golden query, in its domain's partition;
  - for each ``--chat-model``, how many of ``--tool-tries`` /api/chat calls came back with a native tool call.

`compare` re-reads all of it and exits 1, naming each difference, when: the embedder digest, its context or the vector
size changed; any vector's cosine to its baseline is under ``--min-cosine`` (default 0.9999; the same daemon reproduces
the stored corpus vectors at 1.0); a fresh corpus vector is under ``--min-cosine`` to its STORED vector where it was
not before; a model that returned native tool calls before returns none now; or (only while the corpus row count is
unchanged) the mean top-10 overlap of the golden searches falls under ``--min-overlap``. Exit 0 prints PARITY.

Milvus is only read. Nothing is written to Postgres (no telemetry rows). Run it in the dev image on ai-network, with
app/ and scripts/ mounted and a writable /out; docs/OLLAMA_UPGRADE.md has the exact commands.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
import numpy as np  # noqa: E402

from app import model_router  # noqa: E402
from app.config import settings  # noqa: E402
from app.modules.rag_pipeline import _build_embedding_text  # noqa: E402
from app.utils.embedding import EMBED_QUERY_TEMPLATES  # noqa: E402
from app.utils.embedding_cache import truncate_and_normalize  # noqa: E402
from app.utils.http_clients import close_clients, init_clients  # noqa: E402
from app.utils.milvus_utils import COLLECTION_NAME, VECTOR_FIELD  # noqa: E402

FORMAT = 1
GOLDEN_FILES = ("tests/fixtures/golden_set.json", "tests/fixtures/golden_set_corpus.json")
TOP_K = 10
DENSE_SEARCH_PARAMS = {"metric_type": "COSINE", "params": {"ef": 512}}
ROW_FIELDS = ["entry_id", "title", "domain_tags", "canonical_text", VECTOR_FIELD]
EMBED_BATCH = 16

SMOKE_TOOL = {
    "type": "function",
    "function": {
        "name": "get_disk_usage",
        "description": "Return the used and free space of one mount point on the host.",
        "parameters": {
            "type": "object",
            "properties": {"mount": {"type": "string", "description": "The mount point, e.g. /var/lib/docker"}},
            "required": ["mount"],
        },
    },
}
SMOKE_PROMPT = "How full is /var/lib/docker? Use the tool."


def cosine(a: list[float], b: list[float]) -> float:
    va, vb = np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)
    na, nb = float(np.linalg.norm(va)), float(np.linalg.norm(vb))
    if na == 0 or nb == 0 or va.shape != vb.shape:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Reading the daemon, the corpus and the golden sets
# ---------------------------------------------------------------------------

def golden_queries(root: Path) -> list[tuple[str, str]]:
    """(query, domain) pairs. toon_v2 isolates by partition key, so every search needs its domain."""
    out: list[tuple[str, str]] = []
    for rel in GOLDEN_FILES:
        for pair in json.loads((root / rel).read_text()).get("pairs", []):
            q, d = str(pair.get("query") or "").strip(), str(pair.get("domain") or "").strip()
            if q and d and (q, d) not in out:
                out.append((q, d))
    return out


def daemon_info(base: str, embedder: str) -> dict[str, Any]:
    with httpx.Client(base_url=base, timeout=30) as http:
        version = http.get("/api/version").json().get("version")
        digest = None
        for m in http.get("/api/tags").json().get("models", []):
            if m.get("name") in (embedder, f"{embedder}:latest") or m.get("model") in (embedder, f"{embedder}:latest"):
                digest = m.get("digest")
                break
    return {"version": version, "embedder": embedder, "embedder_digest": digest}


def sample_rows(client: Any, n: int) -> tuple[list[dict], int]:
    """``n`` rows spread evenly over the corpus sorted by entry_id (the same corpus gives the same sample)."""
    ids: list[str] = []
    it = client.query_iterator(collection_name=COLLECTION_NAME, batch_size=2000, output_fields=["entry_id"], filter="")
    try:
        while batch := it.next():
            ids.extend(str(r["entry_id"]) for r in batch)
    finally:
        it.close()
    ids.sort()
    total = len(ids)
    if total == 0 or n <= 0:
        return [], total
    step = max(1, total // n)
    picked = ids[::step][:n]
    rows: list[dict] = []
    for start in range(0, len(picked), 100):
        chunk = picked[start:start + 100]
        lit = ", ".join(json.dumps(i) for i in chunk)
        rows.extend(client.query(collection_name=COLLECTION_NAME, filter=f"entry_id in [{lit}]",
                                 output_fields=ROW_FIELDS))
    rows.sort(key=lambda r: str(r["entry_id"]))
    return rows, total


def row_text(row: dict) -> str:
    return _build_embedding_text({
        "title": row.get("title"),
        "domain_tags": list(row.get("domain_tags") or []),
        "canonical_text": row.get("canonical_text"),
    })


async def embed_all(model: str, texts: list[str]) -> tuple[list[list[float]], int]:
    """Raw vectors through the engine's Ollama embed chokepoint; (vectors, raw dimension)."""
    out: list[list[float]] = []
    for start in range(0, len(texts), EMBED_BATCH):
        chunk = texts[start:start + EMBED_BATCH]
        resp = await model_router.dispatch_embed(model, chunk)
        got = ((resp.raw or {}).get("embeddings") or []) if resp.success else []
        if len(got) != len(chunk):
            raise RuntimeError(f"embed failed for {len(chunk)} inputs at {start}: {resp.error or 'wrong count'}")
        out.extend(got)
    dims = {len(v) for v in out}
    return out, (dims.pop() if len(dims) == 1 else -1)


def dense_top(client: Any, vectors: list[list[float]], domains: list[str]) -> list[list[str]]:
    out: list[list[str]] = []
    for vec, domain in zip(vectors, domains, strict=True):
        res = client.search(collection_name=COLLECTION_NAME, data=[vec], anns_field=VECTOR_FIELD, limit=TOP_K,
                            filter=f"domain == {json.dumps(domain)}", search_params=DENSE_SEARCH_PARAMS,
                            output_fields=["entry_id"])
        out.append([str(h.get("id", h.get("entry_id"))) for h in res[0]])
    return out


def tool_smoke(base: str, model: str, tries: int) -> dict[str, Any]:
    """Native tool calls from the daemon's /api/chat (the layer an upgrade changes; no JSON-coaxing fallback)."""
    native, errors, latencies = 0, [], []
    with httpx.Client(base_url=base, timeout=300) as http:
        for _ in range(tries):
            t0 = time.monotonic()
            try:
                r = http.post("/api/chat", json={
                    "model": model, "stream": False, "tools": [SMOKE_TOOL],
                    "messages": [{"role": "user", "content": SMOKE_PROMPT}],
                })
                latencies.append(int((time.monotonic() - t0) * 1000))
                if r.status_code != 200:
                    errors.append(f"HTTP {r.status_code}: {r.text[:200]}")
                    continue
                calls = (r.json().get("message") or {}).get("tool_calls") or []
                if any((c.get("function") or {}).get("name") == SMOKE_TOOL["function"]["name"] for c in calls):
                    native += 1
            except httpx.HTTPError as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
    return {"tries": tries, "native": native, "errors": errors, "latency_ms": latencies}


# ---------------------------------------------------------------------------
# Capture and compare
# ---------------------------------------------------------------------------

async def take_reading(args: argparse.Namespace, baseline: dict | None) -> dict[str, Any]:
    from pymilvus import MilvusClient

    root = Path(__file__).resolve().parent.parent
    base = settings.ollama_base_url
    embedder = settings.model_embedder_pipeline
    init_clients()
    try:
        info = daemon_info(base, embedder)
        info["embed_context_tokens"] = await model_router.embed_context_tokens(embedder)

        client = MilvusClient(settings.milvus_uri)
        if baseline is None:
            queries = golden_queries(root)
            rows, total = sample_rows(client, args.rows)
            row_items = [{"entry_id": str(r["entry_id"]), "text": row_text(r)} for r in rows]
        else:
            queries = [(q["query"], q["domain"]) for q in baseline["queries"]]
            row_items = [{"entry_id": r["entry_id"], "text": r["text"]} for r in baseline["rows"]]
            total = int(client.query(collection_name=COLLECTION_NAME, filter="",
                                     output_fields=["count(*)"])[0]["count(*)"])
        stored = {}
        ids = [r["entry_id"] for r in row_items]
        for start in range(0, len(ids), 100):
            lit = ", ".join(json.dumps(i) for i in ids[start:start + 100])
            for r in client.query(collection_name=COLLECTION_NAME, filter=f"entry_id in [{lit}]",
                                  output_fields=["entry_id", VECTOR_FIELD]):
                stored[str(r["entry_id"])] = r[VECTOR_FIELD]

        template = EMBED_QUERY_TEMPLATES["general"]
        qraw, qdim = await embed_all(embedder, [f"{template}{q}" for q, _ in queries])
        rraw, rdim = await embed_all(embedder, [r["text"] for r in row_items])
        qvec = [truncate_and_normalize(v) for v in qraw]
        rvec = [truncate_and_normalize(v) for v in rraw]
        tops = dense_top(client, qvec, [d for _, d in queries])
        client.close()

        reading = {
            "format": FORMAT,
            "taken_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "daemon": info,
            "raw_dim": qdim if qdim == rdim else -1,
            "corpus_rows": total,
            "queries": [{"query": q, "domain": d, "vector": v, "top10": t}
                        for (q, d), v, t in zip(queries, qvec, tops, strict=True)],
            "rows": [
                {"entry_id": r["entry_id"], "text": r["text"], "text_sha": text_digest(r["text"]), "vector": v,
                 "stored_cosine": (round(cosine(v, stored[r["entry_id"]]), 7) if r["entry_id"] in stored else None)}
                for r, v in zip(row_items, rvec, strict=True)
            ],
            "tool_smoke": {m: tool_smoke(base, m, args.tool_tries) for m in args.chat_model},
        }
        return reading
    finally:
        await close_clients()


def compare(before: dict, after: dict, *, min_cosine: float, min_overlap: float) -> tuple[list[str], list[str]]:
    """(failures, notes). Pure: both readings in, the differences out."""
    fails: list[str] = []
    notes: list[str] = []
    b, a = before["daemon"], after["daemon"]
    notes.append(f"daemon {b.get('version')} -> {a.get('version')}")
    if b.get("embedder") != a.get("embedder"):
        fails.append(f"embedder changed: {b.get('embedder')} -> {a.get('embedder')}")
    if b.get("embedder_digest") != a.get("embedder_digest"):
        fails.append(f"embedder digest changed: {b.get('embedder_digest')} -> {a.get('embedder_digest')}")
    if b.get("embed_context_tokens") != a.get("embed_context_tokens"):
        fails.append(f"embedder context changed: {b.get('embed_context_tokens')} -> "
                     f"{a.get('embed_context_tokens')} (the engine cuts long inputs by it)")
    if before.get("raw_dim") != after.get("raw_dim"):
        fails.append(f"raw vector size changed: {before.get('raw_dim')} -> {after.get('raw_dim')}")

    def _vectors(kind: str, key: str) -> None:
        bl, al = before[kind], after[kind]
        if len(bl) != len(al):
            fails.append(f"{kind}: {len(bl)} in the baseline, {len(al)} now")
            return
        worst = 1.0
        for x, y in zip(bl, al, strict=True):
            if x[key] != y[key]:
                fails.append(f"{kind}: input {x[key]!r} read back as {y[key]!r}")
                continue
            c = cosine(x["vector"], y["vector"])
            worst = min(worst, c)
            if c < min_cosine:
                fails.append(f"{kind}: {str(x[key])[:60]!r} cosine {c:.6f} < {min_cosine}")
        notes.append(f"{kind}: {len(bl)} vectors, worst cosine to baseline {worst:.7f}")

    _vectors("queries", "query")
    _vectors("rows", "entry_id")

    regressed = [
        y["entry_id"] for x, y in zip(before["rows"], after["rows"], strict=False)
        if x["entry_id"] == y["entry_id"] and x.get("stored_cosine") is not None
        and y.get("stored_cosine") is not None
        and x["stored_cosine"] >= min_cosine > y["stored_cosine"]
    ]
    for eid in regressed:
        fails.append(f"rows: {eid} reproduced its stored corpus vector before and does not now")
    off_before = sum(1 for x in before["rows"] if (x.get("stored_cosine") or 0) < min_cosine)
    notes.append(f"rows already off their stored vector in the baseline: {off_before}/{len(before['rows'])}")

    if before.get("corpus_rows") == after.get("corpus_rows"):
        # A partition can hold fewer than TOP_K rows (spec has one), so the share is of the longer list.
        overlaps = [len(set(x["top10"]) & set(y["top10"])) / max(len(x["top10"]), len(y["top10"]))
                    for x, y in zip(before["queries"], after["queries"], strict=False) if x["top10"] or y["top10"]]
        if overlaps:
            mean = sum(overlaps) / len(overlaps)
            notes.append(f"golden top-10 overlap: mean {mean:.3f}, min {min(overlaps):.1f}")
            if mean < min_overlap:
                fails.append(f"golden top-10 overlap {mean:.3f} < {min_overlap}")
    else:
        notes.append(f"corpus changed ({before.get('corpus_rows')} -> {after.get('corpus_rows')} rows): "
                     "search overlap not compared")

    for model, x in before.get("tool_smoke", {}).items():
        y = after.get("tool_smoke", {}).get(model)
        if y is None:
            fails.append(f"tool smoke: {model} not measured now")
            continue
        notes.append(f"tool smoke {model}: native {x['native']}/{x['tries']} -> {y['native']}/{y['tries']}")
        if x["native"] > 0 and y["native"] == 0:
            fails.append(f"tool smoke: {model} returned native tool calls before and none now "
                         f"(errors: {y['errors'][:2]})")
    return fails, notes


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    cap = sub.add_parser("capture", help="record the reading before the upgrade")
    cap.add_argument("--out", required=True, type=Path)
    cap.add_argument("--rows", type=int, default=200, help="corpus rows to sample (default 200)")
    cmp_ = sub.add_parser("compare", help="take the reading again and compare it with the baseline")
    cmp_.add_argument("--baseline", required=True, type=Path)
    cmp_.add_argument("--out", type=Path, help="also save the new reading here")
    cmp_.add_argument("--min-cosine", type=float, default=0.9999)
    cmp_.add_argument("--min-overlap", type=float, default=0.9)
    for sp in (cap, cmp_):
        sp.add_argument("--chat-model", action="append", default=[],
                        help="a chat model to tool-call smoke (repeatable; compare uses the baseline's)")
        sp.add_argument("--tool-tries", type=int, default=3)
    args = p.parse_args(argv)

    if args.cmd == "capture":
        if args.out.exists():
            print(f"refusing to overwrite {args.out}", file=sys.stderr)
            return 2
        reading = asyncio.run(take_reading(args, None))
        args.out.write_text(json.dumps(reading))
        args.out.chmod(0o600)  # it holds corpus text
        d = reading["daemon"]
        off = sum(1 for r in reading["rows"] if (r["stored_cosine"] or 0) < 0.9999)
        print(f"CAPTURED {args.out}: Ollama {d['version']}, {d['embedder']} {str(d['embedder_digest'])[:12]} "
              f"ctx {d['embed_context_tokens']}, {len(reading['queries'])} queries, {len(reading['rows'])} rows "
              f"({off} off their stored vector), corpus {reading['corpus_rows']}")
        for m, s in reading["tool_smoke"].items():
            print(f"  tool smoke {m}: native {s['native']}/{s['tries']} {s['errors'][:1]}")
        return 0

    before = json.loads(args.baseline.read_text())
    if before.get("format") != FORMAT:
        print(f"{args.baseline}: format {before.get('format')}, this script reads {FORMAT}", file=sys.stderr)
        return 2
    args.chat_model = list(before.get("tool_smoke", {}))
    after = asyncio.run(take_reading(args, before))
    if args.out:
        args.out.write_text(json.dumps(after))
        args.out.chmod(0o600)
    fails, notes = compare(before, after, min_cosine=args.min_cosine, min_overlap=args.min_overlap)
    for n in notes:
        print(n)
    for f in fails:
        print(f"MISMATCH {f}")
    print("PARITY" if not fails else f"{len(fails)} MISMATCH")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
