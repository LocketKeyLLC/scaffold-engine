"""§17.1008 — a detached run survives a disconnect, against the REAL executor.

The gap this closes
-------------------
§17.1007 detached ``/execute/all`` from its SSE response, and two test files
already cover the pieces: ``test_run_broker.py`` covers the broker's
bookkeeping with a stand-in generator, and ``test_run_broker_disconnect.py``
covers the HTTP disconnect boundary with a real socket but still a stand-in
generator. Both were flagged in §17.1007b as leaving one thing unproven —
whether ``execute_all_nodes`` *itself*, with its slot semaphore, its
short-lived DB sessions, its progress tracker and its ``finally`` that settles
job status, keeps running when the subscriber goes away.

That is the claim an operator actually relies on, and a stand-in generator
cannot make it. This test drives the real executor over the real HTTP surface.

Cost, and why the DAG is seeded rather than planned
---------------------------------------------------
This runs real inference: each node is an LLM call on whatever model
``model_general`` resolves to. Going through ``/ideas`` → ``/dag`` first would
add a full Phase 1 (1–9 minutes) and a planning pass to test neither, so the
job and a deliberately trivial three-node DAG are seeded directly — the same
approach ``test_claim_ready_nodes_parallel.py`` takes.

Marked ``integration`` (deselected by the cloud lane's ``-m "not integration"``)
and given the 900s budget every live test here carries.

Liveness is read over HTTP, never by importing the broker
---------------------------------------------------------
The first version of this file asserted ``run_broker.is_running(job_id)``
directly and failed in three seconds against a perfectly healthy engine. The
run lives in the UVICORN process; pytest runs in a separate ``docker exec``
process, where ``run_broker._runs`` is its own empty dict. It was measuring the
wrong process and would have reported "the run stopped" for every run that ever
worked. ``/exec/status``'s ``detached_running`` is the cross-process answer, and
node state comes from Postgres, which both processes genuinely share.

§17.2053 — "genuinely share" stopped being true at §17.1108: the test process
is pinned to the TEST database, while ``localhost:8000`` is the operator's
engine on PRODUCTION (and, inside the throwaway test container, nothing at all).
The seeded job was never there to run. The engine is now one this module
starts for itself — a uvicorn subprocess on 127.0.0.1:8003 with the test
process's environment, so its ``DATABASE_URL`` is the one the rows went into —
the same pattern as test_runner_loop_live.py (:8001). It is still a separate
process, so liveness is still read over HTTP.
"""
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text

from app.database import async_session

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

# §17.2053 — this module's OWN engine (see the module docstring), never the
# running orchestrator: that one reads production, not the rows seeded here.
ROOT = Path(__file__).resolve().parents[2]
ENGINE_PORT = 8003
# §17.2064 — the subprocess logs this module writes; a failing test prints their tail (conftest).
ITEST_LOGS = ("itest_detached_engine.log",)
BASE_URL = f"http://127.0.0.1:{ENGINE_PORT}"
AUTH = {"X-API-Key": os.environ.get("SCAFFOLD_API_KEY", "test-key-for-ci")}


def _port_open(port: int, timeout: float = 1.0) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=timeout).close()
        return True
    except OSError:
        return False


