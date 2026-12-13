"""Tests for app/model_router.py (#9.21)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app import model_router


# ---------------------------------------------------------------------------
# Cloud detection + timeout routing
# ---------------------------------------------------------------------------
@pytest.mark.smoke
def test_is_cloud_recognizes_cloud_suffix():
    assert model_router._is_cloud("some-model-cloud") is True


@pytest.mark.smoke
def test_is_cloud_recognizes_configured_cloud_models():
    from app.config import settings
    assert model_router._is_cloud(settings.model_cloud_alt) is True
    assert model_router._is_cloud(settings.model_cloud_heavy) is True


@pytest.mark.smoke
def test_is_cloud_recognizes_colon_cloud_suffix():
    """§17.596 — Ollama cloud tags also use the ':cloud' suffix (the shipped
    coder/verifier/extract roles). These must route to cloud_timeout, not the
    ~30-min local_timeout."""
    assert model_router._is_cloud("kimi-k2.7-code:cloud") is True
    assert model_router._is_cloud("qwen3-coder-next:cloud") is True
    from app.config import settings
    assert model_router._timeout_for("kimi-k2.7-code:cloud") == settings.cloud_timeout


@pytest.mark.smoke
def test_is_cloud_false_for_local_model():
    assert model_router._is_cloud("qwen2.5:7b") is False


@pytest.mark.smoke
def test_timeout_for_cloud_uses_cloud_timeout():
    from app.config import settings
    assert model_router._timeout_for("anything-cloud") == settings.cloud_timeout


@pytest.mark.smoke
def test_timeout_for_local_uses_local_timeout():
    from app.config import settings
    assert model_router._timeout_for("qwen2.5:7b") == settings.local_timeout


@pytest.mark.smoke
async def test_validate_models_skips_non_ollama_role(monkeypatch):
    """§17.596 — a role routed to a non-ollama provider resolves to a tag
    (gpt-4o / claude-*) that never appears in Ollama /api/tags. It must NOT be
    reported missing, else _require_valid_models raises a spurious 422 that
    blocks core endpoints."""
    from app.config import settings
    monkeypatch.setattr(settings, "model_verifier_provider", "openai", raising=False)
    monkeypatch.setattr(settings, "model_verifier", "gpt-4o", raising=False)

    # Mocked /api/tags lists the remaining ollama-routed role tags, NOT gpt-4o.
    tag_names = {
        settings.model_general, settings.model_coder, settings.model_router,
        settings.model_fallback, settings.model_cloud_alt,
        settings.model_research_extract,
    }
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(return_value={"models": [{"name": n} for n in tag_names]})
    client = MagicMock()
    client.get = AsyncMock(return_value=resp)

    with patch.object(model_router, "_get_client", return_value=client):
        missing = await model_router.validate_models()

    assert missing is not None, "Ollama should be reachable in this mock"
    assert not any("model_verifier" in m for m in missing), missing


# ---------------------------------------------------------------------------
# Smart fallback
# ---------------------------------------------------------------------------
@pytest.mark.smoke
def test_smart_fallback_routes_code_models_to_coder():
    from app.config import settings
    assert model_router._smart_fallback("codeCustom", "x") == settings.model_coder
    assert model_router._smart_fallback("custom-coder", "x") == settings.model_coder
    assert model_router._smart_fallback("codegen:7b", "x") == settings.model_coder


@pytest.mark.smoke
def test_smart_fallback_returns_default_for_non_code():
    assert model_router._smart_fallback("qwen3:4b", "default-xyz") == "default-xyz"


# ---------------------------------------------------------------------------
# §17.547 — per-model native-tools gate (qwen3.5 thinking models → coaxing)
# ---------------------------------------------------------------------------
@pytest.mark.smoke
def test_model_lacks_native_tools_flags_qwen35():
    # Default deny-list is ["qwen3.5"] — the measured 100%-miss thinking model.
    assert model_router._model_lacks_native_tools("qwen3.5:397b-cloud") is True
    assert model_router._model_lacks_native_tools("qwen3.5:latest") is True
    assert model_router._model_lacks_native_tools("QWEN3.5:foo") is True  # case-insensitive
    assert model_router._model_lacks_native_tools("qwen2.5-coder:7b") is False
    assert model_router._model_lacks_native_tools("") is False


@pytest.mark.smoke
async def test_tool_call_routes_coax_model_through_coaxing():
    """A deny-listed model must skip the native provider path and use coaxing,
    even though the Ollama provider advertises supports_native_tools=True."""
    from app.providers import get_provider

    provider = get_provider("ollama")
    native = AsyncMock()  # must NOT be called for a coax-listed model

    async def _coax(*a, **k):
        return model_router.ModelResponse(
            model="qwen3.5:397b-cloud", success=True, text="ok",
        )

    tool = model_router.Tool(
        name="record", description="x",
        input_schema={"type": "object", "properties": {}},
    )
    with patch.object(provider, "tool_call", native), \
         patch.object(model_router, "_tool_call_via_coaxing", side_effect=_coax) as coax_mock, \
         patch.object(model_router, "_record_call", AsyncMock(side_effect=lambda r: r)):
        resp = await model_router.tool_call(
            messages=[{"role": "user", "content": "hi"}],
            tools=[tool], model="qwen3.5:397b-cloud",
            draws=1,  # §17.583 — isolate the routing assertion from retry re-draws
        )
    assert resp.success is True
    native.assert_not_called()
    coax_mock.assert_called_once()


@pytest.mark.smoke
async def test_coaxing_floors_max_tokens_for_thinking_model():
    """§17.547 — coaxed tool calls on a thinking model get max_tokens floored
    (so reasoning doesn't consume the whole budget before the JSON); other
    coaxed models keep the caller's value."""
    from app.config import settings

    captured: dict = {}

    class FakeProvider:
        async def chat_completion(self, model, messages, *, temperature, max_tokens, fallback):
            captured["max_tokens"] = max_tokens
            return model_router.ModelResponse(model=model, success=True, text='{"entries": []}')

    tool = model_router.Tool(
        name="record", description="x",
        input_schema={"type": "object", "properties": {}},
    )
    msgs = [{"role": "user", "content": "hi"}]

    # Thinking model: caller's tight 1024 is floored up.
    await model_router._tool_call_via_coaxing(
        FakeProvider(), "qwen3.5:397b-cloud", msgs, [tool],
        temperature=0.1, max_tokens=1024, role=None, fallback=None,
    )
    assert captured["max_tokens"] == settings.tool_call_coax_min_tokens

    # Non-thinking model: caller's value is preserved.
    await model_router._tool_call_via_coaxing(
        FakeProvider(), "qwen2.5:7b", msgs, [tool],
        temperature=0.1, max_tokens=1024, role=None, fallback=None,
    )
    assert captured["max_tokens"] == 1024


# ---------------------------------------------------------------------------
# §17.548 — native-first tool call with coaxing fallback
# ---------------------------------------------------------------------------
_TOOL = None


def _mk_tool():
    return model_router.Tool(
        name="record", description="x",
        input_schema={"type": "object", "properties": {}},
    )


@pytest.mark.smoke
async def test_native_first_keeps_native_when_tool_calls_present():
    """A tool-capable model that emits tool_calls keeps the single native call —
    no coaxing fallback."""
    class P:
        async def tool_call(self, model, messages, tools, *, temperature, max_tokens, tool_choice):
            return model_router.ModelResponse(
                model=model, success=True,
                tool_calls=[model_router.ToolCall(id="t0", name="record", arguments={"entries": [1]})],
            )

    with patch.object(model_router, "_tool_call_via_coaxing", AsyncMock()) as coax:
        resp = await model_router._native_first_then_coax(
            P(), "kimi-k2.7-code:cloud", [{"role": "user", "content": "hi"}], [_mk_tool()],
            temperature=0.1, max_tokens=100, tool_choice="auto", role=None, fallback=None,
        )
    assert resp.tool_calls and resp.tool_calls[0].name == "record"
    coax.assert_not_called()


@pytest.mark.smoke
async def test_native_first_falls_back_to_coax_on_prose():
    """Native success but NO tool_calls (model answered in prose) → coaxing."""
    class P:
        async def tool_call(self, model, messages, tools, *, temperature, max_tokens, tool_choice):
            return model_router.ModelResponse(model=model, success=True, text="prose", tool_calls=[])

    async def _coax(*a, **k):
        return model_router.ModelResponse(
            model="kimi-k2.7-code:cloud", success=True,
            tool_calls=[model_router.ToolCall(id="coaxed_0", name="record", arguments={"entries": [1, 2]})],
        )

    with patch.object(model_router, "_tool_call_via_coaxing", side_effect=_coax) as coax:
        resp = await model_router._native_first_then_coax(
            P(), "kimi-k2.7-code:cloud", [{"role": "user", "content": "hi"}], [_mk_tool()],
            temperature=0.1, max_tokens=100, tool_choice="auto", role=None, fallback=None,
        )
    coax.assert_called_once()
    assert resp.tool_calls and resp.tool_calls[0].id == "coaxed_0"


# ---------------------------------------------------------------------------
# _call_ollama — response parsing + error paths
# ---------------------------------------------------------------------------
def _mk_response(status: int, payload: dict | None = None, text: str = ""):
    """Build a fake httpx.Response-like object."""
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.json = MagicMock(return_value=payload or {})
    return r


@pytest.mark.smoke
async def test_call_ollama_returns_success_on_200():
    fake_client = AsyncMock()
    fake_client.post.return_value = _mk_response(200, {
        "response": "hi there",
        "prompt_eval_count": 5,
        "eval_count": 10,
        "eval_duration": 1_000_000_000,  # 1 second in ns
    })
    with patch.object(model_router, "_get_client", return_value=fake_client):
        resp = await model_router._call_ollama("/api/generate", {}, "m", 30)
    assert resp.success is True
    assert resp.text == "hi there"
    assert resp.tokens_completion == 10
    assert resp.tokens_per_sec == 10.0  # 10 tokens / 1 second


@pytest.mark.smoke
async def test_call_ollama_returns_failure_on_non_200():
    fake_client = AsyncMock()
    fake_client.post.return_value = _mk_response(500, {}, text="upstream down")
    with patch.object(model_router, "_get_client", return_value=fake_client):
        resp = await model_router._call_ollama("/api/generate", {}, "m", 30)
    assert resp.success is False
    assert "HTTP 500" in resp.error


@pytest.mark.smoke
async def test_call_ollama_handles_timeout():
    fake_client = AsyncMock()
    fake_client.post.side_effect = httpx.TimeoutException("boom")
    with patch.object(model_router, "_get_client", return_value=fake_client):
        resp = await model_router._call_ollama("/api/generate", {}, "m", 5)
    assert resp.success is False
    assert "Timeout" in resp.error


@pytest.mark.smoke
async def test_call_ollama_handles_chat_format():
    """/api/chat returns message.content instead of response."""
    fake_client = AsyncMock()
    fake_client.post.return_value = _mk_response(200, {
        "message": {"content": "chat reply"},
    })
    with patch.object(model_router, "_get_client", return_value=fake_client):
        resp = await model_router._call_ollama("/api/chat", {}, "m", 30)
    assert resp.text == "chat reply"


# ---------------------------------------------------------------------------
# Retry cascade
# ---------------------------------------------------------------------------
@pytest.mark.smoke
async def test_dispatch_retries_on_failure_then_falls_back():
    """Primary model fails max_retries times, fallback succeeds."""
    call_log = []

    async def fake_call(endpoint, payload, model, timeout):
        call_log.append(model)
        if model == "primary":
            return model_router.ModelResponse(model=model, success=False, error="fail")
        return model_router.ModelResponse(model=model, text="fallback ok", success=True)

    with patch.object(model_router, "_call_ollama", side_effect=fake_call), \
         patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
        resp = await model_router._dispatch_with_retry(
            "/api/generate", {}, "primary", fallback="fallback", max_retries=3,
        )
    assert resp.success is True
    assert resp.fallback_used is True
    assert resp.text == "fallback ok"
    assert call_log == ["primary", "primary", "primary", "fallback"]


@pytest.mark.smoke
async def test_dispatch_stops_early_on_success():
    """Primary succeeds on attempt 1 — no further calls."""
    call_log = []

    async def fake_call(endpoint, payload, model, timeout):
        call_log.append(model)
        return model_router.ModelResponse(model=model, text="ok", success=True)

    with patch.object(model_router, "_call_ollama", side_effect=fake_call):
        resp = await model_router._dispatch_with_retry(
            "/api/generate", {}, "primary", fallback="fallback", max_retries=3,
        )
    assert resp.retries == 0
    assert resp.fallback_used is False
    assert call_log == ["primary"]


@pytest.mark.smoke
async def test_dispatch_skips_fallback_when_same_as_primary():
    """If fallback == primary, no second phase."""
    call_log = []

    async def fake_call(endpoint, payload, model, timeout):
        call_log.append(model)
        return model_router.ModelResponse(model=model, success=False, error="nope")

    with patch.object(model_router, "_call_ollama", side_effect=fake_call), \
         patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
        resp = await model_router._dispatch_with_retry(
            "/api/generate", {}, "same", fallback="same", max_retries=2,
        )
    assert resp.success is False
    assert call_log == ["same", "same"]  # only 2 attempts, no 3rd for fallback


@pytest.mark.smoke
async def test_dispatch_no_fallback_injected_on_embed_endpoint():
    """§16.7 — /api/embed must NOT get the chat-model smart fallback injected,
    even when the caller passes fallback=None. A failing embed should not burn a
    doomed round-trip to settings.model_fallback (a chat model that 501s)."""
    call_log = []

    async def fake_call(endpoint, payload, model, timeout):
        call_log.append(model)
        return model_router.ModelResponse(
            model=model, success=False,
            error="HTTP 400: input length exceeds context length",  # fail-fast
        )

    with patch.object(model_router, "_call_ollama", side_effect=fake_call), \
         patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
        resp = await model_router._dispatch_with_retry(
            "/api/embed", {}, "nomic-embed-text", fallback=None, max_retries=3,
        )
    assert resp.success is False
    assert resp.fallback_used is False
    # Only the embedder was called — no second model (no qwen3.5:latest 501).
    assert call_log == ["nomic-embed-text"]


@pytest.mark.smoke
async def test_dispatch_still_injects_smart_fallback_on_generate():
    """Regression guard: non-embed endpoints keep the smart-fallback default
    when fallback=None — the §16.7 fix must not touch chat/generate behavior."""
    from app.config import settings
    call_log = []

    async def fake_call(endpoint, payload, model, timeout):
        call_log.append(model)
        ok = model == settings.model_fallback
        return model_router.ModelResponse(
            model=model, success=ok, text="ok" if ok else None,
            error=None if ok else "HTTP 500: boom",  # transient → retries then falls back
        )

    with patch.object(model_router, "_call_ollama", side_effect=fake_call), \
         patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
        resp = await model_router._dispatch_with_retry(
            "/api/generate", {}, "qwen3:4b", fallback=None, max_retries=2,
        )
    assert resp.success is True
    assert resp.fallback_used is True
    assert settings.model_fallback in call_log


# ---------------------------------------------------------------------------
# Retry policy: classifier + backoff + per-error-class branching
# ---------------------------------------------------------------------------
@pytest.mark.smoke
def test_classify_failure_retries_on_timeout():
    resp = model_router.ModelResponse(model="m", success=False, error="Timeout after 30s")
    assert model_router._classify_failure(resp) == "retry"


@pytest.mark.smoke
@pytest.mark.parametrize("code", [408, 425, 429, 500, 502, 503, 504])
def test_classify_failure_retries_on_transient_http(code):
    resp = model_router.ModelResponse(
        model="m", success=False, error=f"HTTP {code}: upstream brownout",
    )
    assert model_router._classify_failure(resp) == "retry"


@pytest.mark.smoke
@pytest.mark.parametrize("code", [400, 401, 403, 404, 422])
def test_classify_failure_fails_fast_on_deterministic_http(code):
    resp = model_router.ModelResponse(
        model="m", success=False, error=f"HTTP {code}: nope",
    )
    assert model_router._classify_failure(resp) == "fail_fast"


@pytest.mark.smoke
def test_classify_failure_retries_on_generic_connection_error():
    """str(e) for ConnectionResetError / ECONNREFUSED / DNS failures has no
    'HTTP ' or 'Timeout' prefix — must default to retry, not fail_fast."""
    resp = model_router.ModelResponse(
        model="m", success=False, error="ConnectionResetError(104, ...)",
    )
    assert model_router._classify_failure(resp) == "retry"


@pytest.mark.smoke
def test_classify_failure_retries_on_malformed_http_error():
    """If we can't parse the status code, default to retry rather than
    silently failing fast."""
    resp = model_router.ModelResponse(model="m", success=False, error="HTTP weird")
    assert model_router._classify_failure(resp) == "retry"


# ---------------------------------------------------------------------------
# §17.610 — provider-agnostic retry cascade for the role-routed cloud path
# ---------------------------------------------------------------------------
@pytest.mark.smoke
def test_classify_failure_529_overloaded_is_retryable():
    """Anthropic's 529 overloaded_error is transient — must retry."""
    resp = model_router.ModelResponse(model="m", success=False, error="HTTP 529: overloaded")
    assert model_router._classify_failure(resp) == "retry"


@pytest.mark.smoke
@pytest.mark.parametrize("err,expected", [
    ("openai HTTP 503: brownout", "retry"),
    ("anthropic HTTP 529: overloaded_error", "retry"),
    ("anthropic HTTP 401: bad key", "fail_fast"),
    ("openai HTTP 404: no such model", "fail_fast"),
])
def test_classify_failure_handles_provider_prefixed_http(err, expected):
    """§17.610 — provider errors carry an 'openai '/'anthropic ' prefix before
    'HTTP <code>'; the regex classifier must still extract the code."""
    resp = model_router.ModelResponse(model="m", success=False, error=err)
    assert model_router._classify_failure(resp) == expected


@pytest.mark.smoke
async def test_retry_provider_call_retries_transient_then_succeeds():
    """A transient provider failure is retried; the second attempt succeeds."""
    calls = []

    async def call():
        calls.append(1)
        if len(calls) == 1:
            return model_router.ModelResponse(model="m", success=False, error="HTTP 529: overloaded")
        return model_router.ModelResponse(model="m", success=True, text="ok")

    with patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
        resp = await model_router._retry_provider_call(call, model="m", max_retries=3)
    assert resp.success is True
    assert len(calls) == 2


@pytest.mark.smoke
async def test_retry_provider_call_fail_fast_on_deterministic_error():
    """A deterministic 401 is NOT retried — one attempt only."""
    calls = []

    async def call():
        calls.append(1)
        return model_router.ModelResponse(model="m", success=False, error="anthropic HTTP 401: bad key")

    with patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
        resp = await model_router._retry_provider_call(call, model="m", max_retries=3)
    assert resp.success is False
    assert len(calls) == 1


@pytest.mark.smoke
def test_backoff_seconds_is_bounded_by_cap():
    """Across 1000 samples at a high attempt index, no value exceeds the
    cap. Validates the min(BASE * 2^attempt, CAP) clamp."""
    samples = [model_router._backoff_seconds(20) for _ in range(1000)]
    assert max(samples) <= model_router._BACKOFF_CAP_SEC
    assert min(samples) >= 0.0


@pytest.mark.smoke
def test_backoff_seconds_grows_with_attempt():
    """Mean delay at attempt 3 should clearly exceed mean at attempt 0
    (full jitter: E[delay] = base * 2^attempt / 2, capped)."""
    early = sum(model_router._backoff_seconds(0) for _ in range(500)) / 500
    late = sum(model_router._backoff_seconds(3) for _ in range(500)) / 500
    assert late > early


@pytest.mark.smoke
async def test_dispatch_fails_fast_on_4xx_skips_primary_retries():
    """A 401/404/etc. on the primary jumps straight to the fallback —
    no point hammering a model that's missing or an auth that's wrong."""
    call_log = []

    async def fake_call(endpoint, payload, model, timeout):
        call_log.append(model)
        if model == "primary":
            return model_router.ModelResponse(
                model=model, success=False, error="HTTP 404: model not found",
            )
        return model_router.ModelResponse(model=model, text="fb ok", success=True)

    with patch.object(model_router, "_call_ollama", side_effect=fake_call), \
         patch.object(model_router, "_sleep_for_attempt", AsyncMock()) as sleep_mock:
        resp = await model_router._dispatch_with_retry(
            "/api/generate", {}, "primary", fallback="fallback", max_retries=5,
        )
    assert resp.success is True
    assert resp.fallback_used is True
    assert call_log == ["primary", "fallback"]
    assert sleep_mock.await_count == 0  # never sleep on fail_fast


@pytest.mark.smoke
async def test_dispatch_sleeps_between_transient_retries():
    """Between transient failures (e.g. 503), the loop must sleep with
    backoff. Sleep count = primary attempts - 1 (no sleep after last)."""
    async def fake_call(endpoint, payload, model, timeout):
        return model_router.ModelResponse(
            model=model, success=False, error="HTTP 503: brownout",
        )

    with patch.object(model_router, "_call_ollama", side_effect=fake_call), \
         patch.object(model_router, "_sleep_for_attempt", AsyncMock()) as sleep_mock:
        await model_router._dispatch_with_retry(
            "/api/generate", {}, "same", fallback="same", max_retries=4,
        )
    # 4 attempts → 3 sleeps between them, with attempt indices 0,1,2.
    assert sleep_mock.await_count == 3
    assert [c.args[0] for c in sleep_mock.await_args_list] == [0, 1, 2]


@pytest.mark.smoke
async def test_dispatch_no_sleep_on_first_try_success():
    """Happy path: success on attempt 0 → zero sleeps."""
    async def fake_call(endpoint, payload, model, timeout):
        return model_router.ModelResponse(model=model, text="ok", success=True)

    with patch.object(model_router, "_call_ollama", side_effect=fake_call), \
         patch.object(model_router, "_sleep_for_attempt", AsyncMock()) as sleep_mock:
        await model_router._dispatch_with_retry(
            "/api/generate", {}, "same", fallback="same", max_retries=3,
        )
    assert sleep_mock.await_count == 0


@pytest.mark.smoke
async def test_dispatch_retries_count_reflects_actual_attempts_on_fail_fast():
    """When fail_fast aborts after 1 attempt, the resp.retries field on
    the fallback should reflect 1, not max_retries."""
    async def fake_call(endpoint, payload, model, timeout):
        if model == "primary":
            return model_router.ModelResponse(
                model=model, success=False, error="HTTP 401: unauthorized",
            )
        return model_router.ModelResponse(model=model, text="fb ok", success=True)

    with patch.object(model_router, "_call_ollama", side_effect=fake_call), \
         patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
        resp = await model_router._dispatch_with_retry(
            "/api/generate", {}, "primary", fallback="fallback", max_retries=5,
        )
    assert resp.success is True
    assert resp.retries == 1


# ---------------------------------------------------------------------------
# Public API shape
# ---------------------------------------------------------------------------
@pytest.mark.smoke
async def test_embed_returns_empty_on_failure():
    with patch.object(
        model_router, "_dispatch_with_retry",
        AsyncMock(return_value=model_router.ModelResponse(
            model="m", success=False, error="down",
        )),
    ):
        result = await model_router.embed("test")
    assert result == []


@pytest.mark.smoke
async def test_embed_returns_vectors_on_success():
    with patch.object(
        model_router, "_dispatch_with_retry",
        AsyncMock(return_value=model_router.ModelResponse(
            model="m", success=True, raw={"embeddings": [[0.1, 0.2], [0.3, 0.4]]},
        )),
    ):
        result = await model_router.embed(["a", "b"])
    assert result == [[0.1, 0.2], [0.3, 0.4]]


# ---------------------------------------------------------------------------
# list_models / validate_models
# ---------------------------------------------------------------------------
@pytest.mark.smoke
async def test_list_models_returns_empty_on_error():
    fake_client = AsyncMock()
    fake_client.get.side_effect = RuntimeError("connection refused")
    with patch.object(model_router, "_get_client", return_value=fake_client):
        result = await model_router.list_models()
    assert result == []


@pytest.mark.smoke
async def test_list_models_returns_names_on_success():
    fake_client = AsyncMock()
    resp = MagicMock()
    resp.json.return_value = {"models": [{"name": "a:latest"}, {"name": "b:7b"}]}
    fake_client.get.return_value = resp
    with patch.object(model_router, "_get_client", return_value=fake_client):
        result = await model_router.list_models()
    assert result == ["a:latest", "b:7b"]


@pytest.mark.smoke
async def test_validate_models_returns_missing_list():
    fake_client = AsyncMock()
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"models": [{"name": "qwen3:4b"}]}
    fake_client.get.return_value = resp
    with patch.object(model_router, "_get_client", return_value=fake_client):
        missing = await model_router.validate_models()
    # Most role tags won't be in our 1-model fake response; expect a list
    assert isinstance(missing, list)
    assert len(missing) >= 1  # at least one role isn't qwen3:4b


