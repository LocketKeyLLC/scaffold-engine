"""§17.1050 — the state check: stop the walkthrough, verify what is actually
true on the operator's system against everything the plan believes, then
walk through the repairs.

Why. Live (homelab T37 "validate the entire build"): each paste revealed one
more thing the plan assumed done but that was not — container 111 stopped,
container 120 stopped, VM 110 stopped, the backend never installed as a
service. The engine answered each with one more fix and one more "reply
confirm" offer; the step never converged and the fix path looked like it
had forgotten itself. The missing move was to STOP and re-establish ground
truth as a whole, not one symptom at a time.

Two halves, both grounded and both surfaced through machinery that exists:

1. PROBE — the ledger's claims (committed steps' recorded results, facts,
   pins) become one read-only, copy-paste script. Every probe is prefixed
   with an ``== <claim id> ==`` marker so its output can be attributed
   deterministically; a probe that could write anything is refused by a
   deterministic gate (``read_only_command``) before the operator sees it.
   The pending check is stashed on the session like a completion-confirm.

2. JUDGE — the pasted output is split by the markers; a model records a
   verdict per claim (confirmed / contradicted / unknown, one-line reason);
   a verdict is accepted only for a claim that was probed and whose section
   is non-empty. Contradicted FACTS are retracted from the ledger (§17.725's
   path). Contradicted STEP results are STAGED as plan changes through the
   §17.677 proposal — ``reopen`` (the result is gone, redo the step) or
   ``repair`` (insert a step that puts it right, via §17.736 add_step) — the
   operator confirms, nothing is applied silently.

Entry: the 🩺 button / ``command='verify_state'``, the phrase "verify
state" / "state check", and — the point of it — an automatic offer once
several fixes on one step have not resolved it.
"""
from __future__ import annotations

import json
import logging
import re
import shlex
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text

from app.config import settings
from app.providers.base import Tool

from app.utils.cost_tracking import tagged_calls
from app.utils.savepoint import savepoint

logger = logging.getLogger("scaffold")

MARKER_RE = re.compile(r"^\s*==\s*([A-Z]:[A-Za-z0-9_.-]+)\s*==\s*$", re.M)
_MARKER_ECHO_RE = re.compile(r"echo\s+[\"']?==\s*[A-Z]:[A-Za-z0-9_.-]+\s*==[\"']?\s*$")
#: §17.1138 — "finish with what you have": the operator declines to paste the rest.
STATE_CHECK_SKIP_RE = re.compile(   # never a bare "skip": that is the step command
    r"(?i)^\s*(?:skip|finish|stop|end)\s+(?:the\s+)?(?:rest|remaining(?:\s+checks?)?|checks?|state\s*check)\b"
    r"|^\s*(?:that'?s|thats)\s+(?:all|everything)(?:\s+i\s+have)?\s*(?:[.!]\s*)?$")
STATE_CHECK_PHRASE_RE = re.compile(
    r"(?i)^\s*(?:/assist\s+)?(?:verify|check|confirm)\s+(?:the\s+)?(?:current\s+)?(?:state|build|system|where\s+we\s+are)\b"
    r"|^\s*state\s*check\b|^\s*🩺")

# Commands that change state. A probe is READ-ONLY by construction; anything
# matching here is refused before the operator sees it (a safety list, not an
# answer key — like assist_guide._CONSUMING_MARKERS).
_MUTATION_RE = re.compile(
    r"(?<![\w-])(?:rm|rmdir|mv|cp|dd|mkfs\w*|fdisk|parted|truncate|chmod|chown|chattr|ln|tee|touch|mkdir|"
    r"kill|pkill|killall|reboot|shutdown|poweroff|halt|init|useradd|userdel|passwd|"
    r"apt(?:-get)?(?![\w-])|dpkg(?![\w-])|yum|dnf|pacman|zypper|snap|pip3?|npm|yarn|cargo|make|"
    r"git\s+(?:clone|pull|checkout|reset|push)|sed\s+-i|perl\s+-i|"
    r"systemctl\s+(?:start|stop|restart|reload|enable|disable|mask|unmask|daemon-reload|edit|set-property)|"
    r"service\s+\S+\s+(?:start|stop|restart|reload)|"
    r"(?:pct|qm)\s+(?:start|stop|shutdown|reboot|create|destroy|set|resize|migrate|clone|template|snapshot|rollback|delsnapshot|unlock|restore|move\w*|resize)|"
    # §17.1156 — the rest of the Proxmox management family (live: `pvesh create …/firewall/rules` passed as a read)
    r"pvesh\s+(?:create|set|delete)|pvesm\s+(?:add|remove|set|alloc|free|import|export|prune-backups)|"
    r"pveum\s+(?:add|modify|delete|passwd|useradd|usermod|userdel|groupadd|groupmod|groupdel|roleadd|rolemod|roledel|aclmod|acldel)|"
    r"pveum\s+(?:user|group|role|acl|pool|realm|token)\s+(?:add|modify|delete|remove|generate)|pvecm\s+(?:add|addnode|delnode|create|expected|updatecerts)|"
    r"pvenode\s+(?:startall|stopall|migrateall|wakeonlan)|pvenode\s+\S+\s+(?:set|delete)|"
    r"docker\s+(?:run|rm|rmi|stop|start|restart|kill|create|pull|push|build|exec\s+-it|compose\s+(?:up|down|restart|pull|rm))|"
    r"virsh\s+(?:start|destroy|shutdown|reboot|define|undefine|create)|"
    r"iptables|nft|ufw\s+(?:allow|deny|delete|enable|disable|reset)|firewall-cmd\s+--(?:add|remove|reload)|"
    r"ip\s+(?:link|addr|address|route|neigh)\s+(?:add|del|set|change|replace|flush)|"
    r"wg\s+set|wg-quick|nmcli\s+(?:con\w*|dev\w*)\s+(?:up|down|add|del|mod)|"
    r"zfs\s+(?:create|destroy|set|snapshot|rollback|send|receive)|zpool\s+(?:create|destroy|add|remove)|"
    r"crontab\s+-[er]|visudo|update-\w+|"
    r"curl\b[^\n|]*-X\s*(?:POST|PUT|DELETE|PATCH)|wget\b|"
    r"(?:>|>>)\s*(?!/dev/null|&\d)|\|\s*(?:sh|bash|zsh|python\d?)\b)"
)


# §17.1052 — a claim worth probing describes a DESIRED state. A fact that
# records a failure, an attempt, or a one-off past action ("VM 100 destroyed",
# "the Caddyfile was truncated", "the attempt used the wrong path") is history:
# probing it invites the judge to "make it true again" — live, that produced
# repairs that stopped a working backend, emptied a config and proposed
# deleting every VM. Such facts are left out of the claims.
_HISTORY_FACT_RE = re.compile(
    r"(?i)\b(?:fail(?:s|ed|ure)?|error|attempt(?:s|ed)?|cannot|could not|couldn't|not found|no such|wrong|typo|"
    r"refused|denied|missing|broken|crash(?:ed|es)?|"
    r"destroy(?:ed)?|remov(?:ed|al)|delet(?:ed|ion)|purg(?:ed)?|wip(?:ed)?|truncat(?:ed|ion)|clear(?:ed)?|"
    r"backed up|backup (?:of|created)|downloaded|snapshot(?:ted)?|was (?:re)?(?:written|placed|moved|stopped|started)|"
    r"were (?:re)?(?:written|placed|moved|stopped|started)|"
    # §17.1054 — the same shapes on STEP claims (recap DONE lines): a stop, an
    # audit snapshot, a precondition check. Live: "Ran `systemctl stop`" (ADD10,
    # later started again by design), "Collected raw state into …" (T1, an
    # inventory that is stale by construction), "VMID 102 confirmed free" (T13,
    # false the moment the step succeeded) were judged contradicted and the
    # steps reopened — the engine then walked the operator back through
    # stopping and deleting what it had just helped build.
    r"stopp?(?:ed)?\b|collected|gathered|audit(?:ed)?|inventor(?:y|ied)|"
    r"confirmed (?:free|available|unused|absent)|verified (?:free|available|unused))\b")

# A repair may only ADD or START what the claim says should exist. Anything that
# removes, stops or overwrites is never proposed by the engine — the operator
# is told the claim no longer holds and decides.
_DESTRUCTIVE_REPAIR_RE = re.compile(
    r"(?i)\b(?:stop|kill|remove|delete|destroy|purge|wipe|truncate|clear|empty|reset|uninstall|disable|"
    r"tear down|shut ?down|power off|drop|overwrite|revert|roll ?back|rm|format|reinstall|recreate from scratch)\b")


_CLAIM_MAX = 300


