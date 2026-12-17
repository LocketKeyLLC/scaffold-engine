"""§17.3020 — single sign-on: OpenID Connect login and the SPA's server-side session.

Humans reached the engine only with an API key (master or scoped, §17.807/810) or the operator account's password,
which hands the browser the master key (§17.840). With ``OIDC_ENABLED=true`` the native SPA also offers "Sign in
with <provider>" against any standards-compliant OpenID Connect provider (Authentik, Keycloak, Google, Entra):

* **Login** — Authorization Code flow with PKCE (S256) as a confidential client. The provider's endpoints and signing
  keys come from ``<issuer>/.well-known/openid-configuration`` (whose ``issuer`` must equal the configured one). A
  started login is a ``sso_login_states`` row holding the SHA-256 of ``state``, the ``nonce`` and the PKCE verifier,
  and the same ``state`` rides a short-lived HttpOnly cookie, so a callback must come back to the browser that
  started it (login CSRF) and the row is consumed by the callback (a replayed state finds nothing).
* **id_token** — signature checked against the provider's JWKS (asymmetric algorithms only: never ``none``, never an
  HMAC keyed with the client secret), the key picked by ``kid`` with ONE refetch for an unknown kid (key rotation),
  then ``iss``, ``aud`` (and ``azp`` for a multi-audience token), ``exp``/``iat`` (60 s leeway) and ``nonce``.
* **Principal** — the (issuer, subject) pair, never the e-mail, maps to an engine principal through
  ``sso_principals``. A first login writes a row with role ``user`` and the derived identity ``sso:<issuer
  tag>/<subject>``: least privilege. Admin comes only from an operator mapping (``make sso-map``, which stamps
  ``mapped_at`` and then always wins) or, when the operator configured one, the admin allow-list
  (``OIDC_ADMIN_CLAIM`` + ``OIDC_ADMIN_VALUES``) read from the SIGNED id_token — never from userinfo or an unsigned
  source. The role is resolved on every request, so a mapping change applies to live sessions at once.
* **Session** — a random token in an HttpOnly, SameSite=Lax cookie (Secure when the redirect URI is https); the row
  keeps only its SHA-256. It ends after ``OIDC_SESSION_IDLE_MINUTES`` without a request, ``OIDC_SESSION_MAX_HOURS``
  after login, or at logout/``make sso-revoke`` (``revoked_at``).
* **CSRF** — a cookie credential rides every request the browser makes, so an unsafe method (anything but
  GET/HEAD/OPTIONS) authenticated by the session must also carry ``X-CSRF-Token`` equal to the session's CSRF token
  (handed to the SPA in a readable cookie; the row keeps its SHA-256). Missing or wrong → 403.

``app.auth.authenticate_request`` asks ``principal_for_request`` ONLY when no API key was presented, so a key keeps
working exactly as before, and with SSO off no cookie is ever read: today's behaviour unchanged.
"""
from __future__ import annotations

import base64
import hashlib
import dataclasses
import hmac
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx
import jwt
from fastapi import HTTPException, status
from sqlalchemy import text

from app.authz import ROLE_ADMIN, ROLE_USER, VALID_ROLES, Principal
from app.modules import audit as _audit
from app.config import settings
from app.database import async_session

logger = logging.getLogger("scaffold")

SESSION_COOKIE = "scaffold_session"
CSRF_COOKIE = "scaffold_csrf"
CSRF_HEADER = "X-CSRF-Token"
STATE_COOKIE = "scaffold_oidc_state"
STATE_COOKIE_PATH = "/auth/oidc"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: asymmetric signatures only: ``none`` is unsigned and an HS* token is keyed with the client secret (which this
#: engine also holds), so neither proves the PROVIDER issued the token
ALLOWED_ALGS = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"})
LEEWAY_SECS = 60
LOGIN_TTL_SECS = 600
DISCOVERY_TTL_SECS = 3600.0
JWKS_TTL_SECS = 3600.0
#: an unknown ``kid`` refetches the JWKS at most this often (rotation, without letting junk tokens hammer the IdP)
JWKS_REFRESH_MIN_SECS = 30.0
#: refuse to start a login while this many un-consumed logins are pending (the login route is unauthenticated)
MAX_PENDING_LOGINS = 5000
#: the session's last_seen_at is written at most once per this many seconds (not on every request)
TOUCH_EVERY_SECS = 60
DEFAULT_RETURN_TO = "/ui/"

#: a subject that is safe to show inside an identity as-is; anything else is hashed
_SAFE_SUBJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@:+-]{0,127}")
_ERROR_CODE = re.compile(r"[a-z_]{1,40}")

