"""§17.3020 — the OpenID Connect checks of app/modules/sso.py against a local fake provider (no DB, no network).

The provider (tests/_sso_fake_idp.py) serves a real discovery document and JWKS through httpx.MockTransport and signs
real RS256 tokens; each refusal below is a token a broken or hostile provider (or a replay) could really produce.
The DB-backed login → session → logout flow lives in tests/integration/test_sso_oidc_17_3020_db.py.
"""
from __future__ import annotations

import time

import pytest

from app import auth
from app.config import settings
from app.modules import sso
from tests import _sso_fake_idp as fake


@pytest.fixture
def idp(monkeypatch):
    p = fake.FakeIdP()
    fake.configure(monkeypatch, settings, sso, p)
    yield p
    sso.reset_caches()


async def _verify(idp, token, nonce="n-1"):
    meta = await sso.provider()
    return await sso.verify_id_token(token, nonce=nonce, meta=meta)


async def test_happy_path_returns_the_claims(idp):
    claims = await _verify(idp, idp.sign(idp.claims("n-1", sub="alice-01")))
    assert claims["sub"] == "alice-01" and claims["iss"] == fake.ISSUER


@pytest.mark.parametrize("make, code", [
    # signed by a key the provider never published, under the published kid
    (lambda p: p.sign(p.claims("n-1"), key=fake.new_rsa_key()), "bad_signature"),
    (lambda p: p.sign(p.claims("n-1", aud="another-client")), "wrong_audience"),
    (lambda p: p.sign(p.claims("n-1", iss="https://idp.t3-sso-fake.test/realms/other")), "wrong_issuer"),
    (lambda p: p.sign(p.claims("n-1", exp=int(time.time()) - 3600, iat=int(time.time()) - 7200)), "expired"),
    (lambda p: p.sign(p.claims("n-other")), "bad_nonce"),
    (lambda p: p.sign({k: v for k, v in p.claims("n-1").items() if k != "nonce"}), "bad_nonce"),
    # a second audience without azp naming this client
    (lambda p: p.sign(p.claims("n-1", aud=[fake.CLIENT_ID, "other-app"])), "wrong_audience"),
    # an HMAC token keyed with the client secret proves nothing about the provider
    (lambda p: p.sign(p.claims("n-1"), key=fake.CLIENT_SECRET, alg="HS256"), "invalid_token"),
    # an unsigned token
    (lambda p: _unsigned(p), "invalid_token"),
    # an unknown kid (not published even after the one refetch)
    (lambda p: p.sign(p.claims("n-1"), kid="never-published"), "invalid_token"),
    (lambda p: "not-a-jwt", "invalid_token"),
])
async def test_each_bad_token_is_refused_with_its_reason(idp, make, code):
    with pytest.raises(sso.SsoError) as err:
        await _verify(idp, make(idp))
    assert err.value.code == code


def _unsigned(p):
    import jwt
    return jwt.encode(p.claims("n-1"), None, algorithm="none")


async def test_multi_audience_with_azp_is_accepted(idp):
    claims = await _verify(idp, idp.sign(idp.claims("n-1", aud=[fake.CLIENT_ID, "other-app"], azp=fake.CLIENT_ID)))
    assert claims["azp"] == fake.CLIENT_ID


async def test_key_rotation_refetches_the_jwks_once(idp, monkeypatch):
    await _verify(idp, idp.sign(idp.claims("n-1")))
    assert idp.jwks_fetches == 1
    idp.rotate()
    monkeypatch.setattr(sso, "JWKS_REFRESH_MIN_SECS", 0.0)
    await _verify(idp, idp.sign(idp.claims("n-1")))          # new kid → one refetch → verifies
    assert idp.jwks_fetches == 2
    await _verify(idp, idp.sign(idp.claims("n-1")))          # cached now
    assert idp.jwks_fetches == 2


async def test_unknown_kid_refetch_is_rate_limited(idp):
    await _verify(idp, idp.sign(idp.claims("n-1")))
    for _ in range(3):
        with pytest.raises(sso.SsoError):
            await _verify(idp, idp.sign(idp.claims("n-1"), kid="junk"))
    assert idp.jwks_fetches == 1    # junk kids inside the refresh window never reach the provider


