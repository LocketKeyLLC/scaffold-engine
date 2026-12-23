"""§17.2155–§17.2162 — model routing / providers / RAG wrappers.

Each test reproduces an audit finding against the real code path and fails on
the pre-fix engine (see the PR body for the pre-fix runs).
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest
from fastapi import HTTPException

from app import config, model_router
from app.config import Settings, settings
from app.providers.base import ModelResponse

pytestmark = pytest.mark.smoke


# ── §17.2155 — one retry cascade, owned by the provider that has one ─────────

async def test_an_ollama_outage_is_retried_once_not_three_times_three(monkeypatch):
    """The role path used to wrap OllamaProvider.generate (itself
    _dispatch_with_retry: 3 attempts + a fallback) in _retry_provider_call
    (3 more): 12 POSTs and three 1800 s fallbacks per call on an outage."""
    calls: list[str] = []

    async def _down(endpoint, payload, model, timeout):
        calls.append(model)
        return ModelResponse(model=model, success=False, error="HTTP 503: upstream down", provider="ollama")

    monkeypatch.setattr(settings, "max_retries", 3)
    monkeypatch.setattr(settings, "model_general_provider", "ollama")
    with patch.object(model_router, "_call_ollama", _down), \
         patch.object(model_router, "_sleep_for_attempt", AsyncMock()), \
         patch.object(model_router, "_registered_cloud_tag", AsyncMock(return_value=False)), \
         patch.object(model_router, "_record_call", AsyncMock(side_effect=lambda r: r)):
        resp = await model_router.generate("hi", role="model_general")
        chat = await model_router.chat([{"role": "user", "content": "hi"}], role="model_general")
    assert resp.success is False and chat.success is False
    # 3 primary attempts + at most one fallback, per call — not 3 x (3 + 1).
    assert len(calls) <= 2 * (3 + 1), calls


async def test_a_provider_without_its_own_retry_is_still_retried():
    calls = []

    class _Cloud:
        name = "openai"

        async def generate(self, model, prompt, **kw):
            calls.append(1)
            return ModelResponse(model=model, success=False, error="HTTP 529: overloaded")

    p = _Cloud()
    with patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
        await model_router._retry_provider_call(lambda: p.generate("m", "x"), model="m",
                                                max_retries=3, provider=p, method="generate")
    assert len(calls) == 3


def test_retry_ownership_is_declared_per_method():
    from app.providers import get_provider
    ollama = get_provider("ollama")
    assert {"generate", "chat_completion"} <= ollama.retries_internally
    assert "tool_call" not in ollama.retries_internally        # a single POST: the router retries it
    assert get_provider("openai").retries_internally == frozenset()
    assert get_provider("anthropic").retries_internally == frozenset()


# ── §17.2156 — a quota 429 is not retried ─────────────────────────────────

@pytest.mark.parametrize("error", [
    "HTTP 429: you have reached your weekly usage limit",
    "anthropic HTTP 429: quota exceeded for this organization",
])
async def test_a_quota_429_stops_the_retry_cascade(error):
    calls = []

    async def call():
        calls.append(1)
        return ModelResponse(model="m", success=False, error=error)

    with patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
        resp = await model_router._retry_provider_call(call, model="m", max_retries=3)
    assert resp.success is False
    assert len(calls) == 1


async def test_a_plain_429_is_still_retried():
    calls = []

    async def call():
        calls.append(1)
        return ModelResponse(model="m", success=False, error="HTTP 429: slow down")

    with patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
        await model_router._retry_provider_call(call, model="m", max_retries=3)
    assert len(calls) == 3


# ── §17.2157 — the global default provider is reachable ───────────────────

_ROLE_PROVIDER_FIELDS = sorted(f for f in Settings.model_fields
                               if f.startswith("model_") and f.endswith("_provider")
                               and f != "model_default_provider")


def test_every_role_provider_field_defaults_to_unset():
    assert len(_ROLE_PROVIDER_FIELDS) >= 8
    assert {f: Settings.model_fields[f].default for f in _ROLE_PROVIDER_FIELDS} == \
        {f: None for f in _ROLE_PROVIDER_FIELDS}


def test_unset_roles_follow_the_global_default_provider(monkeypatch):
    """With the real field defaults (not a patched None) PUT
    /models/default-provider must move every unset role; the embedder stays."""
    from app.providers import provider_for_role
    from app.routers.models import _role_provider
    for f in _ROLE_PROVIDER_FIELDS:
        monkeypatch.setattr(settings, f, Settings.model_fields[f].default)
    monkeypatch.setattr(settings, "model_default_provider", "anthropic")
    for role in ("model_general", "model_coder", "model_verifier", "model_triage"):
        assert provider_for_role(role).name == "anthropic", role
        assert _role_provider(role) == "anthropic"
    assert provider_for_role("model_embedder_pipeline").name == "ollama"
    # an explicit pin and a request override still win
    monkeypatch.setattr(settings, "model_coder_provider", "openai")
    assert provider_for_role("model_coder").name == "openai"
    assert provider_for_role("model_general", {"model_general_provider": "ollama"}).name == "ollama"


def test_the_ollama_tag_gate_and_cloud_checker_see_the_global_default(monkeypatch):
    from app.modules import cloud_role_tags
    for f in _ROLE_PROVIDER_FIELDS:
        monkeypatch.setattr(settings, f, Settings.model_fields[f].default)
    monkeypatch.setattr(settings, "model_default_provider", "anthropic")
    monkeypatch.setattr(settings, "model_general", "glm-5:cloud")
    assert "glm-5:cloud" not in cloud_role_tags.cloud_role_tags()
    monkeypatch.setattr(settings, "model_default_provider", "ollama")
    assert "glm-5:cloud" in cloud_role_tags.cloud_role_tags()


# ── §17.2162 — clearing a provider reverts to env, like the model ─────────

def test_clear_runtime_provider_reverts_to_the_env_value(monkeypatch):
    monkeypatch.setitem(config._ENV_PROVIDER_DEFAULTS, "model_coder", "anthropic")
    monkeypatch.setitem(config._ENV_PROVIDER_DEFAULTS, "model_general", None)
    monkeypatch.setattr(settings, "model_coder_provider", "anthropic")
    monkeypatch.setattr(settings, "model_general_provider", None)
    config.set_runtime_provider("model_coder", "openai")
    config.set_runtime_provider("model_general", "openai")
    config.clear_runtime_provider("model_coder")
    config.clear_runtime_provider("model_general")
    assert settings.model_coder_provider == "anthropic"     # env pin, not the class default
    assert settings.model_general_provider is None          # unset again → follows the global default


# ── §17.2158 — a model-only override keeps the provider pin, in both places ─

def _mock_db():
    res = MagicMock()
    res.mappings.return_value.all.return_value = []
    db = mock_session()
    db.execute = AsyncMock(return_value=res)
    db.commit = AsyncMock()
    return db


async def test_a_model_only_override_keeps_the_stored_provider(monkeypatch):
    from app.modules import model_overrides as mo
    monkeypatch.setattr(settings, "model_coder", settings.model_coder)
    monkeypatch.setattr(settings, "model_coder_provider", "anthropic")
    db = _mock_db()
    await mo.set_override("model_coder", "claude-opus-5", db, actor="test")
    upsert = next(c for c in db.execute.await_args_list
                  if len(c.args) > 1 and "INSERT INTO model_overrides" in str(c.args[0]))
    sql = str(upsert.args[0])
    params = upsert.args[1]
    assert params["provider"] is None
    assert "COALESCE(EXCLUDED.provider, model_overrides.provider)" in sql   # row keeps its pin
    assert settings.model_coder_provider == "anthropic"                    # and so does settings


async def test_ollama_tag_writers_pin_ollama(monkeypatch):
    """The A/B winner and a profile's tags are Ollama tags: they must not land
    on a role still pinned to a cloud provider."""
    from app.modules import model_role_learning as mrl
    seen = []
    monkeypatch.setattr(mrl, "set_override", AsyncMock(side_effect=lambda *a, **k: seen.append(k)))
    monkeypatch.setattr(mrl, "get_proposal", AsyncMock(return_value={
        "status": "open", "role": "model_coder", "candidate_model": "qwen3:8b"}))
    db = _mock_db()
    await mrl.accept_proposal(1, db, actor="admin")
    assert seen == [{"provider": "ollama", "actor": "admin", "scope": "proposal"}]
    import inspect
    from app.modules import profiles
    assert '{"model": tag, "provider": PROFILE_PROVIDER}' in inspect.getsource(profiles.apply_profile)
    assert profiles.PROFILE_PROVIDER == "ollama"


# ── §17.2159 — hosted calls are priced ────────────────────────────────────

async def test_a_dated_snapshot_id_is_priced_by_its_alias():
    from app.utils import cost_tracking as ct
    rows = {("openai", "gpt-4o"): (2.5, 10.0), ("anthropic", "claude-sonnet-4-5"): (3.0, 15.0)}

    async def _exact(db, provider, model):
        return rows.get((provider, model))

    with patch.object(ct, "_lookup_rate_exact", _exact):
        assert await ct._find_rate(None, "openai", "gpt-4o-2024-08-06") == (2.5, 10.0)
        assert await ct._find_rate(None, "anthropic", "claude-sonnet-4-5-20250929") == (3.0, 15.0)
        assert await ct._find_rate(None, "openai", "gpt-4o") == (2.5, 10.0)
        # an undated miss stays a miss (gpt-4o-mini is not gpt-4o) — §17.2240: unknown, not $0
        assert await ct._find_rate(None, "openai", "gpt-4o-mini") is None


async def test_an_unpriced_hosted_call_warns_once_per_model(caplog):
    from app.utils import cost_tracking as ct
    ct._ZERO_COST_WARNED.clear()
    with patch.object(ct, "_find_rate", AsyncMock(return_value=None)):
        for _ in range(3):
            await ct.compute_cost_usd(None, "openai", "gpt-9", 100, 100)
        await ct.compute_cost_usd(None, "ollama", "qwen3:4b", 100, 100)
    warns = [r for r in caplog.records if "llm_cost_unpriced" in r.getMessage()]
    assert len(warns) == 1 and "gpt-9" in warns[0].getMessage()


async def test_providers_record_the_requested_model_id():
    from pydantic import SecretStr
    from app.providers.anthropic import AnthropicProvider
    from app.providers.openai import OpenAIProvider

    def _r(payload):
        r = MagicMock()
        r.status_code = 200
        r.text = ""
        r.json = MagicMock(return_value=payload)
        return r

    oa = AsyncMock()
    oa.post.return_value = _r({"model": "gpt-4o-2024-08-06", "usage": {"prompt_tokens": 3, "completion_tokens": 2},
                               "choices": [{"message": {"role": "assistant", "content": "x"}}]})
    an = AsyncMock()
    an.post.return_value = _r({"model": "claude-sonnet-4-5-20250929", "usage": {"input_tokens": 3, "output_tokens": 2},
                               "content": [{"type": "text", "text": "x"}]})
    with patch.object(settings, "openai_api_key", SecretStr("sk-test")), \
         patch.object(settings, "anthropic_api_key", SecretStr("sk-ant-test")), \
         patch.object(OpenAIProvider, "_client", staticmethod(lambda: oa)), \
         patch.object(AnthropicProvider, "_client", staticmethod(lambda: an)):
        r1 = await OpenAIProvider().chat_completion("gpt-4o", [{"role": "user", "content": "hi"}])
        r2 = await AnthropicProvider().chat_completion("claude-sonnet-4-5", [{"role": "user", "content": "hi"}])
    assert (r1.success, r1.model, r1.raw["model"]) == (True, "gpt-4o", "gpt-4o-2024-08-06")
    assert (r2.success, r2.model, r2.raw["model"]) == (True, "claude-sonnet-4-5", "claude-sonnet-4-5-20250929")


# ── §17.2161 — a Milvus outage is not "no results" ────────────────────────

def _q(status="ok", results=(), partitions_failed=(), error=None):
    out = {"status": status, "results": list(results),
           "metadata": {"warnings": [], "partitions_failed": list(partitions_failed)}}
    if error:
        out["error"] = error
    return out


async def test_query_rag_multi_carries_a_total_failure_as_an_error():
    from app.modules import rag_pipeline as rp
    responses = [_q("error", error="Collection 'toon_v2' not available"),
                 _q("error", error="Collection 'toon_v2' not available"),
                 RuntimeError("milvus: connection refused")]

    async def _fake(q, **kw):
        r = responses.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r

    with patch.object(rp, "query_rag", _fake):
        resp = await rp.query_rag_multi(["a", "b", "c"], rerank_query="step")
    assert resp["status"] == "error"
    assert resp["metadata"]["degraded"] is True and resp["metadata"]["failed_queries"] == 3
    assert "not available" in resp["error"]
    text = rp.empty_kb_text(resp)
    assert text.startswith("Knowledge base unavailable") and "No knowledge base results" not in text


async def test_query_rag_multi_marks_a_partial_failure_degraded_and_a_true_empty_not():
    from app.modules import rag_pipeline as rp
    with patch.object(rp, "query_rag", AsyncMock(side_effect=[_q(partitions_failed=["eng"]), _q()])):
        degraded = await rp.query_rag_multi(["a", "b"], rerank_query="step")
    with patch.object(rp, "query_rag", AsyncMock(side_effect=[_q(), _q()])):
        empty = await rp.query_rag_multi(["a", "b"], rerank_query="step")
    assert degraded["status"] == "ok" and degraded["metadata"]["degraded"] is True
    assert degraded["metadata"]["partitions_failed"] == ["eng"]
    assert "partition_search_failed" not in empty["metadata"]["warnings"]
    assert empty["metadata"]["degraded"] is False
    assert rp.empty_kb_text(degraded).startswith("Knowledge base unavailable")
    assert rp.empty_kb_text(empty) == "No knowledge base results found."


async def test_the_guide_never_reads_an_outage_as_an_empty_knowledge_base():
    from app.modules import assist_research_lib as lib
    from app.modules import rag_pipeline as rp
    with patch.object(rp, "query_rag", AsyncMock(side_effect=[_q("error", error="embed failed")] * 2)):
        block = await lib._kb_union_block(["a", "b"], rerank_query="s", node_key="T1", domain=None)
    assert block.startswith("Knowledge base unavailable")
    assert lib._is_useful_grounding(block) is False     # never becomes a cited "source"


async def test_execution_nodes_say_the_knowledge_base_is_unavailable():
    from app.modules import execution_agent as ea
    with patch.object(ea, "query_rag", AsyncMock(return_value={
            "status": "error", "error": "Collection 'toon_v2' not available", "results": [],
            "metadata": {"warnings": ["collection_unavailable"]}})):
        out = await ea._milvus_search("q", node_key="N1")
    assert out.startswith("Knowledge base unavailable")


# ── §17.2160 — URL mode pins every entry's source to the fetched page ─────

async def test_url_mode_ignores_a_model_chosen_source():
    import json
    from app.modules import research_agent as ra
    from app.providers.base import ToolCall
    entries = [
        {"title": "A", "content": "fact one long enough to keep", "tags": "",
         "source": "https://docs.python.org/3/library/os.html", "source_type": "official_docs",
         "confidence_score": 0.2},
        {"title": "B", "content": "fact two long enough to keep", "tags": "", "source": "",
         "source_type": "community"},
    ]
    resp = MagicMock(success=True, text=json.dumps(entries), error=None,
                     tool_calls=[ToolCall(id="t0", name="record_entries", arguments={"entries": entries})])
    seen: list[dict] = []

    async def _ingest(es, **_):
        seen.extend(es)
        return {"new": len(es), "versioned": 0, "rejected": 0, "skipped_hash": 0}

    page = "https://blog.example.net/post"
    with patch.object(ra, "_unload_ollama_model", AsyncMock()), \
         patch.object(ra, "_guard_and_create_session", AsyncMock(return_value=("42", None))), \
         patch.object(ra, "_robots_allowed", AsyncMock(return_value=True)), \
         patch.object(ra, "_fetch_url_bounded", AsyncMock(return_value="<html>x</html>")), \
         patch.object(ra, "_extract_page", AsyncMock(return_value=("Clean article body " * 30, ""))), \
         patch.object(ra.model_router, "generate", AsyncMock(return_value=resp)), \
         patch.object(ra.model_router, "tool_call", AsyncMock(return_value=resp)), \
         patch.object(ra, "ingest_entries", _ingest), \
         patch.object(ra, "_generate_summary", AsyncMock(return_value="s")), \
         patch.object(ra, "_update_session_iteration", AsyncMock()), \
         patch.object(ra, "_finalize_session", AsyncMock()):
        async for _ in ra.run_research(page, depth="medium"):
            pass
    assert len(seen) >= 2
    assert {e["source"] for e in seen} == {page}
    assert all(e["confidence_score"] < 0.9 for e in seen)      # no docs.python.org boost


# ── §17.2163 — smaller items ──────────────────────────────────────────────

@pytest.mark.parametrize("answer,expected", [
    ("A is X. [2] B is Y. [3]", [("A is X", 2), ("B is Y", 3)]),
    ("A is X.[2] B is Y.[3]", [("A is X", 2), ("B is Y", 3)]),
    ("A is X [1]. B is Y [2, 3].", [("A is X", 1), ("B is Y", 2), ("B is Y", 3)]),
])
def test_a_marker_after_the_full_stop_cites_the_sentence_before_it(answer, expected):
    from app.modules.citation_faithfulness import parse_citations
    got = [(c["claim"], c["source_id"]) for c in parse_citations(answer, 3)]
    assert got == expected


async def test_cove_strips_reasoning_from_every_step():
    from app.modules import cove
    seq = [SimpleNamespace(success=True, text="<think>all reasoning</think>"),
           SimpleNamespace(success=True, text="Let me think...\n</think>\nThe revised answer.")]
    with patch.object(cove.model_router, "generate", AsyncMock(side_effect=seq)):
        out = await cove._generate_nonempty("p", role=None, overrides=None, system="s",
                                            temperature=0.0, max_tokens=10)
    assert out == "The revised answer."


def test_mcp_research_tool_advertises_real_depths():
    import inspect
    import typing
    from app import mcp_server
    sig = inspect.signature(mcp_server.research.fn if hasattr(mcp_server.research, "fn")
                            else mcp_server.research)
    fn = mcp_server.research.fn if hasattr(mcp_server.research, "fn") else mcp_server.research
    assert sig.parameters["depth"].default == "medium"
    hint = typing.get_type_hints(fn)["depth"]
    assert set(typing.get_args(hint)) == {"shallow", "medium", "deep"}


async def test_a_disabled_connection_never_dispatches(monkeypatch):
    from app.providers import provider_for_role, set_provider_enabled
    monkeypatch.setattr(settings, "model_coder_provider", "anthropic")
    hits = []
    from app.providers.anthropic import AnthropicProvider
    monkeypatch.setattr(AnthropicProvider, "chat_completion", AsyncMock(side_effect=lambda *a, **k: hits.append(1)))
    set_provider_enabled("anthropic", False)
    try:
        assert provider_for_role("model_coder").name == "anthropic"
        with patch.object(model_router, "_record_call", AsyncMock(side_effect=lambda r: r)), \
             patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
            r = await model_router.chat([{"role": "user", "content": "x"}], role="model_coder")
        assert r.success is False and "disabled" in (r.error or "") and hits == []
    finally:
        set_provider_enabled("anthropic", True)
    assert provider_for_role("model_coder") is not None
    assert type(provider_for_role("model_coder")).__name__ == "AnthropicProvider"


async def test_set_connection_and_load_carry_the_enabled_switch():
    from app.modules import provider_connections as pc
    from app.providers import is_provider_disabled
    db = _mock_db()
    try:
        await pc.set_connection("openai", enabled=False, db=db)
        assert is_provider_disabled("openai")
        await pc.set_connection("openai", enabled=True, db=db)
        assert not is_provider_disabled("openai")
        res = MagicMock()
        res.mappings.return_value.all.return_value = [
            {"provider": "huggingface", "api_key_enc": None, "base_url": None, "enabled": False}]
        db.execute = AsyncMock(return_value=res)
        await pc.load_connections_into_settings(db)
        assert is_provider_disabled("huggingface")
    finally:
        from app.providers import set_provider_enabled
        set_provider_enabled("openai", True)
        set_provider_enabled("huggingface", True)


async def test_ollama_tool_call_on_a_non_json_body_is_a_failed_response():
    from app.providers.ollama import OllamaProvider
    bad = MagicMock(status_code=200, text="<html>bad gateway</html>")
    bad.json = MagicMock(side_effect=ValueError("Expecting value"))
    with patch.object(model_router, "post_to_pool", AsyncMock(return_value=bad)):
        r = await OllamaProvider().tool_call("qwen3:4b", [{"role": "user", "content": "x"}], [])
    assert r.success is False and "non-JSON" in r.error


def test_a_running_research_run_keeps_its_owner_record(monkeypatch):
    from app.authz import Principal
    from app.modules import research_runs, run_broker
    research_runs.reset()
    running: set[str] = set()
    monkeypatch.setattr(run_broker, "start", lambda key, factory: running.add(key))
    monkeypatch.setattr(run_broker, "is_running", lambda key: key in running)
    monkeypatch.setattr(research_runs, "_META_MAX", 3)
    try:
        ids = [research_runs.start(lambda: None, owner="alice") for _ in range(3)]
        running.discard(research_runs.key(ids[1]))           # one finished
        new = research_runs.start(lambda: None, owner="bob")
        assert ids[0] in research_runs._META and ids[2] in research_runs._META   # running: kept
        assert ids[1] not in research_runs._META                                  # finished: evicted
        assert new in research_runs._META
        bob = Principal(identity="bob", role="user")
        assert research_runs.visible(ids[0], bob) is False
        # a run this process runs but holds no record of fails closed
        research_runs._META.pop(ids[2])
        assert research_runs.visible(ids[2], bob) is False
        assert research_runs.visible(ids[2], Principal(identity="root", role="admin")) is True
    finally:
        research_runs.reset()


async def test_the_reranker_sidecar_never_loads_on_the_event_loop(monkeypatch):
    from app import reranker_service as rs
    from app import rerankers
    monkeypatch.setattr(rerankers, "_cross_encoder", None)
    loader = MagicMock(side_effect=AssertionError("health must not load the model"))
    monkeypatch.setattr(rs, "_get_cross_encoder", loader)
    assert (await rs.health()) == {"status": "loading"}
    seen = {}

    async def _to_thread(fn, *a):
        seen["fn"] = fn
        return None

    monkeypatch.setattr(rs.asyncio, "to_thread", _to_thread)
    with pytest.raises(HTTPException) as ei:
        await rs.rerank(rs.RerankRequest(query="q", texts=["a"]))
    assert ei.value.status_code == 503    # the model is still loading: "not loaded", not a 500
    assert seen["fn"] is loader
