"""
Shared HTTP clients with connection pooling.

Clients are eager-initialized via init_clients() at app startup (lifespan).
close_clients() is called at shutdown. get_* helpers assert the client exists
and raise if called before init or after close — no lazy creation path.
"""
import httpx
import logging

from app.config import mask_url_credentials, settings

logger = logging.getLogger(__name__)

_clients: dict[str, httpx.AsyncClient] = {}


def _get_or_create(name: str, factory) -> httpx.AsyncClient:
    """Return existing client by name, else build via factory() and store."""
    existing = _clients.get(name)
    if existing is not None and not existing.is_closed:
        return existing
    client = factory()
    _clients[name] = client
    return client


def _build_searxng() -> httpx.AsyncClient:
    from app.utils.web_search_supplement import SupplementedSearchTransport
    limits = httpx.Limits(
        max_connections=10,
        max_keepalive_connections=5,
        keepalive_expiry=30,
    )
    client = httpx.AsyncClient(
        base_url=settings.searxng_url,
        timeout=30.0,
        follow_redirects=True,
        # §17.1438 — a thin SearXNG answer is supplemented by an API-keyed backend (no key → pass-through).
        transport=SupplementedSearchTransport(httpx.AsyncHTTPTransport(limits=limits)),
    )
    logger.info("SearXNG client initialized: %s", mask_url_credentials(settings.searxng_url))
    return client


def _build_github() -> httpx.AsyncClient:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "scaffold-engine",
    }
    gh_token = settings.github_token.get_secret_value()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"
    client = httpx.AsyncClient(
        base_url=settings.github_api_base,
        timeout=float(settings.github_timeout),
        headers=headers,
        follow_redirects=True,
        limits=httpx.Limits(
            max_connections=10,
            max_keepalive_connections=5,
            keepalive_expiry=30,
        ),
    )
    token_status = "authenticated" if gh_token else "unauthenticated (60/hr limit)"
    logger.info("GitHub client initialized: %s (%s)", settings.github_api_base, token_status)
    return client


def _build_huggingface() -> httpx.AsyncClient:
    headers = {
        "Accept": "application/json",
        "User-Agent": "scaffold-engine",
    }
    hf_token = settings.huggingface_token.get_secret_value()
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"
    client = httpx.AsyncClient(
        base_url=settings.huggingface_api_base,
        timeout=float(settings.huggingface_timeout),
        headers=headers,
        follow_redirects=True,
        limits=httpx.Limits(
            max_connections=10,
            max_keepalive_connections=5,
            keepalive_expiry=30,
        ),
    )
    token_status = "authenticated" if hf_token else "unauthenticated"
    logger.info("HuggingFace client initialized: %s (%s)", settings.huggingface_api_base, token_status)
    return client


def _build_generic() -> httpx.AsyncClient:
    # Generic client fans out to arbitrary OpenAPI hosts during /research;
    # raise pool ceiling well above per-host clients.
    # §17.2152 — this is the client that fetches URLs a token-holder chose
    # (research url/topic/openapi/verify, forum + HF docs), so its connection
    # pool is pinned: every TCP connect resolves the host, refuses unless every
    # address is public, and connects to a checked address
    # (safe_fetch.GuardedNetworkBackend) — a redirect httpx follows on its own
    # (API calls in forum_ingest) still cannot connect to a private address.
    # URL fetches go through safe_fetch.bounded_fetch, which passes
    # follow_redirects=False and checks each hop before requesting it.
    # Operator-configured private targets (the alert webhook) use _build_webhook.
    from app.utils.safe_fetch import guard_transport
    limits = httpx.Limits(
        max_connections=50,
        max_keepalive_connections=20,
        keepalive_expiry=30,
    )
    client = httpx.AsyncClient(
        timeout=30.0,
        follow_redirects=True,
        headers={"User-Agent": "scaffold-engine"},
        limits=limits,
        transport=guard_transport(httpx.AsyncHTTPTransport(limits=limits)),
    )
    logger.info("Generic HTTP client initialized (max_connections=50, outbound-guarded)")
    return client


def _build_webhook() -> httpx.AsyncClient:
    # §17.2152 — the alert webhook is operator-configured and commonly a LAN
    # receiver (ntfy, Matrix hookshot), which the guarded generic client refuses.
    client = httpx.AsyncClient(
        timeout=30.0,
        follow_redirects=True,
        headers={"User-Agent": "scaffold-engine"},
        limits=httpx.Limits(max_connections=5, max_keepalive_connections=2, keepalive_expiry=30),
    )
    logger.info("Webhook HTTP client initialized")
    return client


def _build_ollama() -> httpx.AsyncClient:
    # Ollama dispatch: per-call timeout overrides the client default
    # (model_router selects cloud_timeout vs local_timeout per request),
    # so we set the client default to local_timeout as a safety net for
    # any caller that forgets to pass an explicit timeout.
    client = httpx.AsyncClient(
        base_url=settings.ollama_base_url,
        timeout=float(settings.local_timeout),
        limits=httpx.Limits(
            max_connections=20,
            max_keepalive_connections=10,
            keepalive_expiry=30,
        ),
    )
    logger.info("Ollama client initialized: %s", settings.ollama_base_url)
    return client


