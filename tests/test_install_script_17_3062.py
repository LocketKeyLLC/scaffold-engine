"""§17.3062 — scripts/install.sh installs a release on a fresh host, safely and repeatably.

The real script runs under bash with `docker` and `curl` stand-ins first on PATH. The release it downloads is built
by scripts/release.py from the repo's own docker-compose.yml (so the bundle is what the release workflow ships); the
stand-in curl serves it plus a SHA256SUMS, and answers the engine's /health from a state file. Every call is logged,
so a test can prove the API key never reached a command line and that nothing starts after a failed check."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests import _lan_publisher_guard

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install.sh"
BASH = shutil.which("bash") or "/bin/bash"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None or not (ROOT / "milvus-config").is_dir(),
                                reason="host-only: needs bash and the release bundle inputs — runs in `make ci-tier-0`")

sys.path.insert(0, str(ROOT / "scripts"))
import release  # noqa: E402

TAG = "v1.7.0"
DIGEST_IMAGE = "ghcr.io/locketkeyllc/scaffold-engine@sha256:" + "cd" * 32
BASE = "https://downloads.made-up.test/rel"
API = "https://api.made-up.test/repo"
ENGINE = "http://engine.made-up.test:8000"
COMMIT = "0123456789abcdef0123456789abcdef01234567"

_FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_STATE"]))
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"docker": {"argv": args, "cwd": os.getcwd(),
                                   "env_key": "SCAFFOLD_API_KEY" in os.environ}}) + "\n")
if args[0] == "info":
    sys.exit(0 if state.get("daemon", True) else 1)
if args[:2] == ["compose", "version"]:
    print(state.get("compose_version", "2.31.0")); sys.exit(0)
if args[0] == "compose":
    sys.exit(0)
if args[:2] == ["network", "inspect"]:
    if not state.get("network"):
        sys.exit(1)
    if "--format" in args:
        print(state["network"]["gateway"])
    sys.exit(0)
if args[:2] == ["network", "create"]:
    if "--subnet" in args and state.get("subnet_taken"):
        sys.exit(1)
    gw = args[args.index("--gateway") + 1] if "--gateway" in args else "10.99.0.1"
    state["network"] = {"gateway": gw}
    json.dump(state, open(os.environ["FAKE_STATE"], "w"))
    sys.exit(0)
if args[:2] == ["volume", "inspect"]:
    sys.exit(0 if args[-1] in state.get("volumes", []) else 1)
if args[:2] == ["volume", "create"]:
    state.setdefault("volumes", []).append(args[-1])
    json.dump(state, open(os.environ["FAKE_STATE"], "w"))
    sys.exit(0)
if args[0] == "run":
    sys.exit(0 if state.get("ollama_ok", True) else 7)
if args[0] == "inspect":
    print(state.get("container_state", "running healthy")); sys.exit(0)
sys.exit(0)
'''

_FAKE_CURL = r'''#!/usr/bin/env python3
import json, os, shutil, sys
state = json.load(open(os.environ["FAKE_STATE"]))
args = sys.argv[1:]
headers, out, wfmt, url = [], None, None, None
i = 0
while i < len(args):
    a = args[i]
    if a == "-H":
        h = args[i + 1]; i += 1
        headers += sys.stdin.read().splitlines() if h == "@-" else [h]
    elif a == "-o":
        out = args[i + 1]; i += 1
    elif a == "-w":
        wfmt = args[i + 1]; i += 1
    elif a in ("--max-time", "--retry", "--retry-delay"):
        i += 1
    elif a.startswith("http"):
        url = a
    i += 1
key = next((h.split(":", 1)[1].strip() for h in headers if h.lower().startswith("x-api-key:")), None)
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"curl": {"argv": args, "url": url, "key": key}}) + "\n")
base, api, engine = os.environ["T_BASE"], os.environ["T_API"], os.environ["T_ENGINE"]
code, body, path = 404, "", None
if url.startswith(base + "/"):
    p = os.path.join(os.environ["T_SERVED"], url[len(base) + 1:])
    if os.path.isfile(p):
        code, path = 200, p
elif url == api + "/releases/latest":
    code, body = 200, json.dumps({"tag_name": state["latest"], "name": "x"}, indent=2)
elif url == engine + "/health":
    code = 200
    want = None  # the engine accepts the key the installer wrote to .env (read as text, quotes removed)
    if os.path.exists(os.environ["T_ENVFILE"]):
        for line in open(os.environ["T_ENVFILE"]):
            if line.startswith("SCAFFOLD_API_KEY="):
                want = line.split("=", 1)[1].strip().strip('"')
    body = state["health_keyed"] if key and key == want else state["health_open"]
elif url == engine + "/ui/":
    code, body = state.get("ui_code", 200), "<html></html>"
if code >= 400 and "-f" in "".join(a for a in args if a.startswith("-") and not a.startswith("--")):
    sys.exit(22)
if out and out != "/dev/null":
    if path:
        shutil.copy(path, out)
    else:
        open(out, "w").write(body)
elif out != "/dev/null":
    sys.stdout.write(open(path).read() if path else body)
if wfmt:
    sys.stdout.write(str(code))
'''


def _health(version: str = TAG, status: str = "healthy") -> str:
    return json.dumps({"status": status, "checks": {"postgresql": {"status": "up"}, "ollama": {"status": "up"}},
                       "timestamp": "2026-12-16T00:00:00Z", "auth_enabled": True, "warnings": [], "detail": "full",
                       "engine": {"version": version, "commit": COMMIT, "dirty": False}})


@pytest.fixture
def rig(tmp_path):
    served = tmp_path / "served" / TAG
    served.mkdir(parents=True)
    compose = tmp_path / "rel.yml"
    compose.write_text(release.compose_text(DIGEST_IMAGE, TAG))
    bundle = served / f"scaffold-engine-{TAG}.tar.gz"
    release.write_bundle(compose, TAG, bundle)
    (served / "SHA256SUMS").write_text(f"{hashlib.sha256(bundle.read_bytes()).hexdigest()}  {bundle.name}\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("docker", _FAKE_DOCKER), ("curl", _FAKE_CURL)):
        (bindir / name).write_text(body.replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1))
        (bindir / name).chmod(0o755)
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       16314284 kB\nMemFree:  1 kB\n")

    class Rig:
        dir = tmp_path / "inst"
        state = {"latest": TAG, "health_open": json.dumps({"status": "healthy", "detail": "liveness"}),
                 "health_keyed": _health()}
        log = tmp_path / "calls.jsonl"

        def run(self, *args: str, script: Path = SCRIPT, **env: str) -> subprocess.CompletedProcess:
            sf = tmp_path / "state.json"
            sf.write_text(json.dumps(self.state))
            self.log.write_text("")
            e = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path), "FAKE_STATE": str(sf),
                 "FAKE_LOG": str(self.log), "T_BASE": BASE, "T_API": API, "T_ENGINE": ENGINE,
                 "T_SERVED": str(tmp_path / "served"), "T_ENVFILE": str(self.dir / ".env"), "SCAFFOLD_INSTALL_BASE_URL": BASE,
                 "SCAFFOLD_INSTALL_API_URL": API, "SCAFFOLD_INSTALL_ENGINE_URL": ENGINE,
                 "SCAFFOLD_INSTALL_MEMINFO": str(meminfo), "SCAFFOLD_INSTALL_MIN_DISK_GB": "0",
                 "SCAFFOLD_INSTALL_WAIT_S": "0", "SCAFFOLD_INSTALL_POLL_S": "0", **env}
            r = subprocess.run([BASH, str(script), "--dir", str(self.dir), *args],  # noqa: S603
                               env=e, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
            self.state = json.loads(sf.read_text())
            return r

        def calls(self, tool: str) -> list[dict]:
            return [json.loads(x)[tool] for x in self.log.read_text().splitlines() if tool in json.loads(x)]

        def compose(self, verb: str) -> list[dict]:
            return [c for c in self.calls("docker") if c["argv"][0] == "compose" and verb in c["argv"]]

    yield Rig()
    _lan_publisher_guard.reap(tmp_path)    # §17.3164d — nothing left running, never the real publisher


def test_the_script_parses_and_only_its_last_line_runs_anything():
    assert subprocess.run([BASH, "-n", str(SCRIPT)], capture_output=True).returncode == 0  # noqa: S603
    lines = [ln for ln in SCRIPT.read_text().splitlines() if ln.strip()]
    assert lines[-1] == 'main "$@"'
    top_level_calls = [ln for ln in lines[:-1] if re.match(r"^(check_|download_|ensure_|write_|dc |docker |curl )", ln) and "() {" not in ln]
    assert not top_level_calls


def test_a_download_cut_short_executes_nothing(rig, tmp_path):
    text = SCRIPT.read_text()
    cut = tmp_path / "half.sh"
    cut.write_text(text[: len(text) * 2 // 3])
    r = rig.run(script=cut)
    assert not rig.calls("docker") and not rig.calls("curl"), r.stdout


def test_a_fresh_install_writes_a_private_env_starts_the_stack_and_passes_its_checks(rig):
    # a stale key exported in the shell must reach neither compose nor the checks (the .env is the one truth)
    r = rig.run("--version", TAG, "--yes", SCAFFOLD_API_KEY="made-up-stale-shell-key")
    assert r.returncode == 0, r.stdout + r.stderr
    env = rig.dir / ".env"
    assert env.exists()
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    text = env.read_text()
    vals = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.M))
    assert re.fullmatch(r"[0-9a-f]{64}", vals["SCAFFOLD_API_KEY"])
    assert re.fullmatch(r"[0-9a-f]{64}", vals["SCAFFOLD_SECRET_KEY"])
    assert re.fullmatch(r"[0-9a-f]{48}", vals["POSTGRES_PASSWORD"])
    assert len({vals["SCAFFOLD_API_KEY"], vals["SCAFFOLD_SECRET_KEY"], vals["POSTGRES_PASSWORD"],
                vals["WEBUI_SECRET_KEY"]}) == 4
    assert vals["OLLAMA_BASE_URL"] == "http://172.18.0.1:11434" == vals["SCAFFOLD_OLLAMA_URL"]
    assert vals["COMPOSE_PROFILES"] == ""
    # the release files are in place
    assert (rig.dir / "docker-compose.yml").read_text().count(DIGEST_IMAGE) >= 3
    assert (rig.dir / "db" / "init.sql").is_file() and (rig.dir / "RELEASE").read_text().strip() == TAG
    seeded = (rig.dir / "searxng" / "settings.yml").read_text()
    assert "- json" in seeded and re.search(r'secret_key: "[0-9a-f]{32}"', seeded)
    # network pinned, external volumes made, images pulled BEFORE up, compose never sees the key in its env
    creates = [c["argv"] for c in rig.calls("docker") if c["argv"][:2] == ["network", "create"]]
    assert creates == [["network", "create", "--driver", "bridge", "--subnet", "172.18.0.0/16", "--gateway",
                        "172.18.0.1", "ai-network"]]
    assert {"scaffold-postgres-data-18", "milvus-data-v3"} <= set(rig.state["volumes"])
    verbs = [c["argv"][1] for c in rig.calls("docker") if c["argv"][0] == "compose" and c["argv"][1] != "version"]
    assert verbs == ["pull", "up"]
    assert all(not c["env_key"] for c in rig.compose("up") + rig.compose("pull"))
    assert all(c["cwd"] == str(rig.dir) for c in rig.compose("up"))
    # the key: never on any argv, sent on stdin to /health
    key = vals["SCAFFOLD_API_KEY"]
    for tool in ("docker", "curl"):
        assert all(key not in " ".join(c["argv"]) for c in rig.calls(tool)), tool
    assert key not in r.stdout + r.stderr
    assert any(c["key"] == key for c in rig.calls("curl") if c["url"] == f"{ENGINE}/health")
    assert f"Console:  {ENGINE}/ui/" in r.stdout and f"grep ^SCAFFOLD_API_KEY= {rig.dir}/.env" in r.stdout


def test_a_rerun_keeps_the_env_byte_for_byte_and_passes_every_check(rig):
    rig.run("--version", TAG, "--yes")
    before = (rig.dir / ".env").read_bytes()
    r = rig.run("--version", TAG, "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (rig.dir / ".env").read_bytes() == before
    assert ".env exists — kept as is" in r.stdout
    assert not [ln for ln in r.stdout.splitlines() if ln.startswith("FAIL")]
    for want in ("container scaffold-orchestrator", "/health with the key: healthy", f"engine reports {TAG}",
                 "/health without the key: liveness", "console /ui/ → 200"):
        assert any(ln.startswith("PASS") and want in ln for ln in r.stdout.splitlines()), want
    assert "is running" in r.stdout


def test_an_env_with_quoted_values_is_read_as_text_not_sourced(rig):
    rig.dir.mkdir()
    (rig.dir / ".env").write_text('SCAFFOLD_API_KEY="made-up-quoted-key"\n'
                                  'MCP_SERVERS_JSON=[{"name": "x", "url": "http://x.invalid"}]\n'
                                  'POSTGRES_PASSWORD=made-up\n')
    r = rig.run("--version", TAG, "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert any(c["key"] == "made-up-quoted-key" for c in rig.calls("curl") if c["url"] == f"{ENGINE}/health")
    assert '"name": "x"' in (rig.dir / ".env").read_text()


@pytest.mark.parametrize("plant,expect", [
    (lambda s: s.update(health_keyed=_health(version="v1.6.1")), "FAIL  engine reports v1.6.1, installed v1.7.0"),
    (lambda s: s.update(health_keyed=_health(status="degraded")), "FAIL  /health with the key: status=degraded"),
    (lambda s: s.update(health_open=_health()), "FAIL  /health without the key: detail=full"),
    (lambda s: s.update(container_state="running unhealthy"), "FAIL  container scaffold-orchestrator: running / unhealthy"),
    (lambda s: s.update(ui_code=502), "FAIL  console /ui/ → 502"),
])
def test_each_post_install_check_bites(rig, plant, expect):
    rig.run("--version", TAG, "--yes")
    plant(rig.state)
    r = rig.run("--version", TAG, "--yes")
    assert r.returncode == 1
    assert expect in r.stdout, r.stdout


def test_a_bundle_that_does_not_match_its_checksum_installs_nothing(rig, tmp_path):
    (tmp_path / "served" / TAG / "SHA256SUMS").write_text(f"{'0' * 64}  scaffold-engine-{TAG}.tar.gz\n")
    r = rig.run("--version", TAG, "--yes")
    assert r.returncode == 1 and "does not match SHA256SUMS" in r.stderr
    assert not (rig.dir / ".env").exists() and not (rig.dir / "docker-compose.yml").exists()
    assert not rig.compose("up")


def test_no_ollama_stops_before_up_unless_cloud_only(rig):
    rig.state["ollama_ok"] = False
    r = rig.run("--version", TAG, "--yes")
    assert r.returncode == 1 and "re-run with --cloud-only" in r.stderr
    assert not rig.compose("up")
    rig.state["ollama_ok"] = False
    r = rig.run("--version", TAG, "--yes", "--cloud-only")
    assert rig.compose("up"), r.stdout + r.stderr
    assert "continuing cloud-only" in r.stderr and "add a cloud connection in the console" in r.stdout


def test_a_taken_subnet_falls_back_and_points_the_engine_at_the_real_gateway(rig):
    rig.state["subnet_taken"] = True
    rig.run("--version", TAG, "--yes")
    vals = dict(re.findall(r"^([A-Z_]+)=(.*)$", (rig.dir / ".env").read_text(), re.M))
    assert vals["OLLAMA_BASE_URL"] == "http://10.99.0.1:11434"


def test_latest_is_resolved_from_the_release_api(rig):
    r = rig.run("--yes")
    assert "release v1.7.0" in r.stdout
    assert any(c["url"] == f"{API}/releases/latest" for c in rig.calls("curl"))


@pytest.mark.parametrize("args,state,expect", [
    ((), {"compose_version": "1.29.2"}, "docker compose v2 is required"),
    ((), {"daemon": False}, "the docker daemon does not answer"),
    (("--version", "1.7.0"), {}, "not a release version"),
    (("--version", "v1.7.0;id"), {}, "not a release version"),
    (("--bogus",), {}, "unknown option"),
])
def test_prerequisites_and_arguments_fail_closed(rig, args, state, expect):
    rig.state.update(state)
    r = rig.run(*args, "--yes")
    assert r.returncode == 1 and expect in r.stderr, r.stderr
    assert not rig.compose("up")


def test_too_little_ram_is_refused(rig, tmp_path):
    (tmp_path / "meminfo").write_text("MemTotal:        4000000 kB\n")
    r = rig.run("--version", TAG, "--yes")
    assert r.returncode == 1 and "GiB RAM; the stack needs 8 GiB" in r.stderr


# ── §17.3164 — "use it from your phone?" ─────────────────────────────────────

_NET_STUBS = {
    # `sudo -n true` is lan_setup's no-terminal probe (§17.3164c; tests have no terminal): authorised, not logged
    "sudo": '#!/bin/bash\n[ "$1" = -n ] && exit 0\necho "sudo $*" >> "$NET_CALLS"\nSCAFFOLD_LAN_SETUP_TEST=1 SCAFFOLD_TEST_HOME="$HOME" exec "$@"\n',
    "systemctl": '#!/bin/bash\necho "systemctl $*" >> "$NET_CALLS"\n[ "$2" = is-active ] && echo active\nexit 0\n',
    "install": '#!/bin/bash\nfor a; do last="$a"; done; mkdir -p "$last"\n',
    "chown": '#!/bin/bash\nexit 0\n',
    "loginctl": '#!/bin/bash\n[ "$1" = show-user ] && echo yes\nexit 0\n',
    "ip": '#!/bin/bash\ncase "$*" in\n  "-4 route get 1.1.1.1") echo "1.1.1.1 via 10.44.0.1 dev eth9 src 10.44.0.42";;\n'
          '  "-4 -o addr show dev eth9") echo "2: eth9    inet 10.44.0.42/24 scope global eth9";;\nesac\n',
    # §17.3164d — without this the REAL avahi-publish announced 10.44.0.42 as scaffold.local on the home network
    "avahi-publish": '#!/bin/bash\necho "Established under name \'$3\'"\nexec -a avahi-publish sleep 300\n',
}


def _net_rig(rig, tmp_path):
    bindir = tmp_path / "bin"
    for name, body in _NET_STUBS.items():
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    units = tmp_path / "units"
    units.mkdir(exist_ok=True)
    return {"NET_CALLS": str(tmp_path / "net_calls"), "SCAFFOLD_SYSTEMD_DIR": str(units),
            "XDG_CONFIG_HOME": str(tmp_path / ".config")}


def test_the_bundle_carries_the_network_kit(rig):
    import tarfile
    bundle = next((rig.dir.parent / "served" / TAG).glob("*.tar.gz"))
    with tarfile.open(bundle) as tf:
        members = {m.name.split("/", 1)[1]: m for m in tf.getmembers()}
    for rel in release.NETWORK_KIT:
        assert rel in members, rel
    assert members["scripts/lan_setup.sh"].mode & 0o111 and members["scripts/scaffold_lan_gate.sh"].mode & 0o111


def test_network_yes_shares_the_engine_with_one_password_prompt(rig, tmp_path):
    env = _net_rig(rig, tmp_path)
    r = rig.run("--version", TAG, "--yes", "--network", "yes", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = (tmp_path / "net_calls").read_text().splitlines()
    assert len([c for c in calls if c.startswith("sudo ")]) == 1
    text = (rig.dir / ".env").read_text()
    assert "COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml" in text, r.stdout + r.stderr
    assert (tmp_path / "units" / "scaffold-lan-gate.path").exists()
    assert "Phone:    http://scaffold.local:8000/ui/" in r.stdout and "Settings › Network" in r.stdout
    # the stack came up once, AFTER the overlay was on (no separate restart)
    verbs = [c["argv"][1] for c in rig.calls("docker") if c["argv"][0] == "compose" and c["argv"][1] != "version"]
    assert verbs == ["pull", "up"]


def test_yes_without_network_keeps_the_engine_on_this_computer_and_asks_for_nothing(rig, tmp_path):
    env = _net_rig(rig, tmp_path)
    r = rig.run("--version", TAG, "--yes", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (tmp_path / "net_calls").exists()
    assert "COMPOSE_FILE" not in (rig.dir / ".env").read_text() and "Phone:" not in r.stdout
    assert "bash " + str(rig.dir) + "/scripts/lan_setup.sh on" in r.stdout


def test_uninstall_network_runs_the_setup_off_path(rig, tmp_path):
    env = _net_rig(rig, tmp_path)
    assert rig.run("--version", TAG, "--yes", "--network", "yes", **env).returncode == 0
    r = rig.run("--uninstall-network", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "COMPOSE_FILE=docker-compose.yml\n" in (rig.dir / ".env").read_text()
    assert not list((tmp_path / "units").iterdir())


def test_network_takes_only_yes_or_no(rig):
    r = rig.run("--network", "maybe")
    assert r.returncode != 0 and "--network takes yes or no" in r.stderr