async def test_validate_models_covers_model_triage(monkeypatch):
    """§17.854 (audit B8) — model_triage must be gated: a fresh install missing
    the triage tag should surface at the 422 gate, not at first dispatch."""
    from app.config import settings
    monkeypatch.setattr(settings, "model_triage_provider", "ollama", raising=False)
    monkeypatch.setattr(settings, "model_triage", "triage-tag-not-pulled", raising=False)
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"models": [{"name": "qwen3:4b"}]}  # triage tag absent
    fake_client = AsyncMock()
    fake_client.get.return_value = resp
    with patch.object(model_router, "_get_client", return_value=fake_client):
        missing = await model_router.validate_models()
    assert any("model_triage" in m for m in missing), missing


# ---------------------------------------------------------------------------
# Sprint E — ModelResponse stamps provider="ollama" on every path; the
# canonical class is now app.providers.base.ModelResponse and the
# model_router re-export must remain identity-equal to it.
# ---------------------------------------------------------------------------
@pytest.mark.smoke
def test_model_response_reexport_is_canonical():
    from app.providers.base import ModelResponse as Canonical
    assert model_router.ModelResponse is Canonical


@pytest.mark.smoke
async def test_call_ollama_stamps_provider_on_success():
    fake_client = AsyncMock()
    fake_client.post.return_value = _mk_response(200, {"response": "ok"})
    with patch.object(model_router, "_get_client", return_value=fake_client):
        resp = await model_router._call_ollama("/api/generate", {}, "m", 30)
    assert resp.provider == "ollama"