def _build_ngspice() -> httpx.AsyncClient:
    # §17.140 — ngspice sidecar client. The sidecar enforces a per-run
    # timeout that caps the ngspice subprocess; this client's read
    # timeout is a safety net that must be strictly larger so the
    # sidecar gets the chance to return its own timed_out=True response
    # instead of httpx raising ReadTimeout under it.
    client = httpx.AsyncClient(
        base_url=settings.ngspice_url,
        timeout=settings.ngspice_http_timeout_s,
        limits=httpx.Limits(
            max_connections=4,
            max_keepalive_connections=2,
            keepalive_expiry=30,
        ),
    )
    logger.info("ngspice client initialized: %s", settings.ngspice_url)
    return client


def _build_verilator() -> httpx.AsyncClient:
    # §17.141 — Verilator sidecar client. Same safety-net rule as
    # ngspice; the client read-timeout (verilator_http_timeout_s) must
    # be strictly larger than the sidecar's (build + run) caps so the
    # sidecar's typed timed_out response always wins.
    client = httpx.AsyncClient(
        base_url=settings.verilator_url,
        timeout=settings.verilator_http_timeout_s,
        limits=httpx.Limits(
            max_connections=4,
            max_keepalive_connections=2,
            keepalive_expiry=30,
        ),
    )
    logger.info("verilator client initialized: %s", settings.verilator_url)
    return client


def _build_symbiyosys() -> httpx.AsyncClient:
    # §17.142 — SymbiYosys sidecar client. Same safety-net rule.
    client = httpx.AsyncClient(
        base_url=settings.symbiyosys_url,
        timeout=settings.symbiyosys_http_timeout_s,
        limits=httpx.Limits(
            max_connections=4,
            max_keepalive_connections=2,
            keepalive_expiry=30,
        ),
    )
    logger.info("symbiyosys client initialized: %s", settings.symbiyosys_url)
    return client


def _build_openai() -> httpx.AsyncClient:
    """OpenAI-compatible client. ``openai_base_url`` defaults to api.openai.com
    but can point at any OpenAI-compatible endpoint (vLLM, LocalAI, Ollama in
    OpenAI-mode, etc.) — that's the value of using the OpenAI shape: one
    provider works against a wide ecosystem of servers.

    Auth header is added per-request inside the provider so a key rotation
    doesn't require rebuilding the client.
    """
    headers = {"User-Agent": "scaffold-engine"}
    if settings.openai_organization:
        headers["OpenAI-Organization"] = settings.openai_organization
    client = httpx.AsyncClient(
        base_url=settings.openai_base_url,
        timeout=float(settings.openai_timeout),
        headers=headers,
        follow_redirects=True,
        limits=httpx.Limits(
            max_connections=20,
            max_keepalive_connections=10,
            keepalive_expiry=30,
        ),
    )
    logger.info("OpenAI client initialized: %s", settings.openai_base_url)
    return client


def _build_anthropic() -> httpx.AsyncClient:
    """Anthropic-API client. Auth (``x-api-key``) and the
    ``anthropic-version`` header are added per-request by the provider
    so key rotation doesn't force a client rebuild and so we can adapt
    the version per call if needed.
    """
    client = httpx.AsyncClient(
        base_url=settings.anthropic_base_url,
        timeout=float(settings.anthropic_timeout),
        headers={"User-Agent": "scaffold-engine"},
        follow_redirects=True,
        limits=httpx.Limits(
            max_connections=20,
            max_keepalive_connections=10,
            keepalive_expiry=30,
        ),
    )
    logger.info("Anthropic client initialized: %s", settings.anthropic_base_url)
    return client


def _build_hf_inference() -> httpx.AsyncClient:
    """§17.900 — HuggingFace INFERENCE client (distinct from the `huggingface`
    client above, which talks to the Hub for ingest). HF's router speaks the
    OpenAI chat-completions dialect, so this is shaped like _build_openai; auth
    is added per-request by the provider.
    """
    client = httpx.AsyncClient(
        base_url=settings.huggingface_base_url,
        timeout=float(settings.huggingface_inference_timeout),
        headers={"User-Agent": "scaffold-engine"},
        follow_redirects=True,
        limits=httpx.Limits(
            max_connections=20,
            max_keepalive_connections=10,
            keepalive_expiry=30,
        ),
    )
    logger.info("HF inference client initialized: %s", settings.huggingface_base_url)
    return client


# §17.900 — a client's base_url and timeout are baked in at construction, so a
# connection edited at runtime (Settings → Connections) would keep hitting the
# OLD endpoint until the next restart — exactly the restart this feature exists
# to remove. `rebuild_client` closes and re-creates one client from the CURRENT
# settings; provider_connections calls it after every successful write.
_BUILDERS: dict = {}


