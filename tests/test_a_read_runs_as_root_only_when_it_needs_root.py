"""§17.2322 (review 2026-12-12, assistB-2 least privilege) — under `--write-allow ANY` the runner wrapped EVERY read
in `sudo -n`, so any gap in the read judge was a root write, and a read could open a root-only file. A read is now
elevated only when every command in it is a Proxmox / storage / hardware reader that needs root to answer, or a text
filter over their output or /etc/pve; the rest runs as the unprivileged service account."""
import importlib.util
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("local_runner_mcp_root", ROOT / "scripts" / "local_runner_mcp.py")
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

LOOP = ("for id in $(qm list | awk 'NR>1 && $3==\"running\" {print $1}'); do "
        "echo \"VM $id: $(qm config $id | grep onboot)\"; done")


@pytest.mark.parametrize("cmd", [
    "qm status 106", "pct list", "pvesm status", "qm config 110 | grep -E '^(scsi0|ide2):'", LOOP,
    "cat /etc/pve/firewall/101.fw", "grep -rIl -e '10.9.8.7' /etc/pve/firewall", "timeout 5 qm config 106",
    "pct exec 101 -- cat /proc/uptime", "zpool status", "smartctl -a /dev/sda", "journalctl -u pveproxy -n 20",
])
def test_a_read_that_needs_root_is_elevated(cmd):
    out, _note = R.apply_sudo_policy(cmd, [R.ANY])
    assert out.startswith("sudo -n "), out


@pytest.mark.parametrize("cmd", [
    "cat /etc/hosts", "cat /etc/shadow", "grep -r TOKEN /etc", "find / -name '*.env'", "xxd -l 64 /etc/hostname",
    "qm list | grep x /etc/shadow", "ls /root", "printenv", "curl -s http://10.9.8.7/",
    "cat /etc/pve/../shadow", "qm list; cat /etc/shadow",
])
def test_any_other_read_runs_as_the_service_account(cmd):
    out, _note = R.apply_sudo_policy(cmd, [R.ANY])
    assert out == cmd


def test_an_elevated_read_is_bounded_by_its_own_timeout():
    """SIGKILL to `sudo` is not relayed to its root child; `timeout -k` inside the grant is."""
    assert R.apply_sudo_policy("qm status 106", [R.ANY], timeout_s=20)[0] == "sudo -n timeout -k 5 20 qm status 106"
    assert R.apply_sudo_policy(LOOP, [R.ANY], timeout_s=20)[0].startswith("sudo -n timeout -k 5 20 sh -c '")
