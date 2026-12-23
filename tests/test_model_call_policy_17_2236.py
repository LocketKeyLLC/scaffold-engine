"""§17.2236–2241 — model calls: a per-call-site, persisted think/budget policy; the native starved draw; the call
log and trace say why a reply stopped; unknown cost is NULL; step verdicts are kept.

Live (laptop llm_traces 2026-11-22..12-06, read-only): 71 starved draws (1,819 s). The citation checker
(glm-5.3-flash, verifier role) starved on 5 of 7 calls, TWO draws each (native, then the coax at the same budget)
before the draw loop's think-off rescue; per model, the policy also turned thinking off at the verifier's other
call sites, and lived in process memory with a 60-minute window. inkling-2-small at research extraction was cut at
4,096 on 393 of 1,061 first draws (5,640 s), each redrawn at 8,192. 40k+ cloud calls recorded cost_usd 0.
"""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app import model_router as mr
from app.providers.base import ModelResponse, Tool, ToolCall
from app.utils import cost_tracking as ct
from app.utils import think_policy as tp
from app.utils import trace_capture, turn_timing

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _policy(monkeypatch):
    tp.reset()
    for k, v in (("think_off_adaptive_enabled", True), ("think_off_after_starved_draws", 2),
                 ("think_off_window_minutes", 1440), ("cut_budget_adaptive_enabled", True),
                 ("cut_budget_after_cut_draws", 2), ("cut_reply_redraw_max_tokens", 16384)):
        monkeypatch.setattr(tp.settings, k, v, raising=False)
    yield
    tp.reset()


def _starved(model="glm-5.3-flash:cloud"):
    return ModelResponse(text="", model=model, success=True, provider="ollama",
                         raw={"done_reason": "length", "message": {"content": ""}}, tokens_completion=8192)


def _answered(model="glm-5.3-flash:cloud", args=None):
    return ModelResponse(text="", model=model, success=True, provider="ollama",
                         raw={"done_reason": "stop", "message": {}},
                         tool_calls=[ToolCall(id="c1", name="t", arguments=args or {"k": 1})])


# ── §17.2236 — per call site, not per model ─────────────────────────────────

def test_one_call_sites_starvation_leaves_the_models_other_sites_thinking():
    m = "glm-5.3-flash:cloud"
    with ct.call_kind("research:citation_check"):
        tp.note_starved_draw(m)
        tp.note_starved_draw(m)
        assert tp.think_default(m) is False
    for other in ("research:decompose", "verify:code_review"):
        with ct.call_kind(other):
            assert tp.think_default(m) is None, f"{other} never starved — it keeps its chain-of-thought"
    with ct.call_kind("research:citation_check"):
        assert tp.think_default("deepseek-v4-pro:cloud") is None, "another model at the same site is not flipped"
    assert "glm-5.3-flash:cloud @ research:citation_check" in tp.state()["models"]


async def test_a_restart_reads_the_window_back_from_the_call_log(monkeypatch):
    """The policy is persisted: llm_call_logs rows (starved / cut) are read back once per process."""
    import time
    now = time.time()
    rows = [("research:citation_check", "glm-5.3-flash:cloud", now - 3600, True),
            ("research:citation_check", "glm-5.3-flash:cloud", now - 60, True),
            ("research:decompose", "glm-5.3-flash:cloud", now - 60, True),            # one draw: variance
            ("auto:research_agent._extract", "inkling-2-small:cloud", now - 120, False),
            ("auto:research_agent._extract", "inkling-2-small:cloud", now - 30, False)]
    seen_sql: list[str] = []

    class _Db:
        async def execute(self, sql, params=None):
            seen_sql.append(str(sql))
            r = MagicMock()
            r.all.return_value = rows
            return r

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr("app.database.async_session", lambda: _Db())
    tp.reset(hydrated=False)
    await tp.hydrate()
    await tp.hydrate()
    assert len(seen_sql) == 1, "read back once per process"
    assert "llm_call_logs" in seen_sql[0] and "starved" in seen_sql[0]
    with ct.call_kind("research:citation_check"):
        assert tp.think_default("glm-5.3-flash:cloud") is False
    with ct.call_kind("research:decompose"):
        assert tp.think_default("glm-5.3-flash:cloud") is None
    with ct.call_kind("auto:research_agent._extract"):
        assert tp.budget_for("inkling-2-small:cloud", 4096) == 8192
        assert tp.budget_for("deepseek-v4-pro:cloud", 4096) == 4096


