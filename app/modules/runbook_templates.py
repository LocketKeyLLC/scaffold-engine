"""§17.1290 — templates the drafter fills (design Phase 2a).

The second structural defect of 2026-10-02: the drafter re-invented the script
on every reask, and ~28 refusal markers chased the ways prose can get a known
shape wrong. The shapes recur — reach a VM over ssh, wait for a guest to
appear, run commands inside a container, install an OS unattended — so the
engine owns them here as deterministic, parameterized, PRE-GATED templates.
The model chooses nothing about the shape; it fills the one free parameter a
template has (the commands to run inside the guest), and the engine renders the
runbook in the exact form `frame_run` already parses. Every template passes
every gate — `tests/test_runbook_templates.py` renders each with dummy values
through `frame_run` and asserts ``refused == []`` — so a gate that refuses a
template is a template bug, fixed in one place.

The §17.1288 lessons are baked into the scripts: the guarded start, the
sweep before `ip neigh`, `|| true` on every lookup a wait expects to be empty,
`SSHPASS="$MASS_PASSWORD" sshpass -e ssh-copy-id`, sudo on stdin, the account
as a placeholder named after the guest, no fixed-address wait, the password
by name through the environment.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from app.modules.remote_cmd import Raw, script, sh_c

logger = logging.getLogger("scaffold")

TEMPLATE_MARK = "<!-- runbook-template:"
_TEMPLATE_MARK_RE = re.compile(r"<!-- runbook-template: ([a-z_]+) -->")
#: §17.1297 — the OS install is the VERB and the OS within one short span ("Install Ubuntu 22.04 on VM 106",
#: "install an operating system"), not any step whose text has "install" somewhere and "Ubuntu" elsewhere:
#: ADD65 "Verify QEMU Guest Agent responds on VM 106" was templated as an OS install.
#: §17.1496 — the one definition lives in runbook_inputs (shared with machine_truth + runbook_preconditions).
from app.modules.runbook_inputs import INSTALL_OS_RE as _INSTALL_OS_RE  # noqa: E402
#: host-side work ON a guest — the drafter's normal path handles these (a `qm set`, a resize, a start)
_HOST_SIDE_RE = re.compile(
    # §17.1304 — `resize` alone matched "resize2fs" in a step done INSIDE the guest (ADD84) and
    # pushed it off the agent template; host-side is resizing the DISK (`qm resize`, "resize VM 106's disk").
    r"\b(?:(?:qm|pct) resize|resize (?:the )?(?:vm \d+'?s? )?(?:disk|volume)|grow (?:the )?(?:vm \d+'?s? )?disk|boot order|attach|detach|re-attach|passthrough|hostpci|"
    r"snapshot|backup|clone|destroy|delete (?:the )?(?:vm|container)|create (?:a |the )?(?:vm|container|lxc)|"
    r"(?:re)?(?:start|stop|reboot|shutdown) (?:the )?(?:vm|container|ct|lxc)\b|set .*\b(?:cpu|cores|memory|ram)\b"   # §17.1620 — restart too
    # §17.1609c — a guest's RAM/CPU raised or lowered is the host's `qm set`: live (job 0fb4ea7f T4) "Expand ai-vm RAM:
    # Increase VM 110's RAM from 16 GB to …" matched nothing and was routed into the guest
    r"|(?:increase|raise|grow|expand|add|give|change|reduce|lower|bump)\s+(?:the\s+)?(?:(?:vm|ct)\s+\d+'?s?\s+|[\w-]+'?s?\s+)?(?:ram|memory|cpus?|cores|vcpus?)\b(?![\s_-]*limit)"
    # §17.1335 — `qm`, `pct`, `pvesm`, `pvesh` and `pveum` do not exist inside a guest, so a step
    # whose own text names one of them with a subcommand is host-side work. Live, after the host
    # rebooted, "Make the machines that serve the operator's goals start on boot" names
    # `qm set 106 --onboot 1` and `pct set 111 --onboot 1`; the list above knew `qm resize` and
    # `set … cpu|memory`, so the step was drafted as an ssh INTO VM 106 and then refused four
    # times by its own preconditions. `pct exec` / `qm guest exec` are excluded: those are how the
    # host reaches INSIDE a guest, and the in-guest signal decides those steps.
    r"|(?:qm|pct|pvesm|pvesh|pveum)\s+(?!exec\b|guest\b)[a-z][a-z-]{1,14}\b)", re.I)
_SUBJECT_RE = re.compile(r"\b(?:VM|CT|LXC|container|guest)\s*(?:#\s*)?(\d{3,5})\b", re.I)
#: §17.1291 — a step about the guest's CONSOLE is host-side work on its serial socket, not an ssh
#: §17.1298 — the console is the TASK ("read VM 106's serial console", "peek at the console"), not a word in
#: the step's history: ADD82's description says "done at the console" (stale, corrected) and was templated as a
#: console read. The verb and the console within one span, or the socket itself.
_CONSOLE_RE = re.compile(
    r"\b(?:read|reading|capture|capturing|watch|watching|peek at|look at|show|print|dump)\b.{0,40}\b(?:serial )?console\b"
    r"|\bconsole (?:output|log|screen)\b|\bserial0: socket\b|\bsocat\b|qemu-server/\d+\.serial", re.I)
#: §17.1292 — "capture the boot", "boot log", "reset … console": the console WHILE the guest boots
_BOOT_WATCH_RE = re.compile(r"\b(?:boot (?:log|console|messages)|capture .{0,40}boot|watch .{0,40}boot|reset .{0,60}console)\b", re.I)
_FENCE_RE = re.compile(r"```[a-zA-Z]*[ \t]*\n(.*?)```", re.S)


@dataclass
class Param:
    name: str
    source: str            # "subject" | "truth" | "operator" | "model" | "default"
    hint: str = ""
    default: str = ""


@dataclass
class Template:
    name: str
    title: str
    applies: Callable[[dict, Optional[object]], bool]
    params: list[Param]
    files: dict[str, str]              # path -> body, with {NAME} placeholders
    run: str | list[str]               # the command(s) under ## Run this -- each gets the runner's 180 s budget
    verify: list[str] = field(default_factory=list)
    risk: str = ""


# ───── the shared wait: sweep the bridge's /24, read the neighbour table for the MAC, up to 12 × 10 s
WAIT_FOR_ADDRESS = r'''
wait_for_address() {
    # $1 = MAC (any case), $2 = seconds to wait (default 130: a supervised command has 180). Prints the address, or nothing.
    local mac net ip deadline
    mac="$(printf '%s' "$1" | tr 'A-F' 'a-f')"
    deadline=$(( SECONDS + ${2:-130} ))
    net="$(ip -4 route get 1 | sed -n 's/.* src \([0-9.]*\)\.[0-9]*.*/\1/p' || true)"
    while [ "$SECONDS" -lt "$deadline" ]; do
        if command -v nmap >/dev/null 2>&1; then
            # §17.1295 -- nmap's ARP scan uses its OWN raw sockets: it never populates the kernel's
            # neighbour table, so `ip neigh` after it stayed empty while the guest answered (live, VM 106
            # at 192.168.50.106 for an hour). Read nmap's own report for the MAC instead.
            ip="$(nmap -sn "$net.0/24" 2>/dev/null | tr -d '\r' | awk -v m="$mac" '
                /^Nmap scan report for/ { ip=$NF; gsub(/[()]/, "", ip) }
                tolower($0) ~ "mac address: " m { print ip; exit }' || true)"
        else
            for h in $(seq 1 254); do ping -c 1 -W 1 "$net.$h" >/dev/null 2>&1 & done; wait
            ip="$(ip neigh show | grep -i "$mac" | awk '{print $1}' | head -n 1 || true)"
        fi
        if [ -n "$ip" ]; then printf '%s\n' "$ip"; return 0; fi
        sleep 8
    done
    return 1
}
'''.strip("\n")


INSTALL_OS_CLOUDINIT = Template(
    name="install_os_cloudinit",
    title="Install Ubuntu unattended on VM {GID} (cloud image + cloud-init)",
    applies=lambda node, truth: _subject_kind(node, truth) == "vm" and bool(_INSTALL_OS_RE.search(_text(node))),
    params=[
        Param("GID", "subject"),
        Param("GUEST_USER", "operator", "the account to create inside the guest (the operator logs in with it; sudo)"),
        Param("IMAGE_URL", "default", default="https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-amd64.img"),
        Param("IMAGE_FILE", "default", default="/var/lib/vz/template/jammy-server-cloudimg-amd64.img"),
        Param("DISK_SIZE", "default", default="100G"),
        Param("NAMESERVER", "default", default="192.168.1.1"),
        Param("IPCONFIG", "pin", default="ip=dhcp"),   # §17.1290d — a pinned <GUEST>_IP becomes ip=<addr>/24,gw=<GATEWAY>
        Param("GATEWAY", "default", default="192.168.1.1"),
        Param("PUBKEY", "default", default="/root/.ssh/id_rsa.pub"),
        Param("EXPECT", "default", default="Ubuntu 22.04"),
    ],
    files={"/tmp/install_os_{GID}.sh": r"""#!/usr/bin/env bash
# Unattended Ubuntu install on VM {GID}: cloud image + the Proxmox cloud-init drive. No console at any point.
# §17.1290c -- in PHASES, one command each, because a supervised command has 180 seconds: prepare | swap | boot | check.
set -uo pipefail
GID={GID}
IMAGE_URL="{IMAGE_URL}"
IMAGE_FILE="{IMAGE_FILE}"
DISK_SIZE="{DISK_SIZE}"
USER_NAME="${GUEST_USER}"
PUBKEY="{PUBKEY}"
PHASE="${1:-all}"

""" + WAIT_FOR_ADDRESS + r"""

vm_mac() { qm config "$GID" | sed -n 's/^net0: [a-z0-9]*=\([0-9A-Fa-f:]*\).*/\1/p' | head -n 1 || true; }

phase_prepare() {
    # the image, once; resumable, bounded to the command's budget -- an incomplete download is kept and finished on the next run
    if [ -s "$IMAGE_FILE" ] && [ "$(stat -c %s "$IMAGE_FILE")" -gt 300000000 ] && qemu-img info "$IMAGE_FILE" >/dev/null 2>&1; then
        echo "image present: $IMAGE_FILE"; return 0
    fi
    curl -fL -C - --retry 2 --max-time 165 -o "$IMAGE_FILE" "$IMAGE_URL"
    rc=$?
    if [ "$rc" -ne 0 ] || ! qemu-img info "$IMAGE_FILE" >/dev/null 2>&1; then
        echo "download incomplete (curl exit $rc; $(stat -c %s "$IMAGE_FILE" 2>/dev/null || echo 0) bytes kept): run this step again to resume"
        return 1
    fi
    echo "image downloaded: $IMAGE_FILE"
}

phase_swap() {
    # §17.1290d -- idempotency FIRST: a rerun must never stop a guest whose swap is already done (live, it did,
    # mid-first-boot). The cloud-init drive is the last thing this phase writes, so its presence means all of it.
    if qm config "$GID" | grep -q '^ide2: local-lvm:vm-'"$GID"'-cloudinit'; then
        if qm config "$GID" | grep -qxF 'ipconfig0: {IPCONFIG}'; then
            echo "cloud-init drive already present: the swap was done on an earlier run"; return 0
        fi
        # the address plan changed (dhcp -> a pinned static, say): reseed and let the boot phase start it afresh
        qm set "$GID" --ipconfig0 "{IPCONFIG}" >/dev/null || { echo "FAILED: qm set ipconfig0"; return 1; }
        qm status "$GID" | grep -q running && qm stop "$GID"
        echo "cloud-init reseeded with ipconfig0 {IPCONFIG}; the boot phase starts VM $GID again"; return 0
    fi
    # the VM must be stopped to swap its disk
    qm status "$GID" | grep -q running && qm stop "$GID"
    for i in 1 2 3 4 5 6 7 8 9 10 11 12; do qm status "$GID" | grep -q stopped && break; sleep 5; done
    OLD_DISK="$(qm config "$GID" | sed -n 's/^scsi0: \([^,]*\),.*/\1/p' | head -n 1 || true)"
    qm importdisk "$GID" "$IMAGE_FILE" local-lvm >/dev/null || { echo "FAILED: qm importdisk"; return 1; }
    NEW_DISK="$(qm config "$GID" | sed -n 's/^unused[0-9]*: \(local-lvm:vm-'"$GID"'-disk-[0-9]*\)$/\1/p' | tail -n 1 || true)"
    if [ -z "$NEW_DISK" ]; then echo "FAILED: the imported disk did not appear as unusedN in qm config $GID"; return 1; fi
    echo "imported $NEW_DISK (old boot disk: ${OLD_DISK:-none})"
    qm set "$GID" --scsihw virtio-scsi-pci --scsi0 "$NEW_DISK" --boot order=scsi0 >/dev/null || { echo "FAILED: qm set scsi0"; return 1; }
    qm resize "$GID" scsi0 "$DISK_SIZE" >/dev/null || { echo "FAILED: qm resize"; return 1; }
    if [ -n "$OLD_DISK" ] && [ "$OLD_DISK" != "$NEW_DISK" ]; then
        OLD_SLOT="$(qm config "$GID" | grep -F ": $OLD_DISK" | grep -oE '^unused[0-9]+' | head -n 1 || true)"
        [ -n "$OLD_SLOT" ] && qm set "$GID" --delete "$OLD_SLOT" >/dev/null
        pvesm free "$OLD_DISK" >/dev/null 2>&1 || true
    fi
    # the cloud-init drive and its seed: account, password by NAME, this host's key, DHCP
    qm set "$GID" --ide2 local-lvm:cloudinit --ciuser "$USER_NAME" --cipassword "$MASS_PASSWORD" \
        --sshkeys "$PUBKEY" --ipconfig0 "{IPCONFIG}" --nameserver {NAMESERVER} --agent 1 --serial0 socket --vga serial0 >/dev/null \
        || { echo "FAILED: qm set cloud-init"; return 1; }
    echo "disk swapped and cloud-init seeded on VM $GID"
}

phase_boot() {
    qm status "$GID" | grep -q running || qm start "$GID" || { echo "FAILED: qm start"; return 1; }
    MAC="$(vm_mac)"
    IP="$(wait_for_address "$MAC" || true)"
    if [ -z "$IP" ]; then echo "FAILED: VM $GID (MAC $MAC) did not appear on the network"; return 1; fi
    echo "VM $GID is at $IP"
}

phase_check() {
    MAC="$(vm_mac)"
    IP="$(wait_for_address "$MAC" 40 || true)"
    if [ -z "$IP" ]; then echo "FAILED: VM $GID (MAC $MAC) is not on the network"; return 1; fi
    OUT=""
    while [ "$SECONDS" -lt 150 ]; do
        OUT="$(ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new "$USER_NAME@$IP" 'lsb_release -ds' 2>/dev/null || true)"
        if [ -n "$OUT" ]; then break; fi
        sleep 10
    done
    case "$OUT" in *"{EXPECT}"*) echo "OK: $OUT on VM $GID at $IP";; *) echo "FAILED: ssh to $USER_NAME@$IP did not answer with {EXPECT} (got: ${OUT:-nothing})"; return 1;; esac
}

case "$PHASE" in
    prepare) phase_prepare;;
    swap)    phase_swap;;
    boot)    phase_boot;;
    check)   phase_check;;
    all)     phase_prepare && phase_swap && phase_boot && phase_check;;
    *)       echo "unknown phase: $PHASE"; exit 2;;
