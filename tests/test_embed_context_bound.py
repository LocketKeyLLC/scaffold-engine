"""§17.2095 — an over-length input is embedded truncated, never dropped.

Live 2026-12-01: Ollama 0.17.5 answered /api/embed with
``HTTP 400 {"error":"the input length exceeds the context length"}`` for five
workflow files although the payload sets ``truncate: true`` (its own truncate
does not hold once a non-ASCII character precedes the cut). The ingest dropped
all five, each failure logged three lines.

The fake below is the endpoint's real shape: ONE over-length input fails the
whole batch with that 400, whatever ``truncate`` says.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest

from app import model_router
from app.providers.base import ModelResponse

LIMIT = 400  # chars the fake embedder accepts per input
OVERFLOW = 'HTTP 400: {"error":"the input length exceeds the context length"}'


class _FakeEmbedder:
    """/api/embed that 400s when any input is longer than LIMIT; the vector names the input it embedded."""

    def __init__(self, limit: int = LIMIT, error: str | None = None):
        self.limit = limit
        self.error = error
        self.calls: list[list[str]] = []

    async def __call__(self, endpoint, payload, model, timeout):
        assert endpoint == "/api/embed", endpoint
        inputs = list(payload["input"])
        self.calls.append(inputs)
        if self.error:
            return ModelResponse(model=model, success=False, error=self.error, provider="ollama")
        if any(len(t) > self.limit for t in inputs):
            return ModelResponse(model=model, success=False, error=OVERFLOW, provider="ollama")
        return ModelResponse(
            model=model, success=True, provider="ollama",
            raw={"embeddings": [[float(len(t)), float(sum(map(ord, t)) % 9973)] for t in inputs]},
        )


LONG = "release notes — " + "jobs: build: runs-on: a-runner steps: checkout " * 40   # ~1.9k chars, non-ASCII at the head
SHORT = "a short chunk"


def _vec_len(vec):
    return int(vec[0])


@pytest.fixture(autouse=True)
def _no_sleep_no_db():
    """No backoff sleeps, and no Postgres: the LLM-call recorder (cost bookkeeping, not the embed path) is a
    pass-through here — where Postgres is unreachable (cloud CI) it logs its own WARNING, which is not the embed
    failure these tests count."""
    async def _passthrough(resp):
        return resp
    with patch.object(model_router, "_sleep_for_attempt", AsyncMock()), \
         patch.object(model_router, "_record_call", _passthrough):
        yield


async def _embed_role(texts):
    return await model_router.embed(texts, role="model_embedder_pipeline")


async def _embed_legacy(texts):
    return await model_router.embed(texts, model="nomic-embed-text")


PATHS = [pytest.param(_embed_role, id="role-provider"), pytest.param(_embed_legacy, id="legacy-direct")]


@pytest.mark.smoke
@pytest.mark.parametrize("embed", PATHS)
async def test_long_and_short_in_one_batch_are_both_embedded(embed):
    """One long + one short input: the old code lost BOTH (one 400 for the batch → []).
    Now both come back, the long one head-truncated to what the embedder takes."""
    fake = _FakeEmbedder()
    with patch.object(model_router, "_call_ollama", fake):
        vecs = await embed([LONG, SHORT])
    assert len(vecs) == 2 and all(vecs)
    assert 0 < _vec_len(vecs[0]) <= LIMIT          # the long one, truncated
    assert _vec_len(vecs[1]) == len(SHORT)          # the short one, whole
    # head-truncated: what was embedded is a prefix of the input
    sent_long = next(c[0] for c in fake.calls if len(c) == 1 and len(c[0]) == _vec_len(vecs[0]))
    assert LONG.startswith(sent_long)


@pytest.mark.smoke
@pytest.mark.parametrize("embed", PATHS)
async def test_a_context_length_400_is_never_resent_as_is(embed):
    """The 400 is deterministic: the same payload is never sent twice (no retry of it)."""
    fake = _FakeEmbedder()
    with patch.object(model_router, "_call_ollama", fake), \
         patch.object(model_router.settings, "max_retries", 3):
        await embed([LONG])
    payloads = [tuple(c) for c in fake.calls]
    assert len(payloads) == len(set(payloads)), payloads


@pytest.mark.smoke
async def test_inputs_are_bounded_to_the_reported_context_before_sending():
    """With the embedder's context known (/api/show), an input longer than it is
    head-truncated on the client side: one call, no 400 at all."""
    async def _ctx(_model):
        return 100   # tokens → 100 * _EMBED_CHARS_PER_TOKEN chars
    cap = 100 * model_router._EMBED_CHARS_PER_TOKEN
    fake = _FakeEmbedder(limit=cap)
    with patch.object(model_router, "_read_embed_context", _ctx), \
         patch.object(model_router, "_call_ollama", fake):
        vecs = await _embed_legacy([LONG, SHORT])
    assert len(fake.calls) == 1
    assert [len(t) for t in fake.calls[0]] == [cap, len(SHORT)]
    assert fake.calls[0][0] == LONG[:cap]
    assert [_vec_len(v) for v in vecs] == [cap, len(SHORT)]


@pytest.mark.smoke
@pytest.mark.parametrize("embed", PATHS)
@pytest.mark.parametrize("error", [OVERFLOW, 'HTTP 404: {"error":"model not found"}'])
async def test_one_failure_logs_one_line(embed, error, caplog):
    """A failure that cannot be recovered logs ONE line — a WARNING naming the
    error — not 'Attempt 1/3 failed' + 'All attempts exhausted' + 'Embedding failed'."""
    fake = _FakeEmbedder(limit=0, error=None if error == OVERFLOW else error)
    caplog.set_level(logging.INFO)
    with patch.object(model_router, "_call_ollama", fake):
        vecs = await embed([SHORT])
    assert vecs == []
    lines = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(lines) == 1, [r.getMessage() for r in lines]
    assert lines[0].levelno == logging.WARNING
    assert ("exceeds the context length" if error == OVERFLOW else "model not found") in lines[0].getMessage()


@pytest.mark.smoke
async def test_a_text_embeds_the_same_alone_or_beside_another():
    """The cache keys on the original text, so its embedding must not depend on
    what else shared the batch: the cut is a function of the text alone."""
    fake = _FakeEmbedder()
    with patch.object(model_router, "_call_ollama", fake):
        alone = await _embed_legacy([LONG])
        beside = await _embed_legacy([SHORT, LONG])
    assert alone[0] == beside[1]


@pytest.mark.smoke
def test_context_reads_trained_length_lowered_by_num_ctx():
    """/api/show's shape (nomic-embed-text on Ollama 0.17.5): trained 2048, Modelfile num_ctx 8192 → 2048."""
    show = {"parameters": "num_ctx                        8192",
            "model_info": {"nomic-bert.context_length": 2048, "nomic-bert.pooling_type": 1}}
    assert model_router._context_from_show(show) == 2048
    assert model_router._context_from_show(
        {"parameters": "num_ctx 512\nstop x", "model_info": {"bert.context_length": 2048}}) == 512
    assert model_router._context_from_show({"model_info": {}}) is None
