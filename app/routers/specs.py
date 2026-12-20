"""
Spec confirmation gate routes (§17.145).

Three endpoints scoped under /specs/:

  POST   /specs/{spec_id}/confirm    — set confirmed_by + confirmed_at = NOW()
  POST   /specs/{spec_id}/unconfirm  — clear confirmed_by + confirmed_at
  GET    /specs/pending              — list specs awaiting confirmation

All routes inherit the global ``Depends(require_api_key)`` mounted on
the app (mirrors the assist router pattern). ``confirmed_by`` is
recorded as the literal string ``"api_key"`` since the orchestrator's
SCAFFOLD_API_KEY auth is anonymous — a future commit can plug in
proper operator identity (e.g. X-User header or token subject) and
backfill the column without a migration.

Why a dedicated endpoint instead of overloading /ideate/confirm: the
ideation /confirm advances a job from ``awaiting_confirmation`` to
``researching``, which is unrelated to whether a separately-extracted
spec has been operator-acknowledged. Coupling them would mean
``/confirm`` does different things depending on hidden state, which
is exactly the surprise the §17.144 strict-envelope design is meant
to avoid.
"""
from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from app.modules.audit import AuditedRoute  # §17.3030 — every mutating route is audited
from sqlalchemy.ext.asyncio import AsyncSession

from app.authz import Principal, assert_visible_by_query, get_principal
from app.database import get_db
from fastapi.responses import PlainTextResponse

from app.schemas import (
    DeviceSizingRead,
    DigitalSizingRead,
    ReportCitationRead,
    ReportConstraintRead,
    ReportRead,
    ReportSimRunRead,
    SpecPendingListResponse,
    SpecRead,
    TopologyCandidateRead,
    TopologySelectionRead,
)
from app.sim.device_sizing import (
    MAX_TOPOLOGY_CANDIDATES,
    SIZING_ITERATIONS_HARD_CAP,
    CandidateIndexError,
    TopologySelectionNotFoundError,
    size_device,
)
from app.sim.digital_sizing import size_digital_device
from app.sim.report import (
    ReportNotAvailableError,
    build_report,
    render_markdown,
)
from app.sim.spec_store import (
    SpecNotFoundError,
    confirm_spec,
    list_pending_confirmations,
    unconfirm_spec,
)
from app.sim.topology_select import select_topologies