esac
"""},  # noqa: S108 — a path in command text run on a remote machine, not a file the engine opens
    run=[f'MASS_PASSWORD="$MASS_PASSWORD" GUEST_USER="<{{GUEST_USER_NAME}}>" bash /tmp/install_os_{{GID}}.sh {ph}'
         for ph in ("prepare", "swap", "boot", "check")],
    verify=["qm config {GID} | grep -E '^(scsi0|ide2|boot):'", "qm status {GID}"],
    risk="Stops VM {GID}, replaces its (never-written) boot disk with the imported cloud image, frees the old volume.",
)


#: §17.1744 — boot phases before `start`: a cold VM gets three runner budgets (~7 min) to answer ssh; a running one
#: answers the first at once.
_BOOT_PHASES = 3


def _reach_phase(phase: str) -> str:
    return f'MASS_PASSWORD="$MASS_PASSWORD" GUEST_USER="<{{GUEST_USER_NAME}}>" bash /tmp/in_vm_{{GID}}.sh {phase}'


def _reach_run(waits: int) -> list[str]:
    """The ssh template's phases: boots, start, `waits` waits, last (§17.1613, §17.1744)."""
    return ([_reach_phase("boot")] * _BOOT_PHASES + [_reach_phase("start")] + [_reach_phase("wait")] * waits
            + [_reach_phase("last")])

REACH_VM_SSH_AND_RUN = Template(
    name="reach_vm_ssh_and_run",
    title="Run commands inside VM {GID} over ssh",
    applies=lambda node, truth: _subject_kind(node, truth) == "vm" and not _INSTALL_OS_RE.search(_text(node))
                                and not host_side_only(node) and not _CONSOLE_RE.search(_text(node))
                                and not getattr(truth, "agent", False),
    params=[
        Param("GID", "subject"),
        Param("STEP", "node_key"),
        Param("GUEST_USER", "operator", "the account inside the guest that has sudo (the operator logs in with it)"),
        Param("REMOTE_COMMANDS", "model", "the commands to run inside the guest, as root, one per line"),
        Param("NEEDS_KEY", "truth", default="yes"),
    ],
    # §17.1613 — DETACHED, like the container and agent templates (§17.1317): the step's commands run inside the
    # guest as a transient systemd unit, started by one runner call and waited on across several, each inside the
    # runner's 180 s budget. Live (job 0fb4ea7f T9 "Install Ollama server", 2026-10-15): `docker compose up -d` pulling
    # the image ran past 180 s in the single ssh call this template made, and the run was cut ("timed out after 180s").
    files={"/tmp/in_vm_{GID}.sh": r"""#!/usr/bin/env bash
# Reach VM {GID} over ssh and run this step's commands inside it as root, detached (start | wait | last).
set -uo pipefail
GID={GID}
USER_NAME="${GUEST_USER}"
UNIT="scaffold-{STEP}"
IPFILE=/tmp/in_vm_{GID}.ip

""" + WAIT_FOR_ADDRESS + r"""

SSHO="-o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new"
# §17.1625 -- `check '<cmd>'`: ONE read-only check INSIDE the guest, as root, for the step's own "Done when" checks
# (live, job 0fb4ea7f T18: `head -n 40 /opt/scaffold-engine/PLACEMENT.md` ran on the HOST and failed). No setup: it
# never starts the VM, looks for an address or copies a key -- a check may run before the block is approved.
if [ "${1:-}" = check ]; then
    IP="$(cat "$IPFILE" 2>/dev/null || true)"
    [ -n "$IP" ] || { echo "FAILED: no address recorded for VM $GID yet (no step has reached it over ssh)"; exit 1; }
    ssh $SSHO "$USER_NAME@$IP" "sudo -S -p '' bash -c $(printf '%q' "exec </dev/null; ${2:-true}")" <<< "$MASS_PASSWORD"
    exit $?
fi
# §17.1744 -- `boot`: start the VM and wait for it to answer, in its OWN phases, each inside the runner's 180 s. Live
# (job 0fb4ea7f RD28, 2026-10-22, after a host crash): VM 110 was stopped, and `start` had to boot it, sweep for its
# address and reach it before it could launch anything -- the runner killed it at 180 s and the step failed with
# nothing started. A boot that is not finished is not a failure: it says so and the next `boot` keeps waiting.
if [ "${1:-}" = boot ]; then
    qm status "$GID" | grep -q running || { qm start "$GID" && echo "started VM $GID"; }
    IP="$(cat "$IPFILE" 2>/dev/null || true)"
    if [ -z "$IP" ]; then echo "VM $GID is running; its address is found by the start phase"; exit 0; fi
    deadline=$(( SECONDS + ${BOOT_WAIT:-150} ))
    while [ "$SECONDS" -lt "$deadline" ]; do
        if ssh $SSHO "$USER_NAME@$IP" true >/dev/null 2>&1; then echo "VM $GID answers ssh at $IP"; exit 0; fi
        sleep 5
    done
    echo "STILL BOOTING: VM $GID does not answer ssh at $IP yet (the next phase keeps waiting)"; exit 0
fi
qm status "$GID" | grep -q running || qm start "$GID"
IP="$(cat "$IPFILE" 2>/dev/null || true)"
if [ -z "$IP" ] || ! ssh $SSHO "$USER_NAME@$IP" true >/dev/null 2>&1; then
    MAC="$(qm config "$GID" | sed -n 's/^net0: [a-z0-9]*=\([0-9A-Fa-f:]*\).*/\1/p' | head -n 1 || true)"
    IP="$(wait_for_address "$MAC" || true)"
    if [ -z "$IP" ]; then echo "FAILED: VM $GID (MAC $MAC) did not appear on the network"; exit 1; fi
    echo "VM $GID is at $IP"
    # §17.1299 -- probe key auth FIRST: a cloud-init install already seeded this host's key (--sshkeys) and a cloud
    # image refuses password auth, so a blind ssh-copy-id would fail on a guest that is perfectly reachable.
    if ssh $SSHO "$USER_NAME@$IP" true >/dev/null 2>&1; then
        echo "key auth works for $USER_NAME@$IP"
    elif [ "{NEEDS_KEY}" = "yes" ]; then
        command -v sshpass >/dev/null 2>&1 || apt-get install -y sshpass >/dev/null
        SSHPASS="$MASS_PASSWORD" sshpass -e ssh-copy-id -o StrictHostKeyChecking=accept-new "$USER_NAME@$IP" >/dev/null \
            || { echo "FAILED: ssh-copy-id to $USER_NAME@$IP was refused (wrong account or password, or password auth is off in the guest)"; exit 1; }
    else
        echo "FAILED: key auth to $USER_NAME@$IP was refused and no password path is allowed here"; exit 1
    fi
    printf '%s\n' "$IP" > "$IPFILE"
fi
# one root command inside the guest; sudo reads the password from the first line of stdin
# §17.2033 -- and the command reads NOTHING from it: on a guest whose sudo needs no password (NOPASSWD, a cloud image's
# default user) sudo leaves the password line unread, and a command that reads stdin would receive it
gsu() { ssh $SSHO "$USER_NAME@$IP" "sudo -S -p '' bash -c $(printf '%q' "exec </dev/null; $1")" <<< "$MASS_PASSWORD" 2>/dev/null; }
cat > /tmp/in_vm_{GID}_remote.sh <<'REMOTE'
{STRICT}
export DEBIAN_FRONTEND=noninteractive
{REMOTE_COMMANDS}
REMOTE
case "${1:-start}" in
  start)
    # §17.2033 -- the script and the password never share a stream. This was ONE stdin, "password\nscript", into
    # `sudo -S tee`, which assumed sudo consumes line 1: on a NOPASSWD guest sudo reads nothing, so tee wrote the
    # password as the script's first line -- a root-owned file holding the secret, run as a command whose
    # "command not found" names it in the step's log. The script goes in as the guest user (no sudo, umask 077),
    # and sudo's stdin is the password alone, which a NOPASSWD sudo simply leaves unread.
    ssh $SSHO "$USER_NAME@$IP" "umask 077 && cat > .scaffold_step.sh" < /tmp/in_vm_{GID}_remote.sh \
      && ssh $SSHO "$USER_NAME@$IP" "sudo -S -p '' install -m 600 .scaffold_step.sh /root/.scaffold_step.sh; rc=\$?; rm -f .scaffold_step.sh; exit \$rc" <<< "$MASS_PASSWORD" \
      || { echo "FAILED: could not write the step's script into VM $GID"; exit 1; }
    gsu "systemctl stop $UNIT 2>/dev/null; systemctl reset-failed $UNIT 2>/dev/null; rm -f /root/.scaffold_step.log /root/.scaffold_step.err /root/.scaffold_step.reported /root/.scaffold_step.rc; true" >/dev/null
    gsu "systemd-run --unit $UNIT --collect -p StandardOutput=append:/root/.scaffold_step.log -p StandardError=append:/root/.scaffold_step.err bash -c 'bash /root/.scaffold_step.sh; echo \$? > /root/.scaffold_step.rc'" >/dev/null \
      || { echo "FAILED: could not start $UNIT inside VM $GID (is systemd running in the guest?)"; exit 1; }
    echo "started $UNIT inside VM $GID"
    ;;&
  start|wait|last)
    deadline=$(( SECONDS + 150 ))
    while [ "$SECONDS" -lt "$deadline" ]; do
      state="$(gsu "systemctl is-active $UNIT" | tr -d '[:space:]')"
      case "$state" in
        active|activating|reloading|deactivating) sleep 5 ;;
        *) break ;;
      esac
    done
    state="$(gsu "systemctl is-active $UNIT" | tr -d '[:space:]')"
    if [ "$state" = "active" ] || [ "$state" = "activating" ]; then
      if [ "${1:-start}" = "last" ]; then echo "FAILED: $UNIT is still running after the whole wait budget; the step did not finish"; gsu "tail -n 20 /root/.scaffold_step.log"; exit 1; fi
      echo "STILL RUNNING: $UNIT inside VM $GID (waited 150 s more; the next command keeps waiting)"; gsu "tail -n 3 /root/.scaffold_step.log"; exit 0
    fi
    # §17.1490 -- the step's OWN exit code, saved by the unit (`--collect` discards a failed unit's result)
    code="$(gsu "cat /root/.scaffold_step.rc 2>/dev/null" | tr -d '[:space:]')"
    # §17.1327 -- the log belongs to the phase that SAW the unit finish
    if [ -z "$(gsu "cat /root/.scaffold_step.reported 2>/dev/null")" ]; then
      gsu "echo done > /root/.scaffold_step.reported" >/dev/null
      gsu "n=\$(cat /root/.scaffold_step.log 2>/dev/null | wc -l); [ \"\${n:-0}\" -gt 300 ] && echo \"[CUT: the step printed \$n lines; only the last 300 are kept]\"; tail -n 300 /root/.scaffold_step.log 2>/dev/null"
      gsu "tail -n 20 /root/.scaffold_step.err 2>/dev/null" >&2
    else
      echo "(the log was printed by the phase that saw $UNIT finish)"
    fi
    if [ "$code" = "0" ]; then echo "$UNIT finished (exit 0)"; exit 0; fi
    echo "FAILED: $UNIT ended with exit=${code:-none recorded (the step did not finish)}"; exit "${code:-1}"
    ;;
  *) echo "unknown phase: $1"; exit 2;;
esac
"""},  # noqa: S108 — a path in command text run on a remote machine, not a file the engine opens
    run=_reach_run(7),
    verify=["qm status {GID}"],
    risk="Runs this step's commands as root inside VM {GID} (detached, waited on); copies this host's key into the guest first.",
)


#: §17.1618 — "deploy the scaffold engine (its services / stack) in VM N": the engine deploying ITSELF
_DEPLOY_ENGINE_RE = re.compile(r"\b(?:re)?deploy(?:s|ing)?\b[^.\n]{0,40}(?:(?<![/\w-])scaffold[- ]engine|\bthe engine|\bengine(?:'s)?\s+(?:services|stack))\b", re.I)
#: §17.1635 — a backticked span is a command or a path the step QUOTES, not what it asks for


def asks_to_deploy_the_engine(node: dict) -> bool:
    """§17.1635 — the step asks to deploy the engine itself. Judged on its prose: live (job 0fb4ea7f PLF1, "correct the
    stale lines of PLACEMENT.md"), "(the redeploy command) becomes `cd /opt/scaffold-engine && …`" picked the deploy
    template with EMPTY settings -- approving it would have redeployed the server and corrected nothing."""
    return bool(_DEPLOY_ENGINE_RE.search(re.sub(r"`[^`\n]*`", " ", _text(node))))
#: a settings line in the step's own text: KEY=VALUE (the engine's .env keys and the deploy script's own)
_SETTING_LINE_RE = re.compile(r"^\s*`?([A-Z][A-Z0-9_]{1,60})=([^\s`]+)`?\s*$", re.M)
_SECRETISH_RE = re.compile(r"KEY|PASSWORD|SECRET|TOKEN|PASS\b")
SCAFFOLD_REPO_URL = os.environ.get("SCAFFOLD_REPO_URL", "https://github.com/LocketKeyLLC/scaffold-engine.git")


def deploy_settings(node: dict) -> list[str]:
    """§17.1618 — the KEY=VALUE lines the step's own text gives for this guest's engine (models, LAN, Ollama dir).
    A name that looks like a secret is never carried: the guest generates its own secrets (bootstrap.sh)."""
    text = " \n".join(str((node or {}).get(k) or "") for k in ("description", "prompt_template"))
    out: list[str] = []
    for m in _SETTING_LINE_RE.finditer(text):
        k, v = m.group(1), m.group(2)
        if _SECRETISH_RE.search(k) or any(line.startswith(k + "=") for line in out):
            continue
        out.append(f"{k}={v}")
    return out


def deploy_engine_commands(node: dict) -> str:
    """§17.1618 — the in-guest commands that put THIS engine on a guest: clone/update the repo at
    SCAFFOLD_DEPLOY_REF, write the step's settings, run scripts/deploy_on_guest.sh (bootstrap, network, LAN gate,
    local models, build + start, /health)."""
    ref = os.environ.get("SCAFFOLD_DEPLOY_REF", "main") or "main"
    settings = "\n".join(deploy_settings(node))
    return "\n".join([
        "command -v git >/dev/null 2>&1 || apt-get install -y git",
        f"[ -d /opt/scaffold-engine/.git ] || git clone --quiet {SCAFFOLD_REPO_URL} /opt/scaffold-engine",
        "git -C /opt/scaffold-engine fetch --quiet origin",
        f"git -C /opt/scaffold-engine checkout --quiet --detach origin/{ref} 2>/dev/null || "
        f"git -C /opt/scaffold-engine checkout --quiet --detach {ref}",
        "git -C /opt/scaffold-engine log -1 --format='deploying %h %s'",
        "cat > /root/scaffold-deploy.env <<'SETTINGS'",
        settings,
        "SETTINGS",
        "bash /opt/scaffold-engine/scripts/deploy_on_guest.sh /root/scaffold-deploy.env",
    ])


