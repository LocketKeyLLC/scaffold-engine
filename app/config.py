"""Scaffold Engine configuration — loaded from environment variables."""
import logging
import re
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings

# §17.349 — provider-name allowlist. Matches the registered providers in
# app/providers/__init__.py (ollama + openai + Sprint §17.345's anthropic).
# Used as a Literal type on all model_<role>_provider fields so typos in
# .env fail at orchestrator boot (ValidationError) instead of mid-pipeline
# at first call (ProviderError). When a new provider is added, update
# this constant AND the registry _autoload tuple in providers/__init__.py.
# §17.900 — `huggingface` joins the allowlist: HF's Inference Router speaks the
# OpenAI chat-completions dialect, so the provider is a thin subclass of the
# OpenAI one with its own credentials/base URL. HF models DOWNLOADED as GGUF are
# a different path entirely — `ollama pull hf.co/<user>/<repo>` makes them
# ordinary Ollama tags, so they need no provider of their own.
ProviderName = Literal["ollama", "openai", "anthropic", "huggingface"]

_logger = logging.getLogger("scaffold.config")


# ---------------------------------------------------------------------------
# DAG validation enums (#101)
# ---------------------------------------------------------------------------
VALID_TASK_TYPES = frozenset({"research", "decision", "action", "validation", "output"})
VALID_STRATEGIES = frozenset({"sequential", "parallel", "hybrid", "conditional"})
VALID_TOOLS = frozenset({"LLM", "CodeGen", "SearXNG", "Milvus", "Shell", "MCP"})
VALID_DOMAINS = frozenset({"prompt", "rag", "eng", "eng_design", "llm", "spec", "code", "qa"})

# get_model() allowlist — prevents arbitrary attribute access via role string
ROLE_FIELDS = frozenset({
    "model_router",
    "model_embedder_pipeline",
    "model_reranker",
    "model_coder",
    "model_general",
    "model_verifier",
    "model_research_extract",
    "model_cloud_heavy",
    "model_cloud_alt",
    "model_fallback",
    "model_triage",  # §17.791 — native conversational triage + /go synthesis
})

# §17.483 — roles whose model can be re-pointed at runtime. The embedder and
# reranker are excluded: the embedding dim is locked at 512 (probed at startup)
# and the reranker is a CrossEncoder singleton — both are config-only and a
# live swap would corrupt indexing / break the loaded model. Everything else
# resolves through get_model() per request, so mutating settings.<role> takes
# effect immediately for orchestrator-initiated work.
_MODEL_SINGLETON_ROLES = frozenset({"model_embedder_pipeline", "model_reranker"})
SWITCHABLE_ROLE_FIELDS = ROLE_FIELDS - _MODEL_SINGLETON_ROLES


def set_runtime_model(role: str, model: str) -> None:
    """§17.483 — re-point a switchable role's model on the live settings
    singleton (ephemeral; a container restart reverts to env/.env).

    Mutates ``settings.<role>`` in-process. The orchestrator runs a single
    uvicorn worker, so the change is globally effective for any subsequent
    ``get_model(role)`` resolution that doesn't carry an explicit per-request
    override. Does NOT propagate to the OWUI pipeline valves (a separate
    process) — chat-launched jobs ship their own ``model_overrides``.

    Raises ``ValueError`` on a non-switchable role (singletons are config-only)
    or an empty/blank tag. The caller is responsible for validating the tag
    exists on the provider; this only guards the role + non-emptiness.
    """
    if role not in SWITCHABLE_ROLE_FIELDS:
        if role in _MODEL_SINGLETON_ROLES:
            raise ValueError(
                f"role {role!r} is config-only (embedder/reranker are "
                f"singletons) — set the env var and restart"
            )
        raise ValueError(
            f"unknown role {role!r}; must be one of "
            f"{sorted(SWITCHABLE_ROLE_FIELDS)}"
        )
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model tag must be a non-empty string")
    setattr(settings, role, model.strip())


# §17.900 — the PROVIDER half of the same idea. `set_runtime_model` (§17.483)
# made the model tag switchable at runtime but left the provider env-only, so
# "use Claude for the reasoning role" still meant editing .env and restarting.
# `model_<role>_provider` is a plain settings field, so re-pointing it is the
# same one-line mutation — the only new work is validating the provider name
# against the registry allowlist rather than against a pulled tag list.
def provider_field_for(role: str) -> str:
    """`model_general` -> `model_general_provider`."""
    return f"{role}_provider"


def valid_provider_names() -> tuple[str, ...]:
    """The registry allowlist, read off the ProviderName Literal so this can
    never drift from the type that validates .env at boot."""
    from typing import get_args
    return tuple(get_args(ProviderName))


def set_runtime_provider(role: str, provider: str) -> None:
    """Re-point a switchable role's PROVIDER on the live settings singleton.

    Same contract as ``set_runtime_model``: in-process, single-worker, reverts
    to env on restart (the DB layer replays it at lifespan startup). Raises
    ``ValueError`` on a non-switchable role or an unregistered provider name.
    """
    if role not in SWITCHABLE_ROLE_FIELDS:
        if role in _MODEL_SINGLETON_ROLES:
            raise ValueError(
                f"role {role!r} is config-only (embedder/reranker are "
                f"singletons) — set the env var and restart"
            )
        raise ValueError(
            f"unknown role {role!r}; must be one of "
            f"{sorted(SWITCHABLE_ROLE_FIELDS)}"
        )
    p = (provider or "").strip()
    if p not in valid_provider_names():
        raise ValueError(
            f"unknown provider {provider!r}; must be one of "
            f"{list(valid_provider_names())}"
        )
    field = provider_field_for(role)
    if not hasattr(settings, field):
        # A switchable role with no provider field would silently ignore the
        # setting; better to say so than to accept a write that does nothing.
        raise ValueError(f"role {role!r} has no provider field ({field})")
    setattr(settings, field, p)


#: §17.2157 — roles that never follow the global default provider: the
#: embedder is dim-locked and config-only, the reranker is a CrossEncoder
#: outside the provider system. An unset one stays on Ollama.
_DEFAULT_PROVIDER_EXEMPT_ROLES = frozenset({"model_embedder_pipeline", "model_reranker"})


def role_provider_name(role: str, overrides: dict | None = None) -> str:
    """§17.2157 — the ONE resolution of the backend serving ``role``.

    Precedence: a request-time ``overrides["<role>_provider"]``, then the
    role's own setting (env / stored override), then the global
    ``model_default_provider`` (not for the embedder/reranker), then "ollama".
    Every reader (provider_for_role, the Ollama tag gate, the roles listing,
    the cloud-tag checker) goes through here so they cannot drift.
    """
    key = provider_field_for(role)
    if overrides and overrides.get(key):
        return str(overrides[key])
    own = getattr(settings, key, None)
    if own:
        return str(own)
    if role in _DEFAULT_PROVIDER_EXEMPT_ROLES:
        return "ollama"
    return getattr(settings, "model_default_provider", None) or "ollama"


def clear_runtime_provider(role: str) -> None:
    """Revert a role's provider to its env/default value."""
    if role not in SWITCHABLE_ROLE_FIELDS:
        raise ValueError(
            f"unknown role {role!r}; must be one of "
            f"{sorted(SWITCHABLE_ROLE_FIELDS)}"
        )
    field = provider_field_for(role)
    if not hasattr(settings, field):
        raise ValueError(f"role {role!r} has no provider field ({field})")
    setattr(settings, field, env_default_provider(role))   # §17.2162 — env, not the class default


# ---------------------------------------------------------------------------
# TTL policy by source_type (seconds)
# ---------------------------------------------------------------------------
TTL_POLICY = {
    "real_time": 7 * 86400,
    "news": 30 * 86400,
    "community": 90 * 86400,
    "tech_docs": 180 * 86400,
    "curated": 365 * 86400,
    "official_docs": 365 * 86400,
    "ai_generated": 180 * 86400,
    # §17.702 — exemplar: a completed project's deliverable, ingested by the
    # learning flywheel. Operator-executed / high-grounding proven solutions, so
    # a long TTL like curated docs (also silences the per-ingest unknown-source
    # warning from get_ttl_for_source).
    "exemplar": 365 * 86400,
    "release_notes": 365 * 86400,
    "test_code": 365 * 86400,
    "ci_config": 365 * 86400,
    "model_card": 365 * 86400,
    "dataset_card": 365 * 86400,
    "paper_abstract": 730 * 86400,
    "so_answer": 90 * 86400,
    "reddit_post": 90 * 86400,
    "hn_comment": 90 * 86400,
    "wiki_article": 180 * 86400,
    # §17.125 — disputed_claim: downvoted / locked / withdrawn forum
    # content ingested as negative knowledge. Short-ish TTL since the
    # underlying content may be edited/deleted by upstream moderation.
    "disputed_claim": 60 * 86400,
}
DEFAULT_TTL_SECONDS = 180 * 86400


# ---------------------------------------------------------------------------
# §17.2079 — Settings never prints a secret
# ---------------------------------------------------------------------------
# The ONE masking layer for every place a Settings value is shown: repr/str of
# the object (pytest's rendering of a failed assertion is a repr), /config, the
# engine's own field listing, and the log lines that name a URL setting.
# Token/key fields are SecretStr (their repr is already masked); a URL may carry
# credentials in its userinfo (``postgresql+asyncpg://user:pw@host/db``,
# ``redis://:pw@host``) or in a secret-named query parameter; a webhook URL
# carries its credential in the PATH (Slack/Discord/ntfy tokens); the MCP seed
# carries Authorization headers. Masked forms keep scheme, user and host so
# they stay useful for debugging.

#: a field NAME that names a credential (string values only — `*_max_tokens` is an int)
SECRET_NAME_RE = re.compile(r"key|secret|token|password|passwd|credential", re.I)
#: ``scheme://userinfo@`` — userinfo runs to the last ``@`` before the host; a
#: comma ends it so a comma-separated URL list is masked URL by URL
_URL_USERINFO_RE = re.compile(
    r"(?P<scheme>\b[a-z][a-z0-9+.\-]*://)(?P<userinfo>[^/\s?#,@]*(?:@[^/\s?#,@]*)*)@", re.I,
)
#: a secret-named query parameter: ``?password=…`` / ``&token=…`` / ``api_key=…``
_URL_SECRET_QUERY_RE = re.compile(
    r"(?P<k>[?&;][\w.\-]*(?:key|secret|token|password|passwd|pass|pwd|sig|signature|auth)[\w.\-]*)=(?P<v>[^&#\s,]*)",
    re.I,
)
_URL_BASE_RE = re.compile(r"^(?P<base>[a-z][a-z0-9+.\-]*://[^/\s?#]+)(?P<rest>[/?#].*)?$", re.I)
MASK = "***"
SECRET_MASK = "**********"  # noqa: S105 — a display mask, not a credential


def _mask_userinfo(m: re.Match[str]) -> str:
    userinfo = m.group("userinfo")
    if ":" in userinfo:
        return f"{m.group('scheme')}{userinfo.split(':', 1)[0]}:{MASK}@"
    # a lone userinfo is a token-as-username (``https://<token>@host``)
    return f"{m.group('scheme')}{MASK}@"


def mask_url_credentials(text: str) -> str:
    """Every URL in ``text`` with its userinfo password (or lone token user) and
    secret-named query values replaced by ``***``; scheme, user, host, port and
    path are kept. Text without a credential comes back unchanged."""
    if not isinstance(text, str) or "://" not in text:
        return text
    out = _URL_USERINFO_RE.sub(_mask_userinfo, text)
    return _URL_SECRET_QUERY_RE.sub(lambda m: f"{m.group('k')}={MASK}", out)


def url_has_credentials(text: object) -> bool:
    """True when ``text`` holds a URL carrying a credential (a password, a
    token user, or a secret query value)."""
    return isinstance(text, str) and mask_url_credentials(text) != text


def mask_webhook_url(url: str) -> str:
    """A webhook URL's credential is its path: keep ``scheme://host`` only."""
    if not url:
        return url
    m = _URL_BASE_RE.match(mask_url_credentials(url.strip()))
    if not m:
        return MASK
    return m.group("base") + (f"/{MASK}" if m.group("rest") else "")


def _mask_mcp_servers_config(raw: str) -> str:
    """The MCP seed with every header / env VALUE masked (names, transports and
    endpoints kept, endpoint credentials masked)."""
    import json
    try:
        servers = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return MASK
    if not isinstance(servers, list):
        return MASK

    def _one(spec: object) -> object:
        if not isinstance(spec, dict):
            return MASK
        out: dict[str, object] = {}
        for k, v in spec.items():
            if k in ("headers", "env") and isinstance(v, dict):
                out[k] = {hk: MASK for hk in v}
            elif isinstance(v, str):
                out[k] = MASK if SECRET_NAME_RE.search(str(k)) else mask_url_credentials(v)
            elif isinstance(v, list):
                out[k] = [mask_url_credentials(x) if isinstance(x, str) else x for x in v]
            else:
                out[k] = v
        return out

    return json.dumps([_one(s) for s in servers])


def masked_setting(name: str, value: object) -> object:
    """``value`` of the Settings field ``name`` as it may be shown anywhere —
    a repr, a log line, an API response. Never the credential itself."""
    if isinstance(value, SecretStr):
        return SECRET_MASK if value.get_secret_value() else ""
    if isinstance(value, str):
        if not value:
            return value
        if SECRET_NAME_RE.search(name):
            return MASK
        if "webhook" in name.lower():
            return mask_webhook_url(value)
        if name == "mcp_servers_config":
            return _mask_mcp_servers_config(value)
        return mask_url_credentials(value)
    if isinstance(value, list):
        return [masked_setting(name, v) for v in value]
    if isinstance(value, tuple):
        return tuple(masked_setting(name, v) for v in value)
    if isinstance(value, dict):
        return {k: masked_setting(f"{name}.{k}", v) for k, v in value.items()}
    return value


def masked_settings(s: BaseSettings) -> dict[str, object]:
    """Every field of ``s`` through ``masked_setting`` — the dump to log or return."""
    return {name: masked_setting(name, getattr(s, name, None)) for name in type(s).model_fields}


