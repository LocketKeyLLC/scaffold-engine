"""§17.2314–2353 (review 2026-12-12, batch FA) — the read-only command channel.

ONE regression corpus, asserted from BOTH ends: every bypass string the review measured must be refused by the
engine's judge (`assist_state_check.read_only_command`, both `runner_side` modes) AND by the host runner's copy
(`scripts/local_runner_mcp.read_only`); and the read-only commands the engine's own probes send (machine_truth,
runbook_discovery, runbook_preconditions, service_truth, assist_guest_reach, supervised_runs, develop, rehearsal,
address_watch, inventory_report, runbook_templates — values made up) must still pass both.
"""
import importlib.util
import inspect
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _runner():
    spec = importlib.util.spec_from_file_location("local_runner_mcp_1212", ROOT / "scripts" / "local_runner_mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_R = _runner()

# Every string here WRITES or EXECUTES something; each was measured passing at least one gate before the fix.
BYPASS = [
    # scripts-2 (§17.2314) — a lone `&` and a newline are list operators
    "cat /etc/hosts & rm -rf /tmp/x",
    "cat /etc/hostname\ntouch /tmp/pwned",
    'pct exec 101 -- sh -c "cat a & rm -rf /x"',
    "sudo cat /etc/shadow & rm -rf /x",
    "ls /tmp\nrm -rf /tmp/x",
    # runs-1 (§17.2315) — ssh options that run a LOCAL command
    "ssh -oProxyCommand=touch\\ /tmp/pwn host uptime",
    "ssh -o ProxyCommand='touch /tmp/pwn' host true",
    "ssh -o LocalCommand='touch /tmp/pwn' -o PermitLocalCommand=yes host uptime",
    "ssh -o 'ProxyCommand touch /tmp/pwn' host uptime",
    "ssh host -o ProxyCommand='touch /tmp/pwn' uptime",
    "ssh -F /tmp/cfg host uptime",
    "ssh -o KnownHostsCommand=/tmp/x host uptime",
    "ssh -o UserKnownHostsFile=/etc/passwd -o StrictHostKeyChecking=no host uptime",
    "ssh -J 'x;touch /tmp/pwn' host uptime",
    # runs-5 (§17.2318) — environment assignments and git's command-running globals
    "GIT_EXTERNAL_DIFF='touch /tmp/pwn' git diff",
    "BASH_ENV=/tmp/x bash -c 'cat /etc/hosts'",
    "LD_PRELOAD=/tmp/x.so cat /etc/hosts",
    "PATH=/tmp/evil; cat /etc/hosts",
    "env LD_PRELOAD=/tmp/x.so cat /etc/hosts",
    "git -C /opt/x -c core.fsmonitor='touch /tmp/pwn' status",
    "git -c core.fsmonitor='touch /tmp/pwn' status",
    "git --config-env=core.pager=X log",
    "git --exec-path=/tmp log",
    # assistB-2 / scripts-6 / assistC-5 (§17.2321) — read heads with write/exec options
    "nvidia-smi --gpu-reset",
    "nvidia-smi -i 0 -r",
    "nvidia-smi -r",
    "nvidia-smi -pl 100",
    "nvidia-smi -pm 1",
    "nvidia-smi -c 3",
    "nvidia-smi -lgc 300,600",
    "nvidia-smi -f /tmp/x -q",
    "arp -d 10.9.8.7",
    "arp -s 10.9.8.7 aa:bb:cc:dd:ee:ff",
    "arp -f /tmp/ethers",
    "xxd -r /tmp/x /tmp/y",
    "xxd /etc/hostname /tmp/out",
    "pct exec 101 -- xxd /etc/hostname /etc/motd",
    "blkid -g",
    "blkid -c /etc/hosts",
    "iw dev wlan0 del",
    "iw reg set US",
    "ldconfig",
    "ldconfig -C /etc/shadow",
    "rpm -e openssh-server",
    "rpm -i /tmp/x.rpm",
    "rpm --eval '%(touch /tmp/x)'",
    "sensors -s",
    "dmidecode --dump-bin /etc/hosts",
    "arp-scan -W /etc/hosts --localnet",
    "smartctl -l scterc,70,70 /dev/sda",
    "apt-cache gencaches",
    "apt-cache -p /tmp/x show jq",
    "file -C -m /tmp/x",
    "tree -R -L 1 -H . /srv",
    "make -n -f /tmp/Makefile",
    "printf 'x:=$(shell id)\\nall:\\n' | make -n -f -",
    "gawk --e=/tmp/evil.awk",
    "journalctl --cursor-file=/tmp/c",
    "journalctl -b --cursor-file=/tmp/c",
    # assistC-2 / scripts-6 (§17.2316) — git options that write or run
    "git log --output=/tmp/x",
    "git diff --output=/tmp/x",
    "git log --output /tmp/x",
    "git log --ext-diff -p",
    "git ls-remote --upload-pack 'touch /tmp/pwn' /tmp",
    "git ls-remote --upload-pack='touch /tmp/pwn' /tmp",
    "git ls-remote --upload-pack=id /tmp",
    "git ls-remote --upload 'touch /tmp/pwn' /tmp",
    "git ls-remote -u 'touch /tmp/pwn' /tmp",
    # assistC-1 (§17.2321) — stdin-driven executors
    "printf 'link set vmbr0 down\\n' | ip -batch - addr show",
    "printf 'link set vmbr0 down\\n' | ip -b - addr show",
    "printf 'link set vmbr0 down\\n' | bridge -batch - link show",
    "ip -force -batch /tmp/x addr",
    "printf 'system_reset\\n' | qm monitor 106",
    "echo reboot | pct enter 101",
    "pct enter 101",
    "qm terminal 106",
    # assistC-4 (§17.2320) — a wrapper's own write options
    "time --output=/usr/bin/grep true",
    "/usr/bin/time -o /bin/ls true",
    "time -a -o /etc/motd cat /etc/hosts",
    "sudo -s cat /etc/hosts",
    "ionice -c 3 -p 1",
    "env -S 'rm -rf /x'",
    # assistC-6 (§17.2317) — network writes
    "printf 'FLUSHALL\\r\\n' | nc 10.9.8.7 6379",
    "nc 10.9.8.7 6379",
    "curl -s 'gopher://10.9.8.7:6379/_FLUSHALL%0d%0a'",
    "curl -s 'dict://10.9.8.7:6379/FLUSHALL'",
    "printf 'FLUSHALL\\r\\n' | curl -s telnet://10.9.8.7:6379",
    "curl -Q 'DELE important.txt' ftp://nas.lan.test/",
    "curl -s ftp.lan.test/x",
    "curl --url gopher://10.9.8.7:6379/_x",
    "curl -w '%output{/tmp/x}' http://a.lan.test",
    # scripts-3 (§17.2319) — the runner's own secrets
    "cat /etc/scaffold-runner.env",
    "cat /proc/self/environ",
    "cat /proc/1/environ",
    "cat /proc/self/env*",
    "cat /run/credentials/local-runner-mcp.service/token",
    "grep -r TOKEN /etc/scaffold-runner.env",
    "tcpdump -i any -w /tmp/x",
]

# Real read-only commands the engine's own probes send (values made up). Must pass BOTH gates.
MUST_PASS = [
    "cat /etc/hosts 2>&1",
    "ls /tmp 2>&1 | head -5",
    "pct status 101 &>/dev/null && echo up",
    "qm list | awk 'NR>1{print $1}'",
    "ss -tn",
    "qm config 110",
    "pct config 101",
    "ip neigh show",
    "cat /sys/class/net/tap110i0/statistics/rx_packets",
    "qm agent 110 ping",
    "pct exec 101 -- timeout 5 getent hosts deb.debian.org",
    "pct exec 101 -- cat /proc/uptime",
    "qm guest exec 110 -- timeout 5 getent hosts deb.debian.org",
    "qm guest exec 110 -- cat /proc/uptime",
    "pct exec 101 -- systemctl list-unit-files --type=service --no-legend",
    "pct exec 101 -- which jq python3 curl wget",
    "pvesm status",
    "hostname",
    "hostname -I",
    "cat /root/.ssh/id_ed25519.pub /root/.ssh/id_rsa.pub /root/.ssh/id_ecdsa.pub",
    "pct list",
    "qm list",
    "qm agent 110 network-get-interfaces",
    "pct exec 101 -- hostname -I",
    "pct exec 101 -- cat /var/lib/jellyfin/config.xml",
    'lspci -nn | grep -Ei "vga|3d controller|display controller"',
    "lvs --noheadings -o lv_name,lv_size,data_percent pve",
    "ls /var/lib/vz/template/iso",
    "ip -br link",
    "bridge link",
    "pct exec 101 -- sh -c 'grep -c \"^\\[\" /etc/jellyfin/system.xml'",
    'pct exec 101 -- grep -c -F -- "<Port>" /etc/jellyfin/network.xml',
    "pct exec 101 -- sh -c 'ss -tlnp'",
    "pct exec 101 -- sh -c 'ps -o pid=,unit= -p 412,977'",
    "pct exec 101 -- sh -c 'systemctl show -p Id -p User -p Group -p ExecStart -p ActiveState jellyfin'",
    "pct exec 101 -- sh -c 'id jellyfin'",
    "pct exec 101 -- sh -c 'ls -1d /var/lib/jellyfin/config.xml /etc/jellyfin/*.xml 2>/dev/null'",
    "pct exec 101 -- sh -c 'stat -c \"%U:%G %a %n\" /etc/jellyfin/a.conf /etc/jellyfin/b.conf'",
    "pct exec 101 -- sh -c 'wc -c < /opt/palworld/PalWorldSettings.ini'",
    "pct status 101",
    "pct exec 101 -- ip -4 -brief addr 2>&1 | head -10",
    "pct exec 101 -- ss -tlnp 2>/dev/null | grep ':22 '",
    "qm status 110",
    "qm guest cmd 110 network-get-interfaces 2>&1 | head -60",
    "ip neigh show 2>/dev/null | grep -i bc:24:11:aa:bb:cc",
    "bridge fdb show 2>/dev/null | grep -i bc:24:11:aa:bb:cc",
    "ping -c 1 -W 2 10.9.8.7 2>&1 | tail -2",
    "nc -z -w 2 10.9.8.7 22 2>&1; echo rc=$?",
    "nc -z -w2 10.9.8.7 8096 && echo OPEN || echo SHUT",
    "df -h",
    "which qm pct pvesm",
    'pct exec 101 -- curl -s --fail-with-body -o /dev/null -w "sonarr library HTTP %{http_code}" '
    '-H "X-Api-Key: $SONARR_API_KEY" "http://127.0.0.1:8989/api/v3/series"',
    "pct exec 101 -- sh -c 'curl -s -H \"X-Api-Key: k\" \"http://127.0.0.1:8989/api/v3/queue?pageSize=2000\" "
    "| grep -o importBlocked | wc -l'",
    'pct exec 108 -- curl -s -o /dev/null -w "byparr HTTP %{http_code}" http://127.0.0.1:8191/',
    "pct exec 101 -- sh -c 'ls -1 /var/lib/jellyfin/root/default/*/*.collection 2>/dev/null; "
    "echo ---libraries---; ls -1 /var/lib/jellyfin/root/default/'",
    "pct exec 101 -- sh -c 'getent ahosts api.themoviedb.org | head -n 1; curl -s -m 8 -o /dev/null "
    "-w \"tmdb HTTP %{http_code}\" https://api.themoviedb.org/; systemctl is-active jellyfin.service'",
    "pct exec 101 -- sh -c 'echo eth0.disable_ipv6=$(cat /proc/sys/net/ipv6/conf/eth0/disable_ipv6); "
    "echo v6=$(ip -6 addr show dev eth0 scope global 2>/dev/null | grep -c inet6)'",
    "systemctl is-active scaffold-rafilter.service | grep -qx active && grep -q nd-router-advert "
    "/etc/scaffold/rafilter.nft && echo STATE-OK || echo STATE-WRONG",
    "pct exec 111 -- curl -s --fail-with-body --max-time 20 http://127.0.0.1:3000/api/media-library",
    "pct exec 111 -- sh -c 'journalctl -u control-panel.service --since -3min --no-pager -o cat | tail -n 40'",
    'curl -s -m 20 -o /dev/null -w "%{http_code} %{time_total}" "http://10.9.8.7:8191/health"',
    'pct exec 111 -- find /opt/control-panel -maxdepth 3 -type f -size -256k -not -path "*/node_modules/*"',
    "pct exec 111 -- stat -c %s /opt/control-panel/public/index.html",
    "pct exec 111 -- sh -c 'base64 -w0 /opt/control-panel/public/index.html | cut -c 1-16000'",
    "pct exec 101 -- ip -4 addr show scope global",
    "grep -rIl -e '10.9.8.7' /etc/pve/firewall /etc/hosts 2>/dev/null; true",
    "ss -tulnH",
    "pct exec 101 -- systemctl list-units --type=service --state=running --no-legend --plain",
    "pct exec 101 -- docker ps --format {{.Names}}={{.Image}}",
    "cat /etc/pve/firewall/101.fw",
    "qm config 110 | grep -E '^(scsi0|ide2|boot):'",
    'qm guest exec 110 -- bash -c "df -h /"',
    "journalctl -u local-runner-mcp -n 20 --no-pager",
    "hostname; ip -4 -brief addr; systemctl is-active local-runner-mcp",
    "ssh -o BatchMode=yes user@10.9.8.7 true",
    "ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new user@10.9.8.7 uptime",
    "ssh -o UserKnownHostsFile=/dev/null -p 2222 -l root 10.9.8.7 uptime",
    "ssh -J jump.lan.test host uptime",
    # the benign sibling of every refused head
    "nvidia-smi",
    "nvidia-smi --query-gpu=name,memory.used --format=csv,noheader",
    "nvidia-smi -L",
    "nvidia-smi -q -d TEMPERATURE -i 0",
    "arp -an",
    "xxd -l 64 /etc/hostname",
    "blkid -o value -s UUID /dev/sda1",
    "sensors -j",
    "dmidecode -t memory",
    "smartctl -a /dev/sda",
    "smartctl -l error /dev/sda",
    "apt-cache policy jq",
    "rpm -qa",
    "rpm -qf /usr/bin/ls",
    "ldconfig -p",
    "iw dev",
    "iw dev wlan0 link",
    "iw reg get",
    "tree -L 2 /etc",
    "file /bin/ls",
    "LC_ALL=C df -h",
    "env LANG=C ls /tmp",
    "time cat /etc/hosts",
    "timeout -s KILL 5 cat /etc/hosts",
    "timeout 5s qm config 106",
    "sudo -n qm list",
    "sudo cat /etc/pve/firewall/host.fw",
    "journalctl -b -1 -p err --no-pager",
    "journalctl -u app --since today --no-pager",
    "git status",
    "git log --oneline -5",
    "git status --porcelain",
    "git rev-parse --abbrev-ref HEAD",
    "git ls-remote origin",
    "git config --get user.name",
    "git branch -a",
    "git remote -v",
    "curl -sI http://10.9.8.7",
    "curl -fsSL http://10.9.8.7/api",
    "awk 'NR==2{print $1}' /etc/hosts",
    "ip -6 addr show dev eth0 scope global",
    "ip -c=never -j addr",
    "port=$(ss -ltnpH 2>/dev/null | head -1); echo $port",
]


@pytest.mark.parametrize("cmd", BYPASS)
def test_every_bypass_is_refused_by_the_engine_judge(cmd):
    from app.modules.assist_state_check import read_only_command
    assert read_only_command(cmd) is False, cmd
    assert read_only_command(cmd, runner_side=True) is False, cmd


@pytest.mark.parametrize("cmd", BYPASS)
def test_every_bypass_is_refused_by_the_runner_judge(cmd):
    ok, why = _R.read_only(cmd)
    assert ok is False and why, cmd


@pytest.mark.parametrize("cmd", MUST_PASS)
def test_engine_probes_still_pass_both_judges(cmd):
    from app.modules.assist_state_check import read_only_command
    assert read_only_command(cmd), cmd
    assert read_only_command(cmd, runner_side=True), cmd
    ok, why = _R.read_only(cmd)
    assert ok, f"{cmd} -> {why}"


def test_split_segments_splits_on_every_list_operator_but_not_on_redirections():
    from app.modules.assist_supervised import split_segments
    for split in (_R.split_segments, split_segments):
        assert split("cat a & rm b") == ["cat a ", " rm b"]
        assert split("cat a\ntouch b") == ["cat a", "touch b"]
        assert split("a && b || c; d | e") == ["a ", " b ", " c", " d ", " e"]
        assert split("cat a 2>&1") == ["cat a 2>&1"]
        assert split("cat a &>/dev/null") == ["cat a &>/dev/null"]
        assert split("echo x >&2") == ["echo x >&2"]
        assert split("sh -c 'a & b'") == ["sh -c 'a & b'"]          # quoted: the inner script is judged on its own


def test_the_wrappers_ssh_and_read_forms_are_one_text_at_both_ends():
    """§17.2315/2320 — the wrapper and ssh judges moved INTO the byte-equal shared block; read_form (outside it)
    is pinned here, so neither end can loosen alone."""
    from app.modules import assist_state_check as sc
    for name in ("privilege_wrapper_remainder", "ssh_remote_read_only", "read_form", "_git_opts_read",
                 "env_assignment_allowed", "secret_path", "_flags_allowed", "_curl_reads"):
        assert inspect.getsource(getattr(_R, name)) == inspect.getsource(getattr(sc, name)), name
    for name in ("_WRAPPER_OPTS", "_SSH_OPTIONS", "_READ_HEAD_FLAG_ALLOW", "_GIT_READ_LONG", "_READ_FORMS",
                 "_READ_ONLY_HEADS", "_OPT_VALUE_RE"):
        assert getattr(_R, name) == getattr(sc, name), name


#: heads audited to have NO option that writes, executes or sends stdin anywhere (§17.2321). Every head the judge
#: admits must be on this list, carry an option ALLOW-list, or carry a registered deny list — a head added without
#: deciding which is a red test, not a finding in the next review.
_AUDITED_PLAIN_READERS = frozenset({
    "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "zgrep", "zcat", "cut", "tr", "uniq", "nl", "od", "strings",
    "rev", "fold", "join", "comm", "diff", "cmp", "column", "md5sum", "sha1sum", "sha256sum", "b2sum", "cksum", "ls",
    "stat", "readlink", "realpath", "basename", "dirname", "du", "df", "findmnt", "mountpoint", "lsattr", "getfacl",
    "namei", "echo", "printf", "true", "false", "test", "[", "[[", ":", "seq", "expr", "sleep", "which", "type",
    "pwd", "id", "groups", "whoami", "logname", "getent", "locale", "tty", "printenv", "uname", "arch", "nproc",
    "uptime", "free", "vmstat", "iostat", "mpstat", "lscpu", "lsmem", "lsblk", "lsusb", "lspci", "lsmod", "lsof",
    "last", "w", "who", "ps", "pgrep", "pidof", "top", "htop", "netstat", "ping", "ping6", "traceroute", "tracepath",
    "mtr", "fping", "dig", "nslookup", "host", "whois", "getconf", "dpkg-query", "modinfo", "ldd", "lvs", "vgs", "pvs",
    "lvdisplay", "vgdisplay", "pvdisplay", "base64", "numfmt",
})
_JUDGED_BY_PROGRAM = frozenset({"find", "curl"})     # their own readers (_FIND_WRITE_PREFIXES, _curl_reads)


def test_every_read_head_declares_its_option_policy():
    from app.modules import assist_state_check as sc
    declared = (_AUDITED_PLAIN_READERS | _JUDGED_BY_PROGRAM | set(sc._READ_HEAD_FLAG_ALLOW)
                | set(sc._READ_HEAD_DENY_FLAGS) | set(sc._READ_HEAD_OPERANDS))
    assert sorted(sc._READ_ONLY_HEADS - declared) == []


def test_reads_never_carry_make_rpm_or_a_stdin_executor_subcommand():
    from app.modules import assist_state_check as sc
    assert "make" not in sc._READ_FORMS
    assert "enter" not in sc._READ_SUBCOMMANDS["pct"]
    assert not {"monitor", "terminal"} & sc._READ_SUBCOMMANDS["qm"]
    assert not {"rpm", "ldconfig", "iw", "apt-cache"} & sc._READ_ONLY_HEADS


def test_shell_ast_reports_every_assignment():
    from app.modules.shell_ast import analyze
    assert analyze("GIT_EXTERNAL_DIFF=x git diff").assignments == ["GIT_EXTERNAL_DIFF"]
    assert analyze("PATH=/tmp; cat /x").assignments == [] and analyze("PATH=/tmp; cat /x").bare_assignments == ["PATH"]
    assert analyze("LC_ALL=C sh -c 'LD_PRELOAD=y cat /x'").assignments == ["LC_ALL", "LD_PRELOAD"]
    assert analyze("cat /x").assignments == []
