r"""§17.2893 — a stored secret's login target held in a variable is judged as what it stands for, and refused when
nothing the engine holds says which machine it is (review 2026-12-12, runs2-7: §17.2362 resolved literal-assigned
variables but waved every other `$IP` through as "a run-time address").

Allowed: a literal or ledger binding (judged as that value) and the engine's own MAC → address template, where the
variable is printed by a neighbour/ARP/nmap read filtering for a MAC the engine holds (a ledger MAC, or
`qm|pct config N` of a guest this host lists). Every value below is made up."""
from __future__ import annotations

import pytest

from app.modules import supervised_runs as sr

POLICY = {"allow": ["ANY"], "secrets": ["MASS_PASSWORD"], "held": []}
ENV = {"facts": ["VM 140 game-vm has MAC bc:24:11:aa:bb:cc"],
       "substitutions": {"GAME_IP": "10.20.30.44"},
       "system_state": {"140": {"kind": "vm", "attrs": {"hostname": "game-vm", "ip": "10.20.30.44"}}}}
INV = {"cts": {"101": "running"}, "vms": {"140": "running"}, "names": {"101": "media", "140": "game-vm"}}
LOGIN = 'SSHPASS="$MASS_PASSWORD" sshpass -e ssh-copy-id -o StrictHostKeyChecking=accept-new root@"$IP"\n'


def _judge(script: str):
    files = [{"path": "/tmp/k.sh", "content": script}]
    return sr.a_secret_sent_to_an_unconfirmed_machine(['MASS_PASSWORD="$MASS_PASSWORD" bash /tmp/k.sh'], POLICY, ENV,
                                                      inventory=INV, files=files)


REFUSED = {
    "a loop over a scan": 'for IP in $(nmap -sn 10.20.30.0/24 -oG - | awk \'/Up/{print $2}\'); do\n' + LOGIN + "done\n",
    "a scan's first answer": 'IP=$(nmap -p 22 --open 10.20.30.0/24 -oG - | awk \'/open/{print $2}\' | head -n1)\n' + LOGIN,
    "a value nobody pinned": LOGIN,
    "a MAC the ledger does not hold": 'IP=$(ip neigh show | grep -i "de:ad:be:ef:00:01" | awk \'{print $1}\')\n' + LOGIN,
    "the MAC of a guest this host does not list": (
        'MAC=$(qm config 177 | sed -n "s/.*virtio=\\([^,]*\\).*/\\1/p")\n'
        'IP=$(ip neigh show | grep -i "$MAC" | awk \'{print $1}\')\n' + LOGIN),
    "a copy of an unresolved variable": 'IP="$TARGET"\n' + LOGIN,
}


@pytest.mark.parametrize("label", sorted(REFUSED))
def test_an_unresolvable_target_is_refused(label):
    out = _judge(REFUSED[label])
    assert len(out) == 1 and sr.UNRESOLVED_LOGIN_TARGET in out[0]["why"] and "$IP" in out[0]["why"], label
    assert sr.whose_gap(out[0]["why"]) == "drafter"


ALLOWED = {
    "the engine's template: qm config of a listed guest": (
        'MAC=$(qm config 140 | sed -n "s/.*virtio=\\([^,]*\\).*/\\1/p")\n'
        'IP=""\nwhile [ -z "$IP" ]; do IP=$(ip neigh show | grep -i "$MAC" | awk \'{print $1}\' || true); sleep 2; done\n'
        + LOGIN),
    "the template through an id variable": (
        'VMID=140\nMAC=$(qm config "$VMID" | sed -n "s/.*virtio=\\([^,]*\\).*/\\1/p")\n'
        'IP=$(nmap -sn 10.20.30.0/24 | grep -B2 -i "$MAC" | sed -n "s/^Nmap scan report for //p")\n' + LOGIN),
    "a ledger MAC": 'IP=$(ip neigh show | grep -i "BC:24:11:AA:BB:CC" | awk \'{print $1}\')\n' + LOGIN,
    "a ledger binding": 'IP="$GAME_IP"\n' + LOGIN,
    "a known literal": 'IP=10.20.30.44\n' + LOGIN,
}