class Settings(BaseSettings):
    """All config sourced from env vars set in docker-compose.yml."""

    # §17.2058 — a field's default here IS the deployed value. docker-compose.yml
    # may restate it as ``${NAME:-x}`` (so it stays visible + overridable from
    # .env), but ``x`` must equal the default below: the test lane builds Settings
    # from these defaults, not from compose, so a split means every test runs a
    # configuration no engine deploys. tests/test_compose_code_default_parity.py
    # (ci-tier-0) fails on any split. A test that needs a legacy (valve-off) path
    # pins that valve itself (realistic_settings / monkeypatch.setattr).

    # Auth
    scaffold_api_key: SecretStr = SecretStr("")
    scaffold_auth_disabled: bool = False
    # §17.807 — install-time multi-user option (set by the `make init` wizard).
    # When True, X-API-Key auth accepts, in addition to the master
    # scaffold_api_key (which stays valid as the admin key), any live named key
    # in the api_keys table (mig 066), matched by SHA-256 digest. When False
    # (default, single-user) the master key is the only accepted credential and
    # the api_keys table is never consulted. Keys are minted/revoked with
    # `make key-add` / `make key-revoke` (scripts/keyctl.py).
    multi_user_enabled: bool = False
    # §17.3180 — the Open WebUI pipelines server's own key (OPENWEBUI_PIPELINES_KEY in .env, PIPELINES_API_KEY inside
    # the pipelines container). The engine accepts it at exactly one route, ``GET /frontdoor/owui/credential``, where
    # the pipelines collect the engine-managed per-user key once the operator turns per-user workspaces on in the
    # console (app/modules/frontdoor.py). Blank = that route is closed and the switch says why.
    openwebui_pipelines_key: SecretStr = SecretStr("")

    # §17.3020 — single sign-on (OpenID Connect, Authorization Code + PKCE, confidential client) for the native
    # SPA and every surface behind ``app.auth.authenticate_request``. OFF by default: off = today's behaviour
    # exactly (no cookie is read, the /auth/oidc/* routes answer 404). Any standards-compliant provider works
    # (Authentik, Keycloak, Google, Entra): the endpoints and signing keys come from
    # ``<issuer>/.well-known/openid-configuration``. The login maps (iss, sub) — never the e-mail — to an engine
    # principal (``sso_principals``); a first login is a ``user``. Admin comes only from an operator mapping
    # (``make sso-map``) or the optional allow-list below, read from the SIGNED id_token. See docs/USER_GUIDE.md.
    oidc_enabled: bool = False
    #: the provider's issuer URL exactly as its discovery document states it (Authentik:
    #: https://auth.<host>/application/o/<slug>/ ; Keycloak: https://kc.<host>/realms/<realm>)
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: SecretStr = SecretStr("")
    #: the callback URL registered at the provider: <engine base URL>/auth/oidc/callback. Its scheme also decides
    #: the cookies' Secure flag (https → Secure).
    oidc_redirect_uri: str = ""
    #: the name on the SPA's "Sign in with <provider>" button
    oidc_provider_name: str = "SSO"
    oidc_scopes: str = "openid profile email"
    #: how the engine authenticates at the token endpoint: client_secret_basic (default) or client_secret_post
    oidc_client_auth_method: str = "client_secret_basic"
    #: optional admin allow-list: when BOTH are set, a login whose signed id_token carries
    #: ``oidc_admin_claim`` (a string or a list of strings, e.g. ``groups``) with one of the comma-separated
    #: ``oidc_admin_values`` is an admin. An operator mapping (``make sso-map``) always wins over it.
    oidc_admin_claim: str = ""
    oidc_admin_values: str = ""
    #: a session ends after this long without a request (idle) and, regardless, this long after login (absolute)
    oidc_session_idle_minutes: int = Field(default=30, ge=1, le=1440)
    oidc_session_max_hours: int = Field(default=12, ge=1, le=720)

    # §17.3030 — the audit log (``audit_events``): every state-changing request and security event, written through
    # ``app.modules.audit.record``. Admins read it at ``GET /audit`` (SPA "Audit", ``scaffold audit``).
    audit_enabled: bool = True
    #: rows older than this are deleted by the cleanup sweep (the only DELETE the table's trigger allows). 0 = forever.
    audit_retention_days: int = Field(default=180, ge=0, le=3650)
    #: one ``auth.success`` row per principal + credential + source address per this many seconds
    audit_auth_success_window_secs: int = Field(default=3600, ge=0, le=86400)
    #: failed sign-ins from one address are aggregated: the first in a window is written at once, the rest as one
    #: row with their count when the window closes
    audit_auth_failure_window_secs: int = Field(default=60, ge=1, le=3600)

    # §17.3033 — per-principal quotas. Each default applies to every principal without its own override
    # (``quota_overrides``, ``make quota-set``); 0 = unlimited. Refused with 429 naming the limit and when it resets
    # (days and months are UTC).
    # §17.3186 — conservative defaults for every NON-ADMIN identity (a household member's own key, an Open WebUI user
    # acting through the front door as owui/<id>); admins stay unlimited (quota_admin_exempt). They bound what one
    # person can start on one shared CPU host and one shared cloud plan: one job run at a time (a run holds the
    # executor and makes dozens of model calls), 10 new jobs and 5 research runs a day (a medium research run can
    # take over an hour of model calls), and $1/day, $10/month of PRICED model spend (llm_call_logs.cost_usd counts
    # only models with a rate in MODEL_PRICING_USD_PER_1M / model_costs; an unpriced cloud model is $0 there, which
    # is why the job and research counts are the guard that always works). The console (Settings › Access › Quotas ›
    # Defaults) overrides these for everyone without editing .env; 0 turns one off.
    quota_concurrent_jobs: int = Field(default=1, ge=0, le=1000)
    quota_jobs_per_day: int = Field(default=10, ge=0, le=100000)
    quota_llm_usd_per_day: float = Field(default=1.0, ge=0.0, le=1_000_000.0)
    quota_llm_usd_per_month: float = Field(default=10.0, ge=0.0, le=10_000_000.0)
    quota_research_per_day: int = Field(default=5, ge=0, le=100000)
    #: admins are not limited unless this is false (an override row for an admin identity applies either way)
    quota_admin_exempt: bool = True

    # §17.3050 — workflow templates. The engine commit a saved template version records in its provenance (set it at
    # deploy time to the checked-out commit's SHA); empty records "unknown".
    # §17.3060 — filled by the image itself: the Dockerfile's ENGINE_COMMIT / ENGINE_VERSION build args become ENV
    # (scripts/deploy.sh, `make build` and the release workflow pass them). Reported by /health (keyed) and
    # /auth/whoami through app.version.engine_identity().
    engine_commit: str = ""
    #: the build's describe string (a release tag such as v1.7.0, or v1.7.0-12-g1234abcd-dirty); empty = unknown
    engine_version: str = ""
    #: the most nodes one template version may hold (a captured run or an edited DAG)
    template_max_nodes: int = Field(default=200, ge=2, le=2000)

    # Sprint J.2 — native web UI loopback (HTTP-loopback so the SDK gets
    # dogfooded as the second consumer after CLI). Override via env when
    # running the orchestrator on a non-default port or behind a proxy.
    web_loopback_url: str = "http://localhost:8000"
    web_loopback_timeout: int = 30
    # J.2.b — separate timeout for long-running calls (ideate Phase 1 100-
    # 547s; ideate/confirm Phase 2 512-1450s). The web routes that fire
    # these in BackgroundTasks instantiate a second Client with this
    # timeout so the read path's 30s ceiling stays in place.
    web_loopback_long_timeout: int = 1800

    # Database
    database_url: str = "postgresql+asyncpg://scaffold:scaffold_dev_pw@scaffold-postgres:5432/scaffold_engine"

    @property
    def sync_database_url(self) -> str:
        """Sync DSN for APScheduler's SQLAlchemyJobStore (no asyncpg)."""
        prefix = "postgresql+asyncpg://"
        if not self.database_url.startswith(prefix):     # §17.3327 — a raise, not an assert (gone under -O)
            raise ValueError(
                f"database_url must start with {prefix!r}, got: {mask_url_credentials(self.database_url)!r}"
            )
        return self.database_url.replace(prefix, "postgresql+psycopg2://", 1)

    def research_max_urls_for_depth(self, depth: str) -> int:
        """§17.802 — depth-scaled per-iteration URL cap (shallow < medium < deep).
        Unknown/unset depth falls back to the medium tier."""
        return {
            "shallow": self.research_max_urls_shallow,
            "medium": self.research_max_urls_medium,
            "deep": self.research_max_urls_deep,
        }.get(depth, self.research_max_urls_medium)

    # §17.812 (audit M3) — refuse to serve when a startup migration fails.
    # Default False keeps the historical "log + boot on a partial schema"
    # behavior (unchanged for tests + existing installs); set true (fresh
    # installs / compose) to hard-fail instead of silently serving traffic
    # against a schema missing later migrations. Either way the failure is now
    # surfaced on /health.warnings and via a system alert (see app/main.py).
    fail_on_migration_error: bool = False

    # Scheduler
    scheduler_enabled: bool = True
    scheduler_timezone: str = "UTC"
    scheduler_jobstore_url: str = ""
    scheduler_job_timeout: int = Field(default=3600, ge=1, le=86400)
    scheduler_misfire_grace_time: int = Field(default=300, ge=0, le=86400)
    scheduler_shutdown_timeout: int = Field(default=30, ge=0, le=600)

    # External services
    ollama_base_url: str = "http://172.18.0.1:11434"
    # §17.1727 — more Ollama servers beside ollama_base_url, comma-separated (e.g. one per cluster worker:
    # "http://192.0.2.11:11434,http://192.0.2.12:11434"). A call goes to a member that holds its model,
    # least busy first; a member that refuses the connection is skipped. Empty = only ollama_base_url.
    ollama_pool_urls: str = ""
    milvus_uri: str = "http://milvus-standalone:19530"
    milvus_num_partitions: int = Field(default=64, ge=1, le=4096)
    embedding_cache_memory_size: int = Field(default=10_000, ge=0, le=1_000_000)
    embedding_cache_ttl_s: int = Field(default=30 * 86400, ge=0, le=365 * 86400)
    # §17.138 — On lifespan startup, SCAN up to N keys from Redis matching
    # the current embedder identity (model_id + dim) and populate the L1
    # LRU. Saves a Redis round-trip on every warm-cache query during the
    # first few minutes after restart. 0 disables. Capped per-call at
    # embedding_cache_memory_size regardless of the configured N.
    embedding_cache_warmup_n: int = Field(default=0, ge=0, le=100_000)

    # Reranker prompt template
    reranker_prompt_system: str = (
        "<|im_start|>system\n"
        "Judge whether the Document meets the requirements based on the Query "
        "and the Instruct provided. Note that the answer can only be \"yes\" "
        "or \"no\".<|im_end|>\n<|im_start|>user\n"
    )
    reranker_prompt_suffix: str = (
        "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
    )
    reranker_default_instruction: str = (
        "Given a web search query, retrieve relevant passages that answer the query"
    )

    # Reranker tuning (moved from rag_pipeline.py module constants).
    # §17.233 — rerank_max_candidates default 32 → 10. CrossEncoder.predict
    # is quadratic in sequence length and linear in batch size, so total
    # rerank latency scales roughly linearly with this cap. Live observation
    # on T480 (i5-8350U, 4 cores) at default rerank_doc_truncate=2000 is
    # ~7 s per pair; 32 candidates ≈ 234 s/call (operator-unacceptable for
    # OWUI interactive use), 10 candidates ≈ 70 s/call. The output top_k
    # (typically 10) is unchanged — we just stop reranking RRF positions
    # 11-32, which is an at-the-margin quality cost (rerank's job is
    # reordering; the top-10 by RRF is usually a strong shortlist already).
    # Operators wanting the deeper rerank can raise via
    # RERANK_MAX_CANDIDATES in .env (no code change required).
    # §17.608 — this promise is now honored end-to-end: previously the
    # CrossEncoder's internal _MAX_PAIRS=20 silently truncated any value
    # > 20, and the partial-result guard then disabled reranking entirely.
    # The reranker now scores the full shortlist this bound defines.
    rerank_max_candidates: int = Field(default=10, ge=1, le=512)
    # §17.235 — rerank_doc_truncate default 2000 → 500. Empirical sweep
    # (scripts/eval_doc_truncate.py against tests/fixtures/golden_set.json,
    # KB=732 post-Tier-A + Truncation re-ingest) at max_candidates=10:
    #   truncate=2000  →  52.0 s/query   coverage@5/10=15% (3/20)
    #   truncate=1000  →  28.5 s/query   coverage@5/10=15% (3/20)
    #   truncate= 500  →  17.2 s/query   coverage@5/10=15% (3/20)
    # 3× /rag latency cut on this benchmark with no measurable quality
    # change — the 3 hits' matching content concentrates in the first
    # 500 chars of each doc. The 17 misses are corpus-content gaps
    # (§17.231 surface-form drift) unaffected by truncate. Worst case for
    # the new default is a long-form entry whose matching paragraph sits
    # past char 500; operators with such workloads can raise via
    # RERANK_DOC_TRUNCATE in .env (no code change required). For per-
    # request override, see §17.234 candidate D logged in §17.235.
    rerank_doc_truncate: int = Field(default=500, ge=100, le=20000)
    # §17.2203 — the relevance floor below which a retrieved KB passage is
    # LEFT OUT of a prompt instead of being injected as context. The 0.8
    # confidence threshold decides "close match" vs "weak match"; its top-3
    # fallback still injected passages the reranker scored ~0.001 (194 of 240
    # logged retrievals fell back). 0.05 is where the logged CrossEncoder top
    # scores split (218 reranks, 11-20..12-04): 33 below it, 21 of those under
    # 0.005, then 10 in 0.05-0.1 before the bulk (110 in 0.1-0.5). Below it the
    # model reads a distractor, so the prompt says "nothing relevant" instead.
    # 0 disables the drop (every row is kept and labelled).
    rag_relevance_floor: float = Field(default=0.05, ge=0.0, le=1.0)
    rerank_warn_ms: int = Field(default=30000, ge=0, le=60000)
    # §17.2264–2266 — the in-process CrossEncoder's CPU budget (the sidecar
    # loads and scores through the same loader / choke point, so it inherits
    # all three). Measured 2026-12-06 on the laptop engine (i5-8350U, 4 cores
    # / 8 threads, live stack + test containers running), interleaved per call
    # on the 42 golden shortlists and 40 real step-text queries over
    # live-corpus shortlists (PR body has the tables):
    #   * The live ~166 ms/pair is QUERY LENGTH, not oversubscription: 197 of
    #     218 logged reranks (11-20..12-04) carried a step-text query and ran
    #     171 ms/pair median; the 21 short ones ran 55-86. A step-text query
    #     fills the pair to 255 tokens (p50) / 461 (p90) vs 57 / 143 for a
    #     question; the bench reproduces it (172 vs 65 ms/pair, 4 threads).
    #     Only 6 of the 218 reranks overlapped another rerank.
    #   * reranker_torch_threads: 4 beat 2 on an unloaded pass (89 vs 102
    #     ms/pair) and tied under load (172 vs 176 long); 1 is 1.5-1.7x
    #     slower. 4 = the laptop's physical cores (torch's own default there);
    #     the pin matters where torch's default is larger (a bigger VM).
    #     0 = torch default. Inter-op threads go to 1 when pinned.
    #   * reranker_max_concurrency: two passes at once at 4 threads gave the
    #     same throughput as one (84 vs 89 ms/pair) and each ran 1.6x slower;
    #     four at once put 16 torch threads on 8 hardware threads (232 ms/pair
    #     each). 1 = queue them (same throughput, never more threads than
    #     cores). 0 = unbounded (the old behaviour).
    #   * reranker_max_length: 0 = the model's 512 tokens (unchanged). 384 /
    #     256 cut long-query cost 14% / 39% and leave every golden identical,
    #     but change the top-1 on 6 / 10 of 40 step-text queries — parked for
    #     an operator call (no labels say which top-1 is right).
    reranker_torch_threads: int = Field(default=4, ge=0, le=64)
    reranker_max_length: int = Field(default=0, ge=0, le=512)
    reranker_max_concurrency: int = Field(default=1, ge=0, le=16)
    rerank_error_ms: int = Field(default=120000, ge=0, le=300000)
    # §17.431 — Milvus 2.5 native BM25 sparse retrieval. When True, the
    # hybrid keyword leg uses a real BM25 sparse-vector search (Milvus
    # tokenizes + scores via a BM25 Function on canonical_text) instead of
    # the naive `canonical_text like "%word%"` substring scan (no TF/IDF, no
    # index). Default False: requires a one-time toon_v2 migration to add the
    # sparse field + Function (scripts/migrate_toon_v2_bm25.py) — until then
    # the collection has no sparse field, so _keyword_search detects that and
    # falls back to the LIKE path even when this flag is True. Set True only
    # after migrating. See app/modules/rag_pipeline.py::_keyword_search.
    rag_bm25_enabled: bool = Field(default=False)
    # §17.2229 — markdown ingest (GitHub / HF modes) folds a fence-split chunk
    # shorter than rag_chunk_min_chars into its neighbour while the result stays
    # within rag_chunk_max_chars (app/utils/markdown_chunker.merge_small_chunks).
    # Replayed on the live corpus's 1,690 split chunks (116 documents):
    # under-200-char chunks 833 -> 26, rows 1,690 -> 925, median 580 chars.
    # 0 turns the fold off. Applies to future ingests only.
    rag_chunk_min_chars: int = Field(default=200, ge=0, le=5000)
    rag_chunk_max_chars: int = Field(default=1000, ge=100, le=20000)
    # §17.433 — code-execution sandbox sidecar (scaffold-coderunner). Base URL
    # the orchestrator uses to run untrusted LLM-generated code + its tests in
    # isolation (the software-path ground-truth oracle). Empty (default) =
    # disabled: app.sandbox.run_code() short-circuits with no network call, and
    # the sidecar is a non-default compose profile so it isn't started until an
    # operator opts in (CODERUNNER_URL=http://scaffold-coderunner:8010). See
    # docker/coderunner/ + app/sandbox/client.py.
    coderunner_url: str = ""
    # §17.434 — run a sandbox exec-smoke of CodeGen node output during
    # verification (execute the module top-level to catch runtime/import errors
    # the ast.parse gate + LLM verifier miss). Requires coderunner_url set AND
    # this flag True; both default off, so the verify path is unchanged until an
    # operator brings up the sandbox + opts in. Fail-soft: only a genuine
    # runtime error fails the node. See app/sandbox/codegen_check.py.
    codegen_execution_check_enabled: bool = False
    # §17.1765 — the engine-test sandbox (compose `scaffold-enginetest`, docker/enginetest/): a CodeGen step that writes
    # code for the engine itself has its tests -- or an import of its module -- run against the engine with the job's
    # other modules written in, before it can pass. Unreachable, off, or holding another engine = a logged skip.
    engine_test_check_enabled: bool = True
    engine_test_url: str = "http://scaffold-enginetest:8020"
    engine_test_timeout_s: float = Field(default=480.0, ge=10.0, le=600.0)

    searxng_url: str = "http://searxng:8080"
    # §17.1438 — Ollama web search (ollama.com/settings/keys). Supplements a THIN SearXNG answer; empty = off.
    ollama_web_search_key: SecretStr = SecretStr("")
    web_search_supplement_min_useful: int = 3
    redis_url: str = "redis://scaffold-redis:6379/0"

    # Embedding config
    embedding_dim: int = Field(default=512, ge=512, le=512)
    # Switched from qwen3-embedding-8b-mrl512 in audit-tail Finding D
    # (§17.83) — that model wedged deterministically on this host's
    # Ollama 0.17.5 --ollama-engine path. nomic-embed-text is 137M
    # params (50× smaller), 768-dim native truncated to 512 via MRL.
    model_embedder_id: str = "nomic-embed-text-mrl512"
    semantic_dedup_threshold: float = Field(default=0.95, ge=0.0, le=1.0)
    version_chain_threshold: float = Field(default=0.90, ge=0.0, le=1.0)
    # §17.2094 — a cosine match rejects or version-chains only when the two
    # texts also share words in order (word 3-shingle Jaccard,
    # app/utils/text_overlap.py); below the cutoff the entry is stored as new.
    # Cutoffs from the 2,455 live toon_v2 pairs at cosine ≥ 0.90 (2026-12-01):
    # ≥ 0.9 is the same text (a README chunk repeated in docs/index.md, a
    # re-fetched fact); 0.6–0.9 is mostly the same fact reworded or updated;
    # below 0.6 is mostly a sibling fact about a different subject (one
    # tracker's definition vs another's). Storing a near-duplicate costs
    # clutter; a wrong reject or chain hides a distinct fact, so both lean high.
    semantic_dedup_min_overlap: float = Field(default=0.9, ge=0.0, le=1.0)
    version_chain_min_overlap: float = Field(default=0.6, ge=0.0, le=1.0)
    embedding_batch_size: int = Field(default=32, ge=1, le=512)

    # Model assignments
    # §17.819 (audit plan 6.2, operator decision 3) — LOCAL-SAFE DEFAULTS.
    # Every switchable role now defaults to a small local tag so a fresh
    # install makes ZERO cloud calls out of the box. The A/B-tuned cloud
    # picks (§17.346/498/567/632/631 history below) did not disappear:
    #   - docker-compose.yml carries them as commented guidance,
    #   - .env.example documents them per-role,
    #   - the §17.817 connect-models wizard offers them as the
    #     "Ollama Cloud (tuned)" preset (CLOUD_PICKS in views/setup.js).
    # Deployed boxes keep their behavior via .env MODEL_* pins (the
    # compose ${VAR:-default} chain) and/or model_overrides rows.
    # §17.346 — model_router / model_coder / model_verifier defaults flipped
    # to the same cloud model that §17.344 chose for triage. Justified per-role:
    #   model_router: same model + same arg as §17.344 — cloud 287× faster + better discipline
    #   model_coder:  §17.498 — A/B'd (scripts/model_ab.py) vs the generalist on
    #                 the 8 CodeGen goldens ×2 AFTER the §17.497 fair-scoring fix:
    #                 kimi-k2.7-code:cloud = 16/16, avg 2.9s (vs generalist 16/16,
    #                 avg 15.6s — ~5× faster, tight 1.5-5.9s, no thinking-model
    #                 latency outliers) AND followed the terse brief faithfully
    #                 (qwen3-coder-next was equally fast but OVER-elaborated by
    #                 parroting the CODEGEN prompt examples — rejected). So the
    #                 coder role now runs a coding-specialized model; the other
    #                 roles stay on the qwen3.5 generalist.
    #   model_verifier: §17.344 reasoning extends — judgment-heavy ("is X correct?"),
    #                   larger model wins, latency benefits identical.
    # model_fallback stays local on purpose — fallback should be DIFFERENT from
    # primary to actually help when primary fails (cloud → cloud fallback gives
    # no failure-mode diversity).
    # §17.993 — tuned cloud pick moved qwen3.5:397b-cloud -> gemma4:cloud.
    # Routing goldens (12, repeat 2) tied at 24/24 for gemma4 / qwen3.5:397b /
    # deepseek-v4-flash / glm-5.3-flash, so latency decided: gemma4 0.95s vs the
    # incumbent's 3.84s, on the path that gates every NL command.
    model_router: str = "qwen3:4b"  # §17.819 local-safe (tuned cloud pick: gemma4:cloud, §17.993)
    model_embedder_pipeline: str = "nomic-embed-text"
    # §17.1124 — was tomaarsen/Qwen3-Reranker-0.6B-seq-cls (596M params, 1,392 ms
    # per pair on this 4-core CPU; the reranker was ~53 of 57 s of a fix turn,
    # §17.1109). Measured on the golden set (tests/fixtures/golden_set_corpus.json,
    # 22 queries, live KB): MiniLM-L12 (33M) 54 ms/pair, coverage@5/10 1.0/1.0,
    # MRR 0.856 vs 0.833, ctx precision 0.834 vs 0.812, ctx recall 1.0 — equal or
    # better at 1/26 of the cost. gte-reranker-modernbert-base (233 ms) matched
    # it; bge-reranker-base lost 4 of 22 @5; int8-dynamic on Qwen3 wrecked its
    # scores (corr 0.21). Scores are raw-logit → sigmoid for every family
    # (app/rerankers.py), so the 0.8 confidence threshold keeps its meaning.
    model_reranker: str = "cross-encoder/ms-marco-MiniLM-L-12-v2"
    model_coder: str = "qwen2.5-coder:7b"  # §17.819 local-safe (tuned cloud pick: deepseek-v4.1-flash:cloud, §17.1953)
    # §17.632 — was qwen3.5:397b-cloud; A/B'd (synthesis probe, 5 reps) →
    # deepseek-v4-pro:cloud is 3.4× faster (5.6s vs 19.2s) at equal reliability
    # (5/5 non-empty) and equal/better synthesis quality with clean punctuation.
    # Env-overridable (docker-compose MODEL_GENERAL is decisive — 3-site sync).
    # §17.995 — the tuned cloud pick here read deepseek-v4-pro:cloud (§17.632)
    # while the live pin had moved to gemma4:cloud. §17.994 corrected the two
    # roles it had just swapped and did not sweep the rest, which is the same
    # miss in miniature. gemma4 measured 18/18 on the grown extraction goldens
    # (§17.992) — the ideation distill prompt this role actually runs.
    # §17.999 — DELIBERATE DIVERSIFICATION. §17.998 left gemma4 holding four
    # roles; a portability matrix across 8 candidates then showed routing (7/8
    # models perfect), verifier (6/8) and extraction (5/8) are all
    # well-covered, so concentrating them bought latency at the cost of blast
    # radius. model_general and model_verifier moved to models that measured
    # level on their own gates, taking the engine from 4-roles-on-one-model to
    # 5 distinct models, max 2 roles each. Verified end to end with gemma4
    # removed ENTIRELY: 3/3 grounded, 9-10 facts, DAGs of 10-12 nodes.
    model_general: str = "qwen2.5:7b"  # §17.819 local-safe (tuned cloud pick: deepseek-v4.1-flash:cloud, §17.1953)
    # Ideation phase model role (Apr 26 2026): which ROLE_FIELDS entry to
    # use for analyze/distill/compile. "model_router" = local 4b (audit
    # #6.1 default, slower on CPU). "model_general" = the flagship cloud
    # generalist (faster, network required). Override: IDEATION_MODEL_ROLE.
    ideation_model_role: str = "model_general"
    # §17.144 — Spec-capture extractor role. Default model_general
    # because the extractor must follow the spec_schema.json contract
    # strictly (full JSON schema in the prompt, ~150 lines); smaller
    # local models tend to drift. Operators with strict offline
    # requirements can override to model_router or model_verifier.
    spec_extractor_model_role: str = "model_general"
    # §17.487 — the extractor runs a cloud thinking model (model_general =
    # qwen3.5:397b-cloud) whose num_predict is a shared reasoning+content
    # budget; the old 4096 cap starved long reasoning → success=True + empty
    # content (the §17.465 failure mode, observed live as the
    # test_spec_extractor_live empty-draw flake). Generous budget + a few
    # retry-on-empty draws via chat_until_nonempty.
    spec_extractor_max_tokens: int = Field(default=8192, ge=512, le=16384)
    spec_extractor_max_draws: int = Field(default=3, ge=1, le=6)
    # §17.489 — topology-select reuses spec_extractor_model_role (the cloud
    # thinking model) and feeds it large RAG-chunk prompts, so it hit the same
    # §17.465 empty-content failure mode (the test_topology_select_db live skip).
    # Its own budget/draw knobs since its prompts run larger than the extractor's.
    topology_select_max_tokens: int = Field(default=8192, ge=512, le=16384)
    topology_select_max_draws: int = Field(default=3, ge=1, le=6)
    # §17.494 — the remaining sim-pipeline LLM stages (formal_verify,
    # device_sizing, digital_sizing) reuse spec_extractor_model_role (the cloud
    # thinking model) at a bare 4096 cap — the same §17.465 empty-content
    # straggler class. Shared budget + retry-on-empty draws via
    # chat_until_nonempty (these three feed sim feedback to one judgment call).
    sim_stage_max_tokens: int = Field(default=8192, ge=512, le=16384)
    sim_stage_max_draws: int = Field(default=3, ge=1, le=6)
    # §17.147 — Closed-loop device-sizing budget. The stage proposes
    # parameters, runs ngspice, feeds the measurement gap back to the
    # LLM, and repeats until convergence or the budget is exhausted.
    # Each iteration is one ngspice subprocess + one LLM round trip.
    # Default 3 is the working compromise: enough for analytical →
    # one refinement → safety net, without making a non-convergent
    # design wait for an expensive 10-iter futile loop.
    device_sizing_max_iterations: int = Field(default=3, ge=1, le=10)
    # §17.3080 — the engine writes the analog measurement harness (app/sim/analog_harness.py): the model picks
    # measurements from a catalogue and the engine expands, runs and prints them. False runs the pre-§17.3080 path
    # (model-written .control/.meas, graded through the §17.2696 constant guard), logged on every iteration.
    analog_engine_measurements: bool = True
    # §17.567 — model_verifier qwen3.5:397b-cloud → kimi-k2.7-code:cloud after
    # an objective A/B (scripts/model_ab.py --task verifier, repeat=5 over the
    # verdict-match goldens): kimi matched the baseline's perfect accuracy
    # (30/30) at ~4.6× the speed (1.34s vs 6.12s) with native tool-calls (no
    # coax) and zero flakiness. The verifier runs per-node, so the latency win
    # compounds. (kimi was flaky on EXTRACTION (§17.566) but perfect on the
    # lenient presence-check verify task — per-task reliability differs.) Not in
    # tool_call_coax_models, so it uses the native path.
    # §17.998 — tuned cloud pick moved kimi-k2.7-code:cloud -> gemma4:cloud. The
    # §17.567 pick was made on 6 unambiguous goldens that every candidate aced;
    # hardened to 13 (both directions: plausible-but-wrong must FAIL,
    # correct-but-unusual must PASS) the gate finally separates — deepseek-v4-flash
    # 36/39, rubber-stamping an enumerated-requirement miss 3/3. gemma4 and
    # kimi-k2.7-code then tied at 65/65 over 5 repeats, so latency decided:
    # 0.87s vs 1.83s.
    model_verifier: str = "qwen2.5:7b"  # §17.819 local-safe (tuned cloud pick: glm-5.3-flash:cloud, §17.999)
    # §17.548 — research extraction (record_entries tool call) points at a
    # tool-CAPABLE model (native tool_calls) rather than the thinking
    # model_verifier (qwen3.5, which never does — see §17.547), so the
    # native-first path in tool_call fires; coaxing still catches prose batches.
    # §17.566 — swapped kimi-k2.7-code:cloud → qwen3-coder-next:cloud after an
    # objective A/B (extraction goldens): kimi was FLAKY (~3/10 entries=0) while
    # qwen3-coder-next was 10/10 AND faster.
    # §17.631 — qwen3-coder-next:cloud was RETIRED by Ollama Cloud 2026-07-15
    # (HTTP 410 Gone); the role had been silently falling back to kimi (~3/10 on
    # the distill goldens — the flakiness §17.566 fixed had quietly returned). Re-A/B'd
    # the live Ollama Cloud catalog (scripts/model_ab.py --task extraction,
    # repeat=5 then repeat=15 tie-breaker across deepseek-v4-pro / glm-5.1 /
    # glm-5.2 / minimax-m3 / gpt-oss / nemotron / kimi-k2.6): glm-5.1:cloud won
    # at 30/30 AND fastest of the perfect-reliability models (5.9s; vs
    # minimax-m3 30/30@9.5s, deepseek-v4-pro 30/30@6.4s, qwen3.5 30/30@52.8s;
    # glm-5.2 was 28/30). NOT in tool_call_coax_models → native tool-call path.
    # §17.993 CORRECTS the §17.631 measurement above. That A/B ran
    # `--task extraction`, which dispatches gt_extractor's DISTILL_SYSTEM and the
    # 4-field `record_distilled_entries` — the IDEATION distill path, run by
    # model_general. THIS role runs research_agent._extract_entries:
    # EXTRACT_SYSTEM_V1 and the 7-field `record_entries`, which also demands a
    # calibrated confidence_score and a source_type from a fixed enum. So the
    # 30/30 above was earned on a strictly easier job than the role performs.
    # Re-A/B'd on the real contract (`--task research_extract`, 4 goldens x 6):
    # deepseek-v4-flash 24/24 @3.75s and glm-5.1 24/24 @10.27s were the only
    # perfect scorers; gemma4 scored 9/12 and failed confidence-grading 3/3,
    # glm-5.3-flash took the §17.854 attribution bait 2/3.
    model_research_extract: str = "qwen2.5:7b"  # §17.819 local-safe (tuned cloud pick: deepseek-v4-pro:cloud, §17.2239)
    model_cloud_heavy: str = "qwen3.5:latest"  # §17.819 local-safe: escalation target = biggest local tag
    model_cloud_alt: str = "qwen3.5:latest"  # §17.819 local-safe (tuned cloud pick: deepseek-v4-pro:cloud, §17.1624)
    model_fallback: str = "qwen3.5:latest"

    # §17.547 — models that do NOT reliably emit native `tool_calls`. qwen3.5
    # thinking models put their answer in content/thinking and never populate
    # message.tool_calls over Ollama's /api/chat, so a 100% tool-call miss was
    # measured for research extraction (role=model_verifier=qwen3.5:397b-cloud).
    # model_router.tool_call routes any model whose id contains one of these
    # substrings (case-insensitive) through the JSON-coaxing fallback instead of
    # the native path, even though the Ollama provider advertises
    # supports_native_tools=True (that flag is provider-wide, not per-model).
    tool_call_coax_models: list[str] = Field(default_factory=lambda: ["qwen3.5"])
    # §17.547 — min token budget for coaxed tool calls on a thinking model. Such
    # models spend tokens reasoning before emitting the JSON, so a tight caller
    # budget (research extraction passes 1024) can be consumed by reasoning
    # alone → empty output → entries=0. Floor it so the JSON survives. Only
    # applied to tool_call_coax_models; other coaxed calls keep the caller value.
    tool_call_coax_min_tokens: int = Field(default=4096, ge=512, le=32768)
    # §17.1986 — the ceiling for the ONE redraw of a reply cut at its token budget that must be whole (a structured
    # reply via tool_call / generate_json, or a generate/chat called with whole=True — JSON, code, a script): the
    # redraw gets twice the cut draw's budget, never more than this.
    cut_reply_redraw_max_tokens: int = Field(default=16384, ge=1024, le=65536)

    # Per-role provider routing (Sprint E). Each role names which backend
    # serves it; default "ollama" preserves pre-Sprint-E behavior. Override
    # with MODEL_<ROLE>_PROVIDER env vars. The reranker is exempt — it runs
    # as a CrossEncoder singleton outside the provider system. Any value
    # other than a registered provider raises ProviderError at call time
    # via app.providers.provider_for_role.
    # §17.349 — typed as Literal[ProviderName] so a typo in .env
    # (e.g. MODEL_GENERAL_PROVIDER=anthrpoic) fails Pydantic validation
    # at orchestrator boot with the full list of valid choices, instead
    # of silently returning ProviderError at first dispatch.
    # §17.2157 — None (unset) is the default: an unset role follows
    # ``model_default_provider`` (§17.900, PUT /models/default-provider). With a
    # truthy "ollama" default the global switch could never be reached.
    # Resolve a role's backend through ``role_provider_name``, never the raw field.
    model_general_provider: ProviderName | None = None
    model_verifier_provider: ProviderName | None = None
    model_research_extract_provider: ProviderName | None = None
    model_coder_provider: ProviderName | None = None
    # §17.791 — native triage/synthesis model (mirrors the OWUI pipeline's live
    # triage_model). A thinking model; the native path strips <think> and uses a
    # generous max_tokens so it doesn't return empty-after-strip.
    # §17.1002 — this still read qwen3.5:397b-cloud, the pin §17.997 REPLACED.
    # Caught by the preset<->config sync test on its first run, which is the
    # fourth stale tuned-pick comment in this arc (§17.994 fixed two, §17.995 a
    # third). On its own gate qwen3.5:397b scored 6/10 at 55.9s and returned
    # success=True with an EMPTY body on the first turn of a new chat; gemma4 is
    # 10/10 at 1.03s.
    model_triage: str = "qwen3:4b"  # §17.819 local-safe (tuned cloud pick: gemma4:cloud, §17.997)
    model_triage_provider: ProviderName | None = None
    # §17.791 — triage history window (turns). Pins every user turn (facts) +
    # the last N turns to bound CPU-only thinking-model latency. Mirror of the
    # pipeline valve triage_history_window.
    triage_history_window: int = Field(default=8, ge=1, le=100)
    model_router_provider: ProviderName | None = None
    model_fallback_provider: ProviderName | None = None
    model_cloud_heavy_provider: ProviderName | None = None
    model_cloud_alt_provider: ProviderName | None = None
    model_embedder_pipeline_provider: ProviderName | None = None

    # OpenAI-compatible provider config (Sprint F). The base URL defaults to
    # api.openai.com but can be overridden to point at any OpenAI-compatible
    # endpoint (vLLM, LocalAI, Ollama OpenAI-mode, ...) — one provider, many
    # backends. The provider raises ProviderUnavailableError at call time if
    # the key is empty when it's actually needed, so leaving the key blank
    # while no role is bound to "openai" is fine.
    openai_api_key: SecretStr = SecretStr("")
    openai_base_url: str = "https://api.openai.com/v1"
    openai_timeout: int = Field(default=600, ge=1, le=86400)

    # Anthropic provider config (§17.345). Key blank by default — provider
    # raises ProviderUnavailableError at call time only if a role is bound
    # to "anthropic" while the key is empty, mirroring OpenAIProvider.
    # ``anthropic_version`` pins the API version header (current GA value
    # since 2023; bump only when migrating to a new API version with a
    # tested code path). ``anthropic_prompt_caching`` toggles automatic
    # ephemeral caching of the system block — on by default because this
    # is a high-volume routing path; turn off if you need byte-identical
    # request shape (e.g. for replay).
    anthropic_api_key: SecretStr = SecretStr("")
    anthropic_base_url: str = "https://api.anthropic.com/v1"
    anthropic_timeout: int = Field(default=600, ge=1, le=86400)
    anthropic_version: str = "2023-06-01"
    anthropic_prompt_caching: bool = True
    openai_organization: str = ""

    # §17.900 — HuggingFace Inference provider. HF's router speaks the OpenAI
    # chat-completions dialect, so HuggingFaceProvider subclasses the OpenAI one
    # and only swaps credentials/base URL. Note this is for HOSTED inference; a
    # GGUF model DOWNLOADED from HF is pulled into Ollama
    # (`ollama pull hf.co/<user>/<repo>`) and is an ordinary Ollama tag.
    huggingface_api_key: SecretStr = SecretStr("")
    huggingface_base_url: str = "https://router.huggingface.co/v1"
    huggingface_inference_timeout: int = Field(default=600, ge=1, le=86400)

    # §17.900 — the fallback provider for any role with no explicit
    # MODEL_<ROLE>_PROVIDER and no stored override. Lets an operator move the
    # whole engine onto Claude or GPT with one switch, then pin the cheap roles
    # back to local — which is what the per-role fields above were built for.
    model_default_provider: ProviderName = "ollama"

    # §17.900 — secret used to derive the Fernet key that encrypts provider API
    # keys at rest (app/utils/secrets.py). Blank falls back to SCAFFOLD_API_KEY,
    # so a fresh install needs nothing extra; set this when you want credential
    # encryption decoupled from API-key rotation. Rotating it makes stored
    # ciphertexts unreadable — they degrade to "reconnect this provider", never
    # to an error.
    scaffold_secret_key: SecretStr = SecretStr("")

    # §17.773 — grammar-constrained decoding (structured outputs). When a caller
    # passes ``response_schema=`` to model_router.generate/chat (or uses
    # ``generate_json``), the JSON Schema is threaded to the backend's native
    # constraint (Ollama ``format``, OpenAI ``response_format`` json_schema,
    # Anthropic ``output_config.format``) so the model emits schema-valid JSON at
    # decode time instead of relying on post-hoc json_repair.
    #
    # The master valve is PROVIDER-AWARE (gated in model_router via each
    # provider's ``supports_structured_outputs`` flag): when ON, the constraint is
    # applied ONLY to backends that actually enforce it — OpenAI and Anthropic —
    # and silently dropped for others (cloud-proxied Ollama ignores it, per the
    # §17.773 live smoke), which then fall back to the json_repair path exactly as
    # before. So turning this on is safe: it "applies only when it bites."
    # Default OFF (conservative + no OpenAI/Anthropic key smoke yet); flip on once
    # a role is bound to OpenAI/Anthropic. When OFF the schema is dropped and
    # behavior is byte-identical to the pre-§17.773 path.
    structured_outputs_enabled: bool = Field(default=False)

    # §17.1111 (Phase 1 ledger L-3) — adaptive think-off. A reasoning model
    # whose chain-of-thought eats num_predict returns done_reason='length'
    # with nothing usable; the §17.1053/§17.876 rescues switch that ONE call to
    # think=False only after the wasted draw. Once a model has starved
    # `think_off_after_starved_draws` times within `think_off_window_minutes`,
    # every call that leaves `think` unset gets think=False on the FIRST draw
    # (explicit think= is never overridden). The window decays. See
    # app/utils/think_policy.py; the flip logs `think_policy_flipped`.
    # §17.2236 — the policy is kept per CALL SITE (call_kind × model), not per model, and it outlives a restart: a
    # starved draw is a row in llm_call_logs (`starved`), read back once per process. Live 2026-12-04..05 the
    # verifier model starved at the citation checker on 5 of 7 calls (two wasted draws each, 25-50 s apiece) while
    # its other call sites did not; per model, one site's starvation switched thinking off at every site, and the
    # 60-minute in-memory window had forgotten each starvation before the next call came (calls 30-180 min apart).
    # The window is a day: per call site, starvation is structural (that prompt on that model), and a site whose
    # window drains gets its chain-of-thought back and is measured again.
    think_off_adaptive_enabled: bool = True
    think_off_after_starved_draws: int = Field(default=2, ge=1, le=50)
    think_off_window_minutes: int = Field(default=1440, ge=1, le=10080)
    # §17.2237 — the same memory for a reply CUT at its budget with content (done_reason='length'): a call site whose
    # structured / whole replies were cut `cut_budget_after_cut_draws` times inside the window draws its FIRST draw at
    # the §17.1986 redraw budget instead of paying a cut draw before every redraw. Live: inkling-2-small at research
    # extraction was cut on 393 of 1,061 first draws at 4,096 tokens (5,640 s of cut draws, each then redrawn at 8,192).
    # A larger num_predict costs nothing on a reply that stops on its own.
    cut_budget_adaptive_enabled: bool = True
    cut_budget_after_cut_draws: int = Field(default=2, ge=1, le=50)
    # §17.773 — opt-in override to ALSO apply the constraint on Ollama. Default
    # OFF because the cloud proxy ignores ``format`` (live smoke); flip ON only in
    # a deployment whose Ollama roles run LOCAL models (llama.cpp enforces GBNF
    # grammars). No-op unless ``structured_outputs_enabled`` is also ON.
    structured_outputs_ollama_enabled: bool = Field(default=False)

    # Timeouts (seconds)
    cloud_timeout: int = Field(default=3600, ge=1, le=86400)
    local_timeout: int = Field(default=1800, ge=1, le=86400)
    verify_timeout_seconds: int = Field(default=120, ge=1, le=3600)
    # §17.1751 — the verifier's own completion budget. The router default (4096) starved it: live 2026-10-22 (job
    # 2772acae T3), glm-5.3-flash spent all 4096 tokens deliberating in all six draws and returned no verdict, so the step
    # failed on "verifier produced no tool call" without its output ever being judged (18 such failures in 30 days).
    # Replayed with 12k it answered in 4030 and 5831 tokens (a correct FAIL). Think-off does not help this model -- it
    # reasons in visible content instead and starves the same.
    verifier_max_tokens: int = Field(default=12288, ge=512, le=65536)
    # §17.1844 — the role asked once when the verifier returns no verdict (empty: fail as before). The coder: a
    # different model from the verifier, and from the one that writes the lab's code (`model_general`).
    verifier_fallback_role: str = Field(default="model_coder")
    max_retries: int = Field(default=3, ge=0, le=20)
    # §17.428 — deterministic Python-syntax gate for CodeGen node output.
    # Runs before the (lenient) LLM verifier; a fenced ```python block that
    # fails ast.parse downgrades the node to 'failed' so the retry loop
    # surfaces the SyntaxError. Default on (fail-closed posture); flip to
    # False via CODEGEN_SYNTAX_GATE_ENABLED to disable. See
    # app/modules/execution_codegen_gate.py.
    codegen_syntax_gate_enabled: bool = Field(default=True)
    # §17.429 — route CodeGen nodes through a stricter, code-reviewer verifier
    # (semantics + completeness + upstream-signature consistency + brief-spec
    # coverage) instead of the generic lenient presence-checker. Gets the brief
    # goal + upstream sibling code as context. Default on; flip to False via
    # CODEGEN_VERIFIER_STRICT to fall back to the generic verifier if it ever
    # over-rejects. See app/modules/execution_verify._verify_codegen_output.
    codegen_verifier_strict: bool = Field(default=True)

    # §17.140 — ngspice sidecar (scaffold-ngspice). Reachable over the
    # ai-network bridge. The sidecar enforces its own per-run timeout
    # (caps the ngspice subprocess); the client timeout below is the
    # HTTP read-timeout safety net and must exceed the per-run cap.
    ngspice_url: str = "http://scaffold-ngspice:8001"
    ngspice_run_timeout_s: float = Field(default=30.0, gt=0.0, le=600.0)
    ngspice_http_timeout_s: float = Field(default=620.0, gt=0.0, le=3600.0)

    # §17.141 — Verilator sidecar (scaffold-verilator). Two timeouts:
    # one for the build phase (verilator + g++ compile) and one for the
    # simulation run. HTTP timeout must exceed (build + run) so the
    # sidecar always wins the timeout race and returns a typed result
    # rather than letting httpx raise ReadTimeout out from under us.
    verilator_url: str = "http://scaffold-verilator:8002"
    verilator_run_timeout_s: float = Field(default=60.0, gt=0.0, le=1800.0)
    verilator_build_timeout_s: float = Field(default=120.0, gt=0.0, le=1800.0)
    verilator_http_timeout_s: float = Field(default=2000.0, gt=0.0, le=7200.0)

    # §17.142 — SymbiYosys sidecar. Single timeout — sby's pipeline is
    # one synchronous run that internally drives yosys + the SMT solver.
    # HTTP timeout must exceed run_timeout_s (sby's own timeout)
    # comfortably so the sidecar's typed TIMEOUT verdict wins over
    # httpx ReadTimeout.
    symbiyosys_url: str = "http://scaffold-symbiyosys:8003"
    symbiyosys_run_timeout_s: float = Field(default=120.0, gt=0.0, le=3600.0)
    symbiyosys_http_timeout_s: float = Field(default=3700.0, gt=0.0, le=7200.0)

    # §17.414 — formal-verify stage (symbiyosys-in-the-loop). Closed-loop
    # repair budget mirrors device_sizing_max_iterations; mode/depth are the
    # sby defaults the stage passes through to run_symbiyosys.
    formal_verify_max_iterations: int = Field(default=3, ge=1, le=10)
    formal_verify_mode: str = "bmc"
    formal_verify_depth: int = Field(default=20, ge=1, le=200)

    # Research agent
    # §17.686 — drastically raised for goal-completion depth: research runs until
    # gap-analysis reports full coverage OR the iteration ceiling, so higher caps
    # let a complex goal research to completion while a simple one still stops
    # early. iters 3→10, queries 12→40, urls/iter 30→100, ideation 5→15.
    research_max_iterations: int = Field(default=10, ge=1, le=20)
    research_max_queries: int = Field(default=40, ge=1, le=50)
    # §17.837 (plan 8.2 / audit M10) — apply the §17.729 relevance gate
    # (relevant_search_results: drop results sharing NO distinctive token with
    # the query) to the PRIMARY research path, _search_queries. The gate
    # already defends the assist + execution SearXNG paths; research — the
    # heaviest consumer — was the gap. Default ON since v1.4.0: the golden-eval
    # A/B (2026-08-26, 12 golden-derived queries against live SearXNG) kept
    # 120/120 results — a no-op on healthy engines, and the drop behavior is
    # unit-tested + live-proven on the assist/exec paths. Conservative by
    # construction — an all-filler query keeps everything.
    research_relevance_gate_enabled: bool = True
    ideation_max_queries: int = Field(default=15, ge=1, le=50)
    ideation_max_distill_results: int = Field(default=15, ge=1, le=200)
    # §17.802 — per-iteration URL fetch cap, DEPTH-SCALED (was a flat 100).
    # Governs total fetch VOLUME per iteration (breadth / cost / wall-time); peak
    # memory is bounded separately by research_fetch_concurrency (§17.801). Lean
    # shallow base with increasing degrees for deeper runs. Overridable via
    # RESEARCH_MAX_URLS_{SHALLOW,MEDIUM,DEEP}. Resolve with research_max_urls_for_depth().
    research_max_urls_shallow: int = Field(default=30, ge=1, le=200)
    research_max_urls_medium: int = Field(default=60, ge=1, le=200)
    research_max_urls_deep: int = Field(default=90, ge=1, le=200)
    research_searxng_delay: float = Field(default=1.5, ge=0.0, le=60.0)
    # §17.549 — soft recency: append the current year to search queries that
    # don't already name one, biasing SearXNG toward fresh results without a
    # hard time_range filter. Set false to restore pre-§17.549 query text.
    research_recency_query_boost: bool = True
    # §17.543 — max concurrent SearXNG searches per iteration. The delay above
    # is held inside each slot as a cooldown, so effective request rate is
    # ~concurrency / delay. Keep small to stay polite to upstream engines.
    research_searxng_concurrency: int = Field(default=3, ge=1, le=8)
    research_chunk_size: int = Field(default=1500, ge=100, le=50000)
    research_timeout: int = Field(default=3600, ge=1, le=86400)
    github_token: SecretStr = SecretStr("")
    github_max_files: int = Field(default=50, ge=1, le=1000)
    # §17.2154 — a tree blob larger than this is skipped (the tree listing carries
    # each blob's size), so one huge file can't be buffered + base64-decoded + parsed.
    github_max_blob_bytes: int = Field(default=1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    github_max_issues: int = Field(default=25, ge=0, le=200)
    github_max_releases: int = Field(default=10, ge=0, le=100)
    github_max_discussions: int = Field(default=25, ge=0, le=200)
    github_min_issue_reactions: int = Field(default=2, ge=0, le=1000)
    github_blob_concurrency: int = Field(default=8, ge=1, le=64)
    github_timeout: int = Field(default=30, ge=1, le=300)
    github_api_base: str = "https://api.github.com"

    # Hugging Face Hub. Token optional — public model/dataset/paper/space
    # access works unauthenticated; token raises the rate limit ceiling.
    huggingface_token: SecretStr = SecretStr("")
    huggingface_timeout: int = Field(default=30, ge=1, le=300)
    huggingface_api_base: str = "https://huggingface.co"
    # Audit M6 — Redis cache for /repos/{o}/{r}/git/trees/{b} responses.
    # Cache is keyed by (owner, repo, branch) and stores (etag, blobs,
    # truncated). On hit, an If-None-Match header is sent so GitHub can
    # return 304 (which doesn't count against the rate limit) when the
    # tree hasn't changed. 0 disables the cache (forces every call to
    # be a live API hit). Default 30 min covers the burst case (someone
    # iterating on `/research`) without holding entries forever.
    github_tree_cache_ttl_seconds: int = Field(default=1800, ge=0, le=86400)
    openapi_max_endpoints: int = Field(default=200, ge=1, le=5000)
    openapi_max_params_per_endpoint: int = Field(default=50, ge=1, le=500)
    openapi_timeout: int = Field(default=30, ge=1, le=300)
    # §17.2150 — an OpenAPI spec is fetched through the bounded fetcher (byte cap)
    # and refused when its tree, with YAML aliases and internal $refs expanded,
    # exceeds this many nodes: a 318-byte 7-level alias YAML expanded to 58 MB.
    openapi_max_spec_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=200 * 1024 * 1024)
    openapi_max_spec_nodes: int = Field(default=2_000_000, ge=1000, le=50_000_000)

    # GT pipeline
    gt_github_owner: str = "LocketKeyLLC"
    gt_github_repo: str = "smokieRAGs"
    gt_github_branch: str = "main"
    gt_stats_scan_limit: int = Field(default=16384, ge=1, le=16384)

    # Research agent — fetch caps & concurrency
    research_max_url_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    research_max_pdf_bytes: int = Field(default=20 * 1024 * 1024, ge=1024, le=500 * 1024 * 1024)
    # §17.801 — lowered 5 → 3. `_fetch_and_extract` holds this semaphore across
    # BOTH the HTTP fetch AND the trafilatura/lxml parse (whose in-RAM tree runs
    # many× the raw HTML), so peak fetch memory ≈ concurrency × (research_max_url_bytes
    # + parse overhead). At 5 × 5 MB pages the topic-mode fan-out spiked the 6 GB
    # orchestrator into a cgroup memory-kill mid-run (§17.800: exit 0 / OOMKilled
    # false / SSE severed / session orphaned). 3 cuts the peak ~40% while keeping
    # useful parallelism; overridable via RESEARCH_FETCH_CONCURRENCY.
    research_fetch_concurrency: int = Field(default=3, ge=1, le=100)
    # §17.1066 — on a 403/429 from the plain fetch, retry ONCE with a browser
    # TLS/HTTP2 fingerprint (curl_cffi). Live 2026-09-13: Stack Overflow, Ask
    # Ubuntu, Super User, Medium and Quora all 403'd the plain client — the
    # pages most likely to hold the fix for a shell error silently dropped out
    # of the citation set. Same SSRF check, same byte cap, same timeout.
    # §17.1069 — per-host pacing: minimum seconds between request STARTS to one
    # host (bursts against one host queue; other hosts proceed), and the base
    # cooldown after a 403/429 (doubles per repeat, capped at 120 s) during
    # which that host is refused up front. 0 disables pacing.
    research_fetch_host_min_interval_s: float = Field(default=0.75, ge=0.0, le=30.0)
    research_fetch_host_cooldown_s: float = Field(default=2.0, ge=0.0, le=600.0)
    research_fetch_impersonate_enabled: bool = True
    research_fetch_impersonate_profile: str = "chrome"
    research_fetch_timeout: int = Field(default=15, ge=1, le=300)
    research_url_fetch_timeout: int = Field(default=30, ge=1, le=300)
    # §17.2151 — the httpx timeouts above are PER OPERATION (connect, each read):
    # a host dripping one byte every 14 s never trips them and held a
    # research_fetch_concurrency slot for as long as it liked. This is the
    # wall-clock bound on one outbound fetch (every redirect hop + the body).
    research_fetch_total_deadline_s: float = Field(default=45.0, ge=1.0, le=600.0)
    # §17.2152 — redirects are followed hop by hop by app.utils.safe_fetch (each
    # hop's host checked BEFORE it is requested); this caps the hops.
    research_fetch_max_redirects: int = Field(default=5, ge=0, le=20)
    # §17.448 (Phase B / B1) — RAGAS-inspired faithfulness scoring of research
    # summaries against the collected sources. Default-OFF: it adds one LLM
    # tool-call per research run (cost), and is fail-soft so flag-off = unchanged
    # behaviour. faithfulness_model_role picks which role scores it.
    faithfulness_check_enabled: bool = False
    faithfulness_model_role: str = "model_verifier"
    # §17.798 — citation faithfulness (per-citation ATTRIBUTION). Where B1
    # faithfulness scores a claim against the whole context blob, this checks
    # whether each inline `[n]` citation's SPECIFIC source supports the sentence
    # it's attached to (ALCE citation precision). Extends the same black-box /
    # fail-soft lineage as faithfulness + CoVe; wired into the eval gate
    # (score_retrieval.py --citation-faithfulness + the live gate test).
    # Default ON (§17.2058: the code default is the deployed one); one LLM judge-call per scored answer.
    citation_faithfulness_check_enabled: bool = True
    citation_faithfulness_model_role: str = "model_verifier"
    # §17.2220 — a research summary whose citation-faithfulness score is BELOW
    # this is regenerated ONCE with the unsupported citations named, re-scored,
    # and the better-scoring text kept. 0 = off. Live 2026-12-05: a run
    # delivered 0.60. Off by default until a before/after on real runs is
    # measured (one extra summary + one judge call, only on a low score).
    research_citation_regen_below: float = Field(default=0.0, ge=0.0, le=1.0)
    # §17.2260 — when gap analysis names NO further query while coverage is
    # still BELOW this fraction (0.7 = 70%) and iterations remain, the loop
    # turns the reported uncovered facets into follow-up queries (deterministic:
    # facet keywords + topic anchor terms; one bounded decompose call only when
    # no facet is known) instead of stopping. Live 2026-10-18/19: ce31a443 (deep)
    # stopped at 2/6 on 55%, 5f3aeb19 (medium) at 2/3 on 65%. 0 = off (code
    # default); the operator enables it in .env after review.
    research_gap_followup_below: float = Field(default=0.0, ge=0.0, le=1.0)
    # §17.2260 — at most this many follow-up rounds per run; a follow-up
    # iteration that adds no coverage stops the run (stop_reason
    # gap_followup_no_gain).
    research_gap_followup_max: int = Field(default=1, ge=0, le=5)
    # §17.2216 — when the LLM extract of a fetched page/snippet batch fails,
    # the old behaviour ingested the RAW chunks (source_type=community):
    # measured 2026-12-06, 212 of 361 Jellyfin rows in toon_v2 were such raw
    # chunks, 30 of them GitHub page chrome ("You signed in with another
    # tab…"). False = a failed batch is counted and dropped, never ingested.
    research_ingest_raw_on_extract_failure: bool = False
    # §17.662 — after a research run, surface a small set of user-tailored
    # decision OPTIONS ("branch out into choices that suit the user's needs")
    # when the topic is decision-shaped. ONLY-WHEN-APPLICABLE: the model returns
    # has_options=false for a straightforward factual/single-answer topic, so no
    # choices are fabricated. One LLM tool-call per run; fail-soft (an error or a
    # disabled flag → no options block, unchanged summary). Default ON.
    research_options_enabled: bool = True
    research_options_model_role: str = "model_general"
    research_options_max: int = 4
    # §17.569 — grounding gate: faithfulness-score the SYNTHESIZED job
    # deliverable against the source node-work (the W.7 synthesis can introduce
    # claims not in the work — the §17.522 drift). Default ON, FLAG-ONLY: when
    # score < grounding_min_score it prepends a ⚠️ banner + records
    # jobs.metadata.grounding; it NEVER blocks delivery, and is fail-soft (a
    # scorer miss → no banner). Only runs on synthesized text (verbatim
    # CodeGen/Shell skip synthesis). Reuses faithfulness_model_role for scoring.
    grounding_gate_enabled: bool = True
    grounding_min_score: float = Field(default=0.7, ge=0.0, le=1.0)
    # §17.570 — grounding LOOP (detect → correct). Upgrades the §17.569 gate
    # from flag-only to self-correcting via CoVe (cove_revise).
    # grounding_correct_enabled (default ON): when the deliverable scores below
    # grounding_min_score, CoVe-revise it + re-score before deciding to banner —
    # so a low deliverable auto-corrects rather than just warning. Fail-soft.
    # node_grounding_enabled (default OFF, opt-in): per-node detect+correct pass
    # — score each groundable node's output against its upstream evidence and
    # CoVe-revise in place when it drifts, fixing it before it propagates
    # downstream. Adds ~1 verifier call per groundable node (CPU-bound cost), so
    # default-off. Both reuse grounding_min_score + cove_model_role.
    grounding_correct_enabled: bool = True
    node_grounding_enabled: bool = False
    # §17.576 — learning flywheel (default ON (§17.2058: the code default is the deployed one)). When a
    # job completes with grounding ≥ exemplar_min_grounding, its deliverable is
    # ingested into RAG tagged source_type="exemplar"; at DAG-plan time, similar
    # exemplars are retrieved + injected as few-shot "proven prior solutions".
    # Pollution guard: the grounding threshold + RAG's 3-tier dedup. Fail-soft.
    exemplar_ingest_enabled: bool = True
    exemplar_min_grounding: float = Field(default=0.85, ge=0.0, le=1.0)
    exemplar_retrieval_enabled: bool = False
    exemplar_retrieval_top_k: int = Field(default=2, ge=1, le=10)
    # §17.2076 — the cleanup cycle deletes exemplars whose job no longer exists
    # (`job_missing`) at most once per interval (the first cycle after start only
    # arms the timer). ON: a withdrawal lost at shutdown or failed while Milvus
    # was down otherwise stays a retrievable source until someone runs
    # scripts/withdraw_orphan_exemplars.py; the pass is one Strong query of the
    # tens of exemplar rows + one jobs lookup. Refuses when the database holds
    # none of the corpus's exemplar jobs (a database that did not write it).
    exemplar_orphan_sweep_enabled: bool = True
    exemplar_orphan_sweep_interval_seconds: int = Field(default=3600, ge=60, le=7 * 86400)
    # §17.577 — adaptive escalation ladder (opt-in, default OFF). When a node
    # fails and is retried, escalate the model per retry rung: retry N uses
    # node_escalation_order[N-1] (clamped to the last rung). Implemented in
    # retry_failed_node (sets the node's assigned_model on reset), so it works
    # for BOTH the serial and parallel re-execution paths. node_escalation_to_assist:
    # when retries are exhausted, hand the job to Assist Mode (final human rung)
    # instead of just failing. Both fail-soft.
    node_escalation_enabled: bool = False
    node_escalation_order: list[str] = Field(default_factory=lambda: ["model_cloud_heavy"])
    node_escalation_to_assist: bool = False
    # §17.578 — best-of-N for DELIVERABLE nodes (opt-in, default OFF). Generate N
    # candidates concurrently, judge each by grounding (faithfulness vs the node's
    # upstream evidence), keep the best; the normal verifier then runs on the
    # winner. Deliverable nodes only (few) to bound the N× cost; non-CodeGen/Shell
    # with upstream evidence. Fail-soft (any error → single candidate).
    best_of_n_enabled: bool = False
    best_of_n_count: int = Field(default=2, ge=2, le=4)
    # §17.452 (Phase C) — Chain-of-Verification revision of research summaries
    # (draft → verification questions → independent answers → revise). Where
    # faithfulness *scores*, CoVe *corrects*. Default-OFF: it adds ~3 LLM calls
    # per research run (cost); fail-soft, so flag-off = unchanged behaviour.
    cove_check_enabled: bool = False
    cove_model_role: str = "model_verifier"
    # §17.406 — bound the CPU-bound pypdf/pdfplumber extract so a corrupt or
    # adversarially large PDF can't hang the research session indefinitely.
    # wait_for cancels the awaiting coroutine on timeout (the off-loop thread
    # keeps running until the lib returns — Python can't kill threads — but the
    # session fails cleanly instead of blocking forever).
    research_pdf_extract_timeout: int = Field(default=120, ge=1, le=600)
    # §17.2930 — wall-clock limit on one fetched page's text extraction (trafilatura + the JSON/XML/OpenAPI outline),
    # which runs in a child process killed at this deadline (app/utils/page_extract.py). Measured: a 5 MB page of
    # plain paragraphs took 182 s in trafilatura; ordinary pages take well under a second.
    research_page_extract_timeout: int = Field(default=30, ge=1, le=600)
    research_heartbeat_interval: int = Field(default=8, ge=1, le=120)
    research_max_entry_chars: int = Field(default=8000, ge=100, le=100000)
    # §17.97 — global request body size cap (applies to all routes except
    # /research/pdf which has its own larger cap). 2 MB covers every
    # legitimate JSON body the orchestrator currently accepts; over that
    # is almost certainly a malformed or oversized payload.
    max_request_body_bytes: int = Field(default=2 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    # §17.2602 — Postgres per-session limits for the engine's own connections (asyncpg `server_settings`, applied
    # at connect; 0 = no limit, Postgres's default). Live before this: all three were 0, so a runaway query or a
    # handler that left a transaction open across a stream held its connection, its snapshot and its locks
    # forever, and a migration's ALTER TABLE queued behind it while every later query on that table queued
    # behind the ALTER. The defaults sit well above the longest legitimate work measured in the code: execution
    # uses short-lived sessions; the longest request-scoped hold is the synchronous /ideate refine (100-547 s);
    # no statement the engine runs is meant to take minutes. lock_timeout stays off for the app (row locks
    # taken FOR UPDATE wait for each other by design); migrations get their own (below).
    db_statement_timeout_ms: int = Field(default=300_000, ge=0, le=86_400_000)
    db_idle_in_transaction_timeout_ms: int = Field(default=1_800_000, ge=0, le=86_400_000)
    db_lock_timeout_ms: int = Field(default=0, ge=0, le=3_600_000)
    # §17.2602 — a migration waiting this long for a lock gives up (loudly; startup migrations are fail-soft)
    # instead of queueing every later query on the table behind its ALTER. Statement time is unbounded for them.
    db_migration_lock_timeout_ms: int = Field(default=60_000, ge=0, le=3_600_000)
    # §17.2602 — how long a request waits for a pooled connection before failing (SQLAlchemy's default, explicit)
    db_pool_timeout_s: int = Field(default=30, ge=1, le=600)
    # §17.2603 — GET /health (unauthenticated) serves one composite result for this long, computed once however
    # many callers poll at the same moment. 0 = probe on every call (the pre-§17.2603 behaviour).
    health_cache_ttl_s: float = Field(default=3.0, ge=0, le=60)
    # §17.2604 — per-key limits on the model-calling routes (app/middleware/rate_limit.py). Admin keys are
    # exempt; 0 turns a limit off.
    rate_limit_expensive_per_minute: int = Field(default=30, ge=0, le=10_000)
    rate_limit_expensive_concurrent_per_key: int = Field(default=4, ge=0, le=1000)
    rate_limit_active_jobs_per_owner: int = Field(default=5, ge=0, le=1000)
    # §17.93 — SSRF guard knob. Default False rejects any /research url:
    # or /research openapi: target whose hostname resolves to a private,
    # loopback, link-local, reserved, or multicast IP. Flip to True ONLY
    # for local-development scenarios where the orchestrator legitimately
    # needs to fetch internal hosts (e.g. an in-cluster OpenAPI spec).
    research_allow_private_hosts: bool = False

    # Research agent — topic → Milvus partition domain
    topic_to_domain: dict[int, str] = {
        1: "llm",
        2: "rag",
        3: "eng",
        4: "eng",
        5: "eng",
        6: "eng",
    }
    default_domain: str = "eng"

    # Stale-job reaper
    # §17.442 — cap raised 1440 → 2880 (48h). node_timeout_seconds caps at
    # 86400s (24h); with the old 1440-min (24h) cap the reaper window could only
    # ever EQUAL a max node_timeout, never exceed it, so a job running a single
    # ~24h node raced the reaper (the `config_timeout_reaper_overlap` warning).
    # The higher cap lets an operator set the reaper window strictly above the
    # node timeout (this host: STALE_THRESHOLD_MINUTES=1560 = 26h, 2h margin).
    stale_threshold_minutes: int = Field(default=30, ge=1, le=2880)
    # §17.442 — caps raised 1440 → 2880 in lockstep with stale_threshold_minutes.
    # The reaper hierarchy invariant requires planning/long_phase >= stale, so
    # lifting stale above a 24h node_timeout means these must be liftable too.
    planning_stale_minutes: int = Field(default=60, ge=1, le=2880)
    long_phase_stale_minutes: int = Field(default=45, ge=1, le=2880)
    # Sprint X.1 — tightened from 7d to 72h (4320 min). 7d was generous
    # but in practice a 3-day stall on a pending confirmation almost
    # always means the operator forgot, and the stuck job is more
    # painful (cluttering /jobs list) than the rare case of a user
    # legitimately waiting longer. Range floor stays at 60 min so
    # operators with shorter SLAs can tighten further.
    awaiting_confirmation_stale_minutes: int = Field(default=4320, ge=60, le=43200)  # 72h default, max 30d
    # Assist Mode: an assist_session with last_activity_at older than this
    # is treated as abandoned and the owning job moves to 'cancelled'.
    # Long default (7d) because manual implementation legitimately spans
    # multiple working days.
    assist_idle_threshold_days: int = Field(default=7, ge=1, le=90)
    # Sprint W.5 — when policy='selective' fires (or 'full'), call the LLM
    # to rewrite prompt_template for affected downstream nodes so their
    # short execution hint reflects the new upstream output. Fail-open:
    # any LLM/parse failure falls back to the legacy reset-only behavior.
    # Disable via assist_replan_regen_enabled=false to skip the LLM call
    # entirely (cost-sensitive deployments, or when legacy behavior is
    # known to be sufficient).
    assist_replan_regen_enabled: bool = True
    assist_replan_regen_max_tokens: int = Field(default=2048, ge=512, le=8192)
    # §17.677 — when the operator raises a plan-affecting note mid-session
    # (constraint/decision/addition/preference), run an LLM impact analysis over
    # the still-pending nodes and surface a proposed plan fix for confirmation
    # ("surface-and-ask", not silent auto-rewrite). Disable to keep notes purely
    # feed-forward-as-text (§17.654 behavior) with no impact analysis.
    assist_note_replan_enabled: bool = True
    # §17.699 — proactive divergence re-plan. On context_only (the default
    # policy), the background verifier already detects when a submitted step's
    # evidence diverges from its plan, but it only sets an invisible
    # `assist_steps.divergence=TRUE` flag — the operator had to notice the plan
    # was wrong themselves and raise a note. When enabled, a MAJOR divergence
    # additionally runs the §17.677 note-impact analyzer over the pending nodes
    # and stages a surface-and-ask proposal (`metadata.pending_replan`,
    # note_kind='divergence'), which /assist next surfaces once. Reuses the
    # note/pivot confirm+apply path end to end. Disable to keep divergence
    # purely observational (the pre-§17.699 behavior).
    assist_divergence_replan_enabled: bool = True
    # §17.486 — Assist Mode guidance layer. When a human claims a step, the
    # engine generates a human-executable walkthrough (copy-paste terminal
    # commands for shell/codegen work, step-by-step instructions for
    # non-coding work) instead of showing only the raw LLM prompt_template.
    #   assist_auto_guide          — generate on every /assist next (cached;
    #                                a re-view does not re-spend). Off = the
    #                                walkthrough is generated only on demand
    #                                via /assist guide.
    #   assist_guide_research      — run a SearXNG/Milvus pre-pass to confirm
    #                                unknowns (versions, flags, package names)
    #                                and cite them. Fail-soft: any failure
    #                                degrades to guidance without research.
    #   assist_guide_model_role    — role resolved by model_router (cloud /
    #                                thinking model by default, like the
    #                                executor). Server-authoritative — not a
    #                                per-request override.
    #   assist_guide_max_tokens    — generous so a thinking model's reasoning
    #                                budget does not starve the content (the
    #                                §17.465 empty-content failure mode).
    assist_auto_guide: bool = True
    assist_guide_research: bool = True
    # §17.1110 (Phase 1 ledger L-1b) — the reranker's share of an assist turn.
    # §17.1109 measured the CPU CrossEncoder at 16–34 s per 10-doc query in the
    # assist research path, paid FOUR times per fix turn (3 guide queries
    # reranked concurrently + the fix need-query): 53 of a 112 s turn's 57
    # non-model seconds. Two knobs, both assist-only (the /rag surface and
    # execution nodes keep rerank_max_candidates):
    #   assist_research_rerank_once   — the guide pre-pass fuses the RRF
    #     shortlists of ALL its queries and reranks the union ONCE against
    #     the step text, instead of once per query. Off → per-query rerank.
    #   assist_rerank_max_candidates  — per-query RRF shortlist handed to the
    #     reranker on assist paths (the fix need-query; each guide query's
    #     contribution to the union). 10 → 5.
    #   assist_rerank_union_candidates — how many of the fused union the
    #     single rerank scores. Union of 3×5 is ≤15; 8 pairs ≈ 13 s here.
    # §17.1125 — 5/8 → 10/16 once §17.1124 made a pair cost 54 ms instead of
    # 1,392. Read-only replay of the REAL guide query sets of 36 operator steps
    # (~/.local/share/playwright-venv/assist_cands_replay.py, live KB): at 5/8
    # the fused union averaged 9.8 docs but only 6.8 were scored; at 10/16 the
    # union is 18.8 and 13.6 are scored, the reranker's top-1 score rises on 10
    # steps and falls on 0 (mean top-3 score 0.774 → 0.788), 33/36 steps gain a
    # doc the 5-deep shortlist never showed it (e.g. `bind-mount-media-lxc`
    # for "Mount media dataset into Jellyfin"). Cost: guide pre-pass p50
    # 739 → 1,340 ms, once per fix turn. Golden set (single-query) unchanged.
    assist_research_rerank_once: bool = True
    assist_rerank_max_candidates: int = Field(default=10, ge=1, le=64)
    assist_rerank_union_candidates: int = Field(default=16, ge=1, le=64)
    # §17.2269/2270 — how the assist ask path queries the local KB
    # (assist_research_lib.kb_retrieval_queries). Measured on the laptop
    # session's 120 real asks (§17.2271): see the sprint log for the numbers.
    #   assist_kb_paste_focus        — a pasted terminal/log turn is searched and
    #     reranked with the step's OPEN/GOAL + ≤3 failure lines, not the paste.
    #   assist_kb_rerank_on_question — the hint biases only the search; the
    #     rerank query is the question (+ ≤150 chars of OPEN/GOAL).
    assist_kb_paste_focus: bool = True
    assist_kb_rerank_on_question: bool = True
    assist_guide_model_role: str = "model_general"
    # §17.2190 — write the NEXT step's walkthrough while the operator works on the current one
    # (app/modules/assist_guide_prefetch.py). Measured: preparing a step's walkthrough was 39% of the operator's
    # wait (32 s each, session 613dd1df). Only a next step that does not depend on the one in progress, one per
    # step, re-checked by fingerprint when reached. Paused for `assist_guide_prefetch_quota_pause_s` after any
    # usage-limit refusal so it never spends the last of a cloud quota.
    assist_guide_prefetch_enabled: bool = True
    assist_guide_prefetch_quota_pause_s: int = Field(default=21600, ge=0)
    # §17.626 — natural-language assist turns. When a chat has an active assist
    # session, plain text is classified into an intent (advance / skip / submit /
    # fix / finalize / pause / question) so the operator drives the whole flow by
    # talking, not by /assist subcommands (the subcommands remain as aliases).
    # A single cheap tool_call per substantive message (obvious verbs like
    # "next"/"skip" are matched deterministically in the pipeline with no LLM).
    # §17.771 (Phase 0) — moved OFF the verifier (kimi) to model_general
    # (deepseek-v4-pro). kimi reliably false-negatives on assist semantics: the
    # §17.677 note-impact analyzer was already forced onto model_general for the
    # same reason, and this classifier's weakness is precisely what the ~8
    # compensating phrase gates in the pipeline exist to patch. model_general
    # does clean native tool-calling on this stack (proven by analyze_note_impact
    # / the §17.632 A/B). Reversible: set ASSIST_CLASSIFY_MODEL_ROLE=model_verifier.
    # Fail-soft: on any classify error the turn falls back to 'question' (the
    # pre-§17.626 guide behavior).
    assist_nl_turns_enabled: bool = True
    assist_classify_model_role: str = "model_general"
    # §17.771 (deferred, now done) — render-path decision suggestion validation.
    # On a DECISION step's first view, guarantee the walkthrough carries a
    # "## My suggestion" lean (parity with the now-decisive commit path); if the
    # model dropped it, generate just that block from the options it produced and
    # append it. Default ON (§17.2058: the code default is the deployed one). Fail-soft.
    assist_decision_suggestion_enforce: bool = True
    # §17.771 — the unified assist decision (`assist_decide.decide_turn`): ONE
    # context-rich call that replaces the fragmented classifier + phrase-gates +
    # track + reroute. THIS server-side flag gates the /decide ENDPOINT (returns
    # 404 when off, §17.810). A SEPARATE pipeline valve of the same name (in
    # `pipelines/scaffold_router/valves.json`) gates whether the pipeline actually
    # DISPATCHES on the Decision — the two are independent despite sharing a name.
    # §17.812 — LIVE behavior is Phase 2 (dispatch on the Decision), with the
    # deterministic shell-error signal re-applied as a VETO post-filter in
    # `_dispatch_decision` and the cascade as the low-confidence/error fallback.
    # (The Phase-1 SHADOW mode — Decision logged for comparison, pipeline unchanged
    # — is historical.) Default ON (§17.2058: the code default is the deployed one).
    assist_unified_decision_enabled: bool = True
    assist_decide_model_role: str = "model_general"
    # §17.1072 — "router" (the model_router tool-call loop with its four retry
    # mechanisms) or "instructor" (schema-validated retries via Ollama's
    # OpenAI-compatible endpoint; falls back to router on any failure). Trial.
    assist_decide_backend: str = "router"
    assist_decide_instructor_retries: int = Field(default=2, ge=0, le=5)
    # §17.1074 — the assist step state machine (assist_step_fsm) guards the
    # write sites that have re-broken the mirror invariant: log-only by
    # default, raise when strict (tests run strict).
    assist_step_fsm_strict: bool = False
    # §17.1076 — procrastinate trial. When on, the compose `queue` worker runs
    # the cleanup sweep as a periodic task and the in-process asyncio loop is
    # NOT started; when off (default) nothing changes.
    queue_enabled: bool = False
    queue_cleanup_cron: str = "*/15 * * * *"
    # §17.1078 — age-based zombie turn-run sweep on the queue (the startup
    # sweep is unconditional; this one only closes runs older than the cap).
    # §17.1092 — split a lumped "validate everything" DAG node into one
    # validation node per check (prompt asks; this enforces). Default on.
    dag_split_validation_enabled: bool = True
    # §17.2209 — state a step's planned `outputs` as its "Done when" in its notes when the notes give none. Changes
    # what every step is judged against, unmeasured on live runs -> default OFF; `planned_outputs` is kept either way.
    dag_outputs_done_when_enabled: bool = False
    # §17.2211 — the DAG planner's sampling temperature (was a literal 0.3). The research proposed 0; that changes
    # every plan, unmeasured -> unchanged default. Measure with `scripts/plan_replay.py --generate` first.
    dag_generation_temperature: float = Field(default=0.3, ge=0.0, le=2.0)
    queue_zombie_run_cron: str = "*/10 * * * *"
    queue_zombie_run_max_age_minutes: int = Field(default=30, ge=5, le=1440)
    # §17.855 (audit "policy migration") — fold the deterministic phrase gates
    # (pivot / help / how-to / shell-result) into the SERVER `/decide` path as a
    # post-filter (`assist_policy.apply_deterministic_overrides`), so the CONFIDENT
    # decision honours the same high-precision vetoes the client cascade applies on
    # fall-through (§17.679 "deterministic gate over the LLM", uniformly). Default
    # ON (§17.2058: the code default is the deployed one); killable via env if live regresses. The client cascade stays the /decide-unavailable fallback.
    assist_decide_deterministic_overrides: bool = True
    # §17.771 (post-verify) — the Phase-1 SHADOW logger, now DECOUPLED from the
    # authority valve above. Once the unified decision is the live authority, the
    # shadow's data-gathering purpose is done: it just fires a redundant
    # model_general call on fall-through turns and writes a diagnostic
    # `[shadow §17.771]` note to the operator's friction log. Gate it on its OWN
    # valve (default OFF) so authority can be on without the shadow touching live
    # sessions; flip on only for a fresh shadow-comparison study.
    assist_shadow_decision_enabled: bool = False
    # §17.771 (Phase 0) — the SUBMIT-path divergence verifier (detect_divergence).
    # Was hardcoded to model_verifier (kimi), whose false-negatives fail SILENT
    # here (no divergence flag, no proposal → under-react). Same lesson as the
    # classifier above and §17.677. Reversible: ASSIST_DIVERGENCE_MODEL_ROLE=...
    assist_divergence_model_role: str = "model_general"
    assist_guide_max_tokens: int = Field(default=8192, ge=512, le=16384)
    assist_guide_max_research_queries: int = Field(default=3, ge=0, le=8)
    # §17.881 — the "stops repeating what already failed" overhaul, three parts:
    # (1) commit-time reconciliation — when a step commits, retire ledger facts
    # the committed outcome contradicts (the ledger otherwise asserts stale
    # mid-troubleshooting states as timeless truth — live: "prowlarr is not
    # installed" surviving the successful install);
    # (2) session playbook — proven-here methods + failed-here approaches
    # derived in the same pass, injected as a BINDING block into every
    # generation (live: the engine guessed radarr.video URLs while its own
    # session had proven the <app>.servarr.com updatefile pattern);
    # (3) repeat-failure escalation (assist_fix_streak_threshold consecutive
    # unresolved fixes on a node) — forced research floor + an explicit
    # "these commands already failed, produce a different approach" section.
    # Default ON (§17.2058: the code default is the deployed one). A test that must not schedule the background reconcile pins
    # it off itself (§17.819: a background scheduler once leaked tasks into 80
    # unrelated tests).
    assist_commit_reconcile_enabled: bool = True
    # §17.941 — raised 12 -> 30 now that `proven` is ELASTIC at render time
    # (render_playbook_block trims it to a share of the memory budget, newest
    # kept). 12 was never a judgement about how many methods are worth
    # remembering; it was a prompt-budget control wearing a store cap's
    # clothes, and it meant a 41-step session forgot methods it had proven.
    # The store now governs memory and the renderer governs the prompt.
    assist_playbook_max: int = Field(default=30, ge=2, le=100)
    # §17.940 — `ruled_out` gets its OWN, larger budget. Both halves of the
    # playbook shared one cap, but they are not worth the same: `proven` is a
    # method that can be re-derived if lost, while `ruled_out` renders as a
    # BINDING prohibition ("Already failed here — do NOT prescribe these
    # again"). Evicting one silently deletes a prohibition and the engine
    # re-prescribes a known-failing approach — the §17.882/906 loop by another
    # route. Same principle as §17.920: negative knowledge survives the cap.
    assist_playbook_ruled_out_max: int = Field(default=30, ge=2, le=100)
    assist_fix_streak_threshold: int = Field(default=2, ge=1, le=5)
    # §17.877 — cached guidance that predates operator work on the step is
    # STALE: re-serving it verbatim ("pct start 102" hours into troubleshooting
    # a running container — the live incident) reads as the engine repeating
    # itself and ignoring everything since. When operator turns on the node are
    # newer than guidance_generated_at, the cache is skipped and the walkthrough
    # regenerates from current session memory. Default ON (correctness fix);
    # disable to restore always-serve-cache.
    assist_guide_stale_cache_refresh: bool = True
    # §17.894 — the §17.877 staleness probe was NODE-scoped: it only counted
    # operator turns on the SAME node. A step guided early and reached much
    # later re-served guidance written against a world that no longer exists.
    # The live incident: T23 ("Install PalWorld server") was guided at 02:44
    # while the plan still said LXC, the plan was then re-planned so T22 built
    # a QEMU *VM*, and when T23 was reached 20h later the cached walkthrough
    # was served verbatim — "pct enter 106" into a container that never
    # existed. Zero operator turns on T23 in between, so node-scoped staleness
    # saw nothing. This widens the probe with two deterministic session-level
    # signals: the project ADVANCED (another node reached done/skipped after
    # the guide was written) or the plan CHANGED (this node or one of its
    # depends_on was edited since). Default ON (correctness fix); disable to
    # keep staleness node-scoped.
    assist_guide_stale_on_advance: bool = True
    # §17.487 — Tier 1 "close the loop". On /assist submit, judge whether the
    # pasted evidence shows the step actually succeeded (catches a pasted
    # error/traceback being recorded as success). Adds one sync tool_call per
    # submit; disable to skip it. When assist_block_on_failed_verify is also
    # true, a 'failed' verdict does NOT mark the node done — the step stays
    # claimable until a clean re-submit. Blocking is ON (§17.2058: the code default is the deployed one); the
    # verdict is always surfaced so the user can act on it regardless.
    assist_verify_on_submit: bool = True
    assist_block_on_failed_verify: bool = True
    # §17.731 — block a commit when the evidence shows the step's DELIVERABLE
    # isn't done yet (verdict 'incomplete'), distinct from a command 'failed'.
    # The live failure: "Install guest OS" was marked done from an ISO-download
    # paste (operator was still at the installer boot menu) — not a failure
    # signal, so the conservative verifier said 'unclear' and it committed,
    # marching the plan two steps past reality. 'incomplete' catches "you did
    # the setup but not the actual task". Conservative by design (the verifier
    # only returns it on affirmative not-done evidence; ambiguity stays
    # 'unclear' → commits). Default ON (§17.2058: the code default is the deployed one). The step stays claimable so the operator finishes it — or
    # `/assist skip` to override a false block.
    assist_block_on_incomplete_verify: bool = True
    # §17.1101 — when a paste doesn't verify against the CURRENT step, match it
    # to the pending step(s) it actually completes (verified against each step's
    # own 'Done when') and commit those. Default ON (§17.2058: the code default is the deployed one). §17.1102 — surface near-duplicate pending steps for dedup.
    assist_evidence_step_match_enabled: bool = True
    assist_evidence_step_match_max_candidates: int = 5
    assist_flag_duplicate_pending_steps: bool = True
    # §17.1016 — block a commit when the verdict is 'unclear' AND the operator's
    # own message says they cannot tell. Surface-verified gap: §17.1014 stopped
    # "i believe it is done but am unsure" counting as a completion CLAIM, which
    # removes the §17.890 exemption — but that exemption only ever applied to a
    # 'failed'/'incomplete' verdict. An evidence-free hedge produces 'unclear',
    # which was never in `_blocked` at all, so the fix was inert for the exact
    # input it was written for. Driving the live API proved it: submitting that
    # sentence to a claimed Shell step returned status=committed with
    # outcome='unclear' and reason "there is no evidence to verify PM2 was
    # installed" — while capturing the fact "PM2 installation status is
    # UNKNOWN/unverified" in the same response.
    #
    # Deliberately NOT "block every 'unclear'": 'unclear' is also the
    # conservative fallback when verification is UNAVAILABLE (model down, parse
    # failure), and §17.731 designed that to never block a submit. Gating on the
    # operator's stated uncertainty keeps a verifier outage non-blocking while
    # catching the case where the human has said, in words, that they do not
    # know. `confirm` (operator_affirmed) still commits — an explicit decision
    # outranks this, a hedge does not. Default ON (§17.2058: the code default is the deployed one).
    assist_block_on_unclear_when_unsure: bool = True
    # §17.490 — after a submit, extract the concrete values the operator
    # actually used (the IP/path/name they filled into a <PLACEHOLDER> the
    # walkthrough emitted) from their evidence and fold them into the session
    # environment, so later steps' walkthroughs are concrete instead of
    # re-emitting the same placeholder. Only fires when the step's cached
    # guidance actually contained placeholders (no LLM call otherwise);
    # fail-soft; only-add-new (never overwrites a value the operator set or a
    # previously-learned one).
    assist_learn_substitutions: bool = True
    # §17.709 — the session FACTS ledger. Substitution-learning only fires when a
    # step's guidance had <PLACEHOLDER> tokens, so an audit/inventory/gather step
    # (real system state, no placeholders) retained NOTHING — later decision steps
    # then fabricated assumptions ("Assumption: Fresh Proxmox VE server") despite
    # the audit. On each substantive submit we now distill durable FACTS about the
    # operator's actual system (installed software/versions, existing
    # users/VMs/pools/storage/network, whether it's a fresh vs existing system,
    # and inconclusive checks — e.g. a command that errored so state is UNKNOWN)
    # into metadata.environment.facts, rendered into EVERY later guidance +
    # decision context (compact, so it survives digest truncation). model_general
    # (a reasoning/extraction task, not verification); fail-soft. Cap keeps the
    # injected block bounded; oldest facts drop first.
    assist_capture_facts_enabled: bool = True
    assist_facts_max: int = Field(default=40, ge=1, le=200)

    # §17.921 — how many times a guide may be redrawn when it presupposes its
    # own step is already complete. The failure is non-deterministic (four live
    # draws on one step: two correct, two wrong), so one redraw is a coin flip;
    # the DETECTOR is reliable, so it is used as an acceptance test. 0 disables
    # the retry and leaves the visible ⚠️ banner.
    assist_guide_presupposed_retries: int = Field(default=3, ge=0, le=5)

    # §17.926 — after this many replies on one step without closing it, the fix
    # prompt re-states the step's definition of done and demands the next action
    # name which unmet criterion it advances. Live: six consecutive replies about
    # `qemu-guest-agent` on a step whose criteria name SSH and a login prompt.
    assist_stalled_step_replies: int = Field(default=5, ge=2, le=20)
    # §17.710 — unified session memory. Master gate + per-stage sub-valves so the
    # refactor rolls out incrementally and each stage A/Bs against today's
    # behavior. Default OFF: `assist_unified_memory_enabled=False` keeps the
    # legacy scattered-channel behavior exactly. Stage A (capture) is inert
    # recording — safe even alone once the master gate is on. Stage B (inject)
    # and C (grounding, warn-only) are toggled independently. `umem_max_chars`
    # bounds the single injected memory block (Stage B). See db/migrations/057.
    # §17.1065 — reranker backend. "local" = the in-process CrossEncoder
    # singleton (CPU-saturating: §17.704 measured ~6 s/query warm, 40 s for
    # three concurrent); "http" = a sidecar speaking the text-embeddings-
    # inference `/rerank` API, reached over HTTP so scoring leaves the event
    # loop's process. The bundled sidecar (compose profile `reranker`, the
    # engine's own image running app.reranker_service) serves the SAME
    # CrossEncoder model — TEI itself cannot load MODEL_RERANKER's `classifier`
    # architecture (verified 2026-09-14) — so the confidence threshold does
    # not move. Falls back local → RRF on any failure.
    reranker_backend: str = "local"
    reranker_url: str = "http://scaffold-reranker:80"
    reranker_timeout_s: float = 60.0
    # §17.1064 — redact credential VALUES in operator turns at the capture
    # funnel (detect-secrets keyword/format plugins + two house regexes; the
    # entropy plugins stay off). Kinds are logged, values never are.
    assist_redact_secrets_enabled: bool = True
    assist_unified_memory_enabled: bool = True   # master gate for §17.710
    assist_umem_capture: bool = True              # Stage A — record raw turns
    assist_umem_inject: bool = True              # Stage B — consolidate + inject
    assist_umem_grounding: bool = False           # Stage C — pre-commit warn on contradiction
    assist_umem_max_chars: int = Field(default=12000, ge=500, le=20000)
    # §17.715 — unconditional per-message DERIVE. §17.710a made CAPTURE
    # unconditional, but the review-and-log step stayed trigger-gated (only
    # skip/question≥6w pivots, explicit notes, and submit-facts). A plan change
    # in a message routed to ask/fix/etc. was captured raw but never derived into
    # the notes/facts guidance injects. When on, EVERY operator message runs one
    # cheap model_general extraction (off the request path, dedup-safe) that logs
    # any plan-relevant note (decision/constraint/addition/preference) or durable
    # fact. Silent scribe — the interactive re-plan surface stays on the explicit
    # pivot path (§17.693). Default ON (§17.2058: the code default is the deployed one).
    assist_umem_derive: bool = True              # §17.715 — derive memory from every turn
    # §17.725 — fact SUPERSESSION. The ledger is append-only and `set_environment`
    # only dedups exact matches, so a new observation that CONTRADICTS an earlier
    # fact left both in the ledger (live: "P40 in group 13" AND "P40 in group 37")
    # and every later prompt grounded on the contradiction. When on, the two
    # distillers (§17.709 submit facts, §17.715 per-turn scribe) are shown the
    # known facts and may echo the ones the new evidence directly contradicts;
    # those verbatim matches are RETRACTED from the ledger as the new facts fold
    # in. The raw assist_turns transcript keeps everything (§17.710a), so a
    # retraction never destroys evidence. Default ON (§17.2058: the code default is the deployed one).
    assist_umem_supersede: bool = True           # §17.725 — retract contradicted facts
    # §17.727 — ledger CONSOLIDATION. §17.725 removes direct contradictions, but
    # redundant same-truth facts still pile up (the live ledger stated the oasis
    # pool three ways), bloating every prompt and burning the §17.722 budget on
    # repetition. When on, a background pass (fired after a fold pushes the
    # ledger past `assist_facts_consolidate_min`, debounced) asks model_general
    # for MERGE GROUPS by index; application is deterministic and lossless by
    # construction — only facts explicitly in a valid ≥2-member group are
    # replaced (at the group's newest position), everything else is untouched,
    # and the raw assist_turns transcript keeps the originals. Default ON (§17.2058: the code default is the deployed one).
    assist_umem_consolidate: bool = True         # §17.727 — merge redundant facts
    assist_facts_consolidate_min: int = Field(default=30, ge=5, le=200)
    # §17.499 — default walkthrough verbosity (terse | normal | detailed).
    # Per-session override via /assist verbose. terse = commands + one-line
    # whys (expert); detailed = explain why each step matters + what to watch
    # for (novice); normal = current behavior (no directive).
    assist_default_verbosity: str = "normal"
    # §17.500 — deep research: for /assist research + /assist fix, fetch & extract
    # the top-N SearXNG result pages (trafilatura, via the research-agent helper)
    # for real doc content instead of search snippets. The auto-guide pre-pass
    # stays snippet-fast (not deep) so walkthroughs don't slow down. 0 = snippet-
    # only everywhere.
    # §17.1032 — 2 → 4. Verified read-only on the operator's session: both live
    # paths fetched ONE page each and dropped it as off-topic (§17.1027's
    # post-fetch relevance filter), so the answer was grounded on the KB alone.
    # Peak memory is bounded by research_fetch_concurrency (§17.801), not by
    # this; each kept page is capped at 2,000 chars in the prompt.
    assist_research_fetch_top_n: int = Field(default=4, ge=0, le=5)
    # §17.1049 — URL substrings never used as a web source. Live: the search
    # engine returned THIS project's own pull-request page, which quoted the
    # operator's question and the engine's earlier wrong answer, and the
    # answer regressed to that wrong shape. A deployment lists its own
    # repository here (JSON list in the env, e.g.
    # RESEARCH_EXCLUDED_URL_PATTERNS='["github.com/org/repo"]'). Independent of
    # this list, a page that quotes the operator's own words verbatim is
    # dropped as an echo of the conversation (`_echoes_operator`).
    research_excluded_url_patterns: list[str] = Field(default_factory=list)
    # §17.650 — project-aware assist Q&A. Both the /assist research ("ask")
    # path and the step-guidance turn were job-BLIND: they answered an operator
    # question with a raw KB/web lookup that carried none of the project's own
    # state (refined brief, the research/plan the DAG already produced, the
    # captured environment). So "how do I connect the two computers" got a
    # generic answer that knew nothing about *these* machines. When enabled, a
    # compact project-wide digest of completed DAG-node outputs is threaded into
    # both paths so the engine relays what the project already established before
    # reaching for the open web. max_chars caps the digest (0 = disabled too).
    assist_job_context_enabled: bool = True
    assist_job_context_max_chars: int = Field(default=6000, ge=0, le=20000)
    # §17.1027 — answer VERIFICATION on the ask and fix paths. After the model
    # answers, every version number / IP / external URL / non-standard port it
    # states is checked against the grounding it was given (sources, facts,
    # notes, the operator's own words), and each `[n]` citation is judged
    # against the source it cites (§17.798's scorer). A failing answer is
    # regenerated ONCE with the unsupported values named; if it still fails,
    # they are listed under a visible warning. `min_citation_score` is the
    # fraction of cited statements that must be supported before the answer is
    # accepted without regeneration.
    assist_answer_verification_enabled: bool = True
    assist_answer_verification_regenerate: bool = True
    assist_answer_min_citation_score: float = Field(default=0.6, ge=0.0, le=1.0)
    # §17.1030 — cap on the session ledger of source-confirmed values.
    assist_sourced_values_max: int = Field(default=200, ge=1, le=2000)
    # §17.1036 — the server-owned approval chain. A job that is `planning`
    # with no plan, no live chain and a marker older than `after_minutes` is
    # resumed by the loop every `interval_seconds` — before the reaper's
    # planning_stale_minutes cancel can reach it.
    advance_chain_enabled: bool = True
    advance_resume_after_minutes: int = Field(default=3, ge=1, le=120)
    advance_resume_interval_seconds: int = Field(default=60, ge=10, le=3600)
    # §17.1038 — plan-level value provenance. After the DAG is generated, every
    # address / port / version / URL a task states is traced to the brief, the
    # operator's request and the research record; a value none of them
    # mentions is kept but marked ASSUMED in the task's notes and carried as
    # `assumed_values`, so the plan can no longer launder a model's guess into
    # downstream provenance (the §17.1034 plan-only tier, closed at its source).
    dag_value_provenance_enabled: bool = True
    # §17.1039 — the evidence layer on the EXECUTOR. `retrieval`: a SearXNG
    # node fetches page content for a need-derived query (task terms + named
    # hardware), ranked by relevance → authority → date and rendered with
    # dates, instead of snippets for its bare title. `verification`: every
    # node output's addresses / ports / versions / URLs are traced to the
    # brief + request, the task text, upstream outputs and the sources; one
    # regeneration with the values named (never for CodeGen); what remains is
    # REPORTED in execution_logs and the node result, not appended to the
    # output (a footer in output_text would be parroted downstream).
    execution_evidence_retrieval_enabled: bool = True
    execution_answer_verification_enabled: bool = True
    # §17.1041 — the COMPILE step: values the deliverable states that no step
    # output or operator text contains (introduced by synthesis), and values
    # carried from steps whose own check left them unverified, are named in a
    # banner at the top of the deliverable and recorded in
    # jobs.metadata.compile_evidence. Deterministic; no rewrite.
    compile_value_check_enabled: bool = True
    # §17.1043 — plan reconciliation. When a step is committed after one or
    # more fix replies, the correction the operator's closing paste confirms
    # (old value → new value, by kind: ip/port/version/url/path) is applied to
    # every PENDING step's task text, cached walkthroughs that mention the old
    # value are regenerated, the correction becomes a ledger fact, and the
    # change is recorded in jobs.metadata.reconciliation. Done steps are never
    # touched. Deterministic; ambiguous candidate sets are logged, not applied.
    plan_reconcile_enabled: bool = True
    # §17.1048 — after a confirmed fix, a model may PROPOSE exact phrase rewrites
    # of pending steps (method changes value pairing cannot see); each must be
    # grounded in the fix reply / closing paste, and is only STAGED for the
    # operator to confirm — one model call per fix-confirmed commit.
    plan_reconcile_model_proposals_enabled: bool = True
    # §17.1050 — the state check: stop the walkthrough, verify the ledger's
    # claims (done steps, facts, pins) with one read-only script, retract what
    # is contradicted, stage repairs/reopens for the operator to confirm.
    # Offered automatically once `after_fixes` fixes on one step have not
    # resolved it (never forced); also the 🩺 button / "verify state".
    assist_state_check_enabled: bool = True
    # §17.1077 — the opt-in local runner. Name of a registered `mcp_servers`
    # entry the operator runs on THEIR machine (scripts/local_runner_mcp.py);
    # when set, the state check executes its read-only probes through it
    # instead of asking for a paste. Empty = off (the default, and the tenet).
    assist_local_runner_server: str = ""
    assist_state_check_after_fixes: int = Field(default=3, ge=1, le=20)
    # §17.1138 (ledger L-4) — probes per paste-back script. The 09-19 check
    # handed the operator 47 commands in one block and came back 43 unknown;
    # a partial paste no longer resolves everything unanswered as unknown —
    # the check stays pending for the missing ids — and the rest of the
    # probes are handed over as the next batch after each paste.
    assist_state_check_max_probes: int = Field(default=24, ge=4, le=100)
    # §17.687 — recent-conversation recall. The §17.650 digest recovers only
    # COMMITTED node output; notes recover only what the OPERATOR captured. So a
    # program the engine SUGGESTED a turn ago (a decision node's "## My
    # suggestion"), or any not-yet-committed back-and-forth, was forgotten on the
    # next turn — the guide/fix/research/classify paths never saw the live
    # dialogue. A follow-up like "define that one" / "yes, I'm interested" then
    # had no antecedent. When enabled, a windowed, truncated slice of the OWUI
    # conversation is threaded into those paths so references back resolve.
    # `turns` caps how many prior messages the pipeline forwards; `max_chars`
    # caps the rendered block on the orchestrator (0 on either = disabled).
    assist_conversation_context_enabled: bool = True
    assist_conversation_context_turns: int = Field(default=6, ge=0, le=30)
    assist_conversation_context_max_chars: int = Field(default=4000, ge=0, le=20000)
    # §17.738 — per-step running "progress recap". The 6-turn conversation
    # window above loses the thread over a long troubleshooting step (observed:
    # 37 turns on one step, engine re-suggesting resolved fixes and forgetting
    # which machine commands run on). A recap distilled from the FULL node-scoped
    # transcript (DB-backed) is injected into fix/guide/research AND surfaced to
    # the operator, so both stay oriented. Refreshed only when the step's turn
    # count grows by `assist_step_recap_every` since the last recap (cheap).
    # Default ON (§17.2058: the code default is the deployed one).
    assist_step_recap_enabled: bool = True
    assist_step_recap_every: int = Field(default=3, ge=1, le=20)
    assist_step_recap_min_turns: int = Field(default=4, ge=1, le=40)
    # §17.752 — the recap was node-scoped + transcript-only: it never read the
    # durable ledgers, so a constraint the operator stated on an EARLIER step (a
    # note) or a distilled system fact (§17.709) never reached CONSTRAINTS/CONTEXT
    # unless it was re-said in THIS node's transcript. When on, get_step_recap also
    # feeds the session's operator notes + observed facts into summarize_step_progress
    # so the recap grounds on the full record — while DONE/OPEN/NEXT stay
    # transcript-derived (a fact/constraint is not completed work). On by default:
    # it only fires when the recap already runs, and the ledgers are trusted data
    # already injected elsewhere. Flip off to restore the transcript-only recap.
    assist_recap_ledger_aware: bool = True
    # §17.752 — ground the note-impact / pivot analyzer (analyze_note_impact) in
    # the observed facts ledger, not just the brief: whether a new note actually
    # invalidates a pending step often depends on the operator's ACTUAL system
    # (e.g. "no TPM" only breaks a step if the plan assumed one). On by default.
    assist_note_impact_facts_aware: bool = True
    # §17.753 — the cross-step "living project recap" (§17.679): a distilled,
    # cached, EVOLVING whole-project state board (goal · done phases · in-progress ·
    # remaining · decisions · constraints · system facts). The per-step recap keeps
    # ONE step coherent and the job digest dumps raw done-node outputs; neither
    # gives step-N guidance/pivot the ARC. Refreshed only when the DONE-node count
    # grows by `assist_project_recap_every` (so ~one LLM call per completed step,
    # cached across the many turns within a step); starts once `min_nodes` are done.
    # Prepended to the job digest in the §17.751 funnel (so all 5 generation sites
    # get it) and threaded into the note/pivot analyzer. Default ON (§17.2058: the code default is the deployed one).
    assist_project_recap_enabled: bool = True
    assist_project_recap_every: int = Field(default=1, ge=1, le=20)
    assist_project_recap_min_nodes: int = Field(default=1, ge=1, le=40)
    # §17.754 — the progress-TRACKING agent (operator-directed). The recap/facts
    # DESCRIBE state but never RECONCILE the session pointer with reality: an
    # operator finishes a step without submitting it, or starts a sub-task the plan
    # has no step for, and a help request gets answered against the stale step (the
    # "it just repeated itself" failure). On a substantive help/how-to turn, this
    # LLM agent reads where the operator ACTUALLY is against the DAG and returns an
    # action — on_step / advance / add_step. `add_step` (a real uncovered sub-task)
    # inserts a guided step (§17.736) and walks them through it instead of
    # repeating. Guardrails: valve-gated, confidence-thresholded, fail-soft to
    # on_step (never traps the turn or mutates the plan on a guess). Default ON (§17.2058: the code default is the deployed one).
    assist_progress_tracker_enabled: bool = True
    # §17.851 — code-enforced placeholder resolution on generated guidance
    # (§17.668 lesson: prompt rules alone don't stick). Default ON by operator
    # decision: fail-soft at every layer (worst case the text ships unchanged),
    # and the resolved values auto-pin to the visible/editable substitutions.
    assist_placeholder_resolver_enabled: bool = True
    # §17.852 — mandatory "📍 On: <machine/shell>" banner + explicit switch
    # callouts in walkthrough/fix prompts. Prompt-only, fail-safe, default ON.
    assist_location_callout_enabled: bool = True
    assist_tracker_confidence: float = Field(default=0.6, ge=0.0, le=1.0)
    # §17.899 — the missing half of §17.890: an explicit operator DENIAL that a
    # just-closed step was actually done REOPENS it. §17.890 let a completion
    # claim outrank the verifier; the live failure was a genuine claim about the
    # WRONG THING ("It worked Ubuntu Server is now downloading!" closed "Install
    # PalWorld server"), which nothing could take back. Deterministic phrase
    # match + a tight recency bound, because a reopen is a plan mutation.
    # Default ON: the alternative is a step wrongly marked done, which corrupts
    # the completed-work digest every later step reads.
    assist_denial_reopen_enabled: bool = True
    # Only the most recently committed step, only this soon after the commit.
    assist_denial_reopen_window_s: int = Field(default=1800, ge=60, le=86400)
    # …and only if the operator has not moved on (turns since that commit).
    assist_denial_reopen_max_turns: int = Field(default=3, ge=1, le=20)
    # §17.755 — on a reset/rebuild note (§17.714), auto-RETRACT the facts that
    # describe the abandoned system (an LLM pass keeps durable host/network/storage/
    # new-build facts). §17.714 only demoted them at render time, so they lingered
    # and leaked. `max_frac` is a hard guardrail: never retract more than this
    # fraction of the ledger in one sweep (a mis-firing model can't wipe it).
    # Default ON (§17.2058: the code default is the deployed one).
    assist_reset_facts_sweep_enabled: bool = True
    assist_reset_facts_sweep_max_frac: float = Field(default=0.9, ge=0.1, le=1.0)
    # §17.756 — ground-or-ask: a prompt directive on guide/fix so any
    # operator-specific value (username, IP, hostname, path, …) NOT in the confirmed
    # facts is emitted as a <PLACEHOLDER> and listed under a `## Confirm these
    # values` section — instead of hardcoding a stale guess lifted from the
    # transcript (the `ai-defruscio` username leak). Folded into generation (no
    # extra LLM call). Skipped for decision nodes. Default ON (§17.2058: the code default is the deployed one).
    assist_ground_or_ask_enabled: bool = True
    # §17.757 — cross-component fact sharing. A decomposed umbrella project (e.g. a
    # homelab: Proxmox + GPU + media stack + game server) has components that share
    # ONE host / network / storage, but facts (§17.709) are session-scoped, so a
    # later component starts blind to what an earlier one learned (host NAT, the
    # bridge, the ZFS pool, hardware). When on, the §17.751 funnel folds the facts
    # observed on SIBLING components (same `parent_job_id`) into the environment the
    # generation grounds on — deduped and capped. Standalone (non-umbrella) jobs are
    # unaffected. Default ON (§17.2058: the code default is the deployed one).
    assist_cross_component_facts_enabled: bool = True
    assist_cross_component_facts_cap: int = Field(default=40, ge=1, le=200)
    # §17.759 — share only DURABLE cross-cutting infrastructure facts (hardware /
    # host network / storage / access), not transient states ("nic DOWN") or
    # component-specific detail. An LLM classifier tags each session's durable
    # subset, CACHED in metadata.environment.durable_facts (refreshed when the fact
    # count changes) so there's no classifier call at generation time. On classifier
    # failure, falls back to sharing all facts (the §17.757 behavior). Flip off to
    # share all sibling facts. Default on when cross-component sharing is on.
    assist_cross_component_durable_only: bool = True
    # §17.761 — reconnect orientation: on /assist/start (a fresh chat picking a job
    # back up, or /assist <job>), attach a compact WHERE-YOU-ARE snapshot (title ·
    # progress · recently-done · current step · what's next + the cached project
    # recap) so the operator gets context instead of being dropped into a raw step.
    # Deterministic + reads the CACHED project recap (no model call on the start
    # path). Default ON (§17.2058: the code default is the deployed one).
    assist_reconnect_orientation_enabled: bool = True
    # §17.758 — screen-state grounding: a directive on guide/fix so a walkthrough
    # for an INTERACTIVE surface (OS installer, TUI, BIOS/boot menu, noVNC console,
    # web wizard) whose current screen isn't confirmed OPENS by asking what's on
    # screen and makes the first action conditional — instead of assuming a screen
    # and sending keystrokes to the wrong place (the storage-screen assumption).
    # Folded into generation (no extra LLM call); skipped for decision nodes.
    # Default ON (§17.2058: the code default is the deployed one).
    assist_screen_grounding_enabled: bool = True
    # §17.741 — surface the running recap to the OPERATOR as a "📍 Where we are"
    # panel above each walkthrough (goal / done / open / next), so a first-timer
    # can always see the engine holding the thread on a long problem-solving
    # step. The panel is a presentation of the §17.738 recap, so enabling it
    # also forces the recap to be computed (see get_step_recap) even if
    # assist_step_recap_enabled is off. Default ON (§17.2058: the code default is the deployed one).
    assist_status_panel_enabled: bool = True
    # §17.741 — lead each guide/fix turn with a "👉 Do this next" section: the
    # single most-immediate action (one command / one concrete step), before the
    # fuller walkthrough — so the operator's attention lands on what to do NOW.
    # Prompt-level (a leading section the model emits); skipped for decision
    # nodes (they suggest a choice, not an action). Default ON (§17.2058: the code default is the deployed one).
    assist_next_callout_enabled: bool = True
    # §17.932 — require an explicit, observable "Done when" close on every
    # walkthrough plus the control that advances. Guidance ended on "then
    # tell me what it shows", which never tells the operator the step is
    # over; finished steps stayed open and the session read as stuck.
    assist_done_criterion_enabled: bool = True
    # §17.1011 — one step is ONE action. Live evidence (the homelab job, node
    # T35 "Configure reverse proxy"): a single step's guidance ran 4,817 chars
    # across NINE sections and was internally divided into "Phase A / Phase B /
    # Phase C" — get a domain + point DNS + open router ports, then find an IP
    # and rewrite a Caddyfile, then apply a firewall group and test from a
    # phone on cellular. Four execution contexts (host shell, router admin
    # page, Proxmox web UI, external device) in one step the operator is asked
    # to complete before advancing. Its "👉 Do this next" headline (`cat` the
    # Caddyfile) and its "✅ Done when" close (public HTTPS loads from outside)
    # were not even the same piece of work.
    #
    # Verbosity does NOT address this: `terse` shortens the prose but still
    # emits Phase A/B/C, because the defect is SCOPE, not word count. When on,
    # the walkthrough may not sub-divide into phases, is capped at
    # `assist_single_action_max_steps` numbered actions in one place, and its
    # headline action must match its finish line. Default ON (§17.2058: the code default is the deployed one).
    assist_single_action_enabled: bool = True
    # Cap on numbered actions in one walkthrough's "Run this" (§17.1011). T35
    # had 8 across three phases; 5 leaves room for a genuinely multi-command
    # single action (backup → edit → reload → verify) without licensing a
    # phased project.
    assist_single_action_max_steps: int = Field(default=5, ge=2, le=12)
    # §17.742 — problem-solving discipline for TANGLED, multi-attempt steps. Live
    # evidence (P40/T14: 48 assistant turns on one step, 4 approaches tried+failed)
    # showed the engine THRASHING — re-proposing ruled-out approaches and asking
    # for output the operator couldn't give (no copy-paste in noVNC, guest agent
    # down). When on, fix/guide/ask carry a discipline framing (honor confirmed
    # CONSTRAINTS, stop cycling once approaches have failed and commit to ONE
    # path, match the operator's real capability) and the recap distills a
    # CONSTRAINTS section. Default ON (§17.2058: the code default is the deployed one).
    assist_problem_solving_enabled: bool = True
    # §17.689 — multi-turn decision deliberation. A decision node whose
    # deliverable is a CONCRETE artifact (a VLAN table, a partition layout, a
    # config set) used to commit on the operator's FIRST partial answer ("3
    # vlans"), leaving downstream steps to invent the concrete values. When on,
    # a decision step's submit is intercepted: the engine assembles the concrete
    # artifact ACROSS turns (propose → the operator confirms/adjusts) and only
    # commits the full, confirmed artifact — so T2 "Define VLAN plan" actually
    # yields the table T12/T17 build from. A simple binary decision still
    # resolves in one turn (the LLM marks it resolved immediately). Fail-soft:
    # any deliberation error falls back to the plain single-turn commit.
    assist_decision_deliberation_enabled: bool = True
    # §17.693 — semantic pivot detection. Deterministic phrase gates (§17.679/
    # 691/692) miss pivots phrased as references to the operator's ACTUAL
    # situation ("I already have Proxmox installed, we only need to remove the
    # old containers") — the classifier then mis-routes them to skip/question and
    # the plan marches on with now-irrelevant steps. When on, a substantive turn
    # the classifier read as skip/question is checked against the pending plan by
    # the §17.677 impact analyzer; if it invalidates steps, the engine surfaces a
    # re-plan instead. Fail-soft + dry-run (no side effects when nothing's hit).
    assist_pivot_detect_enabled: bool = True
    # §17.747 — on a detected PIVOT, also let the impact analyzer propose
    # REOPENING already-done nodes whose result the pivot destroyed (e.g. "delete
    # VM 100 and recreate" undoes the Ubuntu install + network config on the old
    # VM). Surface-and-ask: the operator confirms via /replan/apply before any
    # finished work is reset. Reopening resets the node to pending so its stale
    # "done" output stops leading the prompt as MANDATORY upstream context.
    # Default ON (§17.2058: the code default is the deployed one).
    assist_pivot_reopen_enabled: bool = True
    # §17.763 — the §17.693 fuzzy-reroute path (detect_reroute) runs the impact
    # analyzer over a message the turn classifier only weakly placed
    # (question/skip). With this on, that path analyzes CONSERVATIVELY: it flags a
    # re-plan only when the message states a concrete situation-fact that
    # contradicts a specific pending step — a plain request for help / a how-to /
    # confusion is NOT treated as a plan change. The liberal err-toward-flagging
    # bias stays on the EXPLICIT-note path (assess_note_impact). Fixes "asked for
    # help, it reverted to DAG planning". Flip off to restore the old shared bias.
    assist_reroute_strict: bool = True
    # §17.492 — deterministic scan of generated walkthroughs / fixes for
    # high-confidence destructive commands (rm -rf, dd, mkfs, DROP TABLE, force
    # push, …); matches are surfaced as a prominent "review before running"
    # banner ahead of the steps. No LLM, no blocking — the operator is the
    # executor; this informs. Default on.
    assist_destructive_scan: bool = True
    # #2 — orphan detection: dag_nodes stuck in 'running' past this threshold
    # are treated as orphaned (executor died) and reset to 'pending' for
    # automatic re-execution. Sprint X.1 tightened 60→30 min: the audit
    # flagged that a dead executor could leave a node stuck for nearly
    # an hour before recovery. 30 min still > worst observed single-node
    # duration (~30min) — the orphan reset puts the node back to
    # 'pending' (not 'failed'), so a legitimately-running node would
    # simply re-execute on the next /execute/all tick.
    node_orphan_threshold_minutes: int = Field(default=30, ge=5, le=1440)
    cleanup_interval_seconds: int = Field(default=900, ge=10, le=86400)
    # §17.198 — startup pre-migration sweep: how long a 'running'
    # research_sessions row must have been idle (last updated_at) before
    # the boot-time sweep cancels it. Previously hardcoded 5 minutes
    # inside _pre_migration_sweep; the default keeps the prior behavior
    # while letting an operator restart-during-a-slow-LLM-call raise
    # the cutoff so the in-flight row doesn't get reaped mid-flight.
    # Bounds: 1 minute floor (anything less reaps healthy in-flight
    # rows); 1440-minute ceiling (24h — a long-running research session
    # is the only legitimate reason to need a value this high).
    startup_sweep_research_idle_min: int = Field(default=5, ge=1, le=1440)
    # §17.2086 — how long the startup checks wait for a dependency that misses
    # the 2 s inline probe (Ollama, Milvus) before ONE warning says it is down.
    # The wait runs in a background task; the app serves /health meanwhile.
    # 300 s: after a host reboot the CPU-only Ollama answers /api/tags slowly
    # for the first minute or two, and milvus-standalone needs etcd + minio up
    # first (compose start_period 60 s, interval 30 s × 5 retries ≈ 210 s
    # before Docker itself calls it unhealthy). A dependency still down after
    # five minutes is a real outage, not the boot race. 0 = no wait: a missed
    # inline probe warns at once (the pre-§17.2086 behaviour).
    startup_dependency_wait_s: int = Field(default=300, ge=0, le=3600)

    # Execution agent tuning
    node_timeout_seconds: int = Field(default=600, ge=1, le=86400)
    # §17.858 — slow-box honesty (v1.5 queue item 2). The §17.841 fresh-install
    # E2E showed a memory-contended 15-16 GB box cannot finish a DAG node on
    # local models inside the 600s default above (a single real 7b call ran
    # 200s+ p95, and a node makes several) — the job burns every retry and
    # fails, with nothing telling the operator WHY. /models/probe therefore
    # flags a LOCAL tag as `slow` when its warm 8-token generate probe exceeds
    # this many ms, and the wizard's health step surfaces the warning with the
    # two escape hatches (cloud preset / raise NODE_TIMEOUT_SECONDS). Advisory
    # only — nothing blocks. 5s is far above a healthy warm CPU probe (<3s for
    # a 7b) and well below the struggling-box regime; the first probe may pay
    # the one-time model load, so a slow FIRST result triggers one warm
    # re-probe before the flag sticks (disk speed ≠ inference speed).
    slow_box_probe_warn_ms: int = Field(default=5000, ge=1, le=120000)
    # §17.864 — step-premise verification: on assist step claim, one model
    # call judges the step against the CURRENT facts ledger + recap; a stale
    # step surfaces (and stages, §17.677 surface-and-ask) a revision proposal
    # BEFORE the operator is walked into abandoned work. The reactive loop
    # (note-impact) only fires when the operator SAYS something — this is the
    # proactive half (live home-lab failure: tracker advanced into retired
    # switch/VLAN steps). Code default OFF (one extra model call per claim);
    # live boxes opt in via env.
    assist_step_premise_check_enabled: bool = False
    # §17.465 — token budget for a node's generation call. The default
    # model_router.chat() cap is 4096; for a thinking model (qwen3.5:397b-cloud,
    # the cloud default since §17.440) num_predict is a SHARED budget for
    # reasoning + visible content. Reasoning alone routinely runs 5k-8k tokens,
    # so a 4096 cap leaves the answer empty (done_reason=length, content="") or
    # truncated mid-step — which the verifier rightly rejects, burning every
    # W.1 retry on a budget problem the prompt-layer retry cannot fix (this is
    # what blocked job 4e3b8f01 nodes T3/T5). 8192 gives reasoning + a full
    # answer room to coexist; live-measured a heavy passthrough/ZFS node lands
    # at ~4.3k completion tokens with content present. Mirrors the CoVe
    # _ANSWER_TOKENS=8192 live-tuning (§17.453).
    node_generation_max_tokens: int = Field(default=8192, ge=512, le=16384)
    # §17.1792 — a CodeGen step that writes code for the engine itself writes a module AND its tests in one output;
    # live (job f00ea97f T24, the dashboard) every attempt stopped at exactly 8,192 tokens, mid-module, tests never
    # reached. Its own, larger budget.
    engine_codegen_max_tokens: int = Field(default=24576, ge=1024, le=65536)
    # §17.465 — generation-layer redraws on a success+empty draw, BEFORE the
    # verifier/W.1 retry. Thinking-model emptiness is sampling variance: a fresh
    # draw almost always lands non-empty. Cheaper than a full node retry
    # (re-optimize + re-verify) and it does not consume a retry_count slot.
    node_generation_max_draws: int = Field(default=3, ge=1, le=5)
    # §17.776 — stream per-node LLM content deltas to the SSE consumer as
    # `node_token` events, so the operator sees output as it generates instead
    # of waiting for the full `node_done`. Default OFF: the streaming path uses
    # model_router.stream_chat, which (unlike chat) does NOT _record_call token
    # usage mid-stream — so a fully-streamed node isn't cost-tracked. The
    # empty-guard fallback (§17.465) still runs through the non-stream chat and
    # IS recorded. Opt in per-host when live-token UX matters more than exact
    # per-node cost attribution. Only the serial execute path streams tokens
    # today; the parallel-frontier path is unaffected when this is on (its
    # per-node deltas are a deferred follow-up).
    node_token_streaming_enabled: bool = Field(default=False)
    # §17.811 — progress + ETA signal. When on, long-running subsystems (DAG
    # exec, research, RAG ingest, assist, decompose, sim) emit a `progress` SSE
    # frame carrying an elapsed-rate ETA (§17.812, concurrency-correct) and a
    # deterministic one-line summary. The DAG path computes the read-path snapshot
    # ON DEMAND from dag_nodes timestamps (no metadata write — parallel-frontier
    # race); the serial subsystems persist it to their state row. Deterministic
    # and cheap — no model call in the hot loop.
    progress_eta_enabled: bool = Field(default=True)
    # Throttle: at most one live `progress` emit (+ state persist where the
    # subsystem persists) per this many seconds — the terminal snapshot and the
    # first tick always land. Bounds SSE chatter + DB writes on a fast burst.
    progress_emit_min_interval_seconds: float = Field(default=5.0, ge=0.0, le=120.0)
    # §17.812 — LEGACY: smoothing for the per-unit EWMA that no longer drives the
    # ETA (now elapsed-rate). Still accepted by ProgressTracker(alpha=) and folded
    # by tick(); retained to avoid a signature/knob churn. No effect on the ETA.
    progress_ewma_alpha: float = Field(default=0.3, ge=0.01, le=1.0)
    # Opt-in LLM-narrated rolling summary (the `📝` prose line). OFF by default:
    # this host is CPU-only and it adds a model_general call per emit. The
    # deterministic summary ships regardless; this only ADDS a prose line.
    progress_summary_llm_enabled: bool = Field(default=False)
    # §17.1687 — 24000 (was 8000): a research step reads the measurements it is about. Live (job c2518102 T13 "Research
    # scene naming aliases"), T9's dataset and M1's five shows did not fit 8000 chars and the step wrote "M1 output is
    # truncated in this context" -- ~6k tokens is small for every model this engine routes to.
    max_upstream_chars: int = Field(default=24000, ge=100, le=200000)
    # §17.1653 — a REPORT step summarises every step of the job: at 8,000 chars over 45 sections each kept ~40 chars and
    # the report named steps from fragments (job 5db1b088 T31). Its own, larger budget.
    # §17.1700 — 100000: live (job e5e22b92 P1, a per-series fix plan over ten inputs) 88,816 chars were cut to 40,000
    # and the one input it most needed (M4, which episodes are missing) lost its last series. The cloud models a report
    # runs on read far more than that.
    max_report_upstream_chars: int = Field(default=100000, ge=1000, le=200000)
    # §17.3880 — a step that CHECKS or ASSEMBLES the whole job (a checkpoint report, the deliverable) reads every finished
    # step at this budget. Live (job 62bcf026 T15, 2026-12-27): the coherence check read 141,000 chars at 100,000, the
    # harness lost 24,547 from its middle, and the check -- and the package quoting it -- asked the operator to confirm a
    # consistency check that was there all along (harness.py:730).
    max_whole_job_upstream_chars: int = Field(default=200000, ge=1000, le=400000)
    # §17.3960 — a file from the operator's own run attached to a step (app/modules/operator_files.py): the largest
    # one a step takes (refused above it, never cut; the measured run's benchmark_comparison.json is ~41,000) and how
    # many one step holds.
    operator_file_max_chars: int = Field(default=120000, ge=1000, le=400000)
    operator_files_max_per_step: int = Field(default=5, ge=1, le=20)
    #: §17.4000 — the role that checks a text step's statements against the operator's files: glm-5.3-flash (the
    #: verifier) passed the live T13 "without any rule firing" in 2 of 2 replays; the heavy model reads the whole file
    operator_file_check_role: str = "model_cloud_heavy"
    # §17.477 (Phase 3) — when over max_upstream_chars, allocate each upstream
    # node's surviving char budget by (verifier confidence × length) instead of
    # length alone, so higher-confidence upstream context is preserved. NULL
    # confidence (un-verified / skipped-verify nodes) is treated as 0.5. The
    # per-node confidence annotation on section headers ships unconditionally;
    # this flag only gates the truncation-budget weighting. Disable to fall
    # back to plain proportional-by-length truncation.
    upstream_confidence_ranking_enabled: bool = True
    rag_cosine_floor: float = Field(default=0.3, ge=0.0, le=1.0)
    verifier_top_k: int = Field(default=5, ge=1, le=50)
    # §17.517 — general node grounding (_fetch_rag_context) fans out across ALL
    # domain partitions instead of scoping to the job's single domain. The
    # `domain` partition is a heuristic storage bucket, not a relevance boundary:
    # `/research` ingests under `_detect_domain(topic)` while a job carries its
    # own ideation-assigned domain, so scoping silently dropped relevant research
    # binned into a different partition. The cosine floor (rag_cosine_floor) +
    # reranker already filter cross-domain noise, so fan-out is strictly more
    # recall-complete. Set False to restore the old job-domain-scoped behavior.
    execution_grounding_cross_domain: bool = True
    # §17.188 — cap for ``_lookup_superseded`` so a brief-flood scenario
    # (filtered result count × 4) can't unboundedly inflate the Milvus
    # query limit. 128 is generous: typical retrieval returns ≤ 5 results
    # and the lookup queries entry_ids * 4 = 20; the cap only fires when
    # an unusually-large top_k or a future per-entry-version expansion
    # pushes past it. When fired, a structured log line surfaces so the
    # operator can decide whether to raise the cap.
    max_supersedes_lookup_results: int = Field(default=128, ge=1, le=10_000)
    compile_output_gate_chars: int = Field(default=50_000, ge=1_000, le=1_000_000)
    compile_output_min_chunk: int = Field(default=200, ge=1, le=10_000)
    # Sprint W.2 — content cap for the stored compiled_output. Distinct from
    # compile_output_gate_chars (which gates the SSE-transport payload).
    # Strategy 3 (concat-all-done-nodes fallback) truncates per-node
    # proportionally to fit; Strategies 0 + 2 produce a single deliverable
    # so the cap rarely binds for them. Default 100k chars handles typical
    # multi-node outputs; pathological cases (50+ verbose nodes) get clipped.
    compile_output_max_chars: int = Field(default=100_000, ge=1_000, le=2_000_000)
    # Sprint W.7 — opt-in LLM-driven post-processing pass on the compiled
    # output. Default OFF so existing job behavior is unchanged. When ON,
    # the heuristic body produced by _compile_output is fed to an LLM that
    # rewrites the sectioned dump into a coherent narrative. Fail-open:
    # any LLM/parse failure returns the heuristic body unchanged.
    # CodeGen-deliverable jobs (Strategy 2 with tool='CodeGen' source) skip
    # synthesis even when enabled — executable code passes through verbatim.
    compile_synthesis_enabled: bool = False
    compile_synthesis_max_tokens: int = Field(default=4096, ge=512, le=16384)
    # Sprint W.3 — DAG generator tool-pick validator. After the LLM emits a DAG,
    # a second-pass validator LLM checks each task's tool selection against the
    # documented rules and returns issues; if any are found, the generator is
    # re-prompted with strict corrections, up to dag_validator_max_retries times.
    # Disable the entire loop with dag_validator_enabled=false (falls back to
    # the legacy single-shot DAG generation).
    dag_validator_enabled: bool = True
    dag_validator_max_retries: int = Field(default=2, ge=0, le=5)
    # §17.665 — bumped 1024 → 3072: the validator role (model_general →
    # qwen3.5:397b-cloud) is a *thinking* model that spends tokens on a <think>
    # block BEFORE the JSON; 1024 let it burn the whole budget reasoning and
    # emit EMPTY content (the §17.463 lesson, for the validator this time), which
    # showed up as dag_validator_json_parse_failed raw='' → silent fail-open.
    # §17.686 — bumped 3072 → 6144 (bound 8192 → 16384): validating a much larger
    # DAG (up to dag_max_nodes=40) produces more per-task feedback, and the
    # thinking-model <think> block eats budget first.
    dag_validator_max_tokens: int = Field(default=6144, ge=256, le=16384)
    # §17.665 — retry-on-empty for the validator: re-draw up to N times when a
    # SUCCESSFUL response is empty/unparseable (thinking-model empty content). A
    # hard failure (success=False) is not retried. 0 disables the extra draws.
    dag_validator_empty_redraws: int = Field(default=2, ge=0, le=5)
    # §17.686 — goal-completion DAG sizing. Raised the per-job node ceiling from
    # the old hard-coded 10 (§17.685) so a complex build is planned as ALL the
    # nodes the goal needs rather than truncated/consolidated. dag_generation_max_
    # tokens MUST scale with it: with think=False the whole budget is the JSON
    # answer, so a 40-node DAG (~15-20k tokens) needs generous headroom or it
    # truncates mid-JSON (done=length). min_count stays 3.
    dag_max_nodes: int = Field(default=40, ge=3, le=120)
    # §17.2310 — a job the refined brief itself rates `complexity: low` is planned small: at most
    # `dag_small_max_nodes` work steps (3 is the planner's hard floor), and its open questions are asked
    # in ONE decision step instead of one each. Live, a one-file bash script was planned at 13 steps:
    # seven "Decide with the operator" questions and six work steps.
    dag_small_job_enabled: bool = Field(default=True)
    dag_small_max_nodes: int = Field(default=4, ge=3, le=20)
    dag_generation_max_tokens: int = Field(default=32768, ge=2048, le=65536)
    # §17.476 (Phase 2) — dependency-completeness / dead-end detection. A
    # substantive node whose output neither feeds nor is fed by any
    # is_deliverable node is an orphan branch (the §17.471-474 defect). When
    # enabled, the generator flags orphans in the validator retry loop so the
    # model re-decomposes; any survivors are auto-linked to the primary
    # deliverable as a deterministic last resort. Disable to skip the check.
    dag_dead_end_check_enabled: bool = True
    # §17.671 — wire a DECISION node ("Decide X") to the step that APPLIES it
    # ("Configure X"), matched on distinctive shared subject tokens, when the
    # generator made the decision but never consumed it. Best-effort/cycle-safe;
    # a miss just leaves it for convergence (§17.670). Runs BEFORE convergence.
    dag_wire_decisions_enabled: bool = True
    # §17.672 — decomposition-completeness: flag a DECISION with NO implementer
    # step in the plan (decided something, never added the step that carries it
    # out). Feeds the validator retry loop so the generator ADDS the missing step;
    # any survivor is surfaced as an `unimplemented_decisions` warning.
    dag_decision_impl_check_enabled: bool = True
    # §17.910 — insert a missing OS-install step between a VM-creating node and
    # any dependent that runs commands inside that guest. The live homelab plan
    # had "Create AI VM → Install AI VM OS" but "Create PalWorld VM → Install
    # PalWorld server", and the operator spent three days installing an OS that
    # was not in the plan. Containers are exempt (a template ships a userspace).
    dag_os_install_gap_check_enabled: bool = True
    # §17.2256 — model-based requirement-coverage critic. After the plan is generated and validated, ONE
    # structured model call (call_kind ``plan.coverage_critic``) lists each goal / expected output / operator answer
    # of the brief with the step(s) that cover it and names any requirement no step covers. An uncovered requirement
    # gets the step the critic proposes, inserted before the well-formedness passes so it is edged and checked like
    # any node (at most ``plan_coverage_critic_max_added`` per plan, never a loop); one it could not add is recorded
    # in ``jobs.metadata.plan_coverage`` and the plan view. A critic error or timeout never blocks planning: the plan
    # proceeds and the record says the critic did not run. Default OFF: it adds one model call per plan
    # (§17.2210 measured a word-overlap critic at 70 false alarms in 184 goals, so the judgement is the model's).
    plan_coverage_critic_enabled: bool = False
    plan_coverage_critic_timeout_s: float = Field(default=240.0, ge=10.0, le=1800.0)
    plan_coverage_critic_max_tokens: int = Field(default=8192, ge=1024, le=32768)
    plan_coverage_critic_max_added: int = Field(default=3, ge=0, le=10)

    # §17.670 — converge multiple terminal leaves (dangling decisions + parallel
    # config steps that never join) into a SINGLE final sink, so the plan flows to
    # one deliverable instead of several loose ends. Deterministic, cycle-safe.
    dag_converge_terminals_enabled: bool = True
    # §17.696 — deterministically BREAK dependency cycles in a generated DAG
    # (remove the minimal back-edges) instead of failing the whole component job
    # with 0 nodes. A cyclic LLM draw ("VLAN Segmentation & AdGuard Home DNS"
    # failed this way) is now repaired like the other §17.668-670 well-formedness
    # passes. Off ⇒ pre-§17.696 behaviour (raise → job fails on any cycle).
    dag_break_cycles_enabled: bool = True
    execution_global_retry_cap: int = Field(default=20, ge=0, le=1000)
    # Sprint X.24 — process-wide cap on concurrent execute_all_nodes runs.
    # Each run drives its own inference loop and holds short-lived DB
    # sessions. N concurrent callers (HTTP /execute/all, assist-handoff,
    # scheduled jobs) can exhaust the SQLAlchemy pool and cascade 500s.
    # §17.340 — default raised 1 → 2 after the pool was sized to match
    # (database.py: pool_size=10, max_overflow=20) and host Ollama gained
    # NUM_PARALLEL=4 capacity. End-to-end verified at N=2 by
    # scripts/verify_concurrent_exec.py: queued_events=0, parallelism=1.997,
    # batch wall-clock -39 % vs cap=1 baseline (1729 s -> 1058 s), zero pool
    # errors, zero cross-pollution. Per-job exec time roughly doubles on this
    # CPU-bound host — cap=2 is the empirical sweet spot, cap=3+ scales
    # poorly (each additional concurrent job further carves the cores).
    # Operators on stronger inference hardware can raise via env override.
    execution_global_concurrency: int = Field(default=2, ge=1, le=32)
    # §17.568 — parallel-frontier execution WITHIN one job (independent
    # dep-satisfied nodes run concurrently). §17.571 — PROMOTED to default ON
    # after the prototype proved out: unit + integration (atomic claim) + live
    # diamond (pipeline_complete correct; 2.6× wall-clock when the cloud serves
    # the frontier concurrently). max_inflight DEFAULT LOWERED 4 → 2 to match
    # this host's budget: Ollama NUM_PARALLEL=4 split across
    # execution_global_concurrency=2 concurrent jobs = 2 in-flight nodes/job is
    # the non-contending sweet spot (4 would over-subscribe under 2 live jobs).
    # max_inflight caps concurrent nodes per job (distinct from
    # execution_global_concurrency, which caps concurrent jobs). Operators on
    # stronger inference hardware can raise it. R6: under heavy contention a node
    # could approach node_orphan_threshold_minutes (30) — raise that if enabling
    # a high max_inflight on slow hardware (this host's STALE_THRESHOLD=1560).
    parallel_execution_enabled: bool = Field(default=True)
    parallel_execution_max_inflight: int = Field(default=2, ge=1, le=16)
    # §17.809 — per-node execution-speed levers (default ON = unchanged
    # behaviour; the quick profile flips them OFF). Both are pure overhead on the
    # serial critical path: the CPU cross-encoder reranker adds ~21 s/node on
    # this host (RRF-only grounding stays available when off), and the per-node
    # LLM prompt-optimize pass ~6 s/node. Read live at execution time so a
    # runtime profile toggle takes effect on the next node.
    execution_rerank_enabled: bool = Field(default=True)
    execution_optimize_enabled: bool = Field(default=True)
    # §17.774 — automatic crash-resume of orphaned mid-execution jobs.
    # After a process crash the lifespan sweep resets the interrupted node
    # 'running'->'pending' but the parent job stays 'running' and nothing
    # re-launches it, so a 45-min run stalls until the 26h reaper fails it and
    # the operator hand-fires /exec retry. With this ON, a startup pass
    # (app/modules/execution_resume.py) re-drives execute_all_nodes for every
    # such job, resuming at the reset node and reusing all already-'done'
    # outputs. Idempotent (the executor skips done nodes) and bounded by the
    # crash-loop guard below, so default ON is safe; set false to disable the
    # auto-resume and fall back to the manual /exec retry flow.
    execution_resume_on_startup_enabled: bool = Field(default=True)
    # Crash-loop guard: a job whose restart makes ZERO new 'done' nodes has its
    # resume_attempts counter incremented; once it exceeds this cap the job is
    # marked 'failed' (error_summary 'crash_resume_budget_exhausted') instead of
    # restart-storming. A restart that DOES make progress resets the counter, so
    # this only trips on a genuinely poisonous node (e.g. one that OOM-kills the
    # process). Default 3 tolerates transient crashes while still surfacing a
    # stuck node within a few boots.
    execution_max_resume_attempts: int = Field(default=3, ge=1, le=10)
    # §17.777 — hard per-job cost/token budgets. Sprint J.3 already tallies
    # every LLM call (tokens + USD) into llm_call_logs tagged by job; this
    # valve turns that tally into an ENFORCED cap. When ON, execute_next_node
    # checks the running spend before each node and hard-stops a job that has
    # exceeded EITHER its token or USD budget (job -> 'failed',
    # error_summary 'cost_budget_exhausted'). Default OFF: no behavior change
    # until an operator opts in. Per-job overrides live on jobs.token_budget /
    # jobs.cost_budget_usd (NULL = inherit the two defaults below).
    cost_budget_enforcement_enabled: bool = Field(default=False)
    # Default token cap applied to every job when its jobs.token_budget is
    # NULL. Total tokens = prompt + completion, summed across all LLM calls.
    # 0 = unlimited (the default) — a token cap only bites once set > 0 (here
    # or per-job). Meaningful even on the all-Ollama deployment where USD is $0
    # because model_costs has no rows for the local/:cloud tags.
    cost_budget_default_max_tokens: int = Field(default=0, ge=0)
    # Default USD cap applied when jobs.cost_budget_usd is NULL. 0 = unlimited.
    # Only bites when the job's models are priced in model_costs (OpenAI /
    # Anthropic providers, or seeded :cloud tags); otherwise cost stays $0 and
    # the token cap is the effective lever.
    cost_budget_default_max_usd: float = Field(default=0.0, ge=0.0)
    # §17.2240 — USD per 1M tokens, ``{"<model>": [input, output]}``, read BEFORE the model_costs table. Ollama
    # Cloud meters tokens on the current plans (ollama.com/pricing) but publishes no per-model rate the engine can
    # read, so a `:cloud` tag is priced only when the operator writes its rate here. A hosted model with no rate
    # anywhere records cost_usd NULL (unknown), never $0: every cloud call on the laptop (40k+) recorded $0, which
    # read as "free" in every rollup and kept cost_budget_usd blind. A local Ollama model is $0 (it is).
    # e.g. MODEL_PRICING_USD_PER_1M='{"deepseek-v4-pro:cloud":[0.6,2.4]}'
    model_pricing_usd_per_1m: dict[str, list[float]] = Field(default_factory=dict)
    # §17.786 — full request/response trace capture. Sprint J.3's llm_call_logs
    # records only the METRICS of each LLM call (tokens/latency/cost); this valve
    # additionally captures the CONTENT — prompt or serialized messages, system,
    # sampling params, response text, tool calls, error — into the `llm_traces`
    # table (JOINs 1:1 to llm_call_logs on job_id/node_id). Default OFF because
    # storing full prompts/responses has storage + PII implications; flip on to
    # debug a run or build a replay corpus. Fire-and-forget: a trace-write
    # failure never breaks the LLM call path (mirrors record_llm_call).
    trace_capture_enabled: bool = Field(default=False)
    # Per-field truncation cap for captured content (system/request/response).
    # Bounds a single trace row so a runaway prompt/response can't bloat the
    # table; the truncated text is suffixed with a "…[+N chars]" marker.
    trace_capture_max_chars: int = Field(default=8000, ge=256, le=1_000_000)
    # §17.1140 (ledger O-1) — traces are worth keeping only if they cannot
    # grow without bound: rows older than this are swept by the cleanup loop.
    # Sized on this box: ~690 calls/day × ~11 KB captured ≈ 7.5 MB/day, so 14
    # days ≈ 100 MB. 0 = keep forever (not recommended with capture on).
    trace_retention_days: int = Field(default=14, ge=0, le=365)
    # §17.442 — bound concurrent ideation requests (/ideas + /ideate). Unlike
    # execution, ideation had NO cap: the §17.441 stress test fired 6 concurrent
    # /ideate and all 6 hit the cloud at once (latency 33→81 s). The cap queues
    # bursts instead — acquired at the router layer so jobs aren't even created
    # until a slot frees. Default 4 (ideation is cloud-bound, not CPU-bound like
    # execution, so a higher cap than execution's 2 is fine).
    ideation_global_concurrency: int = Field(default=4, ge=1, le=32)
    # §17.531 — task-decomposition controls.
    # decompose_enabled: server-side kill switch. When false, POST /decompose
    #   415-rejects regardless of the pipeline's decompose_on_go valve (operator
    #   override that the chat surface can't bypass).
    # decompose_max_inflight_components: global ceiling on non-terminal component
    #   jobs. /decompose rejects (429) if creating its children would exceed it —
    #   bounds the total autonomous fan-out (and cloud cost) across ALL umbrellas,
    #   not just within one (MAX_COMPONENTS bounds a single umbrella).
    # decompose_component_stale_minutes: a component child stuck in an early phase
    #   (refining/awaiting_confirmation/researching/planning) past this is reaped
    #   to failed — recovers children stranded by a process restart far sooner
    #   than the generic 26h sweep, so umbrellas don't hang.
    decompose_enabled: bool = Field(default=True)
    decompose_max_inflight_components: int = Field(default=20, ge=1, le=500)
    decompose_component_stale_minutes: int = Field(default=180, ge=10, le=43200)
    # §17.574 — cap how many component pipelines EXECUTE concurrently within a
    # decomposition. They already spawn all-at-once and each child's DAG now runs
    # node-parallel (§17.571), so an N-component umbrella could otherwise stack
    # N×inflight inference calls on the host. ON by default (a safety bound on
    # existing unbounded fan-out); the rest queue. Distinct from
    # decompose_max_inflight_components (which throttles NEW decompositions).
    decompose_component_max_concurrent: int = Field(default=3, ge=1, le=20)
    # Max queue wait when the cap is full. 0 = wait forever; otherwise
    # the run emits a 503-shaped SSE error and bails. Default 1800s
    # matches scheduler_job_timeout so a queued run can't outlive the
    # scheduler that booked it.
    execution_queue_timeout_seconds: int = Field(default=1800, ge=0, le=86400)
    sse_keepalive_seconds: float = Field(default=15.0, ge=1.0, le=300.0)

    # §17.359 — Shell tool is a seam, not an implementation. When False
    # (default), DAG nodes tagged tool='Shell' route through the LLM
    # executor with a runbook-style system prompt (instructions for the
    # human to run; no past-tense fake-execution narration). When True,
    # the executor expects a real shell backend wired in execute_next_node
    # — until that lands, the Shell branch raises NotImplementedError so
    # flipping the flag without an implementation fails loudly rather than
    # silently downgrading.
    shell_tool_enabled: bool = Field(default=False)

    # §17.772 — Model Context Protocol (MCP) integration. Two independent,
    # default-OFF gates (mirrors shell_tool_enabled: flipping a flag without
    # the backend wired fails loudly rather than silently degrading).
    #
    # CONSUMER side — when True, DAG nodes tagged tool='MCP' connect to a
    # registered external MCP server and invoke one of its tools during
    # execution (execute_next_node). When False, an MCP node is classified
    # non-executable (parked by the hands-on-assist gate), never fabricated.
    mcp_tool_enabled: bool = Field(default=False)
    # §17.1172 — a `stdio` MCP server is a COMMAND LINE the orchestrator runs as
    # a subprocess in its own container (DATABASE_URL, SCAFFOLD_API_KEY,
    # GITHUB_TOKEN, the Fernet secret, ai-network). `POST /mcp/servers` is
    # admin-only now, but "an admin may register one" and "an admin may execute
    # arbitrary code inside the engine" are different grants, and only the
    # operator can make the second. Default OFF: a stdio row is REFUSED at
    # validate() unless this is set, which is where the `db`-sourced rows the
    # API writes and the `config`-sourced seed both pass.
    mcp_allow_stdio: bool = Field(default=False)
    # PRODUCER side — when True, the orchestrator exposes its own capabilities
    # as MCP tools over a streamable-HTTP transport mounted at /mcp (X-API-Key
    # gated). The `python -m app.mcp_server` stdio entrypoint is always
    # available regardless of this flag (separate process, exec-gated).
    mcp_server_enabled: bool = Field(default=False)
    # Seed registry of consumable MCP servers, merged UNDER the mcp_servers DB
    # table (a DB row overrides a config entry with the same name). JSON array,
    # e.g. [{"name":"github","transport":"streamable_http",
    #        "endpoint":"http://host:9000/mcp","headers":{"Authorization":"..."},
    #        "enabled":true}] or a stdio server
    #       {"name":"fs","transport":"stdio","command":"npx","args":["-y","..."]}.
    mcp_servers_config: str = Field(default="[]")
    # Per-call ceiling (seconds) for an outbound MCP tool invocation and for
    # tool-list introspection — bounds a hung external server.
    #
    # §17.1244 — this MUST be at least the per-command timeout the supervised
    # runner is asked for (`assist_supervised.RUN_COMMAND_TIMEOUT_S`, 180). It was
    # 60, so the engine abandoned at 70s a command it had told the runner it
    # could spend 180s on: the write was still going on the machine and the step
    # was recorded as a dropped connection. A test ties the two together.
    mcp_call_timeout: float = Field(default=240.0, ge=1.0, le=600.0)
    # Idle TTL (seconds) for a cached client session before it is torn down.
    mcp_session_ttl: float = Field(default=300.0, ge=10.0, le=3600.0)

    # §17.788 — native OpenAI-compatible surface. When True, the orchestrator
    # mounts an OpenAI chat-protocol sub-app at /v1 (POST /v1/chat/completions +
    # GET /v1/models), so any OpenAI client (OWUI as an OpenAI connection, the
    # /ui SPA chat, external SDKs) drives the engine directly and the OWUI
    # pipeline adapter becomes optional. Mounted as a sub-app so it bypasses the
    # global X-API-Key dependency and carries its own Bearer-or-X-API-Key guard
    # (require_openai_key). §17.818 (plan 5.10) — default ON: the /ui SPA chat
    # is the flagship no-OWUI surface and a fresh install should have it lit
    # without a hidden env flag (audit C10 called it "dark and undiscoverable").
    # Set NATIVE_OPENAI_ENABLED=false to withdraw the /v1 mount; existing
    # deployments with an explicit env pin are unchanged either way.
    native_openai_enabled: bool = Field(default=True)
    # Advertised model id on GET /v1/models and the default routed persona.
    native_openai_model_id: str = Field(default="scaffold-engine")

    # §17.624 — hands-on assist gate. When True (default), the autonomous
    # executor inspects a freshly-generated DAG before running it: if the
    # majority of nodes are non-autonomously-executable (Shell steps while
    # shell_tool_enabled is False, or human steps), it PARKS the job in
    # 'awaiting_assist' with the plan (nodes left 'pending') instead of
    # fabricating runbook "done" output and rolling up to a misleading
    # 'completed'. The operator then drives real execution via /assist.
    # Set False to restore the old behavior (autonomous runbook generation +
    # the §17.506 PLAN-NOT-EXECUTED banner).
    hands_on_assist_gate_enabled: bool = Field(default=True)
    # Fraction of a DAG's nodes that must be non-executable for the gate to
    # fire. 0.5 → strict majority hands-on parks the job; a mostly-LLM DAG with
    # a stray Shell step still runs autonomously.
    hands_on_assist_gate_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    # §17.1184 — the autonomous run stops at a `decision` node and asks the
    # operator (job → 'awaiting_decision'; POST /jobs/{id}/decide resumes)
    # instead of letting the model pick for them. Off → the old behaviour.
    decision_pause_enabled: bool = Field(default=True)
    # §17.1186 — with a runner whose supervised write channel is open, a
    # hands-on step in Auto mode parks the run with its drafted commands for
    # the operator's approval (run / do it myself / skip) instead of writing
    # a runbook and calling the step done. Off → §17.1183 behaviour.
    execution_supervised_runs_enabled: bool = Field(default=True)
    # §17.2307 — the engine may approve a parked hands-on step on the
    # operator's behalf when the step's own commands prove it safe
    # (app/modules/auto_run.py). "off" asks every time (the default),
    # "reads" runs steps whose every command only reads, "allowlisted" also
    # runs writes the runner's allow-list already permits. A job's own
    # `metadata.auto_run` (POST /jobs/{id}/auto_run) overrides this.
    auto_run_safe_steps: str = Field(default="off", pattern="^(off|reads|allowlisted)$")
    # §17.2311 — "keep checking this": a finished job's recorded checks re-run on its own schedule
    # (metadata.keep_checking.every_hours), swept every `keep_checking_interval_seconds`.
    keep_checking_enabled: bool = Field(default=True)
    keep_checking_interval_seconds: int = Field(default=900, ge=60, le=86400)

    # Manual prompt-edit cap (POST /prompts/{job_id}/{node_key}). Both
    # the orchestrator-side update_prompt() and the OWUI prompt_inspector
    # pipeline pre-check against this value so the user sees a consistent
    # limit regardless of where the cap fires.
    prompt_max_chars: int = Field(default=16_384, ge=1024, le=1_000_000)

    # Logging — all three values were previously read directly via
    # ``os.getenv`` in app/main.py; centralizing here so logging config
    # flows through the same Settings layer as everything else.
    log_level: str = "info"
    log_json_format: bool = True
    log_file: str | None = None

    # Sprint X.26 — observability surface. Closes the §16.5 gap list:
    #   * /metrics (Prometheus) when metrics_enabled
    #   * file + DB alert sinks (alert_file_path, alert_db_enabled)
    #   * push X.20 thresholds (alert_eval_*, conservative defaults)
    #   * calibration cron failure + no-fire watchdog
    #   * env-gated OTel (off unless otel_enabled + endpoint set)
    metrics_enabled: bool = True
    metrics_path: str = "/metrics"

    alert_file_path: str = ""              # empty disables file sink
    alert_db_enabled: bool = True
    # §17.835 (plan 8.7) — optional webhook sink: every emitted (non-suppressed)
    # alert is POSTed to this URL. Empty = disabled (the default).
    # Operator-configured endpoint (like the OTel exporter) — deliberately NOT
    # behind the §17.93 SSRF guard, so LAN targets (a local ntfy) work.
    alert_webhook_url: str = ""
    # §17.2280 — the body the webhook gets. "json": the full record plus a Slack-style `text` one-liner (Slack
    # incoming webhooks, Matrix hookshot, a bespoke receiver). "ntfy": the URL is an ntfy TOPIC URL
    # (http://ntfy/<topic>); the body is the plain message and the title/priority/tags ride as headers, so the phone
    # shows a readable notification. Posting the "json" body to a topic URL shows the raw JSON as the message.
    alert_webhook_format: Literal["json", "ntfy"] = "json"
    alert_webhook_timeout_seconds: float = Field(default=5.0, ge=0.5, le=60.0)
    alert_cooldown_seconds: int = Field(default=3600, ge=0, le=86400)
    # §17.2308 — push "a job needs you" through the alert sinks (ntfy on this install). The sweep
    # (app/observability/needs_you.py) alerts once a job has waited `needs_you_grace_seconds` (so a step
    # auto_run approves within seconds never pings), then reminds every `needs_you_remind_hours` while it
    # still waits (0 = no reminders). `alert_click_base_url` (e.g. http://192.168.50.10:8000) makes the
    # phone notification open the job page.
    needs_you_push_enabled: bool = Field(default=True)
    needs_you_interval_seconds: int = Field(default=60, ge=15, le=3600)
    needs_you_grace_seconds: int = Field(default=90, ge=0, le=3600)
    needs_you_remind_hours: int = Field(default=24, ge=0, le=720)
    alert_click_base_url: str = Field(default="")
    # §17.3165 — when the host's address changes (lan.json from the scaffold-lan-name service), one informational
    # alert says the engine moved and that scaffold.local followed it; the same sweep moves an older
    # SCAFFOLD_LAN_ALLOW into the console-managed access list once.
    lan_moved_alerts_enabled: bool = Field(default=True)
    lan_moved_interval_seconds: int = Field(default=30, ge=10, le=3600)
    # §17.2313 — does the engine actually reach its runner (app/modules/runner_reach.py)? Every surface that
    # says "Connected" reads one cached probe, re-asked when older than `runner_reach_max_age_seconds`; a sweep
    # every `runner_reach_interval_seconds` pushes one alert when the runner starts refusing the engine (a
    # rejected token at once, an unreachable host after `runner_reach_grace_seconds` — the host reboots on a
    # schedule) and one when it answers again.
    runner_reach_alerts_enabled: bool = Field(default=True)
    runner_reach_interval_seconds: int = Field(default=300, ge=60, le=86400)
    runner_reach_grace_seconds: int = Field(default=900, ge=0, le=86400)
    runner_reach_max_age_seconds: int = Field(default=120, ge=10, le=3600)

    alert_eval_enabled: bool = True
    alert_eval_interval_seconds: int = Field(default=300, ge=30, le=3600)
    alert_eval_window_minutes: int = Field(default=60, ge=1, le=1440)

    alert_unresolved_errors_threshold: int = Field(default=1, ge=0, le=10000)
    alert_cost_window_usd_threshold: float = Field(default=5.0, ge=0.0, le=100000.0)
    # §17.1139 (ledger L-7) — provider rejections. Failed LLM calls whose error
    # says the PROVIDER refused (HTTP 4xx/5xx, "past due", quota, unreachable,
    # timeout) are counted per (provider, model) over the eval window; at or
    # above this many, a `provider.rejections` alert fires (deduped per model)
    # and /health carries a warning. 0 disables. The 2026-06-07 past-due 403s
    # and the 2026-09-06..09 gemma4 rejections were invisible to /health.
    alert_provider_rejections_threshold: int = Field(default=5, ge=0, le=100000)
    alert_p95_latency_ms_threshold: int = Field(default=120000, ge=0, le=3600000)

    # Embedding-cache pressure alert. Fires only when BOTH conditions hold
    # over a tick interval, so cold-start churn (high miss rate, zero
    # evictions) does not false-positive. Set either to 0 to disable.
    alert_embedding_evictions_threshold: int = Field(default=500, ge=0, le=1_000_000)
    alert_embedding_hit_rate_floor: float = Field(default=0.5, ge=0.0, le=1.0)
    # §17.2198 — backup.stale fires when the newest backup scripts/backup.sh recorded (system_flags.last_backup)
    # is older than this, or none was ever recorded. 0 disables. Nightly timer → 36 h tolerates one missed run.
    alert_backup_max_age_hours: int = Field(default=36, ge=0, le=8760)
    # §17.2247 — disk + Docker volume alerts. Nothing watched either: the Phoenix volume reached 27.9 GB and this
    # filesystem has filled from Docker before. `disk.free_low` fires when a filesystem holding one of these
    # paths (inside the container; "/" is the overlay on Docker's root fs, i.e. the host disk every volume lives
    # on) has less than alert_disk_free_min_gb free OR less than alert_disk_free_min_pct % free; 0 disables
    # either. `disk.volume_large` fires per Docker volume above its limit (by-name override, else the default;
    # 0 disables) — sizes come from system_flags.volume_usage, recorded on the host by
    # scripts/record_volume_usage.sh (the container cannot see other volumes).
    alert_disk_paths: list[str] = Field(default_factory=lambda: ["/"])
    alert_disk_free_min_gb: float = Field(default=20.0, ge=0.0, le=1_000_000.0)
    alert_disk_free_min_pct: float = Field(default=10.0, ge=0.0, le=100.0)
    alert_volume_max_gb: float = Field(default=40.0, ge=0.0, le=1_000_000.0)
    alert_volume_max_gb_by_name: dict[str, float] = Field(default_factory=dict)
    # §17.2249 — the nightly evals (scripts/nightly_evals.sh records system_flags.last_nightly_evals): a failed
    # run fires `evals.nightly_failed`; a record older than this fires `evals.nightly_stale`. 0 disables the age
    # check. No record at all stays silent (the timer is not installed); `make doctor` says so.
    alert_nightly_evals_max_age_hours: int = Field(default=36, ge=0, le=8760)

    # §17.386 — /health window for the OOM-event summary. Aggregates
    # `system_alerts` rows with kind='container.oom_killed' (written by
    # the §17.161 host-side oom_watcher) into per-container counts +
    # most-recent timestamp. Set to 0 to disable the /health block
    # (the underlying alerts still land in the DB).
    oom_alerts_health_window_hours: int = Field(default=24, ge=0, le=720)

    # §17.388 — per-kind dedup-cooldown override. `alert_cooldown_seconds`
    # is the default for every kind; entries in this dict override it for
    # named kinds. Useful when one kind has a different cadence than the
    # rest — e.g., `host.oom_killed` may want a tighter cooldown than the
    # default 1 h so a multi-victim host OOM episode produces one alert per
    # comm without suppressing distinct victims, while
    # `calibration.no_fire` keeps the default to avoid notification storms
    # on the quarterly cron.
    #
    # JSON-parseable env: ALERT_KIND_COOLDOWNS='{"host.oom_killed":300,"calibration.no_fire":86400}'
    #
    # Values are clamped to [0, 86400] (same range as the scalar default)
    # by the model_validator below. 0 disables dedup for that kind (every
    # emit lands a row); 86400 is one day. Empty dict (the default) means
    # "no overrides — every kind uses alert_cooldown_seconds."
    alert_kind_cooldowns: dict[str, int] = Field(default_factory=dict)

    calibration_watchdog_enabled: bool = True
    calibration_watchdog_interval_seconds: int = Field(default=900, ge=60, le=86400)
    calibration_grace_minutes: int = Field(default=120, ge=10, le=1440)

    # §17.803 — role→model learning: a periodic golden re-A/B that STAGES swap
    # proposals (model_role_proposals) for human review as confirm cards. It
    # runs run_model_ab_task per role (real LLM calls), so it is default OFF and
    # scoped to the three roles with a golden task (coder/verifier/extract).
    # Nothing auto-swaps — accepting a proposal is what applies the override.
    model_role_learning_enabled: bool = False
    # Weekly by default (the goldens don't move often and each cycle costs LLM
    # calls). Range floor is one hour so a misconfig can't hammer the models.
    model_role_learning_interval_seconds: int = Field(
        default=7 * 86400, ge=3600, le=90 * 86400
    )
    # Repeats per (model, golden) trial — averages out per-call variance.
    model_role_learning_repeat: int = Field(default=3, ge=1, le=10)
    # Per-role EXTRA candidate model tags to A/B against the incumbent. A role
    # with no candidates is skipped (the incumbent alone can't be compared).
    # JSON-parseable env:
    #   MODEL_ROLE_LEARNING_CANDIDATES='{"model_coder":["kimi-k2.7-code:cloud","qwen3.5:397b-cloud"]}'
    model_role_learning_candidates: dict[str, list[str]] = Field(default_factory=dict)

    otel_enabled: bool = False
    otel_service_name: str = "scaffold-engine"
    otel_otlp_endpoint: str = ""           # http://otel-collector:4318/v1/traces
    # §17.3070 — the Phoenix API key the span exporter sends as ``Authorization: Bearer <key>`` (and the host scripts:
    # phoenix_retention.py, deploy_smoke.sh). Blank = no header, as before; Phoenix then must run with auth off
    # (docker-compose.yml: auth follows PHOENIX_SECRET). Mint one with `make phoenix-key`.
    phoenix_api_key: SecretStr = SecretStr("")
    # §17.3190 — Phoenix's admin bootstrap password (PHOENIX_ADMIN_PASSWORD, generated by install.sh / `make deploy`).
    # The engine only reads it to show it, once, to an admin who asks in Settings › Traces ("Show the Phoenix
    # password"); it is never logged and never in an audit row. Blank = the console says where it would come from.
    phoenix_admin_password: SecretStr = SecretStr("")
    #: the address a person opens to sign in to Phoenix (its port is published on the engine host's loopback only)
    phoenix_ui_url: str = "http://127.0.0.1:6006"
    # §17.2092 — the BatchSpanProcessor's buffer and the exporter's retry budget. The SDK defaults (queue 2048, 10 s per
    # batch) dropped spans on 2026-11-30 11:01 UTC: Phoenix answered 503 for ~20 s while the paper lab's daily ingest
    # ran, the worker sat in retries, the queue filled ("Queue full, dropping Span.") and a batch was abandoned at its
    # 10 s deadline. The queue holds one Phoenix stall of that length plus the ingest's own spans (~1-2k once the FINRA
    # store is batched) with room left over: 16384 spans is a few tens of MB at most. 512 per POST is the SDK's batch
    # (a larger POST only adds to the collector's backlog when it is already refusing); 5 s is the SDK's cadence.
    # 30 s per batch lets the exporter's backoff (1, 2, 4, 8 s) outlast a 15 s stall instead of giving up after ~6 s.
    otel_bsp_max_queue_size: int = Field(default=16384, ge=512, le=262144)
    otel_bsp_max_export_batch_size: int = Field(default=512, ge=1, le=8192)
    otel_bsp_schedule_delay_ms: int = Field(default=5000, ge=100, le=60000)
    otel_export_timeout_s: float = Field(default=30.0, ge=1.0, le=300.0)

    # Deep-search per-mode budget caps. Each producer caps how many
    # artifacts it fetches per /research invocation. GitHub budgets live
    # in the github_* block above (consolidated with existing settings).
    hf_max_files: int = Field(default=30, ge=1, le=200)
    so_max_answers: int = Field(default=20, ge=1, le=100)
    so_min_score: int = Field(default=10, ge=0, le=10000)
    reddit_max_posts: int = Field(default=20, ge=1, le=100)
    reddit_min_score: int = Field(default=50, ge=0, le=100000)
    reddit_min_comments: int = Field(default=10, ge=0, le=10000)
    # §17.125 — opt-in: when True, SO + Reddit forum modes also emit
    # below-gate items tagged source_type=disputed_claim (low confidence)
    # so retrieval can warn "commonly cited but disputed."
    forum_ingest_disputed: bool = False
    hn_max_items: int = Field(default=25, ge=1, le=200)
    hn_min_points: int = Field(default=100, ge=0, le=10000)
    arxiv_max_sections: int = Field(default=10, ge=1, le=50)
    wiki_max_pages: int = Field(default=10, ge=1, le=50)

    # Upstream HTTP cache (fetchv1: prefix in Redis). TTLs split by ref
    # mutability: SHA/revision-pinned → long; mutable → short. Body cap
    # mirrors the bounded-fetch limit (5 MB default).
    fetch_cache_ttl_default_seconds: int = Field(default=3600, ge=60, le=2592000)
    fetch_cache_ttl_immutable_seconds: int = Field(default=30 * 86400, ge=60, le=365 * 86400)
    fetch_cache_max_body_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024)
    # Cardinality cap. The body-bytes cap above bounds individual entry
    # size; this bounds the key COUNT to prevent a /research over a
    # monorepo (e.g. github:huge/repo walking 50k files) from blowing
    # out Redis. 0 disables the check entirely. §17.620 (audit #32) — the
    # count is now an O(1) DBSIZE against the fetch cache's own logical Redis
    # DB (fetch_cache_redis_db) rather than a SCAN over the shared keyspace.
    fetch_cache_max_keys: int = Field(default=50_000, ge=0, le=10_000_000)
    fetch_cache_count_interval_s: int = Field(default=30, ge=5, le=3600)
    # §17.620 (audit #32) — isolate fetch bodies in their own Redis logical DB
    # so the cardinality count is an exact, O(1) DBSIZE instead of a SCAN over
    # the shared 2GB allkeys-lru keyspace (dominated by millions of embedv3:*
    # keys). db0 holds the embedding/verifier/rag caches; db1 is free. Eviction
    # is still instance-wide under allkeys-lru, so this only isolates the
    # keyspace for counting, not the 2GB memory budget.
    fetch_cache_redis_db: int = Field(default=1, ge=0, le=15)

    # Verifier-verdict cache (llmverifyv1: prefix in Redis). Default OFF
    # because the verifier path is fail-closed and a stale cache hit could
    # mask a real regression. When ON, deterministic verifier calls
    # (temperature=0.0) skip the LLM when an identical (messages,
    # tool_schema, model) tuple was seen within the TTL window. Only
    # ``pass`` verdicts are cached — fails must re-run because W.1
    # feedback injection changes the retry prompt.
    cache_llm_responses: bool = False
    llm_response_cache_ttl_s: int = Field(default=3600, ge=60, le=30 * 86400)

    # RAG retrieval-result cache (ragv1: prefix in Redis). Default OFF
    # because retrieval-quality regressions are most visible on fresh
    # runs — a stale cache hit could mask a real drop. Short TTL (120 s)
    # when enabled, scoped to cover multi-node references to the same
    # query within a single job. Only ``status=ok`` responses without
    # warnings or below_threshold are cached.
    cache_rag_results: bool = False
    rag_result_cache_ttl_s: int = Field(default=120, ge=10, le=86400)
    rag_result_cache_max_value_bytes: int = Field(
        default=256 * 1024, ge=4 * 1024, le=5 * 1024 * 1024,
    )

    model_config = {"env_file": ".env", "extra": "ignore"}

    def __repr_args__(self):
        """§17.2079 — repr(), str(), f"{settings}" and pytest's rendering of a
        failed assertion all go through here: every value is masked."""
        for name, value in super().__repr_args__():
            yield name, (masked_setting(name, value) if name else value)

    @model_validator(mode="after")
    def _validate_alert_kind_cooldowns(self) -> "Settings":
        """§17.388 — clamp per-kind cooldown overrides to [0, 86400].

        Pydantic v2's ``Field(ge=..., le=...)`` constraint applies to
        scalar fields but not to dict values. Validate-after-load
        enforces the same range as the scalar default
        (`alert_cooldown_seconds`'s Field constraint) for every
        per-kind override. Out-of-range values are clamped (not
        rejected) so a typo in env var doesn't crash the orchestrator
        at boot — the operator sees a warning instead and the kind
        gets the nearest valid value.
        """
        clamped: dict[str, int] = {}
        for kind, seconds in (self.alert_kind_cooldowns or {}).items():
            if not isinstance(seconds, int):
                _logger.warning(
                    "config_alert_kind_cooldowns_bad_value: kind=%r value=%r — "
                    "must be int; dropping override",
                    kind, seconds,
                )
                continue
            if seconds < 0:
                _logger.warning(
                    "config_alert_kind_cooldowns_negative: kind=%r value=%d — "
                    "clamping to 0",
                    kind, seconds,
                )
                seconds = 0
            elif seconds > 86400:
                _logger.warning(
                    "config_alert_kind_cooldowns_over_cap: kind=%r value=%d — "
                    "clamping to 86400",
                    kind, seconds,
                )
                seconds = 86400
            clamped[kind] = seconds
        # Replace via object.__setattr__ because pydantic models are
        # mutable post-validation but the field still goes through the
        # __setattr__ machinery.
        object.__setattr__(self, "alert_kind_cooldowns", clamped)
        return self

    @model_validator(mode="after")
    def _warn_timeout_vs_reaper(self) -> "Settings":
        """If node_timeout_seconds >= stale_threshold_minutes*60 the reaper can
        mark a job 'failed' while a node is still mid-inference. Warn loudly at
        import time; don't fail startup since misconfig is recoverable.
        """
        reaper_seconds = self.stale_threshold_minutes * 60
        if self.node_timeout_seconds >= reaper_seconds:
            _logger.warning(
                "config_timeout_reaper_overlap: "
                "node_timeout_seconds=%d >= stale_threshold_minutes*60=%d — "
                "reaper may mark live jobs failed mid-execution. "
                "Lower node_timeout_seconds or raise stale_threshold_minutes.",
                self.node_timeout_seconds, reaper_seconds,
            )
        return self


