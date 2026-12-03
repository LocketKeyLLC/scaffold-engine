"""§17.2104 — scripts/dedup_backfill.py replays the ingest dedup decision over
the stored corpus and deletes the later copies of duplicate rows.

A fake MilvusClient (cosine over tiny vectors) stands in for Milvus. Texts and
URLs are invented."""
from __future__ import annotations

import importlib.util
import json
import math
import pathlib

from app.utils.text_overlap import shingle_jaccard

BASE = ("The widget server listens on port 8080 and keeps its state in a local sqlite "
        "file under the data directory, rotating logs daily.")
SAME = ("The widget server listens on port 8080 and keeps its state in a local SQLite "
        "file under the data directory; rotating logs daily")
UPDATED = ("The widget server listens on port 8080 and keeps its state in a local sqlite "
           "file under the data directory and ships logs to syslog.")
UNRELATED = ("The gadget proxy forwards each request to an upstream pool and caches "
             "responses in memory for five minutes.")
URL = "https://docs.widget-project.test/guide/server.md"


def _tool():
    spec = importlib.util.spec_from_file_location(
        "dedup_backfill", pathlib.Path(__file__).parents[1] / "scripts" / "dedup_backfill.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _row(eid, text, vec, created, *, url="https://a.test/x", title=None, domain="eng", supersedes=""):
    return {"entry_id": eid, "title": title or eid, "canonical_text": text, "domain": domain,
            "domain_tags": ["testing"], "confidence_score": 0.8, "source_type": "tech_docs",
            "source_url": url, "content_hash": eid[-8:], "model_id": "m", "version": 1,
            "supersedes_id": supersedes, "created_at": created, "updated_at": created,
            "expires_at": 0, "dense_vector": vec}


def _cos(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True)) / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


class _Iter:
    def __init__(self, rows, n):
        self._rows, self._n = list(rows), n

    def next(self):
        out, self._rows = self._rows[: self._n], self._rows[self._n:]
        return out

    def close(self):
        pass


class FakeClient:
    def __init__(self, rows, on_delete=None):
        self.rows = rows
        self.deleted: list[str] = []
        self.calls: list[str] = []
        self.on_delete = on_delete

    def query_iterator(self, *, collection_name, filter, output_fields, batch_size):
        self.calls.append("query_iterator")
        return _Iter([dict(r) for r in self.rows], 2)  # >1 page

    def search(self, *, collection_name, data, anns_field, search_params, limit, filter, output_fields):
        self.calls.append("search")
        dom = filter.split('"')[1]
        pool = [r for r in self.rows if r["domain"] == dom]
        out = []
        for v in data:
            scored = sorted(((_cos(v, r["dense_vector"]), r["entry_id"]) for r in pool), reverse=True)[:limit]
            out.append([{"entry_id": e, "distance": s, "entity": {"entry_id": e}} for s, e in scored])
        return out

    def delete(self, *, collection_name, filter):
        self.calls.append("delete")
        if self.on_delete:
            self.on_delete()
        self.deleted += [s.strip().strip('"') for s in filter.split("[", 1)[1].rstrip("]").split(",")]

    def flush(self, *, collection_name):
        self.calls.append("flush")


def _corpus():
    v = [1.0, 0.0, 0.0]
    near = [1.0, 0.02, 0.0]
    return [
        # a 3-copy cluster; the OLDEST has the lexicographically LAST id
        _row("scaffold-z-oldest", BASE, v, 100),
        _row("scaffold-a-second", SAME, near, 200, url="https://b.test/y"),
        # nearest to the (deleted) second copy: it must be matched to the kept oldest
        _row("scaffold-m-third", BASE, near, 300, url="https://c.test/z"),
        # a 2-copy cluster in another partition (a search never crosses domains)
        _row("scaffold-llm-1", UNRELATED, [0.0, 1.0, 0.0], 100, domain="llm"),
        _row("scaffold-llm-2", UNRELATED, [0.0, 1.0, 0.01], 150, domain="llm"),
        # the llm rows' vector + text, but in the eng partition: never matched to them
        _row("scaffold-eng-unrelated", UNRELATED, [0.0, 1.0, 0.0], 50),
        # §17.2103: another section of one document, updated text → would chain; not touched
        _row("scaffold-doc-s1", BASE, [0.0, 0.0, 1.0], 100, url=URL, title="widget: server.md#prose-1"),
        _row("scaffold-doc-s2", UPDATED, [0.0, 0.01, 1.0], 100, url=URL, title="widget: server.md#prose-2"),
    ]


def test_fixture_overlaps():
    assert shingle_jaccard(SAME, BASE) >= 0.9
    assert 0.6 <= shingle_jaccard(UPDATED, BASE) < 0.9