async def test_hydrate_is_fail_soft_without_the_table(monkeypatch):
    def _boom():
        raise RuntimeError('column "starved" does not exist')
    monkeypatch.setattr("app.database.async_session", _boom)
    tp.reset(hydrated=False)
    await tp.hydrate()
    assert tp.think_default("m") is None


# ── §17.2236 — a starved native draw is not followed by a starved coax draw ─

async def test_a_starved_native_draw_coaxes_with_thinking_off(monkeypatch):
    sent: list = []
    provider = MagicMock(name="ollama")
    provider.name = "ollama"
    provider.supports_native_tools = True

    async def native(model, messages, tools, **kw):
        sent.append(("native", kw.get("think")))
        return _starved()

    async def coax(model, messages, **kw):
        sent.append(("coax", kw.get("think")))
        return ModelResponse(text='{"k": 1}', model=model, success=True, provider="ollama",
                             raw={"done_reason": "stop", "message": {"content": '{"k": 1}'}})

    provider.tool_call = native
    provider.chat_completion = coax
    monkeypatch.setattr(mr, "_resolve_role", lambda role, overrides: ("glm-5.3-flash:cloud", provider))
    monkeypatch.setattr(mr, "_record_call", AsyncMock(side_effect=lambda r: r))

    async def _rpc(fn, **_kw):
        return await fn()
    monkeypatch.setattr(mr, "_retry_provider_call", _rpc)
    tool = Tool(name="t", description="d", input_schema={"type": "object", "properties": {"k": {"type": "integer"}},
                                                          "required": ["k"]})
    with ct.call_kind("research:citation_check"):
        resp = await mr.tool_call([{"role": "user", "content": "x"}], [tool], role="model_verifier", max_tokens=8192)
    assert resp.tool_calls and resp.tool_calls[0].arguments == {"k": 1}
    assert sent == [("native", None), ("coax", False)], sent
    assert tp.state()["models"]["glm-5.3-flash:cloud @ research:citation_check"]["starved_draws"] == 1


async def test_an_explicit_think_is_kept_for_the_coax_draw(monkeypatch):
    sent: list = []
    provider = MagicMock()
    provider.name = "ollama"

    async def native(model, messages, tools, **kw):
        return _starved()

    async def coax(model, messages, **kw):
        sent.append(kw.get("think"))
        return ModelResponse(text='{"k": 1}', model=model, success=True, provider="ollama", raw={})

    provider.tool_call, provider.chat_completion = native, coax
    monkeypatch.setattr(mr, "_record_call", AsyncMock(side_effect=lambda r: r))

    async def _rpc(fn, **_kw):
        return await fn()
    monkeypatch.setattr(mr, "_retry_provider_call", _rpc)
    tool = Tool(name="t", description="d", input_schema={"type": "object", "properties": {"k": {"type": "integer"}}})
    await mr._native_first_then_coax(provider, "m", [{"role": "user", "content": "x"}], [tool], temperature=0,
                                     max_tokens=100, tool_choice="auto", role=None, fallback=None, think=True)
    assert sent == [True]


# ── §17.2237 — a call site whose replies keep being cut starts at the redraw budget ─

async def test_a_site_cut_twice_draws_its_first_draw_at_the_redraw_budget(monkeypatch):
    budgets: list[int] = []

    def _cut(budget):
        return ModelResponse(text='{"entries": [{"a": 1}, {"b"', model="inkling-2-small:cloud", success=True,
                             provider="ollama", raw={"done_reason": "length", "message": {}}, tokens_completion=budget,
                             tool_calls=[ToolCall(id="coaxed_0", name="record_entries",
                                                  arguments={"entries": [{"a": 1}, {"b": ""}]})])

    async def draws(messages, tools, *, max_tokens, **kw):
        budgets.append(max_tokens)
        return _cut(max_tokens) if max_tokens <= 4096 else _answered("inkling-2-small:cloud")

    monkeypatch.setattr(mr, "_tool_call_draws", draws)
    monkeypatch.setattr(mr, "_model_for_policy", lambda model, role, overrides: "inkling-2-small:cloud")
    tools = [MagicMock()]
    with ct.call_kind("research:extract"):
        for _ in range(2):
            await mr.tool_call([{"role": "user", "content": "x"}], tools, role="model_research_extract",
                               max_tokens=4096)
        assert budgets == [4096, 8192, 4096, 8192], "two cut first draws, each redrawn"
        budgets.clear()
        await mr.tool_call([{"role": "user", "content": "x"}], tools, role="model_research_extract", max_tokens=4096)
        assert budgets == [8192], "third call: the first draw IS the redraw budget — no cut draw paid first"
    with ct.call_kind("research:decompose"):
        budgets.clear()
        await mr.tool_call([{"role": "user", "content": "x"}], tools, role="model_research_extract", max_tokens=4096)
        assert budgets[0] == 4096, "another call site keeps the caller's budget"