@pytest.fixture(scope="module")
def engine():
    """A second engine on the test process's database (same env, so the same
    ``DATABASE_URL``); stopped when the module is done."""
    assert not _port_open(ENGINE_PORT), f"port {ENGINE_PORT} is already taken"
    env = {**os.environ,
           "SCAFFOLD_RUN_MIGRATIONS_ON_STARTUP": "false", "LOG_FILE": "",
           "SCAFFOLD_PREWARM_RERANKER": "false", "OTEL_SDK_DISABLED": "true"}
    log = open(os.environ.get("ITEST_LOG_DIR", "/tmp") + "/itest_detached_engine.log", "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(ENGINE_PORT), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    )

    def _healthy() -> bool:
        try:
            r = httpx.get(f"{BASE_URL}/health", timeout=3.0)
            return r.status_code == 200 and r.json().get("status") == "healthy"
        except Exception:
            return False
    try:
        deadline = time.monotonic() + 120
        while not _healthy():
            if proc.poll() is not None or time.monotonic() > deadline:
                raise AssertionError(f"the test engine on :{ENGINE_PORT} never became healthy "
                                     f"(exit={proc.poll()}; log: {log.name})")
            time.sleep(1.0)
        yield proc
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


async def _seed_job_with_dag(job_id: str) -> None:
    """A three-node chain with prompts small enough to finish quickly."""
    async with async_session() as db:
        await db.execute(
            text("""
                INSERT INTO jobs (id, title, status, input_text, job_type)
                VALUES (:j, '§17.1008 detached-run probe', 'executing',
                        'Detached-run integration probe', 'legacy')
            """),
            {"j": job_id},
        )
        await db.execute(
            text("""
                INSERT INTO dag_nodes
                    (job_id, node_key, title, node_type, status, depends_on,
                     execution_order, tool, prompt_template)
                VALUES
                    (:j,'T1','name one colour','task','pending','{}',0,'LLM',
                     'Reply with exactly one word: a colour.'),
                    (:j,'T2','name one animal','task','pending','{"T1"}',1,'LLM',
                     'Reply with exactly one word: an animal.'),
                    (:j,'T3','name one number','task','pending','{"T2"}',2,'LLM',
                     'Reply with exactly one word: a number.')
            """),
            {"j": job_id},
        )
        await db.commit()


async def _detached_running(client: httpx.AsyncClient, job_id: str) -> bool:
    """Is a run in flight IN THE SERVER PROCESS? The only honest way to ask
    from here (see the module docstring)."""
    resp = await client.get(f"/exec/status/{job_id}")
    resp.raise_for_status()
    return bool(resp.json().get("detached_running"))


async def _await_run_end(client: httpx.AsyncClient, job_id: str, budget_s: float = 600) -> bool:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + budget_s
    while loop.time() < deadline:
        if not await _detached_running(client, job_id):
            return True
        await asyncio.sleep(2)
    return False


async def _cleanup(job_id: str) -> None:
    """Remove the probe job — and VERIFY it is gone.

    §17.1009. The first version of this fired a cancel, issued two DELETEs and
    assumed. It left a completed probe job behind on the operator's box, which
    is precisely the thing §17.1008 had just fixed in `test_job_submission`
    ("a live test may spend inference but must not grow the operator's job
    list"). A cleanup nobody checks is a cleanup that silently stops working.

    Two changes: wait for the run to actually stop before deleting — deleting
    rows out from under a live executor is how a row comes back, since its next
    UPDATE races the DELETE — and assert afterwards that nothing remains, so a
    future leak fails the test that caused it rather than accumulating quietly.
    """
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, headers=AUTH, timeout=60) as client:
            await client.post(f"/jobs/{job_id}/cancel", json={})
            # A cancelled or finished run may still be unwinding; its finally
            # writes job status. Delete only once it has stopped.
            for _ in range(30):
                if not await _detached_running(client, job_id):
                    break
                await asyncio.sleep(1)
    except httpx.HTTPError:  # cleanup must not mask a real failure; the DB check below still verifies it
        pass

    async with async_session() as db:
        await db.execute(text("DELETE FROM dag_nodes WHERE job_id = :j"), {"j": job_id})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": job_id})
        await db.commit()

    async with async_session() as db:
        left = (await db.execute(
            text("SELECT count(*) FROM jobs WHERE id = :j"), {"j": job_id},
        )).scalar()
    assert left == 0, (
        f"probe job {job_id} survived cleanup — a live test must not leave rows "
        "on the operator's engine (§17.1009)"
    )


async def _node_statuses(job_id: str) -> dict[str, str]:
    async with async_session() as db:
        rows = (await db.execute(
            text("SELECT node_key, status FROM dag_nodes WHERE job_id = :j"),
            {"j": job_id},
        )).all()
    return {r[0]: r[1] for r in rows}


