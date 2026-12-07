"""§17.2275 — scripts/trial_reembed_nomic_prefix.py: the trial copy reads the
source only, writes only its own trial collection, and re-embeds every row as
"search_document: " + the ingest embedding text."""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from typing import Any

import pytest

_PATH = os.path.join(os.path.dirname(__file__), "..", "scripts", "trial_reembed_nomic_prefix.py")
_spec = importlib.util.spec_from_file_location("trial_reembed_mod", _PATH)
mod = importlib.util.module_from_spec(_spec)
sys.modules["trial_reembed_mod"] = mod
_spec.loader.exec_module(mod)

TRIAL = "toon_v2_nomic_trial"


def _row(i: int, **kw: Any) -> dict:
    r = {"entry_id": f"e{i:03d}", "title": f"Title {i}", "canonical_text": f"body {i}",
         "domain": "eng", "domain_tags": ["a", "b"], "confidence_score": 0.8,
         "source_type": "tech_docs", "source_url": "u", "content_hash": f"h{i}",
         "model_id": "nomic-embed-text", "version": 1, "supersedes_id": "",
         "created_at": 1, "updated_at": 1, "expires_at": 2}
    r.update(kw)
    return r


_FIELDS = [{"name": n} for n in _row(0)] + [
    {"name": "dense_vector"}, {"name": "search_text"},
    {"name": "sparse_bm25", "is_function_output": True}]


class _Iter:
    def __init__(self, rows, fields, batch):
        self._pages = [[{k: r[k] for k in fields} for r in rows[i:i + batch]]
                       for i in range(0, len(rows), batch)]

    def next(self):
        return self._pages.pop(0) if self._pages else []

    def close(self):
        pass


class FakeClient:
    """Records every call; a write to anything but the trial fails the test."""

    def __init__(self, rows: list[dict], existing: dict[str, dict] | None = None):
        self.data = {"toon_v2": list(rows)}
        self.props = {"toon_v2": {"partitionkey.isolation": "true"}}
        for name, props in (existing or {}).items():
            self.data[name] = []
            self.props[name] = props
        self.writes: list[tuple[str, str]] = []

    # reads
    def has_collection(self, name):
        return name in self.data

    def describe_collection(self, name):
        return {"fields": _FIELDS, "properties": self.props[name], "num_partitions": 64,
                "functions": []}

    def list_indexes(self, name):
        return ["dense_vector"]

    def describe_index(self, name, idx):
        return {"field_name": "dense_vector", "index_type": "HNSW_SQ", "metric_type": "COSINE",
                "M": "16", "index_name": idx, "total_rows": 9, "state": "Finished"}

    def query_iterator(self, collection_name, batch_size, filter, output_fields):
        return _Iter(self.data[collection_name], output_fields, batch_size)

    def get_collection_stats(self, name):
        return {"row_count": len(self.data[name])}

    def prepare_index_params(self):
        class _IP(list):
            def add_index(self, **kw):
                self.append(kw)
        return _IP()

    # writes
    def _w(self, op, name):
        assert name == TRIAL, f"write {op} to {name}"
        self.writes.append((op, name))

    def create_collection(self, collection_name, **kw):
        self._w("create", collection_name)
        self.data[collection_name] = []
        self.props[collection_name] = kw["properties"]
        self.create_kw = kw

    def drop_collection(self, collection_name):
        self._w("drop", collection_name)
        del self.data[collection_name]

    def insert(self, collection_name, data):
        self._w("insert", collection_name)
        self.data[collection_name].extend(data)

    def flush(self, collection_name):
        self._w("flush", collection_name)


@pytest.fixture(autouse=True)
def _no_schema_build(monkeypatch):
    monkeypatch.setattr(mod, "schema_from_description", lambda desc: "SCHEMA")
    monkeypatch.setattr(mod, "with_derived_fields",
                        lambda c, rows, name: [{**r, "search_text": r["title"]} for r in rows])


def _embed_recorder():
    seen: list[str] = []

    async def embed(texts):
        seen.extend(texts)
        return [[float(len(t))] + [1.0] * 767 for t in texts]
    return embed, seen


def _run(client, **kw):
    kw.setdefault("embed_fn", _embed_recorder()[0])
    return asyncio.run(mod.run(client, source="toon_v2", target=kw.pop("target", TRIAL), **kw))


@pytest.mark.parametrize("target", ["toon_v2", "toon_v2_copy", ""])
def test_refuses_source_live_and_non_trial_names(target):
    c = FakeClient([_row(1), _row(2)])
    with pytest.raises(mod.TrialGuardError):
        _run(c, target=target, execute=True)
    assert c.writes == []


def test_refuses_an_existing_collection_that_is_not_our_trial():
    c = FakeClient([_row(1), _row(2)], existing={TRIAL: {}})
    with pytest.raises(mod.TrialGuardError):
        _run(c, execute=True, recreate=True)
    assert c.writes == []


