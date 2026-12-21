#!/usr/bin/env python3
"""§17.1077 — the local runner: a read-only MCP server for YOUR machine.

Run this on the box the plan is about (a Proxmox host, a VM). It exposes one
tool, ``run_readonly``, and refuses anything that is not a read-only shell
shape: mutation verbs at any command head, redirects (except /dev/null),
pipes into an interpreter, or anything it cannot parse. The engine applies
the same gate before sending. Nothing here is a default: you register it in
the engine (`POST /mcp/servers`), set `ASSIST_LOCAL_RUNNER_SERVER`, and the
state check stops asking you to paste.

    pip install "mcp>=2.0"        # the only dependency
    python3 local_runner_mcp.py --host 0.0.0.0 --port 8790 --token <secret>

One-paste install (§17.1147, as root on the target): copies this file to
/opt/scaffold-runner, makes a venv there (installing python3-venv with apt if
the box lacks it), installs the dependencies, writes and starts the systemd
unit ``local-runner-mcp`` and checks that the port answers — then prints one
line starting with ``OK:`` or ``FAILED:``. Re-running it re-installs cleanly
(a new --token replaces the old one):

    python3 local_runner_mcp.py --install --port 8790 --token <secret>

Every executed command is echoed to this process's log and recorded by the
engine in the session transcript.

Supervised writes (§17.1185): OFF unless you install with ``--write-allow``.
Then a second tool, ``run_supervised``, runs a command that WRITES — but only
when all four hold: the command's head matches one of YOUR ``--write-allow``
prefixes (``"apt-get install" "pct set" "tee -a /etc/caddy/"``); it is not on
the short absolute denylist (disk/filesystem destroyers, host power, firewall
flush, the runner's own service); it carries an approval the engine signed
for these exact bytes with a key derived from the shared token, unexpired and
never seen before; and the engine recorded the operator's approval of that
block first. ``--install --write-allow …`` also writes
/etc/sudoers.d/scaffold-runner-writes (one full-path line per prefix,
validated with visudo) so those commands — and only those — run as root
through ``sudo -n``. Redirects are refused on this channel: write files with
``tee``. Every supervised run is logged here with its approval id.

sudo (§17.1078): the runner is unprivileged — §17.1171 made that true. It runs
as the system account `scaffold-runner` (override with `--run-as`), which
`--install` creates; before that the unit carried no `User=` and systemd ran it
as root, so the note below about dropping sudo was false. A probe that starts with `sudo`
is rewritten in one of two ways — if its command matches a prefix in
``--sudo-allow`` (e.g. ``--sudo-allow "nginx -t" "pct config"``) it runs as
``sudo -n …`` (non-interactive: it fails fast instead of waiting for a
password); otherwise the ``sudo`` is dropped and the command runs as this
user, with a note in the output so the judge knows what it is reading.
For the allowed prefixes to work without a password, add a sudoers line
for the user running this script — one per command, no wildcards:

    runner ALL=(root) NOPASSWD: /usr/sbin/nginx -t, /usr/sbin/pct config *

The allow-list is checked against the SAME read-only gate as everything
else; sudo never widens what may run, only who runs it.
"""
from __future__ import annotations

import argparse
import asyncio
import hmac
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("local-runner")

# §17.1151 — bump when the read-only gate changes. The engine compares this
# with the copy it ships (the tool description carries it) and, when the
# helper on the target is older, walks the operator through a one-paste
# refresh instead of feeding itself refusals it cannot act on.
HELPER_VERSION = "27"

# The same verb table as the engine's assist_state_check._MUTATION_RE, applied
# to the head of every simple command.
_MUTATION = re.compile(
    r"^(?:rm|rmdir|mv|cp|dd|mkfs\w*|fdisk|parted|truncate|chmod|chown|chattr|ln|tee|touch|mkdir|kill|pkill|killall|"
    r"reboot|shutdown|poweroff|halt|init|useradd|userdel|passwd|apt(?:-get)?|dpkg|yum|dnf|pacman|zypper|snap|pip3?|npm|"
    r"yarn|cargo|make|wget|visudo|crontab|iptables|nft|wg-quick)$")
_SUB_MUT = {
    "systemctl": {"start", "stop", "restart", "reload", "enable", "disable", "mask", "unmask", "daemon-reload", "edit", "set-property"},
    "service": None, "pct": {"start", "stop", "shutdown", "reboot", "create", "destroy", "set", "resize", "migrate", "clone", "template", "snapshot", "rollback", "delsnapshot", "unlock", "restore", "move", "move_volume"},
    "qm": {"start", "stop", "shutdown", "reboot", "create", "destroy", "set", "resize", "migrate", "clone", "template", "snapshot", "rollback", "delsnapshot", "unlock", "restore", "move_disk", "importdisk"},
    "docker": {"run", "rm", "rmi", "stop", "start", "restart", "kill", "create", "pull", "push", "build", "compose"},
    # §17.1156 — the Proxmox management family beyond pct/qm
    "pvesh": {"create", "set", "delete"}, "pvesm": {"add", "remove", "set", "alloc", "free", "import", "export", "prune-backups"},
    "pveum": {"add", "modify", "delete", "passwd", "useradd", "usermod", "userdel", "groupadd", "groupmod", "groupdel", "roleadd", "rolemod", "roledel", "aclmod", "acldel"},
    "pvecm": {"add", "addnode", "delnode", "create", "expected", "updatecerts"}, "pvenode": {"set", "delete", "startall", "stopall", "migrateall", "wakeonlan"},
    "virsh": {"start", "destroy", "shutdown", "reboot", "define", "undefine", "create"},
    "ufw": {"allow", "deny", "delete", "enable", "disable", "reset"}, "firewall-cmd": None,
    "ip": {"add", "del", "set", "change", "replace", "flush"}, "wg": {"set"}, "nmcli": None,
    "zfs": {"create", "destroy", "set", "snapshot", "rollback", "send", "receive"}, "zpool": {"create", "destroy", "add", "remove"},
    "git": {"clone", "pull", "checkout", "reset", "push"}, "sed": {"-i"}, "curl": {"-X", "--request", "-d", "--data", "-o", "-O", "-T", "--upload-file"},
    "bash": {"-c"}, "sh": {"-c"}, "zsh": {"-c"}, "python": {"-c"}, "python3": {"-c"}, "perl": {"-e", "-i"},
}

# §17.1150 — READ forms of tools whose HEAD is a mutation verb: `dpkg -l`,
# `iptables -S`, `pip list`, `crontab -l`… The head table stays conservative
# (a bare `iptables` is a write); these exact query shapes are the exception,
# judged on the argv, with an explicit deny list where a read flag can share
# a line with a write flag. THE SAME TABLE lives in app/modules/assist_state_check.py
# (the engine gates before sending); tests/test_local_runner.py asserts parity.
_READ_FORMS: dict = {
    "dpkg": {"flags": {"-l", "-L", "-s", "-S", "-V", "-p", "--list", "--status", "--listfiles", "--search",
                       "--print-architecture", "--get-selections", "--print-avail", "--verify"}},
    "apt": {"subs": {"list", "show", "policy", "search", "depends", "rdepends"}},
    "apt-get": {"subs": {"check"}},
    "iptables": {"flags": {"-S", "-L", "--list", "--list-rules"},
                 "deny": {"-A", "-I", "-D", "-F", "-X", "-P", "-N", "-R", "-E", "-Z", "-C", "--append", "--insert", "--delete",
                          "--flush", "--policy", "--new-chain", "--delete-chain", "--rename-chain", "--replace", "--zero"}},
    "ip6tables": {"flags": {"-S", "-L", "--list", "--list-rules"},
                  "deny": {"-A", "-I", "-D", "-F", "-X", "-P", "-N", "-R", "-E", "-Z", "-C", "--append", "--insert", "--delete",
                           "--flush", "--policy", "--new-chain", "--delete-chain", "--rename-chain", "--replace", "--zero"}},
    "nft": {"subs": {"list"}},
    "pip": {"subs": {"list", "show", "freeze", "check", "debug"}},
    "pip3": {"subs": {"list", "show", "freeze", "check", "debug"}},
    "npm": {"subs": {"ls", "list", "view", "outdated", "version"}},
    "snap": {"subs": {"list", "info", "find", "version", "changes"}},
    "crontab": {"flags": {"-l"}, "deny": {"-e", "-r", "-i"}},
    "ufw": {"subs": {"status", "version", "show"}},
    "firewall-cmd": {"flag_prefix": ("--list-", "--get-", "--state", "--query-", "--info-", "--version")},
    "update-alternatives": {"flags": {"--display", "--list", "--query", "--get-selections"}},
    # §17.2321 — `make -n` is not read-only (`$(shell …)` runs while parsing, `+` lines run): removed. rpm and
    # ldconfig read ONLY in these forms (`rpm -e`, `rpm --eval '%(cmd)'`, a bare `ldconfig` rewrites the cache).
    "rpm": {"flags": {"-q", "--query"},
            "only": {"-q", "--query", "-a", "--all", "-i", "--info", "-l", "--list", "-f", "--file", "-c",
                     "--configfiles", "-d", "--docfiles", "-R", "--requires", "--provides", "--whatprovides",
                     "--whatrequires", "--changelog", "--last", "-s", "--state", "--scripts", "--dump"}},
    "ldconfig": {"flags": {"-p", "--print-cache"}, "only": {"-p", "--print-cache"}},
    "nginx": {"flags": {"-t", "-T", "-v", "-V"}, "deny": {"-s", "-g"}},
    "apache2ctl": {"flags": {"-t", "-S", "-v", "-V", "-M", "configtest"}},
    "httpd": {"flags": {"-t", "-S", "-v", "-V", "-M"}},
    "sshd": {"flags": {"-t", "-T"}},
    "named-checkconf": {"flags": {"-z", "-p"}},
    # §17.1476 — the BMC: a read is an exact leading-word FORM (`sel elist` reads, `sel clear` writes; `mc watchdog
    # get` reads, `mc reset cold` resets the BMC). Live: ADD157/ADD158's only BMC check, `ipmitool mc watchdog get`,
    # was not a read, so it was dropped from the verify and ADD158 refused "this block has no check at all".
    "ipmitool": {"forms": (("sel",), ("sel", "list"), ("sel", "elist"), ("sel", "info"), ("sel", "time", "get"),
                           ("sdr",), ("sdr", "list"), ("sdr", "elist"), ("sdr", "type"), ("sdr", "get"),
                           ("sdr", "info"), ("mc", "info"), ("mc", "guid"), ("mc", "watchdog", "get"),
                           ("mc", "selftest"), ("chassis", "status"), ("chassis", "restart_cause"),
                           ("chassis", "poh"), ("fru",), ("fru", "print"), ("fru", "list"), ("sensor",),
                           ("sensor", "list"), ("sensor", "get"), ("lan", "print"), ("user", "list"),
                           ("power", "status"), ("dcmi", "power", "reading"))},
    "ras-mc-ctl": {"flags": {"--errors", "--summary", "--status", "--layout", "--error-count", "--print-labels",
                             "--guess-labels", "--mainboard"}},
}


def read_form(argv) -> bool:
    """True when ``argv`` is one of the READ shapes in ``_READ_FORMS``."""
    rule = _READ_FORMS.get(argv[0].rsplit("/", 1)[-1]) if argv else None
    if not rule:
        return False
    args = list(argv[1:])
    if any(a in rule.get("deny", ()) for a in args):
        return False
    if "only" in rule:          # §17.2321 — every option (getopt-style, bundles split) a read option
        opts = [o for o, _v in _options(argv[0].rsplit("/", 1)[-1], args)[0]]
        return any(o in rule["flags"] for o in opts) and all(o in rule["only"] for o in opts)
    if "flags" in rule:
        return any(a in rule["flags"] for a in args)
    if "subs" in rule:
        first = next((a for a in args if not a.startswith("-")), None)
        return first in rule["subs"] and _verbs_read(argv[0].rsplit("/", 1)[-1], args)   # §17.2110 — `npm version patch`
    if "flag_prefix" in rule:
        opts = [a for a in args if a.startswith("-")]
        return bool(opts) and all(a.startswith(rule["flag_prefix"]) for a in opts)
    if "forms" in rule:
        # §17.1476 — the whole sequence of words, flags not allowed (a flag can carry a host or a password)
        if any(a.startswith("-") for a in args):
            return False
        return any(tuple(args[:len(f)]) == f and (len(args) == len(f) or f[-1] in ("type", "get", "list", "elist",
                                                                                  "print")) for f in rule["forms"])
    return False


def split_segments(cmd: str) -> list[str]:
    """§17.1151 — split on `||`, `&&`, `;`, `|` OUTSIDE quotes. The naive split
    broke `grep -E 'net0|hostpci'` into an unbalanced quote → "unparsable"
    (live, three refusals in a row on the operator's step).

    §17.2314 — and on EVERY other list operator the shell honours: a lone `&` (background, then the next command)
    and an unquoted newline. `cat /etc/hosts & rm -rf /x` and `cat x<LF>touch y` were judged as ONE `cat` here and
    then run by /bin/sh as two commands. `>&2`, `2>&1`, `&>/dev/null` and `|&` are redirections, not operators."""
    out: list[str] = []
    buf: list[str] = []
    q: str | None = None
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if q:
            buf.append(ch)
            if ch == "\\" and q == '"' and i + 1 < len(cmd):
                buf.append(cmd[i + 1]); i += 2; continue
            if ch == q:
                q = None
        elif ch in ("'", '"'):
            q = ch; buf.append(ch)
        elif ch == "\\" and i + 1 < len(cmd):
            buf.append(ch); buf.append(cmd[i + 1]); i += 2; continue
        elif cmd.startswith(("||", "&&"), i):
            out.append("".join(buf)); buf = []; i += 2; continue
        elif ch in (";", "|", "\n") or (ch == "&" and cmd[i - 1:i] not in (">", "<") and cmd[i + 1:i + 2] != ">"):
            out.append("".join(buf)); buf = []
        else:
            buf.append(ch)
        i += 1
    out.append("".join(buf))
    return [o for o in out if o.strip()]


# §17.1171 — an INTERPRETER is never a read on its own; what it RUNS is the
# command, and when the gate cannot see that, it refuses. Audit 2026-09-25
# measured all of these passing BOTH gates: `bash -lc 'rm -rf /'`,
# `sudo bash -lc 'rm -rf /etc'`, `sh -ec 'shutdown -h now'`,
# `perl -le 'unlink "/etc/passwd"'`, `bash /tmp/x.sh`, `source /tmp/x.sh`, and
# a bare `bash` (an interactive shell). The head `bash -lc` matched no mutation
# verb and `shell_ast._SCRIPT_FLAGS` matched `-c` as an exact token, so the
# payload was never judged. Same shape as §17.1166 (`sudo`) and §17.1152
# (`pct exec … -- sh -c`): the wrapper is judged on what it runs.
#
# THE SAME TABLE + HELPER live in scripts/local_runner_mcp.py (the runner
# re-gates on its side); tests/test_local_runner.py pins them byte-equal.
_SHELL_INTERPRETERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})
# Languages this gate cannot judge. An inline script here is refused outright:
# "read-only Python" is not a question a shell-command gate can answer, and
# recursing the payload through the SHELL gate is unsound in both directions
# (live: `python3 -Ic "import os"` passed because no fragment looked like a
# shell mutation; `python3 -c "import os;os.system('rm -rf /x')"` was refused
# only because tree-sitter happened to surface `rm` as a head).
# NOT awk/sed: both are read-only in the idioms probes actually use
# (`… | awk 'NR==2{print $1}'` is pinned by an existing parity test) and their
# write forms (`awk '…system("rm")…'`, `sed -i`) are the denylist's business.
_OPAQUE_INTERPRETERS = frozenset({
    "python", "python2", "python3", "pypy", "pypy3", "perl", "ruby", "node",
    "nodejs", "php", "lua", "tclsh", "Rscript",
})
# A `source`d / `.`-ed file is an unseen script, exactly like `bash file.sh`.
_SOURCE_BUILTINS = frozenset({"source", "."})
# `-c` in any short-flag bundle: -c, -lc, -ec, -xc, -uc, -Ic …
_SHELL_SCRIPT_FLAG_RE = re.compile(r"^-[A-Za-z]*c$")


def interpreter_script(argv: list) -> str | None:
    """What an interpreter invocation RUNS, or ``None`` when ``argv`` is not one.

    Returns the INLINE script for a shell interpreter given ``-c`` in any
    short-flag bundle (``-c``, ``-lc``, ``-ec``, ``-xc``) or ``--command``.
    Returns ``""`` — meaning REFUSE — for every other interpreter shape: a
    script file, stdin, ``-s``, ``-m``, a bare interactive shell, a ``source``d
    file, or any opaque-language interpreter. ``""`` says the gate cannot see
    what runs, and a command it cannot see is not a read.
    """
    head = argv[0].rsplit("/", 1)[-1] if argv else ""
    if head in _SOURCE_BUILTINS or head in _OPAQUE_INTERPRETERS:
        return ""
    if head not in _SHELL_INTERPRETERS:
        return None
    args = list(argv[1:])
    for i, a in enumerate(args):
        if a == "--":
            break
        if a == "--command" or _SHELL_SCRIPT_FLAG_RE.match(a):
            return " ".join(args[i + 1:i + 2]).strip()
    return ""


# §17.1173 — the head must be a KNOWN READER. `_MUTATION_RE` is a ~90-verb
# DENYLIST, and the audit of 2026-09-25 measured what a denylist always
# measures: everything it does not name. All of these passed BOTH gates —
#   find -delete / -exec rm, tar -C /, rsync, shred, install, xargs rm,
#   awk 'BEGIN{system("rm -rf /x")}', systemd-run, nsenter, busybox rm,
#   lvremove, mount -o remount,rw /, git clean -fdx, psql -c 'DROP TABLE',
#   chsh, unlink, setfacl, wipefs, blkdiscard, sgdisk, mknod, chroot, …
# — because none of their verbs was on the list. The denylist stays as the
# first gate (it is battle-tested and encodes every §-numbered incident); this
# is the second, and it decides the other way round: a head the engine does
# not KNOW to be a reader is not a read.
#
# The tables were built against the operator's own probe history — 318 real
# commands replayed out of `assist_turns` — so they cover what the engine
# actually generates rather than what a list-writer imagines. That replay is
# also the acceptance test: 318/318 still allowed, 63/63 leak shapes refused.
#
# THE SAME TABLES + HELPER live in scripts/local_runner_mcp.py (the runner
# re-gates on its side); tests/test_local_runner.py pins them byte-equal.
# §17.1173 — shell KEYWORDS. The helper splits on `;`/`|`, so a loop arrives as
# the segments `for ip in A B`, `do <cmd>`, `done`. A loop HEADER runs nothing;
# `do`/`then`/`else` are followed by the real command and must be stripped, not
# trusted — `do rm -rf /` has to reach the verb.
_SHELL_HEADERS = frozenset({"for", "while", "until", "case", "select", "if", "elif"})
_SHELL_PREFIXES = frozenset({"do", "then", "else"})
_SHELL_CLOSERS = frozenset({"done", "fi", "esac", "}", "{", ";;"})