DEPLOY_SCAFFOLD_ENGINE = Template(
    name="deploy_scaffold_engine",
    title="Deploy the scaffold engine itself inside VM {GID}",
    applies=lambda node, truth: _subject_kind(node, truth) == "vm" and asks_to_deploy_the_engine(node)
                                and not host_side_only(node),
    params=[p for p in REACH_VM_SSH_AND_RUN.params if p.name != "REMOTE_COMMANDS"]
           + [Param("REMOTE_COMMANDS", "default", "the engine's own deploy (§17.1618)", "")],
    files=dict(REACH_VM_SSH_AND_RUN.files),
    # a first build (the engine image, OWUI, Milvus pulls) outlasts the usual seven waits: thirty, ~75 min
    run=_reach_run(30),          # §17.1744 — the boots and the start, then thirty waits, then the last
    verify=["qm status {GID}"],
    risk="Clones this engine's repository into VM {GID} (/opt/scaffold-engine), generates its secrets there, builds and "
         "starts its stack; a second run keeps the secrets and re-applies the settings.",
)


#: §17.1303 — a VM whose guest agent answers is reached through the agent: no ssh, no
#: account, no key, no address. Live, ADD84 (agent up since ADD82) drew an ssh block to
#: `<PALWORLD_USER>@192.168.50.127` -- another guest's old address, with a placeholder no
#: pin filled -- because REACH_VM_SSH_AND_RUN steps aside once the agent is up and
#: nothing owned that shape. The verify runs INSIDE the guest too, so §17.1302 can read it.
RUN_IN_VM_VIA_AGENT = Template(
    name="run_in_vm_via_agent",
    title="Run commands inside VM {GID} through its guest agent",
    applies=lambda node, truth: _subject_kind(node, truth) == "vm" and bool(getattr(truth, "agent", False))
                                and not _INSTALL_OS_RE.search(_text(node)) and not host_side_only(node)
                                and not _CONSOLE_RE.search(_text(node)) and not _BOOT_WATCH_RE.search(_text(node)),
    params=[
        Param("GID", "subject"),
        Param("STEP", "node_key"),
        Param("REMOTE_COMMANDS", "model", "the commands to run inside the guest, as root, one per line"),
        Param("VERIFY_INSIDE", "model", "ONE read-only command to run inside the guest whose output shows this step's "
                                        "goal is met (for example `df -h /`, `systemctl is-active nginx`, `dpkg -l curl`)"),
    ],
    files={"/tmp/in_vm_{GID}_agent.sh": '#!/usr/bin/env bash\n# Run this step\'s commands inside VM {GID} through its QEMU guest agent: no ssh, no account, no key, no address.\nset -uo pipefail\nGID={GID}\nqm status "$GID" | grep -q running || qm start "$GID"\nfor i in $(seq 1 12); do qm agent "$GID" ping >/dev/null 2>&1 && break; sleep 5; done\nqm agent "$GID" ping >/dev/null 2>&1 || { echo "FAILED: the guest agent in VM $GID did not answer within 60 s"; exit 1; }\ncat > /tmp/in_vm_{GID}_remote.sh <<\'REMOTE\'\n{STRICT}\nexport DEBIAN_FRONTEND=noninteractive\n{REMOTE_COMMANDS}\nREMOTE\n\n# §17.1317 — long work runs DETACHED inside the guest as a transient systemd unit and is\n# waited on across several commands, each inside the runner\'s 180 s budget. Live, T23\'s\n# SteamCMD install (several GB) could never fit one command; `qm guest exec --timeout 110`\n# would have cut it the same way ssh did.\nUNIT="scaffold-{STEP}"\n# §17.1319 -- the agent answers JSON {exitcode, out-data}; every read below wants the TEXT inside it. Live, the\n# first detached run compared `systemctl is-active` against the JSON blob and `exit`ed on one ("numeric argument required").\nginfo() { qm guest exec "$GID" --timeout 60 -- bash -c "$1" 2>/dev/null | python3 -c "import json,sys\nt=sys.stdin.read()\ntry: d=json.loads(t or \'{}\')\nexcept Exception: d={}\nsys.stdout.write(d.get(\'out-data\') or \'\')"; }\ncase "${1:-start}" in\n  start)\n    qm guest exec "$GID" --timeout 60 --pass-stdin 1 -- bash -c "cat > /root/.scaffold_step.sh" < /tmp/in_vm_{GID}_remote.sh >/dev/null \\\n      || { echo "FAILED: could not write the script into VM $GID through the agent"; exit 1; }\n    ginfo "systemctl stop $UNIT 2>/dev/null; systemctl reset-failed $UNIT 2>/dev/null; rm -f /root/.scaffold_step.log /root/.scaffold_step.err /root/.scaffold_step.reported /root/.scaffold_step.rc; true" >/dev/null\n    ginfo "systemd-run --unit $UNIT --collect -p StandardOutput=append:/root/.scaffold_step.log -p StandardError=append:/root/.scaffold_step.err bash -c \'bash /root/.scaffold_step.sh; echo \\$? > /root/.scaffold_step.rc\'" >/dev/null \\\n      || { echo "FAILED: could not start $UNIT inside $GID (is systemd running in the guest?)"; exit 1; }\n    echo "started $UNIT inside $GID"\n    ;;&\n  start|wait|last)\n    deadline=$(( SECONDS + 165 ))\n    while [ "$SECONDS" -lt "$deadline" ]; do\n      state="$(ginfo "systemctl is-active $UNIT" | tr -d \'[:space:]\')"\n      case "$state" in\n        active|activating|reloading|deactivating) sleep 5 ;;\n        *) break ;;\n      esac\n    done\n    state="$(ginfo "systemctl is-active $UNIT" | tr -d \'[:space:]\')"\n    if [ "$state" = "active" ] || [ "$state" = "activating" ]; then\n      if [ "${1:-start}" = "last" ]; then echo "FAILED: $UNIT is still running after the whole wait budget; the step did not finish"; ginfo "tail -n 20 /root/.scaffold_step.log"; exit 1; fi\n      echo "STILL RUNNING: $UNIT inside $GID (waited 165 s more; the next command keeps waiting)"; ginfo "tail -n 3 /root/.scaffold_step.log"; exit 0\n    fi\n    # §17.1490 -- the exit code of the step ITSELF, saved by the unit: `--collect` discards a FAILED unit, and systemctl then\n    # reports the defaults (Result=success, ExecMainStatus=0) -- live, the ADD160 apt 404 was reported "finished (exit 0)".\n    code="$(ginfo "cat /root/.scaffold_step.rc 2>/dev/null" | tr -d \'[:space:]\')"\n    result=""\n    # §17.1327 -- the log belongs to the phase that SAW the unit finish. Live, T23\'s eight\n    # wait phases each re-printed the whole SteamCMD tail; the record carried it eight times.\n    if [ -z "$(ginfo "cat /root/.scaffold_step.reported 2>/dev/null")" ]; then\n      ginfo "echo done > /root/.scaffold_step.reported" >/dev/null\n      ginfo "n=\\$(cat /root/.scaffold_step.log 2>/dev/null | wc -l); [ \\"\\${n:-0}\\" -gt 300 ] && echo \\"[CUT: the step printed \\$n lines; only the last 300 are kept]\\"; tail -n 300 /root/.scaffold_step.log 2>/dev/null"\n      ginfo "cat /root/.scaffold_step.err 2>/dev/null | tail -n 20" >&2\n    else\n      echo "(the log was printed by the phase that saw $UNIT finish)"\n    fi\n    if [ "$code" = "0" ]; then echo "$UNIT finished (exit 0)"; exit 0; fi\n    echo "FAILED: $UNIT ended with exit=${code:-none recorded (the step did not finish)}"; exit "${code:-1}"\n    ;;\n  *) echo "unknown phase: $1"; exit 2;;\nesac\n'},  # noqa: S108 — a path in command text run on a remote machine, not a file the engine opens
    run=['bash /tmp/in_vm_{GID}_agent.sh start', 'bash /tmp/in_vm_{GID}_agent.sh wait', 'bash /tmp/in_vm_{GID}_agent.sh wait', 'bash /tmp/in_vm_{GID}_agent.sh wait', 'bash /tmp/in_vm_{GID}_agent.sh wait', 'bash /tmp/in_vm_{GID}_agent.sh wait', 'bash /tmp/in_vm_{GID}_agent.sh wait', 'bash /tmp/in_vm_{GID}_agent.sh wait', 'bash /tmp/in_vm_{GID}_agent.sh last'],   # §17.1317 — start, then wait x7, then last
    # §17.1304 — the inside check ALONE: `qm agent ping` prints nothing, and a check that cannot speak to the
    # goal is an `unknown` that keeps §17.1302 from recording an already-met step.
    verify=['qm guest exec {GID} -- bash -c "{VERIFY_INSIDE}"'],   # §17.1496 — the check is escaped for this double-quoted slot at render
    risk="Runs this step's commands as root inside VM {GID} through its guest agent.",
)


#: §17.1322 — a Steam dedicated server (Palworld, Valheim, …) is one shape: SteamCMD as a dedicated
#: user, bootstrap, `app_update <id>`, a unit on the start script the download leaves. Live, the agent
#: draw flipped between this and Ubuntu's `steamcmd` package (licence prompt, no game) four times in a
#: row once its own failed attempt was in view. The engine owns the shape; the model fills nothing unless
#: the app id is in nothing the engine holds.
_STEAM_RE = re.compile(r"\b(?:steamcmd|steam\s+(?:dedicated\s+)?server|dedicated\s+server|app_update|palworld|valheim|satisfactory|"
                       r"rust\s+server|ark\s+(?:server|survival)|cs2\s+server|project\s+zomboid|v\s*rising|enshrouded|7\s*days\s+to\s+die)\b", re.I)
_APP_ID_RE = re.compile(r"(?:app_update|app\s*id|appid)\D{0,12}(\d{4,8})", re.I)
_KNOWN_APPS = {"palworld": "2394010", "valheim": "896660", "satisfactory": "1690800", "rust": "258550", "enshrouded": "2278520",
               "ark": "376030", "zomboid": "380870", "v rising": "1829350", "7 days": "294420", "cs2": "730"}
_GAME_RE = re.compile(r"\b(palworld|valheim|satisfactory|rust|enshrouded|ark|zomboid|v\s*rising|7\s*days|cs2)\b", re.I)
#: §17.1339 — a GAME word that is not half of a guest's name. Live, "Install the
#: control panel's public key on VM 106 (palworld-server)" matched
#: `install … palworld … server`: the guest's own name supplied both halves, and the
#: frame came back as a 4.6 GB SteamCMD install with Run suggested. A hyphenated
#: `palworld-server` is a NAME; `the PalWorld dedicated server` is a game.
_GAME_WORD = (r"(?:palworld|valheim|satisfactory|rust|enshrouded|ark|zomboid|v\s*rising|7\s*days|cs2)"
              r"(?!\s*-\s*server)")
_SERVER_WORD = r"(?<!-)(?<!-\s)\bserver\b"
#: §17.1339 — and the step's own OBJECT. A key, a certificate, a driver, a package
#: or an agent is not a game server, however the guest is named.
_NOT_A_GAME_OBJECT_RE = re.compile(
    r"\b(?:ssh\s+key|public\s*key|keypair|key\s+pair|authorized_keys|certificate|cert\b|driver|"
    r"guest\s+agent|qemu-guest-agent|nameserver|package|apt\b|firewall|nginx|caddy|reverse\s+proxy)\b", re.I)
_STEAM_TITLE_RE = re.compile(
    r"(?i)(?:\b(?:install|set\s*up|deploy)\b.*\b(?:steamcmd|dedicated\s+server|app_update)\b"
    r"|\b(?:install|set\s*up|deploy)\b.*\b" + _GAME_WORD + r"\b.*" + _SERVER_WORD
    + r"|\b" + _GAME_WORD + r"\b.*" + _SERVER_WORD + r".*\binstall)")


def names_a_game_install(title: str) -> bool:
    """§17.1339 — does this TITLE name the install of a game server?

    Not when the only game word is half of the guest's name, and not when the
    step's object is something else entirely (a key, a driver, an agent).
    """
    t = str(title or "")
    if _NOT_A_GAME_OBJECT_RE.search(t):
        return False
    return bool(_STEAM_TITLE_RE.search(t))


def derive_param(name: str, node: dict) -> str:
    """§17.1322 — APP_ID / GAME from the step's text, its last attempt's record and its research."""
    texts = " ".join(str((node or {}).get(k) or "") for k in ("title", "description", "output_text", "last_verification_reason", "research"))
    if name == "GAME":
        m = _GAME_RE.search(_text(node))
        return re.sub(r"\s+", "", m.group(1).lower()) if m else ""
    if name == "APP_ID":
        m = _APP_ID_RE.search(texts)
        if m:
            return m.group(1)
        g = _GAME_RE.search(_text(node))
        return _KNOWN_APPS.get(re.sub(r"\s+", " ", g.group(1).lower()), "") if g else ""
    return ""


#: §17.2355 — the packages a failed attempt left BROKEN, and nothing else: dpkg's own status abbreviation, desired
#: state install/remove/purge (never `h`old) with status Half-installed / Half-configured / Unpacked, or the
#: reinst-required error flag; and never a package `apt-mark` holds. The §17.1320 awk over `dpkg -l` matched any
#: second-column `i` (`hi` held, `it` triggers-pending, `pi`, `ri`) and force-purged a pinned driver as root. Every
#: purge is named in the step output.
DPKG_PURGE_BROKEN = (
    "for _p in $(dpkg-query -W -f='${db:Status-Abbrev} ${binary:Package}\\n' 2>/dev/null"
    " | awk -v holds=\"$(apt-mark showhold 2>/dev/null | tr '\\n' ' ')\""
    " 'BEGIN { n = split(holds, h, \" \"); for (i = 1; i <= n; i++) held[h[i]] = 1 }"
    " ($1 ~ /^[irp][HFU]/ || $1 ~ /^..R/) && !($2 in held) { print $2 }'); do"
    " echo \"repairing dpkg: purging $_p (left half-installed by an earlier attempt)\";"
    " dpkg --purge --force-remove-reinstreq \"$_p\" >/dev/null 2>&1 || true; done"
)


STEAM_REMOTE = '# §17.1320 -- repair what a failed attempt left in dpkg before any apt work\ndpkg --configure -a >/dev/null 2>&1 || true\n' + DPKG_PURGE_BROKEN + '\ndpkg --add-architecture i386\napt-get update\napt-get install -y lib32gcc-s1 lib32stdc++6 curl tar\nid -u steam >/dev/null 2>&1 || useradd -m -s /bin/bash steam\ninstall -d -o steam -g steam /opt/steamcmd {INSTALL_DIR}\nchown -R steam:steam {INSTALL_DIR}   # §17.1323 -- an earlier attempt may have left root-owned files under it; the install user writes here\nif [ ! -x /opt/steamcmd/steamcmd.sh ]; then\n  curl -sSL https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz | tar -xz -C /opt/steamcmd\n  chown -R steam:steam /opt/steamcmd\nfi\nsu - steam -c \'/opt/steamcmd/steamcmd.sh +quit >/dev/null 2>&1 || true\'   # bootstrap: a fresh SteamCMD updates itself and exits\nsu - steam -c \'/opt/steamcmd/steamcmd.sh +force_install_dir {INSTALL_DIR} +login anonymous +app_update {APP_ID} validate +quit\'\nSTART="$(ls {INSTALL_DIR}/*.sh 2>/dev/null | head -n 1)"\n[ -n "$START" ] || { echo "FAILED: app {APP_ID} installed nothing runnable under {INSTALL_DIR}"; exit 1; }\nchmod +x "$START"\n[ -e /etc/systemd/system/{GAME}.service ] && cp -a /etc/systemd/system/{GAME}.service "/etc/systemd/system/{GAME}.service.bak.$(date +%Y%m%d%H%M%S)"\ncat > /etc/systemd/system/{GAME}.service <<EOF\n[Unit]\nDescription={GAME} dedicated server (Steam app {APP_ID})\nAfter=network-online.target\nWants=network-online.target\n[Service]\nType=simple\nUser=steam\nGroup=steam\nWorkingDirectory={INSTALL_DIR}\nExecStart=$START\nRestart=on-failure\nRestartSec=10\nLimitNOFILE=65535\n[Install]\nWantedBy=multi-user.target\nEOF\nsystemctl daemon-reload\nsystemctl enable {GAME}.service\necho "installed app {APP_ID} under {INSTALL_DIR}; start script $START; unit {GAME}.service enabled (not started)"'

