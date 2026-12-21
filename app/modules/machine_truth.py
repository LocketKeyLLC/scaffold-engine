"""§17.1289 — machine truth before every hands-on step.

The day of 2026-10-02 produced fourteen engine fixes from one step, and the
set of them says one thing: the engine trusted its own record over the machine.
ADD5 "Install Ubuntu" stayed `done` for two weeks after ADD53 had run
`pvesm free` on that disk; the ADD82 description said "the host has NO way in"
for eleven reasks; `qm list` saying `running` was read as "booted". Every
precondition written that day (§17.1213, §17.1288f/g/l/p) is one instance of a
rule the engine did not have in general:

    before drafting a hands-on step, re-measure the guest the step is about
    and reconcile the plan, the step text and the facts against what it says.

This module is that rule. ``read_guest_truth`` measures one guest with reads
the runner already allows; ``step_needs`` says what the step requires of it;
``contradictions`` is ONE table of judgments (the finished plan step whose
effect the machine does not show, the stale claim in the step's own text);
``reconcile_from_truth`` acts on them through the existing primitives only —
a fact in the ledger, a reopened step (no cascade), a corrected text — and
says what it did. Fail-soft everywhere: an unreadable field is ``None`` and
``None`` contradicts nothing; a blocker is never invented out of blindness.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger("scaffold")

_SUBJECT_RE = re.compile(r"\b(?:VM|CT|LXC|container|guest)\s*(?:#\s*)?(\d{3,5})\b", re.I)
_SSH_RE = re.compile(r"(?<![\w./-])ssh(?![\w-])")
_NET0_LINE_RE = re.compile(r"^net0:\s*(.+)$", re.M)
_MAC_RE = re.compile(r"\b(?:virtio|e1000e?|vmxnet3|rtl8139|hwaddr|macaddr)=([0-9A-Fa-f:]{17})")
_BRIDGE_RE = re.compile(r"\bbridge=(\w+)")
_HOSTNAME_RE = re.compile(r"^hostname:\s*(\S+)", re.M)


def parse_net0(config: str) -> tuple[Optional[str], Optional[str]]:
    """``(mac, bridge)`` from a ``qm config`` OR ``pct config`` net0 line. §17.1301 —
    a VM writes the MAC first (`net0: virtio=BC:…,bridge=vmbr0`); a container
    writes it fourth (`net0: name=eth0,bridge=vmbr0,firewall=1,hwaddr=BC:…`), and
    the regex that wanted it first measured every container as MAC-less."""
    m = _NET0_LINE_RE.search(config or "")
    if not m:
        return None, None
    line = m.group(1)
    mac = _MAC_RE.search(line)
    br = _BRIDGE_RE.search(line)
    return (mac.group(1).lower() if mac else None), (br.group(1) if br else None)
_AGENT_CFG_RE = re.compile(r"^agent:\s*(\d)", re.M)
#: §17.1496 — the §17.1297 definition, shared: this module's greedy copy reopened a guest's finished
#: work when "Install qemu-guest-agent in the Ubuntu VM 106" was recorded done.
from app.modules.runbook_inputs import INSTALL_OS_RE as _INSTALL_OS_RE  # noqa: E402
#: §17.1313 — commands that reach the internet by NAME from inside the guest
_NET_FETCH_RE = re.compile(r"(?<![\w-])(?:apt-get|apt|aptitude|dnf|yum|zypper|apk|pip3?|npm|pnpm|yarn|gem|cargo|go\s+install|curl|wget|git\s+clone|snap|add-apt-repository|pveam\s+download)(?![\w-])")

#: §17.1327 — a unit as `systemctl list-unit-files` prints it, and its suffix.
_UNIT_NAME_RE = re.compile(r"[A-Za-z0-9@:._-]+\.(?:service|socket|timer|target)")
_UNIT_SUFFIX_RE = re.compile(r"\.(?:service|socket|timer|target)$")

_START_RE = re.compile(r"\bstart\b.*\b(?:VM|container|CT)\b", re.I)
_SSH_KEY_RE = re.compile(r"ssh.*\bkey\b|public\s*key|authorized_keys|ssh-copy-id", re.I)
FACT_PREFIX = "ENGINE MEASURED"


@dataclass
class GuestTruth:
    gid: str
    kind: Optional[str] = None            # "vm" | "ct" | None (not on this host, or unreadable)
    name: str = ""
    status: Optional[str] = None          # "running" | "stopped" | None
    disks: list[dict] = field(default_factory=list)   # [{name, data_percent}]
    has_os: Optional[bool] = None         # False: every thin disk at 0.00; True: some written; None: unknown
    mac: Optional[str] = None
    bridge: Optional[str] = None
    transmits: Optional[bool] = None      # the bridge has learned the MAC
    address: Optional[str] = None         # the neigh entry for the MAC
    agent: Optional[bool] = None          # qm agent N ping answered
    key_known_by: Optional[str] = None    # the finished plan step that installed this host's key
    resolves: Optional[bool] = None       # §17.1313 — `getent hosts deb.debian.org` inside the guest answered
    units: Optional[list[str]] = None     # §17.1327 — the service units the guest HAS (`systemctl list-unit-files`)
    tools: Optional[dict] = None          # §17.1690 — {tool: present} from `which` inside the guest
    dns_hint: str = ""                    # §17.1313 — a sibling guest's `nameserver:` line, for the fix step
    engine_name: str = ""                 # §17.3220 — the engine's LAN name, read here only when the step reaches it
    engine_name_resolves: Optional[bool] = None   # §17.3220 — `getent hosts <engine name>` inside the guest answered
    has_apt: Optional[bool] = None        # §17.3220 — `which apt-get` inside the guest (read only when the name fails)
    reads: dict[str, str] = field(default_factory=dict)   # evidence, by read

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if k != "reads"}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _mentions_guest(title: str, gid: str, name: str) -> bool:
    # §17.1455 — a guest id inside a dotted number is an address or a version, not a guest. Live (ADD150,
    # 2026-10-10): "Tailscale runs directly on the Proxmox host (pve, 100.84.253.90)" matched guest 100
    # (gpu-vm, stopped); the step became a script that STARTS VM 100 and ssh-es into it to set up Tailscale,
    # which runs on the host.
    if re.search(rf"(?<![\w.]){re.escape(gid)}(?!\.?\d)(?![\w])", title):
        return True
    if _norm(name) and _norm(name) in _norm(title):
        return True
    # §17.1315 — "Configure PalWorld service" names guest `palworld-server` by its first word;
    # a distinctive token (5+ chars, not a generic noun) counts.
    head = re.split(r"[-_. ]", str(name or ""), maxsplit=1)[0]
    return len(head) >= 5 and head.lower() not in _GENERIC_NAME_WORDS and bool(re.search(rf"\b{re.escape(head)}\b", title, re.I))


_GENERIC_NAME_WORDS = frozenset({"server", "service", "guest", "container", "ubuntu", "debian", "proxy", "panel", "control", "media", "download", "client"})


async def _probe(spec, command: str) -> tuple[Optional[bool], str]:
    """``(ok, output)`` — ``ok`` None when the read did not happen: the runner could not be asked, refused it, timed
    out, or (§17.2057) an in-guest read never reached the guest. Live (RD82, 2026-11-27): the runner reports no error
    for a command that exited non-zero, so `qm guest exec 110 -- …` answering "No QEMU guest agent configured" came
    back ``ok`` and was read as the guest's answer -- `resolves: True`, `units: '0 units'` on a VM with no agent."""
    try:
        from app.modules.assist_local_runner import _plain_output, not_evidence
        from app.modules.mcp_client import call_tool
        res = await call_tool(spec, "run_readonly", {"command": command, "timeout_s": 15})
        out = _plain_output(res) or ""
        why = not_evidence(out, False, command=command)
        if why:
            logger.info("machine_truth_probe_unread cmd=%r why=%s", command, why)
            return None, out
        return (not bool(res.is_error)), out
    except Exception as exc:
        logger.warning("machine_truth_probe_failed cmd=%r err=%r", command, exc)
        return None, ""


#: `ESTAB 0 0 192.168.50.156:8790 192.168.50.43:35764`, and the v4-mapped form
#: `[::ffff:192.168.50.156]:8006 [::ffff:192.168.50.43]:42048`
_SS_LINE_RE = re.compile(r"^\s*ESTAB\s+\S+\s+\S+\s+(\S+)\s+(\S+)", re.M)


def _ss_host_port(field: str) -> tuple[str, str]:
    """`host, port` out of one `ss` address field, v4-mapped form unwrapped."""
    f = str(field or "").strip()
    host, _, port = f.rpartition(":")
    host = host.strip("[]")
    if host.lower().startswith("::ffff:"):
        host = host[7:]
    return host, port


def peers_of_port(ss_output: str, port: str) -> list[str]:
    """Every distinct address connected TO local `port`, loopback aside.

    The engine's own address on the operator's network, as the machine it drives
    sees it: the engine holds the only connections to the runner's port.
    """
    seen: list[str] = []
    for local, peer in _SS_LINE_RE.findall(str(ss_output or "")):
        lhost, lport = _ss_host_port(local)
        if lport != str(port):
            continue
        phost, _ = _ss_host_port(peer)
        if not phost or phost.startswith("127.") or phost in ("::1", lhost) or phost in seen:
            continue
        seen.append(phost)
    return seen


