"""§17.1083 — the system map, the parser repairs, and the query tokenizer.

Every input here is the SHAPE the live session (613dd1df, 2026-09-17) held:
the state-check probe script that contaminated CT 101, the `pct list` /
`qm list` tables the engine never kept, the `ip -4 addr` paste the prose
distiller dropped, the fact that called VM 110's MAC "the Proxmox host", and
the goal line whose hostname became the search phrase "org times".
"""
from __future__ import annotations

import re

from app.modules import assist_inventory as inv
from app.modules.assist_state import merge_system_state, parse_system_state, render_system_state

PROBE_PASTE = """root@pve:~# echo "== S:T11 =="
pct config 101 | grep -E '^mp0'; pct exec 101 -- sh -c 'mountpoint -q /media && echo ok'
echo "== S:T22 =="
qm config 106
== S:T1 ==
---
      VMID NAME                 STATUS     MEM(MB)    BOOTDISK(GB) PID
       106 palworld-server      running    8192             100.00 287136
       110 ai-vm                running    16384            100.00 450514
---
VMID       Status     Lock         Name
101        running                 jellyfin
111        running                 control-panel
120        running                 caddy-proxy
---
== S:T11 ==
mp0: /oasis/media,mp=/media,ro=1
== S:T22 ==
bios: seabios
boot: order=scsi0;ide2
name: palworld-server
net0: virtio=BC:24:11:E8:9F:7A,bridge=vmbr0
scsi0: local-lvm:vm-106-disk-0,size=100G
root@pve:~# """

CONFIG_120 = """root@pve:~# pct config 120
arch: amd64
hostname: caddy-proxy
memory: 512
net0: name=eth0,bridge=vmbr0,firewall=0,hwaddr=BC:24:11:AC:C9:06,type=veth
rootfs: local-lvm:vm-120-disk-0,size=4G
root@pve:~# """

CONFIG_110 = """root@pve:~# qm config 110
name: ai-vm
net0: virtio=BC:24:11:B4:AF:15,bridge=vmbr0
scsi0: local-lvm:vm-110-disk-0,size=100G
root@pve:~# """

IPADDR_120 = """root@pve:~# pct exec 120 -- ip -4 addr show eth0 | grep inet
    inet 192.168.50.26/24 brd 192.168.50.255 scope global eth0
root@pve:~# """


def test_probe_script_echo_is_refused_and_lists_are_harvested():
    st = parse_system_state(PROBE_PASTE)
    assert "101" in st and st["101"]["source"] == "pct list"          # not the contaminated config
    assert st["101"]["attrs"] == {"hostname": "jellyfin", "status": "running", "_listed_name": "jellyfin"} and st["101"]["devices"] == {}
    assert st["106"]["attrs"]["name"] == "palworld-server" and st["106"]["kind"] == "vm"
    assert st["120"]["attrs"] == {"hostname": "caddy-proxy", "status": "running", "_listed_name": "caddy-proxy"}
    assert set(st) == {"101", "106", "110", "111", "120"}


def test_multi_command_line_with_config_last_is_still_an_echo():
    st = parse_system_state(CONFIG_120 + "\nroot@pve:~# pct status 120; pct config 120 | grep hostname\nhostname: caddy-proxy\nroot@pve:~# ")
    assert st["120"]["attrs"]["hostname"] == "caddy-proxy"
    # a key repeating means a second resource's output — the first record stops there
    two = "root@pve:~# pct config 111\narch: amd64\nhostname: control-panel\narch: amd64\nhostname: other\nroot@pve:~# "
    assert parse_system_state(two)["111"]["attrs"]["hostname"] == "control-panel"


def test_foreign_disk_refuses_the_record():
    bad = "root@pve:~# pct config 101\nhostname: jellyfin\nrootfs: local-lvm:vm-105-disk-0,size=8G\nroot@pve:~# "
    assert parse_system_state(bad) == {}


def test_ip_addr_paste_becomes_structure_and_merges_into_the_config_record():
    st = merge_system_state(parse_system_state(CONFIG_120), parse_system_state(IPADDR_120))
    assert st["120"]["attrs"]["ip"] == "192.168.50.26" and st["120"]["attrs"]["hostname"] == "caddy-proxy"
    assert "net0" in st["120"]["devices"]                                # the config read survived
    # the other order too: a config read over an ip-addr record keeps the ip
    st2 = merge_system_state(parse_system_state(IPADDR_120), parse_system_state(CONFIG_120))
    assert st2["120"]["attrs"]["ip"] == "192.168.50.26" and st2["120"]["devices"]
    host = parse_system_state("root@pve:~# cat /etc/network/interfaces | grep -A3 vmbr0\nauto vmbr0\niface vmbr0 inet static\n    address 192.168.50.156/24\n    gateway 192.168.50.1\nroot@pve:~# ")
    assert host["host"]["attrs"]["ip"] == "192.168.50.156"
    assert "host" not in render_system_state(host)                       # the map renders the host, not this block


