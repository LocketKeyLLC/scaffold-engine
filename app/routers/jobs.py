"""§17.174 — jobs lifecycle endpoints (list/get/delete/rename/costs/synthesis/resume/cancel/cleanup).

Extracted from ``app/main.py`` as part of the §17.174 router refactor.
Endpoint paths, function names, tags, and response_models are
preserved verbatim so the committed ``docs/openapi.json`` snapshot
stays byte-identical post-refactor.

Routes:
  POST   /jobs/cleanup                  — cleanup_stale_jobs (ops)
  POST   /jobs/{job_id}/resume          — resume_job_endpoint (Management, SSE)
  POST   /jobs/{job_id}/cancel          — cancel_job_endpoint (Management) [§17.322]
  GET    /jobs                          — list_jobs (Management)
  DELETE /jobs/{job_id}                 — delete_job (Management)
  PATCH  /jobs/{job_id}                 — rename_job (Management)
  GET    /jobs/{job_id}/costs           — get_job_costs_endpoint (Management)
  PATCH  /jobs/{job_id}/synthesis       — set_job_synthesis_override (Management)
  PATCH  /jobs/{job_id}/budget          — set_job_budget (Management) [§17.777]
"""
from typing import Annotated
import json
import logging
import re
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from app.modules.audit import AuditedRoute  # §17.3030 — every mutating route is audited
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import StreamingResponse

from app.authz import (
    Principal,
    assert_visible,
    get_principal,
    owner_filter,
    require_admin,
    require_runner_operator,
)
from app.database import get_db
from app.modules.cleanup import reap_stale_jobs
from app.modules.execution_handler import cancel_active_job, resume_cancelled_job
from app.modules import decision_pause, run_broker
from app.modules.job_state import sql_status_list
from app.modules.profiles import resolve_job_overrides
from app.schemas import (
    AutoRunInput,
    AutoRunResult,
    DecideInput,
    KeepCheckingInput,
    KeepCheckingState,
    TryAgainInput,
    TryAgainResult,
    DecideResult,
    BriefUpdateInput,
    BriefUpdateResponse,
    CancelJobInput,
    CancelJobResult,
    DeleteResponse,
    JOB_STATUSES,
    JobBudgetInput,
    JobBudgetResponse,
    JobBudgetStatus,
    JobCostsBreakdownItem,
    JobCostsResponse,
    JobDetailResponse,
    JobListResponse,
    JobRenameInput,
    JobSummary,
    JobSynthesisOverrideInput,
    JobSynthesisOverrideResponse,
    ResumeJobInput,
)
from app.utils.model_validation import _require_valid_models
from app.utils.ids import UuidPath

router = APIRouter(route_class=AuditedRoute)
logger = logging.getLogger("scaffold")