def port_of(endpoint: str) -> str:
    """The port an MCP endpoint speaks on (`http://192.168.50.156:8790/mcp/` → 8790)."""
    m = re.search(r"://[^/]*?:(\d{2,5})\b", str(endpoint or ""))
    return m.group(1) if m else ""


async def engine_address(spec) -> Optional[str]:
    """§17.1333 — THIS engine's address on the operator's network, measured.

    The engine cannot see it from inside its own container (its interfaces are
    the docker bridge, `172.18.x`), so it asks the machine it drives where it
    sees the engine coming from: `ss -tn` on that host, the peer of its own
    runner port. Live, 2026-10-03, `pve-runner` on 192.168.50.156 answered
    `192.168.50.156:8790 <- 192.168.50.43`, which is this host on `wlp3s0`.

    None when the read fails or more than one peer holds that port — a value
    this engine is not sure of is not a value it states (§17.1289).
    """
    if spec is None:
        return None
    port = port_of(getattr(spec, "endpoint", "") or "")
    if not port:
        return None
    ok, out = await _probe(spec, "ss -tn")
    if not ok:
        return None
    peers = peers_of_port(out, port)
    if len(peers) != 1:
        logger.info("engine_address_undecided port=%s peers=%s", port, peers)
        return None
    return peers[0]


#: §17.2057 — `getent hosts` printed an address: `151.101.2.132   deb.debian.org`
_GETENT_ADDR_RE = re.compile(r"^\s*(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9A-Fa-f]*:[0-9A-Fa-f:.]+)\s+\S", re.M)
#: an `ip neigh` line whose destination is an IPv4 address
_NEIGH_V4_RE = re.compile(r"\s*\d{1,3}(?:\.\d{1,3}){3}\s")


#: §17.2172 — neighbour states that say the entry is the guest's address NOW
_NEIGH_CURRENT = {"REACHABLE", "DELAY", "PROBE", "PERMANENT", "NOARP"}


def pick_neigh_v4(lines: list[str]) -> str:
    """§17.2172 — the one IPv4 `ip neigh` line for a MAC to take as the guest's address, or "" when undecided.

    A guest that moved leaves its old entry behind: live, VM 106 listed `192.168.50.106 … STALE` before
    `192.168.50.44 … REACHABLE`, and "first line wins" made .106 its address. One address is taken as it is (a
    lone STALE entry is still the best reading there is); among several, the entries in a current state decide,
    and when they do not name exactly one address the address is unknown rather than guessed."""
    lines = [ln for ln in lines or [] if ln.strip()]
    if not lines:
        return ""
    if len({ln.split()[0] for ln in lines}) == 1:
        return next((ln for ln in lines if set(ln.split()) & _NEIGH_CURRENT), lines[0])
    current = [ln for ln in lines if set(ln.split()) & _NEIGH_CURRENT]
    if len({ln.split()[0] for ln in current}) == 1:
        return current[0]
    return ""


def resolved(out: str) -> bool:
    """§17.2057 — did `getent hosts` print an address? Non-empty is not enough: through `qm guest exec` a failed
    lookup comes back as `(guest exit code 2)`, and a guest that was never reached prints `qm`'s own words."""
    return bool(_GETENT_ADDR_RE.search(str(out or "")))


#: §17.3220 — `which apt-get` printed its path (`/usr/bin/apt-get`); a guest without it prints nothing
_APT_GET_PATH_RE = re.compile(r"^\s*/\S*/apt-get\s*$", re.M)
#: §17.3220 — a LAN name the engine will put on a guest's command line: a plain `.local` hostname, nothing else
_LOCAL_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}\.)+local")


def engine_name_needed(node: Optional[dict]) -> str:
    """§17.3220 — the engine's LAN name (``scaffold.local``) when THIS step reaches the engine by it, else ''.

    The engine hands out its URL by name (§17.3165, it follows the host's DHCP address). A step reaches it when
    `develop.engine_doc` applies, or when its own words name the engine's name or URL. '' when the engine is not shared
    on the LAN, or its URL is not by an mDNS name (an address or a DNS name needs no mDNS resolver)."""
    from urllib.parse import urlparse
    from app.modules import develop, lan_presence
    url, name = lan_presence.engine_url(), lan_presence.lan_name()
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    if not url or host != name or not _LOCAL_NAME_RE.fullmatch(name):
        return ""
    if develop.reaches_engine(node) or name in develop._text(node).lower():
        return name
    return ""


def agent_answers(agent_ping: Optional[tuple[Optional[bool], str]]) -> Optional[bool]:
    """Did `qm agent N ping` answer? None when it was not read. ONE judgment: the in-guest reads are gated on it,
    and §17.2057's live log shows why -- they were gated on the runner having run the ping (`agent_ping[0]`), which
    is true for "No QEMU guest agent configured", so every `qm guest exec` read ran against a VM with no agent."""
    if agent_ping is None or agent_ping[0] is None:
        return None
    ok, out = agent_ping
    low = (out or "").lower()
    # live: "QEMU guest agent is not running" (106), "No QEMU guest agent configured" (110)
    return bool(ok) and not any(w in low for w in ("not running", "not configured", "no qemu", "error", "timeout"))


def tx_packets(text: str) -> Optional[int]:
    """§17.2057 — the frames a guest has sent since its interface came up, from
    `/sys/class/net/<tap|veth>NNNi0/statistics/rx_packets` on the host (the host side RECEIVES what the guest
    sends). None unless the read printed exactly one number."""
    m = re.fullmatch(r"\s*(\d+)\s*", str(text or ""))
    return int(m.group(1)) if m else None


def host_port(gid: str, kind: Optional[str]) -> str:
    """The host side of a guest's net0, by Proxmox's naming: `tap110i0` for a VM, `veth111i0` for a container."""
    return f"{'tap' if kind == 'vm' else 'veth'}{gid}i0"


