"""§17.2129 — no real public IPv4 address rides into the public repo.

A test fixture carried the operator's VPN exit address and a residential
address verbatim (2026-12-04 audit). The repository is public, so a live
address in a fixture publishes the home. Fixtures use the RFC 5737
documentation ranges (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24) — those
are not ``is_global`` and pass untouched.

This scans every tracked text file for an IPv4 literal that
``ipaddress.IPv4Address(...).is_global`` and fails on any not in ``ALLOW``.
Each ``ALLOW`` entry is a well-known public service address or a placeholder
the code legitimately names, with its reason. A NEW real address — a home IP,
a VPN exit, a server — fails here. Static; runs in ``make ci-tier-0``.
"""
from __future__ import annotations

import ipaddress
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: address → why it may appear in the public repo.
ALLOW: dict[str, str] = {
    "1.1.1.1": "Cloudflare public DNS (kill-switch / reachability probes)",
    "1.0.0.1": "Cloudflare public DNS (secondary)",
    "8.8.8.8": "Google public DNS",
    "8.8.4.4": "Google public DNS (secondary)",
    "9.9.9.9": "Quad9 public DNS",
    "1.2.3.4": "conventional placeholder address in tests",
    "185.1.2.3": "placeholder WireGuard endpoint literal in a test",
    "151.101.2.132": "Fastly CDN (deb.debian.org) — sample `getent hosts` output",
    "140.82.112.3": "GitHub (github.com) — sample resolver output in a fixture",
    "140.82.113.4": "GitHub (github.com) — sample resolver output",
    "140.82.114.4": "GitHub (github.com) — sample resolver output in a fixture",
    "142.250.189.110": "Google — sample resolver output in a fixture",
    "142.250.177.230": "Google — sample resolver output in a fixture",
    "208.80.154.224": "Wikimedia — public-address example in the SSRF guard test",
    "224.0.0.1": "multicast all-hosts — SSRF guard test case",
    "26.7.19.0": "not an address: a pinned package version (prance==26.7.19.0)",
}

_IPV4 = re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3})(?!\.?\d|\w)")
_SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".woff", ".woff2",
                  ".ttf", ".gz", ".zip", ".whl", ".sqlite", ".db", ".pyc"}


def public_ipv4_literals(text: str) -> list[str]:
    """Every global IPv4 literal in ``text`` (order kept, duplicates kept)."""
    out = []
    for m in _IPV4.finditer(text):
        try:
            ip = ipaddress.IPv4Address(m.group(1))
        except ValueError:
            continue
        if ip.is_global:
            out.append(str(ip))
    return out


def _tracked_files() -> list[Path]:
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout — nothing tracked to scan")
    return [ROOT / p for p in out.split("\0") if p and Path(p).suffix.lower() not in _SKIP_SUFFIXES]


def test_no_unlisted_public_ipv4_in_tracked_files():
    bad = []
    for f in _tracked_files():
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except (IsADirectoryError, FileNotFoundError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for ip in public_ipv4_literals(line):
                if ip not in ALLOW:
                    # Name the place, never the address: the failure output
                    # lands in public CI logs.
                    bad.append(f"{f.relative_to(ROOT)}:{lineno}")
    assert not bad, (
        "a real public IPv4 address is in a tracked file (the repo is public). Use an "
        "RFC 5737 documentation address (192.0.2.x / 198.51.100.x / 203.0.113.x), or — "
        "for a well-known public service — add it to ALLOW with its reason:\n  "
        + "\n  ".join(bad)
    )


def test_the_scan_bites_and_spares_documentation_addresses():
    # Built at runtime so this file holds no unlisted literal of its own.
    real = ".".join(["11", "22", "33", "44"])
    text = (f"exit {real} home 198.51.100.20 vpn 203.0.113.10 lan 192.168.50.10 "
            f"dns 8.8.8.8 ver 1.2.3.4.5 cidr 10.0.0.0/8")
    found = public_ipv4_literals(text)
    assert found == [real, "8.8.8.8"], found
    assert real not in ALLOW and "8.8.8.8" in ALLOW


def test_allow_entries_are_still_used():
    seen: set[str] = set()
    for f in _tracked_files():
        try:
            seen.update(public_ipv4_literals(f.read_text(encoding="utf-8", errors="ignore")))
        except (IsADirectoryError, FileNotFoundError):
            continue
    stale = sorted(set(ALLOW) - seen)
    assert not stale, f"ALLOW lists addresses no tracked file contains any more: {stale}"