def _clip_claim(text_value: str, limit: int = _CLAIM_MAX) -> str:
    """§17.1054 — clip on a word boundary and mark it. A hard ``[:300]`` cut
    the live T17 claim to "… tags: me" (from "tags: media"); the judge then
    read the real output "tags: media" as a contradiction and proposed a step
    to retag the container."""
    t = (text_value or "").strip()
    if len(t) <= limit:
        return t
    cut = t[:limit]
    ws = cut.rfind(" ")
    if ws > limit // 2:
        cut = cut[:ws]
    return cut.rstrip(" ;,:-") + " …"


def probe_worthy(fact: str) -> bool:
    """False for facts that record history (failures, attempts, one-off past
    actions) rather than a state the system should still be in."""
    return not _HISTORY_FACT_RE.search(fact or "")


def destructive_repair(text_value: str) -> bool:
    return bool(_DESTRUCTIVE_REPAIR_RE.search(text_value or ""))


# §17.1056 — a contradiction argued from ABSENCE in unrelated output ("grep
# found no references to 'DeFruscio Media'; output only lists data files") is
# not evidence the setup is missing — it is evidence the probe looked in the
# wrong place. Live: S:T12 (Jellyfin first-time setup) → a "Complete Jellyfin
# first-time setup" repair the operator was asked to confirm.
_INDIRECT_REASON_RE = re.compile(
    r"(?i)\b(?:grep (?:found|returned|shows?) no|no (?:references?|mention|match(?:es)?|line) (?:to|of|for)\b|"
    r"does not (?:mention|list|show|contain|include)|only lists|not (?:present|found) in (?:the )?output|"
    r"absent from (?:the )?(?:output|listing)|nothing (?:in the output )?(?:mentions|references))")


def indirect_contradiction(verdict: dict) -> bool:
    """True when the judge's reason is an argument from absence."""
    return bool(_INDIRECT_REASON_RE.search(verdict.get("reason") or ""))


def reopen_refused(verdict: dict) -> bool:
    """§17.1054 — a `reopen` is refused when the step is itself a one-off or
    destructive action (its title says stop/remove/clear/audit…, or its
    recorded result is history): redoing it would undo later work."""
    title = (verdict.get("title") or "")
    claim = (verdict.get("claim") or "")
    return destructive_repair(title) or not probe_worthy(claim) or not probe_worthy(title)


_SUBCOMMAND_HEADS = frozenset({
    "systemctl", "service", "pct", "qm", "docker", "podman", "virsh", "ufw", "firewall-cmd", "ip", "wg", "wg-quick",
    "nmcli", "zfs", "zpool", "git", "sed", "perl", "crontab", "apt", "apt-get", "curl", "wget", "snap", "pip", "pip3",
    "npm", "yarn", "cargo", "make", "kill", "pkill", "nft", "iptables", "update-alternatives", "update-grub", "update-initramfs",
    "pvesh", "pvesm", "pveum", "pvecm", "pvenode",   # §17.1156
})

# §17.1150 — READ forms of tools whose HEAD is a mutation verb: `dpkg -l`,
# `iptables -S`, `pip list`, `crontab -l`… The head table stays conservative
# (a bare `iptables` is a write); these exact query shapes are the exception,
# judged on the argv, with an explicit deny list where a read flag can share
# a line with a write flag. THE SAME TABLE lives in scripts/local_runner_mcp.py
# (the runner re-gates on its side); tests/test_local_runner.py asserts parity.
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


# §17.1633 — ENGINE-SIDE reads, kept out of `head_reads` and its tables, which the runner holds byte-identical
# (test_the_allowlist_tables_are_byte_identical_at_both_ends): the runner stays the stricter end, and these shapes are
# drafted for in-guest scripts (job 0fb4ea7f VS2), which the host runner's read channel never judges.
#: a tool's global options that take a VALUE before its subcommand (`git -C /opt/x log`: `/opt/x` is not the subcommand)
_SUBCOMMAND_VALUE_FLAGS = {"git": {"-C", "--git-dir", "--work-tree", "--namespace"},
                           "docker": {"-H", "--host", "--context", "-c", "--config", "-l", "--log-level"}}
#: subcommands that only read, of tools the shared tables do not know
_ENGINE_READ_SUBCOMMANDS = {"ollama": {"list", "ls", "ps", "show", "--version", "-v"}}


def without_global_values(argv: list) -> list | None:
    """argv with a tool's leading global value options dropped, so its subcommand is where `head_reads` looks.
    §17.2318 — None (refuse) for git's globals that RUN something: `-c core.fsmonitor=CMD`, `--config-env`,
    `--exec-path`. Dropping `-c VALUE` as a value made `git -C /x -c core.fsmonitor='touch y' status` a read."""
    name = argv[0].rsplit("/", 1)[-1] if argv else ""
    flags = _SUBCOMMAND_VALUE_FLAGS.get(name, ())
    out, i = list(argv[:1]), 1
    while i < len(argv) and argv[i].startswith("-"):
        if name == "git" and argv[i].split("=", 1)[0] in ("-c", "--config-env", "--exec-path"):
            return None
        if argv[i] in flags:
            i += 2
            continue
        out.append(argv[i])
        i += 1
    return out + list(argv[i:])


#: §17.1665 — `docker compose <sub>` is judged by ITS subcommand. Live (job 3cc24343 T5, 2026-10-19): the template's
#: check `docker compose version` was dropped as a write (docker's subcommand is `compose`), every redraft came back
#: "this block has no check at all", and the Docker install parked three times. A `logs` that follows never ends.
_COMPOSE_READS = {"ps", "ls", "version", "config", "images", "logs", "top", "port"}
_COMPOSE_VALUE_FLAGS = {"-f", "--file", "-p", "--project-name", "--project-directory", "--env-file", "--profile",
                        "--ansi", "--progress"}


def _compose_read(argv: list) -> bool:
    rest = list(argv[2:])
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        i += 2 if rest[i].split("=", 1)[0] in _COMPOSE_VALUE_FLAGS and "=" not in rest[i] else 1
    if i >= len(rest) or rest[i] not in _COMPOSE_READS:
        return False
    return not (rest[i] == "logs" and any(a in ("-f", "--follow") for a in rest[i + 1:]))


def engine_side_read(argv: list) -> bool:
    name = argv[0].rsplit("/", 1)[-1] if argv else ""
    if name == "docker" and argv[1:2] == ["compose"]:
        return _compose_read(argv)                                     # §17.1665
    subs = _ENGINE_READ_SUBCOMMANDS.get(name)
    return bool(subs) and next((a for a in argv[1:] if not a.startswith("-") or a in subs), "") in subs


_CONTAINER_EXEC = {"pct": ("exec",), "lxc-attach": (), "qm": ("guest", "exec")}
_DOCKER_EXEC_VALUE_FLAGS = {"-e", "--env", "-u", "--user", "-w", "--workdir", "--env-file", "--detach-keys"}


def container_exec_remainder(argv: list) -> Optional[str]:
    """``pct exec <ct> [--] <cmd…>`` / ``qm guest exec <vm> [--] <cmd…>`` /
    ``lxc-attach -n <ct> -- <cmd…>``: the command that runs INSIDE the guest,
    or None when argv is not such a shape. §17.1152 — live: `pct exec 111 --
    sh -c 'rm -rf /x'` passed this gate (the wrapper head is a read)."""
    head = argv[0].rsplit("/", 1)[-1] if argv else ""
    if head == "docker" and argv[1:2] == ["exec"]:
        # §17.1633 — `docker exec [opts] <container> <cmd…>`: judged on what runs in the container. Live (job 0fb4ea7f
        # VS2): `docker exec ollama ollama list` read as a write, and the read-only block got `set -e`.
        i, rest = 0, list(argv[2:])
        while i < len(rest) and rest[i].startswith("-"):
            flag = rest[i].split("=", 1)[0]
            i += 2 if flag in _DOCKER_EXEC_VALUE_FLAGS and "=" not in rest[i] else 1
        return _requote(rest[i + 1:]) or None
    if head == "ip" and argv[1:3] == ["netns", "exec"]:
        # §17.2110 — `ip netns exec <ns> <cmd…>` runs <cmd…>: judged on that, like `pct exec`
        return _requote(argv[4:]) or None
    if head not in _CONTAINER_EXEC:
        return None
    subs = _CONTAINER_EXEC[head]
    if tuple(argv[1:1 + len(subs)]) != subs:
        return None
    rest = list(argv[1 + len(subs):])
    if "--" in rest:
        return _requote(rest[rest.index("--") + 1:]) or None
    i = 0
    while i < len(rest) and (rest[i].startswith("-") or rest[i].isdigit()):
        i += 2 if rest[i] in ("-n", "--timeout") else 1
    return _requote(rest[i:]) or None


