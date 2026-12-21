"""§17.2441 — the repoint's "prints nothing" grep matches exactly the address that moved, as `_addr_re` does.

Before: `grep -rIl -e '192.168.50.10'` -- no -F, dots matching any character, no boundaries -- listed a file naming
192.168.50.100 (or 192x168x1x10) when the VM moved from .10, and the ADR step's check could never pass.
Addresses are made up.
"""
import importlib.util
import pathlib
import re
import subprocess

from app.modules import address_watch as aw

OLD = "10.31.4.10"
FILES = {
    "hit_plain.conf": "upstream = 10.31.4.10\n",
    "hit_port.js": "fetch('http://10.31.4.10:8211/x')\n",
    "hit_eol_period.txt": "moved away from 10.31.4.10.\n",
    "miss_longer.conf": "upstream = 10.31.4.100\n",
    "miss_dotsany.conf": "upstream = 10x31x4x10\n",
    "miss_fiveparts.conf": "version 10.31.4.10.5\n",
    "miss_prefixed.conf": "build 7710.31.4.10\n",
}


def test_the_grep_on_the_machine_and_the_python_match_agree(tmp_path):
    for name, body in FILES.items():
        (tmp_path / name).write_text(body)
    rx = aw._addr_re(OLD)
    want = sorted(n for n, b in FILES.items() if rx.search(b))
    assert want == ["hit_eol_period.txt", "hit_plain.conf", "hit_port.js"]
    out = subprocess.run(["grep", "-rIlE", "-e", aw._addr_ere(OLD), str(tmp_path)], capture_output=True, text=True)
    assert sorted(pathlib.Path(p).name for p in out.stdout.split()) == want


def test_the_checks_carry_the_bounded_pattern_and_stay_read_only():
    node = {"node_key": "ADD7", "title": "LXC 111: point the panel at the game server", "status": "done"}
    cs = aw.stale_checks([(node, {"id": "106", "old": OLD, "new": "10.31.4.44"}, "VM 106"),
                          ({"node_key": "ADD8", "title": "Host firewall rule"}, {"id": "106", "old": OLD,
                                                                                    "new": "10.31.4.44"}, "VM 106")])
    assert len(cs) == 2 and all(aw._addr_ere(OLD) in c and "grep -rIlE" in c for c in cs)
    assert not any(re.search(r"-e '10\.31\.4\.10'", c) for c in cs)
    from app.modules.assist_state_check import read_only_command
    spec = importlib.util.spec_from_file_location("lr_2441", pathlib.Path(aw.__file__).resolve().parents[2]
                                                  / "scripts" / "local_runner_mcp.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    for c in cs:
        assert read_only_command(c) and read_only_command(c, runner_side=True), c
        ok, why = runner.read_only(c)
        assert ok, (c, why)