def truth_from_texts(gid: str, *, inventory: Optional[dict], qm_config: str = "", neigh: str = "",
                     tx: str = "", agent_ping: Optional[tuple[Optional[bool], str]] = None,
                     plan: Optional[list[dict]] = None, dns: Optional[tuple[Optional[bool], str]] = None,
                     guest_uptime: Optional[float] = None,
                     sibling_config: str = "", units_text: str = "",
                     tools_read: Optional[tuple[Optional[bool], str]] = None,
                     engine_name: str = "", engine_name_read: Optional[tuple[Optional[bool], str]] = None,
                     apt_read: Optional[tuple[Optional[bool], str]] = None) -> GuestTruth:
    """The pure half: build the truth from texts the reads returned. Tested on
    the live fixtures; ``read_guest_truth`` only fetches the texts."""
    from app.modules.runbook_preconditions import key_known_for
    inv = inventory or {}
    t = GuestTruth(gid=gid)
    cts, vms, names = inv.get("cts") or {}, inv.get("vms") or {}, inv.get("names") or {}
    if gid in cts:
        t.kind, t.status = "ct", cts[gid]
    elif gid in vms:
        t.kind, t.status, t.name = "vm", vms[gid], str(names.get(gid) or "")
    elif inv:
        t.kind = None
    disks = [d for d in (inv.get("disks") or {}).get(gid, []) if "cloudinit" not in str(d.get("name") or "")]
    t.disks = disks
    if disks:
        pcts = [d.get("data_percent") for d in disks]
        if all(p is not None for p in pcts):
            t.has_os = any(float(p) > 0.0 for p in pcts)
        elif any(p is not None and float(p) > 0.0 for p in pcts):
            t.has_os = True
    if qm_config:
        t.mac, t.bridge = parse_net0(qm_config)
        if t.kind == "ct" and not t.name:
            hm = _HOSTNAME_RE.search(qm_config)
            t.name = hm.group(1) if hm else ""
        t.reads[("pct" if t.kind == "ct" else "qm") + " config"] = qm_config[:600]
    if t.mac and neigh:
        # §17.1496 — the IPv4 entry, wherever `ip neigh` lists it: a `fe80::…` line carries the
        # same lladdr and, taken first, became the guest's "address" that every ssh target was
        # then measured against. §17.2057 — and when there is NO IPv4 entry the address is
        # unknown: the `_lines[0]` fallback put that fe80 line right back (RD82, VM 110 measured at
        # `fe80::…` while it served on its LAN address), and the §17.1303 ssh-target gate would then
        # have refused the guest's real address as "not its address".
        _lines = [ln for ln in neigh.split("\n") if t.mac in ln.lower()]
        _v4 = [ln for ln in _lines if _NEIGH_V4_RE.match(ln)]
        hit = pick_neigh_v4(_v4)
        t.address = hit.split()[0] if hit else None
        if _v4 and not hit:
            t.reads["ip neigh"] = ("(several IPv4 entries for the MAC and none is current: "
                                   + "; ".join(ln.strip() for ln in _v4)[:400] + ")")
        else:
            t.reads["ip neigh"] = hit or (("(no IPv4 entry for the MAC; only " + _lines[0].split()[0]
                                           + ", not an address to reach it at)") if _lines
                                          else "(no entry for the MAC)")
    # §17.2057 — has the guest sent anything? The frames its host-side port received since it came up: a counter,
    # not `bridge fdb show`, whose entries age out after 300 s (an idle guest read as "never seen") and whose whole
    # dump -- every port's multicast and learned entries, ~25 KB on a host with twelve firewalled guests -- runs
    # past the runner's 20 000-character cap. Live, VM 110 read `transmits: False` four minutes after it had
    # answered the host's ARP (its IPv4 neighbour entry had just appeared).
    if t.mac and tx:
        n = tx_packets(tx)
        t.transmits = None if n is None else n > 0
        t.reads["rx_packets"] = (f"{host_port(gid, t.kind)} received {n} frame(s) from the guest" if n is not None
                                 else "(not read)")
    _agent = agent_answers(agent_ping)
    if _agent is not None:
        t.agent = _agent
        t.reads["qm agent ping"] = (agent_ping[1] or ("answered" if t.agent else "no answer"))[:200]
    # §17.1313 — does the guest resolve names? Live, CT 120's /etc/resolv.conf was the
    # host's Tailscale stub (100.100.100.100); `apt-get update` inside it hung for the
    # runner's full 180 s, twice, and the step failed twice. One read settles it.
    if dns is not None:
        ok, out = dns
        if ok is not None:
            t.resolves = bool(ok) and resolved(out)
            t.reads["getent hosts"] = ((out or "").strip() or "(printed nothing)")[:200]
            # §17.1336 — a guest that started seconds ago has not finished starting its
            # resolver. A failed probe there is UNKNOWN, so nothing is inserted and
            # nothing waits on it; the next pause measures it again.
            if t.resolves is False and guest_uptime is not None and guest_uptime < YOUNG_GUEST_S:
                t.resolves = None
                t.reads["getent hosts"] = (f"(printed nothing, but the guest had been up only "
                                           f"{guest_uptime:.0f}s — not read as a verdict)")
    # §17.3220 — does the guest resolve the ENGINE's name (`scaffold.local`, mDNS)? A stock Debian container or VM
    # has no mDNS resolver (avahi-daemon + libnss-mdns), so the name the engine hands out does not resolve there.
    # Same young-guest rule as the DNS read: a guest seconds old has not started its resolver yet.
    if engine_name and engine_name_read is not None and engine_name_read[0] is not None:
        ok, out = engine_name_read
        t.engine_name = engine_name
        t.engine_name_resolves = bool(ok) and resolved(out)
        t.reads[f"getent hosts {engine_name}"] = ((out or "").strip() or "(printed nothing)")[:200]
        if t.engine_name_resolves is False and guest_uptime is not None and guest_uptime < YOUNG_GUEST_S:
            t.engine_name_resolves = None
            t.reads[f"getent hosts {engine_name}"] = (f"(printed nothing, but the guest had been up only "
                                                      f"{guest_uptime:.0f}s — not read as a verdict)")
        if t.engine_name_resolves is False and apt_read is not None and apt_read[0] is not None:
            t.has_apt = bool(_APT_GET_PATH_RE.search(apt_read[1] or ""))
            t.reads["which apt-get"] = ((apt_read[1] or "").strip() or "(printed nothing)")[:120]
    if sibling_config:
        m = re.search(r"^nameserver:\s*(.+)$", sibling_config, re.M)
        if m:
            t.dns_hint = " ".join(m.group(1).split())
    # §17.1327 — the units the guest HAS, so a block that acts on one is judged against the
    # machine and not against whatever happens to be in view. Live, a model draft ran
    # `systemctl is-enabled palworld-server` (the VM's hostname) while the machine held
    # `palworld.service`; and a legitimate `systemctl restart control-panel` would have been
    # refused for a unit CT 111 really has, because no step in view mentioned it.
    if units_text:
        names = []
        for ln in units_text.split("\n"):
            w = ln.split()
            if w and _UNIT_NAME_RE.fullmatch(w[0]):
                names.append(_UNIT_SUFFIX_RE.sub("", w[0]))
        # §17.2057 — a systemd guest always has service unit files, so a list with none in it is a read that
        # failed (a non-zero exit, a guest without systemd, words that are not the listing), not "no units".
        # `[]` would let a unit gate refuse every unit as one the guest does not have.
        t.units = names[:400] or None
        t.reads["systemctl list-unit-files"] = (
            f"{len(names)} units" if names
            else "(no unit in the answer: " + (units_text.strip().split("\n")[0][:80] or "empty") + ")")
    # §17.1690 — the tools the guest HAS, so a block that pipes into one it lacks is refused before it runs.
    if tools_read is not None:
        from app.modules.guest_tools import parse_which
        t.tools = parse_which(tools_read[1], tools_read[0])
        if t.tools is not None:
            t.reads["which"] = ", ".join(f"{k} {'present' if v else 'MISSING'}" for k, v in t.tools.items())
    t.key_known_by = key_known_for(gid, t.name, plan)
    return t


#: §17.1336 — a probe INSIDE a guest that started seconds ago says nothing about the
#: guest. Live, ADD9 ran `qm start 106` at 00:27:44; the pause measured
#: `getent hosts deb.debian.org` at 00:28:09 — 25 s later, before systemd-resolved
#: was up — read it as "cannot resolve names", inserted a step to set a nameserver
#: and made the PalWorld service step wait for it. The same probe answered correctly
#: minutes later. Below this age a failed in-guest probe is UNKNOWN, not a verdict.
YOUNG_GUEST_S = 90.0


def uptime_s(text: str) -> Optional[float]:
    """Seconds out of `/proc/uptime` ("1234.56 789.01"), or None."""
    m = re.match(r"\s*(\d+(?:\.\d+)?)", str(text or ""))
    return float(m.group(1)) if m else None


async def read_guest_truth(spec, gid: str, inventory: Optional[dict], plan: Optional[list[dict]] = None,
                           engine_name: str = "") -> GuestTruth:
    """Measure guest ``gid`` once: the inventory (already read this pause) plus
    four reads. Every read is fail-soft; a field that could not be read is None.

    §17.3220 — ``engine_name`` (from `engine_name_needed`, only when the step reaches the engine): one more read
    through the same in-guest channel as the DNS read, `getent hosts <name>`, and -- only when it fails -- `which
    apt-get`, so the remedy (install the mDNS resolver) is proposed only where it can work."""
    qm_config = neigh = tx = ""
    agent_ping: Optional[tuple[Optional[bool], str]] = None
    kind = "ct" if gid in ((inventory or {}).get("cts") or {}) else ("vm" if gid in ((inventory or {}).get("vms") or {}) else None)
    # §17.1301 — a container has a config too (`pct config`): live, CT 111 was
    # measured with no MAC, no bridge and no presence because only VMs were read.
    if spec is not None and kind in ("vm", "ct"):
        _ok, qm_config = await _probe(spec, f"{'qm' if kind == 'vm' else 'pct'} config {gid}")
        if parse_net0(qm_config or "")[0]:
            _ok, neigh = await _probe(spec, "ip neigh show")
            neigh = neigh if _ok else ""
            _ok, tx_out = await _probe(spec, f"cat /sys/class/net/{host_port(gid, kind)}/statistics/rx_packets")
            tx = tx_out if _ok else ""
        if kind == "vm" and ((inventory or {}).get("vms") or {}).get(gid) == "running":
            agent_ping = await _probe(spec, f"qm agent {gid} ping")
    dns: Optional[tuple[Optional[bool], str]] = None
    guest_uptime: Optional[float] = None          # §17.1336 — read only when a probe came back empty
    sibling_config = ""
    cts = (inventory or {}).get("cts") or {}
    if spec is not None and kind == "ct" and cts.get(gid) == "running":
        dns = await _probe(spec, f"pct exec {gid} -- timeout 5 getent hosts deb.debian.org")
        if dns[0] is not None and not resolved(dns[1]):
            _ok, _up = await _probe(spec, f"pct exec {gid} -- cat /proc/uptime")   # §17.1336
            guest_uptime = uptime_s(_up) if _ok else None
            other = next((c for c, st in cts.items() if st == "running" and c != gid), None)
            if other:
                _ok, sibling_config = await _probe(spec, f"pct config {other}")
    elif spec is not None and kind == "vm" and agent_answers(agent_ping):        # §17.2057 — the agent, not the runner
        from app.modules.assist_local_runner import unwrap_guest_exec
        cmd = f"qm guest exec {gid} -- timeout 5 getent hosts deb.debian.org"
        ok, out = await _probe(spec, cmd)
        dns = (ok, unwrap_guest_exec(cmd, out)) if ok is not None else None
        if dns is not None and dns[0] is not None and not resolved(dns[1]):
            _cmd = f"qm guest exec {gid} -- cat /proc/uptime"                      # §17.1336
            _ok, _up = await _probe(spec, _cmd)
            guest_uptime = uptime_s(unwrap_guest_exec(_cmd, _up)) if _ok else None
    engine_name_read: Optional[tuple[Optional[bool], str]] = None
    apt_read: Optional[tuple[Optional[bool], str]] = None
    engine_name = engine_name if _LOCAL_NAME_RE.fullmatch(str(engine_name or "")) else ""   # fail closed: a name only
    _in_guest = ("pct exec" if kind == "ct" and cts.get(gid) == "running"
                 else "qm guest exec" if kind == "vm" and agent_answers(agent_ping) else "")
    if spec is not None and engine_name and _in_guest:
        from app.modules.assist_local_runner import unwrap_guest_exec

        async def _read_in(cmd: str) -> tuple[Optional[bool], str]:
            ok, out = await _probe(spec, cmd)
            return (ok, unwrap_guest_exec(cmd, out) if kind == "vm" else out)
        engine_name_read = await _read_in(f"{_in_guest} {gid} -- timeout 5 getent hosts {engine_name}")
        if engine_name_read[0] is not None and not resolved(engine_name_read[1]):
            apt_read = await _read_in(f"{_in_guest} {gid} -- which apt-get")
            if guest_uptime is None:                                               # §17.1336
                _ok, _up = await _read_in(f"{_in_guest} {gid} -- cat /proc/uptime")
                guest_uptime = uptime_s(_up) if _ok else None
    units_text = ""
    tools_read: Optional[tuple[Optional[bool], str]] = None
    if spec is not None:
        from app.modules.guest_tools import PROBE_ARGS
        _list = "systemctl list-unit-files --type=service --no-legend"
        if kind == "ct" and ((inventory or {}).get("cts") or {}).get(gid) == "running":
            _ok, units_text = await _probe(spec, f"pct exec {gid} -- {_list}")
            units_text = units_text if _ok else ""
            tools_read = await _probe(spec, f"pct exec {gid} -- which {PROBE_ARGS}")       # §17.1690
        elif kind == "vm" and agent_answers(agent_ping):                          # §17.2057
            from app.modules.assist_local_runner import unwrap_guest_exec
            _cmd = f"qm guest exec {gid} -- {_list}"
            _ok, _out = await _probe(spec, _cmd)
            units_text = unwrap_guest_exec(_cmd, _out) if _ok else ""
            _tcmd = f"qm guest exec {gid} -- which {PROBE_ARGS}"                               # §17.1690
            _tok, _tout = await _probe(spec, _tcmd)
            tools_read = (_tok, unwrap_guest_exec(_tcmd, _tout)) if _tok is not None else None
    t = truth_from_texts(gid, inventory=inventory, qm_config=qm_config or "", neigh=neigh or "", tx=tx or "",
                         agent_ping=agent_ping, plan=plan, dns=dns, sibling_config=sibling_config or "",
                         guest_uptime=guest_uptime,
                         units_text=units_text, tools_read=tools_read,
                         engine_name=engine_name, engine_name_read=engine_name_read, apt_read=apt_read)
    logger.info("machine_truth guest=%s %s", gid, {k: (f"{len(v)} units" if k == "units" and v is not None else v)
                                                      for k, v in t.to_dict().items() if k not in ("reads", "disks")})
    return t