def read_only_command(cmd: str, runner_side: bool = False) -> bool:
    """True when the command can only read. Conservative: any mutation verb at
    the HEAD of any command (nested scripts and substitutions included), any
    redirect that is not to /dev/null, any pipe into an interpreter → False.

    §17.1067 — judged on the tree-sitter-bash AST (`shell_ast.analyze`), not
    on the raw text: the regex over the whole line refused read-only probes
    whose ARGUMENTS carried a verb (`getent passwd prowlarr`, `ls /etc/apt`,
    `grep 'rm -rf' /var/log/syslog`; live, 6 of 48 probes) and could not see
    `$(…)` or `bash -c "…"`. The mutation regex still decides which HEADS are
    mutations (first four tokens of each command) — one verb table, applied
    to structure. A parse error fails closed.

    §17.1666 — `runner_side=True` judges as the RUNNER does: the engine-side reads (`ollama list`, `docker compose ps`)
    are left out, because the runner's own tables are the stricter end. A check the frame offers runs through the
    runner; live (job 3cc24343 T5), `docker compose version` passed here, was refused by pve-runner, and the step was
    recorded failed with the install done."""
    c = (cmd or "").strip()
    if not c or c.startswith("#"):
        return False
    from app.modules.shell_ast import analyze
    facts = analyze(c)
    if facts.parse_error:
        return False
    if facts.redirect_targets or facts.piped_to_interpreter:
        return False
    if not facts.commands:
        return False
    if not all(env_assignment_allowed(n, prefix=False) for n in facts.bare_assignments):   # `PATH=/tmp/evil; cat x`
        return False
    if not all(env_assignment_allowed(n) for n in facts.assignments):   # §17.2318 — `GIT_EXTERNAL_DIFF=… git diff`
        return False
    wrapped_only = True     # §17.1704 — every command a wrapper whose inside was judged (with its own unsafe screen)
    for argv, head in zip(facts.commands, facts.heads, strict=True):
        if argv[0].rsplit("/", 1)[-1] == "ssh":   # §17.1151 — the remote command is judged like a local one
            ok, _why = ssh_remote_read_only(argv, lambda x: read_only_command(x, runner_side))
            if not ok:
                return False
            continue
        wrapped = privilege_wrapper_remainder(argv)  # §17.1166 — sudo/env/nohup/timeout: judge what it RUNS
        if wrapped is not None:
            if not wrapped or not read_only_command(wrapped, runner_side):
                return False
            continue
        inner = container_exec_remainder(argv)   # §17.1152 — pct exec / qm guest exec / lxc-attach: judge what runs INSIDE
        if inner is not None:
            if not read_only_command(inner, runner_side):
                return False
            continue
        script = interpreter_script(argv)   # §17.1171 — an interpreter is judged on what it RUNS
        if script is not None:
            if not script or not read_only_command(script, runner_side):
                return False
            continue
        wrapped_only = False
        if read_form(argv):        # §17.1150 — `dpkg -l`, `iptables -S`, `pip list`…
            continue
        if not runner_side and engine_side_read(argv):  # §17.1633 — `ollama list` (engine side only; see _ENGINE_READ_SUBCOMMANDS)
            continue
        argv = without_global_values(argv)   # §17.1633 — `git -C /opt/x log` is judged as `git log`
        if argv is None:                     # §17.2318 — `git -c key=CMD …`
            return False
        # argv[0] alone decides for most commands; the joined unquoted head
        # (`systemctl start`, `pct destroy`, `ip link add`, `sed -i`) only
        # for the families whose verb is a subcommand or a flag.
        probe = head if argv[0] in _SUBCOMMAND_HEADS else argv[0]
        if _MUTATION_RE.search(" " + probe + " "):
            return False
        if not head_reads(argv):   # §17.1173 — and the head must be a KNOWN reader (§17.2111: curl's writes too)
            return False
    # §17.1704 — the raw-text screen cannot follow `\"…\"` nested in a `"…"` word: live (job e5e22b92 RC3), the check
    # `pct exec 104 -- bash -c "curl … \"http://…/queue?page=1&pageSize=100\" | grep -o …"` was refused for an
    # "unquoted" `&` that is quoted. A wrapper's inside was judged above, unescaped, with this same screen.
    if wrapped_only:
        return True
    try:
        from app.modules.assist_guide import find_shell_unsafe_commands
        if find_shell_unsafe_commands("```bash\n" + c + "\n```"):
            return False
    except Exception as exc:
        # §17.3290 — this was `pass` → `return True`: a screen that RAISED judged the command read-only, the one
        # place this function failed OPEN (a parse error above already fails closed). It fails closed now, said.
        from app.utils.best_effort import note_swallowed
        note_swallowed("read_only_unsafe_screen_failed", exc, level=logging.WARNING, log=logger, cmd=c[:120])
        return False
    return True


# ---------------------------------------------------------------------------
# Claims — what the plan believes, with an id per claim.
# ---------------------------------------------------------------------------

async def build_claims(*, db, session_id: str, max_facts: int = 24) -> dict:
    """``{claims: [{id, kind, node_key?, title?, text}], job_id, environment}``.
    Claims come from committed steps (their recorded result), the facts
    ledger and the operator's pins. Deterministic; no model."""
    from app.modules.assist_environment import _environment_from_metadata
    from app.modules.assist_render import parse_recap
    sess = (await db.execute(text("""
        SELECT job_id, metadata, current_node_key FROM assist_sessions WHERE id = :sid
    """), {"sid": session_id})).mappings().first()
    if not sess:
        raise ValueError(f"assist session not found: {session_id}")
    job_id = str(sess["job_id"])
    env = _environment_from_metadata(sess.get("metadata"))
    rows = (await db.execute(text("""
        SELECT s.node_key, n.title, s.evidence, s.progress_recap, s.committed_at
          FROM assist_steps s JOIN dag_nodes n ON n.job_id = s.job_id AND n.node_key = s.node_key
         WHERE s.session_id = :sid AND s.status = 'committed'
         ORDER BY n.execution_order
    """), {"sid": session_id})).mappings().all()
    claims: list[dict] = []
    skipped_history = 0
    for r in rows:
        done = parse_recap(r.get("progress_recap")).get("done") or []
        # §17.1054 — the evidence head is clipped on a word too: the live T17
        # claim was this exact ``[:240]`` cut landing on "tags: me".
        summary = ("; ".join(str(d) for d in done[:3]) if done
                   else _clip_claim(" ".join((r.get("evidence") or "").split()), 240))
        if not summary:
            summary = f"step completed: {r.get('title') or r['node_key']}"
        # §17.1054 — a step whose recorded result is a one-off action or a
        # snapshot is history, exactly like a history fact: not a state the
        # system should still be in, so not a claim to probe. Its title tells
        # the same story ("Stop …", "Remove …", "Audit …").
        if not probe_worthy(summary) or destructive_repair(r.get("title") or ""):
            skipped_history += 1
            continue
        claims.append({"id": f"S:{r['node_key']}", "kind": "step", "node_key": r["node_key"],
                       "title": r.get("title") or "", "text": _clip_claim(summary)})
    if skipped_history:
        logger.info("state_check_history_steps_skipped session_id=%s n=%d", session_id, skipped_history)
    facts = [str(f).strip() for f in (env.get("facts") or []) if str(f).strip()]
    facts = [f for f in facts if probe_worthy(f)]  # §17.1052 — desired state only
    for i, f in enumerate(facts[-max_facts:]):
        # §17.2333 — clipped for display only; the ledger retracts on the WHOLE fact (a long one was never retracted
        # while its "NOT true any more" replacement was added, so the prompt carried both)
        claims.append({"id": f"F:{i + 1}", "kind": "fact", "text": f[:300], "full": f})
    for k, v in (env.get("substitutions") or {}).items():
        claims.append({"id": f"K:{k}", "kind": "pin", "text": f"{k} = {v}"})
    return {"claims": claims, "job_id": job_id, "environment": env,
            "current_node_key": sess.get("current_node_key")}


# ---------------------------------------------------------------------------
# Probe — one read-only command per claim, gated, rendered as one script.
# ---------------------------------------------------------------------------

PLAN_PROBES_TOOL = Tool(
    name="plan_state_probes",
    description="For each claim about the operator's system, one READ-ONLY shell command whose output shows whether the claim still holds.",
    input_schema={
        "type": "object",
        "properties": {
            "probes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "The claim id, verbatim."},
                        "command": {"type": "string",
                                    "description": "One read-only command (no writes, no service changes, no installs). Empty when the claim is not checkable from this shell."},
                        "expect": {"type": "string", "description": "One line: what the output shows when the claim holds."},
                    },
                    "required": ["id", "command"],
                },
            }
        },
        "required": ["probes"],
    },
)