@pytest.mark.smoke
async def test_call_ollama_stamps_provider_on_http_error():
    fake_client = AsyncMock()
    fake_client.post.return_value = _mk_response(500, {}, text="boom")
    with patch.object(model_router, "_get_client", return_value=fake_client):
        resp = await model_router._call_ollama("/api/generate", {}, "m", 30)
    assert resp.provider == "ollama"


@pytest.mark.smoke
async def test_call_ollama_stamps_provider_on_timeout():
    fake_client = AsyncMock()
    fake_client.post.side_effect = httpx.TimeoutException("boom")
    with patch.object(model_router, "_get_client", return_value=fake_client):
        resp = await model_router._call_ollama("/api/generate", {}, "m", 5)
    assert resp.provider == "ollama"


@pytest.mark.smoke
async def test_call_ollama_stamps_provider_on_unexpected_exception():
    fake_client = AsyncMock()
    fake_client.post.side_effect = RuntimeError("kaboom")
    with patch.object(model_router, "_get_client", return_value=fake_client):
        resp = await model_router._call_ollama("/api/generate", {}, "m", 5)
    assert resp.provider == "ollama"


@pytest.mark.smoke
async def test_dispatch_with_retry_initial_response_carries_provider():
    """If every attempt errors before _call_ollama returns, the synthetic
    'no attempt' starter must still carry provider='ollama' so downstream
    metric capture has a non-empty field."""
    async def always_fail(endpoint, payload, model, timeout):
        return model_router.ModelResponse(
            model=model, success=False, error="x", provider="ollama",
        )
    with patch.object(model_router, "_call_ollama", side_effect=always_fail):
        resp = await model_router._dispatch_with_retry(
            "/api/generate", {}, "same", fallback="same", max_retries=1,
        )
    assert resp.provider == "ollama"