#: tests point the provider calls at a fake IdP (httpx.MockTransport); production leaves it None (real network)
_transport: httpx.AsyncBaseTransport | None = None


class SsoError(Exception):
    """A refused login step. ``code`` is a short machine reason (it ends up in the SPA's ``sso_error``)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code if _ERROR_CODE.fullmatch(code) else "refused"
        self.detail = detail


# ── configuration ──────────────────────────────────────────────────────────
_warned_incomplete = False


def _missing_config() -> list[str]:
    missing = []
    if not settings.oidc_issuer.strip():
        missing.append("OIDC_ISSUER")
    if not settings.oidc_client_id.strip():
        missing.append("OIDC_CLIENT_ID")
    if not settings.oidc_client_secret.get_secret_value():
        missing.append("OIDC_CLIENT_SECRET")
    if not settings.oidc_redirect_uri.strip():
        missing.append("OIDC_REDIRECT_URI")
    return missing


def enabled() -> bool:
    """SSO is on AND fully configured. A half-configured install is OFF (fail closed) and says why once."""
    global _warned_incomplete
    if not settings.oidc_enabled:
        return False
    missing = _missing_config()
    if missing:
        if not _warned_incomplete:
            _warned_incomplete = True
            logger.error('event="sso_disabled_incomplete_config" missing=%s', ",".join(missing))
        return False
    return True


def provider_name() -> str:
    return (settings.oidc_provider_name or "SSO").strip()[:60] or "SSO"


def cookie_secure() -> bool:
    """Secure cookies when the engine is reached over https (the registered redirect URI says which)."""
    return urlsplit(settings.oidc_redirect_uri.strip()).scheme == "https"


def _issuer() -> str:
    return settings.oidc_issuer.strip()


def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# ── provider metadata + signing keys ───────────────────────────────────────
@dataclass(frozen=True)
class ProviderMeta:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str


_meta_cache: tuple[str, ProviderMeta, float] | None = None
_jwks_cache: tuple[str, dict[str | None, jwt.PyJWK], float] | None = None


def reset_caches() -> None:
    """Forget discovery + JWKS (tests; an operator changing the issuer restarts the engine anyway)."""
    global _meta_cache, _jwks_cache
    _meta_cache = None
    _jwks_cache = None


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10.0, transport=_transport, follow_redirects=False)


def _endpoint(doc: dict, name: str, issuer: str) -> str:
    """An endpoint from the discovery document: an absolute URL, https unless the issuer itself is plain http."""
    value = doc.get(name)
    if not isinstance(value, str) or not value:
        raise SsoError("discovery", f"discovery document has no {name}")
    scheme = urlsplit(value).scheme
    if scheme != "https" and not (scheme == "http" and urlsplit(issuer).scheme == "http"):
        raise SsoError("discovery", f"{name} is not an https URL")
    return value


async def provider() -> ProviderMeta:
    """The configured issuer's discovery document (cached an hour). Its ``issuer`` must equal the configured one."""
    global _meta_cache
    issuer = _issuer()
    now = time.monotonic()
    if _meta_cache is not None and _meta_cache[0] == issuer and now - _meta_cache[2] < DISCOVERY_TTL_SECS:
        return _meta_cache[1]
    url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    try:
        async with _client() as c:
            resp = await c.get(url)
    except httpx.HTTPError as exc:
        raise SsoError("discovery", f"cannot reach the provider: {type(exc).__name__}") from None
    if resp.status_code != 200:
        raise SsoError("discovery", f"discovery answered HTTP {resp.status_code}")
    try:
        doc = resp.json()
    except ValueError:
        raise SsoError("discovery", "discovery document is not JSON") from None
    if not isinstance(doc, dict) or doc.get("issuer") != issuer:
        raise SsoError("discovery", "the discovery document names another issuer (OIDC_ISSUER must match it exactly)")
    meta = ProviderMeta(
        issuer=issuer,
        authorization_endpoint=_endpoint(doc, "authorization_endpoint", issuer),
        token_endpoint=_endpoint(doc, "token_endpoint", issuer),
        jwks_uri=_endpoint(doc, "jwks_uri", issuer),
    )
    _meta_cache = (issuer, meta, now)
    return meta


