"""§17.2082 — the integration lane never writes the live corpus.

The integration lane runs on the TEST database with the live `.env`, so
`milvus_uri` is the live `toon_v2`. The §17.946 guard (MilvusClient
construction blocked) is uninstalled for `integration`-marked tests, and
test_assist_flow.py's completions ingested "Exemplar — job <id8>
(assist_completed)" rows into the operator's corpus on every run.

These tests drive the PRODUCTION write paths (`flywheel.withdraw_exemplar`,
`flywheel.delete_exemplar_entries`, `rag_pipeline.ingest_entries`) through a
REAL `pymilvus.MilvusClient` whose connection handler is a recording fake, so
reads and writes run pymilvus's own client code and nothing reaches a server:
a guarded write must stop BEFORE the handler, a read must reach it. Plus the
subprocess half (sitecustomize) and a static gate over tests/integration.
"""
from __future__ import annotations

import ast
import asyncio
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import _live_write_guard as guard

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION_DIR = ROOT / "tests" / "integration"
JOB = "5a1c0de2-7b44-4f0e-9d8a-3c6f1e2b9a71"


# --------------------------------------------------------------------------- fake handler under a REAL client
class RecordingHandler:
    """Stands in for pymilvus's gRPC handler: records every call, answers reads."""

    def __init__(self, rows: list[dict] | None = None):
        self.rows = rows or []
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        def _call(*_a, **_kw):
            self.calls.append(name)
            if name == "query":
                return [dict(r) for r in self.rows]
            if name == "search":
                return [[]]
            if name == "describe_collection":
                return {"fields": [{"name": "entry_id", "is_primary": True}]}
            return SimpleNamespace(primary_keys=[], delete_count=0, upsert_count=1,
                                   insert_count=1, succ_count=1, cost=0, timestamp=0)
        return _call


def recording_client(rows: list[dict] | None = None):
    """A real ``pymilvus.MilvusClient`` (its methods, as patched by any guard)
    over a recording handler — never connected to anything."""
    from pymilvus import MilvusClient

    class _Client(MilvusClient):
        def __init__(self):  # noqa: D401 — no connection: the handler is the fake
            self._config = SimpleNamespace(db_name="")
            self._handler = RecordingHandler(rows)

    return _Client()


WRITE_CALLS = {"delete", "flush", "upsert_rows", "upsert", "insert_rows", "insert", "batch_insert"}


@pytest.fixture
def corpus(monkeypatch):
    """`rag_pipeline._get_client` → a recording client holding one exemplar of JOB."""
    from app.modules import rag_pipeline as rp

    client = recording_client([{"entry_id": "exemplar-5a1c0de2", "domain": "eng",
                                "source_url": f"job:{JOB}", "created_at": 1}])
    monkeypatch.setattr(rp, "_get_client", lambda: client)
    guard.take_corpus_write_attempts()
    yield client
    guard.take_corpus_write_attempts()  # the attempts are this test's subject, not a leak


# --------------------------------------------------------------------------- the allow-list
def test_the_guard_blocks_every_non_read_method_and_lets_reads_through():
    from pymilvus import AsyncMilvusClient, MilvusClient

    writes = set(guard.milvus_write_methods(MilvusClient))
    for name in ("insert", "upsert", "delete", "flush", "flush_all", "compact", "create_collection",
                 "drop_collection", "create_index", "drop_index", "create_partition", "drop_partition",
                 "release_collection", "rename_collection", "truncate_collection",
                 "alter_collection_properties", "add_collection_field", "restore_snapshot", "create_alias"):
        assert name in writes, name
    for name in ("query", "search", "hybrid_search", "get", "describe_collection", "has_collection",
                 "list_collections", "get_collection_stats", "load_collection", "close", "create_schema"):
        assert name not in writes and guard.is_milvus_read(name), name
    assert {"insert", "upsert", "delete", "flush"} <= set(guard.milvus_write_methods(AsyncMilvusClient))
    # installed for this test by tests/conftest.py, on the class itself
    assert guard.corpus_guard_installed()
    for name in ("insert", "upsert", "delete", "flush", "drop_collection"):
        assert getattr(getattr(MilvusClient, name), "__corpus_guard__", False), name
    for name in ("query", "search", "describe_collection", "load_collection"):
        assert not getattr(getattr(MilvusClient, name), "__corpus_guard__", False), name


