"""§17.174 — workflow endpoints (Phase 1, Phase 2, DAG, Execute, Optimize, Skip, Exec).

Extracted from ``app/main.py`` as part of the §17.174 router refactor.
Endpoint paths, function names, tags, and response_models are
preserved verbatim so the committed ``docs/openapi.json`` snapshot
stays byte-identical post-refactor.

Routes:
  POST /ideas              — submit_idea (Step 10)
  POST /ideate             — ideate_endpoint (Phase 1)
  POST /ideate/confirm     — ideate_confirm_endpoint (Phase 2)
  GET  /dag/{job_id}       — get_dag (Step 18)
  POST /dag                — generate_dag_endpoint (Step 11)
  GET  /exec/status/{job_id} — exec_status
  GET  /exec/nodes/{job_id}  — exec_nodes (§17.471 — per-node output bodies)
  POST /exec/retry         — exec_retry
  POST /optimize           — optimize_endpoint (Step 14)
  POST /execute            — execute_next (Step 15)
  POST /execute/all        — execute_all_endpoint (Step 15, SSE)
  POST /skip               — skip_node_endpoint (Step 15)
"""
import json
import logging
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
    require_admin_for,
)
from app.config import settings
from app.database import async_session, get_db
from app.modules.job_state import transition
from app.modules.dag_generator import generate_dag as _generate_dag
from app.modules.decomposition import (
    MIN_COMPONENTS,
    create_and_run_decomposition,
    extract_components,
)
from app.modules.execution_agent import (
    execute_next_node,
    skip_node,
    retry_failed_node,
    _sse_event,  # §17.855 (F6) — shared SSE frame formatter for /jobs/{id}/advance
)
from app.modules.execution_handler import execution_status, node_outputs
from app.modules import run_broker
from app.modules.idea_refinement import create_ideation_job, refine_idea
from app.modules.idempotency import IdempotencyContext, idempotency_context, run_idempotent
from app.modules.ideation_workflow import (
    analyze_and_confirm,
    get_ideation_slot_sem,
    research_and_compile,
    spawn_phase1_background,
)
from app.modules.profiles import (  # §17.809 — per-job --quick
    mark_job_quick,
    merge_quick_overrides,
    resolve_job_overrides,
)
from app.modules.prompt_optimizer import optimize_prompt
from app.schemas import (
    AdvanceInput,
    ApproveInput,
    ConfirmInput,
    DagInput,
    ExecRetryInput,
    ExecuteNextInput,
    ExecutionResult,
    ReviseInput,
    IdeaInput,
    PromptOptimizeInput,
    PromptOptimizeResult,
    SkipNodeInput,
)
from app.utils.model_validation import _require_valid_models
from app.utils.ids import UuidPath

logger = logging.getLogger("scaffold")

router = APIRouter(route_class=AuditedRoute)