async def _fetch_jwks(meta: ProviderMeta) -> dict[str | None, jwt.PyJWK]:
    global _jwks_cache
    try:
        async with _client() as c:
            resp = await c.get(meta.jwks_uri)
    except httpx.HTTPError as exc:
        raise SsoError("jwks", f"cannot fetch the signing keys: {type(exc).__name__}") from None
    if resp.status_code != 200:
        raise SsoError("jwks", f"JWKS answered HTTP {resp.status_code}")
    try:
        doc = resp.json()
    except ValueError:
        raise SsoError("jwks", "JWKS is not JSON") from None
    keys: dict[str | None, jwt.PyJWK] = {}
    for jwk in (doc.get("keys") if isinstance(doc, dict) else None) or []:
        if not isinstance(jwk, dict) or jwk.get("use") not in (None, "sig"):
            continue   # an encryption key never verifies a signature
        try:
            keys[jwk.get("kid") if isinstance(jwk.get("kid"), str) else None] = jwt.PyJWK(jwk)
        except (jwt.PyJWKError, jwt.InvalidKeyError):
            continue   # a key type this library cannot use is skipped, not fatal
    _jwks_cache = (meta.jwks_uri, keys, time.monotonic())
    return keys


async def _signing_key(meta: ProviderMeta, kid: str | None) -> jwt.PyJWK:
    """The provider key for ``kid``. An unknown kid refetches the JWKS once (the provider rotated its keys)."""
    now = time.monotonic()
    cached = _jwks_cache
    fresh = cached is not None and cached[0] == meta.jwks_uri and now - cached[2] < JWKS_TTL_SECS
    keys = cached[1] if fresh and cached is not None else await _fetch_jwks(meta)

    def pick(ks: dict[str | None, jwt.PyJWK]) -> jwt.PyJWK | None:
        if kid is not None:
            return ks.get(kid)
        return next(iter(ks.values())) if len(ks) == 1 else None

    key = pick(keys)
    if key is None and fresh and cached is not None and now - cached[2] >= JWKS_REFRESH_MIN_SECS:
        key = pick(await _fetch_jwks(meta))
    if key is None:
        raise SsoError("invalid_token", "the id_token was signed by a key the provider does not publish")
    return key


async def verify_id_token(raw: str, *, nonce: str, meta: ProviderMeta) -> dict[str, Any]:
    """The id_token's claims once its signature, issuer, audience, lifetime and nonce all check out."""
    try:
        header = jwt.get_unverified_header(raw)
    except jwt.PyJWTError:
        raise SsoError("invalid_token", "the id_token is not a JWT") from None
    alg = header.get("alg")
    if alg not in ALLOWED_ALGS:
        raise SsoError("invalid_token", f"id_token algorithm {alg!r} is not accepted (asymmetric signatures only)")
    kid = header.get("kid") if isinstance(header.get("kid"), str) else None
    key = await _signing_key(meta, kid)
    key_alg = key._jwk_data.get("alg") if isinstance(getattr(key, "_jwk_data", None), dict) else None
    if key_alg and key_alg != alg:
        raise SsoError("invalid_token", "the id_token's algorithm is not the signing key's")
    client_id = settings.oidc_client_id.strip()
    try:
        claims = jwt.decode(
            raw, key.key, algorithms=[alg], audience=client_id, issuer=meta.issuer, leeway=LEEWAY_SECS,
            options={"require": ["iss", "sub", "aud", "exp", "iat"]},
        )
    except jwt.ExpiredSignatureError:
        raise SsoError("expired", "the id_token has expired") from None
    except jwt.InvalidAudienceError:
        raise SsoError("wrong_audience", "the id_token is for another client") from None
    except jwt.InvalidIssuerError:
        raise SsoError("wrong_issuer", "the id_token comes from another issuer") from None
    except jwt.InvalidSignatureError:
        raise SsoError("bad_signature", "the id_token's signature does not verify") from None
    except jwt.PyJWTError as exc:
        raise SsoError("invalid_token", type(exc).__name__) from None
    aud = claims.get("aud")
    if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != client_id:
        raise SsoError("wrong_audience", "a multi-audience id_token must name this client as azp")
    got = claims.get("nonce")
    if not isinstance(got, str) or not hmac.compare_digest(got, nonce):
        raise SsoError("bad_nonce", "the id_token's nonce is not this login's")
    sub = claims.get("sub")
    if not isinstance(sub, str) or not 1 <= len(sub) <= 255:
        raise SsoError("invalid_token", "the id_token has no usable subject")
    return claims


