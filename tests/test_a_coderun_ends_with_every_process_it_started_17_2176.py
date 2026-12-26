"""§17.2176 — a coderunner run is its own uid, in its own 0700 directory, and ends with EVERY process it started.

A child that calls `setsid()` left the run's process group, so `killpg` missed it: it outlived the run, shared the
server's uid (could signal it, read the next run's files). As root with SETUID/SETGID/CHOWN (the compose service),
each run gets a uid of its own and is ended by killing every process of that uid.

The root half runs where the test runs as root (proved for this change in a throwaway container with the compose
service's caps); the unprivileged half -- the fallback -- runs everywhere.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import subprocess
import sys
import time

import pytest

SRC = pathlib.Path("docker/coderunner/isolation.py")
if not SRC.exists():
    pytest.skip("docker/ is not mounted in this lane", allow_module_level=True)
_spec = importlib.util.spec_from_file_location("coderunner_isolation", SRC)
iso = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(iso)

ESCAPER = r"""
import os, sys, time
pid = os.fork()
if pid == 0:
    os.setsid()                       # leaves the run's process group: killpg cannot reach it
    if os.fork() == 0:
        fd = os.open(os.devnull, os.O_RDWR)
        for n in (0, 1, 2):
            os.dup2(fd, n)
        open("escaped.pid", "w").write(str(os.getpid()))
        time.sleep(120)
    os._exit(0)
os.waitpid(pid, 0)
while not os.path.exists("escaped.pid"):
    time.sleep(0.01)
time.sleep(0.05)
print("parent done", open("escaped.pid").read())
"""


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


def _run(uid):
    workdir, bad = iso.make_workdir({"esc.py": ESCAPER}, uid, lambda n: pathlib.Path(n))
    assert bad is None
    p = subprocess.run([sys.executable, "esc.py"], capture_output=True, text=True, timeout=30,
                       preexec_fn=iso.preexec(30, 512, uid, workdir), env={"PATH": os.environ.get("PATH", "")})
    assert "parent done" in p.stdout, p.stderr
    return workdir, p


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root (the compose service runs the server as root)")
def test_a_setsid_child_does_not_outlive_its_run_and_the_dir_is_the_runs_own():
    pool = iso.UidPool()
    uid = pool.take()
    workdir, p = _run(uid)
    st = os.stat(workdir)
    assert (st.st_uid, st.st_mode & 0o777) == (uid, 0o700)
    with pytest.raises(PermissionError):                 # not even the server may look inside
        open(os.path.join(workdir, "esc.py")).read()
    escaped = int(p.stdout.split()[-1])
    assert _alive(escaped) and os.stat(f"/proc/{escaped}").st_uid == uid
    killed = iso.end_run(None, uid)
    time.sleep(0.2)
    assert killed >= 1 and not _alive(escaped) and iso.uid_has_processes(uid) == []
    iso.remove_workdir(workdir, uid)
    assert not os.path.exists(workdir)
    pool.give(uid)


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root")
def test_one_run_cannot_read_anothers_directory():
    pool = iso.UidPool()
    a, b = pool.take(), pool.take()
    assert a != b
    wd, bad = iso.make_workdir({"secret.txt": "run A"}, a, lambda n: pathlib.Path(n))
    p = subprocess.run(["cat", os.path.join(wd, "secret.txt")], capture_output=True, text=True,
                       preexec_fn=iso.preexec(5, 256, b))
    assert p.returncode != 0 and "run A" not in p.stdout
    iso.remove_workdir(wd, a)
    pool.give(a), pool.give(b)


def test_without_root_it_falls_back_and_says_so():
    if os.geteuid() == 0:
        pytest.skip("runs unprivileged")
    assert iso.isolated() is False and "shared uid" in iso.mode()
    assert iso.kill_uid(os.geteuid()) == 0                 # never kills its own uid (the server)
    workdir, bad = iso.make_workdir({"a/b.txt": "x"}, None, lambda n: pathlib.Path(n))
    assert bad is None and open(os.path.join(workdir, "a/b.txt")).read() == "x"
    iso.remove_workdir(workdir, None)
    assert not os.path.exists(workdir)


def test_a_bad_name_is_refused():
    workdir, bad = iso.make_workdir({"../x": "y"}, None, lambda n: None)
    assert bad and "invalid filename" in bad
    iso.remove_workdir(workdir, None)


# §17.3610 — the server as the image starts it. Every test above calls `preexec` through `subprocess.run`; the server
# calls it through the event loop uvicorn picks, and with uvloop 0.24.0 (pulled in by uvicorn[standard]) the child's
# `setuid` failed EPERM: every run from the 2026-12-23 image answered "command not found: [Errno 1] Operation not
# permitted" while these tests passed.
def _image_cmd() -> list[str]:
    import json
    import re
    text = pathlib.Path("docker/coderunner/Dockerfile").read_text()
    return json.loads(re.findall(r"^CMD (\[.*\])$", text, re.M)[-1])


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_server_started_as_the_image_starts_it_runs_code():
    import json
    import shutil
    import urllib.request
    cmd = _image_cmd()
    if not shutil.which(cmd[0]):
        pytest.skip(f"{cmd[0]} is not installed here (runs in the coderunner image)")
    port = _free_port()
    args = list(cmd)
    args[args.index("--host") + 1] = "127.0.0.1"
    args[args.index("--port") + 1] = str(port)
    srv = subprocess.Popen(args, cwd="docker/coderunner", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        body = json.dumps({"command": [sys.executable, "-c", "import os; print(os.getuid())"], "files": {},
                           "cpu_seconds": 10, "mem_mb": 256}).encode()
        out = None
        for _ in range(100):
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/run", data=body,
                                             headers={"Content-Type": "application/json"})
                out = json.loads(urllib.request.urlopen(req, timeout=20).read())   # noqa: S310 — loopback, own server
                break
            except OSError:
                time.sleep(0.1)
        assert out is not None, "the server never answered"
        assert out["ok"] and out["exit_code"] == 0, out
        if os.geteuid() == 0:                                 # isolated: the run is its own uid, never the server's
            assert int(out["stdout"].strip()) != 0, out
    finally:
        srv.kill()
        srv.wait(timeout=10)


def test_the_image_never_runs_the_server_on_uvloop():
    cmd = _image_cmd()
    assert cmd[cmd.index("--loop") + 1] == "asyncio"
