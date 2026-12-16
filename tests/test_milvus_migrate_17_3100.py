"""§17.3100 — scripts/milvus_migrate.py: the 2.5 → 2.6 LOGICAL migration of toon_v2.

The fake below is an in-memory Milvus SERVER (collections, rows, filters, search), not a mock of the migrator: the
migrator's own code runs end to end against it. Its collections are built from the engine's real schema builder, it
rejects a write of the BM25 Function's output column (as Milvus does), and it records every call so a test can prove
the source was never written.
"""
from __future__ import annotations

import importlib.util
import math
import pathlib
import random
import re

import pytest

from app.utils import milvus_utils as mu

_spec = importlib.util.spec_from_file_location("milvus_migrate", pathlib.Path("scripts/milvus_migrate.py"))
mm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mm)

WRITES = {"create_collection", "upsert", "insert", "delete", "flush", "drop_collection", "load_collection",
          "release_collection", "rename_collection", "create_index", "drop_index", "truncate_collection"}


class _Iter:
    def __init__(self, rows, batch):
        self.rows, self.batch, self.i = rows, batch, 0

    def next(self):
        out = self.rows[self.i:self.i + self.batch]
        self.i += self.batch
        return out

    def close(self):
        pass


class FakeMilvus:
    """One Milvus server holding toon_v2-shaped collections."""

    def __init__(self):
        self.cols: dict[str, dict] = {}
        self.calls: list[str] = []

    # -- schema ------------------------------------------------------------------------------------
    def has_collection(self, name):
        self.calls.append("has_collection")
        return name in self.cols

    def prepare_index_params(self):
        from pymilvus import MilvusClient
        return MilvusClient.prepare_index_params()

    def create_collection(self, *, collection_name, schema, index_params, num_partitions, properties):
        self.calls.append("create_collection")
        d = schema.to_dict()
        self.cols[collection_name] = {
            "fields": d["fields"], "functions": d.get("functions", []), "num_partitions": num_partitions,
            "properties": properties, "indexes": [i.field_name for i in index_params], "rows": {}}

    def describe_collection(self, name):
        self.calls.append("describe_collection")
        c = self.cols[name]
        return {"collection_name": name, "fields": c["fields"], "num_partitions": c["num_partitions"],
                "properties": c["properties"]}

    def load_collection(self, name):
        self.calls.append("load_collection")

    def list_indexes(self, name):
        self.calls.append("list_indexes")
        return list(self.cols[name]["indexes"])

    def describe_index(self, name, index_name):
        self.calls.append("describe_index")
        n = len(self.cols[name]["rows"])
        return {"total_rows": n, "indexed_rows": n, "pending_index_rows": 0}

    # -- data --------------------------------------------------------------------------------------
    def _outputs(self, name):
        return {o for f in self.cols[name]["functions"] for o in f.get("output_field_names", [])}

    def upsert(self, *, collection_name, data):
        self.calls.append("upsert")
        names = {f["name"] for f in self.cols[collection_name]["fields"]}
        for r in data:
            bad = set(r) & self._outputs(collection_name)
            if bad:
                raise ValueError(f"function output field {bad} cannot be written")
            unknown = set(r) - names
            if unknown:
                raise ValueError(f"unknown fields {unknown}")
            self.cols[collection_name]["rows"][r["entry_id"]] = dict(r)

    def flush(self, name):
        self.calls.append("flush")

    def _match(self, flt):
        if not flt:
            return lambda r: True
        m = re.fullmatch(r'domain == "([^"]*)"', flt)
        if m:
            return lambda r: r["domain"] == m.group(1)
        m = re.fullmatch(r'entry_id in \[(.*)\]', flt)
        if m:
            ids = set(re.findall(r'"([^"]*)"', m.group(1)))
            return lambda r: r["entry_id"] in ids
        raise AssertionError(f"filter the fake does not know: {flt!r}")

    def _rows(self, name, flt):
        f = self._match(flt)
        return [r for _, r in sorted(self.cols[name]["rows"].items()) if f(r)]

    def query(self, *, collection_name, filter, output_fields, consistency_level=None):
        self.calls.append("query")
        rows = self._rows(collection_name, filter)
        if output_fields == ["count(*)"]:
            return [{"count(*)": len(rows)}]
        return [{k: r.get(k) for k in output_fields} for r in rows]

    def query_iterator(self, *, collection_name, batch_size, output_fields, filter="", consistency_level=None):
        self.calls.append("query_iterator")
        return _Iter([{k: r.get(k) for k in output_fields} for r in self._rows(collection_name, filter)], batch_size)

    def search(self, *, collection_name, data, anns_field, search_params, filter, limit, output_fields,
               consistency_level=None):
        self.calls.append("search")
        rows = self._rows(collection_name, filter)
        q = data[0]
        if anns_field == mu.VECTOR_FIELD:
            def score(r):
                v = r[mu.VECTOR_FIELD]
                return sum(a * b for a, b in zip(q, v, strict=True)) / (math.hypot(*q) * math.hypot(*v) or 1)
        else:
            toks = set(q.lower().split())

            def score(r):
                return len(toks & set((r.get(mu.SEARCH_TEXT_FIELD) or "").lower().split()))
        ranked = sorted(rows, key=lambda r: (-score(r), r["entry_id"]))[:limit]
        return [[{"id": r["entry_id"], "distance": score(r), "entity": {"entry_id": r["entry_id"]}} for r in ranked]]


