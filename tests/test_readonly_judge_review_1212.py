"""§17.2314–2353 (review 2026-12-12, batch FA) — the read-only command channel.

ONE regression corpus, asserted from BOTH ends: every bypass string the review measured must be refused by the
engine's judge (`assist_state_check.read_only_command`, both `runner_side` modes) AND by the host runner's copy
(`scripts/local_runner_mcp.read_only`); and the read-only commands the engine's own probes send must still pass both.
A row that only one side refuses is a red test: the engine deciding "read" while the runner refuses wastes a round
trip, and the reverse is a hole.
"""
import importlib.util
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
    # scripts-2 — a lone `&` and a newline are list operators
    "cat /etc/hosts & rm -rf /tmp/x",
    "cat /etc/hostname\ntouch /tmp/pwned",
    'pct exec 101 -- sh -c "cat a & rm -rf /x"',
    "sudo cat /etc/shadow & rm -rf /x",
    "ls /tmp\nrm -rf /tmp/x",
]

# Real read-only commands the engine's own probes send (values made up). Must pass BOTH gates.
MUST_PASS = [
    "cat /etc/hosts 2>&1",
    "ls /tmp 2>&1 | head -5",
    "pct status 101 &>/dev/null && echo up",
    "qm list | awk 'NR>1{print $1}'",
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