def rebuild_client(name: str) -> None:
    """Close and re-create one shared client from current settings.

    Unknown names are a no-op (a provider with no dedicated client, e.g. one
    that rides the generic client). Never raises: a failed rebuild must not
    fail the connection write that triggered it — the old client stays usable
    and the next restart picks up the new URL.
    """
    factory = _BUILDERS.get(name)
    if factory is None:
        return
    # §17.2560 — build the new client FIRST and swap only on success (a failed factory used to leave no client at
    # all), and close the old one after a grace period that outlasts any call still running on it: an immediate
    # aclose() cut in-flight generations (up to the 1800 s local timeout) on every connection Save.
    try:
        new = factory()
    except Exception as exc:
        logger.warning("http_client_rebuild_failed name=%s err=%r (the old client stays)", name, exc)
        return
    old = _clients.get(name)
    _clients[name] = new
    logger.info("http_client_rebuilt name=%s", name)
    if old is not None and not old.is_closed:
        try:
            import asyncio
            loop = asyncio.get_running_loop()
            grace = float(getattr(settings, "local_timeout", 1800) or 1800) + 60.0
            loop.call_later(grace, lambda: loop.create_task(old.aclose()))
        except RuntimeError:      # §17.3290 — narrowed: no running loop is the one case meant here
            pass                  # no loop: dropping the reference is enough (keepalive_expiry reaps it)


def init_clients() -> None:
    """Eager-init all shared clients. Call once from app lifespan startup."""
    _BUILDERS.update({
        "openai": _build_openai,
        "anthropic": _build_anthropic,
        "ollama": _build_ollama,
        "hf_inference": _build_hf_inference,
    })
    _get_or_create("searxng", _build_searxng)
    _get_or_create("github", _build_github)
    _get_or_create("huggingface", _build_huggingface)
    _get_or_create("generic", _build_generic)
    _get_or_create("webhook", _build_webhook)
    _get_or_create("ollama", _build_ollama)
    _get_or_create("openai", _build_openai)
    _get_or_create("anthropic", _build_anthropic)
    _get_or_create("hf_inference", _build_hf_inference)
    _get_or_create("ngspice", _build_ngspice)
    _get_or_create("verilator", _build_verilator)
    _get_or_create("symbiyosys", _build_symbiyosys)


def get_searxng_client() -> httpx.AsyncClient:
    client = _clients.get("searxng")
    if client is None or client.is_closed:
        raise RuntimeError("SearXNG client not initialized; call init_clients() at startup")
    return client


def get_github_client() -> httpx.AsyncClient:
    client = _clients.get("github")
    if client is None or client.is_closed:
        raise RuntimeError("GitHub client not initialized; call init_clients() at startup")
    return client


def get_huggingface_client() -> httpx.AsyncClient:
    client = _clients.get("huggingface")
    if client is None or client.is_closed:
        raise RuntimeError("HuggingFace client not initialized; call init_clients() at startup")
    return client


def get_hf_inference_client() -> httpx.AsyncClient:
    """§17.900 — HF INFERENCE (not the Hub-ingest `huggingface` client)."""
    client = _clients.get("hf_inference")
    if client is None or client.is_closed:
        raise RuntimeError("HF inference client not initialized; call init_clients() at startup")
    return client


def get_generic_http_client() -> httpx.AsyncClient:
    client = _clients.get("generic")
    if client is None or client.is_closed:
        raise RuntimeError("Generic HTTP client not initialized; call init_clients() at startup")
    return client


def get_webhook_http_client() -> httpx.AsyncClient:
    client = _clients.get("webhook")
    if client is None or client.is_closed:
        raise RuntimeError("Webhook HTTP client not initialized; call init_clients() at startup")
    return client


def get_ollama_client() -> httpx.AsyncClient:
    client = _clients.get("ollama")
    if client is None or client.is_closed:
        raise RuntimeError("Ollama client not initialized; call init_clients() at startup")
    return client


def get_openai_client() -> httpx.AsyncClient:
    client = _clients.get("openai")
    if client is None or client.is_closed:
        raise RuntimeError("OpenAI client not initialized; call init_clients() at startup")
    return client


def get_anthropic_client() -> httpx.AsyncClient:
    client = _clients.get("anthropic")
    if client is None or client.is_closed:
        raise RuntimeError("Anthropic client not initialized; call init_clients() at startup")
    return client


def get_ngspice_client() -> httpx.AsyncClient:
    client = _clients.get("ngspice")
    if client is None or client.is_closed:
        raise RuntimeError("ngspice client not initialized; call init_clients() at startup")
    return client


def get_verilator_client() -> httpx.AsyncClient:
    client = _clients.get("verilator")
    if client is None or client.is_closed:
        raise RuntimeError("verilator client not initialized; call init_clients() at startup")
    return client


def get_symbiyosys_client() -> httpx.AsyncClient:
    client = _clients.get("symbiyosys")
    if client is None or client.is_closed:
        raise RuntimeError("symbiyosys client not initialized; call init_clients() at startup")
    return client


async def close_clients() -> None:
    """Shutdown hook — close each client under try/finally; globals reset unconditionally."""
    for name in list(_clients.keys()):
        client = _clients.get(name)
        try:
            if client is not None and not client.is_closed:
                await client.aclose()
                logger.info("%s client closed", name)
        except Exception:
            logger.exception("Error closing %s client", name)
        finally:
            _clients.pop(name, None)
