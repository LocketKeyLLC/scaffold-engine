"""Provider registry.

Exposes ``get_provider(name)`` and ``provider_for_role(role, overrides)``
to the rest of the orchestrator. Concrete providers register themselves
on import so adding a new backend is a one-line ``register()`` call.
"""
from __future__ import annotations

import logging
from typing import Type

from app.providers.base import (
    LLMProvider,
    ModelResponse,
    ProviderCapabilityError,
    ProviderError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)

logger = logging.getLogger("scaffold.providers.registry")

__all__ = [
    "LLMProvider",
    "ModelResponse",
    "ProviderError",
    "ProviderCapabilityError",
    "ProviderUnavailableError",
    "ProviderTimeoutError",
    "register",
    "get_provider",
    "provider_for_role",
    "available_providers",
]


# ---------------------------------------------------------------------------
# Registry storage — populated by import-time register() calls in each
# concrete provider module.
# ---------------------------------------------------------------------------

_PROVIDERS: dict[str, LLMProvider] = {}


def register(name: str, provider: LLMProvider) -> None:
    """Register a singleton provider instance under ``name``.

    Re-registration (same name, new instance) replaces the old singleton —
    useful for tests that swap in a mock without restarting the process.
    """
    if not name:
        raise ValueError("provider name must be non-empty")
    _PROVIDERS[name] = provider
    logger.info("provider_registered: name=%s class=%s", name, type(provider).__name__)


def get_provider(name: str) -> LLMProvider:
    """Return the registered provider singleton for ``name``.

    Raises ``ProviderError`` if no provider is registered under that name.
    """
    p = _PROVIDERS.get(name)
    if p is None:
        raise ProviderError(
            f"unknown provider {name!r}; registered: {sorted(_PROVIDERS.keys())}"
        )
    return p


# ---------------------------------------------------------------------------
# §17.2163 — a connection the operator switched OFF (Settings → Connections,
# ``enabled=False``) is honoured at dispatch. The flag was stored and listed but
# never read, so a disabled provider kept serving (and billing) every role
# routed to it. ``provider_connections`` keeps this set in step with the table.
# ---------------------------------------------------------------------------

_DISABLED: set[str] = set()


def set_provider_enabled(name: str, enabled: bool) -> None:
    """Record whether the operator's connection for ``name`` is enabled."""
    if enabled:
        _DISABLED.discard(name)
    else:
        _DISABLED.add(name)


def is_provider_disabled(name: str) -> bool:
    return name in _DISABLED


class DisabledProvider:
    """Stands in for a provider the operator disabled: every call fails with a
    message naming the switch, once (no retry cascade: it is declared as owning
    its retries), instead of reaching the backend."""

    def __init__(self, inner: LLMProvider) -> None:
        self._inner = inner
        self.name = inner.name
        self.supports_chat = inner.supports_chat
        self.supports_embeddings = inner.supports_embeddings
        self.supports_streaming = inner.supports_streaming
        self.supports_native_tools = inner.supports_native_tools
        self.supports_structured_outputs = inner.supports_structured_outputs
        self.retries_internally = frozenset({"generate", "chat_completion", "tool_call"})

    def _why(self) -> str:
        return (f"provider {self.name!r} is disabled in Settings -> Connections; "
                f"enable it or route the role to another provider")

    def _failed(self, model: str) -> ModelResponse:
        return ModelResponse(model=model, success=False, error=self._why(), provider=self.name)

    async def chat_completion(self, model, messages, **_kw) -> ModelResponse:
        return self._failed(model)

    async def generate(self, model, prompt, **_kw) -> ModelResponse:
        return self._failed(model)

    async def tool_call(self, model, messages, tools, **_kw) -> ModelResponse:
        return self._failed(model)

    async def embed(self, model, texts, **_kw):
        raise ProviderUnavailableError(self._why())

    async def stream_chat(self, model, messages, **_kw):
        for _never in ():           # makes this an async generator that yields nothing
            yield _never
        raise ProviderUnavailableError(self._why())

    async def list_models(self) -> list[str]:
        return []

    async def health_check(self) -> dict:
        return {"ok": False, "provider": self.name, "error": self._why()}


def available_providers() -> list[str]:
    """List all registered provider names."""
    return sorted(_PROVIDERS.keys())


def provider_for_role(role: str, overrides: dict | None = None) -> LLMProvider:
    """Resolve which provider serves a given model role.

    Precedence:
      1. ``overrides[f"{role}_provider"]`` — request-time override.
      2. ``settings.{role}_provider`` — env var / stored override (§17.900).
      3. ``settings.model_default_provider`` — the global default (§17.900),
         itself defaulting to "ollama".

    The returned provider is validated against the role's capability
    requirements: embedder roles require ``supports_embeddings``;
    other roles require ``supports_chat``. Mismatches raise
    ``ProviderCapabilityError`` so misconfiguration fails fast at boot
    rather than silently mid-pipeline.
    """
    from app.config import role_provider_name

    # §17.900 / §17.2157 — the one shared resolution (override → role setting →
    # global default → ollama); the role settings default to None so the global
    # default is actually reached.
    name = role_provider_name(role, overrides)

    provider = get_provider(name)

    # Capability gate: embedder role demands embeddings support.
    if role == "model_embedder_pipeline" and not provider.supports_embeddings:
        raise ProviderCapabilityError(
            f"role {role!r} requires embeddings support; provider "
            f"{name!r} does not. Pick one of: "
            f"{[n for n in available_providers() if get_provider(n).supports_embeddings]}"
        )
    # Reranker is its own world — handled outside the provider system.
    if role != "model_reranker" and not provider.supports_chat:
        raise ProviderCapabilityError(
            f"role {role!r} requires chat support; provider {name!r} does not"
        )
    if name in _DISABLED:
        return DisabledProvider(provider)  # type: ignore[return-value]  # §17.2163
    return provider


# ---------------------------------------------------------------------------
# Eager import of bundled providers — each module runs ``register()`` at
# import time. Adding a new provider: create the module, call ``register``,
# add a one-line import here.
# ---------------------------------------------------------------------------


def _autoload() -> None:
    """Import bundled provider modules so they self-register.

    Wrapped in a function (not import-time) so test fixtures can swap the
    registry without picking up partial state.
    """
    # Each import has a side effect: ``register("name", instance)``.
    # Failures are isolated — if (e.g.) ``cohere`` SDK isn't installed,
    # only that provider is unregistered; the rest still work.
    for mod in (
        "app.providers.ollama",
        "app.providers.openai",
        "app.providers.anthropic",
        # §17.900 — imported AFTER openai: HuggingFaceProvider subclasses it.
        "app.providers.huggingface",
        "app.providers.stub",  # §17.1061 — canned provider for load / offline lanes
    ):
        try:
            __import__(mod)
        except Exception as exc:
            logger.warning("provider_autoload_failed: module=%s error=%s", mod, exc)


_autoload()