settings = Settings()

# §17.484 — snapshot the env/config-seeded model tag for every switchable role
# BEFORE any runtime override is applied. `set_runtime_model` mutates the live
# settings singleton (and §17.484 persists the choice to the model_overrides
# table, reloaded at startup), so the original .env value would otherwise be
# unrecoverable. `clear_runtime_model` / the web "reset to env" path restore
# from this snapshot. Captured here, at module load, when settings.<role> still
# holds the pristine env value.
_ENV_MODEL_DEFAULTS = {role: getattr(settings, role) for role in SWITCHABLE_ROLE_FIELDS}
# §17.2162 — the PROVIDER half of the same snapshot: `clear_runtime_provider`
# used to revert to the class default while `clear_runtime_model` reverted to
# env, so a cleared override on an env-pinned role (MODEL_CODER_PROVIDER=
# anthropic) silently moved it to another backend.
_ENV_PROVIDER_DEFAULTS = {
    role: getattr(settings, provider_field_for(role), None)
    for role in SWITCHABLE_ROLE_FIELDS
}


def env_default_provider(role: str) -> str | None:
    """The env/config-seeded provider for ``role`` (None = unset, follows the global default)."""
    if role not in _ENV_PROVIDER_DEFAULTS:
        raise ValueError(
            f"unknown switchable role {role!r}; must be one of "
            f"{sorted(SWITCHABLE_ROLE_FIELDS)}"
        )
    return _ENV_PROVIDER_DEFAULTS[role]