# ---------------------------------------------------------------------------
# Sprint E.7 — role= dispatches through the provider abstraction.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_generate_role_routes_through_provider():
    """role= resolves to (model, provider) and dispatches through the
    provider's generate(); patching _call_ollama still intercepts because
    OllamaProvider delegates back into model_router."""
    fake = AsyncMock(return_value=model_router.ModelResponse(
        text="role-routed", model="m", success=True, provider="ollama",
    ))
    with patch.object(model_router, "_call_ollama", side_effect=fake):
        resp = await model_router.generate("hi", role="model_general")
    assert resp.success is True
    assert resp.text == "role-routed"
    assert resp.provider == "ollama"


@pytest.mark.asyncio
async def test_chat_role_routes_through_provider():
    fake = AsyncMock(return_value=model_router.ModelResponse(
        text="ok", model="m", success=True, provider="ollama",
    ))
    with patch.object(model_router, "_call_ollama", side_effect=fake):
        resp = await model_router.chat(
            [{"role": "user", "content": "hi"}], role="model_verifier",
        )
    assert resp.success is True
    args, _ = fake.call_args
    assert args[0] == "/api/chat"


@pytest.mark.asyncio
async def test_embed_role_returns_list_of_vectors():
    embedding = [[0.1, 0.2, 0.3]]
    fake = AsyncMock(return_value=model_router.ModelResponse(
        model="m", success=True, provider="ollama",
        raw={"embeddings": embedding},
    ))
    with patch.object(model_router, "_call_ollama", side_effect=fake):
        result = await model_router.embed("hello", role="model_embedder_pipeline")
    assert result == embedding
    args, _ = fake.call_args
    assert args[0] == "/api/embed"


