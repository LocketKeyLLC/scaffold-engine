"""§17.812 (audit C1) — SSRF guard on the /research openapi: ingest path.

Before §17.812 the OpenAPI spec fetch (`app/utils/openapi_ingest._fetch_spec`)
called the shared HTTP client directly, bypassing the `_is_public_host` choke
point that guards every /research url: fetch. A token-holder (incl. a non-admin
scoped key under MULTI_USER_ENABLED — research isn't admin-gated) could issue
`/research openapi:http://169.254.169.254/…` or hit an internal Docker-network
service. Companion: prance resolves absolute-URL `$ref`s via its own fetcher,
outside the guard.

Coverage:
  - _fetch_spec rejects a loopback target before any network call
  - _fetch_spec re-validates and rejects a public→private redirect
  - _collect_absolute_ref_urls finds absolute http(s) refs, ignores internal
  - _resolve_refs skips resolution (returns unresolved) on a private-host $ref
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.utils.openapi_ingest import (
    OpenAPIFetchError,
    _collect_absolute_ref_urls,
    _fetch_spec,
    _resolve_refs,
)

# §17.829 (plan 7.4) — smoke-marked so the cloud ci-smoke PR gate runs these
# (all mock-based, no network). openapi-spec-validator + prance were added to
# requirements-ci.txt for the module import; the old collect_ignore is gone.
pytestmark = pytest.mark.smoke


# ---------------------------------------------------------------------------
# _fetch_spec — pre-fetch SSRF rejection (guard fires before the client call)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1:5432/openapi.json",     # loopback (Postgres)
    "http://169.254.169.254/latest/meta-data/",  # link-local cloud metadata
    "http://10.0.0.5/spec.yaml",              # RFC1918
])
async def test_fetch_spec_rejects_private_target(url):
    """A private/loopback/link-local target is refused before any fetch."""
    # getaddrinfo on an IP literal is offline + deterministic — no network.
    with pytest.raises(OpenAPIFetchError) as exc:
        await _fetch_spec(url)
    assert "SSRF guard" in str(exc.value)


async def test_fetch_spec_rejects_non_http_scheme():
    with pytest.raises(OpenAPIFetchError) as exc:
        await _fetch_spec("file:///etc/passwd")
    assert "SSRF guard" in str(exc.value)


async def test_fetch_spec_rejects_public_to_private_redirect():
    """§17.2152 — a public URL that 3xx-redirects to a private IP is refused
    BEFORE the private hop is requested (pre-§17.2152 the client followed the
    redirect and the final URL was checked after the GET had been sent)."""
    import httpx
    seen: list[str] = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1/evil.json"})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)

    with patch("app.utils.http_clients.get_generic_http_client", return_value=client):
        with pytest.raises(OpenAPIFetchError) as exc:
            # initial host is a public IP literal → passes the pre-check
            await _fetch_spec("http://1.1.1.1/spec.json")
    assert "after redirect" in str(exc.value)
    assert "SSRF guard" in str(exc.value)
    assert seen == ["http://1.1.1.1/spec.json"]


# ---------------------------------------------------------------------------
# _collect_absolute_ref_urls — the $ref scanner (pure, no deps)
# ---------------------------------------------------------------------------

def test_collect_finds_absolute_ignores_internal():
    spec = {
        "openapi": "3.0.0",
        "paths": {
            "/x": {"get": {"responses": {
                "200": {"$ref": "http://169.254.169.254/meta"},
            }}},
        },
        "components": {"schemas": {
            "Internal": {"$ref": "#/components/schemas/B"},         # internal
            "Rel": {"$ref": "defs.yaml#/X"},                        # relative
            "Remote": {"$ref": "https://public.example.com/d.json#/X"},
        }},
    }
    urls = _collect_absolute_ref_urls(spec)
    assert urls == {
        "http://169.254.169.254/meta",
        "https://public.example.com/d.json#/X",
    }


def test_collect_walks_lists_and_is_empty_when_none():
    assert _collect_absolute_ref_urls({"a": [{"b": {"$ref": "#/c"}}]}) == set()
    nested = {"allOf": [{"$ref": "http://evil.internal/x"}, {"type": "object"}]}
    assert _collect_absolute_ref_urls(nested) == {"http://evil.internal/x"}


# ---------------------------------------------------------------------------
# _resolve_refs — skip resolution on a private-host absolute $ref
# ---------------------------------------------------------------------------

async def test_resolve_refs_skips_on_private_ref():
    """A private-host absolute $ref makes _resolve_refs return the spec
    UNRESOLVED rather than let prance fetch the internal target."""
    spec = {
        "openapi": "3.0.0",
        "paths": {"/x": {"get": {"responses": {
            "200": {"$ref": "http://127.0.0.1/evil.json#/Thing"},
        }}}},
    }
    # Force the prance-available branch so we exercise the SSRF pre-check, not
    # the "prance missing" early return. ResolvingParser is never reached.
    with patch("app.utils.openapi_ingest._PRANCE_AVAILABLE", True):
        resolved, ok = await _resolve_refs(spec, "http://public.example.com/spec")
    assert ok is False
    assert resolved is spec


# ---------------------------------------------------------------------------
# §17.2150 — billion laughs: aliases / internal $refs expanded size is bounded
# ---------------------------------------------------------------------------

def _alias_bomb(levels: int) -> str:
    lines = ['openapi: "3.0.0"', 'a0: &a0 ["lol","lol","lol","lol","lol","lol","lol","lol","lol","lol"]']
    for i in range(1, levels + 1):
        refs = ",".join([f"*a{i - 1}"] * 10)
        lines.append(f"a{i}: &a{i} [{refs}]")
    lines.append(f"paths: {{}}\nx: *a{levels}")
    return "\n".join(lines) + "\n"


def test_yaml_alias_bomb_is_refused_fast():
    """The audit's 318-byte 7-level alias YAML expanded to 58 MB (9 levels ≈ 58 GB)."""
    import time
    from app.utils.openapi_ingest import OpenAPIParseError, _parse_spec_text
    for levels in (7, 9, 30):
        doc = _alias_bomb(levels)
        assert len(doc) < 2000
        t0 = time.monotonic()
        with pytest.raises(OpenAPIParseError, match="expands to more than"):
            _parse_spec_text(doc)
        assert time.monotonic() - t0 < 1.0