async def test_real_executor_run_survives_a_client_disconnect(engine):
    """Start a real run, walk away mid-node, and confirm the engine carried on.

    Before §17.1007 this is exactly what killed a run: the disconnect cancelled
    the generator, and ``execute_all_nodes``' finally moved the job to
    cancelled. The assertion at the end is that same finally NOT firing.
    """
    job_id = str(uuid.uuid4())
    await _seed_job_with_dag(job_id)
    try:
        # Open the stream, read until the executor has really started work,
        # then abandon it the way a closed tab does.
        saw_start = False
        async with httpx.AsyncClient(base_url=BASE_URL, headers=AUTH, timeout=300) as client:
            async with client.stream("POST", "/execute/all", json={"job_id": job_id}) as resp:
                assert resp.status_code == 200, await resp.aread()
                async for line in resp.aiter_lines():
                    if "node_start" in line or "node_done" in line:
                        saw_start = True
                        break
        assert saw_start, "the executor never reported starting a node"

        async with httpx.AsyncClient(base_url=BASE_URL, headers=AUTH, timeout=60) as probe:
            # The subscriber is gone. The run must not be.
            await asyncio.sleep(2)
            assert await _detached_running(probe, job_id) is True, (
                "the real executor stopped when the client disconnected — the "
                "response is still coupled to the run"
            )
            # Let it finish on its own, with nobody watching.
            assert await _await_run_end(probe, job_id), "run did not finish within 10 minutes"

        statuses = await _node_statuses(job_id)
        assert all(s in ("done", "failed", "skipped") for s in statuses.values()), (
            f"nodes left unfinished after the run ended: {statuses}"
        )
        # The point: work continued PAST the disconnect. T1 alone could have
        # completed before it; T3 could not have.
        assert statuses.get("T3") in ("done", "failed", "skipped"), (
            f"the run stopped at the disconnect instead of continuing: {statuses}"
        )

        async with async_session() as db:
            job_status = (await db.execute(
                text("SELECT status FROM jobs WHERE id = :j"), {"j": job_id},
            )).scalar()
        assert job_status != "cancelled", (
            "the job was cancelled by the disconnect — the pre-§17.1007 behaviour"
        )
    finally:
        await _cleanup(job_id)


async def test_reattaching_to_a_real_run_does_not_start_a_second_one(engine):
    """`run_broker.start` is idempotent per job. Against the real executor that
    matters more than anywhere else: a second walk would re-run every node."""
    job_id = str(uuid.uuid4())
    await _seed_job_with_dag(job_id)
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, headers=AUTH, timeout=300) as client:
            first_epoch = None
            async with client.stream("POST", "/execute/all", json={"job_id": job_id}) as resp:
                async for line in resp.aiter_lines():
                    if line.startswith("id: "):
                        first_epoch = line[4:].partition("-")[0]
                    if "node_start" in line:
                        break
            assert first_epoch, "the first stream carried no `id: <epoch>-<seq>` frame"

            # Reattach while the first run is still going.
            assert await _detached_running(client, job_id) is True
            second_epoch = None
            async with client.stream("POST", "/execute/all", json={"job_id": job_id}) as resp2:
                assert resp2.status_code == 200
                async for line in resp2.aiter_lines():
                    if line.startswith("id: "):
                        second_epoch = line[4:].partition("-")[0]
                        break
            # §17.3380 — the reattach replays the SAME run: every run_broker run has its own epoch in its frame ids,
            # so a second walk would show a new one. (The old check, retry_count == 0, also caught the verifier's
            # own retry of a wrong model answer — live 2026-12-23: "Red" for "name one animal" → T2 retried once.)
            assert second_epoch == first_epoch, f"the reattach started a second run ({first_epoch} → {second_epoch})"

            status = (await client.get(f"/exec/status/{job_id}")).json()
            assert status["detached_running"] is True

        async with httpx.AsyncClient(base_url=BASE_URL, headers=AUTH, timeout=60) as probe:
            await _await_run_end(probe, job_id)

        # Every node finished, and none past the verifier's own retry budget (a second walk resetting nodes on top
        # of the verifier's retries would push retry_count past max_retries).
        async with async_session() as db:
            rows = (await db.execute(
                text("SELECT node_key, status, retry_count, max_retries FROM dag_nodes WHERE job_id = :j"),
                {"j": job_id},
            )).all()
        assert all(r[1] in ("done", "failed", "skipped") for r in rows), f"nodes left unfinished: {rows}"
        assert all(r[2] <= r[3] for r in rows), f"a node ran past its retry budget: {rows}"
    finally:
        await _cleanup(job_id)