# ── the login flow ─────────────────────────────────────────────────────────
def pkce_pair() -> tuple[str, str]:
    """(code_verifier, S256 code_challenge) — RFC 7636."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def safe_return_to(raw: str | None) -> str:
    """Where a finished login lands: a path inside the SPA (``/ui/…``), never another origin."""
    value = (raw or "").strip()
    if (not value.startswith("/ui/") or len(value) > 500 or "\\" in value
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)):
        return DEFAULT_RETURN_TO
    return value


async def begin_login(return_to: str | None) -> tuple[str, str]:
    """Start a login: (the provider's authorize URL to redirect to, the state for the browser cookie)."""
    meta = await provider()
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier, challenge = pkce_pair()
    async with async_session() as db:
        await db.execute(text("DELETE FROM sso_login_states WHERE expires_at < now()"))
        pending = (await db.execute(text("SELECT count(*) FROM sso_login_states"))).scalar() or 0
        if pending >= MAX_PENDING_LOGINS:
            await db.commit()
            raise SsoError("busy", "too many sign-ins in flight; retry in a few minutes")
        await db.execute(text(
            "INSERT INTO sso_login_states (state_hash, nonce, code_verifier, return_to, expires_at) "
            "VALUES (:h, :nonce, :verifier, :return_to, now() + CAST(:ttl AS integer) * interval '1 second')"
        ), {"h": _h(state), "nonce": nonce, "verifier": verifier, "return_to": safe_return_to(return_to),
            "ttl": LOGIN_TTL_SECS})
        await db.commit()
    params = {
        "response_type": "code",
        "client_id": settings.oidc_client_id.strip(),
        "redirect_uri": settings.oidc_redirect_uri.strip(),
        "scope": settings.oidc_scopes.strip() or "openid",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    sep = "&" if "?" in meta.authorization_endpoint else "?"
    return meta.authorization_endpoint + sep + urlencode(params), state


async def _consume_state(state: str) -> dict[str, Any] | None:
    async with async_session() as db:
        row = (await db.execute(text(
            "DELETE FROM sso_login_states WHERE state_hash = :h "
            "RETURNING nonce, code_verifier, return_to, expires_at > now() AS live"
        ), {"h": _h(state)})).mappings().first()
        await db.commit()
    return dict(row) if row is not None else None


async def _exchange_code(meta: ProviderMeta, code: str, verifier: str) -> str:
    """The token endpoint's id_token for ``code`` (client authenticated as configured)."""
    client_id = settings.oidc_client_id.strip()
    secret = settings.oidc_client_secret.get_secret_value()
    data = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "redirect_uri": settings.oidc_redirect_uri.strip()}
    headers = {"Accept": "application/json"}
    if settings.oidc_client_auth_method.strip() == "client_secret_post":
        data.update(client_id=client_id, client_secret=secret)
    else:   # client_secret_basic (RFC 6749 §2.3.1: each part form-encoded, then Basic)
        cred = f"{quote(client_id, safe='')}:{quote(secret, safe='')}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(cred).decode()
    try:
        async with _client() as c:
            resp = await c.post(meta.token_endpoint, data=data, headers=headers)
    except httpx.HTTPError as exc:
        raise SsoError("token_exchange", f"cannot reach the token endpoint: {type(exc).__name__}") from None
    if resp.status_code != 200:
        try:
            err = str((resp.json() or {}).get("error") or "")[:60]
        except ValueError:
            err = ""
        raise SsoError("token_exchange", f"token endpoint answered HTTP {resp.status_code} {err}".strip())
    try:
        body = resp.json()
    except ValueError:
        raise SsoError("token_exchange", "token response is not JSON") from None
    id_token = body.get("id_token") if isinstance(body, dict) else None
    if not isinstance(id_token, str) or not id_token:
        raise SsoError("token_exchange", "the token response carries no id_token (is the 'openid' scope set?)")
    return id_token


async def finish_login(code: str | None, state: str | None, browser_state: str | None) -> tuple[dict[str, Any], str]:
    """Complete a login: (the verified id_token claims, where to send the browser). SsoError on any refusal."""
    if not state or not browser_state or not hmac.compare_digest(state, browser_state):
        raise SsoError("bad_state", "the callback's state is not the one this browser started")
    pending = await _consume_state(state)
    if pending is None or not pending.get("live"):
        raise SsoError("bad_state", "unknown, expired or already-used state")
    if not code:
        raise SsoError("missing_code", "the provider sent no authorization code")
    meta = await provider()
    id_token = await _exchange_code(meta, code, pending["code_verifier"])
    claims = await verify_id_token(id_token, nonce=pending["nonce"], meta=meta)
    return claims, safe_return_to(pending.get("return_to"))


# ── principals ─────────────────────────────────────────────────────────────
def derived_identity(issuer: str, subject: str) -> str:
    """``sso:<8 hex of the issuer>/<subject>``: the issuer tag keeps two providers' equal subjects apart; a subject
    outside the safe alphabet is replaced by its hash."""
    tag = _h(issuer)[:8]
    part = subject if _SAFE_SUBJECT.fullmatch(subject) else "h-" + _h(subject)[:32]
    return f"sso:{tag}/{part}"


def admin_by_claim(claims: dict[str, Any]) -> bool:
    """The operator's optional allow-list against the SIGNED id_token: off unless both settings are set."""
    name = settings.oidc_admin_claim.strip()
    allowed = {v.strip() for v in settings.oidc_admin_values.split(",") if v.strip()}
    if not name or not allowed:
        return False
    value = claims.get(name)
    if isinstance(value, str):
        have = {value}
    elif isinstance(value, list):
        have = {v for v in value if isinstance(v, str)}
    else:
        have = set()
    return bool(have & allowed)


def _display_name(claims: dict[str, Any]) -> str | None:
    for name in ("name", "preferred_username", "email"):
        value = claims.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
    return None


def principal_from_row(row: dict[str, Any]) -> Principal:
    """The session's Principal: the operator mapping when one exists, else the claim allow-list, else ``user``."""
    identity = (row.get("identity") or "").strip() or derived_identity(row["issuer"], row["subject"])
    if row.get("mapped_at") is not None:
        role = row.get("role") or ROLE_USER
    else:
        role = ROLE_ADMIN if row.get("claim_admin") else ROLE_USER
    if role not in VALID_ROLES:   # the table's CHECK holds this; a stray value never widens access
        role = ROLE_USER
    return Principal(identity=identity, role=role, key_id=None)


# ── sessions ───────────────────────────────────────────────────────────────
async def open_session(claims: dict[str, Any]) -> tuple[str, str]:
    """Record the login and open a session: (session token for the HttpOnly cookie, CSRF token for the SPA)."""
    issuer, subject = claims["iss"], claims["sub"]
    claim_admin = admin_by_claim(claims)
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO sso_principals (issuer, subject, display_name, last_login_at) "
            "VALUES (:issuer, :subject, :display, now()) "
            "ON CONFLICT (issuer, subject) DO UPDATE SET display_name = EXCLUDED.display_name, last_login_at = now()"
        ), {"issuer": issuer, "subject": subject, "display": _display_name(claims)})
        await db.execute(text(
            "INSERT INTO sso_sessions (token_hash, csrf_hash, issuer, subject, claim_admin, expires_at) "
            "VALUES (:t, :c, :issuer, :subject, :claim_admin, now() + CAST(:hours AS integer) * interval '1 hour')"
        ), {"t": _h(token), "c": _h(csrf), "issuer": issuer, "subject": subject, "claim_admin": claim_admin,
            "hours": settings.oidc_session_max_hours})
        row = (await db.execute(_RESOLVE_BY_HASH, {"h": _h(token), "issuer": issuer,
                                                   "idle": settings.oidc_session_idle_minutes})).mappings().first()
        await db.commit()
    principal = principal_from_row(dict(row)) if row is not None else None
    logger.info('event="sso_login" identity=%s role=%s claim_admin=%s',
                principal.identity if principal else "?", principal.role if principal else "?", claim_admin)
    # §17.3031 — the login itself is a GET (the provider's redirect back): no mutating route records it
    if principal is not None:
        principal = dataclasses.replace(principal, session_ref=_h(token)[:16])
    await _audit.record("sso.login", principal=principal, actor=principal.identity if principal else None,
                        target_type="sso_subject", target_id=subject,
                        detail={"issuer": issuer, "claim_admin": claim_admin})
    return token, csrf


