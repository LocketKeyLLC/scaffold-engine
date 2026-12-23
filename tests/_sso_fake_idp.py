"""§17.3020 — a local fake OpenID Connect provider for the SSO tests (no network, made-up hosts).

It is a real provider as far as ``app/modules/sso.py`` can tell: an RSA signing key, a discovery document, a JWKS,
an authorize step (``authorize``: what the browser would do at the provider's login page) and a token endpoint that
checks the client's credentials, the redirect URI and the PKCE verifier against the challenge the authorize request
carried, then hands back an id_token signed with the current key. Served through ``httpx.MockTransport`` (assigned to
``sso._transport``). Every value here is made up.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

ISSUER = "https://idp.t3-sso-fake.test/realms/engine"
CLIENT_ID = "scaffold-engine-t3"
# §17.3450 — ≥32 bytes: PyJWT warns on a shorter HS256 key (one bad-token case signs with it)
CLIENT_SECRET = "made-up-client-secret-3020-for-the-fake-idp"  # noqa: S105 — fixture value
REDIRECT_URI = "http://engine.t3-sso-fake.test/auth/oidc/callback"
AUTHORIZE = ISSUER + "/protocol/openid-connect/auth"
TOKEN = ISSUER + "/protocol/openid-connect/token"
JWKS = ISSUER + "/protocol/openid-connect/certs"


def new_rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def public_jwk(key, kid: str) -> dict[str, Any]:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid=kid, use="sig", alg="RS256")
    return jwk


class FakeIdP:
    def __init__(self) -> None:
        self.key = new_rsa_key()
        self.kid = "k1"
        self.published: list[tuple[Any, str]] = [(self.key, self.kid)]
        self.codes: dict[str, dict[str, Any]] = {}
        self.jwks_fetches = 0
        self.token_requests: list[dict[str, Any]] = []
        self.discovery_issuer = ISSUER

    # ── keys ──
    def rotate(self) -> None:
        """Publish a new key and sign with it from now on (the old one stays published, as providers do)."""
        self.key = new_rsa_key()
        self.kid = f"k{len(self.published) + 1}"
        self.published.append((self.key, self.kid))

    def sign(self, claims: dict[str, Any], *, key=None, kid: str | None = None, alg: str = "RS256",
             headers: dict[str, Any] | None = None) -> str:
        hdr = {"kid": kid or self.kid, **(headers or {})}
        return jwt.encode(claims, key if key is not None else self.key, algorithm=alg, headers=hdr)

    def claims(self, nonce: str, **over: Any) -> dict[str, Any]:
        now = int(time.time())
        base = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "user-0001", "iat": now, "exp": now + 300, "nonce": nonce,
                "name": "Test Person", "email": "person@t3-sso-fake.test"}
        base.update(over)
        return {k: v for k, v in base.items() if v is not None}

    # ── the browser at the provider ──
    def authorize(self, location: str, *, sub: str = "user-0001", token: str | None = None,
                  **claim_over: Any) -> tuple[str, str]:
        """Follow the engine's redirect: check it, 'log the user in', return (code, state) for the callback. When
        ``token`` is given, the token endpoint returns it verbatim (a forged/bad id_token)."""
        url = urlsplit(location)
        assert f"{url.scheme}://{url.netloc}{url.path}" == AUTHORIZE, location
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        assert q["response_type"] == "code" and q["client_id"] == CLIENT_ID
        assert q["redirect_uri"] == REDIRECT_URI and q["code_challenge_method"] == "S256"
        assert "openid" in q["scope"].split()
        code = secrets.token_urlsafe(16)
        self.codes[code] = {"challenge": q["code_challenge"], "nonce": q["nonce"], "sub": sub, "token": token,
                            "over": claim_over}
        return code, q["state"]

    # ── the provider's HTTP endpoints ──
    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url).split("?")[0]
        if url == ISSUER + "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": self.discovery_issuer, "authorization_endpoint": AUTHORIZE, "token_endpoint": TOKEN,
                "jwks_uri": JWKS, "response_types_supported": ["code"],
                "id_token_signing_alg_values_supported": ["RS256"]})
        if url == JWKS:
            self.jwks_fetches += 1
            return httpx.Response(200, json={"keys": [public_jwk(k, kid) for k, kid in self.published]})
        if url == TOKEN and request.method == "POST":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_requests.append(form)
            auth = request.headers.get("authorization", "")
            want = "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
            if auth != want:
                return httpx.Response(401, json={"error": "invalid_client"})
            issued = self.codes.pop(form.get("code", ""), None)
            if issued is None or form.get("redirect_uri") != REDIRECT_URI:
                return httpx.Response(400, json={"error": "invalid_grant"})
            verifier = form.get("code_verifier", "")
            got = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if got != issued["challenge"]:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "PKCE"})
            token = issued["token"] or self.sign(self.claims(issued["nonce"], sub=issued["sub"], **issued["over"]))
            return httpx.Response(200, json={"access_token": "at", "token_type": "Bearer", "id_token": token})
        return httpx.Response(404)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def configure(monkeypatch, settings, sso, idp: FakeIdP, **over: Any) -> None:
    """Point the engine's SSO settings at the fake provider (and its transport)."""
    values = {"oidc_enabled": True, "oidc_issuer": ISSUER, "oidc_client_id": CLIENT_ID,
              "oidc_redirect_uri": REDIRECT_URI, "oidc_provider_name": "FakeIdP", "oidc_admin_claim": "",
              "oidc_admin_values": "", "oidc_client_auth_method": "client_secret_basic",
              "oidc_scopes": "openid profile email", "oidc_session_idle_minutes": 30, "oidc_session_max_hours": 12}
    values.update(over)
    from pydantic import SecretStr
    monkeypatch.setattr(settings, "oidc_client_secret", SecretStr(CLIENT_SECRET))
    for k, v in values.items():
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(sso, "_transport", idp.transport())
    sso.reset_caches()