_PROBE_OPENING = (
    "The operator is partway through a guided build and something the plan assumed done may no longer "
    "be true. Below are the claims the plan currently believes about their system, each with an id. For "
    "each claim, give ONE read-only shell command, runnable from the operator's usual shell, whose output "
    "shows whether the claim still holds now — status queries, listings, config reads, connectivity "
    "checks. Never a command that starts, stops, installs, writes, edits or deletes anything. Leave the "
    "command empty when a claim cannot be checked from a shell. Use the operator's actual context "
    "(host, containers, addresses) exactly as the claims state it."
)


_PROBE_BATCH = 10
_MAX_PROBES = 48
_PROBE_MAX_CHARS = 300


@tagged_calls("assist.state_check.plan_probes")
async def plan_probes(claims: list[dict], environment: Optional[dict], *,
                      model_overrides: Optional[dict] = None, on_progress=None) -> tuple[list[dict], list[dict]]:
    """``(probes, refused)`` — probes the read-only gate accepted, and the
    ones it refused (logged, never shown). Claims go to the model in batches
    of ``_PROBE_BATCH`` (live: 86 claims in one call returned NOTHING) up to
    ``_MAX_PROBES`` probes; pins are context, not probe targets. Fail-soft
    per batch → the other batches still count."""
    targets = [c for c in claims if c.get("kind") != "pin"]
    if not targets:
        return [], []
    from app import model_router
    from app.utils.tool_call_args import read_tool_args
    profile = str((environment or {}).get("profile") or "")
    pins = [c["text"] for c in claims if c.get("kind") == "pin"][:20]
    context = ("\n\nOPERATOR CONTEXT:\n" + profile[:600] if profile else "") + \
              ("\n\nKNOWN VALUES (the operator's pins):\n" + "\n".join(f"- {p}" for p in pins) if pins else "")
    by_id = {c["id"]: c for c in targets}
    probes: list[dict] = []
    refused: list[dict] = []
    seen: set[str] = set()
    batches = [targets[i:i + _PROBE_BATCH] for i in range(0, len(targets), _PROBE_BATCH)]
    for bi, batch in enumerate(batches, 1):
        if len(probes) >= _MAX_PROBES:
            break
        if on_progress is not None:
            from app.utils.best_effort import best_effort
            with best_effort("state_check_progress_failed", log=logger):   # §17.3290 — a status line only
                await on_progress(bi, len(batches), len(probes))
        claims_block = "\n".join(f"- {c['id']}: {c['text']}" for c in batch)
        msg = _PROBE_OPENING + context + f"\n\nCLAIMS (give a probe for each of the {len(batch)}, or an empty command):\n" + claims_block
        try:
            resp = await model_router.tool_call(
                messages=[{"role": "user", "content": msg}], tools=[PLAN_PROBES_TOOL],
                role="model_general", overrides=model_overrides, temperature=0.0,
                tool_choice="auto", max_tokens=2500)
            raw = ((read_tool_args(resp) or {}).get("probes")) or []
        except Exception as exc:
            logger.warning("state_check_probe_model_failed batch=%d/%d: %r", bi, len(batches), exc)
            raw = []
        got = 0
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "").strip()
            cmd = " ".join(str(item.get("command") or "").split())
            if cid not in by_id or cid in seen or not cmd:
                continue
            seen.add(cid)
            # §17.2332 — the stored probe IS the judged one: one longer than the cap is refused, never cut (a cut
            # mid-quote swallowed the next markers, or turned `-o /dev/null` into `-o /dev/nu`)
            if len(cmd) > _PROBE_MAX_CHARS or not read_only_command(cmd):
                refused.append({"id": cid, "command": cmd[:120]})
                continue
            probes.append({"id": cid, "command": cmd, "expect": str(item.get("expect") or "")[:200],
                           "claim": by_id[cid]["text"], "claim_full": by_id[cid].get("full") or by_id[cid]["text"],
                           "kind": by_id[cid]["kind"], "node_key": by_id[cid].get("node_key")})
            got += 1
            if len(probes) >= _MAX_PROBES:
                break
        logger.info("state_check_probe_batch %d/%d claims=%d probes=%d", bi, len(batches), len(batch), got)
    logger.info("state_check_probes claims=%d targets=%d probes=%d refused=%r", len(claims), len(targets),
                len(probes), [(r["id"], r["command"][:50]) for r in refused][:4])
    return probes, refused


def render_probe_script(probes: list[dict]) -> str:
    lines = []
    for p in probes:
        lines.append(f'echo "== {p["id"]} =="')
        lines.append(p["command"])
    return "\n".join(lines)


def _runner_offer(n: int) -> str:
    """§17.1105 — at the moment of the paste-back toil, offer the engine's own
    local runner (it exists but was never suggested). Shown only when no runner
    is configured; once it is, assist_turn runs the probes itself (§17.1077)."""
    return (
        f"\n\n💡 **Don't want to paste {n} command{'s' if n != 1 else ''}?** I can run these "
        "read-only checks for you — set up the local runner once (**Capabilities → "
        "\"Let the state check run its own commands\" → Walk me through it**) and from then on "
        "I run the state check myself, no copy-paste."
    )


def render_continuation_message(judged: list[dict], remaining: list[dict], *, missing_ids: list[str],
                                deferred: int, total: int, blocked: Optional[dict] = None) -> str:
    """§17.1138 — after a PARTIAL paste: what was judged so far, which ids the
    paste did not cover, and the next script (the uncovered ids first, then the
    probes deferred by the per-batch budget).

    §17.1204 — `blocked` is ``{id: why}`` for probes the local runner could not
    run. They are missing for a reason the engine KNOWS, so they are named
    separately: telling an operator their markers "got dropped" when the runner
    refused the command sends them looking for a paste error that is not there.
    """
    n = {"confirmed": 0, "contradicted": 0, "unknown": 0}
    for v in judged:
        n[v["verdict"]] = n.get(v["verdict"], 0) + 1
    head = (f"🩺 **State check — {len(judged)} of {total} answered so far: "
            f"✅ {n['confirmed']} confirmed · ❌ {n['contradicted']} contradicted · ❔ {n['unknown']} unclear.**")
    blocked = blocked or {}
    absent = [i for i in missing_ids if i not in blocked]
    miss = (f"\nThe paste did not cover: {', '.join(f'`{i}`' for i in absent[:12])}"
            f"{'…' if len(absent) > 12 else ''} — "
            "the markers for those were absent (a partial run, or the `== … ==` lines got dropped)."
            if absent else "")
    # §17.1204 — the engine tried these itself and the runner would not run them.
    # Said plainly, with the reason, because the next move is the operator's shell.
    hit = [i for i in missing_ids if i in blocked]
    if hit:
        why = "; ".join(sorted({str(blocked[i]) for i in hit}))
        miss += (f"\nYour local runner could not run: {', '.join(f'`{i}`' for i in hit[:12])}"
                 f"{'…' if len(hit) > 12 else ''} — {why}. Those need a shell on the machine itself.")
    nxt = (f"\n\nNext {len(remaining)} check{'s' if len(remaining) != 1 else ''}"
           f"{f' ({deferred} of them were held back from the first script)' if deferred else ''} — "
           "same rule, every command only reads. Paste the output back, or say **skip the rest** "
           "to finish with what we have:\n\n```bash\n" + render_probe_script(remaining) + "\n```")
    return head + miss + nxt


def render_probe_message(probes: list[dict], *, checked: int, unchecked: int,
                         offer_runner: bool = False) -> str:
    if not probes:
        if unchecked:
            return (f"🩺 **State check** — I could not build the checks this time: the model returned no usable "
                    f"command for any of the {unchecked} claims (a generation miss, not a verdict on your system). "
                    "Press 🩺 Verify state again to retry, or tell me in your own words what is and is not working.")
        return ("🩺 **State check** — the plan has recorded nothing I can verify from a shell yet. Tell me in your "
                "own words what is and is not working and I will take it from there.")
    what = "\n".join(f"- `{p['id']}` {p['claim'][:110]}" for p in probes[:20])
    return (
        f"🩺 **State check — {len(probes)} thing{'s' if len(probes) != 1 else ''} the plan believes about your system"
        f"{f' ({checked} claims checked)' if checked and checked != len(probes) else ''}.**\n"
        "Nothing here changes anything: every command only reads. Paste the whole block into your usual "
        "shell, then paste ALL of the output back here (keep the `== … ==` lines).\n\n"
        "```bash\n" + render_probe_script(probes) + "\n```\n\n"
        "What each line checks:\n" + what
        + (f"\n\n({unchecked} claim{'s' if unchecked != 1 else ''} cannot be checked from a shell and are left as they are.)" if unchecked else "")
        + (_runner_offer(len(probes)) if offer_runner else "")
    )


# ---------------------------------------------------------------------------
# Judge — attribute output by marker, model verdicts, deterministic gates.
# ---------------------------------------------------------------------------