@router.post("/jobs/cleanup", tags=["ops"])
async def cleanup_stale_jobs(
    db: AsyncSession = Depends(get_db),
    _admin: Principal = Depends(require_admin),
):
    """Find and resolve stale/orphaned jobs.

    §17.810 — admin-only: the reaper sweeps every job regardless of owner, so it
    is not a per-user operation. Non-admin callers get 403.
    """
    result = await reap_stale_jobs(db)
    return {
        "cleaned": result,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/jobs/{job_id}/resume", tags=["Management"])
async def resume_job_endpoint(
    job_id: UuidPath,
    body: ResumeJobInput,
    request: Request,
    # §17.2599 — function scope: the session closes when this handler returns, not when the SSE stream ends
    # (10-25+ min). The stream only subscribes to the detached run; it never reads this session.
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Principal = Depends(get_principal),
):
    """Resume a cancelled job and stream its execution.

    Atomically flips the job from ``cancelled`` back to ``executing`` and
    re-fires ``/execute/all``-equivalent execution. Replaces the manual
    SQL-then-curl recipe in debugging.md. ``execute_all_nodes`` is
    idempotent over completed nodes — execution picks up from the last
    pending node, with done-node outputs serving as upstream context.

    Status codes:
      - 200 + SSE stream on successful resume
      - 404 if no job with that ID exists
      - 409 if the job exists but isn't in ``cancelled`` (current status
        returned in detail for client-side dispatch)
      - 400 on malformed UUID
    """
    try:
        parsed_id = UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None

    # §17.810 — ownership gate. Non-owner (and non-admin) → 404, so another
    # user's job is indistinguishable from a missing one.
    await assert_visible(db, principal, str(parsed_id), detail=f"Job {job_id} not found")

    await _require_valid_models(body.model_overrides)
    last_event_id = request.headers.get("last-event-id")
    # §17.2130 — a resumed run is a detached run like any other; a client
    # re-attaching after a drop (the theater re-posts this path for a job it
    # last saw cancelled) attaches to it instead of getting a 409 and no frames.
    live = run_broker.get_run(str(parsed_id))
    if live is not None and not run_broker.is_cancelling(str(parsed_id)):
        return StreamingResponse(
            run_broker.subscribe(live, last_event_id=last_event_id),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )
    outcome = await resume_cancelled_job(parsed_id, db)

    if outcome["outcome"] == "not_found":
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    if outcome["outcome"] == "wrong_status":
        raise HTTPException(
            status_code=409,
            detail={
                "error": "job not resumable",
                "current_status": outcome["current_status"],
                "expected_status": "cancelled",
            },
        )
    # outcome == "resumed" — §17.2130: the run is detached (run_broker) and
    # this response only subscribes. It used to BE the run: closing the tab
    # cancelled it, POST /jobs/{id}/cancel could not reach it, and a reconnect
    # got 409.
    run = run_broker.start_job(str(parsed_id), model_overrides=body.model_overrides)
    return StreamingResponse(
        run_broker.subscribe(run, last_event_id=last_event_id),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


@router.post("/jobs/{job_id}/reask", tags=["Management"])
async def reask_endpoint(
    job_id: UuidPath,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1197 — ask the parked question again, against what is possible NOW.

    A pause is a snapshot. The operator goes and does what it asked — widens the
    runner's allow-list, installs the root grant — and comes back to the same
    greyed-out button, because nothing re-reads the policy for a question
    already on screen. This drops the frame and restarts the run, which
    re-drafts the same step against the current permissions. Nothing is
    decided; no node is touched.

    409 when the job is not waiting on a question.
    """
    try:
        parsed_id = UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    await assert_visible(db, principal, str(parsed_id), detail=f"Job {job_id} not found")
    out = await decision_pause.reask(db, str(parsed_id))
    if out["outcome"] == "not_found":
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    if out["outcome"] == "not_waiting":
        raise HTTPException(status_code=409, detail={"error": "job is not waiting on a question",
                                                     "current_status": out.get("current_status")})
    started = False
    try:
        overrides = await resolve_job_overrides(str(parsed_id), None)
        run_broker.start_job(str(parsed_id), model_overrides=overrides)
        started = True
    except Exception as exc:
        logger.warning('event="reask_run_restart_failed" job=%s error=%s', job_id, exc)
    return {**out, "run_started": started}


@router.post("/jobs/{job_id}/complete-plan", tags=["Management"])
async def complete_plan_endpoint(
    job_id: UuidPath,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1780 — apply the engine's plan completion (engine_plan) to a job whose plan has already started: new steps
    are inserted and pending or failed steps updated; finished steps are never touched. Engine-code jobs only."""
    from app.modules import engine_plan
    await assert_visible(db, principal, str(job_id), detail=f"Job {job_id} not found")
    out = await engine_plan.apply_to_job(db, str(job_id), edited_by=principal.identity)
    if "error" in out:
        raise HTTPException(status_code=out.pop("http_status", 409), detail=out)
    return out


@router.get("/jobs/{job_id}/code", tags=["Management"])
async def job_code_endpoint(
    job_id: UuidPath,
    content: bool = False,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1905 — the code a job that writes for the engine delivers into it: every module, test and Alembic revision
    as its last finished step left it (with ``content=true``, the files themselves), the tables its revisions create,
    the secrets its code reads (names only), and its wiring module (the one exposing ``install(app)``).
    ``scripts/deliver_job.py`` writes these onto a branch. 409 for a job that does not write code for the engine."""
    from app.modules import engine_plan, engine_source
    await assert_visible(db, principal, str(job_id), detail=f"Job {job_id} not found")
    job = (await db.execute(text("SELECT refined_brief, input_text FROM jobs WHERE id = :j"),
                            {"j": str(job_id)})).mappings().first() or {}
    brief = job.get("refined_brief")
    brief = json.loads(brief) if isinstance(brief, str) else brief
    # §17.1985 — read as the planner and the executor read it: the operator's words decide an unstamped brief
    brief = engine_source.brief_for_the_engine(brief if isinstance(brief, dict) else {}, job.get("input_text"))
    if not engine_source.targets_the_engine(brief):
        raise HTTPException(status_code=409, detail="this job does not write code for the engine")
    rows = await engine_source.code_rows(db, str(job_id))
    files = engine_source.job_files(rows)
    wiring = engine_plan.wiring_modules(files)                                              # §17.2004
    # §17.1985 — and the static files beside the code (a page template, the lab's assets, its vendor manifest)
    static = engine_source.job_static_files(rows)
    # §17.1988 — and what each file did since the job's last delivery, so a re-delivery keeps the reviewed copy
    at, since = engine_source.since_delivery(rows)
    return {"job_id": str(job_id), "delivered_at": at.isoformat() if at is not None else None,
            "files": [{"path": p, "step": k, "lines": code.count("\n"), **({"content": code} if content else {}),
                       **({"since_delivery": since[p][0]} if p in since else {}),
                       **({"delivered_content": since[p][1]} if content and p in since and since[p][1] else {})}
                      for p, (code, k) in {**files, **static}.items()],
            "tables": engine_plan.job_tables(files), "secrets": engine_plan.secrets_the_code_reads(files),
            "wiring": wiring}


@router.post("/jobs/{job_id}/steps/{node_key}/split", tags=["Management"])
async def split_step_endpoint(
    job_id: UuidPath,
    node_key: str,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1821 — the operator asks the engine to split a code step for the engine (§17.1793): a `<key>D` data step
    (its queries and data functions, with tests) and the step itself as the part that uses them. 409 when it does not
    apply: not an engine-code CodeGen step, already split, or naming no module of its own."""
    from app.modules import engine_plan
    await assert_visible(db, principal, str(job_id), detail=f"Job {job_id} not found")
    out = await engine_plan.split_oversized_step(db, str(job_id), node_key, asked_by=principal.identity)
    if out is None:
        raise HTTPException(status_code=409, detail=(
            f"step {node_key} cannot be split: it must be a CodeGen step writing the engine's own code, name its own "
            "module, and not be split already"))
    return out


@router.post("/jobs/{job_id}/replan", tags=["Management"])
async def replan_endpoint(
    job_id: UuidPath,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1747 — plan a job again from its brief, while no step of its plan has run and no question is answered.

    The old plan is kept in the node edit log (op `replan`). 409 when the plan has started (`started`/`answered` say
    what) or the job is running. Returns the new plan, as `POST /dag` does."""
    from app.modules import node_editor
    from app.modules.dag_generator import generate_dag
    await assert_visible(db, principal, str(job_id), detail=f"Job {job_id} not found")
    cleared = await node_editor.clear_an_unstarted_plan(db, str(job_id), edited_by=principal.identity)
    if "error" in cleared:
        raise HTTPException(status_code=cleared.pop("http_status", 409), detail=cleared)
    overrides = await resolve_job_overrides(str(job_id), None)
    result = await generate_dag(str(job_id), db, model_overrides=overrides)
    if isinstance(result, dict) and "error" in result:
        raise HTTPException(status_code=result.get("http_status", 500),
                            detail={**result, "cleared": cleared["cleared"]})
    return {**result, "replanned_from": cleared}


async def _auto_run_state(db: AsyncSession, job_id: str) -> AutoRunResult:
    from app.modules import auto_run
    row = (await db.execute(text(
        "SELECT metadata->>'auto_run' AS lvl, (SELECT count(*) FROM jsonb_each(COALESCE(metadata->'decisions', "
        "'{}'::jsonb)) d WHERE d.value->>'by' = :by) AS n FROM jobs WHERE id = :jid"),
        {"jid": job_id, "by": auto_run.POLICY})).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    return AutoRunResult(job_id=job_id, level=auto_run.level_for({"auto_run": row["lvl"]}),
                         job_level=row["lvl"], auto_approved=int(row["n"] or 0))


@router.get("/jobs/{job_id}/auto_run", response_model=AutoRunResult, tags=["Management"])
async def get_auto_run(job_id: UuidPath, db: AsyncSession = Depends(get_db),
                       principal: Principal = Depends(get_principal)):
    """§17.2307 — how much this job runs without asking (`off` | `reads` | `allowlisted`) and how many steps the
    engine has approved on the operator's behalf (decisions recorded `by: "policy"`)."""
    await assert_visible(db, principal, str(job_id), detail=f"Job {job_id} not found")
    return await _auto_run_state(db, str(job_id))


@router.post("/jobs/{job_id}/auto_run", response_model=AutoRunResult, tags=["Management"])
async def set_auto_run(job_id: UuidPath, body: AutoRunInput, db: AsyncSession = Depends(get_db),
                       principal: Principal = Depends(get_principal)):
    """§17.2307 — set this job's auto-run level. `off` asks before every hands-on step; `reads` runs steps whose
    every command only reads; `allowlisted` also runs writes the runner's allow-list permits. A question, a
    refusal, a corrected command, a needed value or a step that failed before is ALWAYS asked. `default` clears
    the job's level. When the job is parked on a step the new level allows, it is approved now.

    §17.2594 — 403 for a non-admin key on any level but `off`/`default`: a level lets the engine run steps on its
    shared runner (the operator's machine) for this job, the same act as the Run button."""
    await assert_visible(db, principal, str(job_id), detail=f"Job {job_id} not found")
    if body.level not in ("off", "default"):
        require_runner_operator(principal)
    if body.level == "default":
        await db.execute(text("UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) - 'auto_run' WHERE id = :jid"),
                         {"jid": str(job_id)})
    else:
        await db.execute(text("UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) || "
                              "jsonb_build_object('auto_run', CAST(:lvl AS text)) WHERE id = :jid"),
                         {"jid": str(job_id), "lvl": body.level})
    await db.commit()
    logger.info('event="auto_run_level_set" job=%s level=%s', job_id, body.level)
    # the step it is parked on now may qualify under the new level
    row = (await db.execute(text("SELECT status, metadata->'awaiting_decision' AS asked FROM jobs WHERE id = :jid"),
                            {"jid": str(job_id)})).mappings().first()
    if row and row["status"] == decision_pause.STATUS and isinstance(row["asked"], dict):
        from app.modules import auto_run
        await auto_run.after_park(str(job_id), row["asked"])
    return await _auto_run_state(db, str(job_id))


async def _keep_checking_state(db: AsyncSession, job_id: str) -> KeepCheckingState:
    from app.modules import keep_checking
    row = (await db.execute(text("SELECT status, metadata->'keep_checking' AS kc FROM jobs WHERE id = :jid"),
                            {"jid": job_id})).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    kc = row["kc"] if isinstance(row["kc"], dict) else {}
    nodes = [dict(r) for r in (await db.execute(text(
        "SELECT node_key, title, status, execution_order, output_text FROM dag_nodes WHERE job_id = :j"),
        {"j": job_id})).mappings()]
    return KeepCheckingState(job_id=job_id, every_hours=int(kc.get("every_hours") or 0),
                             checks=len(keep_checking.plan_checks(nodes)), last_run=kc.get("last_run"),
                             last_result=kc.get("last_result"))


@router.get("/jobs/{job_id}/keep_checking", response_model=KeepCheckingState, tags=["Management"])
async def get_keep_checking(job_id: UuidPath, db: AsyncSession = Depends(get_db),
                            principal: Principal = Depends(get_principal)):
    """§17.2311 — this job's re-check schedule, how many of its recorded checks can be re-run, and the last result."""
    await assert_visible(db, principal, str(job_id), detail=f"Job {job_id} not found")
    return await _keep_checking_state(db, str(job_id))


@router.post("/jobs/{job_id}/keep_checking", response_model=KeepCheckingState, tags=["Management"])
async def set_keep_checking(job_id: UuidPath, body: KeepCheckingInput, db: AsyncSession = Depends(get_db),
                            principal: Principal = Depends(get_principal)):
    """§17.2311 — re-run this finished job's own checks every `every_hours` (6, 24 or 168; 0 stops), read-only,
    with a push when one no longer holds. §17.2594 — a schedule (every_hours > 0) is admin-only: the checks run on
    the engine's shared runner."""
    from app.modules import keep_checking
    await assert_visible(db, principal, str(job_id), detail=f"Job {job_id} not found")
    if body.every_hours:
        require_runner_operator(principal)
    if body.every_hours and body.every_hours not in keep_checking.EVERY_HOURS:
        raise HTTPException(status_code=422, detail={"error": "every_hours must be 0, 6, 24 or 168"})
    await db.execute(text(
        "UPDATE jobs SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{keep_checking}', "
        "COALESCE(metadata->'keep_checking', '{}'::jsonb) || jsonb_build_object('every_hours', CAST(:h AS int))) "
        "WHERE id = :jid"), {"jid": str(job_id), "h": body.every_hours})
    await db.commit()
    logger.info('event="keep_checking_set" job=%s every_hours=%d', job_id, body.every_hours)
    return await _keep_checking_state(db, str(job_id))


@router.post("/jobs/{job_id}/keep_checking/run", response_model=KeepCheckingState, tags=["Management"])
async def run_keep_checking(job_id: UuidPath, db: AsyncSession = Depends(get_db),
                            principal: Principal = Depends(get_principal)):
    """§17.2311 — run this job's recorded checks now (read-only) and record the result.
    §17.2594 — admin-only: the checks run on the engine's shared runner."""
    from app.modules import keep_checking
    await assert_visible(db, principal, str(job_id), detail=f"Job {job_id} not found")
    require_runner_operator(principal)
    await keep_checking.run_checks(db, str(job_id))
    return await _keep_checking_state(db, str(job_id))


@router.post("/jobs/{job_id}/try_again", response_model=TryAgainResult, tags=["Management"])
async def try_again_endpoint(job_id: UuidPath, body: TryAgainInput, db: AsyncSession = Depends(get_db),
                             principal: Principal = Depends(get_principal)):
    """§17.2312 — start a NEW job from this one: its original idea, what to change (`changes`), and every answer
    and run-time decision the operator already gave, so refinement does not ask them again. The new job records
    `metadata.previous_attempt`; the old job is left as it is."""
    from app.modules import try_again
    await assert_visible(db, principal, str(job_id), detail=f"Job {job_id} not found")
    out = await try_again.start(db, str(job_id), body.changes, owner=principal.identity)
    if out.get("error") == "not_found":
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    return TryAgainResult(**out)


@router.post("/jobs/{job_id}/decide", response_model=DecideResult, tags=["Management"])
async def decide_endpoint(
    job_id: UuidPath,
    body: DecideInput,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1184 — answer the question an autonomous run stopped to ask.

    The run parked the job in ``awaiting_decision`` at a decision node (the
    question is on ``GET /jobs/{id}`` → ``metadata.awaiting_decision``). With
    ``choice`` the answer becomes the node's output — downstream steps read it
    as upstream context — and the node is done; with ``delegate=true`` the
    node is marked as the engine's to decide and the next run executes it.
    Either way the job returns to ``executing`` and the detached run is
    restarted (idempotent per job; ``/execute/all`` attaches to it).

    Status codes: 200 on success; 404 unknown job; 409 when the job is not
    waiting on that node (``current_status`` / ``waiting_on`` in detail);
    422 when neither a choice nor delegate=true was given; 428 when ``run``
    on a parked hands-on step omits ``frame_id`` (§17.2595); 403 when a
    non-admin key answers ``run`` there (§17.2594 — the shared runner).
    """
    try:
        parsed_id = UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    await assert_visible(db, principal, str(parsed_id), detail=f"Job {job_id} not found")
    # §17.1989 — an answer to a question the engine withdrew (its step was rewritten, settled or deleted) is refused
    # with why, before anything reads it as an answer to whatever is parked now
    _gone = await decision_pause.withdrawn_frame(db, str(parsed_id), body.node_key, body.frame_id)
    if _gone:
        raise HTTPException(status_code=409, detail={
            "error": f"this question was withdrawn ({_gone['why']}): the step changed after it was asked -- "
                     "read the job again", "node_key": body.node_key, "withdrawn": _gone})
    # §17.1681 — an approval binds to the frame the operator read, not to whatever is parked when it arrives
    _current = await decision_pause.parked_frame_id(db, str(parsed_id))
    if body.frame_id:
        if decision_pause.frame_is_stale(body.frame_id, _current):
            raise HTTPException(status_code=409, detail={
                "error": "the step's frame changed since it was read -- read it again before approving",
                "node_key": body.node_key, "frame_id": _current, "you_approved": body.frame_id})
    elif _current and decision_pause.is_run_approval(body.choice, body.delegate) \
            and await decision_pause.parked_kind(db, str(parsed_id)) == "run":
        # §17.2595 — a `run` answer MUST name the frame it approves: one without (an older client) would run
        # whatever is parked when it arrives, which may be a redraft the operator never read (§17.1681)
        raise HTTPException(status_code=428, detail={
            "error": "frame_id is required to run a parked step: send the frame_id of the frame you read",
            "node_key": body.node_key, "frame_id": _current})
    outcome = await decision_pause.resolve_decision(
        db, str(parsed_id), body.node_key, choice=body.choice, note=body.note or "", delegate=body.delegate,
        inputs=body.inputs, verdict=body.verdict, principal=principal,   # §17.2594 — the runner chokepoint
    )
    if outcome["outcome"] == "not_found":
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    if outcome["outcome"] in ("not_waiting", "node_gone"):
        raise HTTPException(status_code=409, detail={
            "error": "job is not waiting on this decision",
            "current_status": outcome.get("current_status"),
            "waiting_on": outcome.get("waiting_on"),
            "node_key": body.node_key,
        })
    if outcome["outcome"] == "upstream_open":                  # §17.1407 — a dependency was reopened under it
        raise HTTPException(status_code=409, detail={"error": "a step this one depends on is no longer done",
                                                     "node_key": body.node_key, "unmet": outcome.get("unmet"),
                                                     "hint": outcome.get("detail")})
    if outcome["outcome"] == "inputs_missing":                 # §17.1187 — the runbook's values, checked
        raise HTTPException(status_code=422, detail={"error": "the runbook needs values the request did not supply",
                                                     "problems": outcome.get("problems"), "inputs": outcome.get("inputs")})
    if outcome["outcome"] == "not_yet":                        # §17.1458 — the operator's part, not seen on the machine yet
        raise HTTPException(status_code=409, detail={
            "error": "the machine does not show it done yet", "node_key": body.node_key,
            "evidence": outcome.get("evidence") or "", "verdicts": outcome.get("verdicts") or []})
    if outcome["outcome"] == "bad_choice":                     # §17.1186 — a run pause takes run | myself | skip
        raise HTTPException(status_code=422, detail={"error": outcome.get("detail") or "choice must be one of run, myself, skip, redraft",
                                                     "choices": outcome.get("choices")})
    if outcome["outcome"] in ("not_runnable", "no_channel"):
        raise HTTPException(status_code=409, detail={
            "error": ("the engine cannot run this block" if outcome["outcome"] == "not_runnable"
                      else "no runner with an open write channel is registered"),
            "refused": outcome.get("refused") or [], "node_key": body.node_key,
            # §17.1266 — `resolve_run` names the values the runner has no entry
            # for (§17.1191: nothing to type, the value belongs ON that machine)
            # and this detail dropped them, so the 409 said the block could not
            # run without saying what was missing from where.
            "secrets_missing": outcome.get("secrets_missing") or [],
        })
    # Restart the detached run (§17.1007): the response returns at once and the
    # Run stage attaches to the run via /execute/all, which is idempotent.
    run_started = False
    try:
        overrides = await resolve_job_overrides(str(parsed_id), None)
        run_broker.start_job(str(parsed_id), model_overrides=overrides)
        run_started = True
    except Exception as exc:  # the decision is recorded either way; the operator can press Run
        logger.warning('event="decide_run_restart_failed" job=%s error=%s', job_id, exc)
    return DecideResult(
        job_id=str(parsed_id), node_key=body.node_key,
        resolved="engine" if outcome["outcome"] == "delegated" else "operator",
        status="executing", run_started=run_started,
        outcome=outcome["outcome"], node_status=(outcome.get("record") or {}).get("node_status"),
        # §17.1267 — and FILL them. §17.1266 declared these fields on the model
        # and this construction still named six, so the response carried
        # `reason: null` on a run that had a reason: the same defect one layer up,
        # found by running it rather than by reading the model. A response_model
        # cannot invent a value the handler does not pass.
        executed=outcome.get("executed"), verify=outcome.get("verify"),
        reason=outcome.get("reason"), diagnosis=outcome.get("diagnosis"),
        unknown_outcome=outcome.get("unknown_outcome"),
        confirmed_after_drop=outcome.get("confirmed_after_drop"),
        met_before_drop=outcome.get("met_before_drop"),
        already_met=outcome.get("already_met"),
        evidence=outcome.get("evidence"),
    )


@router.post(
    "/jobs/{job_id}/cancel",
    response_model=CancelJobResult,
    tags=["Management"],
)
async def cancel_job_endpoint(
    job_id: UuidPath,
    body: CancelJobInput | None = None,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.322 — operator-driven cancel for a non-terminal job.

    Symmetric to ``POST /jobs/{job_id}/resume`` (§17.130): resume is
    cancelled→executing; cancel is active→cancelled. Replaces the
    SQL-only drain mechanism §17.321 had to use for the 4 stuck
    ``awaiting_confirmation`` jobs.

    Status codes:
      - 200 + ``CancelJobResult{cancelled=True, was_already_cancelled=False}``
        on a successful active→cancelled flip (any of pending /
        refining / awaiting_confirmation / researching / planning /
        executing / running / blocked / assisted_*)
      - 200 + ``CancelJobResult{cancelled=True, was_already_cancelled=True}``
        when the job was already cancelled; idempotent OK
      - 404 if no job with that ID exists
      - 409 if the job is in a terminal non-cancellable state
        (``completed`` or ``failed``); ``current_status`` in detail
      - 422 on malformed UUID

    §17.2207 — optional body ``{"reason": "...", "superseded_by": "<job id>"}``:
    both are stored on the job and in its ``job_events`` history; without one
    the reason recorded is the operator cancel itself. Pre-v1 the
    ``ideation_workflow._cancel_job`` helper writes
    ``error_summary='client_disconnect'`` for SSE-disconnect paths and
    is unaffected by this endpoint.
    """
    try:
        parsed_id = UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=422, detail="job_id must be a valid UUID") from None
    # §17.810 — ownership gate (404 for non-owner, matching the not-found shape).
    # §17.2120 — BEFORE the broker cancel: a non-owner must not stop another
    # owner's in-flight run and only then be told 404.
    await assert_visible(db, principal, str(parsed_id), detail=f"job not found: {job_id}")
    # §17.1007 — with the run detached from its SSE response (run_broker), a
    # closed tab no longer stops execution, so cancel has to actually stop it.
    # Cancelling the task lets execute_all_nodes' own finally settle the job
    # status; the DB flip below is then the authority for everything else
    # (and still correct when there is no in-flight task to cancel).
    try:
        # §17.2605 — and the job's detached advance chain (research → plan) when one is running
        from app.routers.workflow import advance_key
        await run_broker.cancel(advance_key(str(parsed_id)))
        await run_broker.cancel(str(parsed_id))
        # §17.2495 — and an in-flight assist single-step handoff (its own detached run)
        from app.modules.assist_handoff import cancel_handoff
        await cancel_handoff(str(parsed_id))
    except Exception as exc:  # a cancel must never 500 on the broker
        logger.warning('event="run_broker_cancel_failed" job=%s error=%s', job_id, exc)

    outcome = await cancel_active_job(
        parsed_id, db,
        reason=(body.reason if body else None),
        superseded_by=(str(body.superseded_by) if body and body.superseded_by else None),
    )

    if outcome["outcome"] == "not_found":
        raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
    if outcome["outcome"] == "wrong_status":
        raise HTTPException(
            status_code=409,
            detail={
                "error": "job not cancellable",
                "current_status": outcome["current_status"],
                "reason": (
                    "Terminal jobs (completed / failed) cannot be cancelled. "
                    "Use DELETE /jobs/{id} to hard-delete instead."
                ),
            },
        )
    if outcome["outcome"] == "already_cancelled":
        return CancelJobResult(
            id=str(parsed_id),
            cancelled=True,
            was_already_cancelled=True,
            status_before=outcome["status_before"],
            status_after=outcome["status_after"],
        )
    # outcome == "cancelled" — active→cancelled flip succeeded.
    return CancelJobResult(
        id=str(parsed_id),
        cancelled=True,
        was_already_cancelled=False,
        status_before=outcome["status_before"],
        status_after=outcome["status_after"],
    )


@router.get("/jobs", response_model=JobListResponse, tags=["Management"])
async def list_jobs(
    status: str | None = None,
    q: str | None = None,
    synthesized: bool | None = None,
    # §17.2606 — the published bound IS the check (it said 500 while the handler 422'd above 100)
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Paginated job list with optional status filter and title search.

    Sprint X.9 — ``synthesized`` filter complements the X.6 per-job opt-in:
    ``?synthesized=true`` lists only jobs whose ``compiled_output`` was
    LLM-synthesized (W.7 narrative pass); ``?synthesized=false`` lists
    everything else (heuristic compile, unsynthesized, or not-yet-compiled).
    Omit the param to see all jobs.
    """

    where_clauses = []
    params: dict = {}
    if status:
        if status not in JOB_STATUSES:
            raise HTTPException(status_code=422, detail=f"invalid status: {status}")
        where_clauses.append("j.status = :status")
        params["status"] = status
    if q:
        where_clauses.append("j.title ILIKE :q")
        params["q"] = f"%{q.strip()}%"
    if synthesized is not None:
        where_clauses.append("j.compiled_output_synthesized = :synthesized")
        params["synthesized"] = synthesized

    # §17.810 — ownership scope: a non-admin sees only their own jobs (owner =
    # identity); admin sees all (owner_filter returns ""). NULL-owner legacy
    # rows are therefore hidden from non-admins. owner_filter's fragment leads
    # with " AND ", so strip that and treat it as a standalone clause here.
    owner_clause, owner_params = owner_filter(principal, column="j.owner")
    if owner_clause:
        where_clauses.append(owner_clause.removeprefix(" AND "))
        params.update(owner_params)

    # SAFE: where_clauses contain only bind-parameter placeholders (:status, :q,
    # :synthesized, :principal_owner); all user values flow through `params`
    # dict. Do not interpolate user input into where_clauses directly without
    # enum/whitelist validation first.
    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    total_row = await db.execute(text(f"SELECT COUNT(*) FROM jobs j {where_sql}"), params)  # noqa: S608 — literal clauses, values bound
    total = total_row.scalar() or 0

    params["limit"] = limit
    params["offset"] = offset
    rows = await db.execute(text(f"""
        SELECT j.id, j.title, j.status, j.created_at, j.updated_at,
               j.completed_at, j.parent_job_id, j.component_index,
               COALESCE(n.cnt, 0) AS node_count
        FROM jobs j
        LEFT JOIN (SELECT job_id, COUNT(*) AS cnt FROM dag_nodes GROUP BY job_id) n
          ON n.job_id = j.id
        {where_sql}
        ORDER BY j.updated_at DESC
        LIMIT :limit OFFSET :offset
    """), params)  # noqa: S608 — literal clauses, values bound
    jobs = [
        JobSummary(
            id=str(r.id),
            title=r.title or "",
            status=r.status,
            node_count=r.node_count,
            created_at=r.created_at.isoformat(),
            updated_at=r.updated_at.isoformat(),
            completed_at=r.completed_at.isoformat() if r.completed_at else None,
            # §17.617 (audit #19) — populate the §17.525 decomposition fields so
            # clients can distinguish umbrella/component jobs (were always null).
            parent_job_id=str(r.parent_job_id) if r.parent_job_id else None,
            component_index=r.component_index,
        )
        for r in rows.fetchall()
    ]
    return JobListResponse(jobs=jobs, total=total, limit=limit, offset=offset)


def _json_obj(v):
    """Normalize a JSONB column to a dict/None. A raw ``text()`` read can
    surface JSONB as a Python dict (codec registered) or a JSON string
    (no type info), so coerce defensively — matches dag_generator's
    ``json.loads(research_data)`` and ``mcp_node.parse_tool_config``."""
    if v is None:
        return None
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except (ValueError, TypeError):
            return None
    return v if isinstance(v, dict) else None


@router.get("/jobs/{job_id}", response_model=JobDetailResponse, tags=["Management"])
async def get_job(
    job_id: UuidPath,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Single-job detail incl. the Phase-1 refined brief + feasibility.

    Backs the /ui approval gate (renders ``refined_brief`` + ``feasibility``
    before Approve), and the output/compare views (``deliverable_kind``,
    ``has_compiled_output``). Feasibility is read from
    ``jobs.research_data.feasibility`` where Phase 1 stashes it
    (``ideation_workflow.analyze_and_confirm``); ``refined_brief`` from its
    dedicated column. 404 on a missing job, 422 on a malformed UUID."""
    try:
        UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=422, detail="job_id must be a valid UUID") from None

    # §17.810 — ownership predicate folded into the WHERE so a non-owner gets an
    # identical 404 to a missing job (no existence leak).
    owner_clause, owner_params = owner_filter(principal, column="j.owner")
    row = (await db.execute(
        text(f"""
            SELECT j.id, j.title, j.status, j.input_text,
                   j.refined_brief, j.research_data, j.deliverable_kind,
                   (j.compiled_output IS NOT NULL) AS has_compiled_output,
                   j.created_at, j.updated_at, j.completed_at,
                   j.parent_job_id, j.component_index, j.metadata,
                   (SELECT COUNT(*) FROM dag_nodes WHERE job_id = j.id) AS node_count
            FROM jobs j
            WHERE j.id = :id{owner_clause}
        """),  # noqa: S608 — owner_filter OWNER_COLUMNS
        {"id": job_id, **owner_params},
    )).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail=f"job not found: {job_id}")

    research = _json_obj(row["research_data"]) or {}
    feasibility = research.get("feasibility") if isinstance(research, dict) else None
    # §17.843 — the approval-gate answers as actually received (folded into
    # research_data.brief by research_and_compile); None before confirm.
    research_brief = research.get("brief") if isinstance(research, dict) else None
    user_feedback = (research_brief or {}).get("user_feedback") or None
    return JobDetailResponse(
        id=str(row["id"]),
        title=row["title"] or "",
        status=row["status"],
        input_text=row["input_text"],
        refined_brief=_json_obj(row["refined_brief"]),
        feasibility=feasibility if isinstance(feasibility, dict) else None,
        user_feedback=user_feedback if isinstance(user_feedback, str) else None,
        deliverable_kind=row["deliverable_kind"],
        has_compiled_output=bool(row["has_compiled_output"]),
        node_count=row["node_count"] or 0,
        created_at=row["created_at"].isoformat(),
        updated_at=row["updated_at"].isoformat(),
        completed_at=row["completed_at"].isoformat() if row["completed_at"] else None,
        parent_job_id=str(row["parent_job_id"]) if row["parent_job_id"] else None,
        component_index=row["component_index"],
        metadata=_json_obj(row["metadata"]),
    )


@router.patch("/jobs/{job_id}/brief", response_model=BriefUpdateResponse, tags=["Management"])
async def update_brief(
    job_id: UuidPath,
    body: BriefUpdateInput,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.845 — edit the living project brief (add/remove constraints,
    inventory, goals, outputs; reword the description).

    The brief is the operator-established truth every downstream generation
    reads (§17.844 funnel, DAG generation, execution compile) — circumstances
    change mid-project, so it must be editable. Provided sections REPLACE;
    omitted sections stay. ``user_feedback`` and any other keys are preserved
    verbatim. Both stored copies (jobs.refined_brief + research_data.brief,
    when present) are updated so no reader is left on a stale side."""
    try:
        UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=422, detail="job_id must be a valid UUID") from None
    await assert_visible(db, principal, job_id, detail=f"job not found: {job_id}")
    row = (await db.execute(
        text("SELECT refined_brief, research_data FROM jobs WHERE id = :id"),
        {"id": job_id},
    )).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
    brief = _json_obj(row["refined_brief"]) or {}
    edits = body.model_dump(exclude_none=True)
    # Normalize list sections: strip empties, cap item count/length defensively.
    for k, v in edits.items():
        if isinstance(v, list):
            edits[k] = [str(i).strip()[:500] for i in v if str(i).strip()][:40]
    brief.update(edits)
    research = _json_obj(row["research_data"])
    params = {"id": job_id, "brief": json.dumps(brief)}
    if isinstance(research, dict) and isinstance(research.get("brief"), dict):
        research["brief"] = brief
        await db.execute(
            text("UPDATE jobs SET refined_brief = :brief, research_data = :rd, "
                 "updated_at = NOW() WHERE id = :id"),
            {**params, "rd": json.dumps(research)},
        )
    else:
        await db.execute(
            text("UPDATE jobs SET refined_brief = :brief, updated_at = NOW() "
                 "WHERE id = :id"),
            params,
        )
    await db.commit()
    logger.info("brief_updated: job=%s sections=%s", job_id, sorted(edits.keys()))
    return BriefUpdateResponse(job_id=job_id, refined_brief=brief)


#: §17.2601 — statuses in which a background task (refine, research, planning, the run, an assist turn, the
#: aggregate) is writing the job: never deleted under it. A parked or finished job has none.
WORKING_STATUSES = frozenset({"refining", "researching", "planning", "running", "assisted_running", "aggregating"})


def _still_working(job_id: str, status: str) -> dict:
    return {"error": "the job is still being worked on -- cancel it first, then delete it",
            "current_status": status, "hint": f"POST /jobs/{job_id}/cancel"}


@router.delete("/jobs/{job_id}", response_model=DeleteResponse, tags=["Management"])
async def delete_job(
    job_id: UuidPath,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Hard-delete a job. Cascade removes dag_nodes / execution_logs / artifacts /
    error_logs (FK ON DELETE CASCADE). llm_call_logs rows are unaffected
    (no FK; off-job calls live there too).

    §17.2601 — 409 while the job is being worked on (a detached run in flight, or a status whose background task
    writes the row: ``WORKING_STATUSES``): cancel it first (POST /jobs/{id}/cancel). Deleting under a live run
    let the in-flight step (an LLM call, an approved runner command) finish against a deleted job."""
    try:
        UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=422, detail="job_id must be a valid UUID") from None

    # §17.810 — owner predicate in the DELETE: a non-owner deletes zero rows and
    # gets the same 404 as a missing job.
    owner_clause, owner_params = owner_filter(principal, column="owner")
    params = {"id": job_id, **owner_params}
    # §17.2601 — the in-memory run first (no DB), and the status in the DELETE itself, so a job that is being
    # worked on is never deleted; only an owner who may see it learns why (a non-owner still gets the 404)
    if run_broker.is_running(job_id):
        await assert_visible(db, principal, job_id, detail=f"job not found: {job_id}")
        raise HTTPException(status_code=409, detail=_still_working(job_id, "running"))
    r = await db.execute(
        text(f"DELETE FROM jobs WHERE id = :id{owner_clause} "  # noqa: S608 — owner_filter + sql_status_list
             f"AND status NOT IN ({sql_status_list(WORKING_STATUSES)}) RETURNING id"),
        params,
    )
    if r.fetchone() is None:
        row = (await db.execute(text(f"SELECT status FROM jobs WHERE id = :id{owner_clause}"), params)).fetchone()  # noqa: S608 — owner_filter OWNER_COLUMNS
        await db.rollback()
        if row is None:
            raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
        raise HTTPException(status_code=409, detail=_still_working(job_id, str(row[0])))
    await db.commit()
    # §17.2074 — Postgres cascades; the corpus does not. The job's exemplar (its deliverable, ingested by the
    # flywheel) leaves with it -- in the background, after the commit, fail-soft: Milvus down never fails a delete.
    from app.modules.flywheel import schedule_exemplar_withdrawal
    schedule_exemplar_withdrawal(job_id, reason="job_deleted")
    return DeleteResponse(deleted=True, id=job_id)


@router.patch("/jobs/{job_id}", response_model=JobSummary, tags=["Management"])
async def rename_job(
    job_id: UuidPath,
    body: JobRenameInput,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Rename a job (set title)."""
    try:
        UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=422, detail="job_id must be a valid UUID") from None

    # §17.810 — owner predicate: a non-owner updates zero rows → 404.
    owner_clause, owner_params = owner_filter(principal, column="owner")
    r = await db.execute(text(f"""
        UPDATE jobs SET title = :title, updated_at = NOW()
        WHERE id = :id{owner_clause}
        RETURNING id, title, status, created_at, updated_at, completed_at,
                  parent_job_id, component_index,
                  (SELECT COUNT(*) FROM dag_nodes WHERE job_id = :id) AS node_count
    """), {"id": job_id, "title": body.title, **owner_params})  # noqa: S608 — owner_filter OWNER_COLUMNS
    row = r.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
    await db.commit()
    return JobSummary(
        id=str(row.id), title=row.title, status=row.status,
        node_count=row.node_count or 0,
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
        completed_at=row.completed_at.isoformat() if row.completed_at else None,
        # §17.617 (audit #19) — carry the decomposition fields on the rename response too.
        parent_job_id=str(row.parent_job_id) if row.parent_job_id else None,
        component_index=row.component_index,
    )


@router.get(
    "/jobs/{job_id}/costs",
    response_model=JobCostsResponse,
    tags=["Management"],
)
async def get_job_costs_endpoint(
    job_id: UuidPath,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Sprint J.3.b — aggregate cost + latency for a job.

    Returns total USD spent (computed at insert time, immutable),
    total prompt/completion tokens, total LLM latency, the count of
    LLM calls logged for this job, and a per-(provider, model)
    breakdown sorted by descending cost. Job_ids with no logged
    calls return the zero shape with an empty breakdown — fail-open
    matches the rest of the cost-tracking surface.
    """
    try:
        UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=422, detail="job_id must be a valid UUID") from None

    # §17.810 — ownership gate before reading another user's cost breakdown.
    await assert_visible(db, principal, job_id, detail=f"job not found: {job_id}")

    from app.modules.cost_rollup import get_job_costs
    payload = await get_job_costs(job_id, db)

    # §17.777 — attach the resolved budget (caps + remaining) so operators see
    # the cap next to the spend on every poll. Fail-open: a read error leaves
    # budget None rather than 500ing the costs endpoint.
    budget_block = None
    try:
        from app.modules.cost_budget import get_budget_status, status_to_dict
        budget_block = JobBudgetStatus(**status_to_dict(await get_budget_status(job_id, db)))
    except Exception:
        budget_block = None

    return JobCostsResponse(
        job_id=payload["job_id"],
        total_cost_usd=payload["total_cost_usd"],
        total_prompt_tokens=payload["total_prompt_tokens"],
        total_completion_tokens=payload["total_completion_tokens"],
        total_latency_ms=payload["total_latency_ms"],
        call_count=payload["call_count"],
        by_provider=[JobCostsBreakdownItem(**row) for row in payload["by_provider"]],
        budget=budget_block,
    )


@router.patch(
    "/jobs/{job_id}/synthesis",
    response_model=JobSynthesisOverrideResponse,
    tags=["Management"],
)
async def set_job_synthesis_override(
    job_id: UuidPath,
    body: JobSynthesisOverrideInput,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Sprint X.6 — set the per-job opt-in for the W.7 LLM synthesis pass.

    Body ``{"override": true}`` forces synthesis on for this job;
    ``{"override": false}`` forces it off; ``{"override": null}`` clears
    the override so the job inherits ``settings.compile_synthesis_enabled``.

    The override is read by ``execution_compile._resolve_synthesis_enabled``
    on the next compile pass — set it before ``/execute/all`` (or before
    a final-node retry) for it to take effect on the resulting deliverable.
    """
    try:
        UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=422, detail="job_id must be a valid UUID") from None

    # §17.810 — owner predicate: non-owner updates zero rows → 404.
    owner_clause, owner_params = owner_filter(principal, column="owner")
    r = await db.execute(text(f"""
        UPDATE jobs
           SET compile_synthesis_override = :override,
               updated_at = NOW()
         WHERE id = :id{owner_clause}
        RETURNING id, compile_synthesis_override
    """), {"id": job_id, "override": body.override, **owner_params})  # noqa: S608 — owner_filter OWNER_COLUMNS
    row = r.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
    await db.commit()
    return JobSynthesisOverrideResponse(
        job_id=str(row.id),
        override=row.compile_synthesis_override,
    )


@router.patch(
    "/jobs/{job_id}/budget",
    response_model=JobBudgetResponse,
    tags=["Management"],
)
async def set_job_budget(
    job_id: UuidPath,
    body: JobBudgetInput,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.777 — set per-job token / cost budget overrides.

    Body fields are optional and independent per axis:

      - ``{"token_budget": 500000}`` — cap total tokens for this job.
      - ``{"cost_budget_usd": 2.5}`` — cap USD spend for this job.
      - ``0`` on an axis — unlimited on that axis.
      - ``null`` on an axis — clear the override so the axis inherits the
        settings default (``cost_budget_default_max_*``).
      - *omitting* an axis — leave it unchanged (keyed off ``model_fields_set``).

    Enforcement itself is gated by ``settings.cost_budget_enforcement_enabled``
    (default off) and applied at the node boundary by ``execute_next_node``;
    set the budget BEFORE ``/execute/all`` for it to bound the run. The
    response echoes the stored overrides plus the resolved status (effective
    caps + current spend + remaining).
    """
    try:
        UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=422, detail="job_id must be a valid UUID") from None

    # §17.810 — ownership gate up front; every SQL path below then operates on a
    # job the caller is allowed to touch.
    await assert_visible(db, principal, job_id, detail=f"job not found: {job_id}")

    # Only touch axes the caller actually sent (model_fields_set), so a
    # partial body doesn't clobber the other axis. Both null and a number are
    # meaningful — absence is not.
    sets: dict[str, object] = {}
    if "token_budget" in body.model_fields_set:
        sets["token_budget"] = body.token_budget
    if "cost_budget_usd" in body.model_fields_set:
        sets["cost_budget_usd"] = body.cost_budget_usd

    if sets:
        assignments = ", ".join(f"{col} = :{col}" for col in sets)
        params = {**sets, "id": job_id}
        r = await db.execute(
            text(
                f"UPDATE jobs SET {assignments}, updated_at = NOW() "  # noqa: S608 — literal budget columns
                f"WHERE id = :id RETURNING id"
            ),
            params,
        )
        if r.fetchone() is None:
            raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
        await db.commit()
    else:
        # No-op body — still 404 a missing job so the response is honest.
        exists = await db.execute(text("SELECT id FROM jobs WHERE id = :id"), {"id": job_id})
        if exists.fetchone() is None:
            raise HTTPException(status_code=404, detail=f"job not found: {job_id}")

    # Read back the stored overrides + resolved status for the response.
    row = (await db.execute(
        text("SELECT token_budget, cost_budget_usd FROM jobs WHERE id = :id"),
        {"id": job_id},
    )).mappings().first()

    from app.modules.cost_budget import get_budget_status, status_to_dict
    status = JobBudgetStatus(**status_to_dict(await get_budget_status(job_id, db)))
    return JobBudgetResponse(
        job_id=job_id,
        token_budget=(int(row["token_budget"]) if row and row["token_budget"] is not None else None),
        cost_budget_usd=(float(row["cost_budget_usd"]) if row and row["cost_budget_usd"] is not None else None),
        status=status,
    )


# ---------------------------------------------------------------------------
# §17.1047 — the plan change ledger (plan reconciliation) as a diff, with revert.
# ---------------------------------------------------------------------------

async def _visible_job_or_404(job_id: str, db: AsyncSession, principal: Principal) -> None:
    try:
        UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=422, detail="job_id must be a valid UUID") from None
    owner_clause, owner_params = owner_filter(principal, column="j.owner")
    row = (await db.execute(
        text(f"SELECT j.id FROM jobs j WHERE j.id = :id{owner_clause}"),  # noqa: S608 — owner_filter OWNER_COLUMNS
        {"id": job_id, **owner_params},
    )).first()
    if not row:
        raise HTTPException(status_code=404, detail=f"job not found: {job_id}")


@router.get("/jobs/{job_id}/reconciliation", tags=["Management"])
async def get_job_reconciliation(
    job_id: UuidPath,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1047 — every change the reconciliation triggers (§17.1043–1046)
    applied to this job's plan: trigger, source step, corrections, and per
    node the task text before and after — with which nodes can still be
    reverted (pending, text unchanged since)."""
    await _visible_job_or_404(job_id, db, principal)
    from app.modules.plan_reconcile import list_reconciliation
    entries = await list_reconciliation(db=db, job_id=job_id)
    return {"job_id": job_id, "entries": entries, "count": len(entries)}


@router.post("/jobs/{job_id}/reconciliation/{index}/revert", tags=["Management"])
async def revert_job_reconciliation(
    job_id: UuidPath,
    index: int,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1047 — put back the task text of the nodes an entry rewrote, where
    they are still pending and unchanged since; stamps the entry reverted."""
    await _visible_job_or_404(job_id, db, principal)
    from app.modules.plan_reconcile import revert_reconciliation
    res = await revert_reconciliation(db=db, job_id=job_id, index=index)
    if res.get("error"):
        raise HTTPException(status_code=404, detail=res["error"])
    return {"job_id": job_id, **res}