async def test_discovery_must_name_the_configured_issuer(idp):
    idp.discovery_issuer = "https://idp.t3-sso-fake.test/realms/impostor"
    with pytest.raises(sso.SsoError) as err:
        await sso.provider()
    assert err.value.code == "discovery"


async def test_half_configured_sso_is_off(monkeypatch, idp):
    assert sso.enabled() is True
    monkeypatch.setattr(settings, "oidc_redirect_uri", "")
    assert sso.enabled() is False


def test_admin_allow_list_reads_only_the_configured_claim(monkeypatch):
    monkeypatch.setattr(settings, "oidc_admin_claim", "groups")
    monkeypatch.setattr(settings, "oidc_admin_values", "engine-admins, ops")
    assert sso.admin_by_claim({"groups": ["staff", "engine-admins"]}) is True
    assert sso.admin_by_claim({"groups": "ops"}) is True
    assert sso.admin_by_claim({"groups": ["staff", "users"]}) is False
    assert sso.admin_by_claim({"roles": ["engine-admins"]}) is False         # another claim never counts
    assert sso.admin_by_claim({"groups": [{"name": "engine-admins"}]}) is False
    monkeypatch.setattr(settings, "oidc_admin_values", "")
    assert sso.admin_by_claim({"groups": ["engine-admins"]}) is False       # allow-list unset → never admin


def test_principal_role_mapping_wins_then_allow_list_then_user():
    row = {"issuer": fake.ISSUER, "subject": "s-1", "identity": None, "role": "user", "mapped_at": None,
           "claim_admin": False}
    assert sso.principal_from_row(row).role == "user"
    assert sso.principal_from_row({**row, "claim_admin": True}).role == "admin"
    mapped = {**row, "mapped_at": "2026-12-15", "claim_admin": True}
    assert sso.principal_from_row({**mapped, "role": "user"}).role == "user"     # the operator demoted it
    assert sso.principal_from_row({**mapped, "role": "admin", "identity": "adam"}).identity == "adam"
    assert sso.principal_from_row({**row, "role": "root", "mapped_at": "x"}).role == "user"


def test_derived_identity_separates_issuers_and_hashes_odd_subjects():
    a = sso.derived_identity(fake.ISSUER, "u1")
    b = sso.derived_identity(fake.ISSUER + "x", "u1")
    assert a != b and a.startswith("sso:") and a.endswith("/u1")
    odd = sso.derived_identity(fake.ISSUER, "a b/../c")
    assert "/h-" in odd and " " not in odd


@pytest.mark.parametrize("raw, want", [
    ("/ui/#/jobs", "/ui/#/jobs"), ("/ui/", "/ui/"), (None, "/ui/"), ("https://evil.t3-sso-fake.test/ui/", "/ui/"),
    ("//evil.t3-sso-fake.test/ui/", "/ui/"), ("/ui\\..\\x", "/ui/"), ("/health", "/ui/"), ("/ui/\r\nX: y", "/ui/"),
])
def test_return_to_stays_inside_the_spa(raw, want):
    assert sso.safe_return_to(raw) == want


def test_pkce_challenge_is_s256_of_the_verifier():
    import base64
    import hashlib
    v, c = sso.pkce_pair()
    assert 43 <= len(v) <= 128
    assert c == base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


class _NoCookies:
    """A request whose cookies must not be read: SSO off means the cookie jar is never touched."""
    method = "POST"
    headers: dict = {}

    @property
    def cookies(self):
        raise AssertionError("SSO is off: the session cookie must not be read")


async def test_sso_off_reads_no_cookie(monkeypatch):
    monkeypatch.setattr(settings, "oidc_enabled", False)
    assert await sso.principal_for_request(_NoCookies()) is None


async def test_sso_off_keyless_request_is_unauthenticated_as_before(monkeypatch):
    monkeypatch.setattr(settings, "oidc_enabled", False)
    monkeypatch.setattr(settings, "scaffold_auth_disabled", False)

    class _Req(_NoCookies):
        class url:  # noqa: N801 — the shape Request.url has
            path = "/jobs"
        state = type("S", (), {})()

    assert await auth.authenticate_request(_Req(), None) is False