def test_writer_refuses_any_other_collection():
    w = mod._TrialWriter(FakeClient([]), TRIAL, "toon_v2")
    for name in ("toon_v2", "other_trial"):
        with pytest.raises(mod.TrialGuardError):
            w.insert(name, [_row(1)])
        with pytest.raises(mod.TrialGuardError):
            w.drop(name)
    with pytest.raises(mod.TrialGuardError):
        mod._TrialWriter(FakeClient([]), "toon_v2", "toon_v2")


def test_dry_run_is_default_shape_and_writes_nothing():
    c = FakeClient([_row(i) for i in range(5)])
    embed, seen = _embed_recorder()
    stats = _run(c, execute=False, embed_fn=embed)
    assert stats["dry_run"] and stats["source_rows"] == 5 and stats["mode"] == "create"
    assert c.writes == [] and seen == []
    a = mod.build_parser().parse_args(["--collection", TRIAL])
    assert a.execute is False and a.source == "toon_v2" and a.concurrency == 2
    with pytest.raises(SystemExit):
        mod.build_parser().parse_args(["--collection", TRIAL, "--concurrency", "4"])


def test_execute_copies_every_row_with_prefixed_document_vectors():
    rows = [_row(i) for i in range(1, 6)] + [_row(9, title="", canonical_text="", domain_tags=[])]
    c = FakeClient(rows)
    embed, seen = _embed_recorder()
    stats = _run(c, execute=True, batch_size=2, embed_fn=embed)
    assert stats["inserted"] == 5 and stats["skipped_empty"] == 1 and stats["errors"] == 0
    # every embedded text is the ingest text with the nomic document prefix
    assert sorted(seen) == sorted(f"search_document: Title {i}\nTopics: a, b\nbody {i}" for i in range(1, 6))
    out = {r["entry_id"]: r for r in c.data[TRIAL]}
    for i in range(1, 6):
        src, got = _row(i), out[f"e{i:03d}"]
        assert {k: got[k] for k in src} == src  # every stored field carried unchanged
        assert len(got["dense_vector"]) == 512
    # the source was never written, the trial was created with the marker + source props
    assert c.data["toon_v2"] == rows
    assert c.props[TRIAL]["scaffold.trial_of"] == "toon_v2"
    assert c.props[TRIAL]["partitionkey.isolation"] == "true"
    assert c.create_kw["num_partitions"] == 64
    assert c.create_kw["index_params"] == [{"field_name": "dense_vector", "index_type": "HNSW_SQ",
                                            "metric_type": "COSINE", "params": {"M": "16"}}]
    assert ("flush", TRIAL) in c.writes


def test_resume_skips_rows_already_in_our_trial():
    c = FakeClient([_row(i) for i in range(1, 5)], existing={TRIAL: {"scaffold.trial_of": "toon_v2"}})
    c.data[TRIAL] = [_row(1), _row(2)]
    embed, seen = _embed_recorder()
    stats = _run(c, execute=True, embed_fn=embed)
    assert stats["mode"] == "resume" and stats["already_present"] == 2 and stats["inserted"] == 2
    assert len(seen) == 2 and ("create", TRIAL) not in c.writes


def test_concurrency_is_capped_at_two():
    c = FakeClient([_row(i) for i in range(12)])
    live = {"now": 0, "max": 0}

    async def embed(texts):
        live["now"] += 1
        live["max"] = max(live["max"], live["now"])
        await asyncio.sleep(0.01)
        live["now"] -= 1
        return [[1.0] * 768 for _ in texts]
    _run(c, execute=True, batch_size=1, concurrency=8, embed_fn=embed)
    assert live["max"] == 2


def test_schema_copy_restores_analyzer_params_from_a_live_description():
    pytest.importorskip("pymilvus")
    from pymilvus import DataType
    desc = {"auto_id": False, "enable_dynamic_field": False, "fields": [
        {"name": "entry_id", "type": DataType.VARCHAR, "params": {"max_length": 128}, "is_primary": True},
        {"name": "search_text", "type": DataType.VARCHAR,
         "params": {"max_length": 65535, "enable_analyzer": "true", "analyzer_params": '{"type":"standard"}'}},
        {"name": "dense_vector", "type": DataType.FLOAT_VECTOR, "params": {"dim": 512}},
        {"name": "sparse_bm25", "type": DataType.SPARSE_FLOAT_VECTOR, "is_function_output": True}],
        "functions": [{"name": "bm25_search_text", "description": "", "type": 1, "input_field_names": ["search_text"],
                       "output_field_names": ["sparse_bm25"], "params": {}}]}
    s = _real_schema(desc)
    st = next(f for f in s.fields if f.name == "search_text")
    assert st.params["analyzer_params"] == {"type": "standard"}
    assert st.params["enable_analyzer"] is True
    assert [f.name for f in s.functions] == ["bm25_search_text"]
    assert mod.copy_fields(desc) == ["entry_id"]


# the autouse fixture stubs schema_from_description; keep the real one for its own test
_real_schema = mod.schema_from_description