def _env():
    state = {}
    for paste in (PROBE_PASTE, CONFIG_120, CONFIG_110, IPADDR_120):
        state = merge_system_state(state, parse_system_state(paste))
    return {
        "system_state": state,
        "substitutions": {"JELLYFIN_IP": "192.168.50.20", "PROWLARR_IP": "192.168.50.21"},
        "facts": [
            "Proxmox host vmbr0 is configured static 192.168.50.156/24, gateway 192.168.50.1, bridge-ports nic3.",
            "Container listeners: CT 101 on 0.0.0.0:8096, CT 111 on *:3001, CT 120 on *:443 and *:80; CT 105 has no listener.",
            "The ACME challenge for homelab-demo.duckdns.org fails with 'Timeout during connect' against 198.51.100.7.",
            "Spectrum router (SAX1V1K) WAN IPv4 is 198.51.100.7.",
            "VM 106 (palworld-server) status is stopped; VM 110 (ai-vm) status is running.",
            "The Proxmox host with MAC prefix b4:af:15 has IP address 192.168.50.129.",
            "No vm-100 LVs exist, confirming VM 100 is fully removed.",
            "From the Proxmox host, curl returns HTTP 302 for 192.168.50.20:8096 and 404 for 192.168.50.25:3001.",
            "On the Proxmox host, 'ip neigh | grep 192.168.50.26' returns no entry.",
        ],
    }


def test_map_joins_id_name_ip_mac_ports_and_status():
    sm = inv.build_system_map(_env())
    m = sm["machines"]
    assert m["120"]["name"] == "caddy-proxy" and list(m["120"]["ips"]) == ["192.168.50.26"]
    assert m["120"]["macs"] == ["BC:24:11:AC:C9:06"] and m["120"]["ports"] == ["80", "443"]
    assert m["101"]["name"] == "jellyfin" and list(m["101"]["ips"]) == ["192.168.50.20"]     # pinned by name
    assert m["106"]["status"] == "stopped" and m["110"]["status"] == "running"                # clause-wise, the later fact wins
    assert "100" not in m and sm["gone"] == ["100"]
    # a curl target / neighbour lookup never becomes a machine's address
    assert list(sm["host"]["ips"]) == ["192.168.50.156", "192.168.50.129"]
    assert "192.168.50.25" not in sm["host"]["ips"] and "192.168.50.26" not in sm["host"]["ips"]


def test_map_names_the_entry_point_and_the_ingress_path():
    sm = inv.build_system_map(_env())
    assert sm["ingress"] == {"domain": "homelab-demo.duckdns.org", "wan": "198.51.100.7",
                             "entry_id": "120", "entry_ip": "192.168.50.26", "upstreams": {}}
    text = inv.render_system_map(_env())
    assert "router port-forward TCP 80,443 → 192.168.50.26 = CT 120 (caddy-proxy), MAC BC:24:11:AC:C9:06" in text
    assert "Never forward 22 or 8006" in text


def test_map_flags_the_host_ip_conflict_and_resolves_the_mac_fragment():
    sm = inv.build_system_map(_env())
    kinds = [c["kind"] for c in sm["conflicts"]]
    assert "host_ip" in kinds and "mac_owner" in kinds
    host_c = next(c for c in sm["conflicts"] if c["kind"] == "host_ip")
    assert host_c["resolutions"] == [{"fragment": "b4:af:15", "id": "110", "name": "ai-vm"}]
    text = inv.render_system_map(_env())
    assert "recorded at 192.168.50.156" in text and "AND 192.168.50.129" in text
    assert "b4:af:15 in that fact belongs to VM 110 (ai-vm), not to the host" in text
    assert inv.resolve_mac_fragments("An the Proxmox b4:af:15's ip is 192.168.50.129", _env()) == [
        {"fragment": "b4:af:15", "id": "110", "name": "ai-vm", "kind": "vm"}]
    assert inv.resolve_mac_fragments("nothing here", _env()) == []


def test_map_is_the_first_thing_after_the_pins_in_the_environment_block():
    from app.modules.assist_render import render_environment_block
    block = render_environment_block(_env())
    assert block.index("### SYSTEM MAP") < block.index("### Known facts about the operator's system")
    assert block.index("- JELLYFIN_IP = 192.168.50.20") < block.index("### SYSTEM MAP")
    assert render_system_state({}) == "" and inv.render_system_map({}) == ""
    assert inv.render_system_map({"facts": ["nothing about machines"]}) == ""


def test_goal_keywords_never_carry_hostnames_ips_or_urls():
    from app.modules.assist_research_lib import _goal_keywords
    kws = _goal_keywords("External HTTPS to https://homelab-demo.duckdns.org times out from cellular; host at 192.168.50.26", 6)
    assert "org times" not in kws and not any("duckdns" in k or "192.168" in k for k in kws)
    assert "times out" in kws


