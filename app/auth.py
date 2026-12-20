"""API key authentication dependency for Scaffold Engine."""
import secrets
import logging
from fastapi import Request, Security, HTTPException, status
from fastapi.security import APIKeyHeader

from app.config import settings
from app.database import async_session
from app.authz import ADMIN_PRINCIPAL, Principal, principal_for_key_row
from app.modules import audit as _audit
from app.modules import frontdoor as _frontdoor
from app.modules import on_behalf_of as _obo
from app.modules import sso as _sso
from app.modules.api_keys import resolve_key
from app.utils.exc_text import describe_exc

_logger = logging.getLogger(__name__)

_RAW_KEY = settings.scaffold_api_key.get_secret_value()

if not _RAW_KEY:
    # §17.807 — multi-user installs MAY run without a master key (auth then
    # rests entirely on minted scoped keys), so an empty master is only fatal
    # when neither the explicit opt-out nor multi-user mode is in force.
    if not settings.scaffold_auth_disabled and not settings.multi_user_enabled:
        raise RuntimeError(
            "SCAFFOLD_API_KEY is empty. Set it, set MULTI_USER_ENABLED=true and "
            "mint scoped keys (make key-add), or set SCAFFOLD_AUTH_DISABLED=1 to "
            "run without authentication (NOT recommended outside local dev)."
        )
    if settings.scaffold_auth_disabled:
        _logger.warning(
            "SCAFFOLD_AUTH_DISABLED=1 — API authentication is OFF. Do not run this way in prod."
        )

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

# Paths exempt from API-key auth. Health probes need to be accessible
# without credentials so external orchestrators (compose healthchecks,
# uptime pingers, etc.) can read the dependency status. Adding a future
# /healthz alias is a one-line set extension here.
#
# X.26: ``settings.metrics_path`` is exempted because Prometheus scrapers
# don't carry our X-API-Key header by convention, and the surface is
# read-only counters/gauges with no PII (matches the /health rationale).
# The set is built at module load — if metrics_path is reconfigured, the
# orchestrator must restart for the exemption to track.
# §17.840 — /auth/login (password → console credential, throttled) and
# /auth/account/status (does an account exist?) must be reachable by a
# not-yet-authenticated browser: they ARE the sign-in flow. Exact paths only —
# the admin-authed /auth/account/setup is NOT exempt.
_AUTH_EXEMPT_PATHS = frozenset({
    "/health", "/", settings.metrics_path,
    "/auth/login", "/auth/account/status",
    "/setup/runner/local_runner_mcp.py",   # §17.1146 — the target machine fetches the helper with plain curl
    # §17.3020 — the SSO sign-in itself: start, the provider's redirect back, and logout (which revokes only with
    # the session's own CSRF token). Login/callback answer 404 while SSO is off.
    "/auth/oidc/login", "/auth/oidc/callback", "/auth/logout",
    # §17.3180 — the Open WebUI pipelines collect their per-user key here with THEIR OWN token (the route checks it;
    # app/routers/frontdoor.py), so they never need the engine's master key for it
    "/frontdoor/owui/credential",
})

# Prefix-based auth exemption. ``/ui/*`` is the standalone operator SPA
# (no-build static assets). Only the asset-serving layer is exempt — the
# SPA itself sends X-API-Key on every API call (it reads it from browser
# localStorage), so the API surface behind it stays fully gated.
#
# §17.857 — the retired /web console's ``/web/`` + ``/static/`` entries are
# gone with the module: the §17.820 redirect stubs served their one grace
# release (v1.4.0), and the root /static mount carried only /web assets.
_AUTH_EXEMPT_PREFIXES = ("/ui/",)

# §17.2182 — key-less for GET/HEAD ONLY. GET /research/pdf is a redirect to
# the SPA's PDF upload (no data); the POST on the same path ingests and stays
# key-gated, which is why this cannot live in _AUTH_EXEMPT_PATHS (path-only).
_AUTH_EXEMPT_GET_PATHS = frozenset({"/research/pdf"})