#: §17.1344 — `pct create 121`, `qm create 107`: an id this block brings into being
_CREATES_RE = re.compile(r"\b(?:pct|qm)\s+(?:create|clone|restore)\s+(\d{3,5})\b", re.I)


def known_guest(gid: str, inventory: Optional[dict], text: str = "") -> bool:
    """Is `gid` a guest this host actually has (or one this block creates)?

    §17.1344 — with no inventory the answer is yes: blindness refuses nothing and
    invents nothing. With one, an id it does not list is not a guest, because a
    number in prose (`uid=999`, `in-container 999:996`, a port, a size) is not a
    machine.
    """
    if not gid:
        return False
    if inventory is None:
        return True
    have = set((inventory.get("cts") or {})) | set((inventory.get("vms") or {})) | set((inventory.get("names") or {}))
    if not have or inventory.get("unread"):
        return True                        # unreadable listings (§17.1575: or one of the two): no judgment
    return str(gid) in {str(h) for h in have} or any(m.group(1) == str(gid) for m in _CREATES_RE.finditer(text or ""))


#: §17.1581 — a PLACE phrase: `LXC 111:` opening a title, or "on/in/inside/into/within/to container 111"
_PLACE_RE = re.compile(
    r"(?:^|\n)\s*(?:LXC|CT|VM|container|guest)\s*(?:#\s*)?(\d{3,5})\s*:"
    r"|\b(?:on|in|inside|into|within|to)\s+(?:the\s+)?(?:LXC|CT|VM|container|guest)\s*(?:#\s*)?(\d{3,5})\b", re.I)


#: §17.1959 — a guest the step's words EXCLUDE: "(not on CT 111)", "never inside VM 106", "instead of container 120"
_NEGATED_GUEST_RE = re.compile(
    r"\b(?:not|never|nor|except|excluding|rather\s+than|instead\s+of|other\s+than|outside(?:\s+of)?)\s+"
    r"(?:(?:on|in|inside|into|at|from|to|within)\s+)?(?:the\s+)?(?:VM|CT|LXC|container|guest)\s*(?:#\s*)?\d{3,5}\b", re.I)


#: §17.1959b — "via Caddy", "through the caddy proxy": the route a request takes, named by its service
_ROUTE_WORD_RE = re.compile(r"\b(?:via|through)\s+(?:the\s+)?[\w.-]+", re.I)


def without_excluded_guests(text: str) -> str:
    """§17.1959 — the step's words with every guest they EXCLUDE removed, so "on the lab runner (not on CT 111)" places
    the work on no guest. Live (job 7cc2a7ac T7 "Install Playwright toolchain", 2026-11-20): `_PLACE_RE` read "on CT
    111" inside "(not on CT 111)" as the place, the step was drafted INSIDE the panel's container through
    `run_in_container` -- Node, Chromium and its system libraries into the very service under test -- and a redraft
    whose note repeated "NOT on CT 111" was wrapped in the same template, because the note named CT 111 again."""
    return _NEGATED_GUEST_RE.sub(" ", str(text or ""))


def place_guest(node: Optional[dict]) -> Optional[str]:
    """§17.1581 — the ONE guest the step's own words place the work ON ("Edit the Radarr handler on
    container 111 …"), or None when the words name no place or more than one.

    A service the step NAMES is what it talks to, not where it works: live (c2792d4b T4 "Fix Radarr
    endpoint backend — edit the Radarr handler on container 111 …"), the name match took `radarr` to
    CT 103 and the draft stopped Radarr and rewrote its config.xml there, while the panel on 111 — the
    place the step names — was never touched. Read from ALL the step's words: the planner wrote this
    one into `prompt_template`, which `title + description` readers never saw."""
    text = without_excluded_guests(" ".join(str((node or {}).get(k) or "") for k in ("title", "description", "prompt_template")))
    ids = list(dict.fromkeys((m.group(1) or m.group(2)) for m in _PLACE_RE.finditer(text)))
    # one place, and no OTHER guest in the words: "Configure VM 100 … (already passed to VM 110)" and "move the
    # media from container 101 to container 103" name two machines, and a place phrase on one of them decides nothing
    every = set(_SUBJECT_RE.findall(text))
    return ids[0] if len(ids) == 1 and every <= {ids[0]} else None


def subject_guest(node: Optional[dict], inventory: Optional[dict] = None) -> Optional[str]:
    """The guest a step is about: by id ("VM 106", "LXC 120") or, §17.1316, by NAME
    against the inventory ("Install PalWorld server" → 106 palworld-server). Live,
    T23 had no id in its text, so no truth was read, no template applied, and the
    draft went over ssh with sudo into a VM whose agent answers."""
    text = without_excluded_guests(" ".join(str((node or {}).get(k) or "") for k in ("title", "description")))
    # §17.1340 — a guest the step's own commands ACT ON outranks one it merely
    # mentions. Live, ADD129 ("give Radarr, Sonarr and the download client the
    # shared media storage") carries a measured note that names `Jellyfin (CT 101)`
    # before it names anything else, and `pct set 103 -mp0 …` as the work. The
    # subject came back 101 — the one container that already had the mount — and
    # the step was drafted as work INSIDE Jellyfin.
    from app.modules.runbook_templates import guests_the_host_is_told_to_touch
    acted_on = guests_the_host_is_told_to_touch(node or {})
    if len(acted_on) == 1:
        return next(iter(acted_on))
    if len(acted_on) > 1:
        return None                     # it spans guests: no single subject to measure
    # §17.1581 — a place the step's own words name ("on container 111") outranks a service it mentions
    _place = place_guest(node)
    if _place and known_guest(_place, inventory, text):
        return _place
    # §17.1344 — an id no machine has is not a guest. Live, the step that hands the
    # shared media tree to the services says "in-container 999:996 is host
    # 100999:100996" (the services' uid and gid), and `container 999` read as a
    # guest: the subject became 999, and the host-side `chown` was refused for "not
    # reaching guest 999". When the inventory is readable, an id it does not list is
    # not a subject -- unless this very block creates it.
    _t = _SUBJECT_RE.search(str((node or {}).get("title") or ""))
    if _t and known_guest(_t.group(1), inventory, text):
        return _t.group(1)
    # §17.1394 — a step that NAMES several guests and acts on none of them has no
    # single subject, the rule the two paths around this one already keep
    # (acted_on > 1 → None above; a name hit must be unique below). Live, ADD135
    # ("make the machines that serve the operator's goals start on boot") listed
    # the measured onboot state of ten guests, VM 106 first: the subject came back
    # 106, the draft became a script run INSIDE palworld-server through its guest
    # agent, and the stopped-guest rule then told it to START gpu-vm -- the VM the
    # operator had just said must not run. The title still decides when it names one.
    named = list(dict.fromkeys(m.group(1) for m in _SUBJECT_RE.finditer(text)
                               if known_guest(m.group(1), inventory, text)))
    if len(named) == 1:
        return named[0]
    if len(named) > 1:
        return None
    names = (inventory or {}).get("names") or {}
    # §17.1959b — a service named as the ROUTE ("Curl API routes via Caddy", "through the proxy") is what the step's
    # requests pass through, not where it works: live (job 7cc2a7ac T8), `caddy` matched CT 120 `caddy-proxy`, the step
    # was wrapped in CT 120's in-guest template, and the drafter's host-side curls were dropped (the body became `true`)
    by_name = _ROUTE_WORD_RE.sub(" ", text)
    hits = [gid for gid, name in names.items() if name and _mentions_guest(by_name, gid, str(name))]
    return hits[0] if len(hits) == 1 else None