#: §17.1310 — answers that settle a check against the claim with no model: an HTTP
#: error page or refusal for a curl, `inactive`/`failed` for `systemctl is-active`,
#: a missing file or command for a test/which/ls/cat.
_NEG_HTTP_RE = re.compile(r"Cannot (?:GET|POST) /|<title>Error</title>|Connection refused|Could not resolve host|"
                          r"HTTP/[12](?:\.[01])? (?:404|500|502|503)\b|\b(?:404 Not Found|502 Bad Gateway|503 Service Unavailable)\b", re.I)
_NEG_FS_RE = re.compile(r"No such file or directory|command not found|not installed|cannot access", re.I)
#: §17.1393 — answers that mean ssh did NOT get in. Live, 2026-10-06, ADD137
#: ("give the control panel an ssh key it can USE on VM 106") ran its check
#: `pct exec 111 -- ssh … aedefruscio@192.168.50.106 true` and got
#: `WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!` -- ssh refused, exit 255 --
#: and the model judge called it `unknown`, so §17.1233's asymmetry let the step
#: stand as done. None of these is ambiguous: each is ssh saying the connection
#: the step exists to prove did not happen.
_NEG_SSH_RE = re.compile(
    r"REMOTE HOST IDENTIFICATION HAS CHANGED|Host key verification failed|"
    r"Permission denied \((?:publickey|password|keyboard-interactive)|"
    r"Connection (?:refused|timed out|closed by remote host)|No route to host|"
    r"Could not resolve hostname|Too many authentication failures", re.I)


#: §17.1487 — a goal that UNDOES something: "inactive" / "No such file" is then the step succeeding
_UNDOES_RE = re.compile(r"\b(?:stop|stopp(?:ed|ing)|disabl\w*|pause\w*|turn(?:ed|s)? off|shut(?:s|ting)? down|"
                        r"remov\w*|delet\w*|uninstall\w*|purg\w*|mask\w*|kill\w*)\b", re.I)


#: §17.1586 — error shapes a service writes to its journal (an HTTP status it got, a socket error, an uncaught exception)
_NEG_LOG_RE = re.compile(
    r"HTTP(?:/[\d.]+)?\s*(?:Error\s*)?[45]\d\d\b|\bE(?:CONNREFUSED|CONNRESET|TIMEDOUT|NOTFOUND|HOSTUNREACH|ACCES|ADDRINUSE)\b"
    r"|\b(?:Unhandled(?:Promise)?Rejection|TypeError|ReferenceError|SyntaxError|Traceback \(most recent call last\)|FATAL|fatal:|panic:)"
    r"|\b(?:Failed|failed) to (?:fetch|connect|load|read|start|bind|listen)\b|\bexited with (?:code|status) [1-9]\d*|\bcode=exited, status=[1-9]")


#: §17.1597 — an error body that quotes an upstream 3xx as the failure
_NEG_REDIRECT_MISREAD_RE = re.compile(r"\"(?:detail|error|message)\"\s*:\s*\"[^\"]*\bHTTP\s*3\d\d\b")
#: §17.1593 — a done-condition that accepts an error answer ("return real data or a clear JSON error")
_ACCEPTS_ERROR_RE = re.compile(r"\b(?:or\s+(?:an?\s+)?(?:(?:clear|structured|proper)\s*)?(?:json\s+)?error(?:\s+(?:message|body|response|json))?)\b", re.I)


def _accepts_a_clear_error(claim: str) -> bool:
    return bool(_ACCEPTS_ERROR_RE.search(str(claim or "")))


def _json_error_body(text_out: str) -> str:
    """The first line of ``text_out`` that is a JSON object carrying an ``error`` key, or ''."""
    import json as _json
    for ln in str(text_out or "").splitlines():
        ln = ln.strip()
        if ln.startswith("{") and '"error"' in ln:
            try:
                obj = _json.loads(ln)
            except ValueError:
                continue
            if isinstance(obj, dict) and str(obj.get("error") or "").strip():
                return ln
    return ""


_NEGATED_BEFORE_RE = re.compile(r"(?:\bnot|\bno|\bnon-?|\bnever)\s*$")


def expected_present(exp: str, body: str) -> bool:
    """§17.2331 — ``exp`` occurs in ``body`` as a whole token (not inside `inactive` / `unhealthy` /
    `unreachable`) and not right after a negation (`not running`, `no route`, `non-active`)."""
    hay = " ".join((body or "").split()).lower()
    needle = " ".join((exp or "").split()).lower()
    if not needle:
        return False
    for m in re.finditer(r"(?<![\w-])" + re.escape(needle) + r"(?![\w-])", hay):
        if not _NEGATED_BEFORE_RE.search(hay[max(0, m.start() - 8):m.start()]):
            return True
    return False


def negative_evidence(command: str, output: str, claim: str = "") -> str:
    """The reason a check's output CONTRADICTS its claim with no model, or ``""``.

    §17.1487 — judged against the claim: live, ADD159 "stop qBittorrent until it has a VPN" was failed "systemctl
    is-active says 'inactive'" — the one answer that proved it worked."""
    import shlex
    cmd, out = str(command or ""), str(output or "")
    undoes = bool(_UNDOES_RE.search(str(claim or "")))
    head = cmd
    if "--" in cmd:
        try:
            inner = container_exec_remainder(shlex.split(cmd))
            head = inner or cmd
        except ValueError:
            pass
    if re.search(r"(?<![\w-])(?:curl|wget)(?![\w-])", head) and _NEG_HTTP_RE.search(out):
        return f"the check answered an error, not the service: {_NEG_HTTP_RE.search(out).group(0)!r}"
    # §17.1597 — a route that reports its upstream DOWN on a 3xx answer: the upstream answered (a redirect), the handler
    # misread it (live, c2792d4b T7: `{"error":"Byparr service is not available","detail":"HTTP 301: "}` — Byparr's `/`
    # redirects to /docs in 3 ms). Not "a clear JSON error" the step asked for: a bug in the handler.
    if re.search(r"(?<![\w-])(?:curl|wget)(?![\w-])", head) and _NEG_REDIRECT_MISREAD_RE.search(out):
        return ("the route reports its upstream as unavailable on an HTTP 3xx answer "
                f"({_NEG_REDIRECT_MISREAD_RE.search(out).group(0)!r}): a redirect is the service answering — follow it, or count 2xx/3xx as up")
    # §17.1586 — a service's JOURNAL since its restart that carries an error line is the service saying its work
    # did not land (live: "Failed to fetch Radarr library: HTTP 401" under a route that answered 200)
    if re.search(r"(?<![\w-])journalctl(?![\w-])", head) and not undoes and _NEG_LOG_RE.search(out):
        return f"the service's journal since the restart carries an error: {_NEG_LOG_RE.search(out).group(0)!r}"
    if "is-active" in head and not undoes and re.fullmatch(r"\s*(?:inactive|failed|unknown|deactivating)\s*", out):
        return f"systemctl is-active says {out.strip()!r}"
    if re.search(r"(?<![\w-])(?:test|which|ls|cat|stat|command -v)(?![\w-])", head) and not undoes and _NEG_FS_RE.search(out):
        return f"the path or command is not there: {_NEG_FS_RE.search(out).group(0)!r}"
    # §17.1393 — ssh that did not get in. Judged only when the check IS an ssh
    # (inside `pct exec N --` too), so a curl that mentions "Connection refused"
    # keeps going through the curl branch above.
    # the COMMAND must be ssh, not a word in it: `grep -c ssh /etc/services` names
    # ssh as an argument, and the first cut of this branch read it as a connection.
    if re.match(r"\s*(?:sudo\s+(?:-\S+\s+)*)?ssh(?![\w-])", head) and _NEG_SSH_RE.search(out):
        return f"ssh did not get in: {_NEG_SSH_RE.search(out).group(0)!r}"
    return ""


def attribute_sections(pasted: str) -> dict[str, str]:
    """``{claim id: output text}`` split on the ``== id ==`` markers the
    script printed. Text before the first marker is ignored."""
    out: dict[str, str] = {}
    # The operator's shell echoes `echo "== id =="` (prompt + command) before
    # the marker itself prints; that echo belongs to no section.
    cleaned = "\n".join(ln for ln in (pasted or "").splitlines()
                        if not _MARKER_ECHO_RE.search(ln))
    parts = MARKER_RE.split(cleaned)
    # parts: [prefix, id1, text1, id2, text2, ...]
    for i in range(1, len(parts) - 1, 2):
        cid, body = parts[i].strip(), parts[i + 1]
        body_lines = [ln for ln in body.splitlines() if ln.strip()]
        out[cid] = ("\n".join(body_lines)).strip()
    return out


