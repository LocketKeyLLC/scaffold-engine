"""
Code-runner sidecar — HTTP surface that executes UNTRUSTED, LLM-generated
code and its tests, returning a ground-truth pass/fail + output.

Runs in an isolated container (``scaffold-coderunner``) so generated code
never executes inside the orchestrator's process tree — the software-path
analog of the ngspice/Verilator/symbiyosys oracles for circuits (§17.140-142).
The orchestrator talks to this over the internal ``coderunner`` network via
app/sandbox/client.py.

Contract:
  POST /run  {files: {name: content}, command: [argv...], timeout_s?,
              cpu_seconds?, mem_mb?, max_output_bytes?}
             -> {ok, exit_code, stdout, stderr, duration_ms, timed_out,
                 truncated}
  GET  /health  -> {ok, isolation}

Each /run:
  1. Validates every filename (no absolute paths, no ``..`` traversal).
  2. Writes the files into a fresh per-call temp dir owned by a uid of the
     run's own (§17.2176, ``isolation.py``), mode 0700.
  3. Runs ``command`` (argv list — NO shell, so the untrusted file contents
     can't inject into the command) in that dir AS that uid with: a wall-clock
     timeout, per-process rlimits (CPU seconds, address space, process count,
     file size), and output capped to ``max_output_bytes``.
  4. Kills EVERY process of the run's uid (a child that called ``setsid()`` is
     outside the process group, not outside the uid), then deletes the dir.

Isolation note: container-level hardening (cap_drop ALL but SETUID/SETGID/CHOWN
for the per-run uid, no-new-privileges, read_only rootfs, exec tmpfs, mem/pids
limits) lives in docker-compose.yml. §17.2176 — network: the service is on the
INTERNAL ``coderunner`` network only, which the orchestrator also joins; there
is no route out of it (no internet, no Redis/Postgres on ai-network). A run CAN
still reach the orchestrator's API on that network (which needs an API key).
The strong kernel-isolation upgrade is running this service under the gVisor
``runsc`` runtime (operator step — see the §17.433 OVERVIEW entry).
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, Field

import isolation

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("coderunner-sidecar")

app = FastAPI(title="scaffold-coderunner")


class RunRequest(BaseModel):
    # filename -> file content. Names are validated (relative, no traversal).
    files: dict[str, str] = Field(..., max_length=200)
    # argv list (no shell). e.g. ["pytest","-q"] or ["python","main.py"].
    command: list[str] = Field(..., min_length=1, max_length=64)
    timeout_s: float = Field(default=30.0, gt=0.0, le=300.0)
    cpu_seconds: int = Field(default=30, ge=1, le=300)
    mem_mb: int = Field(default=512, ge=16, le=2048)
    max_output_bytes: int = Field(default=256_000, ge=1_000, le=5_000_000)


class RunResponse(BaseModel):
    ok: bool
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool
    truncated: bool


def _safe_relpath(name: str) -> Path | None:
    """Reject absolute paths and ``..`` traversal; return a safe relative Path."""
    if not name or name.startswith(("/", "\\")) or ".." in Path(name).parts:
        return None
    p = Path(name)
    if p.is_absolute():
        return None
    return p


UIDS = isolation.UidPool()


def _refused(why: str) -> RunResponse:
    return RunResponse(ok=False, exit_code=-1, stdout="", stderr=why, duration_ms=0, timed_out=False,
                       truncated=False)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "isolation": isolation.mode()}


@app.post("/run", response_model=RunResponse)
async def run(req: RunRequest) -> RunResponse:
    uid = UIDS.take() if isolation.isolated() else None
    if isolation.isolated() and uid is None:
        return _refused("coderunner busy: no free run uid")
    workdir, proc = "", None
    try:
        workdir, bad = await asyncio.to_thread(isolation.make_workdir, req.files, uid, _safe_relpath)
        if bad:
            return _refused(bad)

        t0 = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *req.command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                preexec_fn=isolation.preexec(req.cpu_seconds, req.mem_mb, uid, workdir),
                env={"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                     "HOME": workdir, "TMPDIR": workdir, "PYTHONUNBUFFERED": "1"},
            )
        except (FileNotFoundError, PermissionError) as e:
            return _refused(f"command not found: {e}")

        timed_out = False
        try:
            out_b, err_b = await asyncio.wait_for(
                proc.communicate(), timeout=req.timeout_s
            )
        except asyncio.TimeoutError:
            timed_out = True
            await asyncio.to_thread(isolation.end_run, proc.pid, uid)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
            out_b, err_b = b"", b""

        duration_ms = int((time.monotonic() - t0) * 1000)
        cap = req.max_output_bytes
        out = out_b[:cap].decode("utf-8", errors="replace")
        err = err_b[:cap].decode("utf-8", errors="replace")
        truncated = len(out_b) > cap or len(err_b) > cap
        exit_code = (proc.returncode if proc.returncode is not None else -1)

        return RunResponse(
            ok=(exit_code == 0 and not timed_out),
            exit_code=exit_code,
            stdout=out,
            stderr=err if not timed_out else (err or f"timed out after {req.timeout_s}s"),
            duration_ms=duration_ms,
            timed_out=timed_out,
            truncated=truncated,
        )
    finally:
        # §17.2176 — whatever the run left behind (a setsid daemon, a background child) ends with it
        killed = await asyncio.to_thread(isolation.end_run, proc.pid if proc is not None else None, uid)
        if killed:
            logger.info("coderun_left_processes uid=%s killed=%d", uid, killed)
        if workdir:
            await asyncio.to_thread(isolation.remove_workdir, workdir, uid)
        if uid is not None:
            UIDS.give(uid)
