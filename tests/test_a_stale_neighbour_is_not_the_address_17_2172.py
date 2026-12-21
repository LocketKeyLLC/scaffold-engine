"""§17.2172 — several IPv4 `ip neigh` entries for one MAC: the current one is the guest's address, not the first.

A guest that moved leaves its old entry STALE: VM 106 listed `192.168.50.106 … STALE` before `192.168.50.44 …
REACHABLE`, and first-wins made .106 its address.
"""
from app.modules import assist_guest_reach as gr
from app.modules import machine_truth as mt

MAC = "bc:24:11:00:00:6a"
QM = f"net0: virtio={MAC.upper()},bridge=vmbr0\n"
INV = {"vms": [{"vmid": 106, "status": "running", "name": "palworld-server"}]}
STALE_FIRST = (f"fe80::be24:11ff:fe00:6a dev vmbr0 lladdr {MAC} STALE\n"
               f"192.168.50.106 dev vmbr0 lladdr {MAC} STALE\n"
               f"192.168.50.44 dev vmbr0 lladdr {MAC} REACHABLE\n"
               "192.168.50.1 dev vmbr0 lladdr aa:bb:cc:dd:ee:ff REACHABLE\n")


def test_the_reachable_entry_wins_over_an_earlier_stale_one():
    t = mt.truth_from_texts("106", inventory=INV, qm_config=QM, neigh=STALE_FIRST)
    assert t.address == "192.168.50.44"


def test_two_stale_addresses_are_unknown():
    neigh = f"192.168.50.106 dev vmbr0 lladdr {MAC} STALE\n192.168.50.44 dev vmbr0 lladdr {MAC} STALE\n"
    t = mt.truth_from_texts("106", inventory=INV, qm_config=QM, neigh=neigh)
    assert t.address is None and "none is current" in t.reads["ip neigh"]


def test_a_lone_stale_entry_is_still_read():
    t = mt.truth_from_texts("106", inventory=INV, qm_config=QM, neigh=f"192.168.50.44 dev vmbr0 lladdr {MAC} STALE\n")
    assert t.address == "192.168.50.44"


def test_pick_neigh_v4():
    assert mt.pick_neigh_v4([]) == ""
    assert mt.pick_neigh_v4(["10.0.0.1 dev x lladdr m DELAY", "10.0.0.2 dev x lladdr m FAILED"]).startswith("10.0.0.1 ")
    assert mt.pick_neigh_v4(["10.0.0.1 dev x lladdr m REACHABLE", "10.0.0.2 dev x lladdr m PERMANENT"]) == ""


def test_guest_reach_judges_on_the_current_entry_too():
    guest = {"id": "106", "kind": "vm", "mac": MAC, "name": "palworld-server"}
    out = {"status": "status: running", "agent": "No QEMU guest agent configured",
           "neigh": "\n".join(ln for ln in STALE_FIRST.splitlines() if MAC in ln), "fdb": "", "ping": "", "port": "rc=1"}
    v = gr.judge(guest, "192.168.50.106", out)
    assert v["class"] == "ip_differs" and v["found_ip"] == "192.168.50.44"
