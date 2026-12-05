"""§17.2176 — each coderunner run is its own user, in its own directory, and ends with every process it started.

Before: every run executed as the server's own uid (10004), in a temp dir any other run could read, and was ended
with `killpg` -- which a child that calls `setsid()` (a daemonizing test, a stray `nohup … &`) is outside of, so it
outlived its run, could signal or ptrace the server, and could read the next run's files.

Now, when the server is root inside the container (with only CAP_SETUID/CAP_SETGID/CAP_CHOWN -- see
docker-compose.yml), each run:
  - gets a uid of its own from a pool no other process uses (``UidPool``),
  - runs in a directory owned by that uid, mode 0700 (no other run can read or write it),
  - is ended by killing EVERY process of that uid -- whatever session or process group it moved to -- by a helper
    that runs as the same uid (``kill(-1)`` from it reaches exactly that uid's processes; no CAP_KILL needed),
  - and its directory is removed as that uid.

Without root (an old compose file, a developer's host) it falls back to the old behaviour -- the server's uid and
``killpg`` -- and says so in ``mode()``; nothing here ever raises out of a run.
"""
from __future__ import annotations

import os
import resource
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Optional

#: the run uids: well above the image's system users and the server's own 10004
UID_BASE = 20001
UID_COUNT = 64


def isolated() -> bool:
    """Can this process hand each run a uid of its own?"""
    return os.geteuid() == 0


def mode() -> str:
    return "per-run uid" if isolated() else "shared uid (server is not root: setsid children can outlive a run)"


def uid_has_processes(uid: int) -> list[int]:
    """The pids whose owner is ``uid`` (the owner of ``/proc/<pid>`` is the process's effective uid)."""
    out: list[int] = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return out
    for name in names:
        if not name.isdigit():
            continue
        try:
            if os.stat(f"/proc/{name}").st_uid == uid:
                out.append(int(name))
        except OSError:
            continue
    return out


def _as_uid(uid: int) -> Callable[[], None]:
    def _drop() -> None:
        os.setgroups([])
        os.setgid(uid)
        os.setuid(uid)
    return _drop


def kill_uid(uid: int, *, attempts: int = 20) -> int:
    """SIGKILL every process of ``uid``; returns how many were seen. A helper running AS ``uid`` calls
    ``kill(-1, SIGKILL)``, which on Linux reaches every process that uid may signal -- its own, whatever session or
    process group they are in -- except itself. Repeated until none is left (a fork loop is bounded by RLIMIT_NPROC)."""
    if not isolated() or uid == os.geteuid():
        return 0
    seen = 0
    for _ in range(attempts):
        pids = uid_has_processes(uid)
        if not pids:
            break
        seen = max(seen, len(pids))
        try:
            subprocess.run([sys.executable, "-c", "import os, signal; os.kill(-1, signal.SIGKILL)"],
                           preexec_fn=_as_uid(uid), timeout=5, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        _reap()
        time.sleep(0.05)
    return seen


def _reap() -> None:
    """Orphans of a run re-parent to PID 1 (`init: true`) or to the server; reap whatever is ours."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


class UidPool:
    """Hands out a run uid no live process holds; thread-safe."""

    def __init__(self, base: int = UID_BASE, count: int = UID_COUNT):
        self._free = list(range(base, base + count))
        self._lock = threading.Lock()

    def take(self) -> Optional[int]:
        with self._lock:
            for i, uid in enumerate(self._free):
                if not uid_has_processes(uid):
                    return self._free.pop(i)
            return None

    def give(self, uid: int) -> None:
        with self._lock:
            if uid not in self._free:
                self._free.append(uid)


def make_workdir(files: dict, uid: Optional[int], safe_relpath) -> tuple[str, Optional[str]]:
    """Write ``files`` into a fresh directory and hand it to ``uid`` (mode 0700). Returns ``(dir, error)``."""
    workdir = tempfile.mkdtemp(prefix="coderun-")            # 0700, owned by the server
    for name, content in files.items():
        rel = safe_relpath(name)
        if rel is None:
            return workdir, f"invalid filename rejected: {name!r}"
        dest = os.path.join(workdir, str(rel))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(content)
    if uid is not None:
        for root, dirs, names in os.walk(workdir, topdown=False):
            for n in names + dirs:
                os.chown(os.path.join(root, n), uid, uid)
        os.chmod(workdir, 0o700)
        os.chown(workdir, uid, uid)
    return workdir, None


def remove_workdir(workdir: str, uid: Optional[int]) -> None:
    """Remove the run's directory. A directory the run owns is removed AS the run (the server may not traverse it);
    the run may have taken permissions off its own files, so they are given back first."""
    if uid is None:
        import shutil
        shutil.rmtree(workdir, ignore_errors=True)
        return
    try:
        subprocess.run(["sh", "-c", 'chmod -R u+rwX "$1" 2>/dev/null; rm -rf "$1"', "rm", workdir],
                       preexec_fn=_as_uid(uid), timeout=30, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def preexec(cpu_seconds: int, mem_mb: int, uid: Optional[int], workdir: Optional[str] = None) -> Callable[[], None]:
    """The child's setup before exec: rlimits, its own session, then (isolated) the run's uid, then its directory --
    in that order: the limits are set while the child may still set them, RLIMIT_NPROC counts only this run's
    processes, and the 0700 directory is entered AS its owner (pass it here, not as ``cwd=``: subprocess changes
    directory before ``preexec_fn`` runs, as root, which may not enter it)."""
    def _apply() -> None:
        mem = mem_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        resource.setrlimit(resource.RLIMIT_NPROC, (256, 256))
        resource.setrlimit(resource.RLIMIT_FSIZE, (50 * 1024 * 1024, 50 * 1024 * 1024))
        os.setsid()
        if uid is not None:
            _as_uid(uid)()
        if workdir:
            os.chdir(workdir)
    return _apply


def end_run(pid: Optional[int], uid: Optional[int]) -> int:
    """Kill everything the run started. Isolated: every process of its uid. Otherwise: its process group."""
    if uid is not None:
        return kill_uid(uid)
    if pid:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
    return 0