@pytest.mark.asyncio
async def test_embed_role_path_records_cost():
    """J.3.d — role-path embedding must call _record_call so cost rollups
    don't silently lose embedding spend on paid providers (OpenAI).
    Tokens are estimated from input char count since LLMProvider.embed
    returns just vectors (no usage info)."""
    from app.providers.base import ModelResponse, LLMProvider

    captured: list = []

    async def fake_record(resp):
        captured.append(resp)
        return resp

    # Stub provider whose embed() returns a fixed vector, exposing only
    # what the role-path needs: model + name + embed coro.
    class _StubProvider:
        name = "openai"
        async def embed(self, model, texts):
            return [[0.1] * 8 for _ in texts]

    fake_resolve = MagicMock(return_value=("text-embedding-3-small", _StubProvider()))

    with patch.object(model_router, "_record_call", side_effect=fake_record), \
         patch.object(model_router, "_resolve_role", fake_resolve):
        result = await model_router.embed(
            ["hello world", "second input"],
            role="model_embedder_pipeline",
        )

    assert len(result) == 2
    assert len(captured) == 1
    synth: ModelResponse = captured[0]
    assert synth.provider == "openai"
    assert synth.model == "text-embedding-3-small"
    assert synth.success is True
    # 11 + 12 = 23 chars total; 23 // 4 = 5 estimated tokens.
    assert synth.tokens_prompt == 5
    assert synth.tokens_completion == 0
    # Latency was measured (positive int, may be 0 on very fast paths).
    assert synth.total_duration_ms >= 0