def test_internal_ref_bomb_is_refused():
    """Same blow-up through $ref — prance inlines a copy per use."""
    from app.utils.openapi_ingest import OpenAPIParseError, _check_expanded_size
    schemas = {"S0": {"type": "string"}}
    for i in range(1, 30):
        schemas[f"S{i}"] = {"type": "object", "properties": {
            f"p{j}": {"$ref": f"#/components/schemas/S{i - 1}"} for j in range(10)}}
    spec = {"openapi": "3.0.0", "paths": {}, "components": {"schemas": schemas}}
    with pytest.raises(OpenAPIParseError):
        _check_expanded_size(spec, 2_000_000)


def test_ordinary_specs_with_aliases_and_cyclic_refs_pass():
    from app.utils.openapi_ingest import _check_expanded_size, _parse_spec_text
    doc = (
        'openapi: "3.0.0"\ninfo: {title: t, version: "1"}\n'
        'x-common: &common {description: shared, type: string}\n'
        'paths:\n  /a: {get: {parameters: [{name: q, in: query, schema: *common}], responses: {"200": {description: ok}}}}\n'
        '  /b: {get: {parameters: [{name: r, in: query, schema: *common}], responses: {"200": {description: ok}}}}\n'
    )
    spec = _parse_spec_text(doc)
    assert set(spec["paths"]) == {"/a", "/b"}
    cyclic = {"components": {"schemas": {"Node": {"type": "object", "properties": {
        "child": {"$ref": "#/components/schemas/Node"}}}}}}
    assert _check_expanded_size(cyclic, 1000) < 20


async def test_fetch_and_parse_refuses_the_bomb_without_blocking_the_loop():
    import asyncio
    import time
    import httpx
    from app.utils import openapi_ingest

    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, content=_alias_bomb(9).encode())))
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.005)

    t = asyncio.create_task(ticker())
    t0 = time.monotonic()
    try:
        with patch("app.utils.http_clients.get_generic_http_client", return_value=client):
            with pytest.raises(openapi_ingest.OpenAPIParseError):
                await openapi_ingest.fetch_and_parse_spec("http://1.1.1.1/spec.yaml")
    finally:
        t.cancel()
    assert time.monotonic() - t0 < 2.0


async def test_spec_over_the_byte_cap_is_refused():
    import httpx
    from app.config import settings
    from app.utils import openapi_ingest
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, content=b" " * 5000)))
    with patch.object(settings, "openapi_max_spec_bytes", 2048), \
         patch("app.utils.http_clients.get_generic_http_client", return_value=client):
        with pytest.raises(openapi_ingest.OpenAPIFetchError, match="size_cap_exceeded"):
            await openapi_ingest.fetch_and_parse_spec("http://1.1.1.1/spec.json")


async def test_resolve_refs_does_not_fetch_absolute_refs():
    """§17.2150 — prance resolves INTERNAL refs only: its own fetcher had no
    cap, deadline or pin. An absolute public ref stays unresolved."""
    spec = {
        "openapi": "3.0.0", "info": {"title": "t", "version": "1"},
        "paths": {"/x": {"get": {"responses": {
            "200": {"$ref": "#/components/responses/Ok"},
            "404": {"$ref": "https://8.8.8.8/remote.json#/R"},
        }}}},
        "components": {"responses": {"Ok": {"description": "fine"}}},
    }
    with patch("prance.util.url.fetch_url_text", side_effect=AssertionError("prance read a document")):
        resolved, ok = await _resolve_refs(spec, "https://8.8.8.8/spec.json")
    assert ok is False
    assert resolved["paths"]["/x"]["get"]["responses"]["200"] == {"description": "fine"}


def test_validation_never_fetches_an_external_ref():
    """§17.2150 — openapi-spec-validator fetched a non-internal $ref itself
    (urllib, no guard) — on the very spec _resolve_refs refused over a
    private-host ref. Validation now sees inert placeholders: no connection."""
    import socket
    from app.utils.openapi_ingest import _validate_spec
    spec = {
        "openapi": "3.0.0", "info": {"title": "t", "version": "1"},
        "paths": {"/x": {"get": {"responses": {
            "200": {"$ref": "http://169.254.169.254/latest/meta-data#/R"},
            "404": {"$ref": "https://10.0.0.5/r.json#/R"},
            "500": {"description": "ok"},
        }}}},
    }
    connects: list = []

    def _no_connect(self, addr):
        connects.append(addr)
        raise OSError("blocked by test")
    with patch.object(socket.socket, "connect", _no_connect):
        assert _validate_spec(spec) == "openapi-3.0"
    assert connects == []