def test_map_reaches_both_injection_paths(monkeypatch):
    """§17.751's lesson, again: two renderers, one edit. The live engine runs
    the unified path (ASSIST_UMEM_INJECT=true); the map must lead the state
    tier there AND in the legacy block."""
    from app.config import settings
    from app.modules.assist_render import _render_memory_or_legacy, render_session_memory
    env = _env()
    uni = render_session_memory(env, None, budget=20000)
    assert "### SYSTEM MAP" in uni and uni.index("### SYSTEM MAP") < uni.index("CONFIRMED resource CONFIGURATION")
    assert "192.168.50.26 = CT 120 (caddy-proxy)" in uni
    monkeypatch.setattr(settings, "assist_unified_memory_enabled", False)
    legacy = "\n\n".join(_render_memory_or_legacy(env, None))
    assert "### SYSTEM MAP" in legacy
    monkeypatch.setattr(settings, "assist_unified_memory_enabled", True)
    monkeypatch.setattr(settings, "assist_umem_inject", True)
    assert "### SYSTEM MAP" in "\n\n".join(_render_memory_or_legacy(env, None))


# ── §17.1083b — the ingress gate ────────────────────────────────────────────

LIVE_2743 = ("You need to pick the device whose MAC matches your Palworld server.\n\n## Find your server's MAC\n"
             "1. On the Proxmox host run `qm config 106 | grep net0`.\n2. If VM 106 isn't the right device, run `ip neigh | grep 192.168.50.26`.\n"
             "## Select it in the Spectrum app\n1. Under **Port Forwarding**, find the device whose MAC matches.\n"
             "2. Tap that device, then continue adding your port assignment (e.g., UDP 8211 for Palworld).\n"
             "3. Set a **DHCP reservation** for that MAC so it always gets 192.168.50.26.")
LIVE_2762 = ("1. **Reserve the Proxmox host's IP first** — find your Proxmox host (MAC `b4:af:15`, IP `192.168.50.129`) and toggle **Reserved IP**.\n"
             "2. **Add the port assignment** — for the Proxmox web interface use External port: `8006`, Internal port: `8006`, Protocol: `TCP`.\n"
             "For SSH, add a second assignment: External port: `22`, Internal port: `22`.")
GOOD = ("The device to forward to is CT 120 (caddy-proxy) at 192.168.50.26, MAC BC:24:11:AC:C9:06. In the Spectrum app "
        "find that MAC under Port Forwarding & IP Reservations, reserve 192.168.50.26 for it, then add TCP 80 and TCP 443.")
GAME = "At the Palworld step: forward UDP 8211 to VM 106 (palworld-server). Add a port assignment for UDP 8211 in the Spectrum app."


def test_ingress_gate_hits_the_two_live_answers_and_passes_the_right_ones():
    sm = inv.build_system_map(_env())
    assert inv.ingress_issues(LIVE_2743, sm) == [{"kind": "wrong_machine", "id": "106", "name": "palworld-server"}]
    kinds = sorted(i["port"] for i in inv.ingress_issues(LIVE_2762, sm) if i["kind"] == "mgmt_port")
    assert kinds == ["22", "8006"]
    assert inv.ingress_issues(GOOD, sm) == []
    assert inv.ingress_issues(GAME, sm) == []                       # a game-server forward at its own step is fine
    assert inv.ingress_issues("nothing about the network", sm) == []
    assert inv.ingress_issues(LIVE_2743, None) == [] and inv.ingress_issues(LIVE_2743, {"ingress": {}, "machines": {}}) == []
    notice = inv.ingress_notice(inv.ingress_issues(LIVE_2743, sm), sm)
    assert "CT 120 (caddy-proxy) at 192.168.50.26, MAC BC:24:11:AC:C9:06, TCP ports 80 and 443" in notice and "NOT VM 106 (palworld-server)" in notice
    foot = inv.ingress_footer(inv.ingress_issues(LIVE_2762, sm), sm)
    assert "Wrong target" in foot and "forwards management port 8006" in foot and "CT 120 (caddy-proxy)" in foot


import pytest


@pytest.mark.asyncio
async def test_verify_answer_regenerates_on_an_ingress_violation_then_annotates(monkeypatch):
    from app.config import settings
    from app.modules import assist_evidence as ev
    monkeypatch.setattr(settings, "assist_answer_verification_enabled", True)
    monkeypatch.setattr(settings, "assist_answer_verification_regenerate", True)
    sm = inv.build_system_map(_env())
    seen = {}
    async def regen_good(notice):
        seen["notice"] = notice; return GOOD
    out, rep = await ev.verify_answer(LIVE_2743, sources=[], corpus=LIVE_2743 + GOOD, node_key="T37", label="assist_research",
                                      regenerate=regen_good, topology=sm)
    assert "INGRESS NOTICE" in seen["notice"] and "NOT VM 106" in seen["notice"]
    assert out.startswith("The device to forward to is CT 120") and rep["regenerated"] is True and rep["ingress"] == []
    async def regen_bad(notice):
        return LIVE_2762
    out2, rep2 = await ev.verify_answer(LIVE_2743, sources=[], corpus=LIVE_2743 + LIVE_2762, node_key="T37", label="assist_research",
                                        regenerate=regen_bad, topology=sm)
    assert rep2["regenerated"] is False and "⚠️ **Wrong target**" in out2 and "VM 106 (palworld-server)" in out2
    # no topology → the gate is inert and nothing else changes
    out3, rep3 = await ev.verify_answer(GOOD, sources=[], corpus=GOOD, node_key="T37", label="x", regenerate=None, topology=None)
    assert rep3["ingress"] == [] and "Wrong target" not in out3