@pytest.mark.asyncio
async def test_embed_role_path_records_failure_when_provider_returns_empty():
    """When provider.embed returns [] (auth fail / outage), the recorded
    call must have success=False so cost rollups distinguish failed
    spend from successful spend."""
    from app.providers.base import ModelResponse

    captured: list = []

    async def fake_record(resp):
        captured.append(resp)
        return resp

    class _FailingProvider:
        name = "openai"
        async def embed(self, model, texts):
            return []  # provider's documented failure mode

    fake_resolve = MagicMock(return_value=("text-embedding-3-small", _FailingProvider()))

    with patch.object(model_router, "_record_call", side_effect=fake_record), \
         patch.object(model_router, "_resolve_role", fake_resolve):
        result = await model_router.embed("x", role="model_embedder_pipeline")

    assert result == []
    assert len(captured) == 1
    assert captured[0].success is False
    assert captured[0].provider == "openai"


@pytest.mark.asyncio
async def test_classify_default_routes_through_router_role():
    """classify() with no args must route through model_router role —
    preserves prior default of using settings.model_router but now via
    the provider seam."""
    from app.config import settings
    captured: dict = {}

    async def fake(endpoint, payload, model, timeout):
        captured["model"] = model
        captured["endpoint"] = endpoint
        return model_router.ModelResponse(
            text="cls", model=model, success=True, provider="ollama",
        )
    with patch.object(model_router, "_call_ollama", side_effect=fake):
        resp = await model_router.classify("classify this")
    assert resp.success is True
    assert captured["model"] == settings.model_router
    assert captured["endpoint"] == "/api/generate"


@pytest.mark.asyncio
async def test_role_and_model_together_raises():
    with pytest.raises(ValueError, match="not both"):
        await model_router.generate("p", model="x", role="model_general")
    with pytest.raises(ValueError, match="not both"):
        await model_router.chat(
            [{"role": "user", "content": "x"}], model="x", role="model_general",
        )
    with pytest.raises(ValueError, match="not both"):
        await model_router.embed("x", model="m", role="model_embedder_pipeline")