def test_plan_keeps_the_oldest_of_each_cluster_and_never_deletes_a_kept_row(tmp_path):
    tool = _tool()
    client = FakeClient(_corpus())
    lines: list[str] = []
    rc = tool.run(apply=False, backup=None, plan_path=str(tmp_path / "plan.jsonl"),
                  client=client, collection="toon_v2", out=lines.append)
    assert rc == 1
    plan = [json.loads(ln) for ln in (tmp_path / "plan.jsonl").read_text().splitlines()]
    deletes = {p["delete"]: p["keep"] for p in plan}
    assert deletes == {"scaffold-a-second": "scaffold-z-oldest",
                       "scaffold-m-third": "scaffold-z-oldest",
                       "scaffold-llm-2": "scaffold-llm-1"}
    assert set(deletes) & set(deletes.values()) == set()
    assert "scaffold-doc-s1" not in deletes and "scaffold-doc-s2" not in deletes
    assert client.deleted == [] and "delete" not in client.calls
    text = "\n".join(lines)
    assert "clusters of >2 rows: 1" in text
    assert "1 row(s) would have chained onto another chunk" in text


def test_plan_exact_deletes():
    tool = _tool()
    rows = _corpus()
    client = FakeClient(rows)
    nbrs = tool.neighbours(client, "toon_v2", rows, 10)
    plan = tool.build_plan(rows, nbrs)
    assert {p["delete"]: p["keep"] for p in plan["deletes"]} == {
        "scaffold-a-second": "scaffold-z-oldest",
        "scaffold-m-third": "scaffold-z-oldest",
        "scaffold-llm-2": "scaffold-llm-1",
    }
    assert plan["clusters"] == 2 and plan["clusters_gt2"] == 1 and plan["largest_cluster"] == 3
    assert plan["counts"]["same_source_not_chained"] == 1


def test_superseded_row_is_not_judged():
    tool = _tool()
    rows = [_row("scaffold-old", BASE, [1.0, 0.0], 100),
            _row("scaffold-dup", SAME, [1.0, 0.0], 200),
            _row("scaffold-v2", UPDATED, [0.0, 1.0], 300, supersedes="scaffold-dup")]
    plan = tool.build_plan(rows, tool.neighbours(FakeClient(rows), "toon_v2", rows, 10))
    assert plan["deletes"] == []
    assert plan["counts"]["superseded_skipped"] == 1


def test_apply_writes_the_full_backup_before_any_delete(tmp_path):
    tool = _tool()
    backup = tmp_path / "backup.jsonl"
    seen_at_delete: list[int] = []

    def check():
        seen_at_delete.append(len(backup.read_text().splitlines()) if backup.exists() else -1)

    client = FakeClient(_corpus(), on_delete=check)
    tool.DELETE_BATCH = 2  # two delete calls for three rows
    invalidated: list[set] = []
    rc = tool.run(apply=True, backup=str(backup), plan_path=str(tmp_path / "plan.jsonl"),
                  client=client, collection="toon_v2", invalidate=invalidated.append, out=lambda _s: None)
    assert rc == 0
    assert seen_at_delete == [3, 3]
    assert client.calls[-3:] == ["delete", "delete", "flush"]
    assert sorted(client.deleted) == ["scaffold-a-second", "scaffold-llm-2", "scaffold-m-third"]
    saved = [json.loads(ln) for ln in backup.read_text().splitlines()]
    assert {r["entry_id"] for r in saved} == set(client.deleted)
    full = {r["entry_id"]: r for r in _corpus()}
    for r in saved:  # every field, the vector included
        assert r == full[r["entry_id"]]
    assert invalidated == [{"eng", "llm"}]


def test_apply_refuses_when_backup_exists(tmp_path):
    tool = _tool()
    backup = tmp_path / "backup.jsonl"
    backup.write_text("earlier\n")
    client = FakeClient(_corpus())
    rc = tool.run(apply=True, backup=str(backup), plan_path=str(tmp_path / "p.jsonl"),
                  client=client, collection="toon_v2", out=lambda _s: None)
    assert rc == 2
    assert client.calls == [] and backup.read_text() == "earlier\n"


def test_apply_refuses_without_backup_and_stops_when_backup_write_fails(tmp_path):
    tool = _tool()
    client = FakeClient(_corpus())
    assert tool.run(apply=True, backup=None, client=client, collection="toon_v2",
                    out=lambda _s: None) == 2
    rc = tool.run(apply=True, backup=str(tmp_path / "missing-dir" / "b.jsonl"),
                  plan_path=str(tmp_path / "p.jsonl"), client=client, collection="toon_v2",
                  out=lambda _s: None)
    assert rc == 3
    assert "delete" not in client.calls and client.deleted == []


def test_dry_run_is_read_only(tmp_path):
    tool = _tool()
    client = FakeClient(_corpus())
    tool.run(apply=False, backup=None, plan_path=str(tmp_path / "p.jsonl"), client=client,
             collection="toon_v2", out=lambda _s: None)
    assert set(client.calls) <= {"query_iterator", "search"}