_READ_ONLY_HEADS = frozenset({
    # text and files
    "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "zgrep", "zcat",
    "cut", "tr", "sort", "uniq", "nl", "od", "xxd", "strings", "rev", "fold",
    "join", "comm", "diff", "cmp", "column", "md5sum", "sha1sum", "sha256sum",
    "b2sum", "cksum", "ls", "stat", "file", "readlink", "realpath", "basename",
    "dirname", "du", "df", "findmnt", "mountpoint", "lsattr", "getfacl",
    "namei", "tree",
    # shell meta with no effect
    "echo", "printf", "true", "false", "test", "[", "[[", ":", "seq", "expr",
    "date", "sleep", "which", "type", "pwd", "id", "groups", "whoami",
    "logname", "getent", "locale", "tty", "printenv",
    # system state
    "uname", "hostname", "arch", "nproc", "uptime", "free", "vmstat", "iostat",
    "mpstat", "lscpu", "lsmem", "lsblk", "lsusb", "lspci", "lsmod", "lsof",
    "dmidecode", "sensors", "smartctl", "nvidia-smi", "dmesg", "last", "w",
    "who", "ps", "pgrep", "pidof", "top", "htop",
    # network reads
    "ss", "netstat", "ping", "ping6", "traceroute", "tracepath", "mtr", "arp",
    # §17.1288l — a SWEEP is a read: the engine's own §17.1286 rule asks for
    # `nmap -sn <subnet>` before `ip neigh`, and the guest gate refused the
    # draft that obeyed it. nmap's output flags (`-o*`) and scripts are
    # denied below.
    "arp-scan", "fping", "nmap",
    # §17.1290d — a packet CAPTURE is a read: the engine could not see why a guest it
    # had just installed got no DHCP lease. Writing a capture file (-w/-C/-G/-z) is denied below.
    "tcpdump",
    "dig", "nslookup", "host", "whois", "getconf", "ethtool", "iwconfig",
    # package and module queries (binaries that cannot install)
    "dpkg-query", "modinfo", "ldd",
    # LVM / storage display
    "lvs", "vgs", "pvs", "lvdisplay", "vgdisplay", "pvdisplay", "blkid",
    # nc/ncat SCAN (`nc -z host port`) is a read — the engine's own
    # assist_guest_reach.probe_commands emits it. Its LISTENER and EXEC forms
    # are a backdoor, denied below.
    "nc", "ncat", "netcat",
    # data shaping
    "jq", "yq", "base64", "numfmt",
    # find READS; its write ACTIONS are denied below. Dropping it entirely cost
    # 8 real probes (`pct exec 101 -- find /var/lib/jellyfin -iname '*.xml'`).
    "find",
    # curl: its WRITE shapes (-X/-d/--upload-file, -o to anything but /dev/null)
    # are refused twice over above — by `_MUTATION_RE` and by the dedicated
    # curl/wget branch. `wget` is deliberately ABSENT: `_MUTATION_RE` denies it
    # unconditionally and nothing should quietly re-open it here.
    "curl",
})

# ── shared read judge ── everything from here to "end shared read judge" is BYTE-EQUAL in
# app/modules/assist_state_check.py and scripts/local_runner_mcp.py; tests/test_local_runner.py compares the text.
#
# Mixed programs: the first NON-FLAG argument must name a read subcommand.
# `_MUTATION_RE`'s write-subcommand patterns still run first, so these two
# tables disagree only in the direction they fail — which is the point.
# §17.2110 — and the words AFTER it are judged too (`_READ_VERBS`): `git branch evil`, `ip link set vmbr0 down`,
# `docker image prune -af`, `qm guest cmd 106 shutdown` all named a read subcommand and passed both gates.
_READ_SUBCOMMANDS = {
    "systemctl": {"status", "show", "cat", "is-active", "is-enabled", "is-failed",
                  "is-system-running", "list-units", "list-unit-files",
                  "list-timers", "list-sockets", "list-dependencies", "list-jobs",
                  "get-default", "show-environment"},
    "journalctl": set(),        # flag-only: no subcommand vocabulary; its write flags are denied below
    "firewall-cmd": set(),      # flag-only: its options must be read options (_READ_HEAD_FLAG_ALLOW)
    "pct":   {"config", "status", "list", "df", "listsnapshot", "pending",
              "cpusets", "exec"},
    "qm":    {"config", "status", "list", "listsnapshot", "pending", "showcmd",
              "cloudinit", "agent", "guest"},
    "pvesh": {"get", "ls", "usage"},
    "pvesm": {"status", "list", "path", "scan", "apiinfo"},
    "pveum": {"user", "group", "role", "acl", "pool", "realm"},
    "pvecm": {"status", "nodes", "apiver"},
    "pvenode": {"config", "cert", "task"},
    "pveam": {"available", "list"},
    "pve-firewall": {"status", "compile", "localnet", "simulate"},
    "zfs":   {"list", "get", "holds", "version"},
    "zpool": {"list", "status", "get", "history", "iostat", "version"},
    "ip":    {"addr", "address", "a", "link", "l", "route", "r", "neigh", "n",
              "rule", "netns", "maddr", "mroute", "tunnel", "monitor"},
    "bridge": {"link", "fdb", "vlan", "mdb", "monitor"},
    "docker": {"ps", "inspect", "logs", "images", "image", "version", "info",
               "stats", "top", "port", "history", "events", "diff", "context"},
    "podman": {"ps", "inspect", "logs", "images", "version", "info", "stats", "top"},
    "virsh": {"list", "dominfo", "domstate", "dumpxml", "domblklist",
              "domiflist", "nodeinfo", "version", "capabilities", "pool-list",
              "net-list"},
    "git":   {"status", "log", "diff", "show", "branch", "remote", "rev-parse",
              "describe", "ls-files", "ls-remote", "blame", "tag", "cat-file",
              "config", "shortlog", "reflog"},
    "tailscale": {"status", "ip", "netcheck", "version", "whois", "ping", "dns",
                  "licenses"},
    "caddy": {"version", "validate", "fmt", "environ", "list-modules", "adapt"},
    "nmcli": {"device", "dev", "connection", "con", "general", "networking",
              "radio", "monitor"},
    "wg":    {"show", "showconf"},
    "ufw":   {"status", "version", "show", "app"},
    "apt":   {"list", "show", "policy", "search", "depends", "rdepends"},
    "apt-get": {"check"},
    "snap":  {"list", "info", "find", "version", "changes", "connections"},
    "pip":   {"list", "show", "freeze", "check", "debug", "config"},
    "pip3":  {"list", "show", "freeze", "check", "debug", "config"},
    "npm":   {"ls", "list", "view", "outdated", "version", "config", "root", "prefix"},
    "timedatectl": {"status", "show", "list-timezones"},
    "hostnamectl": {"status", "show"},
    "loginctl": {"list-sessions", "list-users", "show-session", "show-user",
                 "session-status"},
    "resolvectl": {"status", "query", "statistics", "dns", "domain"},
    "networkctl": {"status", "list", "lldp"},
    "pm2": {"list", "ls", "status", "show", "describe", "logs", "info", "jlist",
            "prettylist", "env", "report"},
    # §17.2321 — `iw dev wlan0 del`, `iw reg set US` and `apt-cache gencaches` were reads; now by grammar
    "iw": {"dev", "phy", "list", "reg"},
    "apt-cache": {"show", "showpkg", "showsrc", "policy", "depends", "rdepends", "search", "pkgnames", "madison",
                  "stats", "unmet"},
}

# §17.2110 — what may follow a read subcommand. A spec is one of: None — anything (the words are operands);
# an int N — at most N more words; a frozenset — the next word, if any, must be one of these (operands after it);
# a dict — the next word, if any, must be a key, and its value judges the rest; ("*", spec) — one operand
# (a VM id), then spec. Words are the non-flag arguments. A subcommand with no entry takes operands only.
_SHOW_VERBS = frozenset({"show", "sho", "sh", "s", "list", "lis", "li", "lst", "ls", "l", "help"})
_QGA_READS = frozenset({"get-fsinfo", "get-host-name", "get-memory-block-info", "get-memory-blocks", "get-osinfo",
                        "get-time", "get-timezone", "get-users", "get-vcpus", "info", "network-get-interfaces", "ping",
                        "fsfreeze-status"})
_READ_VERBS = {
    "ip": {**{o: _SHOW_VERBS | {"get"} for o in ("addr", "address", "a", "link", "l", "route", "r", "neigh", "n",
                                                  "rule", "maddr", "mroute", "tunnel")},
           "netns": frozenset({"list", "ls", "identify", "pids", "list-id"}), "monitor": None},
    "bridge": {**{o: _SHOW_VERBS for o in ("link", "fdb", "vlan", "mdb")}, "monitor": None},
    "docker": {"image": frozenset({"ls", "list", "inspect", "history"}),
               "context": frozenset({"ls", "list", "inspect", "show"})},
    "git": {"remote": frozenset({"show", "get-url"})},    # config/branch/tag/reflog: _git_reads
    "nmcli": {"general": {"status": 0, "permissions": 0, "hostname": 0, "logging": 0},
              "networking": {"connectivity": None}, "radio": {"all": 0, "wifi": 0, "wwan": 0},
              **{c: frozenset({"show", "s"}) for c in ("connection", "con")},
              **{d: {"status": None, "show": None, "s": None, "wifi": frozenset({"list"}),
                     "lldp": frozenset({"list"})} for d in ("device", "dev")}},
    "resolvectl": {"dns": 1, "domain": 1},
    "npm": {"version": 0, "config": frozenset({"get", "list", "ls"})},
    "pip": {"config": frozenset({"get", "list", "debug"})},
    "pip3": {"config": frozenset({"get", "list", "debug"})},
    "qm": {"guest": {"cmd": ("*", _QGA_READS), "exec-status": None}, "agent": ("*", _QGA_READS),
           "cloudinit": frozenset({"dump", "pending"})},
    "pveum": {"user": {"list": None, "permissions": None, "token": frozenset({"list", "permissions"}),
                       "tfa": frozenset({"list"})},
              **{o: frozenset({"list"}) for o in ("group", "role", "acl", "pool", "realm")}},
    "pvenode": {"cert": frozenset({"info"}), "config": frozenset({"get"}), "task": frozenset({"list", "log", "status"})},
    "tailscale": {"dns": frozenset({"status", "query"})},
    "ufw": {"app": frozenset({"list", "info"})},
    "iw": {"dev": ("*", {"info": 0, "link": 0, "get": None, "station": frozenset({"dump"}),
                         "scan": frozenset({"dump"}), "survey": frozenset({"dump"})}),
           "phy": ("*", {"info": 0, "channels": 0, "get": None}), "list": 0, "reg": frozenset({"get"})},
}

# §17.2110 — git's listers create what they are given a name for (`git branch evil`, `git tag v9`).
_GIT_LISTERS = {
    "branch": {"write": "dDmMcCuft", "list": "l",
               "write_long": ("--delete", "--move", "--copy", "--set-upstream", "--unset-upstream",
                              "--edit-description", "--force", "--track", "--no-track", "--create-reflog"),
               "list_long": ("--list", "--show-current"),
               "values": ("--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort",
                          "--format", "--color", "--column", "--abbrev")},
    "tag": {"write": "dasufmFe", "list": "ln",
            "write_long": ("--delete", "--annotate", "--sign", "--local-user", "--force", "--message", "--file",
                           "--edit", "--create-reflog", "--cleanup"),
            "list_long": ("--list",),
            "values": ("--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort",
                       "--format", "--color", "--column")},
}
_GIT_CONFIG = {"read": ("--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color", "--get-colorbool",
                        "--list", "-l"),
               "write": ("--unset", "--unset-all", "--add", "--replace-all", "--rename-section", "--remove-section",
                         "--edit", "-e"),
               "values": ("--file", "-f", "--blob", "--type", "--default", "--comment"),
               "read_verbs": ("get", "list"),
               "write_verbs": ("set", "unset", "rename-section", "remove-section", "edit")}

# A few allowlisted readers carry ONE write flag. The same shape as the
# _READ_FORMS deny sets, applied from the read side.
# find's write ACTIONS — the C1 leak (`find /tmp -delete`,
# `find / -name '*.log' -exec rm -f {} \;`). Prefix-matched: -exec/-execdir/-ok
# /-okdir/-fprint/-fprintf/-fls all run or write.
_FIND_WRITE_PREFIXES = ("-delete", "-exec", "-ok", "-fprint", "-fls")

# §17.2111 — matched getopt-style (`_options`): inside a short-flag bundle (`nc -lp`), with an attached value
# (`curl -o/tmp/x`) and in a `--long=value` form (`nmap --script=vuln`). Exact tokens let all of those through.
_READ_HEAD_DENY_FLAGS = {
    "dmesg": {"-C", "--clear", "-c", "--read-clear", "-D", "--console-off", "-E", "--console-on", "-n",
              "--console-level"},                       # clears the ring buffer / sets the console
    "ss":    {"-K", "--kill"},                          # kills sockets
    "yq":    {"-i", "--inplace", "--in-place", "-s", "--split-exp"},   # edits in place / writes files
    "jq":    {"-i", "--in-place"},
    # §17.1288l — nmap's ping sweep is a read; a report to disk or an NSE script is not
    "nmap":  {"-o", "--script", "-sC", "-A", "--resume"},
    "tcpdump": {"-w", "-C", "-G", "-z", "-W", "-F", "--write-file"},   # §17.1290d — a capture to disk is not a read
    "caddy": {"--overwrite", "-w"},                     # `caddy fmt --overwrite` rewrites the Caddyfile
    "sort":  {"-o", "--output", "--compress-program"},
    "tree":  {"-o", "-R"},                              # §17.2321 — -R with -H writes 00Tree.html per dir
    "file":  {"-C", "--compile"},                       # §17.2321 — compiles a magic file to disk
    "apt-cache": {"-o", "--option", "-c", "--config-file", "-p", "--pkg-cache", "-s", "--src-cache"},
    "date":  {"-s", "--set"},
    "hostname": {"-F", "--file", "-b", "--boot"},
}
# tools whose single-dash words are NOT getopt bundles (`nmap -sn` is not `-s -n`): matched by prefix instead
_NO_BUNDLE = frozenset({"nmap", "nvidia-smi", "xxd", "ip", "bridge"})
# getopt value-takers: (short letters whose value is the rest of the word or the next word, long options that take
# the next word). A letter after a value-taker is its value, not a flag (`tcpdump -iwlan0`, `curl -w '%{…}'`).
_GETOPT = {
    "curl": ("ABbcCdDeEFHKmoPQrtTuUwxXyYz",
             ("--output", "--request", "--dump-header", "--trace", "--trace-ascii", "--stderr", "--header", "--user",
              "--user-agent", "--max-time", "--connect-timeout", "--write-out", "--data", "--data-raw",
              "--data-binary", "--data-urlencode", "--data-ascii", "--form", "--json", "--upload-file", "--config",
              "--cookie", "--cookie-jar", "--resolve", "--cacert", "--cert", "--key", "--proxy", "--retry", "--url",
              "--interface", "--unix-socket", "--range", "--output-dir", "--referer")),
    "tcpdump": ("BcCEFGiMrsTVwWyzZjQ", ()),
    "nc": ("IiMmOPpsTVWwXxqgGec", ()),
    "ncat": ("IiMmOPpsTVWwXxqgGec", ()),
    "netcat": ("IiMmOPpsTVWwXxqgGec", ()),
    "ss": ("fAFN", ()),
    "dmesg": ("fFlns", ()),
    "yq": ("oIps", ()),
    "jq": ("fL", ()),
    "sort": ("kotST", ("--key", "--output", "--field-separator", "--temporary-directory", "--buffer-size",
                       "--parallel", "--files0-from", "--random-source", "--batch-size", "--compress-program",
                       "--sort")),
    "uniq": ("fsw", ("--skip-fields", "--skip-chars", "--check-chars")),
    "date": ("dfr", ("--date", "--file", "--reference")),
    "tree": ("LPIHTo", ()),
    "smartctl": ("dTbrnsoStlvFPBgfq", ()),
    "hostname": ("F", ()),
    # §17.2321 — single-word option tools (_NO_BUNDLE): the second member is every option that takes the next word
    "nvidia-smi": ("", ("-i", "--id", "-d", "--display", "-l", "--loop", "-lms", "--loop-ms", "-f", "--filename")),
    "xxd": ("", ("-c", "-cols", "-g", "-groupsize", "-l", "-len", "-n", "-name", "-o", "-s", "-seek", "-R")),
    "ip": ("", ("-n", "-netns", "-f", "-family", "-rc", "-rcvbuf", "-l", "-loops")),
    "bridge": ("", ("-n", "-netns", "-f", "-family")),
    "arp": ("iH", ("--device", "--hw-type")),
    "blkid": ("cosStLUnuwOH", ("--cache-file", "--output", "--match-tag", "--size", "--match-token", "--label",
                               "--uuid", "--match-types", "--usages", "--offset", "--hint")),
    "sensors": ("c", ("--config-file",)),
    "dmidecode": ("tsdH", ("--type", "--string", "--dev-mem", "--handle", "--from-dump", "--dump-bin",
                           "--oem-string")),
    "arp-scan": ("IrtiBbF", ("--interface", "--retry", "--timeout", "--interval", "--bandwidth", "--backoff",
                             "--format")),
    "journalctl": ("uSUoptgDcFM", ("--unit", "--user-unit", "--since", "--until", "--output", "--priority",
                                   "--identifier", "--grep", "--directory", "--file", "--cursor", "--after-cursor",
                                   "--field", "--machine", "--facility", "--output-fields", "--namespace")),
}
# §17.2111 — readers whose OPERANDS can write: `uniq IN OUT` writes OUT, `hostname NAME` sets it, `iwconfig wlan0
# essid x` sets it, `date MMDDhhmm` sets the clock ("+" — only `+FORMAT` operands).
_READ_HEAD_OPERANDS = {"uniq": 1, "hostname": 0, "iwconfig": 1, "date": "+", "xxd": 1, "nvidia-smi": 0,
                       "nc": 2, "ncat": 2, "netcat": 2}