def step_needs(node: Optional[dict], commands: list[str], files: Optional[list[dict]] = None,
               gid: Optional[str] = None) -> set[str]:
    """What the step requires of its subject guest, from the block's shape."""
    gid = gid or subject_guest(node)
    if not gid:
        return set()
    # §17.1308 — the engine's own templates write `GID=120` then `pct exec "$GID"`;
    # read literally, no command named the guest, `needs` was {exists} alone and the
    # stopped-guest row (and its reopen, §17.1307) never fired. Live: CT 120 stayed
    # stopped and ADD110 stayed `done` through three pauses.
    from app.modules.runbook_preconditions import resolve_ids
    texts = [resolve_ids(str(c)) for c in commands or []] + [resolve_ids(str((f or {}).get("content") or "")) for f in files or []]
    joined = "\n".join(texts)
    needs = {"exists"}
    uses_ssh = bool(_SSH_RE.search(joined))
    guest_exec = bool(re.search(rf"\bqm\s+guest\s+exec\s+{gid}\b|\bpct\s+(?:exec|enter)\s+{gid}\b", joined))
    if uses_ssh or guest_exec or re.search(rf"\b(?:qm|pct)\s+status\s+{gid}\b.*running", joined):
        needs.add("running")
    if uses_ssh or guest_exec or re.search(rf"\bqm\s+agent\s+{gid}\b", joined):
        needs.add("has_os")
    if uses_ssh:
        needs.add("reachable")
    if re.search(rf"\bqm\s+guest\s+exec\s+{gid}\b", joined):
        needs.add("agent")
    if (uses_ssh or guest_exec or re.search(rf"\bpct\s+push\s+{gid}\b", joined)) and _NET_FETCH_RE.search(joined):
        needs.add("network")             # §17.1313 — apt/curl/pip/npm… inside the guest need a resolver
    return needs


def contradictions(node: Optional[dict], truth: GuestTruth, needs: set[str],
                   plan: Optional[list[dict]]) -> list[dict]:
    """ONE table. Each row: ``kind``, ``evidence`` (the read, quoted), ``fact``
    (what goes into the ledger, or None), ``reopen`` (a finished plan step whose
    effect the machine does not show, or None), ``covered_by`` (a pending step
    that already supplies the missing effect), ``remedy``."""
    out: list[dict] = []
    plan = plan or []
    gid, name = truth.gid, truth.name

    def _done(pattern: "re.Pattern[str]") -> Optional[dict]:
        return next((n for n in plan if (n.get("status") or "") == "done"
                     and pattern.search(str(n.get("title") or ""))
                     and _mentions_guest(str(n.get("title") or ""), gid, name)), None)

    def _pending(pattern: "re.Pattern[str]") -> Optional[dict]:
        return next((n for n in plan if (n.get("status") or "") in ("pending", "running")
                     and pattern.search(str(n.get("title") or ""))
                     and _mentions_guest(str(n.get("title") or ""), gid, name)), None)

    # The OS: the disk has never been written, yet a finished step installed one.
    if truth.has_os is False:
        names = ", ".join(str(d.get("name")) for d in truth.disks)
        done = _done(_INSTALL_OS_RE)
        cov = _pending(_INSTALL_OS_RE)
        out.append({
            "kind": "record_contradicted:os",
            "evidence": f"`lvs`: {names} Data% 0.00 — never written; no partition table, no OS",
            "fact": (f"{FACT_PREFIX}: {truth.kind or 'guest'} {gid}{' (' + name + ')' if name else ''} has NO operating "
                     f"system: its disk {names} has never been written (lvs Data% 0.00)"
                     + (f"; {done.get('node_key')} '{str(done.get('title'))[:50]}' is recorded done but a later step recreated the disk" if done else "")),
            "reopen": None if (cov or not done) else str(done.get("node_key")),
            "covered_by": str(cov.get("node_key")) if cov else None,
            "blocks": bool({"has_os", "reachable", "agent"} & needs),
            "remedy": (f"install the OS on {gid} first"
                       + (f" — {cov.get('node_key')} '{str(cov.get('title'))[:50]}' is the pending step that does" if cov
                          else (f" — {done.get('node_key')} is reopened to do it again" if done else ""))),
        })
    # Running: the guest is stopped, yet a finished step started it. §17.1307 — the
    # start step is REOPENED (unless this step is itself a start): live, ADD110
    # "Start container 120" stood `done` on a runner error while `pct list` said
    # stopped, and the block that followed (install Caddy, write the Caddyfile)
    # would have started the container and written blind -- the §17.1302 read
    # cannot look inside a stopped guest, so the validated Caddyfile already in
    # it was invisible. Reopening the start puts the running state back under its
    # own approval first; the next pause then reads the step's checks for real.
    if truth.status == "stopped" and "running" in needs:
        done = _done(_START_RE)
        if done:
            this_is_a_start = bool(_START_RE.search(str((node or {}).get("title") or "")))
            kind = "VM" if truth.kind == "vm" else "container"
            out.append({
                "kind": "record_contradicted:start",
                "evidence": f"`{'qm' if truth.kind == 'vm' else 'pct'} list`: {gid} stopped",
                "fact": (None if this_is_a_start else
                         f"{FACT_PREFIX}: {kind} {gid} is stopped (`{'qm' if truth.kind == 'vm' else 'pct'} list`), "
                         f"though {done.get('node_key')} '{str(done.get('title'))[:60]}' is recorded done -- reopened"),
                "reopen": None if this_is_a_start else str(done.get("node_key")),
                "covered_by": None, "blocks": False,
                "remedy": (f"{done.get('node_key')} started it once; it is stopped again — the block starts it, guarded"
                           if this_is_a_start else
                           f"{done.get('node_key')} started it once; it is stopped again — reopened so the start runs first "
                           f"and this step's checks can be read inside the running guest"),
            })
    # §17.1313 — the block fetches by name inside a guest that resolves nothing. The
    # remedy is host-side and the engine has it (a sibling's nameserver): propose
    # the step, make this one wait for it, and refuse the block meanwhile.
    # §17.1491 — never for a step that is itself the fix (the repair, or a step whose own text sets the guest's
    # resolver), and never a second copy of the same repair. Live, CT 105's DNS repair was inserted for ADD160 (which
    # sets the resolvconf base nameserver itself), then again for the repair, and again for that one —
    # ADD162 → ADD163 → ADD164, each waiting on the next, and ADD160 behind all of them.
    _own = " ".join(str((node or {}).get(k) or "") for k in ("title", "description", "prompt_template"))
    _fixes_dns = bool(_FIXES_DNS_RE.search(_own))
    _repair_title_kind = "VM" if truth.kind == "vm" else "container"
    _existing = next((n for n in plan if str(n.get("status") or "") == "pending"
                      and str(n.get("title") or "") == f"Give {_repair_title_kind} {gid} a working nameserver"), None)
    if truth.resolves is False and "network" in needs and not _fixes_dns and _existing is not None:
        out.append({"kind": "no_dns", "evidence": f"guest {gid} cannot resolve names",
                    "fact": None, "reopen": None, "covered_by": None, "blocks": True,
                    "waits": str((node or {}).get("node_key") or ""), "waits_for": str(_existing.get("node_key")),
                    "remedy": f"{_existing.get('node_key')} (already in the plan) gives {_repair_title_kind} {gid} a "
                              f"nameserver; this step waits for it"})
    elif truth.resolves is False and "network" in needs and not _fixes_dns:
        tool = "qm" if truth.kind == "vm" else "pct"
        kind = "VM" if truth.kind == "vm" else "container"
        hint = truth.dns_hint or "<DNS_SERVER>"
        nums = [int(m.group(1)) for n in plan for m in [re.match(r"ADD(\d+)$", str(n.get("node_key") or ""))] if m]
        new_key = f"ADD{(max(nums) + 1) if nums else 1}"
        cur = str((node or {}).get("node_key") or "")
        out.append({
            "kind": "no_dns",
            "evidence": f"`{tool} exec {gid} -- getent hosts deb.debian.org` printed nothing",
            "fact": f"{FACT_PREFIX}: {kind} {gid} cannot resolve names (getent hosts deb.debian.org printed nothing)"
                    + (f"; sibling guests use nameserver {hint}" if truth.dns_hint else ""),
            "reopen": None, "covered_by": None, "blocks": True,
            "insert": {"node_key": new_key, "title": f"Give {kind} {gid} a working nameserver",
                       "description": (f"Measured: inside {kind} {gid}, `getent hosts deb.debian.org` prints nothing -- it cannot resolve "
                                       f"names, so apt, curl and every download inside it hang until the runner's timeout. "
                                       + (f"Other containers on this host use `nameserver: {hint}` (read from `pct config`). " if truth.dns_hint
                                          else "No sibling guest shows a nameserver to borrow; the operator supplies <DNS_SERVER>. ")
                                       + f"Set it on the host: `{tool} set {gid} --nameserver \"{hint}\"`, then `{tool} reboot {gid}` so the "
                                       f"guest picks it up. Done when `{tool} exec {gid} -- getent hosts deb.debian.org` prints an address."),
                       "depends_on": [], "tool": "LLM"},
            "waits": cur,
            "remedy": f"{kind} {gid} cannot resolve names; {new_key} (inserted) sets `--nameserver {hint}` and this step waits for it",
        })
    # §17.3220 — the step reaches the engine by its LAN name and the guest cannot resolve it. The remedy is the
    # guest's own mDNS resolver, installed once (it then follows every later move of the engine's address); the
    # numeric address is handed out only when that was measured not to work, labelled temporary and recorded.
    _route = engine_name_route(node, truth, plan)
    _gkind = "VM" if truth.kind == "vm" else "container"
    if _route["route"] == "wait":
        out.append({"kind": "no_engine_name", "evidence": f"guest {gid} cannot resolve {truth.engine_name}",
                    "fact": None, "reopen": None, "covered_by": None, "blocks": True,
                    "waits": str((node or {}).get("node_key") or ""), "waits_for": _route["step"],
                    "remedy": f"{_route['step']} (already in the plan) lets {_gkind} {gid} find the engine by name; "
                              f"this step waits for it"})
    elif _route["route"] == "install":
        nums = [int(m.group(1)) for n in plan for m in [re.match(r"ADD(\d+)$", str(n.get("node_key") or ""))] if m]
        nums += [int(str(r["insert"]["node_key"])[3:]) for r in out if r.get("insert")]   # the nameserver step above
        new_key = f"ADD{(max(nums) + 1) if nums else 1}"
        dns_first = [str(r["insert"]["node_key"]) for r in out if r.get("insert") and r["kind"] == "no_dns"]
        out.append({
            "kind": "no_engine_name",
            "evidence": f"`{_IN_GUEST[truth.kind or 'ct']} {gid} -- getent hosts {truth.engine_name}` printed no address",
            "fact": (f"{FACT_PREFIX}: {_gkind} {gid} cannot resolve the engine's name {truth.engine_name} "
                     f"(no mDNS resolver; getent printed nothing)"),
            "reopen": None, "covered_by": None, "blocks": True,
            "insert": {"node_key": new_key, "title": engine_name_step_title(truth),
                       "description": engine_name_step_text(truth), "depends_on": dns_first, "tool": "LLM"},
            "waits": str((node or {}).get("node_key") or ""),
            "remedy": f"{_gkind} {gid} cannot resolve {truth.engine_name}; {new_key} (inserted) installs its mDNS "
                      f"resolver and this step waits for it",
        })
    elif _route["route"] == "address":
        out.append({
            "kind": "engine_by_address",
            "evidence": f"guest {gid} cannot resolve {truth.engine_name}: {_route['why']}",
            "fact": (handout_fact(truth, _route["address"], _route["why"]) if _route["address"] else None),
            "reopen": None, "covered_by": None, "blocks": False,
            "remedy": (f"{_gkind} {gid} uses the engine's address {_route['address'] or '(unknown)'} for now -- "
                       f"TEMPORARY, named in the next address-change notice"),
        })
    # Reachability: a VM that transmits nothing on its bridge is not up, whatever `qm list` says.
    if truth.kind == "vm" and truth.status == "running" and truth.transmits is False and truth.has_os is not False \
            and {"reachable", "agent"} & needs:
        out.append({
            "kind": "not_transmitting",
            "evidence": f"`{host_port(truth.gid, 'vm')}` has received 0 frames from the VM since it came up",
            "fact": None, "reopen": None, "covered_by": None, "blocks": False,
            "remedy": "the guest has no network stack up yet (still booting, or no OS): wait on the MAC, do not assume",
        })
    return out


