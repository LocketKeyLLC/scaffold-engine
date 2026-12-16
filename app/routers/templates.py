"""§17.3050–3059 — workflow templates: save a finished run, version it, diff it, run it again with new inputs.

Owner-scoped like jobs: a caller sees their own templates and the ``shared`` ones (an admin sees all); only the owner
or an admin changes one. Running a shared template makes a job owned by the caller. The work is in
``app.modules.workflow_templates``.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.authz import Principal, get_principal
from app.database import get_db
from app.modules import audit as _audit
from app.modules import workflow_templates as wt
from app.modules.audit import AuditedRoute
from app.utils.ids import UuidPath

router = APIRouter(route_class=AuditedRoute, tags=["Templates"])


class TemplateParameter(BaseModel):
    name: str = Field(..., pattern=r"^[A-Z][A-Z0-9_]{1,48}$")
    #: string | ip | port | vmid | hostname | url | version | secret
    type: str = "string"
    #: null for a secret (never stored) or a value the caller must give
    default: Optional[str] = None
    required: bool = False
    secret: bool = False
    #: where the value was found (a pin, the system map, the request …)
    source: str = ""
    description: str = ""


class TemplateNode(BaseModel):
    node_key: str
    title: str
    description: Optional[str] = None
    node_type: str = "task"
    depends_on: list[str] = []
    tool: str = "LLM"
    tool_config: Optional[Any] = None
    domain: Optional[str] = None
    prompt_template: Optional[str] = None
    assigned_model: Optional[str] = None
    is_deliverable: bool = False
    is_output_node: bool = False
    planned_outputs: Optional[Any] = None


class TemplateCreateInput(BaseModel):
    job_id: str = Field(..., min_length=1, max_length=64, description="a completed job you own")
    name: str = Field(..., min_length=1, max_length=200)
    description: str = Field("", max_length=4000)
    #: every caller may read and run a shared template; only its owner (or an admin) changes it
    shared: bool = False


class TemplateUpdateInput(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    description: Optional[str] = Field(None, max_length=4000)
    shared: Optional[bool] = None


class TemplateVersionInput(BaseModel):
    """A new version: ``job_id`` (a later completed run, captured like version 1) OR an edited DAG on top of
    ``base_version`` (default: the latest) — any of ``nodes``, ``brief``, ``input_text``, ``parameters``."""
    job_id: Optional[str] = Field(None, max_length=64)
    base_version: Optional[int] = Field(None, ge=1)
    nodes: Optional[list[TemplateNode]] = None
    brief: Optional[dict[str, Any]] = None
    input_text: Optional[str] = Field(None, max_length=100_000)
    parameters: Optional[list[TemplateParameter]] = None
    note: str = Field("", max_length=2000)


class TemplateInstantiateInput(BaseModel):
    #: default: the latest version
    version: Optional[int] = Field(None, ge=1)
    #: NAME → value for the non-secret parameters (a parameter left out takes its default)
    params: dict[str, str] = {}
    title: Optional[str] = Field(None, max_length=200)


class TemplateSummary(BaseModel):
    template_id: str
    name: str
    description: str
    owner: Optional[str] = None
    shared: bool
    latest_version: Optional[int] = None
    created_at: datetime
    updated_at: datetime
    #: whether the caller may change it (owner or admin)
    can_edit: bool = False


class TemplateVersionSummary(BaseModel):
    version: int
    version_id: str
    note: str
    created_by: Optional[str] = None
    created_at: datetime
    node_count: int
    parameter_names: list[str]
    source_job_id: Optional[str] = None


class TemplateDetail(TemplateSummary):
    versions: list[TemplateVersionSummary]


class TemplateVersionOut(BaseModel):
    template_id: str
    version: int
    version_id: str
    note: str
    created_by: Optional[str] = None
    created_at: datetime
    input_text: str
    brief: dict[str, Any]
    nodes: list[dict[str, Any]]
    #: ``[from, to]`` dependency pairs
    edges: list[list[str]]
    parameters: list[TemplateParameter]
    provenance: dict[str, Any]


class TemplateCreated(BaseModel):
    template_id: str
    version: int
    version_id: str
    created_at: datetime


class TemplateInstance(BaseModel):
    job_id: str
    #: the approval gate: approve it (POST /jobs/{id}/approve) to run the stored plan
    status: str
    template_id: str
    version: int
    params: dict[str, str]
    #: secrets the plan reads by name from the engine's secret store
    secret_names: list[str]
    #: of those, the ones the store does not hold yet (store them before approving)
    missing_secrets: list[str]
    node_count: int


class TemplateDiff(BaseModel):
    from_version: int
    to_version: int
    nodes_added: list[str]
    nodes_removed: list[str]
    nodes_changed: list[dict[str, Any]]
    edges_added: list[list[str]]
    edges_removed: list[list[str]]
    parameters_added: list[str]
    parameters_removed: list[str]
    parameters_changed: list[str]
    brief_diff: str
    input_text_diff: str


class TemplateRun(BaseModel):
    job_id: str
    version: int
    title: str
    status: str
    owner: Optional[str] = None
    created_at: datetime
    completed_at: Optional[datetime] = None
    duration_s: Optional[float] = None
    cost_usd: float
    llm_calls: int


class TemplateVersionStats(BaseModel):
    version: int
    runs: int
    completed: int
    failed: int
    cancelled: int
    running: int
    #: completed / finished runs; null before any finished
    success_rate: Optional[float] = None
    mean_duration_s: Optional[float] = None
    cost_usd: float
    mean_cost_usd: Optional[float] = None


class TemplateRunHistory(BaseModel):
    template_id: str
    versions: list[TemplateVersionStats]
    runs: list[TemplateRun]


def _summary(row: dict, principal: Principal) -> dict:
    return {"template_id": str(row["id"]), "name": row["name"], "description": row["description"] or "",
            "owner": row["owner"], "shared": bool(row["shared"]), "latest_version": row.get("latest_version"),
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "can_edit": wt.can_write(principal, row)}


@router.post("/templates", response_model=TemplateCreated, status_code=201)
async def create_template(body: TemplateCreateInput, db=Depends(get_db),
                          principal: Principal = Depends(get_principal)) -> dict:
    """Save a completed job (yours, or any as an admin) as a new template; its run becomes version 1."""
    return await wt.create_from_job(db, principal, job_id=body.job_id, name=body.name,
                                    description=body.description, shared=body.shared)


@router.get("/templates", response_model=list[TemplateSummary])
async def list_templates(
    scope: str = Query("all", pattern="^(all|mine|shared)$",
                       description="all you can see / only yours / only shared ones"),
    q: Optional[str] = Query(None, max_length=200, description="name contains (case-insensitive)"),
    db=Depends(get_db), principal: Principal = Depends(get_principal),
) -> list[dict]:
    """The templates you can see, newest change first: your own and the shared ones (an admin sees every one)."""
    rows = (await db.execute(text(
        "SELECT t.*, (SELECT max(version) FROM workflow_template_versions v WHERE v.template_id = t.id) "
        "AS latest_version FROM workflow_templates t "
        "WHERE (CAST(:admin AS boolean) OR t.owner = :me OR t.shared) "
        "AND (NOT CAST(:mine AS boolean) OR t.owner = :me) AND (NOT CAST(:shared_only AS boolean) OR t.shared) "
        "AND (CAST(:q AS text) IS NULL OR t.name ILIKE CAST(:q AS text)) "
        "ORDER BY t.updated_at DESC LIMIT 500"),
        {"admin": principal.is_admin, "me": principal.identity, "mine": scope == "mine",
         "shared_only": scope == "shared", "q": f"%{q}%" if q else None})).mappings().all()
    return [_summary(dict(r), principal) for r in rows]


@router.get("/templates/{template_id}", response_model=TemplateDetail)
async def get_template(template_id: UuidPath, db=Depends(get_db),
                       principal: Principal = Depends(get_principal)) -> dict:
    """One template and its versions (newest first)."""
    tpl = await wt.get_template(db, principal, template_id)
    rows = (await db.execute(text(
        "SELECT id, version, note, created_by, created_at, jsonb_array_length(nodes) AS node_count, "
        "parameters, provenance->>'source_job_id' AS source_job_id FROM workflow_template_versions "
        "WHERE template_id = :t ORDER BY version DESC"), {"t": template_id})).mappings().all()
    versions = [{"version": r["version"], "version_id": str(r["id"]), "note": r["note"] or "",
                 "created_by": r["created_by"], "created_at": r["created_at"], "node_count": int(r["node_count"] or 0),
                 "parameter_names": [p.get("name") for p in (wt._jsonish(r["parameters"]) or [])],
                 "source_job_id": r["source_job_id"]} for r in rows]
    return {**_summary(tpl, principal), "versions": versions}


@router.patch("/templates/{template_id}", response_model=TemplateSummary)
async def update_template(template_id: UuidPath, body: TemplateUpdateInput, db=Depends(get_db),
                          principal: Principal = Depends(get_principal)) -> dict:
    """Rename, re-describe, share or unshare a template (owner or admin). Its versions never change."""
    await wt.get_template(db, principal, template_id, write=True)
    changes = {"name": body.name.strip() if body.name is not None else None, "description": body.description,
               "shared": body.shared}
    if any(v is not None for v in changes.values()):
        await db.execute(text(
            "UPDATE workflow_templates SET name = COALESCE(CAST(:name AS text), name), "
            "description = COALESCE(CAST(:description AS text), description), "
            "shared = COALESCE(CAST(:shared AS boolean), shared), updated_at = now() WHERE id = :t"),
            {"t": template_id, **changes})
        await db.commit()
        await _audit.record("template.update", principal=principal, target_type="template", target_id=template_id,
                            detail={k: v for k, v in changes.items() if v is not None})
    return _summary(await wt.get_template(db, principal, template_id), principal)


@router.delete("/templates/{template_id}", status_code=204)
async def delete_template(template_id: UuidPath, db=Depends(get_db),
                          principal: Principal = Depends(get_principal)) -> None:
    """Delete a template and its versions (owner or admin). Jobs it started stay."""
    await wt.get_template(db, principal, template_id, write=True)
    await db.execute(text("DELETE FROM workflow_templates WHERE id = :t"), {"t": template_id})
    await db.commit()
    await _audit.record("template.delete", principal=principal, target_type="template", target_id=template_id)


@router.post("/templates/{template_id}/versions", response_model=TemplateCreated, status_code=201)
async def add_template_version(template_id: UuidPath, body: TemplateVersionInput, db=Depends(get_db),
                               principal: Principal = Depends(get_principal)) -> dict:
    """A new immutable version: from a later completed job, or an edited DAG (owner or admin)."""
    if body.job_id and any(x is not None for x in (body.nodes, body.brief, body.input_text, body.parameters)):
        raise HTTPException(status_code=422, detail="give job_id OR an edited DAG (nodes / brief / input_text / "
                                                    "parameters), not both")
    return await wt.add_version(
        db, principal, template_id, job_id=body.job_id,
        nodes=[n.model_dump() for n in body.nodes] if body.nodes is not None else None,
        brief=body.brief, input_text=body.input_text,
        parameters=[p.model_dump() for p in body.parameters] if body.parameters is not None else None,
        base_version=body.base_version, note=body.note)


@router.get("/templates/{template_id}/versions/{version}", response_model=TemplateVersionOut)
async def get_template_version(template_id: UuidPath, version: int, db=Depends(get_db),
                               principal: Principal = Depends(get_principal)) -> dict:
    """One version in full: nodes, edges, brief, request text, parameters, provenance."""
    await wt.get_template(db, principal, template_id)
    v = await wt.get_version(db, template_id, version)
    return {"template_id": template_id, "version": v["version"], "version_id": str(v["id"]), "note": v["note"] or "",
            "created_by": v["created_by"], "created_at": v["created_at"], "input_text": v["input_text"] or "",
            "brief": v["brief"] or {}, "nodes": v["nodes"] or [], "edges": wt.edges_of(v["nodes"] or []),
            "parameters": v["parameters"] or [], "provenance": v["provenance"] or {}}


@router.get("/templates/{template_id}/diff", response_model=TemplateDiff)
async def diff_template_versions(
    template_id: UuidPath,
    from_version: int = Query(..., alias="from", ge=1), to_version: int = Query(..., alias="to", ge=1),
    db=Depends(get_db), principal: Principal = Depends(get_principal),
) -> dict:
    """What changed between two versions: nodes, edges, parameters, prompts, brief."""
    await wt.get_template(db, principal, template_id)
    return wt.diff_versions(await wt.get_version(db, template_id, from_version),
                            await wt.get_version(db, template_id, to_version))


@router.post("/templates/{template_id}/instantiate", response_model=TemplateInstance, status_code=201)
async def instantiate_template(template_id: UuidPath, body: TemplateInstantiateInput, db=Depends(get_db),
                               principal: Principal = Depends(get_principal)) -> dict:
    """Run a version with your parameters: a new job (yours) at the approval gate with the plan in place — no
    ideation, no planning. Approve it like any job; quotas, run gates and the audit log apply."""
    return await wt.instantiate(db, principal, template_id, version=body.version, values=body.params,
                                title=body.title)


@router.get("/templates/{template_id}/runs", response_model=TemplateRunHistory)
async def template_runs(template_id: UuidPath, version: Optional[int] = Query(None, ge=1),
                        limit: int = Query(50, ge=1, le=500), db=Depends(get_db),
                        principal: Principal = Depends(get_principal)) -> dict:
    """Per-version run history: success rate, duration and LLM cost of the jobs each version started."""
    return await wt.run_history(db, principal, template_id, version=version, limit=limit)
