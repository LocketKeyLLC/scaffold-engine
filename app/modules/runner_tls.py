"""§17.2900 — TLS to the host runner, pinned by the certificate's SHA-256 fingerprint.

The runner helper (v27, §17.2326) can serve HTTPS with a self-signed P-256 certificate (`--install --tls`) and
prints that certificate's SHA-256 fingerprint. A self-signed certificate has no CA chain, so the engine cannot
verify it the usual way, and turning verification off would hand the runner token (`X-Runner-Token`, the key to
command execution on the operator's host) to whoever answers on the address. So the engine pins the fingerprint:

1. **Look before speaking.** ``pinned_ssl_context`` opens a bare TLS handshake to the runner (no HTTP bytes, no
   header, no token), hashes the certificate the server presented and compares it with the pin in constant time.
   A mismatch raises ``PinMismatch`` naming the expected and the presented fingerprint (both truncated).
2. **Speak only to that certificate.** The SSL context it returns trusts exactly the certificate that matched (as
   the sole trust anchor, ``VERIFY_X509_PARTIAL_CHAIN``) and nothing else, so the real connection fails its
   handshake -- again before any request byte -- if a different certificate shows up between the two.

The one chokepoint is ``client_verify(spec)``: every engine client that sends a registered runner's headers
(``mcp_client._open_session`` and ``engine_setup._http_status``) asks it for the ``verify=`` argument.

Rules (``check_endpoint``, enforced by ``McpServerSpec.validate`` at registration AND before every connection):

* ``https://`` + pin → pinned TLS;
* ``http://`` → plain HTTP, allowed (TLS stays opt-in), and ``is_unencrypted`` lets a surface say so;
* a RUNNER row (it carries ``X-Runner-Token``) on ``https://`` with no pin → refused: its self-signed certificate
  can never pass CA verification and must never be accepted unverified;
* a pin on an ``http://`` endpoint → refused (it would protect nothing and read as if it did).

An ``https://`` MCP server that is not a runner and has no pin keeps ordinary CA verification.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import ssl
from typing import Any
from urllib.parse import urlparse

#: The header that marks a registry row as the host runner (the helper's token guard).
RUNNER_TOKEN_HEADER = "X-Runner-Token"  # noqa: S105 — an HTTP header name, not a credential

_HANDSHAKE_TIMEOUT_S = 10.0
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class PinMismatch(ConnectionError):
    """The server presented a certificate whose SHA-256 is not the pinned one. Nothing was sent."""


class PinRequired(ValueError):
    """A runner on https:// with no pinned fingerprint."""


def normalize_fingerprint(raw: Any) -> str:
    """Any of the forms an operator will paste -> 64 lower-case hex digits.

    Accepts what the helper prints (openssl's colon form ``AB:CD:…``), the whole openssl line
    (``sha256 Fingerprint=AB:CD:…``), ``sha256:abcd…`` / ``SHA256:…``, plain hex, and spaces or dashes between
    pairs. Raises ``ValueError`` for anything that is not exactly 32 bytes of hex."""
    s = str(raw or "").strip()
    if "=" in s:                                  # `sha256 Fingerprint=AB:CD:…`
        s = s.split("=", 1)[1]
    s = re.sub(r"^\s*sha-?256\s*[:\s]\s*", "", s, flags=re.I)
    s = re.sub(r"[\s:\-]", "", s).lower()
    if not _HEX64.match(s):
        raise ValueError("a TLS fingerprint must be the certificate's SHA-256: 64 hex digits, as `sha256:<hex>` or "
                         "the colon form the runner's install prints (AB:CD:…)")
    return s


def display(fp: str) -> str:
    """The stored form, as the API shows it: ``sha256:<hex>``."""
    return f"sha256:{fp}"


def short(fp: str) -> str:
    return f"{fp[:16]}…" if len(fp) > 16 else fp


def is_runner(spec: Any) -> bool:
    headers = getattr(spec, "headers", None)
    return isinstance(headers, dict) and any(str(k).lower() == RUNNER_TOKEN_HEADER.lower() for k in headers)


def scheme_of(endpoint: Any) -> str:
    return (urlparse(str(endpoint or "")).scheme or "").lower()


def is_unencrypted(spec: Any) -> bool:
    """True for a streamable_http server reached over plain http:// (its headers travel in the clear)."""
    return getattr(spec, "transport", None) == "streamable_http" and scheme_of(getattr(spec, "endpoint", "")) == "http"