def test_every_verify_answer_call_site_passes_the_topology():
    import pathlib, re
    root = pathlib.Path(inv.__file__).resolve().parents[2]
    for f in ("assist_guide.py", "assist_research_lib.py", "assist_agent.py"):
        src = (root / "app" / "modules" / f).read_text(encoding="utf-8")
        calls = len(re.findall(r"await (?:assist_guide\.)?(?:verify_answer|research_one)\(", src))
        assert calls == src.count("topology="), f


# ── §17.1084 — invariants at every write; facts reconciled before they are stored ──

from app.modules.assist_state import reconcile_system_state

CORRUPT_101 = {"kind": "ct", "source": "pct config 101",
               "attrs": {"hostname": "prowlarr", "name": "palworld-server", "bios": "seabios",
                         "rootfs": "local-lvm:vm-105-disk-0,size=8G", "_listed_name": "jellyfin"},
               "devices": {"net0": "virtio=BC:24:11:E8:9F:7A,bridge=vmbr0", "scsi0": "local-lvm:vm-106-disk-0,size=100G",
                           "unused0": "oasis:vm-110-disk-1"}}
VM_106 = {"kind": "vm", "source": "qm config 106", "attrs": {"name": "palworld-server"},
          "devices": {"net0": "virtio=BC:24:11:E8:9F:7A,bridge=vmbr0", "scsi0": "local-lvm:vm-106-disk-0,size=100G"}}


def test_the_live_corrupted_record_cannot_be_stored_whatever_produced_it():
    clean, repairs = reconcile_system_state({"101": CORRUPT_101, "106": VM_106})
    assert clean["101"] == {"kind": "ct", "source": "pct config 101", "attrs": {"hostname": "jellyfin", "_listed_name": "jellyfin"}, "devices": {}}
    assert clean["106"]["devices"]["net0"] == "virtio=BC:24:11:E8:9F:7A,bridge=vmbr0"       # the real owner keeps its MAC
    assert {r["kind"] for r in repairs} == {"foreign_disk", "name_mismatch", "wrong_kind_key", "wrong_kind_net"}
    again, more = reconcile_system_state(clean)
    assert again == clean and more == []                                               # idempotent
    # merge and parse both pass through it
    assert merge_system_state({"106": VM_106}, {"101": CORRUPT_101})["101"]["devices"] == {}
    assert "scsi0" not in parse_system_state("root@pve:~# pct config 101\nhostname: jellyfin\nscsi0: local-lvm:vm-106-disk-0\nroot@pve:~# ").get("101", {}).get("devices", {})


def test_a_shared_mac_between_two_config_reads_of_the_right_form_drops_both():
    a = {"kind": "vm", "source": "qm config 106", "attrs": {"name": "a"}, "devices": {"net0": "virtio=AA:BB:CC:DD:EE:01,bridge=vmbr0"}}
    b = {"kind": "vm", "source": "qm config 107", "attrs": {"name": "b"}, "devices": {"net0": "virtio=AA:BB:CC:DD:EE:01,bridge=vmbr0"}}
    clean, repairs = reconcile_system_state({"106": a, "107": b})
    assert clean["106"]["devices"] == {} and clean["107"]["devices"] == {}
    assert all(r["kind"] == "shared_mac" and r["kept_on"] is None for r in repairs)