INSTALL_STEAM_SERVER = Template(
    name="install_steam_server",
    title="Install the {GAME} dedicated server (Steam app {APP_ID}) inside VM {GID}",
    # the TITLE names the install of a game/dedicated server; a description that merely mentions the
    # guest "palworld-server" (ADD82: install the guest agent in it) does not make a step a game install
    applies=lambda node, truth: _subject_kind(node, truth) == "vm" and bool(getattr(truth, "agent", False))
                                and names_a_game_install(str((node or {}).get("title") or ""))
                                and not _INSTALL_OS_RE.search(_text(node)),
    params=[
        Param("GID", "subject"),
        Param("STEP", "node_key"),
        Param("GAME", "derived", default="steamapp"),
        Param("INSTALL_DIR", "default", default="/opt/{GAME}"),
        Param("APP_ID", "derived", "the Steam app id of the DEDICATED SERVER build (not the game client); for Palworld it is 2394010"),
    ],
    files={"/tmp/in_vm_{GID}_agent.sh": RUN_IN_VM_VIA_AGENT.files["/tmp/in_vm_{GID}_agent.sh"].replace("{REMOTE_COMMANDS}", STEAM_REMOTE)},  # noqa: S108 — a path in command text run on a remote machine, not a file the engine opens
    run=RUN_IN_VM_VIA_AGENT.run,
    verify=['qm guest exec {GID} -- bash -c "ls -la {INSTALL_DIR}/*.sh"'],
    risk="Installs SteamCMD and the dedicated server as user steam inside VM {GID}; writes and enables {GAME}.service (not started).",
)


RUN_IN_CONTAINER = Template(
    name="run_in_container",
    title="Run commands inside container {GID}",
    applies=lambda node, truth: _subject_kind(node, truth) == "ct" and not host_side_only(node),
    params=[Param("GID", "subject"), Param("STEP", "node_key"), Param("REMOTE_COMMANDS", "model", "the commands to run inside the container, as root, one per line"),
            # §17.1307 — parity with run_in_vm_via_agent: a check INSIDE the guest is what §17.1302 can read
            Param("VERIFY_INSIDE", "model", "ONE read-only command to run inside the container whose output shows this step's "
                                            "goal is met (for example `caddy validate --config /etc/caddy/Caddyfile`, `systemctl is-active caddy`)"),
            # §17.1489 — a file whose content is a STORED SECRET, written from the host before the commands run.
            # Read off the step's own text (`secret_files_from_text`), never a model draw: every container step
            # would otherwise pay a third draw for a slot almost all of them leave empty.
            Param("SECRET_FILES", "default", "", "")],
    files={"/tmp/in_ct_{GID}.sh": '#!/usr/bin/env bash\n# Run this step\'s commands inside container {GID} as root.\nset -uo pipefail\nGID={GID}\npct status "$GID" | grep -q running || pct start "$GID"\nfor i in 1 2 3 4 5 6 7 8 9 10 11 12; do pct status "$GID" | grep -q running && break; sleep 5; done\ncat > /tmp/in_ct_{GID}_remote.sh <<\'REMOTE\'\n{STRICT}\nexport DEBIAN_FRONTEND=noninteractive\n{REMOTE_COMMANDS}\nREMOTE\n\n# §17.1317 — long work runs DETACHED inside the guest as a transient systemd unit and is\n# waited on across several commands, each inside the runner\'s 180 s budget. Live, T23\'s\n# SteamCMD install (several GB) could never fit one command; `qm guest exec --timeout 110`\n# would have cut it the same way ssh did.\nUNIT="scaffold-{STEP}"\nginfo() { pct exec "$GID" -- bash -c "$1" 2>/dev/null; }\ncase "${1:-start}" in\n  start)\n{SECRET_FILES_WRITE}    pct push "$GID" /tmp/in_ct_{GID}_remote.sh /root/.scaffold_step.sh >/dev/null || { echo "FAILED: pct push into $GID"; exit 1; }\n    ginfo "systemctl stop $UNIT 2>/dev/null; systemctl reset-failed $UNIT 2>/dev/null; rm -f /root/.scaffold_step.log /root/.scaffold_step.err /root/.scaffold_step.reported /root/.scaffold_step.rc; true" >/dev/null\n    ginfo "systemd-run --unit $UNIT --collect -p StandardOutput=append:/root/.scaffold_step.log -p StandardError=append:/root/.scaffold_step.err bash -c \'bash /root/.scaffold_step.sh; echo \\$? > /root/.scaffold_step.rc\'" >/dev/null \\\n      || { echo "FAILED: could not start $UNIT inside $GID (is systemd running in the guest?)"; exit 1; }\n    echo "started $UNIT inside $GID"\n    ;;&\n  start|wait|last)\n    deadline=$(( SECONDS + 165 ))\n    while [ "$SECONDS" -lt "$deadline" ]; do\n      state="$(ginfo "systemctl is-active $UNIT" | tr -d \'[:space:]\')"\n      case "$state" in\n        active|activating|reloading|deactivating) sleep 5 ;;\n        *) break ;;\n      esac\n    done\n    state="$(ginfo "systemctl is-active $UNIT" | tr -d \'[:space:]\')"\n    if [ "$state" = "active" ] || [ "$state" = "activating" ]; then\n      if [ "${1:-start}" = "last" ]; then echo "FAILED: $UNIT is still running after the whole wait budget; the step did not finish"; ginfo "tail -n 20 /root/.scaffold_step.log"; exit 1; fi\n      echo "STILL RUNNING: $UNIT inside $GID (waited 165 s more; the next command keeps waiting)"; ginfo "tail -n 3 /root/.scaffold_step.log"; exit 0\n    fi\n    # §17.1490 -- the exit code of the step ITSELF, saved by the unit: `--collect` discards a FAILED unit, and systemctl then\n    # reports the defaults (Result=success, ExecMainStatus=0) -- live, the ADD160 apt 404 was reported "finished (exit 0)".\n    code="$(ginfo "cat /root/.scaffold_step.rc 2>/dev/null" | tr -d \'[:space:]\')"\n    result=""\n    # §17.1327 -- the log belongs to the phase that SAW the unit finish. Live, T23\'s eight\n    # wait phases each re-printed the whole SteamCMD tail; the record carried it eight times.\n    if [ -z "$(ginfo "cat /root/.scaffold_step.reported 2>/dev/null")" ]; then\n      ginfo "echo done > /root/.scaffold_step.reported" >/dev/null\n      ginfo "n=\\$(cat /root/.scaffold_step.log 2>/dev/null | wc -l); [ \\"\\${n:-0}\\" -gt 300 ] && echo \\"[CUT: the step printed \\$n lines; only the last 300 are kept]\\"; tail -n 300 /root/.scaffold_step.log 2>/dev/null"\n      ginfo "cat /root/.scaffold_step.err 2>/dev/null | tail -n 20" >&2\n    else\n      echo "(the log was printed by the phase that saw $UNIT finish)"\n    fi\n    if [ "$code" = "0" ]; then echo "$UNIT finished (exit 0)"; exit 0; fi\n    echo "FAILED: $UNIT ended with exit=${code:-none recorded (the step did not finish)}"; exit "${code:-1}"\n    ;;\n  *) echo "unknown phase: $1"; exit 2;;\nesac\n'},  # noqa: S108 — a path in command text run on a remote machine, not a file the engine opens
    run=['bash /tmp/in_ct_{GID}.sh start{SECRET_REFS}', 'bash /tmp/in_ct_{GID}.sh wait', 'bash /tmp/in_ct_{GID}.sh wait', 'bash /tmp/in_ct_{GID}.sh wait', 'bash /tmp/in_ct_{GID}.sh wait', 'bash /tmp/in_ct_{GID}.sh wait', 'bash /tmp/in_ct_{GID}.sh wait', 'bash /tmp/in_ct_{GID}.sh wait', 'bash /tmp/in_ct_{GID}.sh last'],   # §17.1317
    verify=['pct exec {GID} -- bash -c "{VERIFY_INSIDE}"'],   # §17.1307 — inside, alone (see run_in_vm_via_agent); §17.1496 — escaped at render
    risk="Runs this step's commands as root inside container {GID}.",
)


#: §17.1731 — the step §17.1730 writes ("Get <app>'s API key ON THE MACHINE") runs the engine's OWN read-or-create,
#: not a model draft. Live (job 7d30fe4f T2): drawn by the model, it read a `Tokens` table the engine's tested read
#: does not use, and INSERTed into Jellyfin's live database without stopping the service -- while §17.1382/1385 sat
#: unused one module away.
GET_SERVICE_KEY = Template(
    name="get_service_key",
    title="Make sure the engine's API key for the service in container {GID} exists and works",
    applies=lambda node, truth: _subject_kind(node, truth) == "ct" and bool(_service_key_app(node)),
    params=[Param("GID", "subject"), Param("STEP", "node_key"),
            Param("REMOTE_COMMANDS", "default", "the engine's own read-or-create (§17.1731)", ""),
            Param("VERIFY_INSIDE", "default", "the service is up after it", ""),
            Param("SECRET_FILES", "default", "", "")],
    files=dict(RUN_IN_CONTAINER.files),
    run=list(RUN_IN_CONTAINER.run),
    verify=list(RUN_IN_CONTAINER.verify),
    risk="Reads the engine's API key from the service's own database inside container {GID}; when there is none it "
         "creates one (stopping and starting the service around the write). The key is never printed.",
)


def _service_key_app(node: dict) -> Optional[str]:
    from app.modules.machine_values import key_step_app
    return key_step_app(node)


def _service_key_default(name: str, node: dict) -> str:
    from app.modules.machine_values import key_step_commands
    app = _service_key_app(node) or ""
    if name == "REMOTE_COMMANDS":
        return key_step_commands(app) if app else ""
    if name == "VERIFY_INSIDE":
        return f"systemctl is-active {app}" if app else ""
    return ""


READ_GUEST_CONSOLE = Template(
    name="read_guest_console",
    title="Read VM {GID}'s serial console",
    applies=lambda node, truth: _subject_kind(node, truth) == "vm" and bool(_CONSOLE_RE.search(_text(node)))
                                and not _BOOT_WATCH_RE.search(_text(node)),
    params=[Param("GID", "subject")],
    files={},
    # §17.1291 — one newline in (harmless at a login prompt or a boot log), six seconds of the screen out.
    # Live: VM 106 booted Ubuntu from its new disk and had no address under DHCP or a static seed; the
    # console is the only witness the host holds, and `serial0: socket` is how it is read.
    run="printf '\\n' | timeout 8 socat -t 6 - UNIX-CONNECT:/var/run/qemu-server/{GID}.serial0",
    verify=["qm config {GID} | grep -E '^serial0:'"],
    risk="Sends one newline to VM {GID}'s serial console and prints what the guest shows for six seconds. Types nothing else.",
)


WATCH_GUEST_BOOT = Template(
    name="watch_guest_boot",
    title="Reset VM {GID} and capture its boot on the serial console",
    applies=lambda node, truth: _subject_kind(node, truth) == "vm" and bool(_BOOT_WATCH_RE.search(_text(node))),
    params=[Param("GID", "subject"), Param("SECONDS_TO_WATCH", "default", default="140")],
    files={"/tmp/watch_boot_{GID}.sh": r"""#!/usr/bin/env bash
# §17.1292 -- the guest's boot, as its serial console shows it: GRUB, the kernel, cloud-init's datasource and
# network lines, the login prompt. Live: VM 106 booted Ubuntu from its new disk and had no address under
# either seed; a quiet console after a newline said only that nobody was listening. The boot log says why.
set -uo pipefail
GID={GID}
LOG=/tmp/console_{GID}.log
: | tee "$LOG" >/dev/null
timeout {SECONDS_TO_WATCH} socat -u UNIX-CONNECT:/var/run/qemu-server/$GID.serial0 STDOUT | tee "$LOG" >/dev/null &
CAP=$!
sleep 2
if qm status "$GID" | grep -q running; then qm reset "$GID"; else qm start "$GID"; fi
wait "$CAP" || true
BYTES="$(wc -c < "$LOG" | tr -d ' ')"
echo "=== VM $GID console, first {SECONDS_TO_WATCH}s after reset ($BYTES bytes) ==="
if [ "${BYTES:-0}" -lt 20 ]; then
    # §17.1294 -- an empty capture is a finding, not a success: the model's redraft of this step was marked done
    # with an empty log. Either nothing listens on the socket, the guest's console is not on serial0, or socat
    # could not connect; the config line says which to look at next.
    echo "FAILED: nothing arrived on VM $GID's serial console in {SECONDS_TO_WATCH}s (socket /var/run/qemu-server/$GID.serial0; $(qm config "$GID" | grep -E '^(serial0|vga):' | tr '\n' ' '))"
    exit 1
fi
tr -d '\r' < "$LOG" | grep -vE '^\s*$' | tail -n 120
"""},  # noqa: S108 — a path in command text run on a remote machine, not a file the engine opens
    run="bash /tmp/watch_boot_{GID}.sh",
    verify=["qm status {GID}"],
    risk="Hard-resets VM {GID} (it has no state worth keeping until it reaches the network) and prints its console for {SECONDS_TO_WATCH} seconds.",
)


TEMPLATES: list[Template] = [INSTALL_OS_CLOUDINIT, WATCH_GUEST_BOOT, READ_GUEST_CONSOLE, INSTALL_STEAM_SERVER, DEPLOY_SCAFFOLD_ENGINE, RUN_IN_VM_VIA_AGENT, REACH_VM_SSH_AND_RUN, GET_SERVICE_KEY, RUN_IN_CONTAINER]   # §17.1618, §17.1731


def _text(node: dict) -> str:
    # §17.1609 — and the step's specification: the planner may write it in `prompt_template` with an empty
    # description. Live (job 0fb4ea7f T3 "Expand ai-vm disk", spec "Grow VM 110's disk from 100 GB to 2 TB …" in
    # prompt_template only): the router read "Expand ai-vm disk", saw no host-side verb, and drafted
    # growpart/resize2fs INSIDE the guest -- the next step's work -- instead of the host's `qm resize`.
    return " ".join(str((node or {}).get(k) or "") for k in ("title", "description", "prompt_template"))


#: §17.1329 — in-guest work: a service/unit/package INSIDE the guest, or a port it binds.
_IN_GUEST_SIGNAL_RE = re.compile(
    r"\b(?:inside|within)\s+(?:the\s+)?(?:vm|container|ct|lxc|guest)\b|\binside\b"
    r"|\b(?:systemctl|systemd|service|unit|daemon|apt|apt-get|dpkg|pip|npm|steamcmd|app_update)\b"
    r"|\b(?:enabled|active|listening)\b|\b(?:UDP|TCP)\s*\d{2,5}\b|\bport\s*\d{2,5}\b", re.I)