@router.post("/ideas")
async def submit_idea(
    body: IdeaInput,
    db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Step 10: Submit new idea → trigger refinement."""
    # §17.809 — --quick: fast model map + flag the job (see /ideate).
    overrides = (
        merge_quick_overrides(body.model_overrides) if body.quick
        else body.model_overrides
    )
    await _require_valid_models(overrides)
    # §17.442 — bound concurrent ideation requests (router-layer so the job
    # isn't even created until a slot frees). See ideation_global_concurrency.
    # §17.810 — stamp the creating principal as the job owner.
    async with get_ideation_slot_sem():
        result = await refine_idea(body.idea, db, model=body.model, domain=body.domain, model_overrides=overrides, owner=principal.identity)
    if isinstance(result, dict) and "error" in result:
        raise HTTPException(
            status_code=result.get("http_status", 500),
            detail=result["error"],
        )
    if body.quick and isinstance(result, dict):
        await mark_job_quick(result.get("job_id"))
    return result


@router.post("/ideate")
async def ideate_endpoint(
    body: IdeaInput,
    db=Depends(get_db),
    principal: Principal = Depends(get_principal),
    idem: IdempotencyContext | None = Depends(idempotency_context),
):
    """Phase 1: Analyze idea, assess feasibility, halt for confirmation.

    §17.2910 — an ``Idempotency-Key`` makes a retry return the first answer instead of a second job."""
    return await run_idempotent(idem, lambda: _ideate(body, db, principal))


async def _ideate(body: IdeaInput, db, principal: Principal):
    # §17.809 — --quick: run Phase 1 on the fast "quick" model map and flag the
    # job so the later phases (confirm/dag/execute) stay fast without the client
    # having to re-send the map on every turn.
    overrides = (
        merge_quick_overrides(body.model_overrides) if body.quick
        else body.model_overrides
    )
    await _require_valid_models(overrides)
    # §17.442 — bound concurrent ideation requests (see ideation_global_concurrency).
    async with get_ideation_slot_sem():
        result = await analyze_and_confirm(body.idea, db, model=body.model, domain=body.domain, model_overrides=overrides, owner=principal.identity)
    if isinstance(result, dict) and "error" in result:
        raise HTTPException(
            status_code=result.get("http_status", 500),
            detail=result["error"],
        )
    if body.quick and isinstance(result, dict):
        await mark_job_quick(result.get("job_id"))
    return result


#: §17.2596 — one answer for a job that is missing, not finished, or not the caller's: a foreign id must not
#: learn anything (not even its status) from the refusal
BUILDS_ON_REFUSED = "builds_on: job {jid} not found or not completed"


async def _finished_jobs_or_422(db, ids, principal: Principal) -> list[str]:
    """§17.1811 — a job builds only on jobs that finished: their done steps are what its code stands on.

    §17.2596 — and only on jobs the caller may see: the new job's code, prompts and GET /jobs/{id}/code carry the
    builds_on jobs' finished output (engine_source.code_rows), so a foreign id would hand another owner's code to
    this caller. This route is the only writer of ``metadata.builds_on``."""
    out: list[str] = []
    for jid in ids or []:
        own, params = owner_filter(principal)
        status = (await db.execute(text(f"SELECT status FROM jobs WHERE id = :j{own}"),  # noqa: S608 — owner_filter OWNER_COLUMNS
                                   {"j": str(jid), **params})).scalar()
        if status != "completed":
            raise HTTPException(status_code=422, detail=BUILDS_ON_REFUSED.format(jid=jid))
        out.append(str(jid))
    return out


@router.post("/ideate/start")
async def ideate_start_endpoint(
    body: IdeaInput,
    db=Depends(get_db),
    principal: Principal = Depends(get_principal),
    idem: IdempotencyContext | None = Depends(idempotency_context),
):
    """§17.454 — Async kickoff for Phase 1. Creates the job row and returns its
    ``job_id`` immediately, then runs the 100-547s refinement in a background task.

    Lets the native web UI redirect straight to the live job-detail page on submit
    instead of the old hunt-for-your-job-in-a-filtered-list flow. The chat pipeline
    keeps using the synchronous ``POST /ideate``, which returns the full refined
    brief + feasibility in one shot. The model-validation gate runs here so a bad
    override 422s before any row is created.

    §17.2910 — an ``Idempotency-Key`` makes a retry return the first job id instead of creating a second job."""
    return await run_idempotent(idem, lambda: _ideate_start(body, db, principal))


async def _ideate_start(body: IdeaInput, db, principal: Principal):
    # §17.809 — --quick: fast model map + flag the job before the background
    # Phase 1 spawns, so every phase (including this async refine) runs fast.
    overrides = (
        merge_quick_overrides(body.model_overrides) if body.quick
        else body.model_overrides
    )
    await _require_valid_models(overrides)
    builds_on = await _finished_jobs_or_422(db, body.builds_on, principal)      # §17.1811, §17.2596
    # §17.810 — stamp owner at row creation; the background refine reuses this
    # same row (job_id), so ownership is set before Phase 1 even starts.
    job_id = await create_ideation_job(body.idea, db, domain=body.domain, owner=principal.identity)
    if builds_on:
        await db.execute(text(
            "UPDATE jobs SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{builds_on}', CAST(:b AS jsonb)) "
            "WHERE id = :j"), {"b": json.dumps(builds_on), "j": job_id})
        await db.commit()
    if body.quick:
        await mark_job_quick(job_id)
    spawn_phase1_background(
        job_id, body.idea,
        model=body.model, domain=body.domain,
        model_overrides=overrides,
    )
    return {"job_id": job_id, "status": "refining"}


@router.post("/decompose")
async def decompose_endpoint(
    body: IdeaInput,
    db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.526 — split a multi-part idea into an umbrella + component child jobs,
    each run autonomously through the normal pipeline (Phase 1 → grounded Phase 2
    → DAG → execute). Returns the umbrella id + child roll-up immediately.

    If the idea has fewer than ``MIN_COMPONENTS`` separable parts, returns
    ``{"decomposed": false, "components": [...]}`` and creates nothing — the
    caller (the /go auto-chain) then falls back to the single-job ``POST /ideate``.
    The model-validation gate runs before any LLM work or row creation."""
    # §17.531 — server-side kill switch. Operators can disable decomposition
    # regardless of the pipeline's decompose_on_go valve; the caller falls back
    # to the single-job path (no LLM work wasted).
    if not settings.decompose_enabled:
        return {"decomposed": False, "reason": "disabled"}
    await _require_valid_models(body.model_overrides)
    async with get_ideation_slot_sem():
        components = await extract_components(
            body.idea, model_overrides=body.model_overrides,
        )
    if len(components) < MIN_COMPONENTS:
        # §17.530 — distinguish "genuinely one focused build" from "the splitter
        # LLM failed" so the caller/logs aren't blind to an extraction error.
        reason = "single_focus" if components else "extraction_unavailable"
        return {"decomposed": False, "components": components, "reason": reason}
    # §17.615 (audit #36) — serialize the check-and-create so two concurrent
    # /decompose calls can't both observe inflight below the cap and both fan
    # out, overrunning decompose_max_inflight_components. This xact-level advisory
    # lock is held on `db` until create_and_run_decomposition commits (its inserts
    # share this session), covering the whole count→insert critical section, and
    # releases before the background component pipelines spawn.
    await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": 9717615})
    # §17.531 — global fan-out cap: bound the total number of autonomous
    # component pipelines in flight across ALL umbrellas (cost / DoS guard).
    inflight = (await db.execute(
        text("""
            SELECT count(*) FROM jobs
            WHERE job_type = 'component'
              AND status NOT IN ('completed', 'failed', 'cancelled', 'blocked')
        """),
    )).scalar_one()
    if inflight + len(components) > settings.decompose_max_inflight_components:
        raise HTTPException(
            status_code=429,
            detail=(
                f"decomposition capacity reached ({inflight} components in flight, "
                f"cap {settings.decompose_max_inflight_components}); try again later"
            ),
        )
    result = await create_and_run_decomposition(
        body.idea, db, components=components, model_overrides=body.model_overrides,
        owner=principal.identity,
    )
    result["decomposed"] = True
    return result


@router.post("/ideate/revise")
async def ideate_revise_endpoint(
    body: ReviseInput,
    db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1007 — send a brief back for another refinement pass.

    The approval gate offered exactly two verbs: approve, or reject-and-cancel.
    But the most common correct answer at a gate is neither — it is *not yet,
    change this*. With that option missing and the only alternative painted in
    the error colour and labelled with a cancellation, loss aversion did the
    rest: operators approved briefs they had doubts about, because the only way
    out read as throwing the work away.

    This is that third path, and it is genuinely non-destructive: the job keeps
    its id, its history and its ownership, and goes back through the SAME
    Phase-1 machinery that produced the brief in the first place
    (``spawn_phase1_background``, which reuses an existing row —
    ``idea_refinement.refine_idea`` skips its INSERT when handed a ``job_id``).

    The operator's notes are APPENDED to ``input_text`` rather than replacing
    it, for two reasons: the refinement pass needs the original intent as well
    as the correction, and a second revision must build on the first instead of
    silently discarding it. The gate's "Original request" panel then shows the
    accumulated ask, which is the truth about what the engine was told.

    Status codes:
      - 200 ``{job_id, status: "refining", revisions: n}`` on success
      - 404 if no such job (or not visible to this principal)
      - 409 if the job is not at ``awaiting_confirmation`` — revising a job
        that is already researching would race Phase 2 for the same row
      - 422 on malformed UUID or empty notes (schema-enforced)
    """
    try:
        UUID(body.job_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="job_id must be a valid UUID") from None
    await assert_visible(db, principal, body.job_id, detail=f"job not found: {body.job_id}")

    row = (await db.execute(
        text("SELECT status, input_text, metadata FROM jobs WHERE id = :id"),
        {"id": body.job_id},
    )).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail=f"job not found: {body.job_id}")
    if row["status"] != "awaiting_confirmation":
        raise HTTPException(
            status_code=409,
            detail=(
                f"job is {row['status']!r}; only a job waiting at the approval "
                "gate can be sent back for changes"
            ),
        )

    # §17.3058 — a template run's plan is the template's: a re-refined brief would leave the stored plan behind it
    from app.modules.workflow_templates import template_instance
    if template_instance(row["metadata"]):
        raise HTTPException(status_code=409, detail=(
            "this job runs a workflow template's plan: change the template (a new version) or run it with other "
            "parameters, instead of sending the brief back"))

    meta = dict(row["metadata"] or {})
    revisions = int(meta.get("revisions") or 0) + 1
    meta["revisions"] = revisions

    # Cumulative, and labelled so the refinement pass can tell the original ask
    # from the correction rather than reading one run-on paragraph.
    revised_text = (
        f"{(row['input_text'] or '').strip()}\n\n"
        f"--- Revision {revisions} requested by the operator ---\n"
        f"{body.notes.strip()}"
    ).strip()

    # §17.1107 (ledger S-3) — the status flip is a guarded claim on
    # 'awaiting_confirmation' (the 409 above is a read; this is the write that
    # can race a cancel). The payload columns follow in the same transaction.
    moved = await transition(
        db, body.job_id, to="refining", expected_from=("awaiting_confirmation",),
        set_columns={"input_text": revised_text, "refined_brief": None,
                     "error_summary": None, "metadata": json.dumps(meta)},
        reason="revise",
    )
    if moved is None:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="job left the approval gate while the revision was being recorded; reload and retry",
        )
    await db.execute(
        text("""
            UPDATE jobs
               SET research_data = COALESCE(research_data, '{}'::jsonb) - 'feasibility'
             WHERE id = :id
        """),
        {"id": body.job_id},
    )
    await db.commit()

    overrides = body.model_overrides
    await _require_valid_models(overrides)
    spawn_phase1_background(body.job_id, revised_text, model_overrides=overrides)
    logger.info(
        "ideate_revise: job=%s revision=%d notes_preview=%r",
        body.job_id, revisions, body.notes[:80],
    )
    return {"job_id": body.job_id, "status": "refining", "revisions": revisions}


@router.post("/ideate/confirm")
async def ideate_confirm_endpoint(
    body: ConfirmInput,
    db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Phase 2: User confirms -> research -> ingest -> compile -> present workflow."""
    require_admin_for(principal, body.push_to_github, "push to GitHub")   # §17.2124
    # §17.810 — only the job's owner (or an admin) may advance it to Phase 2.
    await assert_visible(db, principal, body.job_id, detail=f"job not found: {body.job_id}")
    # §17.809 — if the job was started with --quick, layer the fast model map.
    overrides = await resolve_job_overrides(body.job_id, body.model_overrides)
    await _require_valid_models(overrides)
    # §17.820 — whitespace-only feedback means "no feedback" (ported from the
    # /web form's normalization; a "  " string would otherwise be folded into
    # the brief as if the user said something).
    feedback = (body.feedback or "").strip() or None
    result = await research_and_compile(
        body.job_id, db,
        user_feedback=feedback,
        push_to_github=body.push_to_github,
        model_overrides=overrides,
    )
    if isinstance(result, dict) and "error" in result:
        raise HTTPException(
            status_code=result.get("http_status", 500),
            detail=result["error"],
        )
    return result


@router.get("/dag/{job_id}")
async def get_dag(
    job_id: UuidPath,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Step 18: Retrieve DAG nodes + job status for a job."""
    try:
        UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    # §17.810 — owner predicate folded into the status probe; a non-owner sees
    # the same "Job not found" as a missing job.
    owner_clause, owner_params = owner_filter(principal, column="owner")
    row = await db.execute(
        text(f"SELECT status FROM jobs WHERE id = :id{owner_clause}"),  # noqa: S608 — owner_filter OWNER_COLUMNS
        {"id": job_id, **owner_params},
    )
    job = row.mappings().first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    nodes = await db.execute(
        text("SELECT node_key, title, status, depends_on, execution_order FROM dag_nodes WHERE job_id = :id ORDER BY execution_order"),
        {"id": job_id},
    )
    return {
        "job_id": job_id,
        "job_status": job["status"],
        "nodes": [dict(r) for r in nodes.mappings()],
    }


@router.post("/dag")
async def generate_dag_endpoint(
    body: DagInput,
    db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Step 11: Generate DAG from refined idea brief."""
    # §17.810 — only the owner (or admin) may plan a job's DAG.
    await assert_visible(db, principal, body.job_id, detail=f"job not found: {body.job_id}")
    # §17.809 — --quick jobs plan on the fast model map too.
    overrides = await resolve_job_overrides(body.job_id, body.model_overrides)
    await _require_valid_models(overrides)
    result = await _generate_dag(body.job_id, db, model=body.model, model_overrides=overrides)
    if isinstance(result, dict) and "error" in result:
        raise HTTPException(
            status_code=result.get("http_status", 500),
            detail=result["error"],
        )
    return result


def advance_key(job_id: str) -> str:
    """§17.2605 — the run_broker key of a job's detached advance chain (research → plan → execute)."""
    return f"advance:{job_id}"


def _strip_event_id(frame: str) -> str:
    """A frame re-published from the execute run carries that run's ``id:`` line; the advance run adds its own."""
    return frame.split("\n", 1)[1] if frame.startswith("id: ") and "\n" in frame else frame


@router.post("/jobs/{job_id}/advance", tags=["Workflow"])
async def advance_job_endpoint(
    job_id: UuidPath,
    body: AdvanceInput,
    request: Request,
    principal: Principal = Depends(get_principal),
):
    """§17.855 (audit F6) — server-side auto-chain, streamed as one SSE response:
    Phase 2 (research + ingest + compile) → plan (generate DAG) → optionally
    execute. Gives curl / CLI / SDK the macro the OWUI pipeline composed
    CLIENT-side (`scaffold_router._handle_confirm`), so those surfaces no longer
    have to call /ideate/confirm, /dag, /execute/all by hand and can't skip a
    step. Ownership-gated up front; each phase runs in its OWN short-lived
    session so no request-pool connection is pinned across the minutes-long run.

    Events: ``advance_phase`` {phase: research|planning} before each phase,
    ``error`` {phase, message} on a phase failure, then either the full
    ``/execute/all`` stream (execute=true) or a terminal ``advance_complete``.

    §17.2605 — the chain is a DETACHED run (run_broker key ``advance:<job_id>``) and this response only
    subscribes: a dropped connection detaches the subscriber instead of cancelling the job with
    ``client_disconnect`` mid-research. Posting again re-attaches (``Last-Event-ID`` resumes);
    POST /jobs/{id}/cancel stops it.
    """
    try:
        UUID(job_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    async with async_session() as _s:
        await assert_visible(_s, principal, job_id, detail=f"job not found: {job_id}")
    overrides = await resolve_job_overrides(job_id, body.model_overrides)
    await _require_valid_models(overrides)
    feedback = (body.feedback or "").strip() or None

    async def _stream():
        # Phase 2 — research → ingest → compile.
        yield _sse_event("advance_phase", {"job_id": job_id, "phase": "research"})
        async with async_session() as db:
            res = await research_and_compile(
                job_id, db, user_feedback=feedback, model_overrides=overrides,
            )
        if isinstance(res, dict) and "error" in res:
            yield _sse_event("error", {
                "job_id": job_id, "phase": "research",
                "message": res["error"], "http_status": res.get("http_status", 500),
            })
            return
        # Plan — generate the DAG (no execution).
        yield _sse_event("advance_phase", {"job_id": job_id, "phase": "planning"})
        async with async_session() as db:
            dag = await _generate_dag(job_id, db, model_overrides=overrides)
            if not (isinstance(dag, dict) and "error" in dag):
                # §17.2282 — the steps the plan PERSISTED. A fresh plan's result carries ``task_count`` (the
                # planner's tasks, before the ASK steps are added), never ``node_count``, so this read null live
                # (2026-12-08: 20 steps planned, ``node_count: null``).
                node_count = (await db.execute(
                    text("SELECT count(*) FROM dag_nodes WHERE job_id = :j"), {"j": job_id})).scalar()
        if isinstance(dag, dict) and "error" in dag:
            yield _sse_event("error", {
                "job_id": job_id, "phase": "planning",
                "message": dag["error"], "http_status": dag.get("http_status", 500),
            })
            return
        if body.execute:
            # §17.2130 — the run is detached (run_broker) and this stream only
            # subscribes: closing the tab no longer cancels it, and
            # POST /jobs/{id}/cancel can stop it.
            run = run_broker.start_job(job_id, model_overrides=overrides)
            async for chunk in run_broker.subscribe(run):
                yield _strip_event_id(chunk)
        else:
            yield _sse_event("advance_complete", {
                "job_id": job_id, "status": "planned",
                "node_count": node_count,
            })

    # §17.2605 — detached: the chain runs to its end whoever is listening (idempotent: a live chain is attached to)
    chain = run_broker.start(advance_key(job_id), _stream)
    return StreamingResponse(
        run_broker.subscribe(chain, last_event_id=request.headers.get("last-event-id")),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


@router.post("/jobs/{job_id}/approve", tags=["Workflow"])
async def approve_job_endpoint(
    job_id: UuidPath,
    body: ApproveInput,
    principal: Principal = Depends(get_principal),
):
    """§17.1036 — approve the gate and let the SERVER run the chain, detached.

    The SPA used to run `await /ideate/confirm` then `await /dag` from the
    browser; closing the tab between the two stranded the job in `planning`
    with no plan and nothing to restart it. This starts research → plan →
    (assist | execute) as a background task that survives the client, records
    its phase in `jobs.metadata.advance_chain`, and is idempotent: a live chain
    is reported, a phase whose outcome exists is skipped. Poll
    GET /jobs/{id}/approve (or /jobs/{id}) for progress.
    """
    try:
        UUID(job_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    require_admin_for(principal, body.push_to_github, "push to GitHub")   # §17.2124
    async with async_session() as _s:
        await assert_visible(_s, principal, job_id, detail=f"job not found: {job_id}")
    overrides = await resolve_job_overrides(job_id, body.model_overrides)
    await _require_valid_models(overrides)
    from app.modules.advance_chain import start_advance_chain
    return await start_advance_chain(
        job_id, feedback=(body.feedback or "").strip() or None,
        model_overrides=overrides, assist=body.assist, execute=body.execute,
        push_to_github=body.push_to_github, source="api",
    )


@router.get("/jobs/{job_id}/approve", tags=["Workflow"])
async def approve_job_state_endpoint(
    job_id: UuidPath,
    principal: Principal = Depends(get_principal),
):
    """§17.1036 — the detached approval chain's state for a job."""
    try:
        UUID(job_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    async with async_session() as _s:
        await assert_visible(_s, principal, job_id, detail=f"job not found: {job_id}")
    from app.modules.advance_chain import chain_state
    return await chain_state(job_id)


@router.get("/exec/statuses")
async def exec_statuses(
    ids: str = Query(..., description="comma-separated job ids (max 50)"),
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1118 (Phase 1 ledger U-10) — execution state for SEVERAL jobs in one
    round trip. The dashboard polled `/exec/status/{id}` once per executing job
    every 10 s (N+1). Same per-job payload as `/exec/status/{id}` (including
    `detached_running`); ids that are invalid, not visible to the principal, or
    have no execution state are listed under `missing` rather than failing the
    whole call."""
    raw = [s.strip() for s in (ids or "").split(",") if s.strip()]
    if not raw:
        raise HTTPException(status_code=400, detail="ids is required")
    if len(raw) > 50:
        raise HTTPException(status_code=400, detail="at most 50 ids per call")
    statuses: dict[str, dict] = {}
    missing: list[str] = []
    for jid in dict.fromkeys(raw):          # de-duplicate, keep order
        try:
            parsed = UUID(jid)
        except ValueError:
            missing.append(jid)
            continue
        try:
            await assert_visible(db, principal, str(parsed), detail="not visible")
        except HTTPException:
            missing.append(jid)
            continue
        result = await execution_status(parsed, db)
        if "error" in result:
            missing.append(jid)
            continue
        result["detached_running"] = run_broker.is_running(str(parsed))
        statuses[str(parsed)] = result
    return {"statuses": statuses, "missing": missing}


@router.get("/exec/status/{job_id}")
async def exec_status(
    job_id: UuidPath,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Get execution state for a job."""
    try:
        parsed_id = UUID(job_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    # §17.810 — ownership gate before revealing execution state.
    await assert_visible(db, principal, str(parsed_id), detail=f"job not found: {job_id}")
    result = await execution_status(parsed_id, db)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    # §17.1007 — is a DETACHED run actually in flight for this job right now?
    #
    # `job_status == "running"` alone cannot answer that: after a process
    # restart the row still says running while no task exists. The client needs
    # the difference, because attaching to a live run is pure observation while
    # "starting" one is an action nobody asked for on page load.
    result["detached_running"] = run_broker.is_running(str(parsed_id))
    return result


@router.get("/exec/events/{job_id}")
async def exec_events(
    job_id: UuidPath,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1009 — the event log of a run that is no longer in flight.

    A detached run dies with its process, and its in-memory frame buffer with
    it, so an engine restart mid-run left the operator with "failed:
    interrupted by a restart" and no account of what the run had done. Frames
    are mirrored to Redis as they are produced; this serves them back.

    Not a substitute for `/exec/status`: node state lives in Postgres and is
    authoritative. This is the narrative — which nodes started, what failed and
    why — for a run nobody was watching when it stopped.

    An empty list means "no record" (Redis down, or the log expired), never
    "nothing happened", and the client must not render it as the latter.
    """
    try:
        parsed_id = UUID(job_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    await assert_visible(db, principal, str(parsed_id), detail=f"job not found: {job_id}")
    frames = await run_broker.replay(str(parsed_id))
    return {
        "job_id": str(parsed_id),
        "frames": frames,
        "detached_running": run_broker.is_running(str(parsed_id)),
    }


@router.get("/exec/nodes/{job_id}")
async def exec_nodes(
    job_id: UuidPath,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.471 — per-node output text (T1..Tn) for a job.

    Distinct from ``/exec/status``, which is summary-only (counts + node
    statuses, no output bodies). Backs the scaffold_router
    ``/results <job_id> nodes`` view so operators can pull up every
    node's full work product, not just the compiled deliverable — which
    ``execution_compile`` Strategy 0 limits to the ``is_output_node`` DAG
    leaves, dropping every interior node from a multi-leaf job.
    """
    try:
        parsed_id = UUID(job_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    # §17.810 — ownership gate before revealing per-node outputs.
    await assert_visible(db, principal, str(parsed_id), detail=f"job not found: {job_id}")
    result = await node_outputs(parsed_id, db)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.post("/exec/retry")
async def exec_retry(
    body: ExecRetryInput,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Reset a failed node to pending for retry."""
    if not body.job_id or not body.node_key:
        raise HTTPException(status_code=400, detail="Missing job_id or node_key")
    try:
        parsed_id = UUID(body.job_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    # §17.810 — only the owner (or admin) may retry a node on the job.
    await assert_visible(db, principal, str(parsed_id), detail=f"job not found: {body.job_id}")
    result = await retry_failed_node(parsed_id, body.node_key, db)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/optimize", response_model=PromptOptimizeResult, tags=["Step 14"])
async def optimize_endpoint(body: PromptOptimizeInput):
    """Step 14: Optimize a prompt — strip filler, reduce tokens, verify intent, score clarity."""
    result = await optimize_prompt(
        prompt=body.prompt,
        model_optimizer=body.model_optimizer,
        model_verifier=body.model_verifier,
        skip_verify=body.skip_verify,
        model_overrides=body.model_overrides,
    )
    return PromptOptimizeResult(**result.__dict__)


@router.post("/execute", response_model=ExecutionResult, tags=["Step 15"])
async def execute_next(
    body: ExecuteNextInput,
    principal: Principal = Depends(get_principal),
):
    """Step 15: Execute the next pending DAG node for a job.

    No request-scoped DB dependency: execute_next_node manages its own
    short-lived sessions, and the §17.810 ownership check opens its own.
    """
    # §17.810 — ownership gate. Own a short-lived session for the check so no
    # request-scoped connection is held across node execution. A malformed id is
    # left to execute_next_node's own error handling (skip the check).
    try:
        parsed_id = UUID(body.job_id)
    except (ValueError, TypeError, AttributeError):
        parsed_id = None
    if parsed_id is not None:
        async with async_session() as _s:
            await assert_visible(_s, principal, str(parsed_id), detail=f"job not found: {body.job_id}")
            # §17.2140 — one executor per job. A single step beside a live run claimed the next node next to it
            # (execute_next_node accepts a `running` job because the run's own loop calls it): two executors on one
            # job. A detached run in this process, or a job whose status says a run owns it (a run started from
            # MCP, crash-resume, the advance chain), is answered 409; Run attaches to that run instead.
            _now = (await _s.execute(text("SELECT status FROM jobs WHERE id = :j"), {"j": str(parsed_id)})).scalar()
            if run_broker.is_running(str(parsed_id)) or _now == "running":
                raise HTTPException(status_code=409, detail={
                    "error": "a run is executing this job; one step cannot run beside it",
                    "current_status": _now,
                    "next": "watch or attach to the run (POST /execute/all), or stop it (POST /jobs/{id}/cancel)",
                })
    # §17.809 — --quick jobs execute on the fast model map.
    overrides = await resolve_job_overrides(body.job_id, body.model_overrides)
    await _require_valid_models(overrides)
    result = await execute_next_node(
        job_id=body.job_id,
        skip_optimize=body.skip_optimize,
        skip_verify=body.skip_verify,
        model_overrides=overrides,
    )
    # Parity with /ideas, /dag, /rag: convert dict-error responses to a real
    # HTTP error so clients can dispatch on status code instead of having to
    # inspect the body. ExecutionResult lets ``error`` flow through; callers
    # that want soft failure can read execution_status() instead.
    if isinstance(result, dict) and result.get("status") == "failed" and result.get("error"):
        raise HTTPException(
            status_code=result.get("http_status", 500),
            detail=result["error"],
        )
    return result


@router.post("/execute/all", tags=["Step 15"])
async def execute_all_endpoint(
    body: ExecuteNextInput,
    request: Request,
    principal: Principal = Depends(get_principal),
):
    """Execute all DAG nodes in sequence, streaming SSE events.
    Auto-generates DAG if none exists.  Failed nodes are skipped;
    downstream nodes blocked by failures are reported at the end.
    """
    # §17.470 — validate the id BEFORE streaming, mirroring exec_status above.
    # Without this, a non-UUID job_id reaches the first asyncpg query inside
    # execute_all_nodes and its raw DataError ("invalid input for query argument
    # $1: ...") leaks to the client as an execution_failed SSE event.
    try:
        UUID(body.job_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    # §17.810 — ownership gate BEFORE we start streaming (own short-lived session
    # so no connection is held across the whole SSE run).
    async with async_session() as _s:
        await assert_visible(_s, principal, body.job_id, detail=f"job not found: {body.job_id}")
    # §17.809 — --quick jobs execute every node on the fast model map.
    overrides = await resolve_job_overrides(body.job_id, body.model_overrides)
    await _require_valid_models(overrides)
    # §17.1007 — the run is a background task; this response only SUBSCRIBES to
    # it. Before this, the response *was* the run: a disconnect cancelled the
    # generator, whose finally marked the job cancelled, so a 10-25 minute
    # autonomous run was hostage to a browser tab. Closing the tab now drops a
    # subscriber and nothing else; reconnecting re-attaches (and the client
    # re-seeds durable node state from /exec/status). Stopping a run is an
    # explicit act again: POST /jobs/{id}/cancel.
    #
    # start() is idempotent per job, so two tabs pressing Run, or a reconnect
    # racing the original request, attach to ONE run instead of executing the
    # DAG twice.
    #
    # §17.2134 — a reconnecting client sends Last-Event-ID and resumes after
    # the last event it rendered.
    # The broker key is the canonical id, the same one POST /jobs/{id}/cancel uses.
    run = run_broker.start_job(str(UUID(body.job_id)), model_overrides=overrides)
    return StreamingResponse(
        run_broker.subscribe(run, last_event_id=request.headers.get("last-event-id")),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},  # disable nginx buffering
    )


@router.post("/skip", response_model=ExecutionResult, tags=["Step 15"])
async def skip_node_endpoint(
    body: SkipNodeInput,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Step 15: Skip a specific DAG node."""
    # §17.810 — ownership gate. body.job_id is a UUID-validated field on the
    # schema, so it is safe to hand straight to assert_visible.
    await assert_visible(db, principal, body.job_id, detail=f"job not found: {body.job_id}")
    # §17.2065 — the skip settles the job and records why (body.reason) and who (the caller's identity)
    return await skip_node(job_id=body.job_id, node_key=body.node_key, db=db,
                           reason=body.reason, by=principal.identity)