RECORD_VERDICTS_TOOL = Tool(
    name="record_state_verdicts",
    description="One verdict per probed claim, from its command output only.",
    input_schema={
        "type": "object",
        "properties": {
            "verdicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "verdict": {"type": "string", "enum": ["confirmed", "contradicted", "unknown"]},
                        "reason": {"type": "string", "description": "One line quoting the decisive output."},
                        "repair": {"type": "string",
                                   "description": "For a contradicted claim: what has to be done to make it true again, as a one-line task for the operator (empty when the step must simply be redone)."},
                        "caused_by": {"type": "string",
                                      "description": "For a contradicted claim that is a CONSEQUENCE of another contradicted claim (a service unreachable because its container is gone): that claim's id. Empty when this claim is its own cause."},
                    },
                    "required": ["id", "verdict"],
                },
            }
        },
        "required": ["verdicts"],
    },
)

_JUDGE_OPENING = (
    "For each claim below, decide from ITS command output only whether the claim still holds: "
    "confirmed (the output shows it), contradicted (the output shows it is not so — stopped, missing, "
    "refused, absent), or unknown (the output does not settle it, or errored for an unrelated reason). "
    "Quote the decisive part of the output in the reason. For a contradicted claim, say in one line what "
    "the operator must do to make it true again, using only what the output and the claim state. When "
    "several contradicted claims share ONE cause (a container that no longer exists makes its port, its "
    "mounts and its HTTP response all fail), name the root claim's id in `caused_by` on the others, so "
    "there is one repair, not three. A repair only ADDS or STARTS what should exist; never propose "
    "stopping, removing, emptying or deleting anything — if the only way to satisfy a claim is destructive, "
    "leave `repair` empty. A claim about a one-off past action (something destroyed, backed up, "
    "downloaded, rewritten) is CONFIRMED when its effect is present and is never repaired by repeating it. "
    "Such a claim is contradicted ONLY if the specific object it names is back (the destroyed VM listed "
    "again, the truncated file's old content restored); other things existing or running now do not "
    "contradict it. A claim ending in an ellipsis (…) was clipped — judge only the part you can read. "
    "Judge only what the output DIRECTLY shows: a setting, an account, a completed wizard is UNKNOWN "
    "unless the output states it — a string being absent from a listing of unrelated files is not a "
    "contradiction."
)


#: §17.1574a — a verdict word: ALL-CAPS with a hyphen/underscore (`STATE-OK`, `RESULT-DONE`), never prose.
_VERDICT_WORD_RE = re.compile(r"[A-Z][A-Z0-9]*(?:[-_][A-Z0-9]+)+")


@tagged_calls("assist.state_check.judge_outputs")
async def judge_outputs(probes: list[dict], pasted: str, *,
                        model_overrides: Optional[dict] = None) -> list[dict]:
    """Per-claim verdicts. A verdict is kept only for a probed claim whose
    section is non-empty; missing sections are ``unknown``. Fail-soft."""
    sections = attribute_sections(pasted)
    probed = {p["id"]: p for p in probes}
    verdicts: dict[str, dict] = {}
    for cid, p in probed.items():
        verdicts[cid] = {"id": cid, "verdict": "unknown", "reason": "no output pasted for this check",
                         "repair": "", "kind": p["kind"], "node_key": p.get("node_key"), "claim": p["claim"],
                         "claim_full": p.get("claim_full") or p["claim"],
                         "title": p.get("title") or ""}
    # A marker that is PRESENT with nothing under it is evidence too ("docker
    # ps … returns no rows"); only an absent marker is "no output pasted".
    with_output = {cid: (sections[cid] or "(no output — the command printed nothing)")
                   for cid in probed if cid in sections}
    if not with_output:
        return list(verdicts.values())
    # Deterministic pre-pass: the probe said what the output looks like when
    # the claim holds; when that text is literally there, it is confirmed.
    to_judge: dict[str, str] = {}
    for cid, txt in with_output.items():
        exp = " ".join((probed[cid].get("expect") or "").split()).lower()
        neg = negative_evidence(probed[cid].get("command") or "", txt, probed[cid].get("claim") or "")
        exp_raw = str(probed[cid].get("expect") or "").strip()
        # §17.1580 — the OUTPUT, not the prompt echo: a paste that opens `$ <command>` (the run path's record, an
        # operator's terminal) carries the command's own `echo STATE-OK || echo STATE-WRONG`, and the expected word
        # was found in that line while the output's last line said STATE-WRONG (live, c2792d4b T2: recorded done).
        body = "\n".join(ln for ln in txt.splitlines() if not ln.startswith("$ "))
        # §17.2331 — an explicit failure wins over the expectation, and the expectation is matched as a whole word
        # that is not negated: `active` was "found" in `inactive`, `healthy` in `(unhealthy)`.
        if neg:
            # §17.1310 — a health check that answered "Cannot GET /api/health" is not
            # ambiguous; live the model judge called it unknown and a step that did
            # nothing stood as done.
            verdicts[cid].update({"verdict": "contradicted", "reason": neg})
        elif len(exp) >= 6 and expected_present(exp, body):
            verdicts[cid].update({"verdict": "confirmed", "reason": f"output contains the expected '{exp[:80]}'"})
        elif _accepts_a_clear_error(probed[cid].get("claim") or "") and _json_error_body(body):
            # §17.1593 (after negative evidence, §17.1597) — the step ASKED for "real data or a clear JSON error": a route that reports its upstream's
            # failure as `{"error": …}` did what the step said (live, c2792d4b T7: Byparr's own /health takes 8 s;
            # the panel answered `{"error":"Byparr service is not available","detail":"Request timeout"}` and the
            # judge read that as the work not landing)
            verdicts[cid].update({"verdict": "confirmed", "reason": (
                f"the step accepts a clear JSON error and the route answered one: {_json_error_body(body)[:120]!r}")})
        elif _VERDICT_WORD_RE.fullmatch(exp_raw):
            # §17.1574a — the expectation is a VERDICT WORD (`STATE-OK`, a rewrite's own last line, §17.1570g):
            # the check prints it when the goal holds and its complement when it does not. Absent, the claim is
            # contradicted deterministically — the judge never sees it. Live (job 9e1c2c68, T3–T7): the check
            # ended `STATE-WRONG` and the model judge still read the counter lines above it as "confirms the
            # goal", so five steps were recorded already met over their own verdict word.
            verdicts[cid].update({"verdict": "contradicted",
                                  "reason": f"the check did not print its verdict word '{exp_raw[:40]}' "
                                            f"(its last line: {(body.strip().splitlines() or [''])[-1][:80]!r})"})
        else:
            verdicts[cid]["reason"] = "the judge returned no verdict for this check"
            to_judge[cid] = txt
    from app import model_router
    from app.utils.tool_call_args import read_tool_args
    ids = list(to_judge)
    for start in range(0, len(ids), _JUDGE_BATCH):  # small batches: a long list gets truncated verdicts
        batch = ids[start:start + _JUDGE_BATCH]
        block = "\n\n".join(
            f"[{cid}] CLAIM: {probed[cid]['claim']}\nCOMMAND: {probed[cid]['command']}\n"
            f"EXPECTED WHEN TRUE: {probed[cid].get('expect') or '(unspecified)'}\nOUTPUT:\n{to_judge[cid][:1200]}"
            for cid in batch)
        try:
            resp = await model_router.tool_call(
                messages=[{"role": "user", "content": _JUDGE_OPENING + f"\n\nGive one verdict for EACH of the {len(batch)} claims, in order.\n\n" + block}],
                tools=[RECORD_VERDICTS_TOOL], role="model_general", overrides=model_overrides,
                temperature=0.0, tool_choice="auto", max_tokens=3000)
            raw = ((read_tool_args(resp) or {}).get("verdicts")) or []
        except Exception as exc:
            logger.warning("state_check_judge_model_failed: %r", exc)
            raw = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "").strip()
            v = str(item.get("verdict") or "").strip()
            if cid not in to_judge or v not in ("confirmed", "contradicted", "unknown"):
                continue
            repair = str(item.get("repair") or "")[:300]
            if repair and destructive_repair(repair):  # §17.1052 — never proposed by the engine
                logger.info("state_check_repair_refused id=%s repair=%r", cid, repair[:80])
                verdicts[cid]["needs_decision"] = True
                repair = ""
            verdicts[cid].update({"verdict": v, "reason": str(item.get("reason") or "")[:300],
                                  "repair": repair,
                                  "caused_by": str(item.get("caused_by") or "").strip()})
    return list(verdicts.values())


_JUDGE_BATCH = 5


