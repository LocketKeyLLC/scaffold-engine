"""§17.1081 — the engine's optional capabilities, as self-setup walkthroughs.

``GET /setup/recipes`` lists them with their DETECTED status; ``POST
/setup/recipes/{id}/start`` opens the walkthrough as an ordinary job (Phase 1
refine → approve with Assist → guided steps). Mounted in ``app/main.py``;
inherits the global ``Depends(require_api_key)``. Starting a recipe changes
the deployment, so it is admin-only like the models wizard.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from app.modules.audit import AuditedRoute  # §17.3030 — every mutating route is audited
from sqlalchemy.ext.asyncio import AsyncSession

from app.authz import Principal, assert_visible, get_principal, require_admin
import logging

from app.database import get_db
from app.modules import engine_setup
from app.utils.ids import is_uuid

logger = logging.getLogger("scaffold")

router = APIRouter(route_class=AuditedRoute, tags=["Setup"])


#: §17.2597 — what a non-admin key sees of a recipe: the static catalog text and the status word. The detected
#: `status_detail` names the runner, its endpoint and its secret names, and `job_id`/`job_status` point at the
#: admin's walkthrough job — the detail §17.2129 withholds on /setup/runner. Allow-list: a new field stays admin-only.
RECIPE_FIELDS_FOR_ANY_KEY = ("id", "title", "summary", "why_off", "effort", "requires", "status")


def recipe_for(principal: Principal, recipe: dict) -> dict:
    if principal.is_admin:
        return recipe
    return {**{k: recipe.get(k) for k in RECIPE_FIELDS_FOR_ANY_KEY},
            "status_detail": "", "job_id": None, "job_status": None}


@router.get("/setup/recipes")
async def list_setup_recipes(db: AsyncSession = Depends(get_db),
                             principal: Principal = Depends(get_principal)) -> dict:
    """Every optional capability with its live status (on / off / blocked /
    in_progress / manual), the plain-words reason it ships off, and the job
    carrying its walkthrough when one is open.

    §17.2597 — a non-admin key gets the catalog and the status word only (``status_detail`` blank, no job ids):
    the detail describes the operator's machine, as on /setup/runner (§17.2129)."""
    return {"recipes": [recipe_for(principal, r) for r in await engine_setup.list_recipes(db)]}