# --------------------------------------------------------------------------- production write paths
def test_withdraw_exemplar_reads_the_match_and_deletes_nothing(corpus):
    """The §17.2074 withdraw: its Strong query runs (a read), its delete+flush are blocked."""
    from app.modules import flywheel

    removed = asyncio.run(flywheel.withdraw_exemplar(JOB, reason="t17_2082"))
    assert removed is None  # fail-soft: the blocked delete is logged, not raised …
    assert corpus._handler.calls == ["query"]  # … the read reached the handler, no write did
    attempts = guard.take_corpus_write_attempts()  # … and the attempt is recorded for the conftest
    assert [a["method"] for a in attempts] == ["delete"]
    assert attempts[0]["collection"] == "toon_v2"
    assert "test_withdraw_exemplar_reads_the_match_and_deletes_nothing" in attempts[0]["test"]


def test_delete_exemplar_entries_raises_the_named_error(corpus):
    from app.modules import flywheel

    with pytest.raises(guard.LiveCorpusWriteBlocked, match=r"§17\.2082 BLOCKED: MilvusClient\.delete\(\)"):
        asyncio.run(flywheel.delete_exemplar_entries(["exemplar-5a1c0de2"]))
    assert not WRITE_CALLS & set(corpus._handler.calls)
    rows = asyncio.run(flywheel.list_exemplars())  # a read through the same client passes
    assert [r["job_id"] for r in rows] == [JOB]


def test_ingest_entries_upserts_nothing(corpus, monkeypatch):
    """`ingest_entries` swallows a failed upsert (`ingest_upsert_failed`) — the
    recorded attempt is what makes the block visible."""
    from app.modules import rag_pipeline as rp

    async def _vectors(texts):
        return [[0.0] * 512 for _ in texts]

    monkeypatch.setattr(rp, "_embed_contents_batch", _vectors)
    corpus._handler.rows = []  # no exact-hash match: the entry goes on to Pass 3
    stats = asyncio.run(rp.ingest_entries([{
        "title": "Exemplar — job 5a1c0de2 (assist_completed)",
        "canonical_text": "fixture text that must never reach a corpus",
        "source_type": "exemplar", "source_url": f"job:{JOB}", "confidence_score": 0.9,
    }], domain="eng"))
    assert stats["new"] == 0
    assert "search" in corpus._handler.calls  # the dedup read ran
    assert not WRITE_CALLS & set(corpus._handler.calls)
    assert [a["method"] for a in guard.take_corpus_write_attempts()] == ["upsert"]