def env_default_model(role: str) -> str:
    """The env/config-seeded model tag for ``role`` (pre-override), used to
    show "vs default" in the UI and to revert on reset. Raises on a
    non-switchable role."""
    if role not in _ENV_MODEL_DEFAULTS:
        raise ValueError(
            f"unknown switchable role {role!r}; must be one of "
            f"{sorted(SWITCHABLE_ROLE_FIELDS)}"
        )
    return _ENV_MODEL_DEFAULTS[role]


def clear_runtime_model(role: str) -> None:
    """§17.484 — revert a switchable role to its env/config default (the
    inverse of ``set_runtime_model``). Raises on a non-switchable role."""
    if role not in _ENV_MODEL_DEFAULTS:
        raise ValueError(
            f"unknown switchable role {role!r}; must be one of "
            f"{sorted(SWITCHABLE_ROLE_FIELDS)}"
        )
    setattr(settings, role, _ENV_MODEL_DEFAULTS[role])


def get_model(role: str, overrides: dict | None = None) -> str:
    """Return model tag: override > env var > default.

    Restricted to ROLE_FIELDS allowlist to prevent arbitrary attribute access.
    Empty-string overrides are rejected explicitly rather than silently
    falling through to the default — pass the role's setting tag, or omit
    the entry entirely.
    """
    if role not in ROLE_FIELDS:
        raise ValueError(
            f"unknown role {role!r}; must be one of {sorted(ROLE_FIELDS)}"
        )
    if overrides and role in overrides:
        override_value = overrides[role]
        if override_value is None:
            # Omit-the-key semantics: caller explicitly nulled the override.
            return getattr(settings, role)
        if not isinstance(override_value, str) or not override_value.strip():
            raise ValueError(
                f"override for role {role!r} must be a non-empty string"
            )
        return override_value
    return getattr(settings, role)
