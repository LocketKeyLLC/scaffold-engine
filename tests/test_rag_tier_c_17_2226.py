"""§17.2226–§17.2232 — RAG Tier C.

- §17.2226 BM25 sees titles: the current layout feeds the BM25 Function
  ``search_text`` = title + body; every writer goes through
  ``milvus_utils.with_derived_fields``; ``scripts/migrate_toon_v2_search_text.py``
  builds the new collection beside the live one (dry run by default).
- §17.2228 golden scoring: a no-threshold ranking lane and the lane of rows a
  prompt actually receives, each with nDCG.
- §17.2229 markdown micro-chunks fold into their neighbours.
- §17.2231 one model_id label per embedder; old labels relabelled by a script.
- §17.2232 stale embedding-cache keys listed / unlinked by a script.

No live store: fakes and MagicMocks only (the migration, relabel and ingest
writes were also drilled on a throwaway Milvus holding a copy of the corpus).
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.config import settings
from app.utils import milvus_utils as mu

pytestmark = pytest.mark.smoke

ROOT = Path(__file__).resolve().parent.parent


def _script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _client(field_names):
    c = MagicMock()
    c.describe_collection.return_value = {"fields": [{"name": n} for n in field_names]}
    return c


NEW_FIELDS = ["entry_id", "title", "canonical_text", "dense_vector", "search_text", "sparse_bm25"]
OLD_FIELDS = ["entry_id", "title", "canonical_text", "dense_vector", "sparse_bm25"]


@pytest.fixture(autouse=True)
def _fresh_memo():
    getattr(mu, "_search_text_present", {}).clear()
    yield
    getattr(mu, "_search_text_present", {}).clear()


# ── §17.2226 schema ─────────────────────────────────────────────────────────

def _field(schema, name):
    return next(f for f in schema.fields if f.name == name)


def test_bm25_schema_feeds_the_function_title_plus_body():
    s = mu.build_toon_v2_schema(bm25=True)
    names = [f.name for f in s.fields]
    assert mu.SEARCH_TEXT_FIELD in names and mu.BM25_SPARSE_FIELD in names
    assert len(names) == 18
    (fn,) = s.functions
    assert list(fn.input_field_names) == [mu.SEARCH_TEXT_FIELD]
    params = _field(s, mu.SEARCH_TEXT_FIELD).params
    assert params.get("enable_analyzer") is True
    assert json.loads(params.get("analyzer_params")) == mu.BM25_ANALYZER_PARAMS
    # canonical_text is no longer the analysed input
    assert not _field(s, "canonical_text").params.get("enable_analyzer")


def test_pre_search_text_layout_is_still_buildable():
    s = mu.build_toon_v2_schema(bm25=True, search_text=False)
    assert mu.SEARCH_TEXT_FIELD not in {f.name for f in s.fields}
    (fn,) = s.functions
    assert list(fn.input_field_names) == ["canonical_text"]
    assert len(s.fields) == 17


def test_bm25_off_schema_unchanged():
    s = mu.build_toon_v2_schema(bm25=False)
    assert len(s.fields) == 16 and not (getattr(s, "functions", None) or [])


def test_search_text_is_title_then_body_and_byte_capped():
    assert mu.build_search_text("Blutopia tracker", "private HD") == "Blutopia tracker\nprivate HD"
    assert mu.build_search_text("", "body") == "body"
    assert mu.build_search_text(None, None) == ""
    long = mu.build_search_text("Title", "é" * 40000)  # 80,000 bytes
    assert len(long.encode()) <= 65535 and long.startswith("Title\n")


# ── §17.2226 the one write choke point ──────────────────────────────────────

ROWS = [
    {"entry_id": "a", "title": "Quux title", "canonical_text": "body a", "sparse_bm25": {1: 0.5}},
    {"entry_id": "b", "title": "Other", "canonical_text": "body b", "search_text": "stale"},
    {"entry_id": "c", "title": "", "canonical_text": "body c"},
]


def test_with_derived_fields_adds_search_text_on_the_new_layout():
    out = mu.with_derived_fields(_client(NEW_FIELDS), ROWS)
    assert [r["search_text"] for r in out] == ["Quux title\nbody a", "Other\nbody b", "body c"]
    assert all(mu.BM25_SPARSE_FIELD not in r for r in out)  # never supplied
    assert "search_text" not in ROWS[0] and ROWS[1]["search_text"] == "stale"  # inputs untouched


def test_with_derived_fields_strips_derived_columns_on_the_old_layout():
    out = mu.with_derived_fields(_client(OLD_FIELDS), ROWS)
    assert all(mu.SEARCH_TEXT_FIELD not in r and mu.BM25_SPARSE_FIELD not in r for r in out)
    assert [r["entry_id"] for r in out] == ["a", "b", "c"]


def test_layout_check_is_memoized_per_client_but_an_error_is_not():
    c = _client(NEW_FIELDS)
    mu.with_derived_fields(c, ROWS)
    mu.with_derived_fields(c, ROWS)
    assert c.describe_collection.call_count == 1
    broken = MagicMock()
    broken.describe_collection.side_effect = [RuntimeError("blip"), {"fields": [{"name": "search_text"}]}]
    with pytest.raises(RuntimeError):
        mu.with_derived_fields(broken, ROWS)
    assert mu.with_derived_fields(broken, ROWS)[0]["search_text"] == "Quux title\nbody a"


async def _ingest(collection, n=3):
    session = mock_session()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    entries = [{"title": f"Widget fact {i}", "content": f"distinct body number {i} " * 3,
                "domain_tags": ["t"], "source_type": "tech_docs"} for i in range(n)]

    async def fake_batch(texts):
        return [[0.1] * 512 for _ in texts]

    with patch("app.modules.rag_pipeline._get_client", return_value=collection), \
         patch("app.modules.rag_pipeline._embed_contents_batch",
               new_callable=AsyncMock, side_effect=fake_batch), \
         patch("app.modules.rag_pipeline.async_session", return_value=session):
        from app.modules.rag_pipeline import ingest_entries
        stats = await ingest_entries(entries, domain="eng")
    return stats, [c.kwargs["data"][0] for c in collection.upsert.call_args_list]


@pytest.mark.asyncio
async def test_ingest_rows_carry_search_text_and_one_model_label():
    col = _client(NEW_FIELDS)
    col.query.return_value = []
    col.search.return_value = [[]]
    stats, rows = await _ingest(col)
    assert stats["new"] == 3 and len(rows) == 3
    assert [r["search_text"].split("\n")[0] for r in rows] == [f"Widget fact {i}" for i in range(3)]
    assert {r["model_id"] for r in rows} == {mu.embedder_model_id()} == {settings.model_embedder_pipeline}


@pytest.mark.asyncio
async def test_ingest_on_the_old_layout_writes_no_search_text():
    col = _client(OLD_FIELDS)
    col.query.return_value = []
    col.search.return_value = [[]]
    stats, rows = await _ingest(col)
    assert stats["new"] == 3
    assert all("search_text" not in r for r in rows)


def test_every_toon_writer_goes_through_with_derived_fields():
    """A writer that upserts raw rows would fail on the new layout (search_text
    is required) or write a stale one -- every upsert/insert into toon_v2 in the
    engine and its data scripts passes through the choke point."""
    files = ["app/modules/rag_pipeline.py", "scripts/reindex.py", "scripts/milvus_import.py",
             "scripts/flatten_branched_chains.py", "scripts/migrate_toon_v2_bm25.py",
             "scripts/migrate_toon_v2_search_text.py", "scripts/normalize_model_id.py"]
    import re
    for f in files:
        src = (ROOT / f).read_text()
        writes = re.findall(r"\.(?:upsert|insert)\((?:[^()]|\([^()]*\))*\)", src, re.S)
        writes = [w for w in writes if "collection_name" in w or "data=" in w]
        assert writes, f
        for w in writes:
            assert "with_derived_fields" in w or re.search(r"data=chunk\b", w), (f, w)


# ── §17.2226 migration script ───────────────────────────────────────────────

def test_migration_dry_run_reads_only():
    mig = _script("migrate_toon_v2_search_text")
    c = _client(OLD_FIELDS)
    c.has_collection.return_value = True
    batches = {d: [[]] for d in mig.domains()}
    batches["eng"] = [[{"entry_id": "a", "title": "Blutopia tracker", "canonical_text": "private HD",
                        "domain": "eng", "dense_vector": [0.1], "domain_tags": []},
                       {"entry_id": "b", "title": "plain", "canonical_text": "plain words",
                        "domain": "eng", "dense_vector": [0.1], "domain_tags": []}], []]

    def _it(collection_name, filter, **_kw):
        d = filter.split('"')[1]
        seq = iter(batches[d])
        return SimpleNamespace(next=lambda: next(seq, []), close=lambda: None)
    c.query_iterator.side_effect = _it
    assert mig.main([], client=c) == 0
    for write in ("create_collection", "insert", "upsert", "delete", "drop_collection",
                  "rename_collection"):
        assert not getattr(c, write).called, write
    assert mig.title_blind_rows(batches["eng"][0]) == 1


def test_migration_is_a_no_op_on_a_migrated_source():
    mig = _script("migrate_toon_v2_search_text")
    done = _client(NEW_FIELDS)
    done.has_collection.return_value = True
    assert mig.main([], client=done) == 0
    assert not done.create_collection.called


# ── §17.2231 model_id ───────────────────────────────────────────────────────

def test_reindex_stamps_the_vector_producing_model():
    reindex = _script("reindex")
    row = reindex._build_upsert_row({"entry_id": "e"}, [0.1], None, now=1)
    assert row["model_id"] == settings.model_embedder_pipeline != settings.model_embedder_id


def test_relabel_plan_touches_only_aliases_of_the_current_embedder():
    norm = _script("normalize_model_id")
    rows = [{"entry_id": "1", "model_id": "nomic-embed-text-mrl512"},
            {"entry_id": "2", "model_id": "nomic-embed-text"},
            {"entry_id": "3", "model_id": "qwen3-embedding-8b-mrl512"},
            {"entry_id": "4", "model_id": "nomic-embed-text-mrl512"}]
    assert [r["entry_id"] for r in norm.relabel_plan(rows, "nomic-embed-text")] == ["1", "4"]
    # a different configured embedder relabels nothing (an alias is not its vector)
    assert norm.relabel_plan(rows, "other-embedder") == []


# ── §17.2232 stale embedding-cache keys ─────────────────────────────────────

class _FakeRedis:
    def __init__(self, keys):
        self.keys = dict(keys)

    def scan_iter(self, match, count):
        return [k.encode() for k in list(self.keys) if k.startswith(match.rstrip("*"))]

    def ttl(self, k):
        return self.keys[k]

    def unlink(self, *ks):
        n = 0
        for k in ks:
            n += self.keys.pop(k, None) is not None
        return n


def _cache_keys():
    from app.utils.embedding_cache import current_key_prefix
    cur = current_key_prefix()
    return cur, {
        f"{cur}aaa": 100, f"{cur}bbb": 100,
        "embed:qwen3-embedding-8b-mrl512:111": -1, "embed:qwen3-embedding-8b-mrl512:222": -1,
        "embedv3:nomic-embed-text:d512:333": 50,
        f"embedv4:{settings.model_embedder_pipeline}:d768:444": 50,
        "embedding_jobs:x": -1,  # not the cache's family
        "ragv1:something": -1,
    }


def test_stale_key_rule():
    from app.utils.embedding_cache import is_stale_embedding_key
    cur, keys = _cache_keys()
    stale = sorted(k for k in keys if is_stale_embedding_key(k, cur))
    assert stale == sorted(["embed:qwen3-embedding-8b-mrl512:111", "embed:qwen3-embedding-8b-mrl512:222",
                            "embedv3:nomic-embed-text:d512:333",
                            f"embedv4:{settings.model_embedder_pipeline}:d768:444"])


def test_cache_cleanup_dry_run_deletes_nothing_and_apply_only_stale():
    clean = _script("clean_embedding_cache")
    cur, keys = _cache_keys()
    r = _FakeRedis(keys)
    assert clean.main([], client=r) == 0
    assert len(r.keys) == len(keys)
    assert clean.main(["--apply"], client=r) == 0
    assert sorted(r.keys) == sorted([f"{cur}aaa", f"{cur}bbb", "embedding_jobs:x", "ragv1:something"])


def test_cache_key_and_warmup_use_the_one_prefix():
    from app.utils.embedding_cache import EmbeddingCache, current_key_prefix
    c = EmbeddingCache(model_id="m", dim=512)
    assert c._cache_key("hello").startswith(current_key_prefix("m", 512))
    src = (ROOT / "app/utils/embedding_cache.py").read_text()
    assert 'f"{_KEY_PREFIX}:{self.model_id}' not in src


# ── §17.2229 chunk floor ────────────────────────────────────────────────────

def test_small_chunks_fold_into_neighbours_in_order():
    from app.utils.markdown_chunker import merge_small_chunks
    chunks = [("Run the tests:", "prose"), ("make test-go", "code"),
              ("A" * 400, "prose"), ("tail note", "prose"),
              ("B" * 900, "prose"), ("x = 1", "code")]
    out = merge_small_chunks(chunks, min_chars=200, max_chars=1000)
    assert out[0] == ("Run the tests:\n\n```\nmake test-go\n```\n\n" + "A" * 400 + "\n\ntail note", "prose")
    # B (900) + the code line still fits under 1000 -> folded, fence kept
    assert out[1][0].startswith("B" * 900) and out[1][0].endswith("```\nx = 1\n```")
    assert len(out) == 2
    joined = "".join(t for t, _ in out)
    for t, _ in chunks:  # nothing dropped
        assert t in joined


def test_fold_respects_the_cap_and_majority_kind():
    from app.utils.markdown_chunker import merge_small_chunks
    big = [("C" * 950, "prose"), ("tiny", "code"), ("D" * 950, "prose")]
    out = merge_small_chunks(big, min_chars=200, max_chars=1000)
    assert all(len(t) <= 1000 for t, _ in out) and len(out) == 2
    code = merge_small_chunks([("x" * 50, "code"), ("why", "prose")], min_chars=200, max_chars=1000)
    assert code == [("```\n" + "x" * 50 + "\n```\n\nwhy", "code")]
    assert merge_small_chunks(big, min_chars=0, max_chars=1000) == big


def test_markdown_ingest_modes_use_the_floor():
    for f in ("app/modules/research_modes/github.py", "app/modules/research_modes/hf.py"):
        src = (ROOT / f).read_text()
        assert "chunk_markdown(" in src and "split_markdown_by_kind(" not in src, f


# ── §17.2228 golden scoring lanes ───────────────────────────────────────────

def _row(title, rerank, reranked=True):
    return {"entry_id": title, "title": title, "content": "c", "reranked": reranked,
            "scores": {"rerank": rerank, "final": rerank}}


@pytest.mark.asyncio
async def test_score_query_reports_ranking_and_prompt_lanes():
    import scripts.score_retrieval as sr
    default = {"results": [_row("noise one", 0.02), _row("Kahn algorithm", 0.04), _row("noise", 0.9)],
               "metadata": {"reranked": True, "confidence_threshold": 0.8}}
    ranked = {"results": [_row("x", 0.5), _row("Kahn algorithm", 0.4), _row("y", 0.3)],
              "metadata": {"reranked": True, "confidence_threshold": 0.0}}
    calls = []

    async def fake(**kw):
        calls.append(kw.get("confidence_threshold"))
        return ranked if kw.get("confidence_threshold") == 0.0 else default
    with patch.object(sr, "query_rag", side_effect=fake), \
         patch.object(settings, "rag_relevance_floor", 0.05):
        r = await sr.score_query({"query": "q", "expected_titles_contain": ["Kahn"]})
    assert sorted(calls, key=str) == [0.0, None]
    assert r.title_hit_at_5 is True                       # legacy lane: the raw response
    assert r.ranking["mrr"] == pytest.approx(0.5)
    assert r.ranking["ndcg_at_10"] == pytest.approx(1 / __import__("math").log2(3))
    # the prompt lane drops both rows under the 0.05 floor: the target never reaches a prompt
    assert r.prompt["n_rows"] == 1 and r.prompt["hit_at_5"] == 0.0


def test_lane_summary_means():
    import scripts.score_retrieval as sr
    rs = [SimpleNamespace(ranking={"mrr": 1.0, "n_rows": 2}), SimpleNamespace(ranking={"mrr": 0.0, "n_rows": 4})]
    assert sr._lane_summary(rs, "ranking") == {"mrr": 0.5, "n_rows": 3.0}


def test_renderer_and_scorer_share_the_keep_rule():
    from app.modules.rag_pipeline import kb_rows_for_prompt, render_kb_results
    resp = {"results": [_row("a", 0.9), _row("b", 0.01), _row("c", 0.3), _row("d", 0.6, reranked=False)],
            "metadata": {"reranked": True, "confidence_threshold": 0.8}}
    kept, stats = kb_rows_for_prompt(resp, floor=0.05)
    text, rstats = render_kb_results(resp, floor=0.05)
    assert [d["title"] for d, _ in kept] == ["a", "c"]
    assert stats == rstats
    assert "] (close match" in text and "weak match" in text and " b\n" not in text
