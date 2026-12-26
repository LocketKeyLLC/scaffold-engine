# syntax=docker/dockerfile:1.7
# Scaffold Engine — code-runner sidecar (§17.433).
# Executes UNTRUSTED, LLM-generated code + its tests behind a small FastAPI
# HTTP surface so generated code never runs inside the orchestrator's process
# tree — the software-path ground-truth oracle (analog of the ngspice/
# Verilator/symbiyosys sidecars). Single stage: just python + pytest; the
# generated code runs via `python`/`pytest` from the venv on PATH.
#
# Same python:3.12.13-slim base digest as the orchestrator + EDA sidecars so
# the host pulls one image. Runtime hardening (cap_drop ALL, no-new-privileges,
# read_only rootfs, exec tmpfs, mem/pids limits, an INTERNAL network with no
# route out) is in docker-compose.yml; the strong isolation upgrade is the
# gVisor `runsc` runtime (operator step — see the §17.433 OVERVIEW entry).
# §17.2176 — the image's default user stays the unprivileged `coderunner`
# (runs share its uid: isolation.mode() says so). docker-compose.yml runs it
# as root with ONLY CAP_SETUID/SETGID/CHOWN so each run gets its own uid.
FROM python:3.14.11-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS runtime

ENV DEBIAN_FRONTEND=noninteractive

RUN groupadd --system --gid 10004 coderunner \
    && useradd  --system --uid 10004 --gid 10004 \
                --home-dir /code --shell /usr/sbin/nologin coderunner

WORKDIR /code

ENV VIRTUAL_ENV=/opt/venv
RUN python -m venv "$VIRTUAL_ENV"
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY --chown=root:root server.py isolation.py /code/

USER coderunner:coderunner
EXPOSE 8010
# §17.3610 — the stdlib asyncio loop, never uvloop: uvicorn[standard] pulls uvloop in, and uvloop 0.24.0 starts a child
# in a way that refuses `setuid` in preexec_fn (EPERM), so every run failed with "command not found: [Errno 1]
# Operation not permitted" from the 2026-12-23 image on. asyncio forks, and the per-run uid drop works.
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8010", "--log-level", "info", "--loop", "asyncio"]
