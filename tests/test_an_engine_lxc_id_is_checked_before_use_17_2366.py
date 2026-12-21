"""§17.2366 — the FlareSolverr/Byparr deploys touch an existing id only when it IS the engine's container (review
2026-12-12, runs2-10). 107/108 were the free ids measured on 2026-10-12; the "already exists" branch resized,
stopped and started whatever guest held the id, and the next phases installed Docker into it. Driven here with a
stand-in `pct` that records every call."""
from __future__ import annotations

import shlex
import subprocess

from app.modules import supervised_runs as sr

# §17.2892 — the deploys are built from a slot read at frame time (made-up values)
_FS = sr.flaresolverr_deploy("107", "10.9.8.26")
_BP = sr.byparr_deploy("108", "10.9.8.27")


def _drive(tmp_path, create: str, hostname: str, exists: bool = True) -> tuple[int, str, list[str]]:
    log = tmp_path / "calls"
    (tmp_path / "pct").write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{log}"\n'
        'case "$1" in\n'
        f'  status) {"echo status: running" if exists else "exit 2"};;\n'
        f'  config) printf "arch: amd64\\nhostname: {hostname}\\nmemory: 1024\\n";;\n'
        "esac\n")
    (tmp_path / "ip").write_text("#!/bin/sh\necho 'default via 10.9.8.1 dev vmbr0 proto kernel onlink'\n")
    (tmp_path / "sleep").write_text("#!/bin/sh\nexit 0\n")
    for f in ("pct", "ip", "sleep"):
        (tmp_path / f).chmod(0o755)
    argv = shlex.split(create)
    assert argv[:2] == ["sh", "-c"] and len(argv) == 3
    r = subprocess.run(["sh", "-c", argv[2]], capture_output=True, text=True, timeout=30,
                       env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    return r.returncode, r.stdout, log.read_text().splitlines() if log.exists() else []


def test_an_id_held_by_another_guest_is_not_touched(tmp_path):
    for create, mine in ((_FS[0], "flaresolverr"), (_BP[0], "byparr")):
        rc, out, calls = _drive(tmp_path, create, hostname="jellyfin")
        assert rc == 1 and "is not " + mine in out and "nothing was changed" in out
        assert not any(c.split()[0] in ("set", "stop", "start", "create") for c in calls), calls
        (tmp_path / "calls").unlink()


def test_the_engines_own_container_is_recovered(tmp_path):
    rc, out, calls = _drive(tmp_path, _FS[0], hostname="flaresolverr")
    assert rc == 0 and "already exists" in out
    assert "set 107 --memory 2048 --swap 1024" in calls and any(c.startswith("start 107") for c in calls)


def test_a_new_container_takes_the_hosts_gateway(tmp_path):
    rc, _out, calls = _drive(tmp_path, _BP[0], hostname="", exists=False)
    create = next(c for c in calls if c.startswith("create 108"))
    assert "gw=10.9.8.1," in create and "--nameserver 10.9.8.1 1.1.1.1" in create and "192.168.50.1" not in create


def test_the_wait_phases_keep_their_shape_and_parse():
    for c in (_FS[2], _FS[-1], _BP[2], _BP[-1]):
        assert c.startswith(("pct exec 107 -- bash -c 'n=0;", "pct exec 108 -- bash -c 'n=0;"))
        assert subprocess.run(["bash", "-n", "-c", c], capture_output=True).returncode == 0