#: §17.1627 — "not inside the VM" says the work is NOT in the guest. Live (job 0fb4ea7f RM1, 2026-10-17): "On the Proxmox
#: host (not inside the VM): … `qm disk unlink 110 …`, `qm set 110 --ide2 none …`" matched `\binside\b`, which vetoed both
#: host-side rules, and the host's own commands were drafted into the in-guest ssh template (refused: /etc/pve is not
#: in a guest). A negated inside is removed before any in-guest test reads the text.
_NEGATED_INSIDE_RE = re.compile(
    r"\b(?:not|never|nothing|no\s+work)\s+(?:\w+\s+){0,2}?(?:inside|within|in)\s+(?:the\s+|a\s+|any\s+)?"
    r"(?:vm|guest|container|ct|lxc)s?\b(?:\s+\d+)?", re.I)


def _affirmed(text: str) -> str:
    """The text with every negated "inside the guest" removed (§17.1627)."""
    return _NEGATED_INSIDE_RE.sub(" ", text or "")


#: §17.1339b — `pct exec 111`, `qm guest exec 106`, `pct push 103`: the HOST's way of
#: doing work inside a named guest.
_HOST_INTO_GUEST_RE = re.compile(
    r"\b(?:pct|qm)\s+(?:guest\s+)?(?:exec|push|pull|set|config|start|stop|reboot)\s+(\d{3,5})\b", re.I)


def guests_the_host_is_told_to_touch(node: dict, services: Optional[list] = None) -> set[str]:
    """The guest ids a step touches: the ones its own text addresses through host
    commands, PLUS the guests of the services it names.

    §17.1351 — the engine MEASURED where each app lives (§17.1346), so a step that
    says "make Radarr and Sonarr drive qBittorrent" touches 103, 104 and 105 whether
    or not anyone wrote those numbers into its text. Live, ADD132 named only
    `pct exec 103` in a check, so the step read as one guest's work and was drafted
    as a script inside Radarr's container -- which then tried to
    `systemctl stop qbittorrent.service` in a container that has no such unit. The
    operator: "the engine already knows the information anyways."
    """
    out = {m.group(1) for m in _HOST_INTO_GUEST_RE.finditer(_text(node))}
    # §17.1581 — a step whose words place the work ON one guest touches that guest; the services it names
    # are what it talks to (live, T4: "edit the Radarr handler on container 111" is panel work, not Radarr's)
    from app.modules.machine_truth import place_guest
    _place = place_guest(node)
    if _place:
        out.add(_place)
        return out
    if services:
        try:
            from app.modules.service_truth import names_in
            named = set(names_in(node))
            for s in services:
                name = str(getattr(s, "name", "") or "").lower()
                guest = str(getattr(s, "guest", "") or "")
                if not guest or not name:
                    continue
                # the unit's name, or the app's own word inside it (qbittorrent-nox → qbittorrent)
                if name in named or any(n and (name.startswith(n) or n.startswith(name)) for n in named):
                    out.add(guest)
        except Exception as exc:
            # §17.3290 — the step then reads as touching fewer guests than the engine measured: said.
            from app.utils.best_effort import note_swallowed
            note_swallowed("touched_guests_service_match_failed", exc, level=logging.WARNING, log=logger)
    return out


def spans_guests_with(node: dict, services: Optional[list] = None) -> bool:
    """§17.1351 — does the step's work cross more than one guest, counting the
    guests of the services it names?"""
    return len(guests_the_host_is_told_to_touch(node, services)) >= 2


def spans_guests(node: dict) -> bool:
    """§17.1339b — does this step's work cross more than one guest?

    Live, the step that gives the panel a key reads it from container 111 and
    appends it on VM 106. Every guest template serves ONE guest, so a step that
    names two cannot be drafted from any of them; its words ("service", "inside
    the container") made `_IN_GUEST_SIGNAL_RE` fire and it went to a single-guest
    template, which drafted work in the wrong machine. Two guests addressed from
    the host is host-side work, whatever words are in view.
    """
    t = _text(node)
    # §17.1609b — "Inside VM 110: docker compose up … Stops at all containers running" is ONE guest's own stack: the
    # whole-system phrase ("all containers running") is about the lab only when the step does not say which guest
    # it works inside. Live (job 0fb4ea7f T14 "Deploy engine services"), it was routed host-side.
    whole = bool(_WHOLE_SYSTEM_RE.search(t)) and not _INSIDE_ONE_GUEST_RE.search(t)
    return len(guests_the_host_is_told_to_touch(node)) >= 2 or whole


#: §17.1609b — the step names the one guest its work is inside
_INSIDE_ONE_GUEST_RE = re.compile(r"\b(?:inside|within)\s+(?:the\s+)?(?:vm|ct|lxc|container|guest)\s*\d{3,5}\b", re.I)


#: §17.1473 — a step about the whole build, not one machine. Live, T37 "Validate entire build" ("Check all services
#: reachable, firewall rules correct, VPN works, GPU works, control panel functional") named one guest once, in an
#: old note ("rebuild the Caddyfile in LXC 120"), and was drafted entirely inside CT 120 — the host's firewall
#: files, Tailscale on the host and every other machine read from inside the proxy container.
_WHOLE_SYSTEM_RE = re.compile(
    r"\b(?:(?:validate|verify|check|test|audit)\s+(?:the\s+)?(?:entire|whole|full|complete)\s+(?:build|system|lab|setup|"
    r"homelab|deployment|stack)|all\s+(?:the\s+)?(?:services|guests|machines|containers)\s+(?:are\s+)?(?:reachable|"
    r"running|up|work)|every\s+(?:guest|service|machine|container)\b)", re.I)


def host_side_only(node: dict) -> bool:
    """§17.1329 — is this step host-side work ONLY?

    The host-side rule reads the text for the host's own verbs (start, resize,
    attach, passthrough…) so a `qm set` step does not get a guest template. But
    every guest template starts its guest first, guarded — so a step that says BOTH
    ("Start VM 106 and bring the PalWorld service up on UDP 8211") is fully served
    by the guest template, and routing it host-side sent it to the model path,
    which invented a unit name and never started the service (§17.1325). Host-side
    wins only when nothing in the text points inside the guest.
    """
    text = _text(node)
    if spans_guests(node):                      # §17.1339b — no single-guest template fits
        return True
    if _names_only_host_commands(text):         # §17.1469
        return True
    return bool(_HOST_SIDE_RE.search(text)) and not _IN_GUEST_SIGNAL_RE.search(_affirmed(text))   # §17.1627


_HOST_TOOL_RE = re.compile(r"^\s*(?:qm|pct|pvesm|pvesh|pveum|pvenode|pve-firewall)\s+[a-z]")
_HOST_INTO_GUEST_CMD_RE = re.compile(r"^\s*(?:qm\s+guest\s+exec|pct\s+(?:exec|enter|push|pull))\b")


def _names_only_host_commands(text: str) -> bool:
    """§17.1469 — a step whose work (before "Done when") names commands, all of them the host's own tools and none
    of them a way into a guest, is host-side however much it says about the guest. Live, ADD154 (VM 106 to DHCP at
    the source: `qm set 106 --ipconfig0 ip=dhcp`, `qm cloudinit update 106`, `qm reboot 106`) also said "the Palworld
    service starts on boot" and checked with `qm guest exec 106 -- ip -4 addr show eth0` — in-guest signals — so the
    three host commands were wrapped in the in-VM agent template and would have run inside the VM, where `qm` is
    not."""
    work = re.split(r"\bDone when\b", text or "", maxsplit=1, flags=re.I)[0]
    cmds = re.findall(r"`([^`\n]+)`", work)
    cmds = [c for c in cmds if re.match(r"\s*[a-z][\w.-]*\s", c)]
    if re.search(r"\binside\b|\bwithin\s+(?:the\s+)?(?:vm|guest|container)\b", _affirmed(re.sub(r"`[^`\n]*`", "", work)), re.I):
        return False                 # §17.1329's ADD66: "then confirm inside the guest that palworld.service is active"
    return bool(cmds) and all(_HOST_TOOL_RE.match(c) and not _HOST_INTO_GUEST_CMD_RE.match(c) for c in cmds)


def _subject_kind(node: dict, truth) -> Optional[str]:
    if truth is not None and getattr(truth, "kind", None):
        return truth.kind
    return None


_INSIDE_RE = re.compile(r"\b(?:inside|in|into|on)\s+(?:the\s+)?(?:vm|container|ct|lxc|guest)\b|\bin\s+LXC\s+\d+|\binside\b", re.I)


def intent_of(node: dict) -> Optional[str]:
    """§17.1293 — the template a step's TEXT alone points at, with no measured
    guest yet: the hands-on classifier asks this, because a step the engine owns
    a shape for is hands-on by construction. Live, ADD119 ("reset VM 106 and
    capture its serial console during boot") carried no fenced command, so
    `step_commands` found nothing, the step ran as an LLM task, the model wrote
    "No open write channel … run the following as root@pve" three times and the
    node failed -- while `WATCH_GUEST_BOOT.applies` would have said yes."""
    if not subject_gid(node):
        return None
    text = _text(node)
    if _INSTALL_OS_RE.search(text):
        return INSTALL_OS_CLOUDINIT.name
    if _BOOT_WATCH_RE.search(text):
        return WATCH_GUEST_BOOT.name
    if _CONSOLE_RE.search(text):
        return READ_GUEST_CONSOLE.name
    if host_side_only(node):
        return None
    if _INSIDE_RE.search(_affirmed(text)):                                # §17.1627
        return "guest_work"            # reach_vm_ssh_and_run or run_in_container, once the guest's kind is measured
    return None


def subject_gid(node: dict, truth=None) -> Optional[str]:
    """§17.1340 — ONE reader. This used to search the text itself and drifted from
    `machine_truth.subject_guest`: the pause measured one guest and the template
    rendered another."""
    from app.modules.machine_truth import subject_guest
    return subject_guest(node) or (str(getattr(truth, "gid", "") or "") or None)


_SECRET_REF_IN_TEXT_RE = re.compile(r"\$\{?([A-Z][A-Z0-9_]{2,63})\b|\b(?:stored\s+secret|secret)\s+`?([A-Z][A-Z0-9_]{2,63})\b")
_CREDENTIAL_USE_RE = re.compile(r"\b(?:log\s*in|login|sign\s*in|auth(?:enticate)?|password@-|--password|-u\s+\w+:|"
                                r"api\s*key|X-Api-Key|Authorization)\b", re.I)
_SECRET_AS_FILE_RE = re.compile(r"SECRET_FILES|\b(?:config(?:uration)?|conf)\s+(?:file\s+)?(?:is|from|holds)\b.*\bsecret\b|"
                                r"\.(?:conf|key|pem|json|env)\b[^.\n]{0,40}\bsecret\b", re.I)


def logs_in_with_a_stored_secret(node: dict) -> bool:
    """§17.1495 — does this step's work log in to something with a value the engine stores as a secret?

    The runner hands a stored secret only to a HOST command whose text names it; every guest template runs its
    work INSIDE the guest, where the value is empty. Live, ADD170 (qBittorrent's port through its Web API, login
    as admin with MASS_PASSWORD) was drafted from run_in_container three times and refused three times; ADD169, the
    same login with no template, ran first time: `pct exec 105 -- sh -c '… password@- …' <<< "$MASS_PASSWORD"`. A
    secret that is a FILE's content (a WireGuard config) stays with the template's SECRET_FILES (§17.1489)."""
    from app.modules.runbook_inputs import secret_name
    text = _text(node)
    work = re.split(r"\bDone when\b", text, maxsplit=1, flags=re.I)[0]
    names = {g for m in _SECRET_REF_IN_TEXT_RE.finditer(work) for g in m.groups() if g and secret_name(g)}
    return bool(names) and bool(_CREDENTIAL_USE_RE.search(work)) and not _SECRET_AS_FILE_RE.search(work)


#: §17.1603 — Proxmox's own administration tools exist only on the host
#: §17.1676 — and a guest's own Proxmox settings: `qm set` / `pct set` / `qm cloudinit` (live, job 5db1b088 SIP2 "Proxmox:
#: make VM 106's cloud-init address static" was drafted INSIDE VM 106, where `qm set` cannot exist)
_HOST_ADMIN_RE = re.compile(r"\bpveum\b|\bpvesh\s+(?:create|set|delete)\b|\bpvesm\b|\bpvenode\b|\b(?:pct|qm)\s+(?:push|pull)\b"
                            r"|\bpve-firewall\b|\bpvecm\b|/etc/pve/firewall/"   # §17.1616 — the host's firewall too
                            r"|\b(?:qm|pct)\s+set\s+\d|\bqm\s+cloudinit\b")


def select_template(node: dict, truth, services: Optional[list] = None) -> Optional[Template]:
    """The first template whose ``applies`` holds for this step and this
    measured guest; None means today's model-written path."""
    # §17.1351 — every guest template serves ONE guest. A step that touches several,
    # counting the guests of the services it names, can be drafted from none of them.
    if spans_guests_with(node, services):
        return None
    if not subject_gid(node, truth):
        return None
    # §17.1603 — a step whose own text names a Proxmox HOST command (`pveum`, `pvesh create`, `pct push`, …) runs on the
    # host: no in-guest template. Live (c2792d4b T14), "pveum user token add" was wrapped to run inside CT 111.
    host_admin = bool(_HOST_ADMIN_RE.search(" ".join(str((node or {}).get(k) or "")
                                                      for k in ("title", "description", "prompt_template"))))
    # §17.1962 — and a step whose TITLE places it on the Proxmox host runs there, whatever guest its body mentions. Live
    # (job 7cc2a7ac ADD5/ADD9 "Proxmox host: …"): the engine's split wrote "On container 111" and `pct exec 111 -- curl
    # …` into the body, `run_in_container` wrapped the host's curls inside CT 111, where the runner's PANEL_PASSWORD
    # and Caddy's files are not, and every draft was refused.
    from app.modules.develop import _HOST_PLACE_RE
    host_admin = host_admin or bool(_HOST_PLACE_RE.match(str((node or {}).get("title") or "")))
    login = logs_in_with_a_stored_secret(node)       # §17.1495 — the login runs from the host, on stdin
    for t in TEMPLATES:
        try:
            if host_admin and t in (RUN_IN_VM_VIA_AGENT, REACH_VM_SSH_AND_RUN, RUN_IN_CONTAINER, DEPLOY_SCAFFOLD_ENGINE):
                continue
            if t.applies(node, truth):
                # only the general in-guest templates: an OS install or a console read carries its own secrets
                if login and t in (RUN_IN_VM_VIA_AGENT, REACH_VM_SSH_AND_RUN, RUN_IN_CONTAINER, DEPLOY_SCAFFOLD_ENGINE):
                    return None
                return t
        except Exception as exc:
            # §17.3290 — a template whose test RAISED was skipped without a word, and the next one that fit (or
            # none) drafted the step. The skip stays (one broken template must not stop the rest); it is said.
            from app.utils.best_effort import note_swallowed
            note_swallowed("runbook_template_applies_failed", exc, level=logging.WARNING, log=logger,
                           template=getattr(t, "name", "?"), node_key=str((node or {}).get("node_key") or "?"))
            continue
    return None