async def principal_for_key(
    key: str | None, *, on_behalf_of: str | None = None, method: str = "", path: str = "",
    on_behalf_of_name: str | None = None,
) -> Principal | None:
    """The one key check: the master key (constant-time) or, in multi-user mode, a live scoped key → its Principal.

    None when the key authenticates as nobody. §17.3010 — every surface resolves its caller here: the HTTP API
    (``require_api_key``), the OpenAI surface (``require_openai_key``), the /mcp mount (``mcp_server.ApiKeyASGIGuard``)
    and the stdio MCP server (``SCAFFOLD_MCP_KEY``), so none of them can drift into a master-key-only special case.
    ``on_behalf_of`` is the ``X-Scaffold-On-Behalf-Of`` value the caller sent (§17.2960); a malformed one on a
    service key raises the 400 ``on_behalf_of.delegate`` raises."""

    # §17.596 — HTTP headers decode as latin-1, so a non-ASCII byte in the
    # X-API-Key value yields a str that secrets.compare_digest rejects with
    # `TypeError: comparing strings with non-ASCII characters`. Left uncaught
    # it escapes the auth dependency as a 500 + an error_logs row (and can trip
    # the unresolved-errors watchdog at threshold=1) instead of the intended
    # 401 — the same failure class §17.441 fixed for RecursionError. Treat the
    # TypeError as a failed comparison.
    #
    # Master key is checked first (constant-time) and, on match, authenticates
    # as the admin/bootstrap key regardless of mode. The ``_RAW_KEY`` guard
    # prevents an empty master (allowed in multi-user mode) from matching an
    # empty/omitted header via compare_digest("", "").
    try:
        is_admin = bool(_RAW_KEY) and key is not None and secrets.compare_digest(key, _RAW_KEY)
    except TypeError:
        is_admin = False
    if is_admin:
        # §17.810 — the master key authenticates as the admin principal.
        # §17.2960 — a front door's user is honoured only for a flagged service key; the master key sending the
        # header stays itself (on_behalf_of.ignored logs it once per key).
        # §17.3181 — unless per-person Open WebUI workspaces are on: then a request naming a front-door user with the
        # master key is the pipelines falling back (they could not collect the managed key), and serving it would
        # make that user the admin. Refused, never downgraded (fail closed).
        if on_behalf_of is not None:
            if await _frontdoor.per_user_on():
                raise _frontdoor.refused()
            _obo.ignored(None, path)
        return ADMIN_PRINCIPAL

    # §17.807 — multi-user mode: a presented key that isn't the master may still
    # be a live scoped key (api_keys, mig 066), matched by SHA-256 digest. The
    # DB is consulted only here (non-admin key + multi-user on), so single-user
    # installs keep the pure in-memory compare above with no per-request query.
    #
    # §17.810 — resolve to the key's Principal (identity from its owner tag, role
    # from the row). A missing/revoked key yields None → 401.
    # §17.3181 — with multi-user off, the scoped keys still accepted are the engine-managed Open WebUI keys
    # (app/modules/frontdoor.py): the per-user key while per-person workspaces are on and, §17.3230, the pipelines' own
    # shared key while they are off. The lookup runs only while one of them is live.
    if key and (settings.multi_user_enabled or await _frontdoor.managed_live()):
        try:
            async with async_session() as session:
                row = await resolve_key(session, key)
                if row is not None and not settings.multi_user_enabled and not _frontdoor.accepted_without_multi_user(row):
                    row = None
                if row is not None:
                    if on_behalf_of is None:
                        return principal_for_key_row(row)
                    # §17.3230 — the shared Open WebUI key never acts for a user, whatever its row says
                    if row.get("acts_for_users") and row.get("managed") != _frontdoor.SHARED:
                        return await _obo.delegate(session, row, on_behalf_of, method=method, path=path,
                                                   name=on_behalf_of_name)
                    if await _frontdoor.per_user_on():
                        raise _frontdoor.refused()
                    # §17.3240 — the shared Open WebUI key staying itself is shared mode working, not a misconfiguration
                    if row.get("managed") != _frontdoor.SHARED:
                        _obo.ignored(row.get("id"), path)
                    return principal_for_key_row(row)
        except TypeError:
            # Non-ASCII header byte reaches hashlib as-is (utf-8 encodable), so
            # this is unreachable in practice; kept symmetric with the master
            # path so a lookup fault still degrades to a clean 401, not a 500.
            pass

    return None


async def authenticate_request(request: Request, key: str | None, *, probe: bool = False) -> bool:
    """``principal_for_key`` for an HTTP request: on success the caller's Principal is attached to
    ``request.state`` (read by ``authz.get_principal`` and by the MCP tools). Shared by ``require_api_key``,
    ``require_openai_key``, the /mcp guard and §17.2940's ``caller_holds_a_key`` so no gate can drift from another.

    §17.3020 — with NO key presented, a signed-in browser's SSO session cookie is the credential
    (``sso.principal_for_request``: the same Principal type; an unsafe method must carry the session's
    X-CSRF-Token or it is a 403). A presented key always decides on its own, and with SSO off no cookie is read."""
    if key is None:
        principal = await _sso.principal_for_request(request)
    else:
        principal = await principal_for_key(
            key,
            on_behalf_of=_obo.presented(getattr(request, "headers", None)),
            on_behalf_of_name=_obo.presented_name(getattr(request, "headers", None)),
            method=request.method,
            path=request.url.path,
        )
    if principal is None:
        # §17.3030 — a refused credential is an audit event (aggregated per address); a probe asking "does this
        # caller hold a key?" (/health) is not a sign-in attempt
        if not probe:
            _audit.note_auth_failure(request, "invalid_key" if key is not None else "no_credential")
        return False
    request.state.principal = principal
    # §17.3030 — the caller for this request's context (cost attribution, quotas) and one auth.success per window
    _audit.bind_principal(principal)
    _audit.note_auth_success(request, principal)
    return True