# §17.2111 — tools whose every option must be a READ option (a trailing "-" is a prefix): `ethtool -s eth0 speed 10`
# changes the link and `firewall-cmd --panic-on` drops all traffic; a deny list would miss the next one.
_READ_HEAD_FLAG_ALLOW = {
    "ethtool": frozenset({"-i", "--driver", "-k", "--show-features", "--show-offload", "-S", "--statistics", "-a",
                          "--show-pause", "-c", "--show-coalesce", "-g", "--show-ring", "-l", "--show-channels", "-m",
                          "--dump-module-eeprom", "--module-info", "-e", "--eeprom-dump", "-P", "--show-permaddr",
                          "-T", "--show-time-stamping", "-x", "--show-rxfh-indir", "--show-rxfh", "-d",
                          "--register-dump", "--show-eee", "--show-priv-flags", "--show-fec", "-n", "-u",
                          "--show-nfc", "--show-ntuple", "--json", "-I", "--include-statistics", "-h", "--help",
                          "--version", "--show-"}),
    "iwconfig": frozenset({"--help", "--version"}),
    "firewall-cmd": frozenset({"--list-", "--get-", "--query-", "--info-", "--state", "--version", "--zone",
                               "--permanent", "--policy", "-h", "--help", "-q", "--quiet"}),
    # §17.2321 — review 2026-12-12: these heads each had a write/exec option both gates passed (`nvidia-smi -r/-pl/-pm`,
    # `arp -d/-s`, `xxd -r`, `blkid -c/-g`, `sensors -s`, `dmidecode --dump-bin`, `arp-scan -W`, `smartctl -l
    # scterc,70,70`, `journalctl --cursor-file`, `ip -batch -`, `nc` sending stdin). Their READ options, listed:
    "nvidia-smi": frozenset({"-q", "--query", "-L", "--list-gpus", "-B", "--list-excluded-gpus", "-i", "--id", "-d",
                             "--display", "-x", "--xml-format", "--format", "--query-", "-l", "--loop", "-lms",
                             "--loop-ms", "-u", "--unit", "-h", "--help", "--version"}),
    "xxd": frozenset({"-a", "-autoskip", "-b", "-bits", "-c", "-cols", "-C", "-capitalize", "-d", "-e", "-g",
                      "-groupsize", "-h", "-help", "-i", "-include", "-l", "-len", "-n", "-name", "-o", "-p", "-ps",
                      "-postscript", "-plain", "-s", "-seek", "-u", "-v", "-version", "-R"}),
    "arp": frozenset({"-a", "--all", "-n", "--numeric", "-e", "-v", "--verbose", "-i", "--device", "-H",
                      "--hw-type"}),
    "blkid": frozenset({"-o", "--output", "-s", "--match-tag", "-t", "--match-token", "-p", "--probe", "-i", "--info",
                        "-k", "--list-filesystems", "-l", "--list-one", "-L", "--label", "-U", "--uuid", "-d",
                        "--no-encoding", "-n", "--match-types", "-u", "--usages", "-S", "--size", "-O", "--offset",
                        "-H", "--hint", "-V", "--version", "-h", "--help"}),
    "sensors": frozenset({"-u", "-A", "--no-adapter", "-j", "-f", "--fahrenheit", "-c", "--config-file", "-h",
                          "--help", "-v", "--version"}),
    "dmidecode": frozenset({"-t", "--type", "-s", "--string", "-q", "--quiet", "-u", "--dump", "-d", "--dev-mem",
                            "-H", "--handle", "--from-dump", "--oem-string", "--no-sysfs", "--no-quirks", "-V",
                            "--version", "-h", "--help"}),
    "arp-scan": frozenset({"-l", "--localnet", "-I", "--interface", "-q", "--quiet", "-x", "--plain", "-g",
                           "--ignoredups", "-N", "--numeric", "-r", "--retry", "-t", "--timeout", "-i", "--interval",
                           "-B", "--bandwidth", "-b", "--backoff", "-R", "--random", "-F", "--format", "-V",
                           "--version", "-h", "--help", "-v", "--verbose"}),
    "smartctl": frozenset({"-a", "--all", "-x", "--xall", "-i", "--info", "-H", "--health", "-A", "--attributes",
                           "-c", "--capabilities", "-l", "--log", "-d", "--device", "-j", "--json", "-q",
                           "--quietmode", "-n", "--nocheck", "-f", "--format", "-T", "--tolerance", "-b", "--badsum",
                           "-r", "--report", "-g", "--get", "--scan", "--scan-open", "--identify", "-h", "--help",
                           "-V", "--version"}),
    "journalctl": frozenset({"-u", "--unit", "--user-unit", "-n", "--lines", "-b", "--boot", "-S", "--since", "-U",
                             "--until", "--no-pager", "-o", "--output", "--output-fields", "-p", "--priority", "-k",
                             "--dmesg", "-t", "--identifier", "-g", "--grep", "--case-sensitive", "-r", "--reverse",
                             "-e", "--pager-end", "-x", "--catalog", "-q", "--quiet", "-a", "--all", "-l", "--full",
                             "--no-full", "--utc", "--system", "--user", "-f", "--follow", "--no-hostname",
                             "--no-tail", "--list-boots", "--disk-usage", "-F", "--field", "-N", "--fields",
                             "--header", "-m", "--merge", "-D", "--directory", "--file", "--facility", "-c",
                             "--cursor", "--after-cursor", "--show-cursor", "-h", "--help", "--version"}),
    "nc": frozenset({"-z", "-w", "-v", "-n", "-4", "-6", "-u"}),
    "ncat": frozenset({"-z", "-w", "--wait", "-v", "--verbose", "-n", "--nodns", "-4", "-6", "-u", "--udp"}),
    "netcat": frozenset({"-z", "-w", "-v", "-n", "-4", "-6", "-u"}),
    "ip": frozenset({"-4", "-6", "-0", "-j", "-json", "-p", "-pretty", "-d", "-details", "-s", "-stats",
                     "-statistics", "-br", "-brief", "-c", "-color", "-o", "-oneline", "-h", "-human",
                     "-human-readable", "-r", "-resolve", "-a", "-all", "-t", "-timestamp", "-ts", "-tshort", "-iec",
                     "-N", "-Numeric", "-n", "-netns", "-f", "-family", "-V", "-Version", "-help"}),
    "bridge": frozenset({"-4", "-6", "-j", "-json", "-p", "-pretty", "-d", "-details", "-s", "-stats",
                         "-statistics", "-c", "-color", "-o", "-oneline", "-n", "-netns", "-f", "-family", "-t",
                         "-timestamp", "-compressvlans", "-h", "-help", "-V", "-Version"}),
}
#: §17.2321 — an allowed option whose VALUE can still write: `smartctl -l scterc,70,70` SETS the timeout
_OPT_VALUE_RE = {"smartctl": {"-l": r"[A-Za-z]+", "--log": r"[A-Za-z]+"}}

# awk reads in every idiom the corpus uses (`… | awk 'NR==2{print $1}'`) and
# WRITES the moment its program calls out: `awk 'BEGIN{system("rm -rf /x")}'`
# was a measured leak. Judge the program text, not the head.
# §17.2109 — and judge it as awk, not as a regex over the raw text: `print > FILENAME` (an unquoted target) and
# `"cmd" | getline` slipped the old `>\s*["']` / `\|\s*["']`, while `$3 > 100` is a comparison, not a write.
_AWK_CALLS_RE = re.compile(r"\bsystem\s*\(|\bclose\s*\(|\bENVIRON\b|@load\b|@include\b|(?<!\|)\|(?!\|)")
_AWK_PRINT_REDIRECT_RE = re.compile(r"\bprintf?\b[^;{}\n]*>")
_AWK_WRITE_OPTS = "fEilopdDW"          # program file, extension load, pretty-print / profile / dump to a file
_AWK_WRITE_LONG = ("--file", "--exec", "--include", "--load", "--pretty-print", "--profile", "--dump-variables",
                   "--debug")
# the runner splits with shlex, so `2>&1` / `2>/dev/null` / `2> /dev/null` reach head_reads as words; they are
# shell plumbing (the redirect itself is judged before), never an operand or a verb
_REDIRECT_WORD_RE = re.compile(r"^(?:\d+|&)?(?:>>?|<)(?:&?[\d-]+|/dev/null)?$")
# sed's one-letter commands that only read or edit the pattern space
_SED_SIMPLE = frozenset("=dDgGhHlLnNpPxzFqQ")


def _without_redirects(args: list) -> list:
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif _REDIRECT_WORD_RE.match(a):
            skip = a.endswith((">", "<"))      # `2> /dev/null`: the target is the next word
        else:
            out.append(a)
    return out


def _options(name: str, args: list) -> tuple[list, list]:
    """§17.2111 — getopt-style: ``([(option, value), …], operands)``. ``-lp`` is ``-l`` and ``-p``; ``--x=1`` is
    ``--x`` with ``1``; a short letter in ``_GETOPT[name]`` takes the rest of its word (or the next word) as value."""
    short_vals, long_vals = _GETOPT.get(name, ("", ()))
    opts, operands = [], []
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            operands.extend(args[i:])
            break
        if a.startswith("--") or (name in _NO_BUNDLE and a.startswith("-") and len(a) > 1):
            n, eq, v = a.partition("=")
            if not eq and n in long_vals and i < len(args):
                v = args[i]
                i += 1
            opts.append((n, v if (eq or n in long_vals) else None))
        elif a.startswith("-") and len(a) > 1:
            for j, ch in enumerate(a[1:], 2):
                if ch in short_vals:
                    v = a[j:]
                    if not v and i < len(args):
                        v = args[i]
                        i += 1
                    opts.append(("-" + ch, v))
                    break
                opts.append(("-" + ch, None))
        else:
            operands.append(a)
    return opts, operands


def _flag_denied(name: str, args: list) -> bool:
    """§17.2111 — a deny flag anywhere: in a bundle, with an attached value, in a ``--long=value`` form, or as a
    longer ``--long-…`` of the same family (``--data`` denies ``--data-binary``)."""
    deny = _READ_HEAD_DENY_FLAGS.get(name)
    if not deny:
        return False
    if name in _NO_BUNDLE:
        for a in args:
            if a == "--":
                break
            n = a.split("=", 1)[0]
            for d in deny:
                if d.startswith("--"):
                    if n.startswith(d):
                        return True
                elif a.startswith(d) or (len(d) == 3 and a[:2] == d[:2] and d[2] in a[2:]):
                    return True
        return False
    for o, _v in _options(name, args)[0]:
        if o in deny:
            return True
        if o.startswith("--") and any(d.startswith("--") and (o.startswith(d) or (len(o) > 4 and d.startswith(o)))
                                      for d in deny):
            return True
    return False


def _flags_allowed(name: str, args: list) -> bool:
    """Every option an allow-listed READ option (a trailing "-" entry is a prefix). §17.2321 — judged on the raw
    words AND getopt-style: a short bundle (`arp -an`) is each letter, up to a letter that takes a value; a word a
    value-taker would swallow is still judged when it looks like an option (`journalctl -b --cursor-file=F`); and a
    value with its own rule (`_OPT_VALUE_RE`) must match it."""
    allow = _READ_HEAD_FLAG_ALLOW.get(name)
    if allow is None:
        return True

    def ok(o: str) -> bool:
        return o in allow or any(p.endswith("-") and o.startswith(p) for p in allow)

    short_vals = _GETOPT.get(name, ("", ()))[0]
    for a in args:
        if a == "--":
            break
        if not a.startswith("-") or len(a) < 2 or re.match(r"-\d", a):
            continue
        if ok(a.split("=", 1)[0]):
            continue
        if a.startswith("--") or name in _NO_BUNDLE:
            return False
        for ch in a[1:]:
            if not ok("-" + ch):
                return False
            if ch in short_vals:
                break
    rules = _OPT_VALUE_RE.get(name, {})
    return all(v is None or o not in rules or re.fullmatch(rules[o], v) for o, v in _options(name, args)[0])


def _operands_read(name: str, args: list) -> bool:
    rule = _READ_HEAD_OPERANDS.get(name)
    if rule is None:
        return True
    operands = _options(name, args)[1]
    if rule == "+":
        return all(o.startswith("+") for o in operands)
    return len(operands) <= rule


def _curl_reads(args: list) -> bool:
    """§17.2111 — curl reads unless it sends a body or a method, reads a config, or writes a file. Judged per option,
    so `-sXPOST`, `-o/tmp/x`, `--data-binary`, `--json`, `-F`, `-K`, `-c jar` are what they are.
    §17.2317 — and only over HTTP(S): every URL (operand or `--url`) by `_CURL_URL_RE`; FTP commands (`-Q`), mail,
    a session file, a default protocol, and a `-w` that writes (`%output{F}`) are refused."""
    opts, operands = _options("curl", args)
    if not all(_CURL_URL_RE.match(u) for u in operands + [v or "" for o, v in opts if o == "--url"]):
        return False
    for o, v in opts:
        if o in _CURL_REFUSED or o.startswith(("--mail", "--proto")) or (
                o in ("-w", "--write-out") and "%output" in (v or "")):
            return False
        if o in ("-o", "--output", "-D", "--dump-header", "--trace", "--trace-ascii", "--stderr"):
            if v not in ("/dev/null", "-"):
                return False
        elif o in ("-d", "-F", "-T", "-K", "-O", "-c", "-X") or o.startswith(
                ("--data", "--form", "--json", "--upload-file", "--config", "--remote-name", "--cookie-jar",
                 "--request", "--output-dir", "--create-dirs", "--libcurl", "--etag-save", "--hsts", "--alt-svc",
                 "--ftp-create-dirs")):
            return False
    return True


def _sed_regex_end(s: str, i: int, delim: str) -> int:
    """Index just past the ``delim`` that closes the part starting at ``i``; -1 when it never closes."""
    while i < len(s):
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == delim:
            return i + 1
        if s[i] == "\n":
            return -1
        i += 1
    return -1


def _sed_address(s: str, i: int) -> int:
    """Index past one sed address at ``i`` (``i`` itself when there is none; -1 when it never closes)."""
    if i < len(s) and s[i] == "$":
        return i + 1
    if i < len(s) and s[i].isdigit():
        while i < len(s) and (s[i].isdigit() or s[i] == "~"):
            i += 1
        return i
    if i < len(s) and s[i] in "/\\":
        j = _sed_regex_end(s, i + 1, "/") if s[i] == "/" else (
            _sed_regex_end(s, i + 2, s[i + 1]) if i + 1 < len(s) else -1)
        while 0 <= j < len(s) and s[j] in "IM":
            j += 1
        return j
    return i


def sed_program_writes(prog: str) -> bool:
    """§17.2109 — True when a sed program can write or run anything: the ``e`` command, ``w``/``W`` to a file, an
    ``s///`` whose flags hold ``e`` or ``w``, or a command this reader does not know (fail closed)."""
    s, i, n = prog or "", 0, len(prog or "")
    while i < n:
        while i < n and s[i] in " \t\n;":
            i += 1
        if i >= n:
            break
        j = _sed_address(s, i)
        if j < 0:
            return True
        if j != i:
            i = j
            while i < n and s[i] in " \t":
                i += 1
            if i < n and s[i] == ",":
                i += 1
                while i < n and s[i] in " \t":
                    i += 1
                if i < n and s[i] in "+~":
                    i += 1
                    while i < n and s[i].isdigit():
                        i += 1
                else:
                    j = _sed_address(s, i)
                    if j <= i:
                        return True
                    i = j
        while i < n and s[i] in "! \t":
            i += 1
        if i >= n:
            return True
        c = s[i]
        i += 1
        if c in "{}":
            continue
        if c in "ewW":
            return True
        if c in "#aicrR":            # a comment, text, or a file to READ: runs to the end of the line
            while i < n and s[i] != "\n":
                i += 2 if s[i] == "\\" else 1
            continue
        if c in ":btTv":             # a label or a version
            while i < n and s[i] not in ";\n}":
                i += 1
            continue
        if c in "sy":
            if i >= n or s[i] in "\n\\":
                return True
            j = _sed_regex_end(s, i + 1, s[i])
            j = _sed_regex_end(s, j, s[i]) if j >= 0 else -1
            if j < 0:
                return True
            i = j
            while c == "s" and i < n and s[i].isalnum():
                if s[i] in "ew":
                    return True
                i += 1
            continue
        if c in _SED_SIMPLE:
            while i < n and s[i].isdigit():   # q5 / l 40
                i += 1
            continue
        return True
    return False


def _sed_writes(args: list) -> bool:
    """§17.2109 — `sed -ni`, `sed -Ei`, `--in-place=.bak` (an `i` anywhere in a short-flag group, before a value
    letter), a program from a file (unseen), or a program that writes."""
    scripts, operands = [], []
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            operands.extend(args[i:])
            break
        if a.startswith("--"):
            n, eq, v = a.partition("=")
            if len(n) > 2 and ("--in-place".startswith(n) or "--file".startswith(n) or n == "--in-place"):
                return True
            if len(n) > 2 and "--expression".startswith(n):
                if not eq and i < len(args):
                    v = args[i]
                    i += 1
                scripts.append(v)
        elif a.startswith("-") and len(a) > 1:
            for j, ch in enumerate(a[1:], 2):
                if ch in "ifI":           # in place (GNU -i, BSD -I) or a program from a file (unseen)
                    return True
                if ch in "el":
                    v = a[j:]
                    if not v and i < len(args):
                        v = args[i]
                        i += 1
                    if ch == "e":
                        scripts.append(v)
                    break
        else:
            operands.append(a)
    if not scripts:
        scripts = operands[:1]
    return any(sed_program_writes(p) for p in scripts)


def awk_program_writes(prog: str) -> bool:
    """§17.2109 — True when an awk program writes or runs anything: `system()`, a pipe (`print | "sh"`,
    `"cmd" | getline`), a print/printf redirect (`print > FILENAME`), `@load`. String and regex literals are blanked
    first, so `printf "%s|%s"` and `/a|b/` are data, and `$3 > 100` outside a print is a comparison."""
    s, out, i, prev = prog or "", [], 0, ""
    while i < len(s):
        c = s[i]
        if c == '"':
            j = i + 1
            while j < len(s) and s[j] != '"':
                j += 2 if s[j] == "\\" else 1
            out.append('""')
            i, prev = j + 1, '"'
            continue
        if c == "#":
            while i < len(s) and s[i] != "\n":
                i += 1
            continue
        if c == "/" and not (prev and (prev.isalnum() or prev in "_)]$\".")):
            j = i + 1
            while j < len(s) and s[j] != "/":
                if s[j] == "\\":
                    j += 2
                    continue
                if s[j] == "[":
                    j += 2 if s[j + 1:j + 2] in ("]", "^") else 1
                    while j < len(s) and s[j] != "]":
                        j += 1
                j += 1
            out.append("//")
            i, prev = j + 1, ")"
            continue
        out.append(c)
        if not c.isspace():
            prev = c
        i += 1
    text_ = "".join(out)
    return bool(_AWK_CALLS_RE.search(text_) or _AWK_PRINT_REDIRECT_RE.search(text_))


def _awk_writes(args: list) -> bool:
    progs, operands = [], []
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            operands.extend(args[i:])
            break
        if a.startswith("--"):
            n, eq, v = a.partition("=")
            if any(w.startswith(n) and len(n) > 2 or n.startswith(w) for w in _AWK_WRITE_LONG):   # §17.2321 `--e`
                return True
            if len(n) > 3 and "--source".startswith(n):
                if not eq and i < len(args):
                    v = args[i]
                    i += 1
                progs.append(v)
        elif a.startswith("-") and len(a) > 1:
            for j, ch in enumerate(a[1:], 2):
                if ch in _AWK_WRITE_OPTS:
                    return True
                if ch in "Fve":
                    v = a[j:]
                    if not v and i < len(args):
                        v = args[i]
                        i += 1
                    if ch == "e":
                        progs.append(v)
                    break
        else:
            operands.append(a)
    if not progs:
        progs = operands[:1]
    return any(awk_program_writes(p) for p in progs)