#: §17.1491 — a step whose own text gives the guest its resolver
_FIXES_DNS_RE = re.compile(r"\bworking nameserver\b|resolv\.conf|\bresolvconf\b|--nameserver\b|\bnameserver\s+\d", re.I)

# ── §17.3220 — the engine's LAN name inside a guest ─────────────────────────

#: a step whose own text installs or configures the mDNS resolver is the fix, never a step that waits for one
_FIXES_MDNS_RE = re.compile(r"\bavahi(?:-daemon)?\b|\b(?:lib)?nss-mdns\b|\bmdns4(?:_minimal)?\b", re.I)
_IN_GUEST = {"ct": "pct exec", "vm": "qm guest exec"}
#: statuses after which the install step has had its chance: it ran (or was refused) and the name still fails
_SETTLED = ("done", "failed", "skipped", "cancelled")


def engine_name_step_title(truth: GuestTruth) -> str:
    return f"Let {'VM' if truth.kind == 'vm' else 'container'} {truth.gid} find the engine by name"


def engine_name_step_text(truth: GuestTruth) -> str:
    """The inserted step: install the guest's mDNS resolver, verify nsswitch, and its own done-check."""
    from app.modules import lan_presence
    kind = "VM" if truth.kind == "vm" else "container"
    run = f"{_IN_GUEST[truth.kind or 'ct']} {truth.gid} --"
    name, addr = truth.engine_name, lan_presence.current_address()
    lxc = (f"In a container avahi-daemon can refuse to start on the `rlimit-nproc` line of "
           f"/etc/avahi/avahi-daemon.conf (an unprivileged container shares the process count): if "
           f"`{run} systemctl is-active avahi-daemon` is not `active`, comment that line out and restart it. ") \
        if truth.kind != "vm" else ""
    return (f"Measured: inside {kind} {truth.gid}, `getent hosts {name}` prints nothing -- it has no mDNS resolver, so "
            f"it cannot reach the engine by the name the engine hands out ({lan_presence.engine_url() or name}). A "
            f"numeric address would break the next time the router gives the engine's computer a new one; the name "
            f"follows it. Make the name resolvable there for good: "
            f"`{run} env DEBIAN_FRONTEND=noninteractive apt-get install -y avahi-daemon libnss-mdns`, then "
            f"`{run} systemctl enable --now avahi-daemon`. The libnss-mdns package puts `mdns4_minimal "
            f"[NOTFOUND=return]` on the `hosts:` line of /etc/nsswitch.conf; read it (`{run} grep '^hosts:' "
            f"/etc/nsswitch.conf`) and add it before `dns` only if it is missing. {lxc}"
            f"Done when `{run} getent hosts {name}` prints an address"
            + (f" (the engine is at {addr} today)." if addr else ".")
            + " If it still prints nothing after avahi-daemon is active, multicast does not cross this guest's bridge: "
              "say so -- the engine then gives this guest its numeric address instead, labelled temporary.")


def engine_name_route(node: Optional[dict], truth: Optional[GuestTruth], plan: Optional[list[dict]]) -> dict:
    """§17.3220 — how THIS step's guest reaches the engine: ONE judgment, read by the contradictions table (which
    inserts or waits) and by `develop.engine_doc` (which tells the drafter).

    ``route``: ``name`` (measured: it resolves, or this step is itself the resolver fix), ``install`` (it does not and
    nothing in the plan fixes it), ``wait`` (the fix is pending: ``step``), ``address`` (measured that the fix cannot
    work: no apt-get, or the fix step already settled and the name still fails -- ``why``, and ``address``, the
    engine's address today), ``unknown`` (not measured: blindness proposes nothing)."""
    res = {"route": "unknown", "why": "", "step": "", "address": ""}
    if truth is None or not truth.engine_name or truth.engine_name_resolves is None:
        return res
    own = " ".join(str((node or {}).get(k) or "") for k in ("title", "description", "prompt_template"))
    if truth.engine_name_resolves or _FIXES_MDNS_RE.search(own):
        return {**res, "route": "name"}
    title = engine_name_step_title(truth)
    fix = next((n for n in reversed(plan or []) if str(n.get("title") or "") == title), None)
    status = str((fix or {}).get("status") or "")
    from app.modules import lan_presence
    addr = lan_presence.current_address()
    if fix is not None and status in ("pending", "running"):
        return {**res, "route": "wait", "step": str(fix.get("node_key") or "")}
    if fix is not None and status in _SETTLED:
        return {**res, "route": "address", "address": addr, "step": str(fix.get("node_key") or ""),
                "why": (f"{fix.get('node_key')} installing its mDNS resolver ended {status} and the name still does "
                        f"not resolve there -- multicast may not cross its bridge")}
    if truth.has_apt is False:
        return {**res, "route": "address", "address": addr,
                "why": "it has no apt-get, so the mDNS resolver (avahi-daemon + libnss-mdns) cannot be installed"}
    return {**res, "route": "install"}