def test_invariants_hold_for_any_table():
    """Property: whatever records go in, the table that comes out has unique
    MACs, disks that name their owner, no field of the other kind's form, and
    a second pass changes nothing."""
    import random
    rnd = random.Random(1083)
    kinds = ["ct", "vm"]
    for _ in range(300):
        ids = [str(rnd.randint(100, 130)) for _ in range(rnd.randint(1, 6))]
        table = {}
        for rid in ids:
            kind = rnd.choice(kinds)
            mac = f"BC:24:11:{rnd.randint(0,255):02X}:{rnd.randint(0,255):02X}:{rnd.choice(['01','02','03']):s}"
            form = rnd.choice(["virtio=", "name=eth0,hwaddr="])
            disk_owner = rnd.choice(ids + [rid, rid])
            table[rid] = {"kind": kind, "source": rnd.choice([f"pct config {rid}", f"qm config {rid}", "pct list", "x"]),
                          "attrs": {k: "v" for k in rnd.sample(["hostname", "name", "bios", "arch", "memory", "status", "ip"], rnd.randint(0, 4))}
                                   | ({"_listed_name": "listed"} if rnd.random() < 0.3 else {}),
                          "devices": {"net0": f"{form}{mac},bridge=vmbr0", "scsi0": f"local-lvm:vm-{disk_owner}-disk-0"}}
        clean, _ = reconcile_system_state(table)
        macs = [m for rec in clean.values() for v in rec["devices"].values() for m in inv._MAC_RE.findall(str(v))]
        assert len(macs) == len(set(m.upper() for m in macs)), "a MAC on two machines"
        for rid, rec in clean.items():
            for v in list(rec["devices"].values()) + list(rec["attrs"].values()):
                m = re.search(r"\bvm-(\d+)-", str(v))
                assert m is None or m.group(1) == rid, "a foreign disk survived"
            if rec["kind"] == "ct":
                assert not ({"name", "bios"} & set(rec["attrs"])) and not any(str(v).startswith("virtio=") for v in rec["devices"].values())
            if rec["kind"] == "vm":
                assert not ({"hostname", "arch"} & set(rec["attrs"])) and not any("hwaddr=" in str(v) for v in rec["devices"].values())
            if rec["attrs"].get("_listed_name"):
                assert (rec["attrs"].get("hostname") or rec["attrs"].get("name")) == rec["attrs"]["_listed_name"]
        again, more = reconcile_system_state(clean)
        assert again == clean and more == []


def test_a_fact_is_reconciled_against_the_records_before_it_is_stored():
    env = _env()
    fact = "The Proxmox host with MAC prefix b4:af:15 has IP address 192.168.50.129."
    stored, update = inv.reconcile_fact(fact, env)
    # §17.1480 — the reading LEADS, the operator's words are kept in quotes (T38 read the first clause as fact)
    assert stored == ("VM 110 (ai-vm) (MAC b4:af:15) is at 192.168.50.129 — not the Proxmox host. The operator's words: "
                      "\"The Proxmox host with MAC prefix b4:af:15 has IP address 192.168.50.129\" "
                      "[engine: MAC b4:af:15 is VM 110 (ai-vm) per its config, not the Proxmox host; so 192.168.50.129 is VM 110 (ai-vm)'s address].")
    assert update == {"110": {"kind": "vm", "attrs": {"ip": "192.168.50.129"}, "devices": {}, "source": "fact reconciled (b4:af:15)"}}
    # consistent facts pass untouched; an address they state still becomes structure
    assert inv.reconcile_fact("VM 110 (ai-vm) net0 MAC BC:24:11:B4:AF:15 is at 192.168.50.129", env) == (
        "VM 110 (ai-vm) net0 MAC BC:24:11:B4:AF:15 is at 192.168.50.129",
        {"110": {"kind": "vm", "attrs": {"ip": "192.168.50.129"}, "devices": {}, "source": "fact reconciled (BC:24:11:B4:AF)"}})
    assert inv.reconcile_fact("Operator completed port forwarding for the Proxmox host.", env) == ("Operator completed port forwarding for the Proxmox host.", None)
    assert inv.reconcile_fact("anything", {}) == ("anything", None)


def test_set_environment_routes_new_facts_through_reconcile():
    import pathlib
    src = (pathlib.Path(inv.__file__).resolve().parents[0] / "assist_environment.py").read_text(encoding="utf-8")
    block = src[src.index("    if facts:"):src.index("        # Cap: keep the most recent")]
    assert 'run_gate("fact_reconcile", reconcile_fact, t, current' in block and "merge_system_state" in block and "assist_fact_reconciled" in block


def test_a_reconciled_fact_no_longer_binds_the_host():
    env = _env()
    env["facts"] = [inv.reconcile_fact(f, env)[0] for f in env["facts"]]
    sm = inv.build_system_map(env)
    assert list(sm["host"]["ips"]) == ["192.168.50.156"]
    assert not [c for c in sm["conflicts"] if c["kind"] in ("host_ip", "mac_owner")]


def test_a_pin_that_disagrees_with_observed_output_is_a_conflict_not_a_second_address():
    env = _env()
    env["substitutions"]["CADDY_PROXY_IP"] = "192.168.50.30"      # typed pin vs the observed .26
    env["substitutions"]["PVE_IP"] = "192.168.50.200"              # typed pin vs the observed .156 (interfaces)
    env["system_state"]["host"] = {"kind": "host", "attrs": {"ip": "192.168.50.156"}, "devices": {}, "source": "ip addr / interfaces"}
    sm = inv.build_system_map(env)
    assert list(sm["machines"]["120"]["ips"]) == ["192.168.50.26"]
    pc = [c for c in sm["conflicts"] if c["kind"] == "pin_vs_observed"]
    assert {(c["id"], c["pinned"], c["observed"]) for c in pc} == {("120", "192.168.50.30", "192.168.50.26"), ("host", "192.168.50.200", "192.168.50.156")}
    text = inv.render_system_map(env)
    assert "pinned value says caddy-proxy is 192.168.50.30 but its own `ip addr` output says 192.168.50.26" in text


# ── §17.1086 — the problem-class query, addressing in the map, focus-aware ingress gate ──