def _git_reads(sub: str, args: list) -> bool:
    """§17.2110 — `git config`, `git branch`, `git tag` and `git reflog` read only in their listing forms."""
    rest = args[args.index(sub) + 1:] if sub in args else []
    if sub == "reflog":
        words = [a for a in rest if not a.startswith("-")]
        return not (words and words[0] in ("expire", "delete", "drop"))
    if sub == "config":
        named, reading, skip = [], False, False
        for a in rest:
            if skip:
                skip = False
                continue
            if a.startswith("-") and len(a) > 1:
                n, eq, _v = a.partition("=")
                if n in _GIT_CONFIG["write"]:
                    return False
                reading = reading or n in _GIT_CONFIG["read"]
                skip = n in _GIT_CONFIG["values"] and not eq
                continue
            named.append(a)
        if named and named[0] in _GIT_CONFIG["write_verbs"]:
            return False
        return reading or (bool(named) and named[0] in _GIT_CONFIG["read_verbs"]) or len(named) <= 1
    rule = _GIT_LISTERS.get(sub)
    if rule is None:
        return True
    named, listing, skip = 0, False, False
    for a in rest:
        if skip:
            skip = False
            continue
        if a == "--":
            break
        if a.startswith("--"):
            n, eq, _v = a.partition("=")
            if n.startswith(rule["write_long"]):
                return False
            listing = listing or n in rule["list_long"]
            skip = n in rule["values"] and not eq
        elif a.startswith("-") and len(a) > 1:
            if any(ch in rule["write"] for ch in a[1:]):
                return False
            listing = listing or any(ch in rule["list"] for ch in a[1:])
        else:
            named += 1
    return named == 0 or listing


def _verbs_read(name: str, args: list) -> bool:
    """§17.2110 — the words after a read subcommand, judged against `_READ_VERBS` (and `_git_reads`)."""
    words = _options(name, args)[1] if name in _GETOPT else [a for a in args if not a.startswith("-")]
    if not words:
        return True
    if name == "git" and words[0] in ("config", "branch", "tag", "reflog"):
        return _git_reads(words[0], args)
    spec, rest = _READ_VERBS.get(name, {}).get(words[0]), words[1:]
    while True:
        if spec is None:
            return True
        if isinstance(spec, int):
            return len(rest) <= spec
        if isinstance(spec, tuple):
            spec, rest = spec[1], rest[1:]
            continue
        if not rest:
            return True
        if isinstance(spec, frozenset):
            return rest[0] in spec
        if rest[0] not in spec:
            return False
        spec, rest = spec[rest[0]], rest[1:]


def head_reads(argv: list) -> bool:
    """True when this command's HEAD is a program that can only read.

    The complement of `_READ_FORMS` (which admits read SHAPES of write-headed
    tools): this admits read HEADS, and refuses everything it does not know.
    §17.2109–2111 — and judges what the head is TOLD to do: the sed/awk program, the words after a read
    subcommand, deny flags getopt-style, operands that write, curl's options.
    """
    if not argv:
        return False
    name = argv[0].rsplit("/", 1)[-1]
    args = _without_redirects(argv[1:])
    if any(secret_path(a) for a in args):      # §17.2319 — the runner's token, credentials, a process environment
        return False
    if name == "command":
        return any(a in ("-v", "-V") for a in args)   # a lookup, not an invocation
    if name in _SHELL_HEADERS or name in _SHELL_CLOSERS:
        return True                   # shell syntax, not a command: nothing runs
    if name in _SHELL_PREFIXES:
        return head_reads(args)       # judge the command the keyword introduces
    if _flag_denied(name, args):      # §17.2111
        return False
    if name == "find":
        return not any(a.startswith(_FIND_WRITE_PREFIXES) for a in args)
    if name in ("awk", "gawk", "mawk", "nawk"):
        return not _awk_writes(args)
    if name == "sed":
        return not _sed_writes(args)
    if name == "curl":
        return _curl_reads(args)
    if name in ("nc", "ncat", "netcat") and not any(o == "-z" for o, _v in _options(name, args)[0]):
        return False                  # §17.2317 — a port PROBE; without -z nc sends its stdin to the service
    if name in _READ_ONLY_HEADS:
        return _operands_read(name, args) and _flags_allowed(name, args)
    subs = _READ_SUBCOMMANDS.get(name)
    if subs is None:
        return False
    if not subs:                      # flag-only tool; its options are judged above and here
        return _flags_allowed(name, args)
    operands = _options(name, args)[1] if name in _GETOPT else [a for a in args if not a.startswith("-")]
    sub = operands[0] if operands else ""
    if name == "git" and not _git_opts_read(args):     # §17.2316
        return False
    return sub in subs and _verbs_read(name, args) and _flags_allowed(name, args)


# §17.2316 — git's options, ALLOW-listed. `--output=F` (log/diff/show truncate F), `--upload-pack CMD` (ls-remote runs
# CMD through the shell for a local path), `--ext-diff`/`--textconv` (run configured programs), `-c key=cmd` and
# `--config-env`/`--exec-path` (run anything) all passed both gates because only the SUBCOMMAND was judged. A long
# option a read subcommand may carry is named here; anything else is refused, abbreviations included.
_GIT_GLOBAL_OPTS = frozenset({"-P", "--no-pager", "--no-optional-locks", "--bare", "--literal-pathspecs",
                              "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs", "--no-replace-objects",
                              "--git-dir", "--work-tree", "--version", "--help"})
_GIT_READ_LONG = frozenset({
    "--oneline", "--pretty", "--format", "--abbrev", "--abbrev-commit", "--no-abbrev-commit", "--no-abbrev", "--stat",
    "--shortstat", "--numstat", "--dirstat", "--compact-summary", "--summary", "--name-only", "--name-status",
    "--patch", "--no-patch", "--raw", "--patch-with-stat", "--graph", "--decorate", "--no-decorate", "--all",
    "--branches", "--tags", "--remotes", "--since", "--until", "--after", "--before", "--author", "--committer",
    "--grep", "--invert-grep", "--all-match", "--regexp-ignore-case", "--max-count", "--skip", "--reverse",
    "--first-parent", "--merges", "--no-merges", "--date", "--relative-date", "--follow", "--porcelain", "--short",
    "--long", "--branch", "--show-stash", "--untracked-files", "--ignored", "--ignore-submodules", "--cached",
    "--staged", "--color", "--no-color", "--word-diff", "--unified", "--ignore-space-change", "--ignore-all-space",
    "--ignore-blank-lines", "--ignore-cr-at-eol", "--ignore-space-at-eol", "--quiet", "--exit-code", "--check",
    "--show-toplevel", "--show-prefix", "--show-cdup", "--abbrev-ref", "--symbolic", "--symbolic-full-name",
    "--verify", "--git-dir", "--git-common-dir", "--absolute-git-dir", "--is-inside-work-tree", "--is-inside-git-dir",
    "--is-bare-repository", "--show-superproject-working-tree", "--verbose", "--heads", "--refs", "--get-url",
    "--global", "--system", "--local", "--worktree", "--show-origin", "--show-scope", "--null", "--others",
    "--modified", "--deleted", "--exclude-standard", "--exclude", "--error-unmatch", "--full-name", "--always",
    "--dirty", "--match", "--candidates", "--exact-match", "--line-porcelain", "--incremental", "--show-email",
    "--show-name", "--show-number", "--root", "--batch", "--batch-check", "--numbered", "--email", "--diff-filter",
    "--find-renames", "--find-copies", "--relative", "--minimal", "--histogram", "--patience", "--text",
    "--full-index", "--no-prefix", "--src-prefix", "--dst-prefix", "--no-renames", "--renames", "--name",
    "--stage", "--eol", "--expand-tabs", "--simplify-by-decoration", "--left-right", "--cherry-pick", "--cherry-mark",
    "--boundary", "--count", "--walk-reflogs", "--mailmap", "--use-mailmap", "--parents", "--children",
    "--topo-order", "--date-order", "--author-date-order", "--no-walk", "--source", "--ahead-behind",
    "--no-ahead-behind", "--full-history", "--ancestry-path", "--no-ext-diff", "--no-textconv", "--submodule",
    "--stat-width", "--stat-name-width", "--stat-count", "--function-context", "--diff-algorithm", "--color-moved",
    "--color-words", "--word-diff-regex", "--cc", "--killed", "--unmerged", "--directory", "--no-empty-directory",
    "--recurse-submodules", "--symref", "--show-current", "--version", "--help",
    # the listing/reading forms of git config / branch / tag (their WRITE forms are refused by _git_reads)
    "--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color", "--get-colorbool", "--list", "--file",
    "--blob", "--type", "--default", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at",
    "--sort", "--column", "--no-column",
})
#: short letters a read subcommand must not carry (`git ls-remote -u CMD` is --upload-pack)
_GIT_SHORT_DENY = {"ls-remote": "u"}


def _git_opts_read(args: list) -> bool:
    """§17.2316 — every option on a git read: before the subcommand only `_GIT_GLOBAL_OPTS`; after it a long option
    from `_GIT_READ_LONG` and any short letter but the subcommand's `_GIT_SHORT_DENY`."""
    sub = None
    for a in args:
        if a == "--":
            break
        if not a.startswith("-") or len(a) < 2:
            if sub is None:
                sub = a
            continue
        n = a.split("=", 1)[0]
        if sub is None:
            if n not in _GIT_GLOBAL_OPTS:
                return False
        elif a.startswith("--"):
            if n not in _GIT_READ_LONG:
                return False
        elif any(ch in _GIT_SHORT_DENY.get(sub, "") for ch in a[1:]):
            return False
    return True


#: §17.2317 — curl may only speak HTTP(S) on a read. `gopher://…/_FLUSHALL`, `dict://`, `telnet://` (stdin is the
#: payload) and FTP with `-Q 'DELE x'` were all reads to both gates. A URL with no scheme is HTTP unless curl's own
#: guess makes it another protocol (a host starting `ftp.` `dict.` `ldap.` `imap.` `smtp.` `pop3.`).
_CURL_URL_RE = re.compile(r"(?i)^(?:https?://|(?![a-z][a-z0-9+.-]*://)(?!(?:ftp|dict|ldap|imap|smtp|pop3)\.))")
_CURL_REFUSED = ("-Q", "--quote", "--prequote", "--postquote", "--mail-from", "--mail-rcpt", "--mail-auth",
                 "--mail-rcpt-allowfails", "--ssl-sessions", "--proto-default", "--proto-redir")


# §17.2318 — environment assignments. `GIT_EXTERNAL_DIFF='touch x' git diff`, `BASH_ENV=/tmp/x bash -c …` and
# `LD_PRELOAD=/tmp/x.so cat …` make a reader run something else; the engine's AST gate dropped the assignment and
# judged the bare reader. Only locale/terminal shaping is a read's business.
_ENV_ASSIGN_ALLOW_RE = re.compile(r"^(?:LC_[A-Z]+|LANG|LANGUAGE|TZ|COLUMNS|LINES|TERM|NO_COLOR|SYSTEMD_COLORS)$")


def env_assignment_allowed(name: str, prefix: bool = True) -> bool:
    """A command's PREFIX assignment (it lands in that program's environment): the allow-list only. A bare
    `name=value` statement (the engine's own probes: `port=$(ss -ltnpH …)`) changes a child's environment only for a
    name already exported, so a lower-case shell variable passes too; an upper-case one (`PATH=/tmp/evil`) does not."""
    return bool(_ENV_ASSIGN_ALLOW_RE.match(name or "")) or (
        not prefix and bool(re.match(r"^[a-z_][a-z0-9_]*$", name or "")))


# §17.2319 — the runner's own secrets are not readable through a read: its token file, systemd credentials, any
# process's environment (the runner's own process carries what systemd handed it), and a glob that could reach them.
_SECRET_PATH_RE = re.compile(r"/proc/[^/\s]+/(?:task/[^/\s]+/)?environ|/etc/scaffold-runner|/run/credentials|"
                             r"CREDENTIALS_DIRECTORY|scaffold-runner\.env|^/(?:proc|run)/.*[*?\[]")


def secret_path(word: str) -> bool:
    return bool(_SECRET_PATH_RE.search(word or ""))


def _requote(parts: list) -> str:
    """§17.1173 — rebuild a command STRING from an already-split argv without
    losing what the quotes were doing.

    `" ".join(argv)` was the old reconstruction and it re-parses differently:
    `pct exec 111 -- sh -c 'command -v curl; command -v gpg'` arrives as
    `[..., 'sh', '-c', 'command -v curl; command -v gpg']`, re-joins to
    `sh -c command -v curl; command -v gpg`, and re-splits as `sh -c command`
    + `-v curl` + `command -v gpg` — so the gate judged the bare word
    `command`. Measured on 318 real probes: 11 were refused for exactly that,
    and the §17.1173 allowlist turned the rest into hard refusals because the
    mangling invents heads like `-lc`. shlex.quote puts the quoting back.
    """
    return " ".join(shlex.quote(p) for p in parts).strip()


# §17.1166 — privilege/environment WRAPPERS are judged on what they RUN. Fail closed — a wrapper with nothing after it
# (`sudo -i`, a bare `time`) is an interactive shell, not a look-up.
# §17.2320 — and on their OWN options, by allow-list: `time -o FILE` / `--output=FILE` truncated any file (live
# measure: `/usr/bin/time -o /bin/ls true` passed both gates, the remainder `true` being the only thing judged).
# Each wrapper lists (options without a value, options that take one); an option it does not list refuses the line.
_PRIV_WRAPPERS = ("sudo", "doas", "env", "nohup", "nice", "ionice", "stdbuf",
                  "command", "time", "timeout", "setsid")
_WRAPPER_OPTS = {
    "sudo": (frozenset({"-n", "--non-interactive", "-H", "--set-home", "-E", "--preserve-env", "-k",
                        "--reset-timestamp", "-P", "--preserve-groups"}),
             frozenset({"-u", "--user", "-g", "--group"})),
    "doas": (frozenset({"-n"}), frozenset({"-u"})),
    "env": (frozenset({"-i", "--ignore-environment", "-0", "--null"}), frozenset({"-u", "--unset", "-C", "--chdir"})),
    "nohup": (frozenset(), frozenset()),
    "nice": (frozenset(), frozenset({"-n", "--adjustment"})),
    "ionice": (frozenset({"-t", "--ignore"}), frozenset({"-c", "--class", "-n", "--classdata"})),
    "stdbuf": (frozenset(), frozenset({"-i", "--input", "-o", "--output", "-e", "--error"})),
    "command": (frozenset(), frozenset()),
    "time": (frozenset({"-p", "--portability", "-v", "--verbose", "-q", "--quiet"}), frozenset({"-f", "--format"})),
    "timeout": (frozenset({"--preserve-status", "--foreground", "-v", "--verbose"}),
                frozenset({"-s", "--signal", "-k", "--kill-after"})),
    "setsid": (frozenset({"-w", "--wait", "-f", "--fork"}), frozenset()),
}


def privilege_wrapper_remainder(argv: list) -> str | None:
    """``sudo`` / ``doas`` / ``env VAR=v`` / ``nohup`` / ``timeout 5s`` …: the
    command the wrapper actually runs. ``None`` when argv is not a wrapper;
    ``""`` when the wrapper carries no command or an option its table does not list (refuse)."""
    head = argv[0].rsplit("/", 1)[-1] if argv else ""
    if head not in _PRIV_WRAPPERS:
        return None
    # §17.1173 — `command -v X` / `-V X` ASKS whether X exists; it does not run it.
    if head == "command" and any(a in ("-v", "-V") for a in argv[1:]):
        return None
    flags, valued = _WRAPPER_OPTS[head]
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            break
        if a.startswith("-") and len(a) > 1:
            n, eq, _v = a.partition("=")
            if n in valued:
                i += 1 if eq else 2
                continue
            if n in flags or (head == "nice" and re.fullmatch(r"-\d+", a)):
                i += 1
                continue
            if a.startswith("--"):
                return ""
            step = 1
            for k, ch in enumerate(a[1:]):            # a short bundle: `-nE`, `-nu root`
                if "-" + ch in valued:
                    step = 1 if a[k + 2:] else 2
                    break
                if "-" + ch not in flags:
                    return ""
            i += step
            continue
        if head == "env" and "=" in a[1:]:           # env NAME=VALUE … cmd
            if not env_assignment_allowed(a.split("=", 1)[0]):
                return ""
            i += 1
            continue
        break
    if head == "timeout" and i < len(argv):
        i += 1                                       # the DURATION, not the command
    return _requote(argv[i:])


# §17.2315 — ssh's own options, by allow-list. `-o ProxyCommand=…`, `-o LocalCommand=… -o PermitLocalCommand=yes`,
# `-o KnownHostsCommand=…`, `-F cfg` (a config can carry all of those) run a LOCAL command through the shell; the old
# loop skipped every option without reading its value and judged only the remote command. OpenSSH also keeps parsing
# options AFTER the host (`ssh host -o ProxyCommand=x uptime`), so they are read until the remote command starts.
_SSH_FLAGS = frozenset("46qTnxCtv")
_SSH_VALUE_FLAGS = frozenset("pliJo")
#: `-o Key=value` keys a read may set (lower-case); a value pinned here must match exactly. A known-hosts file other
#: than /dev/null is a file ssh WRITES (`-o UserKnownHostsFile=/etc/passwd -o StrictHostKeyChecking=no`).
_SSH_OPTIONS = {"connecttimeout": None, "batchmode": None, "stricthostkeychecking": None,
                "userknownhostsfile": "/dev/null", "loglevel": None, "port": None, "user": None,
                "serveraliveinterval": None, "serveralivecountmax": None, "connectionattempts": None,
                "identitiesonly": None, "passwordauthentication": None, "addressfamily": None, "checkhostip": None}
_SSH_JUMP_RE = re.compile(r"^[A-Za-z0-9_.@:\[\]-]+(?:,[A-Za-z0-9_.@:\[\]-]+)*$")


def _ssh_option_ok(text_value: str) -> bool:
    k, sep, v = text_value.partition("=")
    if not sep:
        k, _s, v = text_value.strip().partition(" ")      # `-o 'Key value'`
    want = _SSH_OPTIONS.get(k.strip().lower(), "")
    return want is None or (bool(want) and v.strip() == want)


def ssh_remote_read_only(argv: list, judge) -> tuple[bool, str]:
    """``ssh [opts] [user@]host [opts] <remote command>``: every option on the allow-list, the remote command
    through the same gate; no remote command (an interactive login) is refused."""
    i, host = 1, None
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            if host is None and i < len(argv):
                host = argv[i]
                i += 1
            break
        if a.startswith("-") and len(a) > 1:
            for k, ch in enumerate(a[1:]):
                if ch in _SSH_VALUE_FLAGS:
                    v = a[k + 2:]
                    if not v:
                        i += 1
                        if i >= len(argv):
                            return False, f"ssh -{ch} without a value"
                        v = argv[i]
                    if ch == "o" and not _ssh_option_ok(v):
                        return False, f"ssh option {v.split('=', 1)[0].split(' ', 1)[0]!r} is not allowed on a read"
                    if ch == "J" and not _SSH_JUMP_RE.match(v):
                        return False, "ssh -J takes hosts only"
                    break
                if ch not in _SSH_FLAGS:
                    return False, f"ssh -{ch} is not allowed on a read"
            i += 1
            continue
        if host is None:
            host = a
            i += 1
            continue
        break
    if host is None:
        return False, "ssh without a host"
    # NOT _requote: ssh JOINS its remaining arguments into one command line and
    # hands that to the remote shell, so a plain join is what actually runs.
    remote = " ".join(argv[i:]).strip()
    if not remote:
        return False, "interactive ssh"
    res = judge(remote)
    ok = res[0] if isinstance(res, tuple) else bool(res)
    return (True, "") if ok else (False, "ssh remote command writes")
# ── end shared read judge ──