async def require_api_key(
    request: Request,
    key: str | None = Security(api_key_header),
) -> str:
    """Validate X-API-Key header. Returns the key on success, raises 401 on failure."""
    path = request.url.path
    if path in _AUTH_EXEMPT_PATHS:
        return ""
    if request.method in ("GET", "HEAD") and path in _AUTH_EXEMPT_GET_PATHS:
        return ""
    if any(path.startswith(p) for p in _AUTH_EXEMPT_PREFIXES):
        # /ui asset serving is exempt in EVERY mode (incl. multi-user) — a
        # keyless browser must be able to load the SPA login; the SPA sends
        # its own X-API-Key on every API call, so the API stays gated.
        return ""

    # Explicit opt-out only — empty key with no opt-out would have raised at import
    if settings.scaffold_auth_disabled:
        return ""

    # §17.3020 — no key: the SSO session cookie may still authenticate (None when SSO is off)
    if await authenticate_request(request, key or None):
        return key or ""

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing API key",
    )


async def caller_holds_a_key(request: Request) -> bool:
    """§17.2940 — may this caller read an auth-exempt route's operator detail (/health's ``checks``)?

    /health stays key-less so container healthchecks and uptime pingers keep working, but its dependency detail
    (model names, pool URLs, cache sizes, alert destinations, error text) is for keyed callers. True when the
    X-API-Key header passes the same check every other route uses, or when auth is explicitly disabled (then
    every route is open anyway). Fails closed: any fault in the lookup (DB down for a scoped key) is False, never
    a 500 on the liveness probe."""
    if settings.scaffold_auth_disabled:
        return True
    key = request.headers.get("X-API-Key") or None   # §17.3020 — none sent: a signed-in SSO browser still counts
    try:
        return await authenticate_request(request, key, probe=True)
    except Exception as exc:  # the liveness body must still answer
        _logger.warning("health_key_check_failed: %s", describe_exc(exc)[:200])
        return False


# §17.788 — auth for the native OpenAI surface (/v1/*) and the /mcp mount. OpenAI
# and MCP clients send the key as ``Authorization: Bearer <key>``, not ``X-API-Key``;
# both are mounted sub-apps (bypassing the global require_api_key dependency), so
# they carry their own guards. Either header is accepted — the /ui SPA sends
# X-API-Key, external clients send Bearer — and the key goes through the SAME
# ``authenticate_request`` as every other route (§17.3010: it used to be compared
# against the master key only). The 401 is raised as an OpenAI-shaped envelope by
# the /v1 sub-app's exception handler (openai_compat.py), which stock OpenAI SDKs
# expect.
_authorization_header = APIKeyHeader(name="Authorization", auto_error=False)


def _bearer_token(raw: str | None) -> str | None:
    """Extract the token from an ``Authorization: Bearer <token>`` value.

    Tolerant of the ``Bearer `` prefix (case-insensitive) and of a bare token.
    Returns None for an empty/malformed header.
    """
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip() or None
    # §17.3014 — "Bearer " splits to the scheme word alone; it carried no token. Read as a bare token it reached the
    # scoped-key lookup (a DB query for the key "Bearer") once /v1 accepted scoped keys (§17.3010).
    if len(parts) == 1 and parts[0].lower() == "bearer":
        return None
    return raw.strip() or None


def presented_key(authorization: str | None, x_api_key: str | None) -> str | None:
    """The credential a Bearer-or-X-API-Key surface was handed: the Bearer token when one was sent, else
    X-API-Key (a valid Bearer wins over a junk X-API-Key, as before). None when neither carries a value."""
    return _bearer_token(authorization) or (x_api_key or None)


async def require_openai_key(
    request: Request,
    bearer: str | None = Security(_authorization_header),
    x_api_key: str | None = Security(api_key_header),
) -> str:
    """Validate the caller for the native OpenAI surface.

    Accepts ``Authorization: Bearer <key>`` OR ``X-API-Key``. Returns the matched
    key on success; raises 401 on failure (the /v1 sub-app formats it as an
    OpenAI ``{"error": {...}}`` envelope).

    §17.3010 — any key the rest of the API accepts: the master key, a scoped key
    (multi-user) and a service key acting On-Behalf-Of a front-door user. The
    caller's Principal lands on ``request.state`` like everywhere else, and the
    /v1 handlers forward the caller's OWN credentials through the native_chat
    in-process loopback (``engine_client.bind_caller``), so every job, session
    and setting the chat reaches is owner-scoped / admin-gated by the route it
    calls. (Before, this compared against the master key only, because the
    loopback re-authenticated as the master key and could not carry a caller.)
    """
    if settings.scaffold_auth_disabled:
        return ""

    candidate = presented_key(bearer, x_api_key)
    # §17.3020 — no key presented: the SSO session cookie may authenticate (the returned key is then "")
    if await authenticate_request(request, candidate):
        return candidate or ""
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing API key",
    )