def guest_user_name(node: dict, gid: str, env: Optional[dict]) -> str:
    """`PALWORLD_USER` for the palworld-server guest (§17.1288h's word)."""
    from app.modules.supervised_runs import _guest_word
    return f"{_guest_word(_text(node), gid, env)}_USER"


def values_for(template: Template, node: dict, truth, env: Optional[dict], model_values: Optional[dict] = None) -> dict:
    gid = subject_gid(node, truth) or ""
    vals: dict[str, str] = {"GID": gid, "GUEST_USER_NAME": guest_user_name(node, gid, env)}
    for p in template.params:
        if p.source == "subject":
            vals[p.name] = gid
        elif p.source == "default":
            vals[p.name] = (secret_files_from_text(node) if p.name == "SECRET_FILES"
                            else deploy_engine_commands(node) if (template is DEPLOY_SCAFFOLD_ENGINE and p.name == "REMOTE_COMMANDS")
                            else _service_key_default(p.name, node) if template is GET_SERVICE_KEY
                            else p.default)   # §17.1489, §17.1618, §17.1731
        elif p.source == "node_key":
            vals[p.name] = re.sub(r"[^A-Za-z0-9]", "", str((node or {}).get("node_key") or "step")) or "step"   # §17.1317 — the unit name
        elif p.source == "derived":
            # §17.1322 — read off what the engine already holds (the step's text, its last attempt's
            # record, the research); the model is asked only when nothing holds it (fill_free_params).
            vals[p.name] = derive_param(p.name, node) or str((model_values or {}).get(p.name) or "").strip() or p.default
        elif p.source == "truth":
            if p.name == "NEEDS_KEY":
                vals[p.name] = "no" if getattr(truth, "key_known_by", None) else "yes"
            else:
                vals[p.name] = p.default
        elif p.source == "model":
            vals[p.name] = str((model_values or {}).get(p.name) or "").strip()
        elif p.source == "operator":
            vals[p.name] = ""          # stays a placeholder: the operator fills it on the frame
        elif p.source == "pin":
            vals[p.name] = p.default
            if p.name == "IPCONFIG":
                subs = (env or {}).get("substitutions") or {}
                word = vals["GUEST_USER_NAME"].rsplit("_USER", 1)[0]
                pinned = next((str(v) for k, v in (subs.items() if isinstance(subs, dict) else [])
                               if str(k).upper() in (f"{word}_IP", f"VM{gid}_IP")), "")
                if pinned:
                    gw = next((p2.default for p2 in template.params if p2.name == "GATEWAY"), "192.168.1.1")
                    # §17.3361 — the default gateway (192.168.1.1) only fits a 192.168.1.x LAN: a static address
                    # pinned on any other /24 got a gateway it cannot reach and came up with no route. Off its
                    # subnet, the gateway and nameserver become that /24's .1 (what a home router answers on).
                    net = pinned.rsplit(".", 1)[0]
                    if pinned.count(".") == 3 and gw.rsplit(".", 1)[0] != net:
                        gw = f"{net}.1"
                        if str(vals.get("NAMESERVER") or "").rsplit(".", 1)[0] != net:
                            vals["NAMESERVER"] = gw
                    vals[p.name] = f"ip={pinned}/24,gw={gw}"
    # §17.1322 — a default may name another value (INSTALL_DIR=/opt/{GAME}); resolve it here too, so
    # callers that read values (not just the rendered runbook) see the real path.
    for _ in range(2):
        for k, val in list(vals.items()):
            for k2, v2 in vals.items():
                if k2 != k and isinstance(val, str) and "{" + k2 + "}" in val:
                    val = val.replace("{" + k2 + "}", str(v2))
            vals[k] = val
    return vals


_SECRET_FILE_LINE_RE = re.compile(r"^\s*`?(/[\w./@+-]+)\s+\$?\{?([A-Z][A-Z0-9_]{2,63})\}?`?\s*$")


#: §17.1667 — "… $NAME into CT 109 at /root/x.conf" too (live, job 3cc24343 T6: only "… to /path" was read)
_SECRET_REF_NEAR_PATH_RE = re.compile(r"\$\{?([A-Z][A-Z0-9_]{2,63})\}?[^\n]{0,160}?\b(?:to|into\s+(?:the\s+)?(?:CT|container|LXC)\s+"
                                      r"\d{3,5}(?:'s)?\s*(?:at|as|:)?)\s+`?(/[\w./@+-]+)")
#: §17.1496 — the shell's own variables are never a stored secret
_SHELL_ENV_NAMES = frozenset({"HOME", "PATH", "USER", "PWD", "SHELL", "TERM", "LANG", "UID", "GID", "HOSTNAME",
                              "LOGNAME", "EDITOR", "TMPDIR", "OLDPWD", "IFS"})


def secret_files_from_text(node: Optional[dict]) -> str:
    """§17.1489 — "write the stored AirVPN config ($AIRVPN_WG_CONF, never as a literal) to /etc/wireguard/wg0.conf"
    → `/etc/wireguard/wg0.conf AIRVPN_WG_CONF`: a stored secret the step tells the engine to write to a file.

    §17.1496 — every line here becomes a truncating `cat > PATH <<< "$NAME"` in the helper's start phase,
    so a `$NAME` that is NOT a stored secret must not become one: a public key (`$PANEL_PUBKEY` -- the
    runner injects nothing, the root shell expands it empty, authorized_keys became one newline) and a
    shell variable with a path after it (`copy $HOME/.ssh/id_rsa.pub to …` would have written `/root`
    into the file). The write itself now refuses an empty value (`secret_file_parts`), so a name the
    runner does not hold fails the start phase aloud instead of emptying the file."""
    from app.modules.runbook_inputs import _PUBLIC_RE
    text = " ".join(str((node or {}).get(k) or "") for k in ("description", "prompt_template"))
    out = []
    for m in _SECRET_REF_NEAR_PATH_RE.finditer(text):
        if _PUBLIC_RE.search(m.group(1)) or m.group(1) in _SHELL_ENV_NAMES:
            continue
        if text[m.end(1):m.end(1) + 2].rstrip("}")[:1] == "/":    # `$HOME/…`: a path, not a value
            continue
        line = f"{m.group(2).rstrip('.,;:')} {m.group(1)}"
        if line not in out:
            out.append(line)
    return "\n".join(out[:4])


def secret_file_parts(spec: str) -> tuple[str, str]:
    """§17.1489 — ``(shell lines that write each secret file from the host, the run command's ` # $NAME` refs)``.

    Live, ADD160 (AirVPN for CT 105): `run_in_container` had one slot — commands to run INSIDE the guest — and a
    stored secret never reaches the guest, so the drafter, refused for reading `$AIRVPN_WG_CONF` in there
    (§17.1488), dropped the config, the tunnel and the kill-switch and drafted only `apt-get install`. Each line
    `<path> <NAME>` becomes `pct exec "$GID" -- sh -c 'umask 077; …; cat > PATH' <<< "$NAME"` in the helper's
    start phase (the value crosses on stdin, expanded inside the runner's root shell) and ` # $NAME` on the start
    command, the reference the runner reads to send the value (§17.1429)."""
    writes, names = [], []
    for ln in (spec or "").splitlines():
        m = _SECRET_FILE_LINE_RE.match(ln)
        if not m:
            continue
        path, name = m.group(1), m.group(2)
        d = path.rsplit("/", 1)[0] or "/"
        # §17.1496 — a value the runner did not inject expands EMPTY here, and `cat >` would then
        # truncate the file to a newline; the write refuses first, with the name in the record.
        writes.append(f"    [ -n \"${{{name}:-}}\" ] || {{ echo \"FAILED: the runner holds no {name} for {path}\"; exit 1; }}\n")
        # §17.2354 — the path is a drafted value: one quoted word at each splice (remote_cmd), never pasted
        _write = sh_c(script("umask", "077", Raw(";"), "mkdir", "-p", d, Raw(";"), "cat", Raw(">"), path))
        writes.append(f"    pct exec \"$GID\" -- {_write} <<< \"${name}\" "
                      f"|| {{ echo \"FAILED: writing {path} into $GID\"; exit 1; }}\n")
        names.append(name)
    return "".join(writes), "".join(f" # ${n}" for n in dict.fromkeys(names))


#: §17.1634 — a line that only sets shell options (`set -euo pipefail`, `set +x`)
#: §17.1686 — the in-guest templates print the last 300 lines of the step's log (it was 60): live (job c2518102 M1),
#: a read of Sonarr's five missing shows printed 31 Power Rangers seasons first, and the other shows scrolled off before
#: the record took its 60 lines. The runner's own 20000-char cap still bounds every call.
_SHELL_OPTIONS_RE = re.compile(r"^set(?:\s+(?:[-+][a-zA-Z]*o\s+[a-z]+|[-+][a-zA-Z]+))+\s*(?:#.*)?$")   # `-euo pipefail`: o takes a word


def read_only_remote(remote_commands: str) -> str:
    """§17.1634 — a block that only reads, without its own shell-option lines: the model's `set -euo pipefail` (job
    0fb4ea7f VS2) both made the block read as a write and, under §17.1608's `set +e`, would turn errexit back on, so
    one failed read ended the inventory. Unchanged when the block writes."""
    text = str(remote_commands or "")
    if not strict_line(text).startswith("set +e"):
        return text
    return with_sections("\n".join(ln for ln in text.split("\n") if not _SHELL_OPTIONS_RE.match(ln.strip())))


#: §17.2060 — the lines a read-only in-guest block prints around each of its statements, so the guest's one log is
#: split into the output of each command and the exit it gave (`$ uptime -s` / its lines / `-- exit 0`)
SECTION_OPEN = "printf '$ %s\\n' "
SECTION_CLOSE = "printf -- '-- exit %s\\n' \"$?\""


def with_sections(body: str) -> str:
    """§17.2060 — a read-only in-guest block whose every statement prints its own heading and exit code.

    The guest runs the block as one detached unit and the record keeps one log: a Done when like "it prints the
    `uptime -s` line" (job 0fb4ea7f RDV80) could only be judged by the model, which cannot tell the boot-time line
    from any other command's. Each statement is now preceded by ``$ <statement>`` and followed by ``-- exit N``; the
    lines between are that command's output, which `supervised_runs.output_sections` reads back. A body the
    statement split cannot follow (a heredoc, a `\\` continuation) is left as it was."""
    import shlex
    lines = str(body or "").split("\n")
    if any("<<" in ln or ln.rstrip().endswith("\\") for ln in lines):
        return body
    out: list[str] = []
    groups: list[list[str]] = []
    for group in _statement_groups([ln for ln in lines if ln.strip()]):
        # `git log -1; uptime -s` on one line is two commands: each gets its own section, so one's output never
        # stands in for the other's (§17.2060). A compound (`for …; do …; done`, `if …`) stays whole.
        if len(group) == 1 and not _BLOCK_OPEN_RE.search(_QUOTED_RE.sub("''", group[0])):
            groups += [[part] for part in _top_level_statements(group[0])]
        else:
            groups.append(group)
    for group in groups:
        if all(ln.strip().startswith("#") for ln in group):
            out += group
            continue
        label = " ".join(_join_statement([ln for ln in group if not ln.strip().startswith("#")]).split())
        out += [SECTION_OPEN + shlex.quote(label), *group, SECTION_CLOSE]
    return "\n".join(out)


def _top_level_statements(line: str) -> list[str]:
    """§17.2060 — one line split at its unquoted `;` (a trailing ` # comment` stays with the last part)."""
    parts, cur, quote, i = [], [], "", 0
    while i < len(line):
        ch = line[i]
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "\\" and i + 1 < len(line):
            cur.append(line[i:i + 2])
            i += 2
            continue
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            cur.append(line[i:])
            break
        elif line.startswith(";;", i):
            cur.append(";;")
            i += 2
            continue
        elif ch == ";":
            parts.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    parts.append("".join(cur))
    parts = [p.strip() for p in parts if p.strip()]
    return parts if parts and not quote else [line]


_BLOCK_OPEN_RE = re.compile(r"(?<![\w-])(?:if|for|while|until|case)(?![\w-])")
_BLOCK_CLOSE_RE = re.compile(r"(?<![\w-])(?:fi|done|esac)(?![\w-])")
_QUOTED_RE = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
#: a line that ends here continues on the next without a `;` (`then`, `do`, `else`, `{`, a pipe or a `&&`/`||`)
_CONTINUES_RE = re.compile(r"(?:(?<![\w-])(?:then|do|else)|\{|\|\||&&|\|)\s*$")


def shell_statements(lines: list[str]) -> list[str]:
    """§17.1957 — the body's lines joined into whole shell statements: a multi-line `if`/`for`/`while`/`case` becomes
    the one-line compound the read judgment already understands (`for p in …; do if [ -e "$p" ]; then …; fi; done`).

    Live (job 7cc2a7ac T2v2 "Verify the Caddy vhost on CT 120", 2026-11-20): a read-only inventory with three
    multi-line blocks was judged line by line; `for p in …; do` and `if command -v caddy …; then` are heads with no
    body, so no read table holds them, the block was not marked read-only (§17.1608), and the frame was refused "this
    block has no check at all" (§17.1345) although §17.1680 exempts exactly a read-only template block."""
    groups = _statement_groups(lines)
    if groups and _unclosed(groups[-1]):                                  # an unclosed block: judged as it stands
        return [_join_statement(g) for g in groups[:-1]] + ["; ".join(groups[-1])]
    return [_join_statement(g) for g in groups]


def _depth_of(ln: str) -> int:
    code = _QUOTED_RE.sub("''", ln.split(" #", 1)[0])
    return len(_BLOCK_OPEN_RE.findall(code)) - len(_BLOCK_CLOSE_RE.findall(code))


def _unclosed(group: list[str]) -> bool:
    return sum(_depth_of(ln) for ln in group) > 0


def _statement_groups(lines: list[str]) -> list[list[str]]:
    """§17.1957 — the body's lines grouped into whole shell statements, each group its original lines."""
    out: list[list[str]] = []
    cur: list[str] = []
    depth = 0
    for ln in lines:
        depth += _depth_of(ln)
        cur.append(ln)
        if depth <= 0:
            out.append(cur)
            cur, depth = [], 0
    if cur:
        out.append(cur)
    return out


def _join_statement(group: list[str]) -> str:
    joined = ""
    for part in group:
        joined = part if not joined else (f"{joined} {part}" if _CONTINUES_RE.search(joined) else f"{joined}; {part}")
    return joined