def mask_quoted(cmd: str) -> str:
    """The command with the INSIDE of quoted strings blanked — so a `>` in a
    quoted regex (`grep -o "<Name>[^<]*</Name>"`, live: refused as 'redirect')
    or a `|` in a quoted pattern is not read as shell syntax."""
    out: list[str] = []
    q: str | None = None
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if q:
            if ch == "\\" and q == '"' and i + 1 < len(cmd):
                out.append("  "); i += 2; continue
            if ch == q:
                q = None; out.append(ch)
            else:
                out.append(" ")
        elif ch in ("'", '"'):
            q = ch; out.append(ch)
        elif ch == "\\" and i + 1 < len(cmd):
            out.append("  "); i += 2; continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


_CONTAINER_EXEC = {"pct": ("exec",), "lxc-attach": (), "qm": ("guest", "exec")}


def container_exec_remainder(argv: list) -> str | None:
    """``pct exec <ct> [--] <cmd…>`` / ``qm guest exec <vm> [--] <cmd…>`` /
    ``lxc-attach -n <ct> -- <cmd…>``: the command that runs INSIDE the guest,
    or None when argv is not such a shape. §17.1152 — the wrapper is a read
    on the host; what matters is what runs inside."""
    head = argv[0].rsplit("/", 1)[-1] if argv else ""
    if head == "ip" and argv[1:3] == ["netns", "exec"]:
        # §17.2110 — `ip netns exec <ns> <cmd…>` runs <cmd…>: judged on that, like `pct exec`
        return _requote(argv[4:]) or None
    if head not in _CONTAINER_EXEC:
        return None
    subs = _CONTAINER_EXEC[head]
    if tuple(argv[1:1 + len(subs)]) != subs:
        return None
    rest = argv[1 + len(subs):]
    if "--" in rest:
        return _requote(rest[rest.index("--") + 1:]) or None
    # no `--`: skip the id / -n <name> and any flags, the rest is the command
    i = 0
    while i < len(rest) and (rest[i].startswith("-") or rest[i].isdigit()):
        i += 2 if rest[i] in ("-n", "--timeout") else 1
    return _requote(rest[i:]) or None