#: the handout fact: `ENGINE MEASURED: CT 120 uses engine at 10.0.0.5 -- TEMPORARY …` -- machine and address in the
#: first 60 characters, which is what the ledger's dedup compares (a new address is a new fact)
HANDOUT_MARK = "-- TEMPORARY numeric address"
_HANDOUT_RE = re.compile(rf"^{FACT_PREFIX}: (CT|VM) (\d{{3,5}}) uses engine at (\S+) {re.escape(HANDOUT_MARK)}")


def handout_fact(truth: GuestTruth, address: str, why: str) -> str:
    """§17.3220 — the record that the engine handed its numeric address to this guest (read by `numeric_handouts`)."""
    return (f"{FACT_PREFIX}: {'VM' if truth.kind == 'vm' else 'CT'} {truth.gid} uses engine at {address} "
            f"{HANDOUT_MARK} ({why}); it breaks when the engine's address changes, and the address-change notice "
            f"names this machine to re-point")


def handouts_from_sessions(rows: list[dict]) -> list[dict]:
    """``[{machine, address, job_id}]`` from assist-session rows (``job_id``, ``metadata`` as stored), newest session
    first; within a session the LAST handout fact for a machine wins (a later fact is a later handout)."""
    from app.modules.assist_environment import _environment_from_metadata
    seen: dict[tuple[str, str], dict] = {}
    for row in rows or []:
        job = str(row.get("job_id") or "")
        latest: dict[str, dict] = {}
        for f in _environment_from_metadata(row.get("metadata")).get("facts") or []:
            txt = f if isinstance(f, str) else str((f or {}).get("text") or "")
            m = _HANDOUT_RE.match(txt)
            if m:
                latest[f"{m.group(1)} {m.group(2)}"] = {"machine": f"{m.group(1)} {m.group(2)}",
                                                        "address": m.group(3), "job_id": job}
        for machine, h in latest.items():
            seen.setdefault((job, machine), h)
    return list(seen.values())


async def numeric_handouts() -> list[dict]:
    """§17.3220 — every machine the engine handed its numeric address to (from the session facts). Fail-soft: []."""
    try:
        from sqlalchemy import text
        from app.database import async_session
        async with async_session() as db:
            rows = (await db.execute(text(
                "SELECT job_id, metadata FROM assist_sessions WHERE metadata::text LIKE :m "
                "ORDER BY updated_at DESC LIMIT 200"), {"m": f"%uses engine at%{HANDOUT_MARK}%"})).mappings().all()
        return handouts_from_sessions([dict(r) for r in rows])
    except Exception as exc:
        logger.warning("numeric_handouts_unread err=%r", exc)
        return []

#: §17.1315 — work done INSIDE a guest, which a fresh OS wipes: installs, services, configs, users, keys.
_IN_GUEST_WORK_RE = re.compile(r"\b(?:install|configure|set ?up|enable|create|write|add|deploy|run)\b.*\b(?:server|service|unit|daemon|agent|key|user|account|package|docker|steam|game|config)\b|"
                               r"\b(?:service|unit)\b", re.I)
#: host-side work on the guest survives a reinstall: the VM itself, its disk, its start, its config on the host.
_HOST_WORK_RE = re.compile(r"\b(?:create|start|stop|reboot|resize|expand|grow|attach|detach|re-attach|free|give|boot order|passthrough|hostpci|"
                           r"disk|volume|cpu|cores|memory|ram|snapshot|backup|clone|destroy|delete|verify|check|measure|read|capture|console|"
                           r"install (?:ubuntu|debian|the os|an os)|unattended)\b", re.I)


def in_guest_work_voided_by_reinstall(plan: list[dict], gid: str, name: str = "") -> list[dict]:
    """§17.1315 — the DONE steps that did work INSIDE guest ``gid`` before a DONE
    OS install of the same guest finished. Live: VM 106 was reinstalled from a
    cloud image at 05:23 (ADD117); T23 "Install PalWorld server" and T24
    "Configure PalWorld service" (2026-09-04) stood `done` -- and the VM holds
    no steam user, nothing in /opt, nothing on UDP 8211. The operator's primary
    goal, silently absent behind two green records."""
    def _ts(n):
        v = n.get("completed_at")
        return v if v is not None else None
    installs = [n for n in plan or [] if (n.get("status") or "") == "done" and _INSTALL_OS_RE.search(str(n.get("title") or ""))
                and _mentions_guest(str(n.get("title") or ""), gid, name) and _ts(n) is not None]
    if not installs:
        return []
    last = max(installs, key=lambda n: _ts(n) or datetime.min.replace(tzinfo=timezone.utc))
    last_at = _ts(last)
    if last_at is None:
        return []
    out = []
    for n in plan or []:
        at = _ts(n)
        if n is last or (n.get("status") or "") != "done" or at is None or not (at < last_at):
            continue
        title = str(n.get("title") or "")
        if not _mentions_guest(title, gid, name):
            continue
        if _INSTALL_OS_RE.search(title) or _HOST_WORK_RE.search(title) or not _IN_GUEST_WORK_RE.search(title):
            continue
        out.append({"node_key": str(n.get("node_key")), "title": title, "completed_at": _ts(n), "install": str(last.get("node_key")),
                    "install_title": str(last.get("title") or ""), "install_at": _ts(last)})
    return out


def skips_a_reinstall_left_uncovered(plan: list[dict], gid: str, name: str = "") -> list[dict]:
    """§17.1329 — the SKIPPED steps a reinstall leaves with nobody doing their work.

    Live: VM 106 was reinstalled, §17.1315 reopened T23 "Install PalWorld server"
    and T24 "Configure PalWorld service" — and ADD47, ADD54, ADD66, ADD85, every
    step that STARTED the server and checked UDP 8211, stood `skipped` since
    September as duplicates of work that reinstall had just voided. After T24
    nothing in the plan would have brought the service up; the operator's primary
    goal was one unnoticed gap away. A skip is a judgement that someone else does
    this work, so when that someone is reopened the skip is stale.

    Reported, never reopened: four skipped duplicates of one goal must not become
    four steps. The engine names them in a fact and on the frame; which one runs
    again is a judgement about duplicates, not about the machine.
    """
    voided = in_guest_work_voided_by_reinstall(plan, gid, name)
    if not voided:
        return []
    install_at = voided[0]["install_at"]
    out = []
    for n in plan or []:
        if (n.get("status") or "") != "skipped":
            continue
        at = n.get("completed_at")
        if at is not None and install_at is not None and not (at < install_at):
            continue                       # skipped AFTER the reinstall: a current judgement, left alone
        title = str(n.get("title") or "")
        if not _mentions_guest(title, gid, name) or _INSTALL_OS_RE.search(title):
            continue
        if not _IN_GUEST_WORK_RE.search(title):
            continue
        if _HOST_WORK_RE.search(title) and not re.search(r"\b(?:service|unit|daemon|listening|enabled|active)\b", title, re.I):
            continue
        out.append({"node_key": str(n.get("node_key")), "title": title})
    return out


async def after_step_done(job_id: str, node: Optional[dict]) -> list[str]:
    """§17.1315 — called when a step is recorded done. When that step installed a
    guest's OS, every earlier done step that worked INSIDE the guest is reopened
    (no cascade) with a measured fact. Returns what was done; fail-soft."""
    title = str((node or {}).get("title") or "")
    if not _INSTALL_OS_RE.search(title):
        return []
    gid = subject_guest(node)
    if not gid:
        return []
    from sqlalchemy import text
    from app.database import async_session
    try:
        async with async_session() as db:
            rows = (await db.execute(text("SELECT node_key, title, status, completed_at FROM dag_nodes WHERE job_id = :j"),
                                     {"j": job_id})).mappings().all()
            plan = [dict(r) for r in rows]
    except Exception as exc:
        logger.warning("after_step_done_plan_failed job=%s err=%r", job_id, exc)
        return []
    return await reopen_voided_work(job_id, plan, gid, guest_name_from_plan(plan, gid))


def guest_name_from_plan(plan: list[dict], gid: str) -> str:
    """§17.1315 — the guest's name as the plan writes it: "Start VM 106 (palworld-server)"."""
    for n in plan or []:
        m = re.search(rf"\b(?:VM|CT|LXC|container|guest)\s*(?:#\s*)?{re.escape(gid)}\s*\(([^)]{{2,40}})\)", str(n.get("title") or ""), re.I)
        if m:
            return m.group(1).strip()
    return ""


