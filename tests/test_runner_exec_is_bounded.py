"""§17.2319 / §17.2323 (review 2026-12-12) — how the host runner RUNS a probe or a block.

Measured before: `proc.communicate()` buffered all output before slicing it (`cat /dev/zero` → gigabytes on the
hypervisor); a timeout killed only /bin/sh (`sleep 377 | cat` left `sleep` running); the child inherited the server's
stdin and its whole environment — SCAFFOLD_RUNNER_TOKEN included, so `printenv` through the read channel handed out
the key approvals derive from. These run the real helper against real processes.
"""
import asyncio
import importlib.util
import os
import pathlib
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _runner():
    spec = importlib.util.spec_from_file_location("local_runner_mcp_exec", ROOT / "scripts" / "local_runner_mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


R = _runner()


def test_output_is_capped_while_it_is_read_and_the_producer_is_stopped():
    t0 = time.monotonic()
    rc, out, truncated, timed_out = asyncio.run(R.run_capped("cat /dev/zero", timeout_s=30, cap=4096))
    assert truncated and not timed_out and len(out) == 4096
    assert time.monotonic() - t0 < 10                      # stopped at the cap, not at the timeout


def test_a_timeout_ends_the_whole_process_group_not_just_the_shell(tmp_path):
    marker = f"sleep {377 + os.getpid() % 100}"
    rc, out, truncated, timed_out = asyncio.run(R.run_capped(f"{marker} | cat", timeout_s=1))
    assert timed_out
    time.sleep(0.5)
    left = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            cmdline = pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode().strip()
        except OSError:
            continue
        if cmdline == marker:
            left.append(pid)
    assert left == [], f"orphaned after the timeout: {left}"


def test_the_child_reads_dev_null_not_the_servers_stdin():
    rc, out, truncated, timed_out = asyncio.run(R.run_capped("cat; echo done", timeout_s=5))
    assert not timed_out and out.decode().strip() == "done"


def test_the_child_never_sees_the_runner_token(monkeypatch):
    monkeypatch.setenv("SCAFFOLD_RUNNER_TOKEN", "tok-should-not-leak")
    monkeypatch.setenv("SOME_SERVICE_SECRET", "also-not")
    env = R.child_env()
    assert "SCAFFOLD_RUNNER_TOKEN" not in env and "SOME_SERVICE_SECRET" not in env and env["PATH"]
    rc, out, _t, _o = asyncio.run(R.run_capped("printenv", timeout_s=5, env=env))
    assert b"tok-should-not-leak" not in out and b"also-not" not in out and rc == 0


def test_timeouts_are_clamped():
    assert R.clamp_timeout(10**6, R.READ_TIMEOUT_MAX_S) == R.READ_TIMEOUT_MAX_S
    assert R.clamp_timeout(0, R.READ_TIMEOUT_MAX_S) == 1
    assert R.clamp_timeout("x", R.SUPERVISED_TIMEOUT_MAX_S) == R.SUPERVISED_TIMEOUT_MAX_S
    assert R.clamp_timeout(20, R.READ_TIMEOUT_MAX_S) == 20


def test_the_tools_use_the_bounded_runner_and_redact_the_token():
    src = (ROOT / "scripts" / "local_runner_mcp.py").read_text(encoding="utf-8")
    body = src[src.index("def build_server("):src.index("    return mcp")]
    assert "create_subprocess_shell" not in body and body.count("run_capped(") == 2
    assert '"__runner_token__": token' in body and "secret_values" in body
    unit = R.unit_text(python="p", script="s", host="0.0.0.0", port=1, token="t")
    assert "MemoryMax=" in unit and "TasksMax=" in unit