def extract_substitutions(cmd: str) -> tuple[str, list[str]]:
    """§17.1155 — ``$(…)`` and backtick substitutions, pulled out: returns the
    outer command with each replaced by ``__SUBn__`` and the inner commands.
    Nested ``$(…)`` is balanced; an unbalanced one leaves the text as is (the
    caller then refuses it as unparsable)."""
    inners: list[str] = []
    out: list[str] = []
    i, n = 0, len(cmd)
    while i < n:
        if cmd.startswith("$(", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if cmd.startswith("$(", j):
                    depth += 1; j += 2; continue
                if cmd[j] == "(":
                    depth += 1
                elif cmd[j] == ")":
                    depth -= 1
                j += 1
            if depth:
                out.append(cmd[i:]); break
            inners.append(cmd[i + 2:j - 1])
            out.append(f"__SUB{len(inners) - 1}__"); i = j; continue
        if cmd[i] == "`":
            j = cmd.find("`", i + 1)
            if j < 0:
                out.append(cmd[i:]); break
            inners.append(cmd[i + 1:j])
            out.append(f"__SUB{len(inners) - 1}__"); i = j + 1; continue
        out.append(cmd[i]); i += 1
    return "".join(out), inners


def read_only(cmd: str, _depth: int = 0) -> tuple[bool, str]:
    if not cmd.strip() or "<<" in cmd:
        return False, "substitution/heredoc" if "<<" in cmd else "empty"
    if _depth > 3:
        return False, "substitution too deep"
    # §17.1155 — a substitution is judged by what it RUNS, like the engine's
    # AST gate: `pvesh get /nodes/$(hostname)/…` reads; `echo $(rm -rf /x)` does not.
    cmd, inners = extract_substitutions(cmd)
    if "$(" in cmd or "`" in cmd:
        return False, "unparsable"
    for inner in inners:
        ok, why = read_only(inner, _depth + 1)
        if not ok:
            return False, f"in $(…): {why}"
    masked = mask_quoted(cmd)
    if re.search(r"(?<![<>])>(?!\s*/dev/null|&\d)", masked) or re.search(r">>", masked):
        return False, "redirect"
    for segment in split_segments(cmd):
        try:
            argv = shlex.split(segment.strip())
        except ValueError:
            return False, "unparsable"
        # §17.2318 — `NAME=value cmd` / a bare `NAME=value`: only locale/terminal names (env_assignment_allowed)
        bare = all(re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", a) for a in argv)
        while argv and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", argv[0]):
            name = argv[0].split("=", 1)[0]
            if not env_assignment_allowed(name, prefix=not bare):
                return False, f"environment assignment {name}"
            argv = argv[1:]
        if not argv:
            continue
        head = argv[0].rsplit("/", 1)[-1]
        wrapped = privilege_wrapper_remainder(argv)   # §17.1166
        if wrapped is not None:
            if not wrapped:
                return False, f"{head} without a command"
            ok, why = read_only(wrapped, _depth + 1)
            if not ok:
                return False, why
            continue
        if head == "ssh":         # §17.1151 — a remote command is judged like a local one; interactive ssh is refused
            ok, why = ssh_remote_read_only(argv, read_only)
            if not ok:
                return False, why
            continue
        inner = container_exec_remainder(argv)      # §17.1152 — pct exec / qm guest exec / lxc-attach
        if inner is not None:
            ok, why = read_only(inner)
            if not ok:
                return False, f"inside the guest: {why}"
            continue
        script = interpreter_script(argv)   # §17.1171 — an interpreter is judged on what it RUNS
        if script is not None:
            if not script:
                return False, f"{head} without an inline script the gate can read"
            ok, why = read_only(script, _depth + 1)
            if not ok:
                return False, f"in the {head} script: {why}"
            continue
        if read_form(argv):       # §17.1150 — the same READ shapes the engine allows
            continue
        if _MUTATION.match(head):
            return False, f"mutation verb {head}"
        rule = _SUB_MUT.get(head)
        if rule is None and head in _SUB_MUT:
            return False, f"{head} is not read-only here"
        if head in ("curl", "wget"):
            # a download to DISK, a body or a method override writes; `-o /dev/null` is the read-only shape.
            # §17.2111 — judged by the shared `head_reads` (getopt-style), so `-sXPOST`, `-o/tmp/x`, `--json` are seen
            if not head_reads(argv):
                return False, f"{head} writes"
            continue
        if rule and any(a in rule for a in argv[1:4]):
            return False, f"{head} subcommand/flag"
        if not head_reads(argv):   # §17.1173 — and the head must be a KNOWN reader
            return False, f"{head} is not a known read-only command"
    return True, ""


_SUDO_RE = re.compile(r"^\s*sudo\s+(?:-[A-Za-z]+\s+)*")


def has_shell_operator(command: str) -> bool:
    """`|`, `||`, `&&` or `;` outside quotes — a line the shell splits."""
    q = None
    for ch in command or "":
        if q:
            if ch == q:
                q = None
        elif ch in "'\"":
            q = ch
        elif ch in "|&;":
            return True
    return False


def elevate(command: str, secrets: tuple[str, ...] | list[str] = ()) -> str:
    """§17.1283 (helper 19) — the elevated form of an approved command.

    `sudo -n` prefixed to a compound line elevates ONLY its first simple
    command: live, `qm status 110 | grep -q running || qm start 110` -- the
    idempotent guard the engine itself recommends -- ran its check as root and
    its `qm start` unprivileged, and died on pmxcfs. A line the shell would
    split is handed to one root shell whole.

    §17.1720 (helper 24) — a line that needs `secrets` (their NAMES) reads their values from its stdin, before
    anything else, NUL-terminated and in this order (`stdin_for`), and exports them. `--preserve-env=NAME` was not
    enough: sudo LOGS every variable it preserves -- live, 2026-10-21, the host's journal held
    `ENV=MASS_PASSWORD=<the value>` on every engine qBittorrent block. sudo never logs stdin.
    """
    body = _SUDO_RE.sub("", command or "", count=1).strip()
    # §17.1429 — `NAME="$NAME" cmd`: sudo would LOG `NAME=<value>` (live: the host's journal held a panel
    # password). The value reaches the root shell on stdin (§17.1720), so the prefix is dropped here.
    while True:
        m = re.match(r"""([A-Z][A-Z0-9_]{0,63})=(["']?)\$\{?\1\}?\2\s+""", body)
        if not m:
            break
        body = body[m.end():]
    names = [n for n in secrets if re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", n or "")]
    if names:
        # §17.1430 — `$NAME` is expanded by the root shell, after sudo has logged the command
        prelude = "".join(f"IFS= read -r -d '' {n}; " for n in names) + "export " + " ".join(names) + "; "
        return f"sudo -n bash -c {shlex.quote(prelude + body)}"
    if has_shell_operator(body):
        return f"sudo -n bash -c {shlex.quote(body)}"
    return f"sudo -n {body}"


def stdin_for(secrets: tuple[str, ...] | list[str], values: dict) -> bytes:
    """§17.1720 — what an `elevate(…, secrets)` line reads first: each value NUL-terminated, in `secrets` order."""
    return b"".join(str(values.get(n) or "").encode() + b"\0" for n in secrets)

# ---------------------------------------------------------------------------
# §17.1185 — supervised writes. THE SAME helpers live in
# app/modules/assist_supervised.py (the engine gates before it asks for an
# approval and signs with the same derivation); tests/test_local_runner.py
# pins them byte-equal.
# ---------------------------------------------------------------------------

# Refused even with an approval and an allow-list match. Not the security
# boundary (the allow-list is); the floor under a typo or a bad plan.
_CATASTROPHIC = (
    (re.compile(r"(?:^|\s)rm\s+(?:-[a-qs-zA-QS-Z]*[rR][a-zA-Z]*\s+)+(?:--no-preserve-root\s+)?(?:/|/\*|/(?:etc|boot|usr|bin|sbin|lib|lib64|var|home|root|dev|proc|sys|opt|srv)(?:/\*)?)(?:\s|$)"), "recursive delete of a system directory"),
    (re.compile(r"(?:^|\s)(?:mkfs(?:\.\w+)?|wipefs|blkdiscard|sgdisk|sfdisk|parted|fdisk)\s"), "disk or filesystem destroyer"),
    (re.compile(r"(?:^|\s)dd\s.*\bof=/dev/(?!null|zero)"), "dd onto a device"),
    (re.compile(r">\s*/dev/(?:sd|nvme|vd|hd|mapper|md)"), "redirect onto a device"),
    (re.compile(r":\(\)\s*\{"), "fork bomb"),
    # §17.1189 — "host power" must not swallow GUEST power. `pct reboot 111` /
    # `qm reboot 106` cycle one container or VM and are ordinary build steps,
    # while `qm start`/`pct start`/`qm stop` were never on this list at all —
    # so the denylist refused the middle of a lifecycle it otherwise allows.
    # Measured on the real plan: 1 of 21 pending hands-on steps lost this way.
    # The power words still bite as a command HEAD (bare, or through sudo).
    (re.compile(r"(?:^|[;&|]\s*)(?:sudo\s+(?:-[A-Za-z]+\s+)*)?(?:shutdown|poweroff|halt|reboot|init\s+[06]|systemctl\s+(?:poweroff|halt|reboot|kexec))(?:\s|$)"), "host power — do that by hand"),
    (re.compile(r"(?:^|\s)(?:iptables|ip6tables|nft)\s+(?:-F|--flush|flush\s+ruleset)"), "firewall flush"),
    (re.compile(r"(?:^|\s)(?:systemctl\s+(?:stop|disable|mask)\s+local-runner-mcp|userdel\s+(?:-r\s+)?scaffold-runner|rm\s.*scaffold-runner)"), "the runner's own service"),
    (re.compile(r"(?:^|\s)(?:chmod|chown)\s+-[a-zA-Z]*R[a-zA-Z]*\s+\S+\s+/(?:\s|$)"), "recursive mode/owner change of /"),
)


#: §17.2330 — the same floor judged per command on its argv: `rm -rf /;`, `bash -c 'rm -rf /'`, `rm -rf /etc/`,
#: `sudo rm -r -f /var/*`, `rm -rf "/"` and `echo y|mkfs.ext4 /dev/sdb` all slipped the flat-line regexes above.
_CATASTROPHIC_DIRS = frozenset({"/", "/etc", "/boot", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/var", "/home",
                                "/root", "/dev", "/proc", "/sys", "/opt", "/srv"})
_DISK_DESTROYERS = frozenset({"wipefs", "blkdiscard", "sgdisk", "sfdisk", "parted", "fdisk"})
_CATASTROPHIC_PEEL = {"sudo": "ugpCDhRTU", "doas": "uC", "env": "uCS", "nohup": "", "nice": "n", "ionice": "cnp",
                      "stdbuf": "ioe", "timeout": "sk", "setsid": "", "command": "", "exec": "a", "time": "fo",
                      "xargs": "ILndaEsP"}


def _catastrophic_argv(argv: list, depth: int = 0) -> str:
    """The floor's reason for ONE simple command (wrappers peeled, `sh -c` scripts recursed), or ''."""
    import posixpath
    while argv:
        head = argv[0].rsplit("/", 1)[-1]
        if head not in _CATASTROPHIC_PEEL:
            break
        valued, i = _CATASTROPHIC_PEEL[head], 1
        while i < len(argv) and (argv[i].startswith("-") or (head == "env" and "=" in argv[i])):
            i += 2 if (argv[i].startswith("-") and len(argv[i]) == 2 and argv[i][1] in valued) else 1
        if head == "timeout" and i < len(argv):
            i += 1
        argv = argv[i:]
    if not argv:
        return ""
    head = argv[0].rsplit("/", 1)[-1]
    args = argv[1:]
    if head in ("sh", "bash", "dash", "zsh", "ksh", "ash") and depth < 3:
        for k, a in enumerate(args):
            if re.match(r"^-[A-Za-z]*c$", a) and k + 1 < len(args):
                return catastrophic(args[k + 1], _depth=depth + 1)
        return ""
    flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
    longs = [a for a in args if a.startswith("--")]
    operands = [a for a in args if not a.startswith("-")]

    def system_dir(p: str) -> bool:
        if not p.startswith("/"):
            return False
        while p.endswith(("/*", "/.")):
            p = p[:-2]
        return posixpath.normpath(p or "/") in _CATASTROPHIC_DIRS

    if head == "rm" and ("r" in flags.lower() or "--recursive" in longs) and any(system_dir(o) for o in operands):
        return "recursive delete of a system directory"
    if head.startswith("mkfs") or head in _DISK_DESTROYERS:
        return "disk or filesystem destroyer"
    if head == "dd" and any(re.match(r"^of=/dev/(?!null$|zero$)", a) for a in args):
        return "dd onto a device"
    if head in ("shutdown", "poweroff", "halt", "reboot") or (head == "init" and operands[:1] in (["0"], ["6"])) or (
            head == "systemctl" and operands[:1] and operands[0] in ("poweroff", "halt", "reboot", "kexec")):
        return "host power — do that by hand"
    if head in ("iptables", "ip6tables") and ("F" in flags or "--flush" in longs):
        return "firewall flush"
    if head == "nft" and operands[:2] == ["flush", "ruleset"]:
        return "firewall flush"
    if (head == "systemctl" and operands[:1] and operands[0] in ("stop", "disable", "mask")
            and any(o.startswith("local-runner-mcp") for o in operands[1:])) or (
            head == "userdel" and "scaffold-runner" in operands) or (
            head == "rm" and any("scaffold-runner" in o for o in operands)):
        return "the runner's own service"
    if head in ("chmod", "chown") and ("R" in flags or "--recursive" in longs) and any(
            posixpath.normpath(o) == "/" for o in operands if o.startswith("/")):
        return "recursive mode/owner change of /"
    return ""


def catastrophic(cmd: str, _depth: int = 0) -> str:
    """The reason this command is refused even with an approval, or ''.

    §17.2330 — the flat-line patterns run first (fork bomb, a redirect onto a device), then every command of the
    line is judged on its own argv (`_catastrophic_argv`). A segment that cannot be split is judged flat only."""
    flat = " ".join((cmd or "").split())
    for rx, why in _CATASTROPHIC:
        if rx.search(flat):
            return why
    for seg in split_segments(cmd or ""):
        try:
            argv = shlex.split(seg)
        except ValueError:
            continue
        why = _catastrophic_argv(argv, _depth)
        if why:
            return why
    return ""


#: §17.1199 — the operator's alternative to enumerating commands. With this on
#: the list, any command that is not on the catastrophic denylist may run —
#: still only inside a block the operator approved, still signed per command,
#: still single-use. The trust boundary becomes the MACHINE and the APPROVAL,
#: which is how Ansible (`become`), Jenkins agents and self-hosted runners all
#: work, instead of a whitelist that can only be discovered by failing.
ANY = "ANY"


def write_allowed(cmd: str, allow: list[str], judge_read=None) -> tuple[bool, str]:
    """``(ok, why)`` for the supervised channel. Every segment is either
    read-only (per the read gate) or, once a leading ``sudo`` is stripped,
    a whole-token prefix match of one ``--write-allow`` entry (an entry ending
    in ``/`` matches any path under it). Redirects and substitutions are
    refused here (write files with ``tee``); an empty allow-list refuses
    everything.

    §17.1199 — the single entry ``ANY`` means the operator has said this
    machine trusts what they approve: everything but the catastrophic denylist
    passes, shape rules included. The shape rules exist to make PREFIX MATCHING
    sound — a `$(…)` can hide a command from a prefix — and there is no prefix
    to match here; the operator reads the literal text and presses the button,
    which is the same thing they were doing by hand.
    """
    judge_read = judge_read or read_only
    prefixes = [p.strip() for p in (allow or []) if p and p.strip()]
    if not prefixes:
        return False, "no --write-allow list on this runner"
    if not (cmd or "").strip():
        return False, "empty"
    if ANY in prefixes:
        return True, ""
    if "<<" in cmd or "$(" in cmd or "`" in cmd:
        return False, "substitution/heredoc"
    masked = mask_quoted(cmd)
    if re.search(r"(?<![<>])>(?!\s*/dev/null|&\d)", masked) or ">>" in masked:
        return False, "redirect — write the file with tee"
    for segment in split_segments(cmd):
        seg = segment.strip()
        if not seg:
            continue
        if judge_read(seg)[0]:
            continue
        bare = _SUDO_RE.sub("", seg, count=1).strip()
        if not any(bare == p or bare.startswith(p + " ") or (p.endswith("/") and bare.startswith(p)) for p in prefixes):
            return False, f"not on the write-allow list: {bare[:60]}"
    return True, ""


def approval_key(token: str) -> bytes:
    """The signing key for approvals: derived from the shared token, so the
    channel needs no second secret. Same derivation in the engine."""
    import hashlib
    return hmac.new((token or "").encode(), b"scaffold-runner supervised writes v1", hashlib.sha256).digest()


def approval_message(approval_id: str, nonce: str, exp: int, command: str) -> bytes:
    return f"{approval_id}\n{nonce}\n{exp}\n{command}".encode()


#: §17.1271 — the bytes an approval covers for a FILE write. The signing
#: primitive takes one string, so a write is canonicalised into one: the path
#: and a digest of the content. The engine derives the same string from the same
#: two values, which is what makes `verify_approval` work unchanged -- no second
#: secret, the same key derivation, the same nonce replay protection.
#:
#: The digest and not the content: a 40 KB script does not belong in a log line
#: or in an approval record, and a digest pins it exactly as well.
WRITE_FILE_VERB = "write_file"
#: Files may only be written under these, unless the operator widens it. /tmp is
#: where a step's scratch script belongs and nothing there is part of the system.
DEFAULT_WRITE_FILE_DIRS = ("/tmp",)  # noqa: S108 — an allow-list root for scratch scripts, not a file path
#: A script, not a disk image. Past this, something has gone wrong.
WRITE_FILE_MAX_BYTES = 256 * 1024


def write_file_message(path: str, content: str) -> str:
    """The one-line canonical form of "write exactly these bytes to this path"."""
    import hashlib
    digest = hashlib.sha256((content or "").encode()).hexdigest()
    return f"{WRITE_FILE_VERB} {path} sha256:{digest}"


def write_file_allowed(path: str, dirs: list[str]) -> tuple[bool, str]:
    """``(ok, why)`` — may this runner write that path?

    Every refusal here is about the PATH, decided before any content is looked
    at, and each one is a way a write could leave the directories the operator
    allowed:

      * a relative path, because what it resolves to depends on the runner's cwd;
      * `..` anywhere, which `realpath` would otherwise quietly walk out through;
      * a parent directory that is not under an allowed root AFTER resolution,
        so a symlinked parent cannot be used as a door;
      * an existing symlink at the target, which would redirect the write to
        whatever it points at -- the classic way /tmp becomes /etc.
    """
    import os
    raw = str(path or "")
    if not raw.startswith("/"):
        return False, f"{raw!r} is not an absolute path"
    if ".." in raw.split("/"):
        return False, "a path with '..' in it is refused"
    roots = [r for r in (dirs or []) if r]
    if not roots:
        return False, "no --write-file-allow directory — writing files is off on this runner"
    parent = os.path.dirname(raw) or "/"
    try:
        real_parent = os.path.realpath(parent)
    except OSError as exc:
        return False, f"cannot resolve {parent!r} ({exc})"
    if not os.path.isdir(real_parent):
        return False, f"{parent!r} is not a directory on this machine"
    inside = any(real_parent == os.path.realpath(r) or
                 real_parent.startswith(os.path.realpath(r).rstrip("/") + "/")
                 for r in roots)
    if not inside:
        return False, (f"{raw!r} is outside this runner's allowed directories "
                       f"({', '.join(roots)})")
    if os.path.islink(raw):
        return False, f"{raw!r} is a symlink; the write would land somewhere else"
    return True, ""


_SEEN_NONCES: dict[str, int] = {}
APPROVAL_MAX_TTL = 900
#: §17.2324 — where used nonces outlive a restart: systemd's StateDirectory= (the unit sets it). In memory only, a
#: restart within APPROVAL_MAX_TTL made every unexpired approval replayable.
NONCE_FILE_NAME = "nonces.json"


def _nonce_path() -> str | None:
    d = os.environ.get("STATE_DIRECTORY", "").split(":")[0]
    return os.path.join(d, NONCE_FILE_NAME) if d else None


def load_nonces(path: str | None) -> dict:
    import json as _json
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = _json.load(fh)
        return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def save_nonces(path: str | None, seen: dict) -> None:
    import json as _json
    if not path:
        return
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        _json.dump(seen, fh)
    os.replace(tmp, path)


def ed25519_verify(pubkey_hex: str, sig_hex: str, message: bytes) -> tuple[bool, str]:
    """§17.2324 — True when ``sig_hex`` is the engine's Ed25519 signature of ``message``. The runner holds only the
    PUBLIC key, so nothing it can be made to print (its token included) lets anyone mint an approval."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        return False, "this runner has no Ed25519 support (pip install cryptography) — approvals refused"
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex)).verify(bytes.fromhex(sig_hex or ""), message)
    except (InvalidSignature, ValueError):
        return False, "approval signature does not match this command"
    return True, ""


def verify_approval(command: str, approval: dict, token: str, *, now: int | None = None,
                    seen: dict | None = None, pubkey: str | None = None,
                    nonce_path: str | None = None) -> tuple[bool, str]:
    """``(ok, why)``: the signature covers these exact bytes, it is not
    expired (nor minted for longer than APPROVAL_MAX_TTL), and the nonce has
    not been used on this runner before.

    §17.2324 — with ``pubkey`` (`--approval-pubkey`, written by an install from this version on) the signature is the
    engine's Ed25519 ``sig2`` and the token-derived HMAC is ignored: the transport token, which a read could once
    print, no longer mints approvals. Without it the legacy HMAC still verifies, so a runner installed earlier keeps
    working until it is re-installed. Used nonces persist across a restart when the unit has a StateDirectory."""
    import hashlib
    now = int(time.time()) if now is None else now
    seen = _SEEN_NONCES if seen is None else seen
    try:
        aid, nonce, exp, sig = str(approval["id"]), str(approval["nonce"]), int(approval["exp"]), str(approval["sig"])
    except (KeyError, TypeError, ValueError):
        return False, "malformed approval"
    if not token and not pubkey:
        return False, "no token on this runner — approvals cannot be verified"
    if exp <= now:
        return False, "approval expired"
    if exp - now > APPROVAL_MAX_TTL:
        return False, "approval lifetime too long"
    message = approval_message(aid, nonce, exp, command)
    if pubkey:
        ok, why = ed25519_verify(pubkey, str(approval.get("sig2") or ""), message)
        if not ok:
            return False, why
    else:
        want = hmac.new(approval_key(token), message, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(want, sig):
            return False, "approval signature does not match this command"
    if nonce_path and not seen:
        seen.update(load_nonces(nonce_path))
    for k, e in list(seen.items()):
        if e <= now:
            del seen[k]
    if nonce in seen:
        return False, "approval already used"
    seen[nonce] = exp
    try:
        save_nonces(nonce_path, seen)
    except OSError as exc:
        log.warning("could not persist used approval nonces to %s: %s", nonce_path, exc)
    return True, ""


#: §17.2322 — under ANY the READ channel no longer runs every read as root. A read is elevated only when every command
#: in it (substitutions, loops and pipelines included) is a Proxmox / storage / hardware reader that needs root to
#: answer at all, or a text filter whose only file operands are under /etc/pve/. Everything else — `cat`, `grep -r`,
#: `find`, `xxd` over the host's files — runs as the unprivileged service account, so a judge gap is not a root write
#: and a read cannot reach a root-only file (the runner's own credentials included).
_ROOT_READ_HEADS = frozenset({
    "qm", "pct", "pvesh", "pvesm", "pveum", "pvecm", "pvenode", "pveam", "pve-firewall", "pveversion", "ha-manager",
    "zfs", "zpool", "lvs", "vgs", "pvs", "lvdisplay", "vgdisplay", "pvdisplay", "smartctl", "dmidecode", "ipmitool",
    "iptables", "ip6tables", "nft", "journalctl", "dmesg", "ras-mc-ctl", "blkid", "lsof", "ss", "nvidia-smi",
})
_ROOT_FILTERS = frozenset({"awk", "gawk", "mawk", "grep", "egrep", "fgrep", "head", "tail", "sort", "uniq", "wc",
                           "cut", "tr", "sed", "jq", "column", "cat", "ls", "stat", "echo", "printf", "test", "[",
                           "true", "false", ":", "seq", "basename", "dirname"})
_ROOT_READ_PATHS = ("/etc/pve/",)
#: the filters whose first operand is a PROGRAM or a pattern, not a file (`awk '/running/{print $1}'`)
_PROGRAM_FIRST = frozenset({"awk", "gawk", "mawk", "grep", "egrep", "fgrep", "sed", "jq"})


def root_read(cmd: str, _depth: int = 0) -> bool:
    """§17.2322 — may this READ run as root under ANY? Fail closed: anything it cannot read runs unprivileged."""
    if _depth > 3:
        return False
    outer, inners = extract_substitutions(cmd or "")
    if "$(" in outer or "`" in outer or not all(root_read(i, _depth + 1) for i in inners):
        return False
    for seg in split_segments(outer):
        try:
            argv = shlex.split(seg.strip())
        except ValueError:
            return False
        while argv and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", argv[0]):
            argv = argv[1:]
        if argv and argv[0].rsplit("/", 1)[-1] in _SHELL_PREFIXES:
            argv = argv[1:]
        if not argv:
            continue
        head = argv[0].rsplit("/", 1)[-1]
        if head in _SHELL_HEADERS or head in _SHELL_CLOSERS:
            continue
        wrapped = privilege_wrapper_remainder(argv)
        if wrapped is not None:
            if not wrapped or not root_read(wrapped, _depth + 1):
                return False
            continue
        if head in _ROOT_READ_HEADS:
            continue
        if head not in _ROOT_FILTERS:
            return False
        operands = [a for a in _without_redirects(argv[1:]) if not a.startswith("-")]
        if head in _PROGRAM_FIRST:
            operands = operands[1:]
        if not all(not a.startswith("/") or (a.startswith(_ROOT_READ_PATHS) and ".." not in a.split("/"))
                   for a in operands):
            return False
    return True


_COMPOUND_RE = re.compile(r"^\s*(?:for|while|until|if|case|function|\{|\()\b|^\s*[({]|[;|&\n]|\$\(|`")


def apply_sudo_policy(cmd: str, allow: list[str], timeout_s: int | None = None) -> tuple[str, str]:
    """``(command to run, note)``. A leading ``sudo`` becomes ``sudo -n`` when
    the rest matches an allowed prefix (whole-token match), and is dropped
    otherwise. Only the FIRST segment is considered; a ``sudo`` later in a
    pipeline is left alone and will fail non-interactively like any other."""
    # §17.1199 — with ANY the operator trusts this machine with what they
    # approve, and the grant is NOPASSWD: ALL. A READ then runs as root too,
    # which is the whole point on a Proxmox host: `qm status` needs privilege
    # exactly as much as `qm set` does, and enumerating reads separately was
    # the second half of the enumeration treadmill.
    if ANY in [p.strip() for p in (allow or []) if p and p.strip()]:
        m_any = _SUDO_RE.match(cmd)
        rest = cmd[m_any.end():].strip() if m_any else cmd
        # §17.2322 — root only for a read that needs it (`root_read`); the rest runs as the service account
        if not root_read(rest):
            return rest, ""
        # §17.2323 — SIGKILL to `sudo` is not relayed: a root child is bounded by its own `timeout`
        sudo = f"sudo -n timeout -k 5 {int(timeout_s)}" if timeout_s else "sudo -n"
        # §17.1806 — a compound command (a loop, `if`, a group, a list, a pipeline, a substitution) is not a program
        # `sudo` can run: `sudo -n for id in …; do …; done` is a shell syntax error ("do" unexpected), and in
        # `sudo -n a | b` only `a` ran as root. Live (job 0fb4ea7f RB1): both verify loops over `qm list` died this way.
        if _COMPOUND_RE.search(rest):
            return f"{sudo} sh -c {shlex.quote(rest)}", ""
        return f"{sudo} {rest}", ""
    m = _SUDO_RE.match(cmd)
    if not m:
        return cmd, ""
    rest = cmd[m.end():].strip()
    for prefix in allow:
        p = prefix.strip()
        if p and (rest == p or rest.startswith(p + " ")):
            return f"sudo -n {rest}", ""
    return rest, "(ran WITHOUT sudo — not in the runner's --sudo-allow list; output may be partial)\n"


# §17.1171 — the runner became unprivileged in this change, so a probe that
# reads a root-only path now FAILS where it used to succeed (the service was
# running as root). Say which it is: a permission refusal from an unprivileged
# service is a CONFIGURATION answer, not a finding about the system, and the
# judge must not read "Permission denied" as "the thing is not there".
_DENIED_RE = re.compile(
    r"(?i)\b(?:permission denied|operation not permitted|are you root|"
    r"must be (?:run as |the )?root|requires? root|need(?:s|ed)? to be root|"
    r"insufficient privileges|not authorized|EACCES)\b"
    # §17.1198 — Proxmox does not say "permission denied" when an unprivileged
    # user talks to /etc/pve: `qm`, `pct` and `pvesm` fail through pmxcfs with
    # `ipcc_send_rec[1] failed: Unknown error -1` and "Unable to load access
    # control list". Live, `qm agent 106 ping` came back exit 255 with exactly
    # that and was reported as a broken step — the machine was fine, the runner
    # simply could not read.
    r"|ipcc_send_rec\[\d+\] failed"
    r"|Unable to load access control list")


def _privilege_note(output: str, returncode: int | None) -> str:
    if returncode == 0 or not _DENIED_RE.search(output or ""):
        return ""
    return ("(the runner is UNPRIVILEGED and this command needs root — the output below is a "
            "permission refusal, not a statement about your system. To let this one through, "
            "add it to the runner's --sudo-allow list and the matching sudoers rule: "
            "Capabilities \u2192 \"Give the runner administrator rights for specific commands\".)\n")


# ---------------------------------------------------------------------------
# §17.1191 — secrets the RUNNER holds, not the engine.
#
# Before this, a runbook that needed a password put a <DB_PASSWORD> placeholder
# in its commands, the operator typed the value at the run pause, and the
# engine spliced it into the command string. The engine masked it in the node
# output and the transcript (§17.1187) — and then sent the substituted command
# here, where `log.warning("SUPERVISED … RUN: %s")` wrote it to this machine's
# journal and `create_subprocess_shell` put it in this machine's process table
# for any local user to read. Masking protected the RECORD, never the run.
#
# So the value never travels. The operator writes it into a file this runner
# owns (mode 0600, `--secrets-file`); the engine learns only the NAMES, writes
# `$NAME` into the command, and the value is injected as an ENVIRONMENT
# variable at execution — so the shell expands it, argv never carries it, and
# the logged command still reads `$NAME`.
# ---------------------------------------------------------------------------

_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


def load_secrets(path: str | None) -> dict:
    """``{NAME: value}`` from a KEY=VALUE file, or {} when there is none.

    Refuses a file that is group- or world-readable: a store anyone on the box
    can read is worse than no store, because the engine would then believe the
    secret is held safely."""
    if not path:
        return {}
    try:
        st = os.stat(path)
    except OSError as exc:
        log.warning("secrets file %s cannot be read (%s) — no runner secrets", path, exc.__class__.__name__)
        return {}
    if st.st_mode & 0o077:
        log.error("REFUSING secrets file %s: mode %o is readable by other users — chmod 600 it", path, st.st_mode & 0o777)
        return {}
    out: dict = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, _, value = line.partition("=")
                name = name.strip()
                value = value.strip().strip('"').strip("'")
                if not _NAME_RE.match(name):
                    log.warning("secrets file: ignoring %r (names are A-Z, 0-9 and _)", name[:40])
                    continue
                if value:
                    out[name] = value
    except OSError as exc:
        log.warning("secrets file %s could not be read: %r", path, exc)
        return {}
    log.info("loaded %d runner secret(s) from %s", len(out), path)
    return out


_SECRET_REF_RE = re.compile(r"\$\{?([A-Z][A-Z0-9_]{0,63})\}?")
#: §17.1578 (helper 23) — the names a block BINDS itself: `CPW=$(cat)`, `export X=`, `for F in`, `read -r CPW`,
#: `local X`. A reference to one of these is the block's own variable, not a secret this runner must hold:
#: live, the engine's probe opened `CPW=$(cat); … PORT=$(grep …)` and was refused "needs $PORT, $CPW". An
#: assignment FROM ITSELF (`TOK=$TOK`, `TOK="${TOK}"`) binds nothing and is still demanded.
_BOUND_NAME_RE = re.compile(
    r"(?:^|[;&|(\s'\"])(?:export\s+|local\s+|declare\s+(?:-\S+\s+)?)?(?P<set>[A-Z][A-Z0-9_]{0,63})="
    r"(?!(?P<q>[\"']?)\$\{?(?P=set)\}?(?P=q)(?:$|[\s;&|)]))"
    r"|\bfor\s+(?P<for>[A-Z][A-Z0-9_]{0,63})\s+in\b"
    r"|\bread\b(?:\s+-\S+)*\s+(?P<read>[A-Z][A-Z0-9_]{0,63})\b", re.M)


def bound_names(command: str) -> set[str]:
    """§17.1578 — the UPPERCASE names ``command`` binds itself (see ``_BOUND_NAME_RE``)."""
    return {g for m in _BOUND_NAME_RE.finditer(command or "") for g in (m.group("set"), m.group("for"), m.group("read")) if g}


def secret_refs(command: str) -> list[str]:
    """The ``$NAME`` / ``${NAME}`` references in a command, in first-seen order — minus the names the
    command binds itself (§17.1578, helper 23)."""
    bound = bound_names(command)
    out: list[str] = []
    for m in _SECRET_REF_RE.finditer(command or ""):
        if m.group(1) not in out and m.group(1) not in bound:
            out.append(m.group(1))
    return out


#: §17.2319 — the environment a probe or block runs with. The child used to inherit the whole service environment —
#: SCAFFOLD_RUNNER_TOKEN (the approval key's root) included — so `printenv` through the READ channel handed it out.
_CHILD_ENV_KEEP = ("PATH", "LANG", "LC_ALL", "TZ", "HOME", "TERM")


def child_env() -> dict:
    env = {k: os.environ[k] for k in _CHILD_ENV_KEEP if os.environ.get(k)}
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    return env


def redact(text_out: str, secrets: dict) -> str:
    """Replace every known secret VALUE with ``***``.

    Defence in depth: the design keeps values out of commands and logs, but a
    command's own OUTPUT can still echo one (`grep` over a config file, a tool
    that prints its connection string). Longest first, so a value that contains
    another is not half-redacted."""
    if not secrets or not text_out:
        return text_out
    for value in sorted((v for v in secrets.values() if v), key=len, reverse=True):
        text_out = text_out.replace(value, "***")
    return text_out


# §17.2323 — how a probe or a block runs. `proc.communicate()` buffered a probe's WHOLE output before the 20 000-char
# slice (`cat /dev/zero` for 20 s: gigabytes on the hypervisor), the child inherited the server's stdin (in --stdio
# mode a `cat` ate the MCP stream), and a timeout killed only /bin/sh — `sleep 377 | cat` left `sleep` running, and a
# root child of `sudo -n` survives a SIGKILL to sudo. Now: stdin is /dev/null, the child leads its own process group,
# output is read incrementally up to a cap, and a timeout or the cap ends the GROUP (TERM, which sudo relays, then
# KILL). Timeouts are clamped: the caller no longer chooses an unbounded one.
OUTPUT_CAP_BYTES = 1 << 20
TEXT_CAP_CHARS = 20000
READ_TIMEOUT_MAX_S = 120
SUPERVISED_TIMEOUT_MAX_S = 1800


def clamp_timeout(value, ceiling: int) -> int:
    try:
        return max(1, min(int(value), ceiling))
    except (TypeError, ValueError):
        return ceiling


async def _end_group(proc) -> None:
    for sig, grace in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace)
            return
        except asyncio.TimeoutError:
            continue


async def run_capped(command: str, *, timeout_s: int, env: dict | None = None, feed: bytes | None = None,
                     cap: int = OUTPUT_CAP_BYTES) -> tuple[int | None, bytes, bool, bool]:
    """``(returncode, output, truncated, timed_out)`` for ``command`` run by /bin/sh in its own session."""
    proc = await asyncio.create_subprocess_shell(
        command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env,
        stdin=asyncio.subprocess.PIPE if feed is not None else asyncio.subprocess.DEVNULL, start_new_session=True)
    if feed is not None and proc.stdin is not None:
        try:
            proc.stdin.write(feed)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        proc.stdin.close()
    buf = bytearray()
    truncated = False

    async def pump() -> None:
        nonlocal truncated
        assert proc.stdout is not None  # noqa: S101 — type narrowing only: the process was started with stdout=PIPE
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                return
            room = cap - len(buf)
            if len(chunk) >= room:
                buf.extend(chunk[:room])
                truncated = True
                return
            buf.extend(chunk)

    timed_out = False
    try:
        await asyncio.wait_for(pump(), timeout=timeout_s)
    except asyncio.TimeoutError:
        timed_out = True
    if timed_out or truncated:
        await _end_group(proc)
    else:
        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout_s)
        except asyncio.TimeoutError:
            timed_out = True
            await _end_group(proc)
    return proc.returncode, bytes(buf), truncated, timed_out


def build_server(token: str | None, sudo_allow: list[str] | None = None,
                 write_allow: list[str] | None = None, write_sudo: bool = False,
                 secrets: dict | None = None, secrets_file: str | None = None,
                 write_file_allow: list[str] | None = None, approval_pubkey: str | None = None):
    from mcp.server import MCPServer
    mcp = MCPServer("scaffold-local-runner")
    allow = list(sudo_allow or [])
    writes = [w.strip() for w in (write_allow or []) if w and w.strip()]
    # §17.1202 — ANY on the WRITE list writes `NOPASSWD: ALL`, so the grant
    # already covers reads; without this the read-only tool kept running
    # unprivileged and every `qm`/`pct`/`pvesm` CHECK came back
    # "ipcc_send_rec … Unable to load access control list" on a machine whose
    # runner had full rights. The engine could not even look at the state it
    # was reasoning about — including to check its own diagnosis.
    if ANY in writes and write_sudo and ANY not in allow:
        allow.append(ANY)
    store = dict(secrets or {})          # §17.1191 — values live here and nowhere else
    # §17.2319 — output is redacted of the runner's OWN token too; no read may hand it out
    secret_values = {**store, **({"__runner_token__": token} if token else {})}
    # §17.1271 — where a written file may land. Defaults to /tmp so a step's
    # scratch script works out of the box; nothing outside is writable unless
    # the operator says so, and the write channel being on does not imply it.
    # §17.2325 — and only when writes are ON: a read-only runner (no --write-allow) exposed a file-write tool into
    # /tmp by default. An explicit --write-file-allow still turns it on by itself.
    write_file_dirs = [d.strip() for d in (write_file_allow if write_file_allow is not None
                                           else (DEFAULT_WRITE_FILE_DIRS if writes else ())) if d and d.strip()]

    @mcp.tool(description=f"Run ONE read-only shell command on this machine and return its output. "
                          f"Refuses anything that writes. (helper v{HELPER_VERSION})")
    async def run_readonly(command: str, timeout_s: int = 20) -> str:
        ok, why = read_only(command)
        if not ok:
            log.warning("REFUSED (%s): %s", why, command)
            return f"(refused by the local runner: {why})"
        timeout_s = clamp_timeout(timeout_s, READ_TIMEOUT_MAX_S)      # §17.2323
        command, note = apply_sudo_policy(command, allow, timeout_s=timeout_s)
        log.info("RUN: %s", command)
        rc, out, truncated, timed_out = await run_capped(command, timeout_s=timeout_s, env=child_env())
        if timed_out:
            return f"(timed out after {timeout_s}s)"
        # §17.1191 — a READ-ONLY command can still print a secret (a `grep` over
        # a config file, a tool that echoes its connection string). Redact what
        # this runner knows before the text leaves the machine.
        text = redact(out.decode("utf-8", errors="replace")[:TEXT_CAP_CHARS], secret_values)
        cut = f"\n(output cut at {len(out)} bytes)" if truncated else ""
        return note + _privilege_note(text, rc) + text + cut

    @mcp.tool(description="§17.1185 — what this runner may WRITE: the operator's --write-allow prefixes "
                          "(empty = the supervised channel is off) and whether they run as root. "
                          f"(helper v{HELPER_VERSION})")
    async def write_policy() -> str:
        import json as _json
        return _json.dumps({"helper": HELPER_VERSION, "allow": writes, "sudo": bool(write_sudo and writes),
                            "max_ttl": APPROVAL_MAX_TTL,
                            # §17.2324 — how approvals are verified here: the engine's Ed25519 key, or (a runner
                            # installed before v27) the legacy HMAC derived from the transport token
                            "approval": "ed25519" if approval_pubkey else "token-hmac",
                            # §17.1204 — the READ grant and the values file are part of
                            # this runner's setup too, and the installer REPLACES the lot.
                            # Reporting them is what lets the engine rebuild the install
                            # line for a refresh without quietly taking something away.
                            "sudo_allow": list(allow),
                            "secrets_file": secrets_file or None,
                            # §17.1191 — the NAMES this runner can resolve. Never the values:
                            # the engine writes `$NAME` into a command and this runner expands it.
                            "secrets": sorted(store),
                            "write_file_dirs": list(write_file_dirs)})

    if write_file_dirs:
        @mcp.tool(description="§17.1271 — write ONE file on this machine from content the engine sends, with its "
                              "signed approval of that exact path and content (the operator approved the block "
                              f"first). Confined to {', '.join(write_file_dirs) or '(nothing — off)'}. No shell is "
                              f"involved, so the content needs no quoting. (helper v{HELPER_VERSION})")
        async def write_file(path: str, content: str, approval: dict) -> str:
            if not write_file_dirs:
                return ("(refused by the local runner: no --write-file-allow directory — "
                        "writing files is off here)")
            body = content if isinstance(content, str) else ""
            size = len(body.encode())
            if size > WRITE_FILE_MAX_BYTES:
                log.warning("REFUSED write_file (%d bytes): %s", size, path)
                return (f"(refused by the local runner: {size} bytes is past the "
                        f"{WRITE_FILE_MAX_BYTES}-byte limit for a written file)")
            ok, why = write_file_allowed(str(path or ""), write_file_dirs)
            if not ok:
                log.warning("REFUSED write_file (%s): %s", why, path)
                return f"(refused by the local runner: {why})"
            # The approval covers the path AND a digest of the content, so neither
            # can be swapped after the operator approved the block.
            ok, why = verify_approval(write_file_message(str(path), body), approval, token or "",
                                      pubkey=approval_pubkey, nonce_path=_nonce_path())
            if not ok:
                log.warning("REFUSED write_file (%s): %s", why, path)
                return f"(refused by the local runner: {why})"
            import tempfile
            target = str(path)
            parent = os.path.dirname(target) or "/"
            aid = str(approval.get("id", "?"))
            try:
                # Written beside the target and renamed, so a reader never sees a
                # half-written script, and created 0600 by mkstemp so the content is
                # not world-readable even for the instant before the rename.
                fd, tmp = tempfile.mkstemp(dir=parent, prefix=".scaffold-", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w") as fh:
                        fh.write(body)
                    os.replace(tmp, target)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            except OSError as exc:
                log.warning("write_file FAILED id=%s %s: %s", aid, target, exc)
                return f"(the local runner could not write {target}: {exc})"
            lines = body.count("\n") + (0 if body.endswith("\n") or not body else 1)
            log.warning("WRITE_FILE id=%s %s (%d bytes, %d lines)", aid, target, size, lines)
            return f"wrote {target} ({size} bytes, {lines} lines)"

    @mcp.tool(description="§17.1185 — run ONE command that WRITES, with the engine's signed approval of these exact "
                          "bytes (the operator approved the block first). Refused unless its head is on this runner's "
                          f"--write-allow list ({len(writes)} prefix{'es' if len(writes) != 1 else ''}). "
                          f"(helper v{HELPER_VERSION})")
    async def run_supervised(command: str, approval: dict, timeout_s: int = 180,
                             env: dict | None = None) -> str:
        timeout_s = clamp_timeout(timeout_s, SUPERVISED_TIMEOUT_MAX_S)   # §17.2323
        if not writes:
            return "(refused by the local runner: no --write-allow list — the supervised channel is off here)"
        why = catastrophic(command)
        if why:
            log.warning("REFUSED supervised (%s): %s", why, command)
            return f"(refused by the local runner: {why})"
        ok, why = write_allowed(command, writes)
        if not ok:
            log.warning("REFUSED supervised (%s): %s", why, command)
            return f"(refused by the local runner: {why})"
        ok, why = verify_approval(command, approval, token or "", pubkey=approval_pubkey,
                                  nonce_path=_nonce_path())
        if not ok:
            log.warning("REFUSED supervised (%s): %s", why, command)
            return f"(refused by the local runner: {why})"
        # §17.1191 — `$NAME` references resolve HERE, from this runner's own
        # store, as environment variables. The command string keeps `$NAME`, so
        # the approval covers exactly these bytes, the log below prints `$NAME`,
        # and argv never carries the value. A reference this runner cannot
        # resolve is refused: running it would leave the shell to expand it to
        # the empty string and the command would half-work with a blank secret.
        # §17.1193 — a value may come from this runner's own file OR from the
        # engine, sent out of band with this call (the operator typed it into a
        # form once and the engine keeps it encrypted). Either way it is bound
        # to a `$NAME` the APPROVED command already references: a name the
        # command does not mention is refused, so a caller cannot smuggle
        # environment into a block the operator approved. The command bytes —
        # and so the HMAC over them — are untouched either way.
        refs = secret_refs(command)
        sent = {k: v for k, v in (env or {}).items() if isinstance(k, str) and isinstance(v, str)}
        extra = [k for k in sent if k not in refs]
        if extra:
            log.warning("REFUSED supervised (env not referenced by the command: %s): %s", ",".join(extra), command)
            return ("(refused by the local runner: the request carried values for "
                    + ", ".join(f"${n}" for n in extra) + ", which this command does not reference)")
        run_env = None
        if refs:
            resolved = {n: (sent.get(n) or store.get(n) or "") for n in refs}
            unknown = [n for n, v in resolved.items() if not v]
            if unknown:
                log.warning("REFUSED supervised (unknown secret %s): %s", ",".join(unknown), command)
                return ("(refused by the local runner: this command needs "
                        + ", ".join(f"${n}" for n in unknown)
                        + ", which neither the engine sent nor this runner's secrets file holds)")
            run_env = {**child_env(), **resolved}
        run_cmd, feed = command, None
        # §17.1199 — with ANY, a READ in the block gets the grant too. That
        # split is what made `qm start 106` succeed as root and `qm agent 106
        # ping` fail unprivileged two commands later, inside one approved block.
        if write_sudo and (ANY in writes or not read_only(command)[0]):
            # `sudo -n` drops the environment, and sudo LOGS what `--preserve-env` keeps: the values this
            # command needs reach the root shell on its stdin (§17.1720), never sudo's argv or log.
            run_cmd = elevate(command, refs)       # §17.1283 — the WHOLE line, not its first word
            feed = stdin_for(refs, resolved) if refs else None
        aid = str(approval.get("id", "?"))
        log.warning("SUPERVISED id=%s RUN: %s", aid, run_cmd)   # `$NAME`, never its value
        rc, out, truncated, timed_out = await run_capped(run_cmd, timeout_s=timeout_s,
                                                         env=run_env or child_env(), feed=feed)
        if timed_out:
            return f"[exit timeout] (timed out after {timeout_s}s)"
        text = redact(out.decode("utf-8", errors="replace")[:TEXT_CAP_CHARS], {**secret_values, **sent})
        log.warning("SUPERVISED id=%s exit=%s chars=%d secrets=%d", aid, rc, len(text), len(refs))
        # §17.1198 — the privilege note belonged on THIS path too. A block is a
        # mix: its writes get the root grant, its read-only checks deliberately
        # do not — and on a Proxmox host a read needs root just as much. Live,
        # `qm start 106` ran as root and succeeded, then `qm agent 106 ping`
        # ran unprivileged, failed, and the step was marked failed as though
        # the machine were broken.
        return f"[exit {rc}]\n" + _privilege_note(text, rc) + text

    return mcp


# ---------------------------------------------------------------------------
# §17.1147 — one-paste install. The recipe used to hand the operator three
# commands plus a systemd unit to type by hand; the box then had to have
# python3-venv already. Everything below is what a careful admin would do,
# done by the script, with ONE final line that says whether it worked.
# ---------------------------------------------------------------------------

INSTALL_DIR = "/opt/scaffold-runner"
UNIT_NAME = "local-runner-mcp"
DEPS = ('"mcp>=2.0"', "uvicorn", "starlette", "cryptography")   # §17.2324 — Ed25519 approvals
# §17.1171 — the service account. The unit carried NO `User=`, so systemd ran
# the helper as **root** — while this module's own docstring said "the runner
# is unprivileged" and engine_setup's `runner_sudo` recipe walked the operator
# through a sudoers rule for a capability the service already had. Audit
# 2026-09-25 found that, and `apply_sudo_policy`'s "(ran WITHOUT sudo — output
# may be partial)" note was false under the shipped installer.
RUNNER_USER = "scaffold-runner"


def ensure_user(user: str = RUNNER_USER, *, run=None) -> tuple[bool, str]:
    """Create the unprivileged system account the unit runs as, if missing.

    No home, no login shell, no supplementary groups — it only needs to exec
    read-only commands and bind a port above 1024. Idempotent.
    """
    run = run or _run
    if run(["getent", "passwd", user]).returncode == 0:
        return True, f"user {user} already present"
    r = run(["useradd", "--system", "--no-create-home",
             "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", user])
    if r.returncode != 0:
        return False, f"useradd {user} failed:\n{(r.stdout or '').strip()[-400:]}"
    return True, f"user {user} created"


#: §17.1177 — the token used to ride ExecStart, so it was in `ps aux` for every
#: local user and in a unit file written with the default umask (0644). It now
#: lives in an EnvironmentFile mode 0600 owned by the service account, and the
#: helper reads SCAFFOLD_RUNNER_TOKEN when --token is absent.
ENV_FILE = "/etc/scaffold-runner.env"
#: §17.2319 — the token now lives in a root:root 0600 file systemd hands the service through LoadCredential= (under
#: $CREDENTIALS_DIRECTORY), not an EnvironmentFile chowned to the service account: an environment variable is
#: inherited by every child (`printenv` through the read channel) and the old file was readable by the runner itself.
TOKEN_FILE = "/etc/scaffold-runner/token"  # noqa: S105 — the token's file path, not a token
TOKEN_CREDENTIAL = "runner-token"  # noqa: S105 — the systemd credential's name, not a token


def read_credential_token() -> str | None:
    d = os.environ.get("CREDENTIALS_DIRECTORY")
    if not d:
        return None
    try:
        with open(os.path.join(d, TOKEN_CREDENTIAL), encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


#: §17.1179 — a serve launch with no token binds the app with NO guard at all.
#: `--install` has always refused without one, but the manual form the recipe's
#: troubleshooting text shows — `python3 local_runner_mcp.py --host 0.0.0.0
#: --port 8790` — was unauthenticated command execution on the LAN. Loopback is
#: the one case where "no token" is defensible (a dev shell on the box itself),
#: and it still has to be asked for.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", ""})


def refuse_unauthenticated(host: str, token: str | None, *, stdio: bool = False,
                           allow_no_token: bool = False) -> str | None:
    """Why this launch must not start, or None if it may. Pure: tested directly.

    stdio has no listening socket, so it carries no token requirement. A
    non-loopback bind ALWAYS needs one — `--allow-no-token` cannot waive it,
    because that is precisely the configuration the flag would be misused for.
    """
    if stdio or token:
        return None
    if host not in LOOPBACK_HOSTS:
        return (f"refusing to serve on {host} with no token. This would be an "
                f"unauthenticated command endpoint reachable from the network. "
                f"Pass --token <secret> (the engine generated one for this runner), "
                f"or set SCAFFOLD_RUNNER_TOKEN in the environment.")
    if not allow_no_token:
        return ("refusing to serve without a token. On loopback you may pass "
                "--allow-no-token to accept that, but nothing else on this machine "
                "will be authenticated either.")
    return None


def unit_text(*, python: str, script: str, host: str, port: int, token: str | None,
              sudo_allow: list[str] | None = None, user: str = RUNNER_USER,
              token_file: str | None = TOKEN_FILE, write_allow: list[str] | None = None,
              write_sudo: bool = False, secrets_file: str | None = None,
              approval_pubkey: str | None = None, write_file_allow: list[str] | None = None,
              tls_cert: str | None = None, tls_key: str | None = None) -> str:
    """The systemd unit, as text. Pure: tests read it without a root shell.

    §17.1171 — `User=`/`Group=` are REQUIRED, not decoration: without them
    systemd defaults a system unit to root and every accepted command runs as
    root through `create_subprocess_shell`. `NoNewPrivileges=yes` is added only
    when there is no `--sudo-allow` list, because it would block sudo's setuid
    transition and silently break the one feature that needs it.
    """
    cmd = [python, script, "--host", host, "--port", str(port)]
    if token and not token_file:        # legacy shape, kept for a caller that asks
        cmd += ["--token", token]
    if sudo_allow:
        cmd += ["--sudo-allow", *sudo_allow]
    if write_allow:                     # §17.1185 — the supervised channel, only when the operator listed prefixes
        cmd += ["--write-allow", *write_allow]
        if write_sudo:
            cmd += ["--write-sudo"]
    if secrets_file:                    # §17.1191 — values the runner resolves, never the engine
        cmd += ["--secrets-file", secrets_file]
    if approval_pubkey:                 # §17.2324 — approvals verify against the engine's PUBLIC key
        cmd += ["--approval-pubkey", approval_pubkey]
    if write_file_allow is not None and write_allow:   # §17.2325 — the file-write grant is carried, never implied
        cmd += ["--write-file-allow", *write_file_allow]
    if tls_cert and tls_key:            # §17.2326 — TLS, the key handed over as a credential
        cmd += ["--tls-cert", tls_cert, "--tls-key", "%d/tls-key"]
    exec_start = " ".join(shlex.quote(c) for c in cmd)
    hardening = "" if (sudo_allow or (write_allow and write_sudo)) else "NoNewPrivileges=yes\n"
    if token and token_file:
        hardening += f"LoadCredential={TOKEN_CREDENTIAL}:{token_file}\n"
    if tls_cert and tls_key:
        hardening += f"LoadCredential=tls-key:{tls_key}\n"
    hardening += "StateDirectory=scaffold-runner\nStateDirectoryMode=0700\n"   # §17.2324 — used approval nonces
    return (
        "[Unit]\n"
        "Description=scaffold-engine local runner (read-only MCP helper" + ("; supervised writes on" if write_allow else "") + ")\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        f"User={user}\n"
        f"Group={user}\n"
        f"{hardening}"
        f"ExecStart={exec_start}\n"
        # §17.2323 — the cgroup bounds every child, a root one under sudo included
        "MemoryMax=1G\n"
        "TasksMax=512\n"
        "Restart=on-failure\n"
        "RestartSec=3\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **kw)  # noqa: S603 — the installer's own fixed argv lists


def ensure_venv(venv: str, *, run=_run, apt: bool = True) -> tuple[bool, str]:
    """Create ``venv`` if missing. Debian/Proxmox ships python3 without
    ``ensurepip``; when ``python3 -m venv`` fails for that reason and apt is
    available, install python3-venv and try once more."""
    py = os.path.join(venv, "bin", "python")
    if os.path.exists(py):
        return True, "venv already present"
    r = run([sys.executable, "-m", "venv", venv])
    if r.returncode == 0:
        return True, "venv created"
    out = r.stdout or ""
    if apt and shutil.which("apt-get") and ("ensurepip" in out or "venv" in out.lower()):
        ver = f"{sys.version_info.major}.{sys.version_info.minor}"
        r2 = run(["apt-get", "install", "-y", "-q", f"python{ver}-venv"])
        if r2.returncode != 0:
            r2 = run(["apt-get", "install", "-y", "-q", "python3-venv"])
        if r2.returncode != 0:
            return False, f"python3 -m venv failed ({out.strip()[-200:]}) and apt-get install python3-venv failed too:\n{(r2.stdout or '')[-400:]}"
        shutil.rmtree(venv, ignore_errors=True)
        r = run([sys.executable, "-m", "venv", venv])
        if r.returncode == 0:
            return True, "venv created after installing python3-venv"
    return False, f"python3 -m venv failed:\n{out.strip()[-400:]}"


def port_answers(host: str, port: int, token: str | None, *, timeout: float = 2.0,
                 tls: bool = False) -> tuple[bool, str]:
    """Does the runner answer on ``port``? ANY HTTP status is an answer (the
    MCP endpoint rejects a plain GET); a connection refusal is not. 401 means
    the running service has a DIFFERENT token."""
    import urllib.error
    import urllib.request
    url = f"{'https' if tls else 'http'}://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}/mcp/"  # noqa: S104 — maps a wildcard bind to loopback
    req = urllib.request.Request(url, headers={"X-Runner-Token": token or "", "Accept": "application/json, text/event-stream"})  # noqa: S310 — http(s) literal above
    try:
        ctx = None
        if tls:                       # the installer's own local check of its own self-signed certificate
            import ssl
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        kw = {"context": ctx} if ctx is not None else {}
        with urllib.request.urlopen(req, timeout=timeout, **kw) as resp:  # noqa: S310 — http(s) literal above
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return False, "HTTP 401 — the service that is running uses a different token"
        return True, f"HTTP {exc.code}"
    except Exception as exc:  # connection refused / timeout
        return False, str(exc)


def _write_token_file(token: str, *, path: str = TOKEN_FILE) -> None:
    """§17.2319 — root:root 0600 in a 0700 directory; systemd (PID 1) reads it for LoadCredential=, the service
    account never can. Written with os.open so it is never briefly world-readable."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    os.chmod(os.path.dirname(path), 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (token + "\n").encode())
    finally:
        os.close(fd)
    os.chmod(path, 0o600)
    if os.path.exists(ENV_FILE):         # the old, service-readable copy goes
        os.unlink(ENV_FILE)


TLS_CERT = "/etc/scaffold-runner/tls.crt"
TLS_KEY = "/etc/scaffold-runner/tls.key"


def ensure_tls(*, run=None) -> tuple[bool, str]:
    """§17.2326 — a self-signed P-256 certificate for this runner (kept across re-installs). Returns
    ``(ok, sha256 fingerprint or why)``. The key is root:root 0600 and reaches the service through LoadCredential=."""
    run = run or _run
    os.makedirs(os.path.dirname(TLS_KEY), mode=0o700, exist_ok=True)
    if not (os.path.exists(TLS_CERT) and os.path.exists(TLS_KEY)):
        r = run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                 "-days", "3650", "-subj", "/CN=scaffold-runner", "-keyout", TLS_KEY, "-out", TLS_CERT])
        if r.returncode != 0:
            return False, f"openssl could not make a certificate:\n{(r.stdout or '')[-300:]}"
    os.chmod(TLS_KEY, 0o600)
    os.chmod(TLS_CERT, 0o644)
    r = run(["openssl", "x509", "-in", TLS_CERT, "-noout", "-fingerprint", "-sha256"])
    return (r.returncode == 0), (r.stdout or "").strip().split("=", 1)[-1]


