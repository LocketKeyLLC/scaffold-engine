"""§17.2557 — a credential an operator pasted is masked before ANY model request, trace row or web search.

ingest_turn masked only the STORED copy of a paste; run_turn handed the raw text on to the decide/fix/research
models, llm_traces (trace capture is on, 14-day retention) and the SearXNG query. Now:
  * run_turn works on the masked message and history (the full operator-paste funnel);
  * model_router masks every request by shape -- the chokepoint every model call passes -- before dispatch and
    before the trace snapshot, and the trace masks the reply it stores;
  * the one SearXNG search masks its query before it leaves.
The masker at the chokepoint must leave ordinary code alone (a CodeGen prompt is code).
"""
from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest
from sqlalchemy import text

from app.providers.base import ModelResponse

GH = "ghp_" + "Zq7Lk2Vb9Xc4Nm1Pa8Sd3Fg6Hj0Kl5Qw2Er7Ty"
SK = "sk-live-" + "4f9QmZ2xV7bN1cK8pL3sD6hJ0gT5rW2yE9uIo"
BEARER = "zX9-Qm2vB7nC1kL8pD3sF6hJ0gT5rW2yE9uI"
AWS = "AKIA" + "Q7ZM2XV9BN4CK8PL"
PASTE = (f"$ curl -H 'Authorization: Bearer {BEARER}' https://api.vendor.test/v1/me\n"
         f"GITHUB_TOKEN={GH}\nOPENAI_KEY={SK}\naws_access_key_id = {AWS}\n")
SECRETS = (GH, SK, BEARER, AWS)
CODE = "token = m.group(2)\nclient = OpenAI(base_url=base_url, api_key=api_key)\npassword = settings.db_password\n"


def _clean(s) -> bool:
    s = str(s)
    return not any(v in s for v in SECRETS)


def test_the_chokepoint_masker_masks_every_format_and_leaves_code_alone():
    from app.modules.redaction import mask_secret_formats
    out, kinds = mask_secret_formats(PASTE + CODE)
    assert _clean(out), out
    assert len(set(kinds)) >= 4, kinds
    assert CODE in out                                        # code identifiers untouched
    assert mask_secret_formats(out) == (out, [])              # idempotent


class _Provider:
    name = "fake"
    retries_internally = frozenset()

    def __init__(self):
        self.seen: list = []

    async def chat_completion(self, model, messages, **kw):
        self.seen.append(messages)
        return ModelResponse(text=f"echo {SK}", model=model, provider="fake", success=True)

    async def generate(self, model, prompt, **kw):
        self.seen.append([{"role": "system", "content": kw.get("system")}, {"role": "user", "content": prompt}])
        return ModelResponse(text="ok", model=model, provider="fake", success=True)


@pytest.mark.integration
async def test_model_router_masks_the_request_and_the_trace_row():
    from app import model_router as mr
    from app.database import async_session
    from app.utils.cost_tracking import current_job_id
    prov = _Provider()
    jid = str(uuid.uuid4())
    history = [{"role": "system", "content": "you decide"}, {"role": "user", "content": PASTE},
               {"role": "user", "content": [{"type": "text", "text": PASTE}]}]
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
            await db.commit()
        tok = current_job_id.set(jid)
        try:
            with patch.object(mr, "_resolve_role", return_value=("fake-model", prov)), \
                 patch.object(mr.settings, "trace_capture_enabled", True):
                r1 = await mr.chat(history, role="model_general")
                await mr.generate(PASTE, role="model_general", system=f"key {SK}")
                await mr.drain_telemetry()                      # §17.2564 — the rows are written by the writer
        finally:
            current_job_id.reset(tok)
        assert r1.text == f"echo {SK}"                         # the caller's reply is not rewritten
        assert len(prov.seen) == 2 and all(_clean(json.dumps(m)) for m in prov.seen), prov.seen
        assert _clean(json.dumps(history[1:])) is False         # the caller's own list was not mutated
        async with async_session() as db:
            rows = (await db.execute(text(
                "SELECT coalesce(system_prompt,'') || request_content || coalesce(response_content,'') "
                "FROM llm_traces WHERE job_id = :j"), {"j": jid})).scalars().all()
        assert len(rows) == 2 and all(_clean(r) for r in rows), rows
        assert all("[REDACTED:" in r for r in rows)
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM llm_traces WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()


@pytest.mark.asyncio
async def test_run_turn_hands_the_masked_paste_and_history_on():
    from app.modules import assist_turn as at
    seen: dict = {}

    async def inner(**kw):
        seen.update(kw)
        if False:
            yield None

    with patch.object(at, "_run_turn_inner", inner), patch.object(at.settings, "assist_redact_secrets_enabled", True):
        async for _ in at.run_turn(session_id="6f1c2a52-6b1f-4c1e-9a43-0d0f3c1f2b10", message=PASTE,
                                   command="message", node_key="T1",
                                   history=[{"role": "user", "content": PASTE}, {"role": "assistant", "content": "ok"}],
                                   db=mock_session()):
            pass
    assert seen, "run_turn never reached the turn"
    assert _clean(seen["message"]) and _clean(seen["history"]), seen
    assert "curl -H 'Authorization: Bearer" in seen["message"]        # the paste's shape survives


@pytest.mark.asyncio
async def test_the_search_query_leaves_masked():
    from app.modules import research_extractors as rx
    sent: list = []

    async def get(path, params=None, **kw):
        sent.append(params)
        r = MagicMock()
        r.status_code = 200
        r.json = MagicMock(return_value={"results": []})
        return r
    client = MagicMock()
    client.get = get
    with patch("app.utils.http_clients.get_searxng_client", return_value=client):
        await rx.searxng_search(f"why does {SK} with Bearer token Authorization: Bearer {BEARER} fail", relevance=False)
    assert sent and all(_clean(p["q"]) for p in sent), sent