def _row(i: int, domain: str, rnd: random.Random) -> dict:
    return {"entry_id": f"e{i:05d}", "title": f"title {i} {domain}", "canonical_text": f"body {i} word{i % 13}",
            "domain": domain, "domain_tags": [domain, f"t{i % 3}"], "confidence_score": 0.5 + (i % 5) / 10,
            "source_type": "web", "source_url": f"https://docs.invalid/{i}", "content_hash": f"{i:064x}",
            "model_id": "nomic-embed-text", "version": 1 + i % 2, "supersedes_id": "", "created_at": 1700000000 + i,
            "updated_at": 1700000000 + i, "expires_at": 0, "dense_vector": [rnd.uniform(-1, 1) for _ in range(8)]}


def _source(n: int = 1300, domains=("eng", "qa", "rag", "code")) -> FakeMilvus:
    """A 2.5 source as the engine writes it: created by the engine's code, rows through with_derived_fields."""
    src = FakeMilvus()
    mu.create_toon_v2_collection(src, bm25=True, num_partitions=64)
    rnd = random.Random(7)  # noqa: S311 — a seeded fixture, not a secret
    rows = [_row(i, domains[i % len(domains)], rnd) for i in range(n)]
    src.upsert(collection_name="toon_v2", data=mu.with_derived_fields(src, rows))
    src.calls.clear()
    return src


@pytest.fixture(autouse=True)
def _fresh_layout_memo():
    mu._search_text_present.clear()      # the memo is keyed on id(client); fakes come and go
    yield
    mu._search_text_present.clear()


def _run(src, dst, *extra):
    return mm.main(["--source", "http://old.invalid:19530", "--target", "http://new.invalid:19530",
                    "--batch-size", "500", *extra], src_client=src, dst_client=dst)


def test_a_full_copy_lands_every_row_and_verifies(capsys):
    src, dst = _source(), FakeMilvus()
    assert _run(src, dst) == 0
    out = capsys.readouterr().out
    assert "copy: 1300 rows read, 1300 written" in out and "VERIFIED" in out
    assert dst.cols["toon_v2"]["rows"].keys() == src.cols["toon_v2"]["rows"].keys()
    for eid, r in src.cols["toon_v2"]["rows"].items():
        t = dst.cols["toon_v2"]["rows"][eid]
        assert t == r                                         # every column, search_text included
        assert mu.BM25_SPARSE_FIELD not in t                  # the Function's output is never written


def test_the_target_is_made_by_the_engines_own_code():
    src, dst = _source(), FakeMilvus()
    _run(src, dst)
    want = FakeMilvus()
    mu.create_toon_v2_collection(want, bm25=True, num_partitions=64)
    got, ref = dst.cols["toon_v2"], want.cols["toon_v2"]
    assert got["fields"] == ref["fields"] and got["functions"] == ref["functions"]
    assert got["indexes"] == ref["indexes"] and got["properties"] == {"partitionkey.isolation": "true"}
    assert got["num_partitions"] == 64                         # the source's count, not a default