# --------------------------------------------------------------------------- engines the lane starts
def test_a_child_interpreter_with_the_lane_env_is_guarded_and_ingest_is_off():
    env = {**os.environ, **guard.corpus_guard_subprocess_env()}
    out = subprocess.run(
        [sys.executable, "-c", textwrap.dedent("""
            from pymilvus import MilvusClient
            from app.config import settings
            print(getattr(MilvusClient.upsert, "__corpus_guard__", False),
                  getattr(MilvusClient.delete, "__corpus_guard__", False),
                  getattr(MilvusClient.query, "__corpus_guard__", False),
                  settings.exemplar_ingest_enabled, settings.exemplar_orphan_sweep_enabled)
        """)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.split() == ["True", "True", "False", "False", "False"]


def test_the_lane_env_puts_the_guard_site_first_and_keeps_the_rest():
    env = guard.corpus_guard_subprocess_env({"PYTHONPATH": "/code:/code/sdk"})
    assert env["PYTHONPATH"].split(os.pathsep) == [guard.CORPUS_GUARD_SITE_DIR, "/code", "/code/sdk"]
    assert (Path(guard.CORPUS_GUARD_SITE_DIR) / "sitecustomize.py").is_file()
    assert env[guard.CORPUS_GUARD_ENV] == "1"


def test_the_integration_conftest_applies_the_lane_env_and_the_valves():
    """A gate goes blind when code moves: the integration conftest must still wire both halves."""
    src = (INTEGRATION_DIR / "conftest.py").read_text()
    assert "corpus_guard_subprocess_env()" in src
    assert '"exemplar_ingest_enabled", False' in src
    assert '"exemplar_orphan_sweep_enabled", False' in src


# --------------------------------------------------------------------------- static gate over tests/integration
_CLIENT_FACTORIES = {"MilvusClient", "AsyncMilvusClient", "get_client", "_get_client", "get_milvus_client"}
_FAKE_HINTS = ("fake", "stub", "mock", "recording")


def _terminal(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def direct_milvus_writes(source: str, filename: str = "<src>") -> list[str]:
    """Calls of a Milvus WRITE method on a real client in ``source``: a name bound
    from ``MilvusClient(...)``/``get_client()``/``_get_client()``, that call
    itself (chained), or a receiver named like a Milvus client. A receiver named
    fake/stub/mock is a fake and passes."""
    from pymilvus import MilvusClient

    writes = set(guard.milvus_write_methods(MilvusClient))
    tree = ast.parse(source, filename)
    clients: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call) \
                and _terminal(node.value.func) in _CLIENT_FACTORIES:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            clients.update(t.id for t in targets if isinstance(t, ast.Name))
        if isinstance(node, ast.withitem) and isinstance(node.context_expr, ast.Call) \
                and _terminal(node.context_expr.func) in _CLIENT_FACTORIES \
                and isinstance(node.optional_vars, ast.Name):
            clients.add(node.optional_vars.id)
    hits = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in writes):
            continue
        recv = node.func.value
        name = ast.unparse(recv)
        if any(h in name.lower() for h in _FAKE_HINTS):
            continue
        real = (isinstance(recv, ast.Name) and recv.id in clients) \
            or (isinstance(recv, ast.Call) and _terminal(recv.func) in _CLIENT_FACTORIES) \
            or "milvus" in name.lower()
        if real:
            hits.append(f"{filename}:{node.lineno}: {name}.{node.func.attr}(...)")
    return hits


def test_no_integration_test_writes_milvus_directly():
    hits = []
    for path in sorted(INTEGRATION_DIR.rglob("*.py")):
        hits += direct_milvus_writes(path.read_text(), str(path.relative_to(ROOT)))
    assert not hits, "§17.2082 — an integration test writes Milvus without a fake:\n" + "\n".join(hits)


def test_the_static_gate_bites_and_misses_correctly():
    planted = textwrap.dedent("""
        from pymilvus import MilvusClient
        from app.modules import rag_pipeline as rp
        from app.utils.milvus_utils import get_client

        def t1(settings):
            c = MilvusClient(settings.milvus_uri)
            c.query(collection_name="toon_v2", filter="x")          # read: fine
            c.insert(collection_name="toon_v2", data=[{}])           # HIT
        def t2():
            rp._get_client().delete(collection_name="toon_v2", filter="x")   # HIT (chained)
        def t3(milvus):
            milvus.flush("toon_v2")                                  # HIT (named like a client)
        def t4():
            with get_client() as client:
                client.drop_collection("toon_v2")                    # HIT
        def t5(session, items, fake):
            fake.delete(collection_name="toon_v2", filter="x")       # a fake: fine
            session.delete(object())                                 # not Milvus: fine
            items.insert(0, 1)                                       # not Milvus: fine
            fake_milvus = object()
            fake_milvus.upsert(collection_name="toon_v2", data=[])   # named fake: fine
    """)
    hits = direct_milvus_writes(planted, "planted.py")
    assert [h.split(": ", 1)[1] for h in hits] == [
        "c.insert(...)", "rp._get_client().delete(...)", "milvus.flush(...)", "client.drop_collection(...)",
    ], hits
