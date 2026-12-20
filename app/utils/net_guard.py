"""§17.93 SSRF guard, extracted to a dependency-light module (§17.829).

``_is_public_host`` began life in ``app/modules/research_extractors.py``
(§17.93) and is the choke point for every outbound-URL fetch the engine makes
on a token-holder's behalf: ``/research url:`` (``_fetch_url_bounded``),
``/research openapi:`` (``app/utils/openapi_ingest``), and any future caller.

It lives here (plan 7.4, audit M11 "fast PR gate has no SSRF test") because
``research_extractors`` imports pdfplumber/trafilatura/pypdf — none of which
exist in the lightweight cloud ci-smoke env — which kept every SSRF guard
test out of the fast PR gate. This module needs only stdlib + ``app.config``,
so ``tests/test_net_guard.py`` runs on every PR.

``research_extractors`` re-exports ``_is_public_host`` / ``_PRIVATE_HOSTNAMES``
for backward compatibility (existing imports and patch targets keep working).
"""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

from app.config import settings

_PRIVATE_HOSTNAMES = frozenset({
    "localhost", "localhost.localdomain",
    "0.0.0.0", "::", "ip6-localhost", "ip6-loopback",  # noqa: S104 — an address refused as private, not a bind
})


_NAT64_WKP = ipaddress.ip_network("64:ff9b::/96")


def _ip_reject_reason(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    """None when ``ip`` is a public unicast address; else the flags that refuse it.

    §17.2152 — the test is ``ip.is_global`` (IANA special-purpose registry), not a
    list of private-ish flags: the flag list missed 100.64.0.0/10 (CGNAT, and the
    Tailscale tailnet addresses — is_private is False there) and 198.18.0.0/15.
    Multicast is refused separately (the 224/4 block counts as global).
    An IPv6 address that embeds an IPv4 one (NAT64 64:ff9b::/96, IPv4-mapped,
    6to4) is refused when the embedded address is — 64:ff9b::a00:1 reaches
    10.0.0.1 through a NAT64 gateway, yet is_global is True for it.
    """
    embedded: ipaddress.IPv4Address | None = None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            embedded = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            embedded = ip.sixtofour
        elif ip in _NAT64_WKP:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if embedded is not None:
        inner = _ip_reject_reason(embedded)
        if inner is not None:
            return f"embedded_ipv4={embedded} {inner}"
    if ip.is_global and not ip.is_multicast:
        return None
    return (
        f"flags=private:{ip.is_private},loopback:{ip.is_loopback},"
        f"link_local:{ip.is_link_local},global:{ip.is_global},"
        f"multicast:{ip.is_multicast}"
    )


def resolve_public_ips(host: str) -> tuple[list[str], str]:
    """Resolve ``host`` and return (ips, reason): every address it resolves to,
    or ``[]`` and the refusal reason when ANY of them is not public. Blocking
    (getaddrinfo) — call it off the event loop.

    §17.2152 — the one resolution both the URL check (``_is_public_host``) and
    the connection pin (``app.utils.safe_fetch``) use, so what is checked is
    what is connected to.
    """
    host = (host or "").lower().strip().strip("[]")
    if not host:
        return [], "empty_hostname"
    if host in _PRIVATE_HOSTNAMES:
        return [], f"literal_private_hostname: {host!r}"
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        return [], f"dns_resolve_failed: {e}"
    ips: list[str] = []
    for _fam, _stype, _proto, _canon, sockaddr in infos:
        ip_str = sockaddr[0]
        try:
            ip = ipaddress.ip_address(ip_str.split("%", 1)[0])
        except ValueError:
            return [], f"unparseable_resolved_ip: {ip_str!r}"
        why = _ip_reject_reason(ip)
        if why is not None:
            return [], f"resolved_to_private_ip: host={host!r} ip={ip_str!r} {why}"
        if ip_str not in ips:
            ips.append(ip_str)
    if not ips:
        return [], f"dns_resolve_failed: no addresses for {host!r}"
    return ips, "public_host"


def _is_public_host(url: str) -> tuple[bool, str]:
    """§17.93 SSRF guard — return (ok, reason) for a target URL.

    Rejects:
      - non-http(s) schemes (file://, gopher://, etc.)
      - literal private hostnames (localhost, 0.0.0.0, ip6-loopback)
      - hostnames that resolve to ANY address that is not public unicast
        (§17.2152: ``not ip.is_global`` or multicast, plus IPv6 forms that
        embed a non-public IPv4 — see ``_ip_reject_reason``).

    ``settings.research_allow_private_hosts`` (default False) opts
    out for local-development scenarios. The opt-out applies to the
    full resolution check, not the scheme check — non-HTTP schemes
    are always rejected.
    """
    try:
        p = urlparse(url.strip())
    except Exception as e:
        return False, f"url_parse_failed: {e}"
    if p.scheme not in ("http", "https"):
        return False, f"non_http_scheme: {p.scheme!r}"
    host = (p.hostname or "").lower().strip()
    if not host:
        return False, "empty_hostname"
    if settings.research_allow_private_hosts:
        return True, "private_hosts_allowed_by_setting"
    ips, reason = resolve_public_ips(host)
    return bool(ips), reason
