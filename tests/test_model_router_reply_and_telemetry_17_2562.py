"""§17.2562–2564 — model_router: a quota refusal arms the usage-limit gate on BOTH retry paths; a NUL byte never
leaves the router in a reply; telemetry rows are written by one bounded writer, not awaited by the call.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app import model_router as mr
from app.providers.base import ModelResponse, ToolCall

QUOTA_ERR = "HTTP 429: you have reached your weekly usage limit, upgrade for higher limits"


class _Prov:
    name = "fake"
    retries_internally = frozenset()
    supports_native_tools = True

    def __init__(self, resp):
        self.resp = resp

    async def chat_completion(self, model, messages, **kw):
        return self.resp

    async def tool_call(self, model, messages, tools, **kw):
        return self.resp


@pytest.mark.asyncio
async def test_a_quota_429_on_the_provider_path_arms_the_gate(monkeypatch):
    assert mr._classify_failure(ModelResponse(success=False, error=QUOTA_ERR)) == "quota"   # the real classifier
    monkeypatch.setattr(mr, "_LAST_QUOTA_HIT", 0.0)
    calls = []

    async def call():
        calls.append(1)
        return ModelResponse(model="m", success=False, error=QUOTA_ERR)
    out = await mr._retry_provider_call(call, model="m", max_retries=3)
    assert len(calls) == 1                                    # no retry clears it
    assert mr.quota_hit_recently(60) and mr.quota_exhausted(out.error)
    assert out.error.startswith(mr.QUOTA_PREFIX)


@pytest.mark.asyncio
async def test_a_quota_429_on_the_ollama_path_still_arms_it_once(monkeypatch):
    monkeypatch.setattr(mr, "_LAST_QUOTA_HIT", 0.0)

    async def fake_call(endpoint, payload, model, timeout):
        return ModelResponse(model=model, success=False, error=QUOTA_ERR)
    monkeypatch.setattr(mr, "_call_ollama", fake_call)
    out = await mr._dispatch_with_retry("/api/chat", {"model": "m"}, "m", fallback="f", max_retries=2)
    assert mr.quota_hit_recently(60) and out.error.count(mr.QUOTA_PREFIX) == 1


@pytest.mark.asyncio
async def test_a_nul_byte_never_leaves_the_router(monkeypatch):
    monkeypatch.setattr(mr, "_enqueue_telemetry", lambda r: True)
    tc = ToolCall(id="t", name="record", arguments={"code": "a\x00b", "items": ["x\x00", {"k": "\x00v"}]})
    prov = _Prov(ModelResponse(text="draft\x00 body\x00", model="m", success=True, tool_calls=[tc]))
    with patch.object(mr, "_resolve_role", return_value=("m", prov)):
        r = await mr.chat([{"role": "user", "content": "hi"}], role="model_general")
    assert r.text == "draft body"
    assert "\x00" not in repr(r.tool_calls[0].arguments)
    assert r.tool_calls[0].arguments == {"code": "ab", "items": ["x", {"k": "v"}]}


@pytest.mark.asyncio
async def test_the_call_does_not_wait_for_the_telemetry_insert(monkeypatch):
    written: list = []
    gate = asyncio.Event()

    async def slow_write(resp):
        await gate.wait()
        written.append(resp)
    monkeypatch.setattr(mr, "_write_telemetry", slow_write)
    resps = [ModelResponse(text=f"r{i}", model="m", success=True) for i in range(3)]
    t0 = time.monotonic()
    for r in resps:
        assert await mr._record_call(r) is r
    assert time.monotonic() - t0 < 0.5 and written == []      # returned before any row was written
    gate.set()
    await mr.drain_telemetry(timeout=5)
    assert written == resps                                    # one writer, in order


@pytest.mark.asyncio
async def test_a_full_queue_drops_and_counts_never_blocks(monkeypatch):
    gate = asyncio.Event()

    async def stuck(resp):
        await gate.wait()
    monkeypatch.setattr(mr, "_write_telemetry", stuck)
    monkeypatch.setattr(mr, "TELEMETRY_QUEUE_MAX", 2)
    monkeypatch.setattr(mr, "_telemetry_q", None)
    monkeypatch.setattr(mr, "telemetry_dropped", 0)
    results = [mr._enqueue_telemetry(ModelResponse(model="m")) for _ in range(6)]
    await asyncio.sleep(0)
    assert results.count(False) >= 3 and mr.telemetry_dropped == results.count(False)
    gate.set()
    await mr.drain_telemetry(timeout=5)


@pytest.mark.integration
async def test_the_row_carries_the_callers_job_through_the_writer():
    from app.database import async_session
    from app.utils.cost_tracking import current_job_id
    jid = str(uuid.uuid4())
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
            await db.commit()
        tok = current_job_id.set(jid)
        try:
            await mr._record_call(ModelResponse(text="ok", model="m-test", provider="fake", success=True,
                                                tokens_prompt=3, tokens_completion=4))
        finally:
            current_job_id.reset(tok)
        await mr.drain_telemetry(timeout=10)
        async with async_session() as db:
            n = (await db.execute(text("SELECT count(*) FROM llm_call_logs WHERE job_id = :j AND model = 'm-test'"),
                                  {"j": jid})).scalar()
        assert n == 1
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM llm_call_logs WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()
