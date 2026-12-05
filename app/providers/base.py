"""Provider abstraction for LLM backends.

Each backend (Ollama, OpenAI, Anthropic, HuggingFace, …) implements
``LLMProvider`` so per-role config can pick a backend without changing
call sites in the orchestrator.

Public surface stays in ``app/model_router.py`` — those callers receive
``ModelResponse`` regardless of provider.
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

logger = logging.getLogger("scaffold.providers")


# ---------------------------------------------------------------------------
# Capability errors — providers raise these instead of silently returning
# empty/None results so the dispatcher can surface a clear failure to the
# orchestrator and the user.
# ---------------------------------------------------------------------------


class ProviderError(Exception):
    """Base provider error."""


class ProviderCapabilityError(ProviderError):
    """Raised when a role is bound to a provider that lacks the capability.

    Example: Anthropic does not expose an embeddings endpoint; assigning the
    embedder role to AnthropicProvider raises this at boot.
    """


class ProviderUnavailableError(ProviderError):
    """Raised when a provider is reachable but returns a non-recoverable error
    (auth, rate-limit exceeded, model not found)."""


class ProviderTimeoutError(ProviderError):
    """Raised when a provider call exceeds the configured timeout."""


# ---------------------------------------------------------------------------
# Tool-call types (Sprint I.2) — provider-agnostic shapes the dispatcher
# can hand to any backend that supports native function calling.
# ---------------------------------------------------------------------------


@dataclass
class Tool:
    """Provider-agnostic tool / function definition.

    ``input_schema`` is a JSON Schema dict (the same shape both OpenAI and
    Anthropic accept directly). Example::

        Tool(
            name="search_web",
            description="Search the web for recent results",
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        )
    """

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class ToolCall:
    """A single tool invocation emitted by the model.

    ``id`` is the provider's tool-call identifier — used for the multi-turn
    pattern where the caller sends back a ``tool`` message keyed by id.
    Ollama doesn't emit ids; the provider synthesizes ``tool_<index>``.
    """

    id: str
    name: str
    arguments: dict[str, Any]


# ---------------------------------------------------------------------------
# Unified response shape — preserved verbatim from the original
# model_router.ModelResponse so callers don't change. Providers populate
# whatever fields they have access to; missing fields stay None.
# ---------------------------------------------------------------------------


@dataclass
class ModelResponse:
    """Provider-agnostic response container."""

    text: str = ""
    model: str = ""
    success: bool = True
    error: str | None = None
    ttft_ms: int | None = None
    total_duration_ms: int = 0
    tokens_prompt: int | None = None
    tokens_completion: int | None = None
    tokens_per_sec: float | None = None
    retries: int = 0
    fallback_used: bool = False
    provider: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    # Sprint I.2: populated by ``LLMProvider.tool_call()`` when the model
    # invoked one or more tools. Empty list otherwise — chat_completion()
    # never sets this even if the upstream response included tool_calls.
    tool_calls: list[ToolCall] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Capability flags — declared as class attributes so the dispatcher can
# validate role assignments before issuing a call.
# ---------------------------------------------------------------------------


class LLMProvider(ABC):
    """Abstract LLM backend.

    Subclasses set the ``name`` and ``supports_*`` attributes and implement
    the required async methods. Dispatcher reads ``supports_*`` to decide
    whether a (role, provider) binding is legal at boot time.
    """

    # Identifier matching ``MODEL_*_PROVIDER`` settings ("ollama", "openai", ...).
    name: str = ""

    # Default capabilities. Overridden in subclasses.
    supports_chat: bool = True
    supports_embeddings: bool = False
    supports_streaming: bool = True
    supports_native_tools: bool = False
    # §17.773 — does this backend ENFORCE a JSON Schema passed via
    # ``response_schema`` (grammar-constrained decoding), such that the model is
    # guaranteed to emit schema-valid JSON? True for OpenAI/Anthropic (server-side
    # structured outputs). False for Ollama: the ``format`` param is API-accepted
    # but the *cloud-proxied* models this engine uses silently ignore it (live
    # smoke, §17.773) — local Ollama honors it, so it's re-enabled per-deployment
    # via the ``structured_outputs_ollama_enabled`` valve rather than this static
    # flag. The model_router gate reads this so a provider-aware master valve
    # applies the constraint only where it actually bites.
    supports_structured_outputs: bool = False
    # §17.2155 — the methods that already run their own retry/backoff (and
    # fallback). ``model_router._retry_provider_call`` calls these once
    # instead of wrapping them in a second retry cascade. Empty = the router
    # owns the retries for every method.
    retries_internally: frozenset[str] = frozenset()

    # ------------------------------------------------------------------
    # Required async methods
    # ------------------------------------------------------------------

    @abstractmethod
    async def chat_completion(
        self,
        model: str,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        timeout: int = 600,
        **opts: Any,
    ) -> ModelResponse:
        """One-shot chat completion. Returns ``ModelResponse``.

        ``messages`` follows the OpenAI shape: ``[{"role": "user|system|
        assistant", "content": "..."}, ...]``. Providers translate to
        their native shape internally.
        """
        ...

    async def generate(
        self,
        model: str,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        timeout: int = 600,
        **opts: Any,
    ) -> ModelResponse:
        """Single-prompt completion.

        Default builds an OpenAI-shape messages array and delegates to
        ``chat_completion``. Providers with a more efficient native
        completion endpoint (e.g. Ollama's ``/api/generate``) may override.
        """
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return await self.chat_completion(
            model, messages,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            **opts,
        )

    async def embed(
        self,
        model: str,
        texts: list[str],
        *,
        timeout: int = 120,
    ) -> list[list[float]]:
        """Return one embedding vector per input text.

        Default implementation raises ``ProviderCapabilityError`` —
        providers that support embeddings override this.
        """
        raise ProviderCapabilityError(
            f"{self.name} provider does not support embeddings"
        )

    async def stream_chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        timeout: int = 600,
        stop_info: dict | None = None,
        **opts: Any,
    ) -> AsyncIterator[str]:
        """Yield chunks of generated text as they arrive.

        §17.1986b — ``stop_info``: a dict the provider fills, when the stream ends, with the stop reason its
        final frame carries (``done_reason`` and ``eval_count``, under Ollama's own names), so a caller can tell a
        stream that stopped at its token limit from one that ended. The yielded chunks stay content-only.

        Default implementation raises ``ProviderCapabilityError`` —
        providers that support streaming override this.
        """
        if self is not None:  # always true at runtime — §17.1141: vulture cannot see it,
            raise ProviderCapabilityError(  # so the yield below is not "unreachable code"
                f"{self.name} provider does not support streaming"
            )
        # The yield keeps this an async generator (the abstract default has the
        # right call signature for `async for`); it never executes.
        yield ""  # pragma: no cover

    async def tool_call(
        self,
        model: str,
        messages: list[dict[str, str]],
        tools: list[Tool],
        *,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        timeout: int = 600,
        tool_choice: str = "auto",
        **opts: Any,
    ) -> ModelResponse:
        """Chat completion with native tool/function-calling.

        ``tools`` is the list the model can invoke. Each ``Tool`` carries
        a JSON Schema that constrains the arguments the model is allowed
        to emit — far more reliable than coaxing JSON through prompt
        templates.

        ``tool_choice`` controls model behavior:

        - ``"auto"`` (default) — model decides whether to call a tool.
        - ``"none"`` — model must respond with text only.
        - ``"required"`` — model must invoke at least one tool.
        - ``"<tool_name>"`` — model must invoke the specified tool.

        Returns a :class:`ModelResponse` whose ``tool_calls`` is populated
        when the model invoked tools (``text`` may be empty in that case)
        or whose ``text`` is set when the model returned a normal reply.
        Some providers emit both — callers should check ``tool_calls``
        first for control-flow decisions.

        Default implementation raises ``ProviderCapabilityError`` —
        providers that support native tools override this.
        """
        raise ProviderCapabilityError(
            f"{self.name} provider does not support native tool calls"
        )

    @abstractmethod
    async def list_models(self) -> list[str]:
        """Return the list of model identifiers this provider can serve."""
        ...

    async def health_check(self) -> dict[str, Any]:
        """Lightweight reachability probe.

        Default implementation tries ``list_models`` and reports the
        round-trip time. Providers may override with a cheaper probe.
        """
        import time as _time
        start = _time.monotonic()
        try:
            models = await self.list_models()
            elapsed_ms = int((_time.monotonic() - start) * 1000)
            return {
                "provider": self.name,
                "status": "up",
                "latency_ms": elapsed_ms,
                "models_available": len(models),
            }
        except Exception as exc:
            elapsed_ms = int((_time.monotonic() - start) * 1000)
            return {
                "provider": self.name,
                "status": "down",
                "latency_ms": elapsed_ms,
                "error": str(exc)[:200],
            }
