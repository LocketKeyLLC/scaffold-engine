"""§17.2845 — SECURITY.md names the supported release line and the real unauthenticated surface.

It listed v1.0.x as supported (latest tag v1.6.1) and documented the /web console retired at §17.857, while the
actual key-less routes (/ui/ assets, GET /research/pdf, the sign-in routes) and the LAN-published surfaces (the
LAN overlay, ntfy) went unmentioned. This gate reads the exemption lists from app/auth.py and the latest tag.
"""
from __future__ import annotations

import pathlib
import re
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
POLICY = ROOT / "SECURITY.md"
pytestmark = pytest.mark.skipif(not POLICY.exists(), reason="host-only: SECURITY.md not mounted")


def _supported_minors(text: str) -> list[tuple[int, int]]:
    return [(int(a), int(b)) for a, b in re.findall(r"^\| v(\d+)\.(\d+)\.x \| ✅ \|$", text, re.M)]


def _latest_tag_minor() -> tuple[int, int] | None:
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "tag", "--list", "v*"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    tags = [tuple(int(x) for x in m) for m in re.findall(r"^v(\d+)\.(\d+)\.(\d+)$", out, re.M)]
    return max(tags)[:2] if tags else None


def test_the_supported_row_is_the_latest_release_line():
    latest = _latest_tag_minor()
    if latest is None:
        pytest.skip("host-only: no git tags in this checkout")
    rows = _supported_minors(POLICY.read_text())
    assert rows == [latest], f"SECURITY.md supports {rows}; the latest tag is v{latest[0]}.{latest[1]}.x"


def test_the_row_parser_reads_the_table():
    assert _supported_minors("| main | ✅ |\n| v1.6.x | ✅ |\n| < v1.6 | ❌ |\n") == [(1, 6)]


def test_every_auth_exemption_is_documented_and_the_retired_console_is_not():
    text = POLICY.read_text()
    auth = (ROOT / "app" / "auth.py").read_text()
    prefixes = re.search(r"_AUTH_EXEMPT_PREFIXES = \(([^)]*)\)", auth).group(1)
    get_paths = re.search(r"_AUTH_EXEMPT_GET_PATHS = frozenset\(\{([^}]*)\}\)", auth).group(1)
    exact = re.search(r"_AUTH_EXEMPT_PATHS = frozenset\(\{(.*?)\}\)", auth, re.S).group(1)
    documented = re.findall(r'"(/[^"]*)"', prefixes + get_paths + exact)
    assert len(documented) >= 6, documented
    missing = [p for p in documented if p != "/" and f"`{p.rstrip('/')}" not in text and f"`GET {p}" not in text]
    assert not missing, f"SECURITY.md does not list these key-less routes: {missing}"
    assert "/web/" not in text, "SECURITY.md still documents the retired /web console (§17.857)"
    for surface in ("docker-compose.lan.yml", "scaffold-ntfy", "SCAFFOLD_LAN_ALLOW"):
        assert surface in text, surface