async def test_whole_replies_learn_the_budget_too(monkeypatch):
    budgets: list[int] = []

    async def draw(budget):
        budgets.append(budget)
        cut = budget <= 1024
        return ModelResponse(text="x" * 10, model="m", success=True, provider="ollama",
                             raw={"done_reason": "length" if cut else "stop"}, tokens_completion=budget)

    with ct.call_kind("codegen:script"):
        for _ in range(3):
            await mr._whole_reply(draw, 1024, where="generate", who="m", policy_model="m")
    assert budgets == [1024, 2048, 1024, 2048, 2048]


def test_the_budget_is_never_lowered_and_respects_the_cap(monkeypatch):
    monkeypatch.setattr(tp.settings, "cut_reply_redraw_max_tokens", 12000, raising=False)
    with ct.call_kind("k"):
        tp.note_cut_draw("m"); tp.note_cut_draw("m")
        assert tp.budget_for("m", 8192) == 12000
        assert tp.budget_for("m", 16384) == 16384
    monkeypatch.setattr(tp.settings, "cut_budget_adaptive_enabled", False, raising=False)
    with ct.call_kind("k"):
        assert tp.budget_for("m", 4096) == 4096


# ── §17.2238 — the call log and the trace say why a reply stopped ───────────

class _CaptureDb:
    def __init__(self, sink, table):
        self.sink, self.table = sink, table

    async def execute(self, sql, params=None):
        if f"INSERT INTO {self.table}" in str(sql):
            self.sink.append((str(sql), dict(params or {})))
            return MagicMock()
        r = MagicMock()
        r.first.return_value = None
        return r

    async def commit(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


@pytest.mark.parametrize("resp,done,starved", [
    (_starved(), "length", True),
    (ModelResponse(text="a long whole answer", model="m", provider="ollama",
                   raw={"done_reason": "length", "message": {"content": "a long whole answer"}}), "length", False),
    (ModelResponse(text="ok", model="m", provider="openai", raw={"choices": [{"finish_reason": "stop"}]}),
     "stop", False),
    (ModelResponse(text="", model="m", provider="anthropic", success=False, error="HTTP 500", raw={}), None, False),
])
async def test_the_call_log_records_why_a_reply_stopped(resp, done, starved):
    rows: list = []
    with patch("app.database.async_session", lambda: _CaptureDb(rows, "llm_call_logs")):
        await ct.record_llm_call(resp)
    sql, params = rows[0]
    assert "done_reason" in sql and "starved" in sql
    assert params["done_reason"] == done and params["starved"] is starved


async def test_the_trace_records_role_retries_fallback_stop_reason_and_ttft(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "trace_capture_enabled", True)
    rows: list = []
    resp = ModelResponse(text="hi", model="qwen3.5:latest", success=True, provider="ollama", retries=2,
                         fallback_used=True,
                         raw={"done_reason": "stop", "load_duration": 400_000_000, "prompt_eval_duration": 1_100_000_000})

    async def _run():
        mr._begin_trace("chat", messages=[{"role": "user", "content": "x"}], max_tokens=10, role="model_general")
        with patch("app.database.async_session", lambda: _CaptureDb(rows, "llm_traces")):
            await trace_capture.record_trace(resp)

    await _run()
    sql, p = rows[0]
    assert all(c in sql for c in ("role", "retries", "fallback_used", "done_reason", "ttft_ms"))
    assert (p["role"], p["retries"], p["fallback_used"], p["done_reason"], p["ttft_ms"]) == \
        ("model_general", 2, True, "stop", 1500)
    assert trace_capture._ttft_ms(ModelResponse(ttft_ms=42)) == 42
    assert trace_capture._ttft_ms(ModelResponse(raw={})) is None


# ── §17.2240 — unknown cost is NULL, never $0 ───────────────────────────────

async def test_cost_comes_from_the_pricing_table_and_unknown_hosted_is_null(monkeypatch, caplog):
    from app.config import settings
    monkeypatch.setattr(settings, "model_pricing_usd_per_1m", {"deepseek-v4-pro:cloud": [0.5, 2.0]})
    ct._ZERO_COST_WARNED.clear()
    db = mock_session()
    miss = MagicMock()
    miss.first.return_value = None
    db.execute = AsyncMock(return_value=miss)
    cases = {
        ("ollama", "deepseek-v4-pro:cloud"): pytest.approx((1000 * 0.5 + 500 * 2.0) / 1e6),   # configured
        ("ollama", "glm-5.3-flash:cloud"): None,       # hosted, no rate anywhere: unknown
        ("ollama", "qwen3.5:397b-cloud"): None,        # the "-cloud" form too
        ("openai", "gpt-9"): None,
        ("ollama", "qwen3.5:latest"): 0.0,             # local: free
        ("ollama", "nomic-embed-text"): 0.0,
    }
    with caplog.at_level(logging.WARNING):
        for (prov, model), want in cases.items():
            got = await ct.compute_cost_usd(db, prov, model, 1000, 500)
            assert got == want, (prov, model, got)
    assert sum("llm_cost_unpriced" in r.getMessage() for r in caplog.records) == 3


async def test_an_unpriced_cloud_call_writes_null_cost():
    rows: list = []
    resp = ModelResponse(text="ok", model="gemma4:cloud", success=True, provider="ollama", tokens_prompt=10,
                         tokens_completion=5, raw={"done_reason": "stop"})
    with patch("app.database.async_session", lambda: _CaptureDb(rows, "llm_call_logs")):
        await ct.record_llm_call(resp)
    assert rows[0][1]["cost_usd"] is None


def test_the_migration_adds_the_columns_and_frees_cost():
    src = (ROOT / "alembic/versions/0014_llm_call_fields.py").read_text()
    for frag in ("llm_call_logs ADD COLUMN IF NOT EXISTS done_reason", "starved BOOLEAN NOT NULL DEFAULT false",
                 "cost_usd DROP NOT NULL", "llm_traces ADD COLUMN IF NOT EXISTS role",
                 "retries INTEGER", "fallback_used BOOLEAN", "llm_traces ADD COLUMN IF NOT EXISTS done_reason",
                 "ttft_ms INTEGER"):
        assert frag in src, frag


# ── §17.2241 — step verdicts are kept ───────────────────────────────────────

async def test_every_step_verdict_lands_on_the_turn_record(monkeypatch):
    from app.modules import assist_agent
    verdicts = [{"outcome": "succeeded", "confidence": "high", "grounded_by": "llm"},
                {"outcome": "incomplete", "confidence": "low", "grounded_by": "paste_parser"}]
    inner = AsyncMock(side_effect=verdicts)
    monkeypatch.setattr(assist_agent, "_judge_step_inner", inner)
    timer = turn_timing.TurnTimer()
    tok = turn_timing.current_turn_timer.set(timer)
    try:
        for nk in ("T1", "T2"):
            await assist_agent._judge_step_evidence(session_id="s", node_key=nk, evidence="e", row={}, db=None)
    finally:
        turn_timing.current_turn_timer.reset(tok)
    rec = timer.finish()["annotations"]["verdicts"]
    assert [(r["node_key"], r["outcome"], r["confidence"], r["grounded_by"], r["source"]) for r in rec] == [
        ("T1", "succeeded", "high", "llm", "judge_step_evidence"),
        ("T2", "incomplete", "low", "paste_parser", "judge_step_evidence")]


def test_a_verdict_outside_a_turn_is_still_logged_and_never_raises(caplog):
    from app.modules import assist_agent
    with caplog.at_level(logging.INFO, logger="scaffold"):
        assist_agent._record_verdict(session_id="s", node_key="T9", verdict={"outcome": "failed"}, source="x")
        assist_agent._record_verdict(session_id="s", node_key="T9", verdict=None, source="x")
    assert any("assist_step_verdict" in r.getMessage() and "outcome=failed" in r.getMessage()
               for r in caplog.records)
    assert turn_timing.note_verdict(node_key=None, verdict=SimpleNamespace(), source="x") is None


def test_the_reconcile_path_records_its_verdicts_too():
    import inspect
    from app.modules import assist_agent
    src = inspect.getsource(assist_agent)
    n_verify = src.count("await assist_guide.verify_step_success(")
    assert n_verify == 2
    assert 'source="reconcile_fact"' in src and "_judge_step_inner(" in inspect.getsource(
        assist_agent._judge_step_evidence)