def check_endpoint(spec: Any) -> None:
    """The scheme/pin rules above. Raises ``ValueError`` (``PinRequired`` for a runner on https without a pin)."""
    if getattr(spec, "transport", None) != "streamable_http":
        if getattr(spec, "tls_fingerprint", None):
            raise ValueError(f"mcp server {getattr(spec, 'name', None)!r}: a TLS fingerprint only applies to "
                             "streamable_http")
        return
    scheme = scheme_of(getattr(spec, "endpoint", ""))
    fp = getattr(spec, "tls_fingerprint", None)
    name = getattr(spec, "name", None)
    if fp and scheme != "https":
        raise ValueError(f"mcp server {name!r}: a TLS fingerprint is set but the endpoint is {scheme or 'not a URL'}:"
                         "// -- pin the certificate on an https:// endpoint, or clear the fingerprint")
    if scheme == "https" and not fp and is_runner(spec):
        raise PinRequired(
            f"mcp server {name!r}: an https:// runner needs its certificate's SHA-256 fingerprint pinned "
            "(the helper prints it at `--install --tls`); the engine will not send the runner token over "
            "unverified TLS")


def _host_port(endpoint: str) -> tuple[str, int]:
    u = urlparse(endpoint)
    if not u.hostname:
        raise ValueError(f"endpoint {endpoint!r} has no host")
    return u.hostname, (u.port or 443)


async def presented_fingerprint(host: str, port: int, *, timeout: float = _HANDSHAKE_TIMEOUT_S) -> tuple[str, bytes]:
    """A bare TLS handshake (no application bytes are written) -> (sha256 hex, DER) of the server's certificate."""
    probe = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    probe.minimum_version = ssl.TLSVersion.TLSv1_2
    probe.check_hostname = False
    probe.verify_mode = ssl.CERT_NONE             # this connection only LOOKS; the hash below is the check
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port, ssl=probe, server_hostname=host), timeout=timeout)
    try:
        sslobj = writer.get_extra_info("ssl_object")
        der = sslobj.getpeercert(binary_form=True) if sslobj is not None else None
        if not der:
            raise PinMismatch(f"{host}:{port} presented no certificate")
        return hashlib.sha256(der).hexdigest(), der
    finally:
        writer.close()
        from app.utils.best_effort import best_effort
        with best_effort("runner_tls_close_failed"):   # a reset on close is not our concern (§17.3290: said at DEBUG)
            await writer.wait_closed()


async def pinned_ssl_context(endpoint: str, fingerprint: str) -> ssl.SSLContext:
    """An SSL context that trusts only the certificate ``endpoint`` presents, after checking it against the pin."""
    want = normalize_fingerprint(fingerprint)
    host, port = _host_port(endpoint)
    got, der = await presented_fingerprint(host, port)
    if not hmac.compare_digest(got.encode(), want.encode()):
        raise PinMismatch(
            f"the runner at {host}:{port} presented a certificate with SHA-256 {short(got)}, but the engine pins "
            f"{short(want)} -- refused before sending anything. If the runner's certificate was re-made, register "
            f"its new fingerprint; otherwise something else is answering on that address")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False                     # the pin, not the name, identifies the runner (CN=scaffold-runner)
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.verify_flags = (ctx.verify_flags | ssl.VERIFY_X509_PARTIAL_CHAIN) & ~ssl.VERIFY_X509_STRICT
    ctx.load_verify_locations(cadata=der)         # the sole trust anchor
    return ctx


def runner_endpoint(host: str, port: int, fingerprint: str | None) -> str:
    """The registry URL for a runner: https:// when its certificate is pinned, else http://."""
    return f"{'https' if fingerprint else 'http'}://{host}:{port}/mcp/"


def kept_pin(existing: Any, host: str, port: int) -> str | None:
    """The pin an existing registry row holds for the SAME host and port, so re-registering a runner (the assist's
    recipe, a re-point without a fingerprint) never silently drops it back to plain http."""
    fp = getattr(existing, "tls_fingerprint", None)
    if not fp:
        return None
    u = urlparse(str(getattr(existing, "endpoint", "") or ""))
    return fp if (u.hostname == host and (u.port or 443) == int(port)) else None


async def client_verify(spec: Any) -> ssl.SSLContext | bool:
    """The ``verify=`` argument for an httpx/httpx2 client talking to ``spec``. Raises (fails closed) on a
    refused configuration or a pin mismatch."""
    check_endpoint(spec)
    fp = getattr(spec, "tls_fingerprint", None)
    if fp:
        return await pinned_ssl_context(str(spec.endpoint), fp)
    return True                                    # http://, or a non-runner https server on CA verification
