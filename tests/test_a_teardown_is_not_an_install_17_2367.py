"""§17.2367 — a step that asks to UNDO a thing is never rewritten into installing it (review 2026-12-12, runs2-3).
"Remove the rafilter unit" matched the RA filter's install detector (`rafilter` + `unit`) and became write + enable
+ restart of scaffold-rafilter on the Proxmox host; a capability claim parked the node for it."""
from __future__ import annotations

import subprocess

from app.modules import supervised_runs as sr

TEARDOWNS = ["Remove the rafilter unit", "Uninstall scaffold-rafilter.service", "Disable the block-ra service",
             "T9: Tear down the router-advert nftables table", "Roll back the rafilter unit"]


# §17.2892 — the deploys read their slot (made-up values, not this lab's)
_INV = {"cts": {"107": "running", "108": "running", "111": "running"}, "vms": {},
        "names": {"107": "flaresolverr", "108": "byparr", "111": "control-panel"}}
_ENV = {"substitutions": {"FLARESOLVERR_IP": "10.20.30.26", "BYPARR_IP": "10.20.30.27"}}


def test_every_teardown_title_gets_the_uninstall():
    for t in TEARDOWNS:
        cmds, verify, notes = sr.rewrite_drop_router_adverts_on_the_bridge({"title": t}, ["x"], ["y"])
        assert "systemctl disable --now scaffold-rafilter.service" in cmds[0], t
        assert "systemctl enable" not in cmds[0] and "printf" not in cmds[0], t
        assert notes and "REMOVAL" in notes[0]["why"]
        assert subprocess.run(["bash", "-n", "-c", cmds[0] + "\n" + verify[0]], capture_output=True).returncode == 0


def test_the_install_titles_still_install():
    for t in ("Drop IPv6 router advertisements at the bridge", "Write the block-ra unit", "Enable block-ra.service"):
        cmds, _v, notes = sr.rewrite_drop_router_adverts_on_the_bridge({"title": t}, ["x"], ["y"])
        assert "systemctl enable scaffold-rafilter.service" in cmds[0], t


def test_the_uninstall_check_reads_both_files(tmp_path):
    _c, verify, _n = sr.rewrite_drop_router_adverts_on_the_bridge({"title": TEARDOWNS[0]}, ["x"], ["y"])
    check = verify[0].split("; ", 1)[1]                    # the verdict half (no systemctl here)
    present = check.replace("/etc/scaffold/rafilter.nft", str(tmp_path / "f"))
    assert subprocess.run(["sh", "-c", present], capture_output=True, text=True).stdout.strip() == "STATE-OK"
    (tmp_path / "f").write_text("table")
    assert subprocess.run(["sh", "-c", present], capture_output=True, text=True).stdout.strip() == "STATE-WRONG"


def test_a_teardown_never_claims_a_deploy():
    for t in ("Remove FlareSolverr container", "Stop the byparr container"):
        node = {"title": t}
        assert sr.rewrite_deploy_flaresolverr(node, ["x"], ["y"], None, _INV, _ENV)[2] == []
        assert sr.rewrite_deploy_byparr(node, ["x"], ["y"], None, _INV, _ENV)[2] == []
    assert sr.is_teardown_title("Remove the rafilter unit") and not sr.is_teardown_title("Install the rafilter unit")