def test_class_query_strips_the_operators_specifics_and_keeps_the_vendor():
    from app.modules.assist_evidence import class_query, derive_need, _vendor_words
    notes = [{"text": "[decision] Operator has decided to rebuild VM 106"},
             {"text": "Router is a Spectrum SAX1V1K (ES2251) gateway; port forwarding is in the My Spectrum app"},
             {"text": "Media VLAN 20 uses 10.10.20.0/24 on the Netgear switch"}]
    assert [_vendor_words(n["text"]) for n in notes] == [[], ["Spectrum"], ["Netgear"]]     # not "Decision", not "VLAN"
    q = ("i was able to do the port forwarding for the proxmox. however the container doesn't appear to be able to "
         "reserve ip addrress which is needed to do port forwardingg. You should reseaarch how to fix this.")
    need = derive_need(q, operator_notes=notes, goal_terms="OPEN: control-panel HTTP returns 404 on container 111\nOPEN: caddy internal HTTPS check returns 000\nOPEN: Spectrum router cannot reserve an IP for the Caddy container, so port forwarding for it is blocked", assume_question=True)
    assert need.goal_terms and all("control" not in t and "http" not in t for t in need.goal_terms), need.goal_terms   # only the sharing line's words
    cq = class_query(need, q, operator_notes=notes)
    assert cq.startswith("Spectrum ") and "SAX1V1K" not in cq and "ES2251" not in cq
    assert "port forwarding" in cq and "reserve" in cq and "able" not in cq.split() and "how" not in cq.split()
    # nothing local: no ids, ips, hostnames, macs
    q2 = "in the spectrum app, under port forwarding i don't see 192.168.50.26 for CT 120 (caddy-proxy) MAC BC:24:11:AC:C9:06"
    cq2 = class_query(derive_need(q2, operator_notes=notes, assume_question=True), q2, operator_notes=notes, local_names=["caddy-proxy", "jellyfin"])
    assert "192.168" not in cq2 and "120" not in cq2 and "bc:24" not in cq2.lower() and "caddy-proxy" not in cq2
    assert class_query(derive_need("pm2: command not found", operator_notes=notes, assume_question=True), "pm2: command not found", operator_notes=notes) == ""


def test_addressing_mode_is_parsed_from_create_set_echoes_and_rendered():
    create = ("root@pve:~# pct create 120 local:vztmpl/debian-12-standard_12.12-1_amd64.tar.zst --hostname caddy-proxy "
              "--net0 name=eth0,bridge=vmbr0,ip=192.168.50.26/24,gw=192.168.50.1 --ostype debian\n  Logical volume \"vm-120-disk-0\" created.\nroot@pve:~# ")
    st = merge_system_state(parse_system_state(CONFIG_120), parse_system_state(create))
    assert "hwaddr=BC:24:11:AC:C9:06" in st["120"]["devices"]["net0"] and "ip=192.168.50.26/24" in st["120"]["devices"]["net0"]
    env = _env(); env["system_state"] = merge_system_state(env["system_state"], parse_system_state(create))
    text = inv.render_system_map(env)
    assert "addressing: static 192.168.50.26/24 (set in Proxmox — the router never leases to it)" in text
    assert "ENTRY POINT ADDRESSING: static" in text and "must lease once (then reserve)" in text
    dhcp = merge_system_state(st, parse_system_state("root@pve:~# pct set 120 -net0 name=eth0,bridge=vmbr0,ip=dhcp\nroot@pve:~# "))
    assert "ip=dhcp" in dhcp["120"]["devices"]["net0"] and "hwaddr=" in dhcp["120"]["devices"]["net0"]
    env["system_state"] = dhcp
    assert "ENTRY POINT ADDRESSING" not in inv.render_system_map(env) and "addressing: dhcp" in inv.render_system_map(env)


def test_ingress_gate_uses_the_turns_focus():
    sm = inv.build_system_map(_env())
    draft = ("In the Proxmox web UI, select the container you want to port forward (e.g., 101 (Jellyfin)). "
             "Change Static to DHCP, reserve the IP in the Spectrum router, then point the port forward at the container.")
    assert inv.ingress_issues(draft, sm) == []                                          # the draft alone never names the entry
    focus = "the container can't reserve an IP\nNEXT: Give the Caddy container a fixed IP so the router can forward ports 80/443 to it"
    assert inv.ingress_issues(draft, sm, focus=focus) == [{"kind": "wrong_machine", "id": "101", "name": "jellyfin"}]
    assert inv.ingress_issues(GAME, sm, focus="At the Palworld step: open UDP 8211 for VM 106") == []


# ── §17.1087 — a screen paste must yield a surface fact ──