def strict_line(remote_commands: str) -> str:
    """§17.1608 — `set -e` for in-guest work that CHANGES something; not for a block that only reads.

    Live (job 0fb4ea7f T2 "Verify ai-vm resources", 2026-10-15): seven reads under `set -e`; `df /var/lib/docker` (no
    Docker yet) exited 1 and the inventory stopped there -- nvidia-smi, lspci and lsblk never ran, and the step was
    recorded FAILED for a fact it was asked to find. A failed read is the answer. Empty or unknown commands keep
    `set -e` (a template's own built-in work)."""
    from app.modules.supervised_runs import _reads_only
    lines = [ln.strip() for ln in str(remote_commands or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
    lines = [ln for ln in lines if not _SHELL_OPTIONS_RE.match(ln)]       # §17.1634 — a shell option changes no machine
    lines = shell_statements(lines)                                        # §17.1957 — a loop is judged whole
    if lines and all(_reads_only(ln) for ln in lines):
        # §17.1608b — and the block's exit is not its last read's: live (job 0fb4ea7f T15), a grep that found no OLLAMA_*
        # key (the compose default is used) exited 1 and the read-only step was recorded FAILED. The checks judge it.
        return ("set +e; trap 'exit 0' EXIT  # §17.1608: this block only reads -- a failed read is part of the answer, "
                "not the end of it")
    return "set -e"


def render(template: Template, values: dict) -> str:
    """The runbook, in the exact shape `frame_run` parses: a marker line, the
    inputs, the risk, the files, the run command, the verify checks. Operator
    params are left as ``<NAME>`` placeholders; ``{GUEST_USER}`` inside a
    script is the ENVIRONMENT variable the run command sets from that placeholder."""
    v = dict(values)
    v["SECRET_FILES_WRITE"], v["SECRET_REFS"] = secret_file_parts(v.get("SECRET_FILES", ""))   # §17.1489
    v.setdefault("STRICT", strict_line(v.get("REMOTE_COMMANDS", "")))                         # §17.1608
    if "REMOTE_COMMANDS" in v:
        v["REMOTE_COMMANDS"] = read_only_remote(v["REMOTE_COMMANDS"])                          # §17.1634
    user_ph = f"<{v.get('GUEST_USER_NAME', 'GUEST_USER')}>"
    # §17.2356 — the guest script travels in a `<<'REMOTE'` heredoc inside a HOST script; a body line `REMOTE` (the
    # model's own heredoc, named the way the engine's runbooks name theirs) ended it there, and every later model
    # line ran on the Proxmox host as root. The delimiter is chosen against the body it encloses.
    from app.modules.remote_cmd import heredoc_delimiter
    _delim = heredoc_delimiter("REMOTE", "\n".join(str(v.get(k) or "") for k in ("STRICT", "REMOTE_COMMANDS")))

    def fill(s: str) -> str:
        out = s
        if _delim != "REMOTE":                      # the template's own opener and terminator, before any value lands
            out = out.replace("<<'REMOTE'\n", f"<<'{_delim}'\n").replace("\nREMOTE\n", f"\n{_delim}\n")
        for _ in range(2):                          # §17.1322 — a default may name another value (INSTALL_DIR=/opt/{GAME})
            for k, val in v.items():
                if k == "GUEST_USER":
                    continue
                out = out.replace("{" + k + "}", str(val))
        return out

    inputs = []
    for p in template.params:
        if p.source == "operator":
            inputs.append(f"- `{user_ph}` — {p.hint}")
    lines = [f"{TEMPLATE_MARK} {template.name} -->", "", f"## {fill(template.title)}", ""]
    if inputs:
        lines += ["## Inputs needed", "", *inputs, ""]
    if template.risk:
        lines += ["## Risk", "", fill(template.risk), ""]
    lines += ["## Write these files", ""]
    for path, body in template.files.items():
        lines += [f"### {fill(path)}", "```bash", fill(body).rstrip("\n"), "```", ""]
    runs = template.run if isinstance(template.run, list) else [template.run]
    lines += ["## Run this", "", "```bash", *[fill(r) for r in runs], "```", "", "## Verify", ""]
    lines += [f"- `{fill(c)}`" for c in template.verify]
    return "\n".join(lines) + "\n"


def template_of(runbook: str) -> Optional[str]:
    m = _TEMPLATE_MARK_RE.search(runbook or "")
    return m.group(1) if m else None


#: §17.1952 — `<<'EOF'`, `<<"EOF"`, `<<EOF`, `<<-EOF` (not `<<<`, a here-string)
_HEREDOC_START_RE = re.compile(r"(?<!<)<<(-?)\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")


def model_fence(text: str) -> str:
    """The commands the model wrote for the one free parameter: the first
    fenced block, stripped of prompts and comments."""
    m = _FENCE_RE.search(text or "")
    body = m.group(1) if m else (text or "")
    out = []
    heredoc: Optional[tuple[str, bool]] = None              # (its terminator, `<<-` strips leading tabs)
    for ln in body.split("\n"):
        if heredoc is not None:
            # §17.1952 — a heredoc's body is a FILE's content, kept as written: its comments and blank lines are part of
            # it. Live (job 0fb4ea7f LM2, 2026-11-19): `tee /root/lm_bench.sh <<'EOF'` lost its `#!/bin/bash` line here,
            # and `systemd-run /root/lm_bench.sh` would have failed "Exec format error"
            if ln.rstrip() == "```" or ln.strip().startswith("```"):
                heredoc = None                              # an unclosed heredoc never swallows the fence
                continue
            out.append(ln.rstrip("\r"))
            if (ln.lstrip("\t") if heredoc[1] else ln).rstrip() == heredoc[0]:
                heredoc = None
            continue
        ln = re.sub(r"^\s*\$\s+", "", ln.rstrip())
        # §17.1310 — a fence marker is never content. Live, ADD100's draw opened a
        # second fence the regex did not pair; the raw text kept a "```bash" line,
        # the template wrote it INTO the script's fenced block, `file_writes` closed
        # the file there (9 of 29 lines), bash warned "here-document … delimited by
        # end-of-file", exited 0, and the step was recorded done having done nothing.
        if ln.strip().startswith("```"):
            continue
        if ln.strip() and not ln.strip().startswith("#"):
            out.append(ln)
            hd = _HEREDOC_START_RE.search(ln)
            if hd:
                heredoc = (hd.group(2), hd.group(1) == "-")
    return "\n".join(out)


def plan_context(upstream: str = "", environment: Optional[dict] = None) -> str:
    """§17.1306 — what earlier steps established and what the facts/pins say,
    for the free-parameter draw. Capped; secrets travel by name only, and the
    environment holds none (the runner's store does)."""
    parts: list[str] = []
    up = str(upstream or "").strip()
    if up:
        parts.append("WHAT EARLIER STEPS ESTABLISHED (reproduce content they specify; do not invent substitutes):\n" + up[:10000])   # §17.1611c — room for the guest evidence
    env = environment or {}
    facts = [str(f.get("text") if isinstance(f, dict) else f) for f in (env.get("facts") or [])]
    facts = [f.strip() for f in facts if f and f.strip()][:40]
    if facts:
        # §17.1615 — an operator decision is carried whole (the model names, the paths it fixes); other facts are cut
        parts.append("KNOWN FACTS ABOUT THIS SYSTEM:\n" + "\n".join(
            f"- {f[:1000] if f.startswith('Operator decision') else f[:220]}" for f in facts))
    subs = env.get("substitutions") or {}
    if isinstance(subs, dict) and subs:
        parts.append("PINNED VALUES (use these, never a placeholder like example.com):\n"
                     + "\n".join(f"- {k} = {v}" for k, v in list(subs.items())[:40]))
    return ("\n\n".join(parts) + "\n\n") if parts else ""


FREE_PARAM_SYSTEM_VERIFY = (
    "You fill ONE parameter of a fixed, already-approved script: a single READ-ONLY command that runs inside a "
    "guest machine and whose output shows whether THIS step's goal is already met (df, ls, cat, systemctl "
    "is-active, dpkg -l, ss, ip). Check what this step itself leaves behind: for an install, the binary, "
    "directory or file it installs (`ls -la /opt/<app>/<binary>`, with the step's own path), not a service a later "
    "step creates. "
    # §17.1703 — live (job e5e22b92): R3, a read of Sonarr, drew this prompt's old literal example
    # `ls -la /opt/palworld/PalServer.sh` as its check; RC3, a grab through Sonarr's API, drew `curl … | python3 -c …`
    # twice, which the runner's read channel refuses, and the step was refused "no check at all".
    "For a change made through a service's HTTP API, read it back through that API: `curl -s` the endpoint with the "
    "key read from the service's config file inside the guest, piped to `grep -o` for the fields that show the change. "
    "NEVER a program (`python3 -c`, `perl -e`, `node -e`): the runner's read channel refuses them and the check is "
    "dropped. One line, at most 800 characters. "
    # §17.1355 — live, ADD132's check was `ls -la /tmp/in_ct_103.sh`: the engine's OWN
    # wrapper, on the wrong machine, proving nothing. The slot never said that path
    # was not the step's to look at.
    "NEVER look at the script that is running this step: /tmp/in_ct_*.sh, /tmp/in_vm_*.sh and "
    "/root/.scaffold_step* are the engine's own scaffolding, they are not this step's result, and a "
    "check that reads one of them confirms nothing. "
    "Output exactly one ```bash fence containing that one command and nothing else: "
    "no sudo, no writes, no pipes to files, no placeholders, no comments."
)

FREE_PARAM_SYSTEM = (
    "You fill ONE parameter of a fixed, already-approved script: the commands that run INSIDE a guest "
    "machine, as root, non-interactively. Output exactly one ```bash fence containing those commands and "
    "nothing else: no sudo prefix (they already run as root), no prompts (apt-get with -y, "
    "DEBIAN_FRONTEND is set), no placeholders, no comments, no explanations outside the fence. "
    "Package installs and service enables are the usual content; do not start, stop, resize or "
    "reconfigure the VM or container itself -- that is the host's business and the script's. "
    # §17.1355 — live, ADD132's whole payload was `MASS_PASSWORD="$MASS_PASSWORD" bash
    # /tmp/in_ct_103.sh`: the shape of the template's OWN run line, reproduced as the
    # step's work. The slot never said that path was the engine's.
    "The script carrying your commands is the engine's: /tmp/in_ct_*.sh, /tmp/in_vm_*.sh and "
    "/root/.scaffold_step* are its paths, they already run, and your commands must never invoke, "
    "write or read them -- a payload that calls the script running it does nothing at all. "
    "Content the step specifies (a config file, a unit, a key) is reproduced from what earlier steps and "
    "the facts established -- never a stand-in such as example.com, admin@example.com or a sample site: "
    "a value you do not have is a <NAME> placeholder the operator fills. A config file written whole begins "
    "with a truncating write (tee FILE <<'EOF'); only your own later blocks append with tee -a."
)


#: §17.1311 — the host-side wrapper the template ALREADY supplies around the guest's commands.
_GUEST_WRAPPER_RE = re.compile(
    r"^\s*(?:sudo\s+)?(?:pct\s+exec\s+\d+|qm\s+guest\s+exec\s+\d+|lxc-attach\s+-n\s+\d+)(?:\s+-[\w-]+(?:\s+(?!-[\w-]+(?!\S))\S+)?)*\s+--\s+", re.I)
_SHELL_C_RE = re.compile(r"^\s*(?:bash|sh)\s+-c\s+(['\"])(.*)\1\s*$", re.S)


def escape_for_double_quotes(check: str) -> str:
    """§17.1496 — a model-written check made safe inside a `bash -c "…"` word on the host:
    backslash, double quote, dollar and backtick are the only characters the host shell
    reads inside double quotes; escaped, the guest's bash sees the check exactly as drawn."""
    return (str(check or "").replace("\\", "\\\\").replace('"', '\\"')
            .replace("$", "\\$").replace("`", "\\`"))


def strip_guest_wrappers(text: str) -> str:
    """The commands as they run INSIDE the guest. Live, the model wrote
    `pct exec 120 -- caddy validate …` for the agent/container template's
    VERIFY_INSIDE; the template wrapped it again and the container answered
    `pct: command not found`, so the §17.1302 read saw nothing. The same model
    habit puts `pct exec N --` in front of REMOTE_COMMANDS lines."""
    out = []
    for ln in str(text or "").split("\n"):
        prev = None
        while prev != ln:
            prev = ln
            ln = _GUEST_WRAPPER_RE.sub("", ln, count=1)
            m = _SHELL_C_RE.match(ln)
            if m:
                ln = m.group(2)
        out.append(ln)
    return "\n".join(out)


class ContentCut(RuntimeError):
    """§17.1312 — the model's content for a free parameter was cut mid-line (its
    fence never closed) twice, at the normal cap and at three times it."""


def _sr_only_reads(node: dict) -> bool:
    from app.modules.supervised_runs import only_reads
    try:
        return only_reads(node)
    except Exception:
        return False


def content_is_cut(raw_text: str) -> bool:
    """An opening fence with no closing fence is a draw that ran out of tokens.
    Live, ADD100's 139-line server.js ended `const runRes = await axios.post(
    SCAFFOLD_ENGINE_URL` -- the template closed its own heredoc after it, every
    gate passed, and the file would have replaced a working backend with
    half a program. §17.1314 — so is a heredoc the content opens and never
    closes (the ran-live record: `tee server.js <<'EOF'` with no `EOF`; bash
    warned "here-document at line 19 delimited by end-of-file" and wrote the
    rest of the script into the file)."""
    text = str(raw_text or "")
    if text.count("```") % 2 == 1:
        return True
    from app.modules.supervised_runs import unterminated_heredoc
    return unterminated_heredoc(model_fence(text)) is not None


#: §17.1314 — a line in the model's commands that REPLACES a file: `tee PATH <<`, `tee PATH <`,
#: `cat > PATH`, `cp SRC PATH`, `mv SRC PATH`, `install … PATH`. Appends (`tee -a`, `>>`) keep the old content.
_OVERWRITE_RE = re.compile(
    r"^\s*(?:sudo\s+)?(?:tee\s+(?!-a\b)(?P<tee>/[^\s<>|;&]+)\s*(?:<<|<)"
    r"|cat\s*>\s*(?P<cat>/[^\s<>|;&]+)"
    r"|(?:cp|mv)\s+(?:-\S+\s+)*\S+\s+(?P<cpmv>/[^\s<>|;&]+)\s*$"
    r"|install\s+(?:-\S+\s+(?:[^-\s]\S*\s+)?)*\S+\s+(?P<inst>/[^\s<>|;&]+)\s*$"
    # §17.1341 — an edit IN PLACE is an overwrite too. Live, ADD130's draft changed
    # the live qBittorrent config with `sed -i "s|^${KEY}=.*|${KEY}=/media/downloads|"
    # "$CONF"` and appended to it, with no copy kept: the rule only knew lines that
    # REPLACE a whole file, so a config the service was running on could be rewritten
    # with nothing to go back to.
    r"|(?:sed|perl)\s+(?:-\S+\s+)*-i\S*\s+(?:-\S+\s+)*(?:'[^']*'|\"[^\"]*\"|\S+)\s+(?P<inplace>[\"']?\$?\{?[A-Za-z_][\w]*\}?[\"']?|/[^\s<>|;&]+)\s*$"
    r"|(?:printf|echo)\s+.*>>\s*(?P<append>[\"']?\$?\{?[A-Za-z_][\w]*\}?[\"']?|/[^\s<>|;&]+)\s*$)")


#: §17.1343 — `grep -E "…\\X…"` / `grep "…\\X…"`: a pattern with a backslash inside
#: DOUBLE quotes. The shell halves the escape, so grep sees `\X` and an ERE/BRE reads
#: that as a plain `X`. Live, qBittorrent's key is `Session\DefaultSavePath` and
#: `grep -E "Session\\DefaultSavePath"` exited 1 against a file holding exactly that
#: line, under `set -e`, ending a step whose edit had in fact worked.
_GREP_BACKSLASH_RE = re.compile(
    r"(?P<head>\bgrep\s+)(?P<flags>(?:-[A-Za-z]+\s+)*)(?P<pat>\"[^\"]*\\\\[^\"]*\")")


def grep_a_backslash_as_a_fixed_string(commands: list[str]) -> tuple[list[str], list[dict]]:
    r"""A double-quoted grep pattern holding a backslash becomes `grep -F`.

    §17.1343 — measured, not reasoned: against a file holding
    `Session\DefaultSavePath=/media/downloads`, `grep -E "Session\\DefaultSavePath"`
    exits 1 and `grep -F "Session\\DefaultSavePath"` matches. A fixed string is what
    the author meant in every case the engine has seen; `-F` says so and costs
    nothing. Under `set -e` that exit 1 ended a step whose edit had in fact worked.
    """
    out: list[str] = []
    repairs: list[dict] = []
    for c in commands or []:
        fixed = str(c)
        for m in list(_GREP_BACKSLASH_RE.finditer(fixed)):
            flags = [t for t in (m.group("flags") or "").split() if t.startswith("-")]
            if any("F" in t for t in flags):
                continue                                   # already a fixed string
            kept = []
            for t in flags:
                letters = t[1:].replace("E", "").replace("G", "")
                if letters:
                    kept.append("-" + letters)
            head = m.group("head") + " ".join(["-F", *kept]) + " " + m.group("pat")
            fixed = fixed.replace(m.group(0), head, 1)
            repairs.append({"why": (
                "made the grep a fixed-string search (`-F`): its pattern holds a backslash inside double "
                "quotes, so the shell halves the escape and the expression reads it as a plain letter. "
                "Measured (§17.1343): against a file holding that very line, the `-E` form exits 1 while "
                "`-F` matches -- and under `set -e` that exit ended a step whose edit had worked.")})
        out.append(fixed)
    return out, repairs


def keep_a_copy_before_overwrites(remote_commands: str) -> str:
    """Before every line that replaces a file, a line that keeps the old one.

    Live, ADD100's draw wrote `tee /opt/control-panel-backend/server.js <<'EOF'`
    over the ONLY copy of a working backend (1,669 bytes from September, in no
    record anywhere) with a file cut mid-line by the draw's token cap. The old
    program survives only in the memory of the process that loaded it; its next
    restart loads the broken file. A ledger needs the pre-image (§17.1047) --
    so does a disk. `cp -a PATH PATH.bak.<stamp>` costs nothing and is the
    engine's shape, not the model's to remember."""
    out: list[str] = []
    in_heredoc: Optional[str] = None
    for ln in str(remote_commands or "").split("\n"):
        if in_heredoc is not None:
            out.append(ln)
            if ln.strip() == in_heredoc:
                in_heredoc = None
            continue
        m = _OVERWRITE_RE.match(ln)
        if m and not ln.lstrip().startswith("#"):
            path = next(v for v in (m.group("tee"), m.group("cat"), m.group("cpmv"), m.group("inst"),
                                    m.group("inplace"), m.group("append")) if v)
            path = path.strip("\"'")                # §17.1341 — `"$CONF"` is a path too
            # §17.1654 — a cp/mv INTO a directory overwrites the file of the same name inside it, not the directory.
            # Live (job d89078ed T8): `cp /var/lib/prowlarr/prowlarr.db /var/backups/prowlarr/` got
            # `[ -e "/var/backups/prowlarr/" ] && cp -a "/var/backups/prowlarr/" ".../.bak.<stamp>"` -- a directory
            # copied into itself, which fails, and under `set -e` the step ends with prowlarr.service already stopped.
            if m.group("cpmv") and path.endswith("/"):
                src = ln.split()[-2] if len(ln.split()) >= 3 else ""
                path = path + src.strip("\"'").rstrip("/").rsplit("/", 1)[-1] if src else ""
            if path:
                # only a regular FILE is kept (`-f`): a directory, or a path that is not there yet, is not a pre-image,
                # and an `if` never trips `set -e` the way a false `[ … ] &&` at the end of a list can
                out.append(f'if [ -f "{path}" ]; then cp -a "{path}" "{path}.bak.$(date +%Y%m%d%H%M%S)"; fi')
        out.append(ln)
        hd = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", ln)
        if hd and not ln.lstrip().startswith("#"):
            in_heredoc = hd.group(1)
    return "\n".join(out)


_STEAMCMD_RE = re.compile(r"(?P<q>['\"]?)(?P<path>(?:[^\s'\"]*/)?steamcmd(?:\.sh)?)(?P=q)\s+(?=.*\+app_update)")   # §17.1321 — the path, never its quotes


_APT_RE = re.compile(r"(?<![\w-])(?:apt-get|apt|aptitude|dpkg)(?![\w-])")
APT_REPAIR_PRELUDE = [
    "# §17.1320 -- repair what a failed attempt left in dpkg before any apt work (a half-installed package aborts every later install)",
    "dpkg --configure -a >/dev/null 2>&1 || true",
    "apt-get -y -f install >/dev/null 2>&1 || true",
    DPKG_PURGE_BROKEN,
]


def repair_apt_state_first(remote_commands: str) -> str:
    """§17.1320 — when the model's commands touch apt/dpkg, the engine's own
    prelude runs first: finish pending configuration, then purge what is still
    half-installed/half-configured. Live, the operator-approved apt-steamcmd draft
    left `steamcmd:i386` in state `in` (declined licence) and the next correct
    draft's `apt-get install lib32gcc-s1 …` would have aborted on it with
    `E: Sub-process /usr/bin/dpkg returned an error code (1)` -- the engine's own
    mess, blocking the engine's own next step."""
    text = str(remote_commands or "")
    if not _APT_RE.search(text) or APT_REPAIR_PRELUDE[1] in text:
        return text
    return "\n".join(APT_REPAIR_PRELUDE) + "\n" + text


def bootstrap_steamcmd_first(remote_commands: str) -> str:
    """§17.1317 — a fresh SteamCMD must run once (`+quit`) before an `app_update`
    works; live, T23's first `+app_update 2394010` ended `Failed installing AppID
    2394010 (Missing configuration)` with an empty /opt/palworld. One bootstrap
    line before the first install, and only once."""
    out: list[str] = []
    done = False
    for ln in str(remote_commands or "").split("\n"):
        m = _STEAMCMD_RE.search(ln) if not done and not ln.lstrip().startswith("#") else None
        if m:
            # §17.1320 — as the SAME user as the install: SteamCMD bootstraps per home directory, so a
            # root bootstrap does nothing for `sudo -u palworld steamcmd.sh …`.
            su = re.match(r"\s*(sudo\s+-u\s+\S+\s+|su\s+(?:-\s+|-l\s+)?\S+\s+-c\s+|runuser\s+-u\s+\S+\s+--\s+)", ln)
            prefix = su.group(1).strip() + " " if su else ""
            boot = f"{m.group('path')} +quit >/dev/null 2>&1 || true"
            # §17.1321 — live, the install line was `su - palworld -c '/opt/…/steamcmd.sh +…'`: the path
            # capture swallowed the opening quote and the bootstrap line never closed it -- the whole
            # remote script failed to parse. A `-c` prefix gets the bootstrap as ONE quoted argument.
            if su and " -c " in prefix:
                out.append(f"{prefix}'{boot}'   # bootstrap: a fresh SteamCMD updates itself and exits")
            else:
                out.append(f"{prefix}{boot}   # bootstrap: a fresh SteamCMD updates itself and exits")
            done = True
        out.append(ln)
    return "\n".join(out)


_ABS_PATH_RE = re.compile(r"(?<![\w.])(/(?:[\w.@+-]+/)*[\w.@+-]+)")


def check_looks_where_the_work_went(remote_commands: str, verify_inside: str) -> str:
    """§17.1321 — the reason the one-line check does NOT fit the commands, or ``""``.
    Live, the install went to `/opt/palworld/server` (`+force_install_dir`) and the
    check read `ls -la /opt/palworld/PalServer.sh`: a correct install would have been
    judged a failure. A check that names an absolute path must name a path the
    commands write to, or a parent of one."""
    paths = _ABS_PATH_RE.findall(str(verify_inside or ""))
    if not paths:
        return ""
    body = str(remote_commands or "")
    body_paths = set(_ABS_PATH_RE.findall(body))
    for v in paths:
        if v in ("/", "/dev/null"):
            continue
        parent = v.rsplit("/", 1)[0] or "/"
        if any(b == v or b.startswith(v.rstrip("/") + "/") or v.startswith(b.rstrip("/") + "/") for b in body_paths):
            continue
        if parent in body_paths:
            continue
        return (f"the check looks at `{v}`, which the commands never write to or under -- they work in "
                f"{', '.join(sorted(b for b in body_paths if b.count('/') >= 2)[:6]) or 'other paths'}; check there")
    return ""


async def fill_free_params(template: Template, node: dict, brief_text: str, upstream: str = "",
                           environment: Optional[dict] = None, retry_note: str = "") -> dict:
    """Ask the model for the free parameters only, one short draw each
    (§17.1303: REMOTE_COMMANDS, and for the agent template the ONE read-only
    check inside the guest that shows the goal met)."""
    free = [p for p in template.params if p.source == "model"
            or (p.source == "derived" and not p.default and not derive_param(p.name, node))]   # §17.1322 — ask only for what nothing holds and nothing defaults
    if not free:
        return {}                                   # §17.1290b — no draw, no import, for a template with no free parameter
    from app import model_router                    # §17.1290b — live: importing it from app.modules was an ImportError
    from app.config import settings
    from app.utils.llm_retry import generate_until_nonempty
    from app.utils.cut_reply import reply_was_cut
    # §17.1306 — the model path's prompt carries the upstream outputs and the
    # facts; the template draw carried neither, so ADD88's "Caddyfile with the
    # 17-line content … five handle_path blocks" came back as a stub with
    # `admin@example.com` and `:80 { respond … }`. Same reader, same evidence.
    context = plan_context(upstream, environment)
    # §17.1318 — parity with the model path, the rest of it: what the LAST attempt at
    # this step ran and why it stopped (§17.1247 `attempt_feedback`, recovered from the
    # pre-image after a reset), and the step's research (§17.1262). Live, T23's agent
    # draft installed Ubuntu's `steamcmd` package and never downloaded the game: the
    # draw had the title "Install PalWorld server", an empty description, and nothing
    # about the ssh attempt an hour earlier that had the method right (SteamCMD app
    # 2394010) and failed on the first-run quirk.
    try:
        from app.modules import supervised_runs as _sr
        prior = _sr.attempt_feedback(node) or ""
        research = await _sr.research_for_step(node, environment) if environment is not None else ""
    except Exception as exc:                             # fail-soft: the draw without them is the old behaviour
        logger.warning("template_draw_context_failed node=%s err=%r", node.get("node_key"), exc)
        prior, research = "", ""
    context = context + (prior.strip() + "\n\n" if prior.strip() else "") + (research.strip() + "\n\n" if research.strip() else "")
    # §17.1308 — the previous attempt's refusal, quoted back: fix exactly that, keep the rest.
    note = (f"THE PREVIOUS ATTEMPT WAS REFUSED BY THE ENGINE'S GATE -- fix exactly this and keep everything else:\n"
            f"{str(retry_note).strip()[:2500]}\n\n") if str(retry_note or "").strip() else ""
    out: dict[str, str] = {}
    base_cap = min(1500, int(getattr(settings, "node_generation_max_tokens", 1500) or 1500))
    for p in free:
        # §17.1701 — a step that only READS is its own evidence (§17.1680): no separate check is drawn. Live (job e5e22b92
        # R3 "Search each missing Scrubs S1 episode"), the draw for Sonarr's container came back `ls -la
        # /opt/palworld/PalServer.sh` -- a check of another guest's game server, which would have failed a good read.
        if p.name == "VERIFY_INSIDE" and _sr_only_reads(node):
            out[p.name] = ""
            continue
        prompt = (f"STEP: {node.get('title') or ''}\n\n{_text(node)}\n\n{brief_text[:4000]}\n\n{context}{note}"
                  f"Write the {p.hint} for this step.")
        text = ""
        # §17.1312 — a draw whose fence never closes was cut by the cap; try once
        # more at three times the cap, then refuse rather than ship half a file.
        for cap in (base_cap, base_cap * 3):
            resp = await generate_until_nonempty(
                model_router.generate, prompt, {"role": "model_general", "think": False},
                system=(FREE_PARAM_SYSTEM_VERIFY if p.name == "VERIFY_INSIDE" else FREE_PARAM_SYSTEM), temperature=0.1,
                max_tokens=cap,
                draws=2, label=f"template {template.name} {node.get('node_key')} {p.name}",
            )
            text = (getattr(resp, "text", "") or "").strip()
            # §17.1986 — the provider's own stop reason too: a script that stopped at its limit is cut whether or
            # not its fence happens to balance
            if not content_is_cut(text) and not reply_was_cut(resp, cap):
                break
            logger.warning("template_param_cut template=%s node=%s param=%s cap=%d chars=%d", template.name,
                           node.get("node_key"), p.name, cap, len(text))
        else:
            raise ContentCut(f"the model's {p.name} for {node.get('node_key')} was cut mid-line at {base_cap * 3} tokens "
                             f"({len(text)} chars): the step's content is too large for one draw -- split the step, or write the "
                             f"file in parts")
        fenced = strip_guest_wrappers(model_fence(text))                     # §17.1311
        if p.source == "derived":
            m = re.search(r"\d{4,8}", fenced) if p.name == "APP_ID" else re.search(r"[A-Za-z0-9_-]+", fenced)
            out[p.name] = m.group(0) if m else ""
            continue
        if p.name == "VERIFY_INSIDE":
            check = fenced.split("\n", 1)[0].strip()
            # §17.1321 — a check that looks where the work did not go is redrawn once, told where it went.
            why = check_looks_where_the_work_went(out.get("REMOTE_COMMANDS", ""), check)
            if why:
                logger.warning("template_check_redrawn template=%s node=%s why=%s", template.name, node.get("node_key"), why[:160])
                resp2 = await generate_until_nonempty(
                    model_router.generate, prompt + f"\n\nYOUR PREVIOUS CHECK WAS REFUSED: {why}. The commands are:\n{out.get('REMOTE_COMMANDS', '')[:3000]}",
                    {"role": "model_general", "think": False}, system=FREE_PARAM_SYSTEM_VERIFY, temperature=0.1,
                    max_tokens=base_cap, draws=2, label=f"template {template.name} {node.get('node_key')} {p.name} redraw")
                check2 = strip_guest_wrappers(model_fence((getattr(resp2, "text", "") or "").strip())).split("\n", 1)[0].strip()
                if check2 and not reply_was_cut(resp2, base_cap) and not check_looks_where_the_work_went(  # §17.1986
                        out.get("REMOTE_COMMANDS", ""), check2):
                    check = check2
            # §17.1496 — the slot is `bash -c "…"` on the HOST, and the model's check went in RAW:
            # `grep -q "ListenPort = 51820" wg0.conf` word-split into `bash -c "grep -q ListenPort"
            # = "51820 wg0.conf"` (grep read stdin, exited 1, and an already-met step was not
            # recorded); `awk '{print $5}'` lost its `$5` to the host. Escaped for a double-quoted
            # word -- the four characters bash expands there -- the check reaches the guest whole.
            out[p.name] = escape_for_double_quotes(check)
        else:
            _text_in = repair_apt_state_first(bootstrap_steamcmd_first(keep_a_copy_before_overwrites(fenced)))
            # §17.1343 — the grep that ended ADD130 was a line INSIDE this script, not a
            # command, so the repair runs on the rendered text as well.
            _lines, _ = grep_a_backslash_as_a_fixed_string(_text_in.split("\n"))
            out[p.name] = "\n".join(_lines)   # §17.1314, §17.1317, §17.1320, §17.1343
    return out