@pytest.mark.asyncio
async def test_role_with_overrides_resolves_model_and_provider():
    """overrides dict feeds both get_model() and provider_for_role()."""
    fake = AsyncMock(return_value=model_router.ModelResponse(
        text="ok", model="custom-tag", success=True, provider="ollama",
    ))
    with patch.object(model_router, "_call_ollama", side_effect=fake):
        await model_router.generate(
            "hi",
            role="model_general",
            overrides={"model_general": "custom-tag",
                       "model_general_provider": "ollama"},
        )
    args, _ = fake.call_args
    assert args[2] == "custom-tag"


@pytest.mark.asyncio
async def test_legacy_model_arg_still_works():
    """Existing callers passing model=... must keep working unchanged."""
    fake = AsyncMock(return_value=model_router.ModelResponse(
        text="legacy", model="qwen", success=True, provider="ollama",
    ))
    with patch.object(model_router, "_call_ollama", side_effect=fake):
        resp = await model_router.generate("p", model="qwen")
    assert resp.text == "legacy"
    args, _ = fake.call_args
    assert args[2] == "qwen"


# ---------------------------------------------------------------------------
# Sprint G.1 — provider-aware error enrichment
# ---------------------------------------------------------------------------
def _err_resp(error: str, provider: str = "openai") -> "model_router.ModelResponse":
    return model_router.ModelResponse(
        model="gpt-4o-mini", success=False, error=error, provider=provider,
    )


@pytest.mark.smoke
def test_format_provider_error_401_openai_includes_rotation_hint():
    out = model_router._format_provider_error(
        _err_resp("HTTP 401: Incorrect API key"), "model_general",
    )
    assert "[role=model_general provider=openai]" in out
    assert "HTTP 401: Incorrect API key" in out
    assert "OPENAI_API_KEY" in out
    assert "make doctor" in out


@pytest.mark.smoke
def test_format_provider_error_401_ollama_does_not_suggest_key_rotation():
    """Ollama doesn't use auth — a 401 means the proxy/base URL is misconfigured,
    not a missing key. Hint must reflect that."""
    out = model_router._format_provider_error(
        _err_resp("HTTP 401: Unauthorized", provider="ollama"), "model_general",
    )
    assert "OLLAMA_BASE_URL" in out
    assert "rotate" not in out.lower() or "doesn't use auth" in out


@pytest.mark.smoke
def test_format_provider_error_404_model_not_found_names_setting():
    out = model_router._format_provider_error(
        _err_resp("HTTP 404: model `gpt-9` not found"), "model_general",
    )
    assert "MODEL_GENERAL" in out
    assert "404" in out


@pytest.mark.smoke
def test_format_provider_error_429_suggests_provider_swap():
    out = model_router._format_provider_error(
        _err_resp("HTTP 429: rate_limit_exceeded"), "model_verifier",
    )
    assert "MODEL_VERIFIER_PROVIDER" in out
    assert "rate-limit" in out.lower() or "quota" in out.lower()


@pytest.mark.smoke
def test_format_provider_error_timeout_openai_names_openai_timeout():
    out = model_router._format_provider_error(
        _err_resp("Timeout after 600s", provider="openai"), "model_general",
    )
    assert "OPENAI_TIMEOUT" in out


@pytest.mark.smoke
def test_format_provider_error_timeout_ollama_names_cloud_or_local_timeout():
    out = model_router._format_provider_error(
        _err_resp("Timeout after 1800s", provider="ollama"), "model_general",
    )
    assert "CLOUD_TIMEOUT" in out
    assert "LOCAL_TIMEOUT" in out


@pytest.mark.smoke
def test_format_provider_error_unknown_pattern_still_has_prefix():
    """Even unmatched errors must carry the role/provider prefix so the
    user knows which call failed."""
    out = model_router._format_provider_error(
        _err_resp("something weird went wrong"), "model_coder",
    )
    assert "[role=model_coder provider=openai]" in out
    assert "something weird" in out


@pytest.mark.smoke
def test_format_provider_error_handles_empty_error():
    """Defensive: a None/empty resp.error must not crash; fallback to
    'unknown error' so the prefix and hint pipeline still renders."""
    resp = model_router.ModelResponse(
        model="m", success=False, error=None, provider="openai",
    )
    out = model_router._format_provider_error(resp, "model_general")
    assert "[role=model_general provider=openai]" in out
    assert "unknown error" in out


@pytest.mark.asyncio
async def test_generate_role_path_enriches_error_on_failure():
    """End-to-end: when role= is set and the provider returns success=False,
    model_router.generate must return a response whose .error is enriched."""
    fake = AsyncMock(return_value=model_router.ModelResponse(
        model="m", success=False, error="HTTP 401: invalid api key",
        provider="ollama",
    ))
    with patch.object(model_router, "_call_ollama", side_effect=fake):
        resp = await model_router.generate("hi", role="model_general")
    assert resp.success is False
    assert "[role=model_general provider=ollama]" in resp.error
    assert "HTTP 401: invalid api key" in resp.error


@pytest.mark.asyncio
async def test_chat_role_path_enriches_error_on_failure():
    fake = AsyncMock(return_value=model_router.ModelResponse(
        model="m", success=False, error="Timeout after 300s",
        provider="ollama",
    ))
    with patch.object(model_router, "_call_ollama", side_effect=fake):
        resp = await model_router.chat(
            [{"role": "user", "content": "x"}], role="model_verifier",
        )
    assert resp.success is False
    assert "[role=model_verifier provider=ollama]" in resp.error
    # Ollama timeout hint mentions both timeout settings since the router
    # picks based on cloud-vs-local at dispatch time.
    assert "CLOUD_TIMEOUT" in resp.error
    assert "LOCAL_TIMEOUT" in resp.error


