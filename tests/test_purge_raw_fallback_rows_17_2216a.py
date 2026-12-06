"""§17.2216a — scripts/purge_raw_fallback_rows.py: the rows the extract-failure fallback ingested unread
(community + untagged) are planned, nothing else; --apply backs every row up before any delete."""
from __future__ import annotations

import importlib.util
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _tool():
    spec = importlib.util.spec_from_file_location("purge_raw_fallback_rows", ROOT / "scripts/purge_raw_fallback_rows.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _row(eid, *, st="community", tags=(), title="t", text="x" * 400, url="https://a.test/x", domain="eng"):
    return {"entry_id": eid, "title": title, "canonical_text": text, "domain": domain, "domain_tags": list(tags),
            "source_type": st, "source_url": url, "dense_vector": [0.1, 0.2], "search_text": f"{title} {text}"}


class _Iter:
    def __init__(self, rows):
        self._rows = list(rows)

    def next(self):
        out, self._rows = self._rows[:2], self._rows[2:]
        return out

    def close(self):
        pass


class FakeClient:
    def __init__(self, rows, on_delete=None):
        self.rows, self.deleted, self.calls, self.on_delete = rows, [], [], on_delete
        self.output_fields = None

    def describe_collection(self, name):
        return {"fields": [{"name": n} for n in ("entry_id", "title", "canonical_text", "domain", "domain_tags",
                                                 "source_type", "source_url", "dense_vector", "search_text",
                                                 "sparse_bm25")]}

    def query_iterator(self, *, collection_name, filter, output_fields, batch_size):
        self.calls.append("query_iterator")
        self.output_fields = list(output_fields)
        want = filter.split('"')[1]
        return _Iter([dict(r) for r in self.rows if r["source_type"] == want])

    def delete(self, *, collection_name, filter):
        self.calls.append("delete")
        if self.on_delete:
            self.on_delete()
        self.deleted += [s.strip().strip('"') for s in filter.split("[", 1)[1].rstrip("]").split(",")]

    def flush(self, *, collection_name):
        self.calls.append("flush")


def _corpus():
    return [
        _row("raw-jf-1", title="10.11.1 New Library", text="You signed in with another tab or window. jellyfin"),
        _row("raw-jf-2", url="https://forum.jellyfin.org/t-x", text="2025-11-12, 01:44 AM I have tested"),
        _row("raw-other", title="Wrong category", text="hase 0: Cleaning up misplaced movies"),
        _row("tagged-jf", tags=["jellyfin"], text="Jellyfin 10.11 moved the library DB to EF Core"),
        _row("tagged-other", tags=["dns"], text="Unbound listens on 5335"),
        _row("docs-untagged-jf", st="tech_docs", text="Jellyfin docs page"),
    ]


def test_the_plan_is_untagged_community_rows_only_and_match_narrows_it():
    t = _tool()
    rows = _corpus()
    assert [r["entry_id"] for r in t.plan(rows)] == ["raw-jf-1", "raw-jf-2", "raw-other"]
    assert [r["entry_id"] for r in t.plan(rows, "JELLYFIN")] == ["raw-jf-1", "raw-jf-2"]
    assert t.is_raw_fallback({"source_type": "community", "domain_tags": "  "})
    assert t.is_raw_fallback({"source_type": "community", "domain_tags": ["", " "]})
    assert not t.is_raw_fallback({"source_type": "community", "domain_tags": "dns"})


def test_dry_run_is_read_only_and_never_asks_for_the_bm25_output(tmp_path):
    t = _tool()
    c = FakeClient(_corpus())
    out: list[str] = []
    assert t.run(apply=False, backup=None, match="jellyfin", client=c, collection="toon_v2",
                 invalidate=lambda d: out.append("INVALIDATED"), out=out.append) == 1
    assert c.calls == ["query_iterator"] and c.deleted == [] and "INVALIDATED" not in out
    assert "sparse_bm25" not in c.output_fields and "search_text" in c.output_fields
    assert any("planned (match 'jellyfin'): 2" in line for line in out), out


def test_apply_writes_the_full_backup_before_any_delete(tmp_path):
    t = _tool()
    bk = tmp_path / "bk.jsonl"
    seen = {}

    def check():
        seen["lines"] = bk.read_text().splitlines() if bk.exists() else []
    c = FakeClient(_corpus(), on_delete=check)
    inval: list[set] = []
    assert t.run(apply=True, backup=str(bk), match="jellyfin", client=c, collection="toon_v2",
                 invalidate=inval.append, out=lambda s: None) == 0
    assert sorted(c.deleted) == ["raw-jf-1", "raw-jf-2"]
    assert [json.loads(x)["entry_id"] for x in seen["lines"]] == ["raw-jf-1", "raw-jf-2"]
    assert json.loads(seen["lines"][0])["dense_vector"] == [0.1, 0.2]
    assert c.calls[-1] == "flush" and inval == [{"eng"}]


def test_apply_refuses_without_backup_or_onto_an_existing_file(tmp_path):
    t = _tool()
    c = FakeClient(_corpus())
    assert t.run(apply=True, backup=None, client=c, collection="toon_v2", out=lambda s: None) == 2
    p = tmp_path / "exists.jsonl"
    p.write_text("")
    assert t.run(apply=True, backup=str(p), client=c, collection="toon_v2", out=lambda s: None) == 2
    assert c.calls == [] and c.deleted == []
