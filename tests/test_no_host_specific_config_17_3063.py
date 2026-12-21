"""§17.3063 — the config a stranger installs is not tied to the operator's host.

Compose, .env.example, the Makefile, the presets and scripts/ ship to everyone (the repo is public, and a release
bundles compose + .env.example). A LAN address, a home directory or a host name in them is a value that is right on
one machine and wrong — or leaking — everywhere else. This scans those files for

  * a private IPv4 literal (10/8, 172.16/12, 192.168/16, 100.64/10) — the RFC 5737 documentation ranges, loopback and
    0.0.0.0 pass; an example belongs in 192.0.2.x / 198.51.100.x / 203.0.113.x
  * a /home/<user> path
  * the operator's own host and account names

and fails on any hit not in ``ALLOW`` (file + literal → why it is legitimate there). An unused ALLOW entry fails too.
Static; runs in ``make ci-tier-0``.
"""
from __future__ import annotations

import ipaddress
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not (ROOT / ".git").exists() or not (ROOT / "Makefile").exists(),
                                reason="host-only static gate — runs in `make ci-tier-0`")

#: what ships: compose files, the env template, the Makefile, presets, and everything under scripts/
_SCOPE = re.compile(r"^(docker-compose[^/]*\.ya?ml|\.env\.example|Makefile|presets/[^/]+|scripts/.+)$")

#: built at runtime so this file does not itself hold the names it hunts
_HOST_NAMES = ("".join(["aede", "fruscio"]), "".join(["pop", "-os"]))

_DEFAULT_NET = "the engine's documented default ai-network pin (SCAFFOLD_NETWORK_SUBNET / OLLAMA_BASE_URL default)"

#: (file, literal) → why. Keep each to the one file that needs it.
ALLOW: dict[tuple[str, str], str] = {
    ("docker-compose.yml", "172.18.0.1"): _DEFAULT_NET,
    ("docker-compose.yml", "172.18.0.0/16"): _DEFAULT_NET,
    (".env.example", "172.18.0.1"): _DEFAULT_NET,
    (".env.example", "172.18.0.0/16"): _DEFAULT_NET,
    ("scripts/bootstrap.sh", "172.18.0.1"): _DEFAULT_NET,
    ("scripts/bootstrap.sh", "172.18.0.0/16"): _DEFAULT_NET,
    ("scripts/bootstrap-host.sh", "172.18.0.1"): _DEFAULT_NET,
    ("scripts/bootstrap-host.sh", "172.18.0.0/16"): _DEFAULT_NET,
    ("scripts/deploy_on_guest.sh", "172.18.0.1"): _DEFAULT_NET,
    ("scripts/deploy_on_guest.sh", "172.18.0.0/16"): _DEFAULT_NET,
    ("scripts/install.sh", "172.18.0.1"): _DEFAULT_NET,
    ("scripts/install.sh", "172.18.0.0/16"): _DEFAULT_NET,
    ("scripts/scaffold_lan_gate.sh", "172.18.0.0/16"): _DEFAULT_NET,   # §17.3160 — the bridge that RETURNs at boot
    ("scripts/doctor.sh", "172.18.0.1"): _DEFAULT_NET,
    ("scripts/init.sh", "172.18.0.1"): _DEFAULT_NET + " — the Ollama and vLLM URL prompts' defaults",
}

_IPV4 = re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?)(?![\w.]*\d)")
_HOME = re.compile(r"/home/([a-z_][a-z0-9_-]*)")
_DOC_NETS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
_PRIVATE_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")]


def host_specific_literals(text: str) -> list[str]:
    """Every private-LAN IPv4 literal (with its /prefix when written), /home/<user> path and host/account name."""
    out: list[str] = []
    for m in _IPV4.finditer(text):
        lit = m.group(1)
        try:
            ip = ipaddress.ip_address(lit.split("/")[0])
        except ValueError:
            continue
        if any(ip in n for n in _DOC_NETS):
            continue
        if any(ip in n for n in _PRIVATE_NETS):
            out.append(lit)
    out += [m.group(0) for m in _HOME.finditer(text) if m.group(1) not in ("user", "username", "you", "youruser")]
    low = text.lower()
    out += [name for name in _HOST_NAMES if name in low]
    return out


def _shipped_files() -> list[Path]:
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],  # noqa: S603,S607 — git from PATH, fixed argv
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [ROOT / p for p in out.split("\0") if p and _SCOPE.match(p) and (ROOT / p).is_file()]


def _hits() -> dict[tuple[str, str], list[int]]:
    found: dict[tuple[str, str], list[int]] = {}
    for f in _shipped_files():
        rel = str(f.relative_to(ROOT))
        for n, line in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            for lit in host_specific_literals(line):
                found.setdefault((rel, lit), []).append(n)
    return found


def test_no_shipped_file_holds_a_host_specific_value():
    bad = [f"{rel}:{lines[0]}  {lit}" for (rel, lit), lines in sorted(_hits().items()) if (rel, lit) not in ALLOW]
    assert not bad, (
        "a value that is only right on one host is in a file every install gets. Make it a documented variable with "
        "a neutral default (an example uses 192.0.2.x), or — when it is the engine's own default — add it to ALLOW "
        "with why:\n  " + "\n  ".join(bad))


def test_every_allow_entry_is_still_needed():
    stale = sorted(set(ALLOW) - set(_hits()))
    assert not stale, f"ALLOW names literals those files no longer hold: {stale}"


    home = "/home/" + "jdoe/searxng-config"
    outside = ".".join(["172", "32", "0", "1"])  # just past 172.16/12; built so this file holds no public literal
    text = (f"OLLAMA=http://192.168.50.43:11434 lan 10.1.2.3 net 172.18.0.0/16 cgnat 100.64.0.9 dir={home} "
            f"ssh {_HOST_NAMES[0]}@{_HOST_NAMES[1]} doc 192.0.2.43 loop 127.0.0.1 any 0.0.0.0 public 1.1.1.1 "
            f"ver 1.2.3.4.5 /home/user/x pkg==26.7.19.0 {outside}")
    assert host_specific_literals(text) == ["192.168.50.43", "10.1.2.3", "172.18.0.0/16", "100.64.0.9",
                                            "/home/jdoe", _HOST_NAMES[0], _HOST_NAMES[1]]


def test_the_scope_covers_what_a_release_ships():
    rels = {str(f.relative_to(ROOT)) for f in _shipped_files()}
    for must in ("docker-compose.yml", "docker-compose.lan.yml", ".env.example", "Makefile", "scripts/install.sh",
                 "scripts/bootstrap.sh", "presets/tuned-cloud.env"):
        assert must in rels, must