@pytest.mark.asyncio
async def test_legacy_model_path_does_not_enrich_error():
    """Legacy model= path has no role context, so enrichment must NOT fire —
    the raw upstream error stays as-is for backwards compatibility with
    existing log parsers and tests."""
    fake = AsyncMock(return_value=model_router.ModelResponse(
        model="qwen", success=False, error="HTTP 500: oops", provider="ollama",
    ))
    with patch.object(model_router, "_call_ollama", side_effect=fake):
        resp = await model_router.generate("p", model="qwen")
    assert resp.error == "HTTP 500: oops"
    assert "[role=" not in resp.error


@pytest.mark.asyncio
async def test_role_path_does_not_enrich_on_success():
    """Successful responses must NOT be touched — only failures get the
    enrichment so users don't see a confusing prefix on every reply."""
    ok = model_router.ModelResponse(
        text="hi", model="m", success=True, provider="ollama",
    )
    fake = AsyncMock(return_value=ok)
    with patch.object(model_router, "_call_ollama", side_effect=fake):
        resp = await model_router.generate("p", role="model_general")
    assert resp.success is True
    assert resp.error is None
    assert resp.text == "hi"


# ---------------------------------------------------------------------------
# §17.163 — _record_call contract: telemetry NEVER breaks the LLM call path
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_record_call_returns_resp_unchanged_on_success():
    """Happy path — _record_call wraps record_llm_call and returns the resp."""
    resp = model_router.ModelResponse(
        text="hi", model="m", success=True, provider="ollama",
    )
    fake_record = AsyncMock(return_value=None)
    await model_router.drain_telemetry()              # rows earlier tests queued are not this test's
    with patch("app.utils.cost_tracking.record_llm_call", new=fake_record):
        out = await model_router._record_call(resp)
        await model_router.drain_telemetry()          # §17.2564 — the row is written by the telemetry writer
    assert out is resp
    fake_record.assert_awaited_once_with(resp, accrue=False)


@pytest.mark.asyncio
async def test_record_call_swallows_unexpected_exception_and_logs(caplog):
    """If record_llm_call raises despite its no-raise contract, _record_call
    must log the contract violation AND return the resp unchanged. The
    LLM call path must never break on a telemetry bug."""
    resp = model_router.ModelResponse(
        text="hi", model="m", success=True, provider="ollama",
    )
    fake_record = AsyncMock(side_effect=RuntimeError("contract violation"))
    with patch("app.utils.cost_tracking.record_llm_call", new=fake_record), \
         caplog.at_level("ERROR", logger="scaffold.router"):
        out = await model_router._record_call(resp)
        await model_router.drain_telemetry()          # §17.2564
    assert out is resp
    assert any(
        "record_call_unexpected_escape" in r.message
        for r in caplog.records
    ), "contract violation should produce a logger.exception line"


@pytest.mark.asyncio
async def test_record_call_swallows_import_error_and_logs(caplog):
    """If cost_tracking can't be imported (deployment / refactor breakage),
    _record_call logs a distinct WARNING and returns the resp. The two
    failure modes (missing module vs. contract violation) emit different
    log keys so the operator can disambiguate."""
    resp = model_router.ModelResponse(
        text="hi", model="m", success=True, provider="ollama",
    )
    import builtins
    real_import = builtins.__import__

    def _raising_import(name, *args, **kwargs):
        if name == "app.utils.cost_tracking":
            raise ImportError("module gone")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=_raising_import), \
         caplog.at_level("WARNING", logger="scaffold.router"):
        out = await model_router._record_call(resp)
        await model_router.drain_telemetry()          # §17.2564
    assert out is resp
    assert any(
        "record_call_import_failed" in r.message
        for r in caplog.records
    ), "missing cost_tracking should produce a distinct WARNING"


# ── §17.493: stream_chat (role-routed streaming) ────────────────────────────


@pytest.mark.asyncio
async def test_stream_chat_role_delegates_to_provider():
    """stream_chat resolves role→provider and yields the provider's deltas."""
    async def _provider_stream(model, messages, *, temperature, max_tokens):
        assert model == "resolved-model"
        for c in ["alpha ", "beta"]:
            yield c

    fake_provider = SimpleNamespace(stream_chat=_provider_stream)
    with patch.object(model_router, "_resolve_role",
                      return_value=("resolved-model", fake_provider)):
        out = [c async for c in model_router.stream_chat(
            [{"role": "user", "content": "x"}], role="model_general",
            temperature=0.3, max_tokens=8192)]
    assert out == ["alpha ", "beta"]


@pytest.mark.asyncio
async def test_stream_chat_rejects_role_and_model_together():
    with pytest.raises(ValueError):
        async for _ in model_router.stream_chat(
            [{"role": "user", "content": "x"}], role="model_general", model="m"):
            pass


# ---------------------------------------------------------------------------
# §17.606 — classify() uses a generous budget + empty-guard (thinking model)
# ---------------------------------------------------------------------------
@pytest.mark.smoke
async def test_classify_uses_generous_budget_not_256(monkeypatch):
    """model_router defaults to a thinking model; the old max_tokens=256 was
    consumed by reasoning → empty content with no retry. classify now routes
    through generate_until_nonempty with a generous budget."""
    from app.providers.base import ModelResponse
    captured = {}

    async def _fake_generate(prompt, model=None, **kwargs):
        captured["max_tokens"] = kwargs.get("max_tokens")
        captured["role"] = kwargs.get("role")
        return ModelResponse(model="m", success=True, text="label", provider="ollama")

    monkeypatch.setattr(model_router, "generate", _fake_generate)
    resp = await model_router.classify("classify this text")
    assert resp.success and resp.text == "label"
    assert captured["max_tokens"] and captured["max_tokens"] > 256
    assert captured["role"] == "model_router"