def test_the_source_is_never_written():
    src, dst = _source(), FakeMilvus()
    assert _run(src, dst) == 0
    assert not WRITES & set(src.calls), sorted(WRITES & set(src.calls))
    ro = mm.ReadOnlyClient(src)
    for m in sorted(WRITES):
        with pytest.raises(PermissionError):
            getattr(ro, m)


def test_a_rerun_writes_nothing_and_a_partial_target_is_resumed(capsys):
    src, dst = _source(), FakeMilvus()
    assert _run(src, dst) == 0
    capsys.readouterr()
    assert _run(src, dst) == 0
    assert "1300 rows read, 0 written" in capsys.readouterr().out
    # an interrupted run: the target holds only some rows, one of them stale
    rows = dst.cols["toon_v2"]["rows"]
    for eid in list(rows)[::3]:
        del rows[eid]
    stale = next(iter(rows))
    rows[stale]["title"] = "old title"
    assert _run(src, dst) == 0
    assert "1300 rows read, 435 written" in capsys.readouterr().out   # 434 missing + 1 stale
    assert rows[stale]["title"] == src.cols["toon_v2"]["rows"][stale]["title"]


@pytest.mark.parametrize("damage", ["drop_row", "content_hash", "vector", "extra_row", "search_text"])
def test_verify_only_catches_every_kind_of_difference(damage, capsys):
    src, dst = _source(), FakeMilvus()
    assert _run(src, dst) == 0
    rows = dst.cols["toon_v2"]["rows"]
    victim = sorted(rows)[len(rows) // 2]
    if damage == "drop_row":
        del rows[victim]
    elif damage == "content_hash":
        rows[victim]["content_hash"] = "f" * 64
    elif damage == "vector":
        rows[victim]["dense_vector"] = [x + 0.25 for x in rows[victim]["dense_vector"]]
    elif damage == "extra_row":
        rows["zz-extra"] = dict(rows[victim], entry_id="zz-extra")
    else:
        rows[victim][mu.SEARCH_TEXT_FIELD] = "something else"
    capsys.readouterr()
    assert _run(src, dst, "--verify-only") == 1
    assert "MISMATCH" in capsys.readouterr().out


def test_reference_searches_compare_dense_and_bm25_per_domain(capsys):
    src, dst = _source(), FakeMilvus()
    assert _run(src, dst, "--seeds", "3", "--phrase", "word5 body") == 0
    out = capsys.readouterr().out
    # 4 domains x 3 seeds dense + 4 x 3 title BM25 + 1 phrase x 4 domains
    assert "reference searches: 28 (12 dense, 16 BM25) over 4 domains; 28 identical, 0 differ" in out
    # reorder one domain's neighbours on the target: the dense comparison must see it
    rows = dst.cols["toon_v2"]["rows"]
    for r in rows.values():
        if r["domain"] == "qa":
            r["dense_vector"] = [-x for x in r["dense_vector"]]
    assert _run(src, dst, "--verify-only", "--seeds", "3") == 1
    assert "DIFF dense" in capsys.readouterr().out


def test_a_source_not_in_the_engines_layout_is_refused(capsys):
    src = FakeMilvus()
    mu.create_toon_v2_collection(src, bm25=True, search_text=False, num_partitions=64)   # the pre-§17.2226 layout
    dst = FakeMilvus()
    assert _run(src, dst) == 2
    assert "migrate_toon_v2_search_text" in capsys.readouterr().err
    assert "create_collection" not in dst.calls


def test_a_target_with_other_fields_is_refused(capsys):
    src, dst = _source(), FakeMilvus()
    mu.create_toon_v2_collection(dst, bm25=False, num_partitions=64)
    assert _run(src, dst) == 2
    assert "other fields" in capsys.readouterr().err


def test_source_and_target_must_differ(capsys):
    assert mm.main(["--source", "http://m.invalid:19530", "--target", "http://m.invalid:19530/"],
                   src_client=FakeMilvus(), dst_client=FakeMilvus()) == 2