def test_screen_paste_detector_and_surface_fact_check():
    from app.modules.assist_screens import looks_like_screen_paste, surface_fact_present
    screen = "Spectrum Logo\nYour Spectrum Router Info\nDownload the My Spectrum app to manage your WiFi Network settings, such as:\n\n    Customize your network name and password.\n    Manage devices connected to your network.\n    Change advanced settings like DNS, port forwarding and more.\n\nInternet Status\nConnected\nIPv4\n198.51.100.7\nModel\nSAX1V1K\n"
    assert looks_like_screen_paste(screen)
    assert not looks_like_screen_paste("root@pve:~# pct exec 120 -- ip -4 addr show eth0 | grep inet\n    inet 192.168.50.26/24 brd 192.168.50.255 scope global eth0\nroot@pve:~# \n" * 3)
    assert not looks_like_screen_paste("i was able to do the port forwarding. however the container cannot reserve an ip address.")
    assert not looks_like_screen_paste("one\ntwo\nthree")                     # too short to be a screen
    assert surface_fact_present("The router page at 192.168.50.1 shows status only; port forwarding is changed in the My Spectrum app.")
    assert not surface_fact_present("Spectrum router (SAX1V1K) WAN IPv4 is 198.51.100.7.")
    import pathlib
    src = (pathlib.Path(inv.__file__).resolve().parents[0] / "assist_memory.py").read_text(encoding="utf-8")
    block = src[src.index("§17.1087 — a SCREEN paste must yield"):src.index("assist_surface_fact_pass_failed")]
    assert 'run_gate("surface_fact", looks_like_screen_paste' in block and "surface_pass=True" in block
    guide = (pathlib.Path(inv.__file__).resolve().parents[0] / "assist_guide.py").read_text(encoding="utf-8")
    assert "record as facts WHAT THAT SURFACE OFFERS" in guide and "_SURFACE_PASS_SUFFIX if surface_pass" in guide


# ── §17.1088 — the class query on a NON-hardware job: products from the session's own facts ──

def test_dominant_products_and_class_query_on_a_business_job():
    from app.modules.assist_evidence import class_query, derive_need, dominant_products
    env = {"facts": ["QuickBooks Online plan is Simple Start.", "Automated sales tax is on in QuickBooks Online.",
                     "To add or edit tax agencies in QuickBooks Online, use the Taxes center.",
                     "Recurring transactions are not available on the Simple Start plan; upgrading to Essentials is required.",
                     "The operator is viewing the QuickBooks Online Account and settings page."]}
    assert dominant_products(env) == ["QuickBooks Online", "Simple Start"]
    q = "the recurring invoices option is greyed out on my plan. how do people handle three monthly client invoices without upgrading? is there a workaround or do I have to pay for Essentials?"
    cq = class_query(derive_need(q, assume_question=True), q, products=dominant_products(env))
    assert cq.startswith("QuickBooks Online") and "greyed out" in cq and "recurring invoices" in cq
    assert len(cq.split()) == len({t.lower() for t in cq.split()})            # no duplicated tokens
    # a hardware job still gets its vendor from the notes/facts, and nothing generic is a "product"
    env2 = {"facts": ["Spectrum router (SAX1V1K) WAN IPv4 is 198.51.100.7.", "In the Spectrum app the operator does not see 192.168.50.26.",
                      "VM 106 (palworld-server) status is stopped; VM 110 (ai-vm) status is running.", "The Proxmox host is at 192.168.50.156."]}
    assert dominant_products(env2) == ["Spectrum"]
    assert dominant_products({}) == [] and dominant_products({"facts": ["one mention of Netgear only"]}) == []


# ── §17.1089 — a fact that blocks a pending step triggers the re-plan judgment ──

def test_blocking_facts_pick_the_steps_they_invalidate_and_skip_status_facts():
    from app.modules.assist_plan_facts import blocking_candidates
    pending = [{"node_key": "T1", "title": "Verify QuickBooks plan capabilities"}, {"node_key": "T6", "title": "Create invoice template"},
               {"node_key": "T7", "title": "Set up recurring invoices", "prompt_template": "Schedule three recurring monthly client invoices in QuickBooks Online"},
               {"node_key": "T8", "title": "Configure NY sales-tax settings"}]
    c = blocking_candidates(["Recurring transactions are not available on the Simple Start plan; upgrading to Essentials is required to schedule recurring invoices.",
                             "Automated sales tax is on in QuickBooks Online."], pending)
    assert len(c) == 1 and c[0]["node_keys"][0] == "T7" and "recurring" in c[0]["shared"]
    assert blocking_candidates(["QuickBooks Online plan is Simple Start."], pending) == []          # not blocking-shaped
    assert blocking_candidates(["Recurring transactions are not available."], []) == []              # nothing pending
    hl = [{"node_key": "T37", "title": "Validate secure outside access", "prompt_template": "Confirm the router forwards 80/443 to the Caddy container"}]
    assert blocking_candidates(["CT 120 (caddy-proxy) has a static IP; the router never leases to it, so the app does not list it."], hl)[0]["node_keys"] == ["T37"]
    import pathlib
    src = (pathlib.Path(inv.__file__).resolve().parents[0] / "assist_memory.py").read_text(encoding="utf-8")
    block = src[src.index("§17.1089"):src.index("assist_fact_plan_trigger_failed")]
    assert 'run_gate("fact_plan_trigger", blocking_candidates' in block and 'note_kind="fact"' in block and "assess_note_impact" in block