SUDOERS_WRITES = "/etc/sudoers.d/scaffold-runner-writes"


def sudoers_writes_text(prefixes: list[str], user: str = RUNNER_USER, *, which=shutil.which) -> tuple[str, list[str]]:
    """§17.1185 — one NOPASSWD line per write-allow prefix, the command
    resolved to its full path (sudoers matches on the path). Returns the file
    text and the prefixes that could NOT be resolved (they stay on the
    allow-list but run unprivileged, and the runner's output says so).

    §17.1199 — with ``ANY`` the operator has chosen to trust this machine with
    whatever they approve, so the grant is `NOPASSWD: ALL` and there is nothing
    to resolve. That is the same rule `ansible_become` relies on; what bounds
    it here is that the engine only ever sends a command inside a block the
    operator pressed a button on, signed, single-use, and never one on the
    catastrophic denylist.
    """
    if ANY in [p.strip() for p in prefixes if p and p.strip()]:
        return ("# written by scaffold local runner --install --write-allow ANY (§17.1199); re-run the install to change it\n"
                f"{user} ALL=(root) NOPASSWD: ALL\n"), []
    lines, unresolved = [], []
    for p in prefixes:
        parts = p.split()
        if not parts:
            continue
        full = parts[0] if parts[0].startswith("/") else which(parts[0])
        if not full:
            unresolved.append(p)
            continue
        rest = " ".join(parts[1:])
        # a prefix ending in `/` ("tee -a /etc/caddy/") means any path under it
        entry = f"{full} {rest}*" if rest and p.endswith("/") else (f"{full} {rest} *" if rest else f"{full} *")
        lines.append(f"{user} ALL=(root) NOPASSWD: {entry}")
    text = ("# written by scaffold local runner --install --write-allow (§17.1185); re-run the install to change it\n"
            + "\n".join(lines) + ("\n" if lines else ""))
    return text, unresolved