@router.get("/setup/runner")
async def runner_status(
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> dict:
    """§17.1176 — is a local runner wired to the operator's machine?

    The audit of 2026-09-25 found the console asserting, in three places, that
    "the engine never touches your machine — it has no terminal access, by
    design", while an enabled `pve-runner` row and `mcp_tool_enabled` meant
    `assist_turn._auto_lookup` ran model-authored commands on their Proxmox
    host automatically, twice per turn, without confirmation. No surface said
    so and none offered a way to stop it.

    Read-only: the registry row and the settings flags, plus §17.2313 `reach`
    — whether the runner ANSWERS, one cached probe (`runner_reach`, re-asked
    after `runner_reach_max_age_seconds`, waited on at most 6 s).

    §17.2129 — a non-admin key learns only WHETHER a runner is wired (the
    assist view needs that); the runner's name, endpoint and write-allow list
    describe the operator's machine and stay admin-only. Its ``writes`` read
    disabled: POST /assist/{sid}/run is admin-only (§17.2124), so the console
    must not offer a non-admin a Run button that would 403.
    """
    from app.config import settings
    from app.modules import assist_local_runner as _lr
    spec = None
    try:
        spec = await _lr.runner_spec(db)
    except Exception as exc:
        logger.warning("runner_status_lookup_failed err=%r", exc)
    # §17.1185 — does the runner carry the supervised write channel? One cheap
    # tool listing (cached) + one policy call; None when it does not.
    writes = None
    if spec is not None and settings.mcp_tool_enabled:
        try:
            from app.modules import assist_supervised as _sw
            writes = await _sw.write_policy(spec)
        except Exception as exc:
            logger.warning("runner_write_policy_failed err=%r", exc)
    admin = principal.is_admin
    # §17.2313 — "connected" says a runner is SET UP; `reach` says whether it answered, which is what the
    # console shows. The detail names the machine's address, so it stays admin-only like the endpoint.
    from app.modules import runner_reach as _reach
    reach = await _reach.reach_for(db) if spec is not None else _reach.summary(None, registered=False, paused=False)
    if not admin:
        reach = {**reach, "detail": ""}
    return {
        "reach": reach,
        "connected": spec is not None and settings.mcp_tool_enabled,
        "name": getattr(spec, "name", None) if admin else None,
        "writes": ({"enabled": True, "allow": writes["allow"], "sudo": writes["sudo"]}
                   if writes and admin else {"enabled": False, "allow": [], "sudo": False}),
        "endpoint": getattr(spec, "endpoint", None) if admin else None,
        # what it MAY do, so the console can say it rather than imply it
        "runs": "read-only shell commands, gated before they are sent" if spec else None,
        "auto_lookup": bool(spec is not None and settings.mcp_tool_enabled),
        "mcp_tool_enabled": settings.mcp_tool_enabled,
        # how to stop it, named where the operator can act on it
        "disable_hint": ("Capabilities → “Let the state check run its own commands”, "
                         "or DELETE /mcp/servers/{name}") if spec else None,
    }


@router.post("/setup/recipes/{recipe_id}/start", dependencies=[Depends(require_admin)])
async def start_setup_recipe(
    recipe_id: str,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> dict:
    """Open the walkthrough: returns ``{job_id, status: "refining"}`` — the
    same shape as ``POST /ideate/start`` so the console lands on the job hub."""
    if recipe_id not in engine_setup.BY_ID:
        raise HTTPException(status_code=404, detail=f"unknown setup recipe: {recipe_id}")
    try:
        return await engine_setup.start_recipe(db, recipe_id, owner=principal.identity)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.get("/setup/runner/write_prefixes")
async def runner_write_prefixes(
    job_id: str | None = None,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> dict:
    """§17.1189 — the ``--write-allow`` prefixes a plan's remaining hands-on
    steps would need, read off the plan itself.

    The ``runner_writes`` recipe asks the operator to list them and then shows
    a generic Proxmox example; the engine can read its own plan instead. Each
    entry names the steps that need it, so the operator can allow a prefix for
    a reason and leave the rest out. Deterministic — no model, no outbound
    call, no writes. ``job_id`` defaults to the newest job that is not
    finished. A command on the catastrophic denylist is listed with an empty
    ``prefix`` and ``why`` beginning "never allowed": no list releases it.
    """
    from app.modules import engine_setup as _es
    from app.modules import supervised_runs as _sr
    if job_id:
        # §17.2129 — a named job must be the caller's (404 like a missing one).
        if not is_uuid(job_id):
            raise HTTPException(status_code=422, detail="job_id must be a valid UUID")
        await assert_visible(db, principal, job_id, detail=f"job not found: {job_id}")
    else:
        # §17.1192 — the operator's open BUILD job, not merely the newest open
        # one: a setup walkthrough is newer and has no plan. §17.2129 — and
        # for a non-admin key, the newest of ITS OWN jobs.
        job_id = await _es.open_plan_job(
            db, owner=None if principal.is_admin else principal.identity,
        )
    if not job_id:
        return {"job_id": None, "prefixes": [], "detail": "no open job to read a plan from"}
    prefixes = await _sr.write_prefixes_for_job(db, job_id)
    allowed = [p for p in prefixes if p["prefix"]]
    return {
        "job_id": job_id, "prefixes": prefixes,
        "install_fragment": " ".join(engine_setup.shell_arg(p["prefix"]) for p in allowed),   # §17.2439 — quoted for a root shell
        "detail": (f"{len(allowed)} command prefix(es) would let the engine carry out this plan's remaining "
                   f"hands-on steps" if allowed else
                   "no step still to do carries a command the engine could run"),
    }


# §17.1146 — the target machine fetches the helper FROM the engine (the operator
# has one shell, on the target; scp from the engine host needs a second one).
# Unauthenticated on purpose: it is the Apache-licensed script from the public
# repo, nothing else, and the target has no API key at hand.
@router.get("/setup/runner/local_runner_mcp.py", include_in_schema=False)
async def serve_local_runner_script():
    from pathlib import Path
    from fastapi.responses import FileResponse
    path = Path(__file__).resolve().parents[2] / "scripts" / "local_runner_mcp.py"
    if not path.exists():
        raise HTTPException(status_code=404, detail="local_runner_mcp.py is not shipped in this image")
    return FileResponse(str(path), media_type="text/x-python", filename="local_runner_mcp.py")