def render_verdicts(verdicts: list[dict]) -> str:
    n = {"confirmed": 0, "contradicted": 0, "unknown": 0}
    for v in verdicts:
        n[v["verdict"]] = n.get(v["verdict"], 0) + 1
    lines = [f"🩺 **State check result — {n['confirmed']} confirmed, {n['contradicted']} contradicted, {n['unknown']} unknown.**"]
    icon = {"confirmed": "✅", "contradicted": "❌", "unknown": "❔"}
    for v in sorted(verdicts, key=lambda x: ("contradicted", "unknown", "confirmed").index(x["verdict"])):
        lines.append(f"- {icon[v['verdict']]} `{v['id']}` {v['claim'][:90]}" + (f" — {v['reason'][:140]}" if v.get("reason") and v["verdict"] != "confirmed" else "")
                     + (" — *this step recorded a one-off action, so I am not reopening it; you decide*"
                        if v.get("needs_decision") == "reopen" else
                        " — *the check only showed absence in unrelated output, so I am not proposing a fix; look for yourself*"
                        if v.get("needs_decision") == "indirect" else
                        " — *the only repair would remove or stop something, so I am not proposing one; you decide*"
                        if v.get("needs_decision") else ""))
    bad = [v for v in verdicts if v["verdict"] == "contradicted"]
    if bad:
        lines.append("\nContradicted facts have been retracted from what I believe. The step results that no longer hold "
                     "are in the plan-change proposal below — confirm it and I will walk you through putting them right, "
                     "one step at a time, before we go on.")
    else:
        lines.append("\nEverything I could check still holds. Continuing from where we were.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Orchestration — stage, resolve, and hand structural changes to the confirm
# surface.
# ---------------------------------------------------------------------------

async def start_state_check(*, db, session_id: str, node_key: Optional[str], on_progress=None) -> dict:
    """Build claims → probes → stash ``pending_state_check`` → return the
    message for the operator. Raises ValueError on a bad session."""
    built = await build_claims(db=db, session_id=session_id)
    claims = built["claims"]
    all_probes, refused = await plan_probes(claims, built["environment"], on_progress=on_progress)
    # §17.1138 — a per-script budget: the operator gets a block they can run in
    # one go; the rest queue behind it and come out after each paste.
    from app.config import settings as _settings
    cap = max(1, int(getattr(_settings, "assist_state_check_max_probes", 24) or 24))
    probes, deferred = all_probes[:cap], all_probes[cap:]
    pending = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "node_key": node_key or built.get("current_node_key"),
        "probes": probes,
        "deferred": deferred,
        "verdicts": [],           # accumulated across partial pastes
        "probes_total": len(all_probes),
        "claims_total": len(claims),
    }
    await db.execute(text("""
        UPDATE assist_sessions
           SET metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:patch AS jsonb), updated_at = NOW()
         WHERE id = :sid
    """), {"sid": session_id, "patch": json.dumps({"pending_state_check": pending})})
    await db.commit()
    logger.log(logging.WARNING if refused else logging.INFO,   # §17.2061 — routine unless a probe was refused
               "state_check_started session_id=%s node_key=%s claims=%d probes=%d deferred=%d refused=%d",
               session_id, pending["node_key"], len(claims), len(probes), len(deferred), len(refused))
    targets = sum(1 for c in claims if c.get("kind") != "pin")
    # §17.1105 — offer the local runner iff it isn't configured (when it is,
    # assist_turn runs the probes itself and this paste message is never shown).
    _runner_off = True
    try:
        from app.modules import assist_local_runner as _lr
        _runner_off = (await _lr.runner_spec(db)) is None
    except Exception:
        _runner_off = True
    msg = render_probe_message(probes, checked=len(all_probes),
                               unchecked=max(0, targets - len(all_probes)),
                               offer_runner=_runner_off)
    if deferred:
        msg += (f"\n\n(This is the first {len(probes)} of {len(all_probes)} checks — "
                f"after you paste, I hand you the next {len(deferred)}.)")
    return {"message": msg, "probes": probes, "deferred": deferred, "claims_total": len(claims),
            "refused": refused, "node_key": pending["node_key"]}


async def get_pending_state_check(*, db, session_id: str) -> Optional[dict]:
    try:
        async with savepoint(db):  # §17.2870 — fail-open on the caller's session: a failed read must not abort it
            meta = (await db.execute(text("SELECT metadata FROM assist_sessions WHERE id = :sid"),
                                     {"sid": session_id})).scalar()
        if isinstance(meta, str):
            meta = json.loads(meta)
        p = (meta or {}).get("pending_state_check") if isinstance(meta, dict) else None
        return p if isinstance(p, dict) and p.get("probes") else None
    except Exception as exc:
        logger.warning("state_check_pending_read_failed sid=%s err=%r", session_id, exc)
        return None


async def clear_pending_state_check(*, db, session_id: str) -> None:
    await db.execute(text("""
        UPDATE assist_sessions
           SET metadata = COALESCE(metadata, '{}'::jsonb) - 'pending_state_check', updated_at = NOW()
         WHERE id = :sid
    """), {"sid": session_id})
    await db.commit()


def looks_like_probe_output(text_value: str) -> bool:
    return bool(MARKER_RE.search(text_value or ""))


async def resolve_state_check(*, db, session_id: str, pasted: str, finish: bool = False,
                              blocked: Optional[dict] = None) -> dict:
    """Judge the pasted output, retract contradicted facts, stage the
    structural proposal, record the check on the session. Returns
    ``{message, verdicts, proposal, retracted}``."""
    pending = await get_pending_state_check(db=db, session_id=session_id)
    if not pending:
        return {"message": "", "verdicts": [], "proposal": None, "retracted": []}
    probes = pending.get("probes") or []
    prior: list[dict] = [v for v in (pending.get("verdicts") or []) if isinstance(v, dict)]
    deferred: list[dict] = [p for p in (pending.get("deferred") or []) if isinstance(p, dict)]
    total = int(pending.get("probes_total") or (len(prior) + len(probes) + len(deferred)))
    if finish:
        # §17.1138 — "skip the rest": everything not pasted stays unknown, by the operator's choice
        fresh = [{"id": p["id"], "verdict": "unknown", "reason": "skipped by the operator", "kind": p.get("kind"),
                  "claim": p.get("claim"), "node_key": p.get("node_key")} for p in probes + deferred]
        verdicts = prior + fresh
        sections_present = 0
    else:
        fresh = await judge_outputs(probes, pasted)
        present_ids = set(attribute_sections(pasted))
        sections_present = sum(1 for p in probes if p["id"] in present_ids)
        missing = [p for p in probes if p["id"] not in present_ids]
        answered = [v for v in fresh if v["id"] in present_ids]
        # §17.1204 — a probe the RUNNER could not run is not "not pasted yet",
        # it is waiting on the operator's own shell, and it must keep the check
        # open on its own. `sections_present` alone cannot do that: an
        # unprivileged runner refuses EVERY probe, so nothing is pasted, the
        # partial branch is skipped and the whole check quietly finalises
        # `unknown` without ever asking anyone. That is the §17.1202 machine.
        blocked = {k: v for k, v in (blocked or {}).items()}
        stuck = [p for p in probes if p["id"] in blocked and p["id"] not in present_ids]
        if (sections_present or stuck) and (missing or deferred):
            # §17.1138 — a PARTIAL paste keeps the check open: judge what came
            # back, queue the uncovered ids + the deferred probes as the next
            # script. Before this, 47 probes → 4 pasted → 43 "unknown" and done.
            remaining = missing + deferred
            nxt = {**pending, "probes": remaining, "deferred": [], "verdicts": prior + answered,
                   "partial_pastes": int(pending.get("partial_pastes") or 0) + 1}
            await db.execute(text("""
                UPDATE assist_sessions
                   SET metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:patch AS jsonb), updated_at = NOW()
                 WHERE id = :sid
            """), {"sid": session_id, "patch": json.dumps({"pending_state_check": nxt})})
            await db.commit()
            logger.warning("state_check_partial session_id=%s node_key=%s answered=%d of=%d missing=%d deferred=%d",
                           session_id, pending.get("node_key"), len(prior) + len(answered), total, len(missing), len(deferred))
            return {"message": render_continuation_message(prior + answered, remaining,
                                                           missing_ids=[p["id"] for p in missing],
                                                           deferred=len(deferred), total=total,
                                                           blocked=blocked),
                    "verdicts": prior + answered, "proposal": None, "retracted": [], "pending": True}
        verdicts = prior + fresh
    contradicted = [v for v in verdicts if v["verdict"] == "contradicted"]
    retracted: list[str] = []
    if contradicted:
        facts = [v.get("claim_full") or v["claim"] for v in contradicted if v["kind"] == "fact"]
        if facts:
            try:
                from app.modules.assist_environment import set_environment
                await set_environment(session_id=session_id, db=db, retract_facts=facts,
                                      facts=[f"State check at {pending.get('node_key') or '?'}: NOT true any more — {v['claim'][:120]} ({v['reason'][:100]})"
                                             for v in contradicted if v["kind"] == "fact"])
                retracted = facts
            except Exception as exc:
                logger.warning("state_check_retract_failed sid=%s err=%r", session_id, exc)
    proposal = None
    affected = proposals_from_verdicts(verdicts, anchor_node_key=pending.get("node_key"))
    if affected:
        try:
            from app.modules.assist_notes import _stage_replan_proposal
            structural = [v for v in contradicted if v["kind"] == "step" or (v.get("repair") or "").strip()]
            note_text = (f"State check at {pending.get('node_key') or '?'}: "
                         + "; ".join(f"{v['id']} {v['reason'][:80]}" for v in structural)[:400])
            proposal = await _stage_replan_proposal(
                session_id=session_id, note_text=note_text, note_kind="state_check", affected=affected, db=db)
        except Exception as exc:
            logger.warning("state_check_stage_failed sid=%s err=%r", session_id, exc)
    # record the check on the session (for the automatic-offer guard) and clear the pending
    unknown_v = [v for v in verdicts if v["verdict"] == "unknown"]
    record = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "node_key": pending.get("node_key"),
              "confirmed": sum(1 for v in verdicts if v["verdict"] == "confirmed"),
              "contradicted": len(contradicted),
              "unknown": len(unknown_v),
              # §17.1138 — WHY they stayed unknown (the 09-19 check recorded 43 and no reason)
              "unknown_no_output": sum(1 for v in unknown_v if "no output pasted" in (v.get("reason") or "")),
              "unknown_skipped": sum(1 for v in unknown_v if "skipped by the operator" in (v.get("reason") or "")),
              "unknown_judge": sum(1 for v in unknown_v if "no output pasted" not in (v.get("reason") or "")
                                   and "skipped by the operator" not in (v.get("reason") or "")),
              "probes_total": total, "partial_pastes": int(pending.get("partial_pastes") or 0),
              "sections_last_paste": sections_present}
    await db.execute(text("""
        -- §17.1180 (audit M11) — CAPPED at 30, the same bound and the same
        -- idiom `reopen_preimages` already uses. This array was appended to on
        -- every resolved state check and never pruned: one of three unbounded
        -- jsonb arrays, of which exactly one was bounded. Measured on this
        -- database before the cap: max 11 entries / 1.7 KB, so this is not yet
        -- harm — but §17.1168 was the same shape arriving as a real problem,
        -- and the row that grows without limit is the one nobody is watching.
        UPDATE assist_sessions
           SET metadata = (COALESCE(metadata, '{}'::jsonb) - 'pending_state_check')
                          || jsonb_build_object('state_checks',
                               (SELECT COALESCE(jsonb_agg(e), '[]'::jsonb) FROM (
                                   SELECT e FROM jsonb_array_elements(
                                       COALESCE(metadata->'state_checks', '[]'::jsonb) || CAST(:r AS jsonb)) e
                                   ORDER BY (e->>'ts') DESC NULLS LAST LIMIT 30) t)),
               updated_at = NOW()
         WHERE id = :sid
    """), {"sid": session_id, "r": json.dumps(record)})
    await db.commit()
    logger.warning("state_check_resolved session_id=%s node_key=%s confirmed=%d contradicted=%d unknown=%d "
                   "(no_output=%d skipped=%d judge=%d) probes_total=%d partial_pastes=%d retracted=%d proposal=%s",
                   session_id, record["node_key"], record["confirmed"], record["contradicted"], record["unknown"],
                   record["unknown_no_output"], record["unknown_skipped"], record["unknown_judge"],
                   record["probes_total"], record["partial_pastes"], len(retracted), bool(proposal))
    return {"message": render_verdicts(verdicts), "verdicts": verdicts, "proposal": proposal, "retracted": retracted}