async def reopen_voided_work(job_id: str, plan: list[dict], gid: str, name: str = "") -> list[str]:
    from app.database import async_session
    from app.modules import node_editor
    from app.modules.assist_environment import set_environment
    from sqlalchemy import text
    voided = in_guest_work_voided_by_reinstall(plan, gid, name)
    done: list[str] = []
    for v in voided:
        evidence = (f"{v['install']} '{v['install_title'][:60]}' reinstalled the OS at {str(v['install_at'])[:16]}; "
                    f"{v['node_key']} '{v['title'][:60]}' was done inside it on {str(v['completed_at'])[:10]}, before that")
        try:
            async with async_session() as db:
                res = await node_editor.reset_node(job_id, v["node_key"], db=db, cascade=False, edited_by=f"engine:measured — {evidence[:140]}")
            if res.get("status") == "ok":
                done.append(f"reopened {v['node_key']}: {v['title'][:70]} (voided by {v['install']})")
                logger.warning("machine_truth_reopened_voided job=%s node=%s by=%s", job_id, v["node_key"], v["install"])
        except Exception as exc:
            logger.warning("machine_truth_reopen_voided_failed job=%s node=%s err=%r", job_id, v["node_key"], exc)
    stale = skips_a_reinstall_left_uncovered(plan, gid, name)
    if stale:
        done.append("skips a reinstall left uncovered: " + ", ".join(f"{sk['node_key']} '{sk['title'][:40]}'" for sk in stale[:6]))
        logger.warning("machine_truth_stale_skips job=%s guest=%s keys=%s", job_id, gid, [sk["node_key"] for sk in stale])
    if done:
        try:
            async with async_session() as db:
                row = (await db.execute(text("SELECT id, metadata FROM assist_sessions WHERE job_id = :j ORDER BY updated_at DESC LIMIT 1"),
                                        {"j": job_id})).mappings().first()
                if row:
                    facts = []
                    if voided:
                        facts.append(f"{FACT_PREFIX}: {voided[0]['install']} reinstalled the OS of guest {gid} at {str(voided[0]['install_at'])[:16]}; "
                                     f"the in-guest work recorded done before it ({', '.join(v['node_key'] for v in voided)}) is reopened -- a fresh OS holds none of it")
                    if stale:
                        facts.append(f"{FACT_PREFIX}: these steps were SKIPPED as duplicates of in-guest work the reinstall of guest {gid} "
                                     f"voided, so nobody is doing their work now: "
                                     + ", ".join(sk["node_key"] + " '" + sk["title"][:50] + "'" for sk in stale[:6])
                                     + ". One of them has to run again (they are duplicates of each other, so not all of them)")
                    if facts:
                        await set_environment(session_id=str(row["id"]), facts=facts, db=db)
        except Exception as exc:
            logger.warning("machine_truth_voided_fact_failed job=%s err=%r", job_id, exc)
    return done


async def place_before(job_id: str, key: str, before_key: str) -> bool:
    """Move `key` immediately before `before_key` in execution order.

    §17.1336 — `insert_node` appends at the END of the order. Live, the nameserver
    step the measurement inserted landed last (order 165) while the step that now
    waited for it sat at 111: every other step in the plan would have run first,
    and the step the operator was waiting on was last in the queue. A prerequisite
    the engine inserts belongs where it is needed, exactly as a split's children do.
    """
    from app.database import async_session
    from app.modules import node_editor
    try:
        async with async_session() as db:
            listing = await node_editor.list_nodes(job_id, db)
        order = [str(n.get("node_key")) for n in (listing or {}).get("nodes") or []]
        if key not in order or before_key not in order:
            return False
        order = [k for k in order if k != key]
        at = order.index(before_key)
        async with async_session() as db:
            res = await node_editor.reorder_nodes(job_id, order[:at] + [key] + order[at:], db=db,
                                                  edited_by=f"engine:measured — {key} runs before {before_key}")
        ok = not isinstance(res, dict) or res.get("status", "ok") == "ok"
        logger.warning("machine_truth_placed_before job=%s node=%s before=%s ok=%s", job_id, key, before_key, ok)
        return bool(ok)
    except Exception as exc:
        logger.warning("machine_truth_place_before_failed job=%s node=%s err=%r", job_id, key, exc)
        return False


async def reconcile_from_truth(job_id: str, node: Optional[dict], truth: GuestTruth, needs: set[str],
                               plan: Optional[list[dict]]) -> list[str]:
    """Act on the contradictions through the existing primitives, say what was
    done. Facts are deduplicated by their subject prefix; a reopen is
    `reset_node` with no cascade and the evidence as the reason."""
    from sqlalchemy import text
    from app.database import async_session
    from app.modules import node_editor
    from app.modules.assist_environment import set_environment
    done: list[str] = []
    rows = contradictions(node, truth, needs, plan)
    if not rows:
        return done
    facts = [r["fact"] for r in rows if r.get("fact")]
    if facts:
        try:
            async with async_session() as db:
                row = (await db.execute(
                    text("SELECT id, metadata FROM assist_sessions WHERE job_id = :j ORDER BY updated_at DESC LIMIT 1"),
                    {"j": job_id})).mappings().first()
                if row:
                    have = []
                    try:
                        from app.modules.assist_environment import _environment_from_metadata
                        have = [str(f if isinstance(f, str) else (f or {}).get("text") or "")
                                for f in (_environment_from_metadata(row["metadata"]).get("facts") or [])]
                    except Exception:
                        have = []
                    fresh = [f for f in facts if not any(h.startswith(f[:60]) for h in have)]
                    if fresh:
                        await set_environment(session_id=str(row["id"]), facts=fresh, db=db)
                        await db.commit()
                        done.extend(f"fact: {f[:90]}" for f in fresh)
        except Exception as exc:
            logger.warning("machine_truth_fact_failed job=%s err=%r", job_id, exc)
    for r in rows:
        ins = r.get("insert")
        # §17.1491 — the repair is already in the plan: wait for THAT one instead of inserting another
        _wf, _cur = str(r.get("waits_for") or ""), str(r.get("waits") or "")
        if _wf and _cur and _wf != _cur:
            _deps = [str(d) for d in ((node or {}).get("depends_on") or [])]
            if _wf not in _deps:
                try:
                    async with async_session() as db:
                        await node_editor.edit_node(job_id, _cur, {"depends_on": _deps + [_wf]}, db=db, cascade=False,
                                                    edited_by=f"engine:measured — {_cur} waits for {_wf}, already in the plan")
                    if node is not None:
                        node["depends_on"] = _deps + [_wf]
                    done.append(f"{_cur} now waits for {_wf} (already in the plan)")
                except Exception as exc:
                    logger.warning("machine_truth_wait_failed job=%s node=%s err=%r", job_id, _cur, exc)
        if ins:
            try:
                async with async_session() as db:
                    res = await node_editor.insert_node(job_id, ins, db=db, edited_by=f"engine:measured — {r['evidence'][:120]}")
                if res.get("status") == "ok":
                    done.append(f"inserted {ins['node_key']}: {str(ins.get('title'))[:70]}")
                    logger.warning("machine_truth_inserted job=%s node=%s evidence=%r", job_id, ins["node_key"], r["evidence"][:120])
                    cur = str(r.get("waits") or "")
                    deps = [str(d) for d in ((node or {}).get("depends_on") or [])]
                    if cur and ins["node_key"] not in deps:
                        async with async_session() as db:
                            res2 = await node_editor.edit_node(job_id, cur, {"depends_on": deps + [ins["node_key"]]}, db=db, cascade=False,
                                                              edited_by=f"engine:measured — {cur} needs a resolver {ins['node_key']} provides")
                        if not isinstance(res2, dict) or res2.get("status", "ok") == "ok":
                            if node is not None:
                                node["depends_on"] = deps + [ins["node_key"]]
                            done.append(f"{cur} now waits for {ins['node_key']}")
                            await place_before(job_id, ins["node_key"], cur)      # §17.1336
                else:
                    logger.warning("machine_truth_insert_refused job=%s node=%s res=%r", job_id, ins["node_key"], res)
            except Exception as exc:
                logger.warning("machine_truth_insert_failed job=%s node=%s err=%r", job_id, ins.get("node_key"), exc)
        key = r.get("reopen")
        if not key:
            continue
        try:
            async with async_session() as db:
                res = await node_editor.reset_node(job_id, key, db=db, cascade=False,
                                                   edited_by=f"engine:measured — {r['evidence'][:120]}")
            if res.get("status") == "ok":
                done.append(f"reopened {key}: {r['remedy'][:90]}")
                logger.warning("machine_truth_reopened job=%s node=%s evidence=%r", job_id, key, r["evidence"][:120])
                # §17.1309 — reopening alone changed nothing live: ADD110 went back to
                # pending and the pause still parked ADD88, which comes first in
                # execution order. The step that needs the guest running WAITS for
                # the step that starts it: one dependency, no cascade, and the pause
                # restarts so the start is asked about first.
                cur = str((node or {}).get("node_key") or "")
                deps = [str(d) for d in ((node or {}).get("depends_on") or [])]
                if cur and cur != key and key not in deps:
                    try:
                        async with async_session() as db:
                            res2 = await node_editor.edit_node(job_id, cur, {"depends_on": deps + [key]}, db=db, cascade=False,
                                                              edited_by=f"engine:measured — {cur} needs the guest {key} starts")
                        if not isinstance(res2, dict) or res2.get("status", "ok") == "ok":
                            if node is not None:
                                node["depends_on"] = deps + [key]
                            done.append(f"{cur} now waits for {key}")
                            logger.warning("machine_truth_dependency_added job=%s node=%s waits_for=%s", job_id, cur, key)
                    except Exception as exc:
                        logger.warning("machine_truth_dependency_failed job=%s node=%s waits_for=%s err=%r", job_id, cur, key, exc)
        except Exception as exc:
            logger.warning("machine_truth_reopen_failed job=%s node=%s err=%r", job_id, key, exc)
    return done