_RESOLVE_BY_HASH = text(
    "SELECT s.csrf_hash, s.claim_admin, s.issuer, s.subject, p.identity, p.role, p.mapped_at, "
    "s.last_seen_at < now() - CAST(:touch AS integer) * interval '1 second' AS stale "
    "FROM sso_sessions s LEFT JOIN sso_principals p ON p.issuer = s.issuer AND p.subject = s.subject "
    "WHERE s.token_hash = :h AND s.issuer = :issuer AND s.revoked_at IS NULL AND s.expires_at > now() "
    "AND s.last_seen_at > now() - CAST(:idle AS integer) * interval '1 minute'"
).bindparams(touch=TOUCH_EVERY_SECS)


async def principal_for_session(token: str | None, *, method: str, csrf: str | None) -> Principal | None:
    """The live session's Principal, or None (unknown, revoked, idle, expired, other issuer). An unsafe method
    without the session's CSRF token is a 403 — the cookie alone never authorizes a change."""
    if not token:
        return None
    h = _h(token)
    async with async_session() as db:
        row = (await db.execute(_RESOLVE_BY_HASH, {"h": h, "issuer": _issuer(),
                                                   "idle": settings.oidc_session_idle_minutes})).mappings().first()
        if row is None:
            return None
        if (method or "GET").upper() not in SAFE_METHODS and (
                not csrf or not hmac.compare_digest(_h(csrf), row["csrf_hash"])):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail=f"CSRF check failed: a signed-in browser must send {CSRF_HEADER}")
        if row["stale"]:
            await db.execute(text("UPDATE sso_sessions SET last_seen_at = now() WHERE token_hash = :h"), {"h": h})
            await db.commit()
    # §17.3030 — the audit log's session reference: a prefix of the token's hash, never the token
    return dataclasses.replace(principal_from_row(dict(row)), session_ref=h[:16])