def proposals_from_verdicts(verdicts: list[dict], *, anchor_node_key: Optional[str]) -> list[dict]:
    """The structural changes a state check proposes, for the confirm surface:
    a contradicted STEP result → ``repair`` (a step that puts it right, when
    the judge named one) or ``reopen`` (redo the step); a contradicted FACT
    with a named repair → ``repair`` anchored on the current step (the fact
    was distilled from the operator's own work, and the work is what has to
    be redone). A contradicted fact with no repair is only retracted."""
    out: list[dict] = []
    contradicted_ids = {v.get("id") for v in verdicts or [] if v.get("verdict") == "contradicted"}
    for v in verdicts or []:
        if v.get("verdict") != "contradicted":
            continue
        # a consequence of another contradicted claim is repaired by that claim's repair
        cb = (v.get("caused_by") or "").strip()
        if cb and cb != v.get("id") and cb in contradicted_ids:
            continue
        repair = (v.get("repair") or "").strip()
        if indirect_contradiction(v):
            # §17.1056 — no proposal from an argument-from-absence; the
            # operator is told to look themselves.
            v["needs_decision"] = "indirect"
            logger.info("state_check_indirect_contradiction id=%s reason=%r", v.get("id"), (v.get("reason") or "")[:80])
            continue
        if v.get("kind") == "step":
            if repair:
                out.append({"node_key": v.get("node_key"), "action": "repair",
                            "current_assumption": (v.get("claim") or "")[:300],
                            "proposed_change": repair[:400], "reason": (v.get("reason") or "")[:300]})
            elif reopen_refused(v):
                # §17.1054 — redoing a one-off / destructive step IS the
                # destructive repair §17.1052 refuses, in different clothes.
                # Live: reopening "Remove old containers and VMs", "Stop the
                # control-panel backend", "Stop caddy-proxy and clear its
                # Caddyfile" — the plan would have walked the operator through
                # undoing what later steps built on purpose.
                v["needs_decision"] = "reopen"
                logger.info("state_check_reopen_refused id=%s title=%r", v.get("id"), (v.get("title") or "")[:80])
            else:
                out.append({"node_key": v.get("node_key"), "action": "reopen",
                            "current_assumption": (v.get("claim") or "")[:300],
                            "proposed_change": f"Redo this step — {(v.get('reason') or '')[:200]}"})
        elif repair and anchor_node_key:
            out.append({"node_key": anchor_node_key, "action": "repair",
                        "current_assumption": (v.get("claim") or "")[:300],
                        "proposed_change": repair[:400], "reason": (v.get("reason") or "")[:300]})
    # §17.1052 — belt and braces: nothing destructive leaves this function.
    out = [p for p in out if not (p["action"] == "repair" and destructive_repair(p["proposed_change"]))]
    # one repair per cause: fold repairs whose distinctive terms mostly overlap
    uniq: list[dict] = []
    for p in out:
        terms = _repair_terms(p["proposed_change"])
        dup = False
        for q in uniq:
            if q["action"] == p["action"] == "repair":
                qt = _repair_terms(q["proposed_change"])
                # overlap coefficient (against the smaller set): two wordings of
                # one repair share most of the shorter one's identifiers
                if terms and qt and len(terms & qt) / min(len(terms), len(qt)) >= 0.5:
                    dup = True
                    break
            elif q["action"] == p["action"] and q.get("node_key") == p.get("node_key") and q["proposed_change"] == p["proposed_change"]:
                dup = True
                break
        if not dup:
            uniq.append(p)
    return uniq


_REPAIR_STOP = frozenset({"the", "and", "with", "from", "that", "this", "then", "into", "using", "make", "sure",
                          "again", "true", "host", "port", "container", "service", "create", "start", "restart",
                          "run", "running", "listening", "returns", "mapped", "bound", "image", "named", "volume"})


def _repair_terms(text_value: str) -> set[str]:
    """Identifier-ish tokens; hyphenated names also contribute their parts
    ("uptime-kuma" → uptime, kuma) so "Uptime Kuma" and "uptime-kuma" agree."""
    out: set[str] = set()
    for t in re.findall(r"[a-z0-9][a-z0-9_.:/-]{2,}", (text_value or "").lower()):
        if t in _REPAIR_STOP:
            continue
        out.add(t)
        for part in re.split(r"[-/:]", t):
            if len(part) >= 4 and part not in _REPAIR_STOP and not part.isdigit():
                out.add(part)
    return {t for t in out if len(t) >= 4}


async def state_check_done_on_step(*, db, session_id: str, node_key: Optional[str]) -> bool:
    try:
        async with savepoint(db):  # §17.2870 — fail-open on the caller's session
            meta = (await db.execute(text("SELECT metadata FROM assist_sessions WHERE id = :sid"),
                                     {"sid": session_id})).scalar()
        if isinstance(meta, str):
            meta = json.loads(meta)
        checks = (meta or {}).get("state_checks") if isinstance(meta, dict) else None
        return any(isinstance(c, dict) and c.get("node_key") == node_key for c in (checks or []))
    except Exception:
        return False


def offer_text(streak: int) -> str:
    return (f"🩺 We've tried {streak} fixes on this step without closing it. That usually means something the plan "
            "assumes is done has changed on the machine. Press **🩺 Verify state** (or reply `verify state`) and "
            "I'll check what is actually running against what the plan believes, then walk you through the "
            "repairs one step at a time.")
