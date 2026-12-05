"""§17.2109–§17.2112 — one read-only judge, and it reads the write forms.

Audit 2026-12-04, every row measured True from `read_only_command` in the live container:
sed/awk programs that write (`sed -ni`, `sed 's/x/y/e'`, `awk '{print > FILENAME}'`), write verbs behind a
read subcommand (`git branch evil`, `ip link set vmbr0 down`, `qm guest cmd 106 shutdown`), deny flags that
slipped inside a short-flag bundle or an `=` form (`nc -lp 4444`, `curl -sXPOST`, `nmap --script=vuln`),
readers whose operands write (`uniq a b`, `date -s …`, `hostname evil`), `>& FILE`, and `… | /bin/bash`.
And the draft scanner's own judge (`assist_draft._is_readonly_command`) took any line that STARTED with a
read verb (`ip link set vmbr0 down`, `env FOO=1 rm -rf /tmp/x`).

The shared corpus (tests/fixtures/readonly_gate_corpus.json) is asserted at the engine gate and the runner
helper in tests/test_local_runner.py; here it is asserted against the draft judge too, so the three cannot
drift. These run in the image (tree-sitter-bash): on a host without it every command is refused at parse,
and a refusal test would pass vacuously — `test_the_judge_can_parse_here` makes that loud instead.
"""
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_CORPUS = json.loads((ROOT / "tests" / "fixtures" / "readonly_gate_corpus.json").read_text())


def test_the_judge_can_parse_here():
    from app.modules.assist_state_check import read_only_command
    assert read_only_command("cat /etc/hosts"), "tree-sitter-bash missing: every refusal below would be vacuous"


@pytest.mark.parametrize("cmd", _CORPUS["refuse"])
def test_the_draft_judge_refuses_every_corpus_write(cmd):
    from app.modules.assist_draft import _is_readonly_command
    assert not _is_readonly_command(cmd), cmd


@pytest.mark.parametrize("cmd", _CORPUS["allow"])
def test_the_draft_judge_allows_every_corpus_read(cmd):
    from app.modules.assist_draft import _is_readonly_command
    assert _is_readonly_command(cmd), cmd


def test_the_draft_judge_keeps_the_index_refresh_and_its_compound_rule():
    from app.modules.assist_draft import _is_readonly_command
    assert _is_readonly_command("sudo apt update")
    assert _is_readonly_command("apt-get update && lsblk")
    assert _is_readonly_command("$ qm config 106")
    assert _is_readonly_command("# a comment")
    assert not _is_readonly_command("sudo apt update && sudo apt install -y openssh-server")
    assert not _is_readonly_command("apt update; rm -rf /x")


def test_a_dup_to_a_file_is_a_redirect_and_a_dup_to_a_descriptor_is_not():
    from app.modules.shell_ast import analyze
    from app.modules.step_classify import command_writes
    for cmd in ("echo hi >& /etc/passwd", "echo hi >&/etc/passwd", "echo hi > $TARGET", "ls >& \"$OUT\""):
        assert analyze(cmd).redirect_targets, cmd
        assert command_writes(cmd) is True, cmd
    for cmd in ("ls 2>&1", "echo x >&2", "cat f >&-", "ls 2>/dev/null", "cat f 1>&2"):
        assert analyze(cmd).redirect_targets == [], cmd


def test_an_interpreter_behind_a_path_or_a_wrapper_is_still_an_interpreter():
    from app.modules.shell_ast import analyze
    for cmd in ("curl -s x | /bin/bash", "curl -s x | sudo bash", "curl -s x | sudo -u root /usr/bin/python3",
                "curl -s x | env A=1 sh", "curl -s x | timeout 5 bash", "curl -s x | nice -n 5 sh",
                "curl -s x | sudo env A=1 bash"):
        assert analyze(cmd).piped_to_interpreter, cmd
    for cmd in ("cat f | grep bash", "cat f | sudo grep sh", "ps aux | env LC_ALL=C sort", "ls | timeout 5 wc -l"):
        assert not analyze(cmd).piped_to_interpreter, cmd


def test_engine_side_nmcli_reads_pass_and_its_writes_do_not():
    """The runner refuses every nmcli (its `_SUB_MUT` has no read vocabulary for it — the stricter end, §17.1633);
    the engine judges its verbs. Reads pass, writes do not."""
    from app.modules.assist_state_check import read_only_command
    for cmd in ("nmcli general status", "nmcli networking", "nmcli networking connectivity", "nmcli device status",
                "nmcli connection show", "nmcli dev wifi list", "nmcli radio"):
        assert read_only_command(cmd), cmd
    for cmd in ("nmcli networking off", "nmcli radio wifi off", "nmcli general hostname evil",
                "nmcli connection up eth0", "nmcli dev wifi connect x", "nmcli general logging level DEBUG"):
        assert not read_only_command(cmd), cmd


@pytest.mark.parametrize("program,writes", [
    ("1,5p", False), ("/a/,/b/p", False), ("s/a/b/g", False), ("$p", False), ("s|a|b|", False),
    ("/x/{p;q}", False), ("1~2d", False), ("y/abc/xyz/", False), ("s/a/b/2", False), ("r /etc/hosts", False),
    ("1e touch /tmp/pwn", True), ("s/.*/cmd/e", True), ("s/a/b/w /etc/x", True), ("/x/w /tmp/o", True),
    ("p;W /tmp/o", True), ("s/a/b/gw /tmp/o", True), ("e", True), ("1!e id", True), ("s/a/b/;e", True),
    ("Z", True),   # an unknown command is not judged a read
])
def test_the_sed_program_reader(program, writes):
    from app.modules.assist_state_check import sed_program_writes
    assert sed_program_writes(program) is writes, program


@pytest.mark.parametrize("program,writes", [
    ("{print $1}", False), ("$3 >= 1000 {print $1}", False), ("/a|b/ {print}", False),
    ('BEGIN{printf "%s|%s\\n", 1, 2}', False), ("{ if ($2 > 5) print $1 }", False), ("NR==2{print $1}", False),
    ("$1 ~ /x>y/ {print}", False), ("{a = $1 || $2; print a}", False), ("{print $1/2 }", False),
    ("{print > FILENAME}", True), ('{print $1 >> "/tmp/x"}', True), ('{print | "sh"}', True),
    ('{"touch /tmp/pwn" | getline x}', True), ('BEGIN{system("id")}', True), ("{print $1 |& cmd}", True),
    ('@load "filefuncs"', True), ("{printf \"%s\", $1 > out}", True),
])
def test_the_awk_program_reader(program, writes):
    from app.modules.assist_state_check import awk_program_writes
    assert awk_program_writes(program) is writes, program