async def principal_for_request(request: Any) -> Principal | None:
    """``principal_for_session`` for an HTTP request — None without a single read when SSO is off."""
    if not enabled():
        return None
    cookies = getattr(request, "cookies", None) or {}
    token = cookies.get(SESSION_COOKIE) if hasattr(cookies, "get") else None
    if not isinstance(token, str) or not token:
        return None
    headers = getattr(request, "headers", None)
    csrf = headers.get(CSRF_HEADER) if headers is not None else None
    return await principal_for_session(token, method=getattr(request, "method", "GET"),
                                       csrf=csrf if isinstance(csrf, str) else None)


async def revoke_session(token: str | None, csrf: str | None) -> bool:
    """Logout: revoke the session when the caller proves it is the SPA (its CSRF token). True when one was revoked."""
    if not token or not csrf:
        return False
    async with async_session() as db:
        row = (await db.execute(text(
            "UPDATE sso_sessions SET revoked_at = now() WHERE token_hash = :t AND csrf_hash = :c "
            "AND revoked_at IS NULL RETURNING issuer, subject"
        ), {"t": _h(token), "c": _h(csrf)})).first()
        await db.commit()
    if row is not None:
        await _audit.record("sso.logout", target_type="sso_subject", target_id=row[1],
                            detail={"session_ref": _h(token)[:16]})
    return row is not None


# ── cookies ────────────────────────────────────────────────────────────────
def set_session_cookies(response: Any, token: str, csrf: str) -> None:
    max_age = settings.oidc_session_max_hours * 3600
    secure = cookie_secure()
    response.set_cookie(SESSION_COOKIE, token, max_age=max_age, path="/", httponly=True, secure=secure,
                        samesite="lax")
    # the SPA reads this one (document.cookie) and echoes it as X-CSRF-Token; it authorizes nothing on its own
    response.set_cookie(CSRF_COOKIE, csrf, max_age=max_age, path="/", httponly=False, secure=secure,
                        samesite="lax")