def _install_sudoers_writes(write_allow: list[str], user: str, dest_dir: str, *, run=_run) -> bool:
    """Write the sudoers file for exactly these prefixes, validated by visudo
    BEFORE it lands in /etc/sudoers.d; a syntax error never gets installed.
    Returns whether the prefixes will run as root."""
    text_, unresolved = sudoers_writes_text(write_allow, user)
    tmp = os.path.join(dest_dir, "sudoers.writes.tmp")
    with open(tmp, "w") as fh:
        fh.write(text_)
    os.chmod(tmp, 0o440)
    chk = run(["visudo", "-cf", tmp]) if shutil.which("visudo") else None
    if chk is not None and chk.returncode == 0:
        shutil.move(tmp, SUDOERS_WRITES)
        os.chmod(SUDOERS_WRITES, 0o440)
        print(f"[2b/4] supervised writes: {len(write_allow)} prefix(es) allowed, sudoers written to {SUDOERS_WRITES}"
              + (f"; not resolvable to a path (run unprivileged): {', '.join(unresolved)}" if unresolved else ""))
        return True
    os.unlink(tmp)
    print("[2b/4] supervised writes: allowed prefixes run UNPRIVILEGED — "
          + ("visudo rejected the rule: " + (chk.stdout or "")[-300:] if chk is not None else "visudo not found"))
    return False


def install(args, *, run=_run) -> int:
    """Everything the install step used to ask the operator to type. Prints
    progress lines and ONE verdict line (``OK: …`` / ``FAILED: …``)."""
    if os.geteuid() != 0:
        print("FAILED: run the install as root (sudo python3 local_runner_mcp.py --install …).")
        return 2
    if not args.token:
        print("FAILED: --install needs --token <secret> (the engine generated one for this runner).")
        return 2
    dest_dir = args.install_dir
    os.makedirs(dest_dir, exist_ok=True)
    script = os.path.join(dest_dir, "local_runner_mcp.py")
    src = os.path.abspath(__file__)
    if os.path.abspath(script) != src:
        shutil.copyfile(src, script)
    print(f"[1/4] helper copied to {script}")
    venv = os.path.join(dest_dir, "venv")
    ok, why = ensure_venv(venv, run=run)
    if not ok:
        print(f"FAILED: {why}")
        return 1
    ok, why_user = ensure_user(args.run_as, run=run)
    if not ok:
        print(f"FAILED: {why_user}")
        return 1
    print(f"[2/4] {why_user}; {why}; installing dependencies (10–60 s)…")
    r = run([os.path.join(venv, "bin", "pip"), "install", "-q", "--disable-pip-version-check", *[d.strip('"') for d in DEPS]])
    if r.returncode != 0:
        print(f"FAILED: pip install did not finish:\n{(r.stdout or '')[-600:]}")
        return 1
    write_allow = [w for w in (getattr(args, "write_allow", None) or []) if w.strip()]
    write_sudo = False
    if write_allow:
        write_sudo = _install_sudoers_writes(write_allow, args.run_as, dest_dir, run=run)
    elif os.path.exists(SUDOERS_WRITES):
        os.unlink(SUDOERS_WRITES)          # writes switched off: the root grant goes with them
        print(f"[2b/4] supervised writes off — removed {SUDOERS_WRITES}")
    tls_cert = tls_key = None
    if getattr(args, "tls", False):
        ok, fp = ensure_tls(run=run)
        if not ok:
            print(f"FAILED: {fp}")
            return 1
        tls_cert, tls_key = TLS_CERT, TLS_KEY
        print(f"[2c/4] TLS on: certificate {TLS_CERT}, SHA-256 fingerprint {fp}")
    unit = unit_text(python=os.path.join(venv, "bin", "python"), script=script, host=args.host, port=args.port,
                     token=args.token, sudo_allow=args.sudo_allow, user=args.run_as,
                     write_allow=write_allow, write_sudo=write_sudo,
                     secrets_file=getattr(args, "secrets_file", None),
                     approval_pubkey=getattr(args, "approval_pubkey", None),
                     write_file_allow=getattr(args, "write_file_allow", None),
                     tls_cert=tls_cert, tls_key=tls_key)
    detached = not shutil.which("systemctl")
    if detached:
        # no systemd (a container, a BSD): start it detached and say so plainly.
        # A previous detached helper still holds the port (and the OLD token):
        # stop it first, by the pid this installer recorded.
        pidfile = os.path.join(dest_dir, "runner.pid")
        try:
            old_pid = int(open(pidfile).read().strip())
            os.kill(old_pid, 15)
            time.sleep(1)
        except (OSError, ValueError):
            pass
        cmd = shlex.split(unit.split("ExecStart=", 1)[1].splitlines()[0])
        # §17.1177 — ExecStart no longer carries --token (it is an
        # EnvironmentFile for the systemd path), so the detached path must pass
        # it in the environment or the helper comes up UNAUTHENTICATED.
        _env = {**os.environ, "SCAFFOLD_RUNNER_TOKEN": args.token or ""}
        proc = subprocess.Popen(cmd, stdout=open(os.path.join(dest_dir, "runner.log"), "ab"), stderr=subprocess.STDOUT,  # noqa: S603 — the helper's own argv
                                stdin=subprocess.DEVNULL, start_new_session=True, env=_env)
        with open(pidfile, "w") as fh:
            fh.write(str(proc.pid))
        print(f"[3/4] no systemd here — started the helper detached (pid {proc.pid}, log: {dest_dir}/runner.log); it will NOT survive a reboot")
    else:
        _write_token_file(args.token, path=TOKEN_FILE)
        unit_path = f"/etc/systemd/system/{UNIT_NAME}.service"
        with open(unit_path, "w") as fh:
            fh.write(unit)
        for cmd in (["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", UNIT_NAME], ["systemctl", "restart", UNIT_NAME]):
            r = run(cmd)
            if r.returncode != 0:
                print(f"FAILED: {' '.join(cmd)}:\n{(r.stdout or '')[-600:]}")
                return 1
        print(f"[3/4] service {UNIT_NAME} written to {unit_path}, enabled and started")
    deadline = time.time() + 20
    ok, why = False, ""
    while time.time() < deadline:
        ok, why = port_answers(args.host, args.port, args.token, tls=bool(tls_cert))
        if ok or "401" in why:
            break
        time.sleep(1)
    if not ok:
        print(f"FAILED: nothing answered on port {args.port} ({why}).")
        if shutil.which("journalctl"):
            print(run(["journalctl", "-u", UNIT_NAME, "-n", "20", "--no-pager"]).stdout or "")
        return 1
    print(f"[4/4] port {args.port} answers ({why})")
    how = f"detached process, log {dest_dir}/runner.log" if detached else f"service {UNIT_NAME}"
    # §17.1194 — the verdict line says which MODE the writes got. It used to
    # end "…and supervised writes for 4 approved prefix(es)" whether or not the
    # root grant was established, so an operator read OK: and approved a
    # `qm set` that could only ever come back "permission denied". Live on
    # Proxmox: no `sudo` package at all, so visudo was missing, the sudoers
    # file was never written, and the one `[2b/4]` line saying so was three
    # lines above a cheerful OK:.
    writes_note = ""
    if write_allow:
        if write_sudo:
            writes_note = f", and supervised writes for {len(write_allow)} approved prefix(es) AS ROOT"
        else:
            writes_note = (f", and supervised writes for {len(write_allow)} approved prefix(es) — but UNPRIVILEGED: "
                           f"they run as {args.run_as}, so anything needing root (qm, pct, pvesm on Proxmox) will come "
                           f"back 'permission denied'. "
                           + ("Install sudo (`apt install sudo`) and re-run this line to grant root for exactly "
                              "those prefixes." if not shutil.which("visudo")
                              else "visudo rejected the rule — see the [2b/4] line above."))
    print(f"OK: local runner active on {args.host}:{args.port}/mcp/ ({how}) as the unprivileged user "
          f"{args.run_as}; the engine can now run its read-only checks here" + writes_note + ".")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=None, help="bind address (default 127.0.0.1; --install defaults to 0.0.0.0 so the engine host can reach it)")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--token", default=None, help="shared secret the engine sends as X-Runner-Token")
    ap.add_argument("--stdio", action="store_true", help="speak MCP over stdio instead of HTTP")
    ap.add_argument("--allow-no-token", action="store_true",
                    help="§17.1179 — serve WITHOUT authentication; loopback binds only, never a routable address")
    ap.add_argument("--sudo-allow", nargs="*", default=[], metavar="PREFIX",
                    help="command prefixes that may run as `sudo -n` (needs matching NOPASSWD sudoers lines); anything else drops its sudo")
    ap.add_argument("--write-allow", nargs="*", default=[], metavar="PREFIX",
                    help="§17.1185 — command prefixes the engine may run through run_supervised with your per-block "
                         "approval (e.g. \"apt-get install\" \"pct set\" \"tee -a /etc/caddy/\"); empty = writes off")
    ap.add_argument("--write-file-allow", nargs="*", default=None, metavar="DIR",
                    help="directories the engine may write FILES into (§17.1271; default /tmp). "
                         "Pass with no values to turn file writing off.")
    ap.add_argument("--write-sudo", action="store_true",
                    help="run write-allowed commands as `sudo -n` (--install sets this after writing the sudoers file)")
    ap.add_argument("--secrets-file", default=None, metavar="PATH",
                    help="§17.1191 — a KEY=VALUE file (mode 0600) this runner reads. The engine learns only the "
                         "NAMES and writes $NAME into a command; the value is injected as an environment variable "
                         "here, so it never enters the engine, the transcript, the log line or the process table")
    ap.add_argument("--approval-pubkey", default=None, metavar="HEX",
                    help="§17.2324 — the engine's Ed25519 public key; approvals must carry its signature (the "
                         "transport token then mints nothing). The engine's install line passes it.")
    ap.add_argument("--install", action="store_true",
                    help="§17.1147 — as root: copy to --install-dir, make a venv, install deps, write+start the systemd unit, check the port")
    ap.add_argument("--install-dir", default=INSTALL_DIR)
    ap.add_argument("--tls", action="store_true",
                    help="§17.2326 — with --install: generate a self-signed ECDSA certificate and serve HTTPS only "
                         "(TLS 1.2+); the install prints its SHA-256 fingerprint for the engine to pin")
    ap.add_argument("--tls-cert", default=None, metavar="PATH", help="serve HTTPS with this certificate")
    ap.add_argument("--tls-key", default=None, metavar="PATH", help="…and this private key")
    ap.add_argument("--run-as", default=RUNNER_USER,
                    help=f"§17.1171 — the unprivileged system account the service runs as (default {RUNNER_USER}); "
                         "created by --install if missing, and the account any --sudo-allow sudoers rule must name")
    args = ap.parse_args()
    if args.host is None:
        args.host = "0.0.0.0" if args.install else "127.0.0.1"  # noqa: S104 — an installed runner serves the engine host over the LAN (token + TLS)
    # §17.1177 — the systemd unit supplies the token through EnvironmentFile
    # rather than the command line, so it is not in `ps aux`.
    if not args.token:
        # §17.2319 — systemd's credential first (the installed shape), the environment for the detached/legacy one
        args.token = read_credential_token() or os.environ.get("SCAFFOLD_RUNNER_TOKEN") or None
    if args.install:
        return install(args)
    why = refuse_unauthenticated(args.host, args.token, stdio=args.stdio,
                                 allow_no_token=args.allow_no_token)
    if why:
        print(f"FAILED: {why}", file=sys.stderr)
        return 2
    mcp = build_server(args.token, sudo_allow=args.sudo_allow, write_allow=args.write_allow,
                       write_file_allow=args.write_file_allow,
                       write_sudo=args.write_sudo, secrets=load_secrets(getattr(args, "secrets_file", None)),
                       secrets_file=getattr(args, "secrets_file", None),
                       approval_pubkey=getattr(args, "approval_pubkey", None))
    if args.stdio:
        asyncio.run(mcp.run_stdio_async()); return 0
    import contextlib
    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Mount
    # The engine reaches this over a bridge/LAN address, so the SDK's
    # DNS-rebinding Host check (localhost only) must be off; the shared token
    # is the access control.
    from mcp.server.transport_security import TransportSecuritySettings
    sub = mcp.streamable_http_app(
        streamable_http_path="/", host=args.host,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        # a mounted streamable app's session manager is NOT started by Starlette;
        # run it from the parent lifespan (§17.772 gotcha)
        async with mcp.session_manager.run():
            yield
    if args.token:
        async def guard(scope, receive, send):
            if scope["type"] == "http":
                hdrs = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
                # §17.1177 — constant-time: a plain `!=` leaks the shared
                # secret's prefix to a patient caller on the LAN.
                if not hmac.compare_digest(hdrs.get("x-runner-token", ""), args.token):
                    await JSONResponse({"error": "bad token"}, status_code=401)(scope, receive, send); return
            await sub(scope, receive, send)
        app = Starlette(routes=[Mount("/mcp", app=guard)], lifespan=lifespan)
    else:
        app = Starlette(routes=[Mount("/mcp", app=sub)], lifespan=lifespan)
    log.info("local runner listening on %s:%s/mcp/ (%s)", args.host, args.port,
             f"read-only + supervised writes for {len(args.write_allow)} prefix(es)" if args.write_allow else "read-only")
    tls = {}
    if args.tls_cert and args.tls_key:      # §17.2326 — TLS 1.2+ only
        import ssl
        tls = {"ssl_certfile": args.tls_cert, "ssl_keyfile": args.tls_key, "ssl_version": ssl.PROTOCOL_TLS_SERVER,
               "ssl_ciphers": "ECDHE+AESGCM:ECDHE+CHACHA20"}
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", **tls)
    return 0


if __name__ == "__main__":
    sys.exit(main())