# §17.810 — a spec has no owner column; it derives from its parent job
# (specs.job_id → jobs.owner). This router-level dependency gates every
# ``/specs/{spec_id}/*`` route in one place: a non-admin who doesn't own the
# parent job gets a 404, identical to a missing spec. The ``/specs/pending``
# list has no spec_id path param → this no-ops there and scopes its own query.
async def _require_spec_visible(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> None:
    if principal.is_admin:
        return
    sid = request.path_params.get("spec_id")
    if not sid:
        return
    try:
        uuid.UUID(str(sid))
    except (ValueError, AttributeError, TypeError):
        return  # malformed id → let the handler's own 404 path fire
    await assert_visible_by_query(
        db, principal,
        "SELECT j.owner FROM specs s JOIN jobs j ON j.id = s.job_id WHERE s.id = :sid",
        {"sid": str(sid)},
        detail=f"spec {sid} not found",
    )


router = APIRouter(
    route_class=AuditedRoute,
    tags=["Specs"], prefix="/specs",
    dependencies=[Depends(_require_spec_visible)],
)


def _parent_job_visible(param: str, owner_sql: str, what: str):
    """§17.2129 — the ``_require_spec_visible`` twin for the downstream stage
    routers (topology selection → sizing → report). Each row derives its owner
    from the spec's parent job; ``owner_sql`` (a code constant) walks that
    chain for the ``param`` path id. Non-owner → the same 404 as missing."""
    async def _dep(
        request: Request,
        db: AsyncSession = Depends(get_db),
        principal: Principal = Depends(get_principal),
    ) -> None:
        if principal.is_admin:
            return
        rid = request.path_params.get(param)
        if not rid:
            return
        try:
            uuid.UUID(str(rid))
        except (ValueError, AttributeError, TypeError):
            return  # malformed id → the handler's own 422/404 path fires
        await assert_visible_by_query(
            db, principal, owner_sql, {"rid": str(rid)},
            detail=f"{what} {rid} not found",
        )
    return _dep


_SELECTION_OWNER_SQL = (
    "SELECT j.owner FROM topology_selections ts JOIN specs s ON s.id = ts.spec_id "
    "JOIN jobs j ON j.id = s.job_id WHERE ts.id = :rid"
)
_DEVICE_SIZING_OWNER_SQL = (
    "SELECT j.owner FROM device_sizings d JOIN topology_selections ts "
    "ON ts.id = d.topology_selection_id JOIN specs s ON s.id = ts.spec_id "
    "JOIN jobs j ON j.id = s.job_id WHERE d.id = :rid"
)
_DIGITAL_SIZING_OWNER_SQL = (
    "SELECT j.owner FROM digital_sizings d JOIN topology_selections ts "
    "ON ts.id = d.topology_selection_id JOIN specs s ON s.id = ts.spec_id "
    "JOIN jobs j ON j.id = s.job_id WHERE d.id = :rid"
)

def _to_read(spec_row) -> SpecRead:
    return SpecRead(
        id=spec_row.id,
        job_id=spec_row.job_id,
        schema_version=spec_row.schema_version,
        spec_json=spec_row.spec_json,
        spec_sha256=spec_row.spec_sha256,
        confirmed_by=spec_row.confirmed_by,
        confirmed_at=spec_row.confirmed_at,
        created_at=spec_row.created_at,
    )


@router.post("/{spec_id}/confirm", response_model=SpecRead)
async def post_confirm(
    spec_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> SpecRead:
    """Mark a spec as operator-confirmed.

    Idempotent — re-confirming an already-confirmed spec just
    refreshes ``confirmed_at`` and rewrites ``confirmed_by``.
    §17.2608 — ``confirmed_by`` is the caller's identity (it was the
    literal ``api_key`` for everyone), and each confirm / unconfirm is
    appended to ``spec_confirmations`` (who, when, which spec hash).
    """
    try:
        row = await confirm_spec(db, spec_id, confirmed_by=principal.identity)
    except SpecNotFoundError:
        raise HTTPException(status_code=404, detail=f"spec {spec_id} not found") from None
    return _to_read(row)


@router.post("/{spec_id}/unconfirm", response_model=SpecRead)
async def post_unconfirm(
    spec_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> SpecRead:
    """Clear a spec's confirmation columns. Use when a confirmed spec
    needs to be revoked (e.g. a downstream stage flagged a problem and
    the operator wants to extract a fresh spec).

    Idempotent — calling on an already-unconfirmed spec is a no-op.
    """
    try:
        row = await unconfirm_spec(db, spec_id, unconfirmed_by=principal.identity)   # §17.2608
    except SpecNotFoundError:
        raise HTTPException(status_code=404, detail=f"spec {spec_id} not found") from None
    return _to_read(row)


@router.get("/pending", response_model=SpecPendingListResponse)
async def get_pending(
    job_id: uuid.UUID | None = None,
    limit: int = Query(100, ge=1, le=500),  # §17.1068 — a negative limit reached SQL as-is (schemathesis: 500)
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> SpecPendingListResponse:
    """List specs awaiting operator confirmation, oldest first.

    Optional ``job_id`` query parameter scopes the list to a specific
    job; without it the list is global across the deployment. UI
    layers use this to render a "needs your attention" panel.

    §17.810 — a non-admin sees only specs whose parent job they own.
    """
    rows = await list_pending_confirmations(
        db, job_id=job_id, limit=limit,
        owner=None if principal.is_admin else principal.identity,
    )
    items = [_to_read(r) for r in rows]
    return SpecPendingListResponse(pending=items, count=len(items))


@router.post(
    "/{spec_id}/topology-select",
    response_model=TopologySelectionRead,
)
async def post_topology_select(
    spec_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> TopologySelectionRead:
    """Run the topology-selection stage against a confirmed spec.

    The stage retrieves engineering-domain reference chunks, asks the
    configured model to propose 2–4 candidate topologies with
    citations into the retrieval set, hard-rejects any hallucinated
    citation, and persists one ``topology_selections`` row on success.

    Status mapping:
      * 200 — selection persisted; response carries the candidates +
              retrieval audit columns.
      * 404 — spec_id has no row in ``specs``.
      * 409 — spec exists but is not confirmed (or any other
              ``ok=False`` path: RAG empty, LLM failure, hallucinated
              citation, etc.). The body carries ``errors`` so the
              caller can surface the specific reason.
    """
    try:
        result = await select_topologies(spec_id, db=db)
    except SpecNotFoundError:
        raise HTTPException(status_code=404, detail=f"spec {spec_id} not found") from None

    if not result.ok:
        raise HTTPException(
            status_code=409,
            detail={
                "errors": result.errors,
                "rag_chunk_ids": result.rag_chunk_ids,
                "rag_query": result.rag_query,
            },
        )

    if result.selection_id is None:                     # §17.3327 — persisted above, so it has an id
        raise RuntimeError("topology selection was not persisted")
    return TopologySelectionRead(
        id=result.selection_id,
        spec_id=result.spec_id,  # type: ignore[arg-type]
        candidates=[
            TopologyCandidateRead(
                name=c.name,
                description=c.description,
                rationale=c.rationale,
                citations=list(c.citations),
            )
            for c in result.candidates
        ],
        rag_chunk_ids=list(result.rag_chunk_ids),
        rag_query=result.rag_query,
        rag_domain=result.rag_domain,
        model_used=result.model_used,
        # The router doesn't have created_at on the result; fetch from
        # the freshly-inserted row. Cheap single-row lookup; keeps the
        # stage module response-shape-agnostic.
        created_at=await _fetch_created_at(db, result.selection_id),
    )


async def _fetch_created_at(db: AsyncSession, selection_id: uuid.UUID):
    from sqlalchemy import text as _text  # local to avoid leaking
    row = await db.execute(
        _text("SELECT created_at FROM topology_selections WHERE id = :id"),
        {"id": str(selection_id)},
    )
    return row.scalar_one()


# §17.147 — Device-sizing stage. Mounted under /topology-selections/
# because the unit of work is a chosen (spec, topology_candidate)
# pair, not a bare spec.

sizing_router = APIRouter(
    route_class=AuditedRoute,
    tags=["Specs"], prefix="/topology-selections",
    dependencies=[Depends(_parent_job_visible(
        "topology_selection_id", _SELECTION_OWNER_SQL, "topology selection"))],
)


async def _fetch_design_kind_for_selection(
    db: AsyncSession, topology_selection_id: uuid.UUID
) -> str | None:
    """Return the design.kind for the spec referenced by a topology
    selection. Used by the polymorphic size endpoint to dispatch
    between analog and digital sizers. Returns None on missing rows
    so the caller can surface the 404."""
    from sqlalchemy import text as _text
    row = await db.execute(
        _text(
            """
            SELECT spec_json->'design'->>'kind' AS kind
            FROM topology_selections ts
            JOIN specs s ON s.id = ts.spec_id
            WHERE ts.id = :id
            """
        ),
        {"id": str(topology_selection_id)},
    )
    return row.scalar_one_or_none()


@sizing_router.post(
    "/{topology_selection_id}/size",
    response_model=DeviceSizingRead | DigitalSizingRead,
)
async def post_size_device(
    topology_selection_id: uuid.UUID,
    # §17.2598 — bounded: each iteration is one LLM proposal + one simulator run, and the sizers also clamp to
    # settings.device_sizing_max_iterations (the operator's ceiling) for callers that are not this route
    candidate_idx: Annotated[int, Query(ge=0, le=MAX_TOPOLOGY_CANDIDATES - 1)] = 0,
    max_iterations: Annotated[int | None, Query(ge=1, le=SIZING_ITERATIONS_HARD_CAP)] = None,
    db: AsyncSession = Depends(get_db),
):
    """Run the closed-loop sizing stage against a topology candidate.

    Dispatches on ``spec.design.kind`` (§17.152):
      * ``analog_circuit`` → §17.147 ngspice-in-the-loop sizer,
        returns ``DeviceSizingRead``.
      * ``digital_logic`` → §17.152 Verilator-in-the-loop sizer,
        returns ``DigitalSizingRead``.
      * any other kind → 400.

    Always persists an audit row (device_sizings or digital_sizings)
    when the stage gets past the gate checks. The persisted row
    records the attempt — a non-converged sizing carries
    ``converged=False`` and an ``errors`` list explaining why; the
    wider pipeline accepts it as ready only when ``converged=True``.

    Status mapping:
      * 200 — row persisted (caller checks ``converged`` for outcome
              and reads ``kind`` to know which response shape arrived).
      * 400 — candidate_idx out of bounds, or unsupported design.kind.
      * 404 — topology_selection_id not found.
    """
    kind = await _fetch_design_kind_for_selection(db, topology_selection_id)
    if kind is None:
        raise HTTPException(
            status_code=404,
            detail=f"topology_selection {topology_selection_id} not found",
        )

    if kind == "analog_circuit":
        try:
            result = await size_device(
                topology_selection_id,
                db=db,
                candidate_idx=candidate_idx,
                max_iterations=max_iterations,
            )
        except TopologySelectionNotFoundError:
            raise HTTPException(
                status_code=404,
                detail=f"topology_selection {topology_selection_id} not found",
            ) from None
        except CandidateIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if result.sizing_id is None:                    # §17.3327 — persisted above, so it has an id
            raise RuntimeError("device sizing was not persisted")
        created_at = await _fetch_device_sizing_created_at(db, result.sizing_id)
        return DeviceSizingRead(
            id=result.sizing_id,
            spec_id=result.spec_id,  # type: ignore[arg-type]
            topology_selection_id=result.topology_selection_id,  # type: ignore[arg-type]
            candidate_idx=result.candidate_idx,
            converged=result.converged,
            iterations=result.iterations,
            final_params=result.final_params,
            final_netlist=result.final_netlist,
            final_measurements=result.final_measurements,
            sim_run_ids=result.sim_run_ids,
            model_used=result.model_used,
            errors=result.errors,
            created_at=created_at,
        )

    if kind == "digital_logic":
        try:
            d_result = await size_digital_device(
                topology_selection_id,
                db=db,
                candidate_idx=candidate_idx,
                max_iterations=max_iterations,
            )
        except TopologySelectionNotFoundError:
            raise HTTPException(
                status_code=404,
                detail=f"topology_selection {topology_selection_id} not found",
            ) from None
        except CandidateIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if d_result.sizing_id is None:                  # §17.3327 — persisted above, so it has an id
            raise RuntimeError("digital sizing was not persisted")
        created_at = await _fetch_digital_sizing_created_at(db, d_result.sizing_id)
        return DigitalSizingRead(
            id=d_result.sizing_id,
            spec_id=d_result.spec_id,  # type: ignore[arg-type]
            topology_selection_id=d_result.topology_selection_id,  # type: ignore[arg-type]
            candidate_idx=d_result.candidate_idx,
            converged=d_result.converged,
            iterations=d_result.iterations,
            final_params=d_result.final_params,
            final_sv_source=d_result.final_sv_source,
            top_module=d_result.top_module,
            final_measurements=d_result.final_measurements,
            sim_run_ids=d_result.sim_run_ids,
            model_used=d_result.model_used,
            errors=d_result.errors,
            created_at=created_at,
        )

    raise HTTPException(
        status_code=400,
        detail=(
            f"sizing not supported for design.kind={kind!r}; "
            f"expected 'analog_circuit' or 'digital_logic'"
        ),
    )


async def _fetch_device_sizing_created_at(
    db: AsyncSession, sizing_id: uuid.UUID,
):
    from sqlalchemy import text as _text
    row = await db.execute(
        _text("SELECT created_at FROM device_sizings WHERE id = :id"),
        {"id": str(sizing_id)},
    )
    return row.scalar_one()


async def _fetch_digital_sizing_created_at(
    db: AsyncSession, sizing_id: uuid.UUID,
):
    from sqlalchemy import text as _text
    row = await db.execute(
        _text("SELECT created_at FROM digital_sizings WHERE id = :id"),
        {"id": str(sizing_id)},
    )
    return row.scalar_one()


# §17.148 — Report stage. GET-only; pure read-side projection of the
# audit tables. ``?format=markdown`` returns text/markdown; the
# default is structured JSON.

def _doc_to_report_read(doc) -> ReportRead:
    """Lift a ReportDocument into the wire-format Pydantic model.
    Extracted so the analog and digital endpoints share the
    conversion code — DRY guard against drift between the two."""
    return ReportRead(
        report_schema_version=doc.report_schema_version,
        generated_at=doc.generated_at,
        sizing_id=doc.sizing_id,
        spec_id=doc.spec_id,
        topology_selection_id=doc.topology_selection_id,
        candidate_idx=doc.candidate_idx,
        converged=doc.converged,
        iterations=doc.iterations,
        design_name=doc.design_name,
        design_kind=doc.design_kind,
        design_description=doc.design_description,
        spec_schema_version=doc.spec_schema_version,
        constraints=[
            ReportConstraintRead(
                id=c.id, kind=c.kind, description=c.description,
                target=c.target, min=c.min, max=c.max,
                tolerance_pct=c.tolerance_pct, unit=c.unit,
                criticality=c.criticality, measured=c.measured,
                status=c.status,
            )
            for c in doc.constraints
        ],
        interfaces=list(doc.interfaces),
        environment=dict(doc.environment),
        selected_topology=dict(doc.selected_topology),
        citations=[
            ReportCitationRead(
                entry_id=cite.entry_id, title=cite.title,
                snippet=cite.snippet, source_url=cite.source_url,
                available=cite.available,
            )
            for cite in doc.citations
        ],
        final_params=dict(doc.final_params),
        kind=doc.kind,
        final_netlist=doc.final_netlist,
        final_sv_source=doc.final_sv_source,
        top_module=doc.top_module,
        final_measurements=dict(doc.final_measurements),
        sim_runs=[
            ReportSimRunRead(
                sim_run_id=r.sim_run_id, iteration=r.iteration,
                tool=r.tool, tool_version=r.tool_version,
                exit_code=r.exit_code, timed_out=r.timed_out,
                duration_ms=r.duration_ms,
                measurements=dict(r.measurements),
                verdict=r.verdict,
            )
            for r in doc.sim_runs
        ],
        errors=list(doc.errors),
        model_used=doc.model_used,
        formal_verdict=doc.formal_verdict,
        formal_converged=doc.formal_converged,
        formal_mode=doc.formal_mode,
        formal_engine=doc.formal_engine,
        formal_depth=doc.formal_depth,
        formal_depth_reached=doc.formal_depth_reached,
        formal_iterations=doc.formal_iterations,
        formal_properties=doc.formal_properties,
        formal_dut_sha256=doc.formal_dut_sha256,
        formal_delivery=doc.formal_delivery,
    )


async def _render_report(
    sizing_id: uuid.UUID,
    fmt: str,
    expected_kind: str,
    db: AsyncSession,
):
    """Shared handler body for both /device-sizings/{id}/report and
    /digital-sizings/{id}/report. ``expected_kind`` enforces URL ↔ row
    consistency: a request to /device-sizings/{X}/report where X is
    actually in digital_sizings returns 404, and vice-versa."""
    if fmt not in ("json", "markdown", "md"):
        raise HTTPException(
            status_code=400,
            detail=f"unsupported format {fmt!r}; use 'json' or 'markdown'",
        )
    try:
        doc = await build_report(sizing_id, db=db)
    except ReportNotAvailableError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None

    if doc.kind != expected_kind:
        # Caller used the wrong URL prefix for this id. 404 rather
        # than 409 — from the URL's perspective the resource doesn't
        # exist (different table).
        raise HTTPException(
            status_code=404,
            detail=(
                f"sizing {sizing_id} is a {doc.kind!r} row; use the "
                f"matching report endpoint"
            ),
        )

    if fmt in ("markdown", "md"):
        return PlainTextResponse(
            content=render_markdown(doc),
            media_type="text/markdown",
        )

    return _doc_to_report_read(doc)


report_router = APIRouter(
    route_class=AuditedRoute,
    tags=["Specs"], prefix="/device-sizings",
    dependencies=[Depends(_parent_job_visible(
        "sizing_id", _DEVICE_SIZING_OWNER_SQL, "sizing"))],
)


@report_router.get(
    "/{sizing_id}/report",
    responses={
        200: {
            "content": {
                "application/json": {},
                "text/markdown": {},
            }
        }
    },
)
async def get_report(
    sizing_id: uuid.UUID,
    format: str = "json",
    db: AsyncSession = Depends(get_db),
):
    """Render the terminal report for an ANALOG sizing attempt.

    Non-converged sizings are renderable (with a banner) — the report
    is the post-mortem artefact for "why did this attempt fail?",
    not just the success surface.

    Status:
      * 200 — report rendered.
      * 400 — unknown ``format`` (only ``json`` / ``markdown``).
      * 404 — sizing_id missing OR is in ``digital_sizings``
              (use /digital-sizings/{id}/report instead).
    """
    return await _render_report(
        sizing_id, format.lower(), expected_kind="analog", db=db,
    )


# §17.153 — parallel endpoint for digital sizings. Same handler body,
# different URL prefix + kind enforcement. Operators reach the digital
# report by the table the row lives in, not by trial-and-error on the
# analog URL.

digital_report_router = APIRouter(
    route_class=AuditedRoute,
    tags=["Specs"], prefix="/digital-sizings",
    dependencies=[Depends(_parent_job_visible(
        "sizing_id", _DIGITAL_SIZING_OWNER_SQL, "sizing"))],
)


@digital_report_router.get(
    "/{sizing_id}/report",
    responses={
        200: {
            "content": {
                "application/json": {},
                "text/markdown": {},
            }
        }
    },
)
async def get_digital_report(
    sizing_id: uuid.UUID,
    format: str = "json",
    db: AsyncSession = Depends(get_db),
):
    """Render the terminal report for a DIGITAL sizing attempt.

    Same contract as ``/device-sizings/{id}/report`` but for rows
    living in ``digital_sizings``. The response carries
    ``kind='digital'`` and populates ``final_sv_source`` + ``top_module``
    instead of ``final_netlist``.

    Status:
      * 200 — report rendered.
      * 400 — unknown ``format``.
      * 404 — sizing_id missing OR is in ``device_sizings``
              (use /device-sizings/{id}/report instead).
    """
    return await _render_report(
        sizing_id, format.lower(), expected_kind="digital", db=db,
    )