# ── §17.1091 — the write ledger sees tee/truncate; the prerequisite gate ──

def test_write_ledger_records_the_tee_chunked_rewrite_and_truncate():
    from app.modules.assist_files import parse_file_writes
    reply = ("pct exec 120 -- truncate -s 0 /etc/caddy/Caddyfile\n"
             "pct exec 120 -- tee -a /etc/caddy/Caddyfile > /dev/null <<'EOF'\nhomelab-demo.duckdns.org {\nEOF\n"
             "pct exec 120 -- tee -a /etc/caddy/Caddyfile > /dev/null <<'EOF'\n    reverse_proxy /jellyfin/* 192.168.50.20:8096\nEOF\n"
             "pct exec 120 -- tee -a /etc/caddy/Caddyfile > /dev/null <<'EOF'\n}\nEOF\n")
    w = parse_file_writes(reply)
    r = w["/etc/caddy/Caddyfile"]
    assert r["lines"] == 3 and r["expected"] == len("homelab-demo.duckdns.org {\n    reverse_proxy /jellyfin/* 192.168.50.20:8096\n}\n".encode())
    assert parse_file_writes("pct exec 120 -- truncate -s 0 /etc/caddy/Caddyfile\n")["/etc/caddy/Caddyfile"]["expected"] == 0
    assert parse_file_writes("cat > /tmp/x <<E\nab\nE\ncat >> /tmp/x <<E\ncd\nE\n")["/tmp/x"]["expected"] == 6   # redirect form unchanged


def _ingress_unmet_env():
    return {"system_state": {"120": {"kind": "ct", "attrs": {"hostname": "caddy-proxy"},
                                     "devices": {"net0": "name=eth0,bridge=vmbr0,ip=192.168.50.26/24,hwaddr=BC:24:11:AC:C9:06"}, "source": "pct config 120"}},
            "facts": ["Container listeners: CT 120 on *:443 and *:80.",
                      "The ACME challenge for homelab-demo.duckdns.org fails with 'Timeout during connect (likely firewall problem)' against 198.51.100.7.",
                      "The LXC container (caddy-proxy, CT 120) cannot reserve an IP address on the Spectrum router, which is required to set up port forwarding for it.",
                      "The Caddyfile in LXC 120 validates successfully ('Valid configuration')."]}


def test_prerequisite_gate_catches_config_rewrites_while_the_router_is_unmet():
    env = _ingress_unmet_env()
    pre = inv.ingress_prerequisite(env)
    assert pre["entry_id"] == "120" and pre["config_validated"] is True and pre["evidence"]
    draft = "## Diagnosis\nThe Caddyfile is the wrong size.\n```bash\npct exec 120 -- truncate -s 0 /etc/caddy/Caddyfile\n```\nthen rewrite it."
    iss = inv.prerequisite_issues(draft, env, focus="pct exec 120 -- curl -k https://localhost → tlsv1 alert internal error")
    assert iss and iss[0]["entry_id"] == "120" and iss[0]["config_validated"] is True
    assert "router forwards TCP 80/443 to CT 120" in inv.prerequisite_notice(iss, env)
    assert "Prerequisite not met" in inv.prerequisite_footer(iss)
    # non-hits: directing to the router (no writes), a non-TLS symptom, a write on another machine, prerequisite already met
    assert inv.prerequisite_issues("In the Spectrum app reserve 192.168.50.26 for MAC BC:24:11:AC:C9:06 and add TCP 80/443.", env, focus="tls error") == []
    assert inv.prerequisite_issues(draft, env, focus="disk is full on the container") == []
    assert inv.prerequisite_issues("pct exec 111 -- truncate -s 0 /etc/x", env, focus="https fails") == []
    met = _ingress_unmet_env(); met["facts"].append("Port forwarding is working and HTTPS reachable from outside.")
    assert inv.prerequisite_issues(draft, met, focus="tls error") == []
    assert inv.ingress_prerequisite({"facts": ["all good"]}) is None


def test_a_destroyed_machine_with_an_ip_conflict_does_not_drop_the_map():
    """§17.2479 — the conflict was built before `gone` machines were popped,
    so rendering it raised KeyError and run_gate's default '' removed the
    whole SYSTEM MAP from every prompt for the rest of the session."""
    env = {"system_state": {}, "facts": [
        "VM 106 (palworld-server) is at 10.44.0.6.",
        "CT 130 is at 10.44.0.26.",
        "CT 130 has IP 10.44.0.30.",
        "CT 130 was destroyed.",
    ]}
    sm = inv.build_system_map(env)
    assert "130" not in sm["machines"] and sm["gone"] == ["130"]
    assert [c for c in sm["conflicts"] if c.get("id") == "130"] == []
    text = inv.render_system_map(env)
    assert "106 (palworld-server)" in text and "130" not in text