@pytest.mark.parametrize("label", sorted(ALLOWED))
def test_a_target_the_engine_can_resolve_passes(label):
    assert _judge(ALLOWED[label]) == [], label


def test_a_resolved_literal_is_still_judged_as_a_literal():
    out = _judge('IP=10.20.30.99\n' + LOGIN)
    assert len(out) == 1 and "10.20.30.99" in out[0]["why"] and sr.UNRESOLVED_LOGIN_TARGET not in out[0]["why"]
    # a ledger binding to an address the engine does not otherwise know is that address, judged
    env2 = {**ENV, "substitutions": {"GAME_IP": "10.20.30.44", "OTHER": "10.20.30.98"}}
    files = [{"path": "/tmp/k.sh", "content": 'IP="$OTHER"\n' + LOGIN}]
    out2 = sr.a_secret_sent_to_an_unconfirmed_machine(["bash /tmp/k.sh"], POLICY, env2, inventory=INV, files=files)
    assert out2 == []          # a ledger substitution IS a pin: its address becomes known (§17.1741)


def test_a_line_without_a_secret_is_not_judged():
    assert _judge('ssh root@"$IP" hostname\n') == []


def test_frame_run_carries_the_refusal_through_the_shared_set():
    out = sr.secret_command_line_refusals(['SSHPASS="$MASS_PASSWORD" sshpass -e ssh root@"$HOST" true'], [], [],
                                          POLICY, ENV, None, INV)
    assert len(out) == 1 and sr.UNRESOLVED_LOGIN_TARGET in out[0]["why"]
    assert sr.UNRESOLVED_LOGIN_TARGET in sr._SHAPE_REFUSALS


def _template_shape(gid: str, record_write: str) -> str:
    from app.modules.runbook_templates import WAIT_FOR_ADDRESS
    return (f"GID={gid}\nIPFILE=/tmp/in_vm_{gid}.ip\n" + WAIT_FOR_ADDRESS + "\n"
            'IP="$(cat "$IPFILE" 2>/dev/null || true)"\n'
            'MAC="$(qm config "$GID" | sed -n \'s/^net0: [a-z0-9]*=\\([0-9A-Fa-f:]*\\).*/\\1/p\' | head -n 1 || true)"\n'
            'IP="$(wait_for_address "$MAC" || true)"\n'
            + LOGIN + record_write)


def test_the_engines_own_template_resolves_through_its_function_and_its_record():
    """The reach-VM template: `wait_for_address` (a function the text defines) sweeps for the MAC `qm config $GID`
    holds, and the address is kept in a file only that variable is written into."""
    assert _judge(_template_shape("140", "printf '%s\\n' \"$IP\" > \"$IPFILE\"\n")) == []
    # a record file something ELSE writes into is a second, unjudged source
    assert _judge(_template_shape("140", 'echo "$TARGET" > "$IPFILE"\n'))
    # a guest this host does not list
    assert _judge(_template_shape("177", "printf '%s\\n' \"$IP\" > \"$IPFILE\"\n"))
    # the listing unread: the hypervisor's own config is the record of the guest's MAC
    files = [{"path": "/tmp/k.sh", "content": _template_shape("177", "printf '%s\\n' \"$IP\" > \"$IPFILE\"\n")}]
    assert sr.a_secret_sent_to_an_unconfirmed_machine(["bash /tmp/k.sh"], POLICY, ENV, inventory=None, files=files) == []


def test_a_literal_mac_assigned_to_a_variable_counts_only_when_the_ledger_holds_it():
    held = 'MAC="BC:24:11:AA:BB:CC"\nIP=$(ip neigh show | grep -i "$MAC" | awk \'{print $1}\')\n' + LOGIN
    assert _judge(held) == []
    assert _judge(held.replace("BC:24:11:AA:BB:CC", "BC:24:11:00:00:01"))