def clear_session_cookies(response: Any) -> None:
    secure = cookie_secure()
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, secure=secure, samesite="lax")
    response.delete_cookie(CSRF_COOKIE, path="/", httponly=False, secure=secure, samesite="lax")


def set_state_cookie(response: Any, state: str) -> None:
    response.set_cookie(STATE_COOKIE, state, max_age=LOGIN_TTL_SECS, path=STATE_COOKIE_PATH, httponly=True,
                        secure=cookie_secure(), samesite="lax")


def clear_state_cookie(response: Any) -> None:
    response.delete_cookie(STATE_COOKIE, path=STATE_COOKIE_PATH, httponly=True, secure=cookie_secure(),
                           samesite="lax")


# ── operator tools (scripts/keyctl.py → make sso-users / sso-map / sso-revoke) ──
async def list_principals() -> list[dict[str, Any]]:
    async with async_session() as db:
        rows = (await db.execute(text(
            "SELECT p.issuer, p.subject, p.identity, p.role, p.display_name, p.created_at, p.last_login_at, "
            "p.mapped_at, (SELECT count(*) FROM sso_sessions s WHERE s.issuer = p.issuer AND s.subject = p.subject "
            "AND s.revoked_at IS NULL AND s.expires_at > now()) AS live_sessions "
            "FROM sso_principals p ORDER BY p.created_at"
        ))).mappings().all()
    # §17.3140 — what keyctl printed and the console shows, computed once: the identity a session carries and the
    # role the operator gave (an unmapped subject is a ``user`` unless the OIDC_ADMIN_* allow-list raises it at login)
    return [{**dict(r), "acts_as": r["identity"] or derived_identity(r["issuer"], r["subject"]),
             "mapped": r["mapped_at"] is not None} for r in rows]


async def map_principal(*, subject: str, role: str, identity: str | None = None, issuer: str | None = None) -> None:
    """The operator's explicit mapping: a subject's role (and optionally its identity). Applies to live sessions."""
    if role not in VALID_ROLES:
        raise ValueError(f"role must be 'admin' or 'user', got {role!r}")
    issuer = (issuer or _issuer()).strip()
    subject = (subject or "").strip()
    if not issuer:
        raise ValueError("issuer is required (set OIDC_ISSUER or pass --issuer)")
    if not 1 <= len(subject) <= 255:
        raise ValueError("subject is required (the 'sub' shown by make sso-users)")
    identity = (identity or "").strip() or None
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO sso_principals (issuer, subject, identity, role, mapped_at) "
            "VALUES (:issuer, :subject, :identity, :role, now()) "
            "ON CONFLICT (issuer, subject) DO UPDATE SET identity = EXCLUDED.identity, role = EXCLUDED.role, "
            "mapped_at = now()"
        ), {"issuer": issuer, "subject": subject, "identity": identity, "role": role})
        await db.commit()
    await _audit.record("sso.map", actor=(_audit.caller().identity if _audit.caller() else "operator:keyctl"),
                        target_type="sso_subject", target_id=subject,
                        detail={"issuer": issuer, "identity": identity, "role": role})


async def revoke_subject(*, subject: str, issuer: str | None = None) -> int:
    """Revoke every live session of one subject. Returns how many were revoked."""
    issuer = (issuer or _issuer()).strip()
    subject = (subject or "").strip()
    if not 1 <= len(subject) <= 255:   # §17.3140 — map_principal's rule, shared by keyctl and the API
        raise ValueError("subject is required (the 'sub' shown by make sso-users)")
    async with async_session() as db:
        rows = (await db.execute(text(
            "UPDATE sso_sessions SET revoked_at = now() WHERE issuer = :issuer AND subject = :subject "
            "AND revoked_at IS NULL RETURNING token_hash"
        ), {"issuer": issuer, "subject": subject})).all()
        await db.commit()
    await _audit.record("sso.revoke", actor=(_audit.caller().identity if _audit.caller() else "operator:keyctl"),
                        target_type="sso_subject", target_id=subject,
                        detail={"issuer": issuer, "sessions_revoked": len(rows)})
    return len(rows)
