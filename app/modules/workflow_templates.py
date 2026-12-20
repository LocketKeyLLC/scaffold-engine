"""§17.3050–3059 — workflow templates: a finished run saved as a reusable, versioned plan.

Every job used to be planned fresh from an idea (ideate → refine → confirm → research → plan → run). A template is
what one successful run already settled, kept so it can be run again with new inputs:

* **what a version captures** (``capture_job``) — the DAG shape as the run finished it (every node the operator kept,
  after their edits: key, title, notes, type, tool and tool config, domain, the model it was assigned, deliverable
  and leaf marks, planned outputs, dependencies — the edges), the refined brief and the request text, the declared
  parameters, and the provenance (source job, engine commit, the model per role and the models the run called). Not
  captured: outputs, evidence, verifier notes and ``optimized_prompt`` (derived per run from the prompt template —
  the new run optimizes its own, with its own values), steps a re-plan superseded.
* **parameters** (``parameterize``) — the job-specific values become typed, named ``<NAME>`` placeholders, the shape
  the rest of the engine already speaks (runbook inputs, the assist resolver, ``safe_placeholder_value``). They are
  found with the engine's own machinery, never a new regex list: the operator's pins (``environment.substitutions``
  and the per-step ones), the system map (a guest's name, id and address), the placeholders the plan already left
  open, and the concrete values the OPERATOR stated in the request and brief (``assist_evidence.extract_specifics``:
  addresses, ports, versions, URLs). A value only the planner wrote is a plan constant and stays.
* **secrets** are never stored: a secret-named pin's value is replaced by its ``<NAME>`` wherever it appears, every
  stored text passes ``redaction.redact_secrets``, a secret parameter has no default and refuses a value at
  instantiate — it is a NAME the run reads from the engine's secret store (``scaffold secrets set``).
* **versions are immutable** (a trigger refuses UPDATE): a later job or an edited DAG is a new version, and two
  versions diff structurally (nodes added / removed / changed, edges, parameters, prompt diffs).
* **instantiate** binds the parameters (each value through ``safe_placeholder_value``, the one check every
  substitution passes) and creates a job at the approval gate (``awaiting_confirmation``) with the plan in place —
  through ``quotas.enforce_new_job`` before the INSERT, like every top-level job, and audited. Approving it runs the
  same chain as any job; research and planning recognise ``metadata.template_instance`` and keep the stored plan
  (``template_plan_ready``) instead of drawing a new one. Every run gate, the concurrency quota and the audit log
  apply as for any job.
* **run history** per version: each instantiated job's status, duration and LLM cost (``llm_call_logs``).
"""
from __future__ import annotations

import copy
import difflib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.authz import Principal, can_access
from app.config import SWITCHABLE_ROLE_FIELDS, VALID_DOMAINS, VALID_TOOLS, settings
from app.modules import audit as _audit

logger = logging.getLogger("scaffold.templates")

#: the parameter shapes a template declares; each non-secret one is checked by ``safe_placeholder_value``
PARAM_TYPES = ("string", "ip", "port", "vmid", "hostname", "url", "version", "secret")
NODE_TYPES = ("task", "decision", "parallel_group", "checkpoint")
#: a template parameter / placeholder name (the engine's ``<SCREAMING_SNAKE>`` shape)
PARAM_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,48}$")
_TOKEN_RE = re.compile(r"<([A-Z][A-Z0-9_]{1,48})>")
_ENV_REF_RE = re.compile(r"\$\{?([A-Z][A-Z0-9_]{1,48})\}?")
_NODE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: node fields whose TEXT is part of the template (values are parameterized in these, never in keys or tools)
_TEXT_NODE_FIELDS = ("title", "description", "prompt_template", "tool_config", "planned_outputs")
_NODE_FIELDS = ("node_key", "title", "description", "node_type", "depends_on", "tool", "tool_config", "domain",
                "prompt_template", "assigned_model", "is_deliverable", "is_output_node", "planned_outputs")
_MIN_VALUE_LEN = 2


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _jsonish(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except (ValueError, TypeError):
            return v
    return v


# ── text walking ───────────────────────────────────────────────────────────
def _map_strings(obj: Any, fn: Callable[[str], str]) -> Any:
    """``obj`` with ``fn`` applied to every string VALUE (dict keys are left alone)."""
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, list):
        return [_map_strings(x, fn) for x in obj]
    if isinstance(obj, dict):
        return {k: _map_strings(v, fn) for k, v in obj.items()}
    return obj


def _strings(obj: Any) -> list[str]:
    out: list[str] = []
    _map_strings(obj, lambda s: out.append(s) or s)
    return out


def _map_shape(shape: dict, fn: Callable[[str], str]) -> dict:
    """Apply ``fn`` to every text of a template shape ``{input_text, brief, nodes}``: the request, the brief and each
    node's text fields — never a node key, a dependency, a tool name, a domain or a model tag."""
    nodes = []
    for n in shape.get("nodes") or []:
        m = dict(n)
        for f in _TEXT_NODE_FIELDS:
            if m.get(f) is not None:
                m[f] = _map_strings(m[f], fn)
        nodes.append(m)
    return {"input_text": _map_strings(shape.get("input_text") or "", fn),
            "brief": _map_strings(shape.get("brief") or {}, fn), "nodes": nodes}


def _shape_texts(shape: dict) -> list[str]:
    out: list[str] = []
    _map_shape(shape, lambda s: out.append(s) or s)
    return out


def _value_re(value: str) -> re.Pattern:
    # a value as a whole token: "10.4.2.7" is not found inside "10.4.2.71", "106" not inside "1060"
    return re.compile(r"(?<![\w.])" + re.escape(value) + r"(?![\w]|\.\d)")


def _replace_value(shape: dict, value: str, name: str) -> tuple[dict, int]:
    rx = _value_re(value)
    hits = 0

    def fn(s: str) -> str:
        nonlocal hits
        new, n = rx.subn(f"<{name}>", s)
        hits += n
        return new
    return _map_shape(shape, fn), hits


def _mentions(shape: dict, value: str) -> bool:
    rx = _value_re(value)
    return any(rx.search(s) for s in _shape_texts(shape))


def placeholders_in(shape: dict) -> list[str]:
    seen: dict[str, None] = {}
    for s in _shape_texts(shape):
        for m in _TOKEN_RE.findall(s):
            seen.setdefault(m, None)
    return list(seen)


# ── parameters ─────────────────────────────────────────────────────────────
def param_type(name: str, hint: str = "") -> str:
    """A parameter's type from its NAME (the kinds ``safe_placeholder_value`` checks) or the value's kind."""
    from app.modules.assist_placeholders import _token_kind
    from app.modules.runbook_inputs import secret_name
    if secret_name(name):
        return "secret"
    kind = _token_kind(name)
    by_kind = {"vmid": "vmid", "port": "port", "ip": "ip", "host": "hostname"}
    if kind in by_kind:
        return by_kind[kind]
    return hint if hint in PARAM_TYPES and hint != "secret" else "string"


def _label(s: str) -> str:
    t = re.sub(r"[^A-Z0-9]+", "_", str(s or "").upper()).strip("_")
    if t and not t[0].isalpha():
        t = "G_" + t
    return t[:32]


def _param(name: str, *, default: Optional[str], source: str, hint: str = "", description: str = "") -> dict:
    t = param_type(name, hint)
    secret = t == "secret"
    return {"name": name, "type": t, "default": None if secret else default,
            "required": secret or default in (None, ""), "secret": secret, "source": source[:200],
            "description": description[:300]}


def _free_name(base: str, taken: set[str]) -> str:
    base = base if PARAM_NAME_RE.match(base) else "VALUE"
    if base not in taken:
        return base
    i = 2
    while f"{base}_{i}" in taken:
        i += 1
    return f"{base}_{i}"


def parameterize(shape: dict, env: Optional[dict]) -> tuple[dict, list[dict]]:
    """Turn the job-specific values in ``shape`` (``{input_text, brief, nodes}``) into ``<NAME>`` parameters.

    Returns ``(templated shape, parameters)``. Sources, in order (a value is claimed once): secret pins (their value
    is replaced and NEVER kept), the operator's pins, per-step pins, the system map, the values the operator's own
    request and brief state, the placeholders the plan already left open, and secret names the steps read from the
    environment (``$NAME``). Every text then passes ``redact_secrets``."""
    from app.modules.assist_evidence import extract_specifics
    from app.modules.redaction import redact_secrets
    from app.modules.runbook_inputs import secret_name

    env = env or {}
    shape = {"input_text": shape.get("input_text") or "", "brief": copy.deepcopy(shape.get("brief") or {}),
             "nodes": copy.deepcopy(shape.get("nodes") or [])}
    params: dict[str, dict] = {}
    claimed: set[str] = set()

    pins: list[tuple[str, str, str]] = []
    subs = env.get("substitutions") or {}
    if isinstance(subs, dict):
        pins += [(str(k), str(v), "pinned in the job's environment ledger") for k, v in subs.items()]
    by_node = env.get("substitutions_by_node") or {}
    if isinstance(by_node, dict):
        for nk, m in by_node.items():
            if isinstance(m, dict):
                pins += [(str(k), str(v), f"learned on step {nk}") for k, v in m.items()]
    pins = [(k.upper(), v.strip(), src) for k, v, src in pins if PARAM_NAME_RE.match(k.upper()) and v is not None]

    # 1. secrets first: the value goes, the NAME stays
    for name, value, src in sorted(pins, key=lambda p: -len(p[1])):
        if not secret_name(name):
            continue
        if len(value) >= _MIN_VALUE_LEN:
            shape, _ = _replace_value(shape, value, name)
        claimed.add(value)
        params.setdefault(name, _param(name, default=None, source=src + " (secret: referenced by name)"))

    # 2. the operator's pins
    for name, value, src in sorted(pins, key=lambda p: -len(p[1])):
        if secret_name(name) or name in params or len(value) < _MIN_VALUE_LEN or value in claimed:
            continue
        shape, hits = _replace_value(shape, value, name)
        if hits or f"<{name}>" in "\n".join(_shape_texts(shape)):
            params[name] = _param(name, default=value, source=src)
            claimed.add(value)

    # 3. the system map: a guest's address, name and id
    state = env.get("system_state") or {}
    for sid, ent in (state.items() if isinstance(state, dict) else []):
        if not isinstance(ent, dict) or str(ent.get("kind") or "") not in ("vm", "ct"):
            continue
        attrs = ent.get("attrs") if isinstance(ent.get("attrs"), dict) else {}
        label = _label(attrs.get("name") or attrs.get("hostname") or f"GUEST_{sid}")
        if not label:
            continue
        ip = str(attrs.get("ip") or "").split("/")[0]
        if ip and ip not in claimed and _mentions(shape, ip):
            name = _free_name(f"{label}_IP", set(params))
            shape, _ = _replace_value(shape, ip, name)
            params[name] = _param(name, default=ip, source=f"system map: {ent.get('kind')} {sid}")
            claimed.add(ip)
        host = str(attrs.get("name") or attrs.get("hostname") or "")
        if len(host) >= 3 and host not in claimed and _mentions(shape, host):
            name = _free_name(f"{label}_HOSTNAME", set(params))
            shape, _ = _replace_value(shape, host, name)
            params[name] = _param(name, default=host, source=f"system map: {ent.get('kind')} {sid}")
            claimed.add(host)
        if str(sid).isdigit() and str(sid) not in claimed:
            # the id is this guest's when the text names it as one ("CT 214"); then every whole-token use of it is
            # (`pct status 214`, `pct exec 214 -- …`)
            rx = re.compile(r"\b(?:VM|CT|LXC|container|guest)\s*(?:#\s*)?" + re.escape(str(sid)) + r"\b", re.I)
            if any(rx.search(s) for s in _shape_texts(shape)):
                name = _free_name(f"{label}_VMID", set(params))
                shape, _ = _replace_value(shape, str(sid), name)
                params[name] = _param(name, default=str(sid), source=f"system map: {ent.get('kind')} {sid}")
                claimed.add(str(sid))

    # 4. the values the operator stated (request + brief): addresses, URLs, ports, versions
    stated = "\n".join([shape["input_text"], *_strings(shape["brief"])])
    found = extract_specifics(stated)
    order = {"url": 0, "ip": 1, "port": 2, "version": 3}
    counters: dict[str, int] = {}
    for item in sorted(found, key=lambda f: order.get(f["kind"], 9)):
        value, kind = str(item["value"]), str(item["kind"])
        if value in claimed or len(value) < _MIN_VALUE_LEN or not _mentions(shape, value):
            continue
        counters[kind] = counters.get(kind, 0) + 1
        base = {"url": "URL", "ip": "IP", "port": "PORT", "version": "VERSION"}.get(kind, "VALUE")
        name = _free_name(f"{base}_{counters[kind]}", set(params))
        shape, _ = _replace_value(shape, value, name)
        params[name] = _param(name, default=value, hint=kind, source=f"stated in the request or brief ({kind})")
        claimed.add(value)

    # 5. the placeholders the plan left open, and the secrets steps read by name
    for name in placeholders_in(shape):
        params.setdefault(name, _param(name, default=None, source="left open in the plan"))
    for s in _shape_texts(shape):
        for name in _ENV_REF_RE.findall(s):
            if secret_name(name) and name not in params:
                params[name] = _param(name, default=None, source="read by name from the environment by a step")

    # 6. nothing that looks like a credential is kept
    shape = _map_shape(shape, lambda s: redact_secrets(s)[0])
    return shape, list(params.values())


# ── the DAG ────────────────────────────────────────────────────────────────
def _clean_node(n: dict, i: int) -> dict:
    out = {f: n.get(f) for f in _NODE_FIELDS}
    out["node_key"] = str(out["node_key"] or "")
    out["title"] = str(out["title"] or "")
    out["node_type"] = str(out["node_type"] or "task")
    out["tool"] = str(out["tool"] or "LLM")
    out["depends_on"] = [str(d) for d in (out["depends_on"] or [])]
    out["tool_config"] = _jsonish(out["tool_config"])
    out["planned_outputs"] = _jsonish(out["planned_outputs"])
    out["is_deliverable"] = bool(out["is_deliverable"])
    out["is_output_node"] = bool(out["is_output_node"])
    out["execution_order"] = i
    return out


def validate_nodes(nodes: Any) -> list[dict]:
    """The nodes of a version, checked and normalized — or 422 naming every problem. Fail closed: an unknown tool,
    type or domain is refused (not defaulted), a dependency must name a node of the version, and the graph must be
    acyclic (``dag_generator._has_cycle``, the planner's own check)."""
    from app.modules.dag_generator import _has_cycle
    errors: list[str] = []
    if not isinstance(nodes, list) or len(nodes) < 1:
        raise HTTPException(status_code=422, detail="a template needs at least one node")
    if len(nodes) > settings.template_max_nodes:
        raise HTTPException(status_code=422, detail=f"a template holds at most {settings.template_max_nodes} nodes")
    out = [_clean_node(n if isinstance(n, dict) else {}, i) for i, n in enumerate(nodes)]
    keys = [n["node_key"] for n in out]
    dup = sorted({k for k in keys if keys.count(k) > 1})
    if dup:
        errors.append(f"duplicate node keys: {', '.join(dup)}")
    for n in out:
        k = n["node_key"]
        if not _NODE_KEY_RE.match(k):
            errors.append(f"node key {k!r}: letters, digits, '_', '.' or '-' (max 64)")
        if not n["title"].strip():
            errors.append(f"{k}: a title is required")
        if n["node_type"] not in NODE_TYPES:
            errors.append(f"{k}: node_type {n['node_type']!r} is not one of {', '.join(NODE_TYPES)}")
        if n["tool"] not in VALID_TOOLS:
            errors.append(f"{k}: tool {n['tool']!r} is not one of {', '.join(sorted(VALID_TOOLS))}")
        if n["domain"] is not None and n["domain"] not in VALID_DOMAINS:
            errors.append(f"{k}: domain {n['domain']!r} is not one of {', '.join(sorted(VALID_DOMAINS))}")
        bad = [d for d in n["depends_on"] if d not in keys or d == k]
        if bad:
            errors.append(f"{k}: depends on unknown or itself: {', '.join(bad)}")
    if not errors and _has_cycle([{"id": n["node_key"], "depends_on": n["depends_on"]} for n in out]):
        errors.append("the dependencies form a cycle")
    if errors:
        raise HTTPException(status_code=422, detail={"error": "invalid_template_dag", "message": "; ".join(errors[:10]),
                                                     "problems": errors[:50]})
    return out


def edges_of(nodes: list[dict]) -> list[list[str]]:
    return [[d, n["node_key"]] for n in nodes for d in (n.get("depends_on") or [])]


# ── capture ────────────────────────────────────────────────────────────────
async def _models_by_role(db: AsyncSession, job_id: str) -> tuple[dict, list[dict]]:
    """The model each switchable role resolved to (with the job's quick-mode map when it ran quick) and the models
    the run actually called (``llm_call_logs``)."""
    from app.modules.profiles import resolve_job_overrides
    roles = {r: str(getattr(settings, r, "") or "") for r in sorted(SWITCHABLE_ROLE_FIELDS)}
    try:
        over = await resolve_job_overrides(job_id, None) or {}
        roles.update({k: str(v) for k, v in over.items() if k in roles and v})
    except Exception as exc:                                        # provenance is best-effort; never block a save
        logger.warning('event="template_roles_unread" job=%s err=%s', job_id, str(exc)[:200])
    used = [dict(r) for r in (await db.execute(text(
        "SELECT model, COALESCE(call_kind, '') AS call_kind, count(*) AS calls FROM llm_call_logs "
        "WHERE job_id = :j GROUP BY model, call_kind ORDER BY calls DESC LIMIT 50"), {"j": job_id})).mappings().all()]
    return roles, used


async def capture_job(db: AsyncSession, job_id: str) -> tuple[dict, list[dict], dict]:
    """``(templated shape, parameters, provenance)`` for a finished job. 404 when it is missing, 409 unless it
    completed with a plan."""
    from app.modules.runbook_inputs import job_environment
    job = (await db.execute(text(
        "SELECT id, title, status, input_text, refined_brief, completed_at, owner, quick_mode, "
        "EXISTS (SELECT 1 FROM assist_sessions s WHERE s.job_id = jobs.id) AS assisted "
        "FROM jobs WHERE id = :j"), {"j": job_id})).mappings().first()
    if job is None:
        raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
    if job["status"] != "completed":
        raise HTTPException(status_code=409, detail=f"only a completed job can be saved as a template "
                                                    f"(this one is {job['status']})")
    rows = [dict(r) for r in (await db.execute(text(
        "SELECT node_key, title, description, node_type, depends_on, tool, tool_config, domain, prompt_template, "
        "assigned_model, is_deliverable, is_output_node, planned_outputs FROM dag_nodes "
        "WHERE job_id = :j AND superseded_by IS NULL ORDER BY execution_order NULLS LAST, node_key"),
        {"j": job_id})).mappings().all()]
    if not rows:
        raise HTTPException(status_code=409, detail="this job has no plan to save")
    keep = {r["node_key"] for r in rows}
    for r in rows:   # a dependency on a superseded step is dropped with the step
        r["depends_on"] = [d for d in (r.get("depends_on") or []) if d in keep]
    nodes = validate_nodes(rows)
    env = await job_environment(db, job_id)
    shape, params = parameterize({"input_text": job["input_text"] or "", "brief": _jsonish(job["refined_brief"]) or {},
                                  "nodes": nodes}, env)
    roles, used = await _models_by_role(db, job_id)
    edits = (await db.execute(text("SELECT count(*) FROM dag_node_edits WHERE job_id = :j"),
                              {"j": job_id})).scalar() or 0
    provenance = {
        "source_job_id": str(job["id"]), "source_job_title": job["title"],
        "source_completed_at": job["completed_at"].isoformat() if job["completed_at"] else None,
        "engine_commit": settings.engine_commit or "unknown",
        "models_by_role": roles, "models_used": used,
        "node_models": {n["node_key"]: n["assigned_model"] for n in nodes if n.get("assigned_model")},
        "operator_edits": int(edits), "assisted": bool(job["assisted"]), "quick_mode": bool(job["quick_mode"]),
        "captured_at": _now(),
    }
    return shape, params, provenance


# ── storage ────────────────────────────────────────────────────────────────
def can_read(principal: Principal, tpl: dict) -> bool:
    return can_access(principal, tpl.get("owner")) or bool(tpl.get("shared"))


def can_write(principal: Principal, tpl: dict) -> bool:
    return can_access(principal, tpl.get("owner"))


async def get_template(db: AsyncSession, principal: Principal, template_id: str, *, write: bool = False) -> dict:
    """The template row, or 404 — the same 404 for a missing one and one the caller may not see (or, for a write, not
    change: a shared template is readable and runnable by everyone, editable only by its owner or an admin)."""
    row = (await db.execute(text(
        "SELECT t.*, (SELECT max(version) FROM workflow_template_versions v WHERE v.template_id = t.id) "
        "AS latest_version FROM workflow_templates t WHERE t.id = :t"), {"t": template_id})).mappings().first()
    tpl = dict(row) if row else None
    if tpl is None or not (can_write(principal, tpl) if write else can_read(principal, tpl)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"template not found: {template_id}")
    return tpl


async def get_version(db: AsyncSession, template_id: str, version: Optional[int] = None) -> dict:
    row = (await db.execute(text(
        "SELECT * FROM workflow_template_versions WHERE template_id = :t "
        "AND (CAST(:v AS integer) IS NULL OR version = CAST(:v AS integer)) ORDER BY version DESC LIMIT 1"),
        {"t": template_id, "v": version})).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"version not found: {version}")
    v = dict(row)
    for k in ("brief", "nodes", "parameters", "provenance"):
        v[k] = _jsonish(v[k])
    return v


def _no_secret_default(params: list[dict]) -> list[dict]:
    """Fail closed: a secret parameter never carries a value, whatever a caller sent."""
    out = []
    for p in params:
        q = dict(p)
        if q.get("secret") or q.get("type") == "secret":
            q.update(type="secret", secret=True, default=None, required=True)
        out.append(q)
    return out


async def _insert_version(db: AsyncSession, template_id: str, *, shape: dict, params: list[dict], provenance: dict,
                          note: str, actor: str) -> dict:
    nodes = shape["nodes"]
    for n in nodes:
        n.pop("execution_order", None)
    row = (await db.execute(text(
        "INSERT INTO workflow_template_versions "
        "(template_id, version, input_text, brief, nodes, parameters, provenance, note, created_by) "
        "SELECT :t, COALESCE(max(version), 0) + 1, :i, CAST(:b AS jsonb), CAST(:n AS jsonb), CAST(:p AS jsonb), "
        "CAST(:pv AS jsonb), :note, :by FROM workflow_template_versions WHERE template_id = :t "
        "RETURNING id, version, created_at"),
        {"t": template_id, "i": shape["input_text"], "b": json.dumps(shape["brief"]), "n": json.dumps(nodes),
         "p": json.dumps(_no_secret_default(params)), "pv": json.dumps(provenance), "note": (note or "")[:2000],
         "by": actor})).mappings().first()
    await db.execute(text("UPDATE workflow_templates SET updated_at = now() WHERE id = :t"), {"t": template_id})
    return {"version_id": str(row["id"]), "version": int(row["version"]), "created_at": row["created_at"]}


async def create_from_job(db: AsyncSession, principal: Principal, *, job_id: str, name: str, description: str = "",
                          shared: bool = False) -> dict:
    """A new template whose version 1 is ``job_id`` as it finished. The caller must own the job (or be an admin)."""
    from app.authz import assert_visible
    await assert_visible(db, principal, job_id, detail=f"job not found: {job_id}")
    shape, params, provenance = await capture_job(db, job_id)
    tid = str((await db.execute(text(
        "INSERT INTO workflow_templates (name, description, owner, shared) VALUES (:n, :d, :o, :s) RETURNING id"),
        {"n": name.strip()[:200], "d": (description or "")[:4000], "o": principal.identity, "s": bool(shared)}
    )).scalar_one())
    ver = await _insert_version(db, tid, shape=shape, params=params, provenance=provenance,
                                note=f"saved from job {job_id}", actor=principal.identity)
    await db.commit()
    await _audit.record("template.create", principal=principal, target_type="template", target_id=tid,
                        detail={"source_job_id": job_id, "version": ver["version"],
                                "parameters": [p["name"] for p in params]})
    logger.info('event="template_created" template=%s job=%s params=%d nodes=%d', tid, job_id, len(params),
                len(shape["nodes"]))
    return {"template_id": tid, **ver}


async def add_version(db: AsyncSession, principal: Principal, template_id: str, *, job_id: Optional[str] = None,
                      nodes: Optional[list] = None, brief: Optional[dict] = None, input_text: Optional[str] = None,
                      parameters: Optional[list] = None, base_version: Optional[int] = None,
                      note: str = "") -> dict:
    """A new immutable version: from a later completed job (captured like version 1), or an edited DAG on top of
    ``base_version`` (default: the latest) — its nodes, brief, request text and declared parameters, each optional."""
    await get_template(db, principal, template_id, write=True)
    if job_id:
        from app.authz import assert_visible
        await assert_visible(db, principal, job_id, detail=f"job not found: {job_id}")
        shape, params, provenance = await capture_job(db, job_id)
        note = note or f"saved from job {job_id}"
    else:
        base = await get_version(db, template_id, base_version)
        raw = {"input_text": base["input_text"] if input_text is None else str(input_text),
               "brief": base["brief"] if brief is None else brief,
               "nodes": validate_nodes(base["nodes"] if nodes is None else nodes)}
        declared = {p["name"]: p for p in (base["parameters"] if parameters is None else parameters)}
        shape, params = _edited_parameters(raw, declared)
        provenance = {**(base.get("provenance") or {}), "edited_from_version": base["version"],
                      "edited_by": principal.identity, "edited_at": _now(),
                      "engine_commit": settings.engine_commit or "unknown"}
        note = note or f"edited from version {base['version']}"
    ver = await _insert_version(db, template_id, shape=shape, params=params, provenance=provenance, note=note,
                                actor=principal.identity)
    await db.commit()
    await _audit.record("template.version", principal=principal, target_type="template", target_id=template_id,
                        detail={"version": ver["version"], "source_job_id": job_id})
    return {"template_id": template_id, **ver}


def _edited_parameters(raw: dict, declared: dict[str, dict]) -> tuple[dict, list[dict]]:
    """An edited version's parameters: the declared ones that are used, each re-typed and checked (a non-secret default
    must pass ``safe_placeholder_value``; a secret one never keeps a default), plus every ``<NAME>`` the edit left open
    as a required string. Credentials in the edited text are redacted like a captured run's."""
    from app.modules.redaction import redact_secrets
    shape = _map_shape(raw, lambda s: redact_secrets(s)[0])
    used = set(placeholders_in(shape))
    out: list[dict] = []
    for name in sorted(used):
        p = declared.get(name) or {}
        if not PARAM_NAME_RE.match(name):
            continue
        t = param_type(name, str(p.get("type") or ""))
        default = p.get("default")
        if t != "secret" and default not in (None, ""):
            ok = check_value(name, t, default)
            if ok is None:
                raise HTTPException(status_code=422, detail=f"parameter {name}: default {default!r} is not a valid {t}")
            default = ok
        out.append(_param(name, default=None if t == "secret" else default, hint=t,
                          source=str(p.get("source") or "declared on an edited version"),
                          description=str(p.get("description") or "")))
    return shape, out


# ── binding ────────────────────────────────────────────────────────────────
_URL_OK = re.compile(r"^https?://[^\s\"'`<>;|&$]{1,190}$")
_VERSION_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,39}$")


def check_value(name: str, ptype: str, value: Any) -> Optional[str]:
    """The value as it may enter the plan, or None. Every value passes ``safe_placeholder_value`` (the one check every
    substitution passes); a URL or version parameter is held to its shape too."""
    from app.modules.assist_placeholders import safe_placeholder_value
    v = safe_placeholder_value(name, value)
    if v is None:
        return None
    if ptype == "url" and not _URL_OK.match(v):
        return None
    if ptype == "version" and not _VERSION_OK.match(v):
        return None
    if ptype in ("port", "vmid") and not v.isdigit():
        return None
    return v


def bind(version: dict, values: Optional[dict]) -> tuple[dict, dict, list[str]]:
    """``(bound shape, the values used, secret names)`` — 422 naming every problem: an unknown parameter, a value for a
    secret (secrets are referenced by name, never passed), a required value missing, a value of the wrong shape."""
    values = dict(values or {})
    params = {p["name"]: p for p in version.get("parameters") or []}
    errors: list[str] = []
    unknown = sorted(set(values) - set(params))
    if unknown:
        errors.append(f"unknown parameter(s): {', '.join(unknown)}")
    used: dict[str, str] = {}
    secrets: list[str] = []
    for name, p in params.items():
        if p.get("secret"):
            secrets.append(name)
            if name in values:
                errors.append(f"{name} is a secret: it is never passed or stored — the run reads it by name from the "
                              f"engine's secret store (scaffold secrets set {name})")
            continue
        raw = values.get(name, p.get("default"))
        if raw is None or str(raw).strip() == "":
            errors.append(f"{name} is required")
            continue
        ok = check_value(name, str(p.get("type") or "string"), raw)
        if ok is None:
            errors.append(f"{name}: {str(raw)[:80]!r} is not a valid {p.get('type') or 'value'}")
            continue
        used[name] = ok
    if errors:
        raise HTTPException(status_code=422, detail={"error": "invalid_parameters", "message": "; ".join(errors),
                                                     "problems": errors})

    def fn(s: str) -> str:
        return _TOKEN_RE.sub(lambda m: used.get(m.group(1), m.group(0)), s)
    shape = _map_shape({"input_text": version.get("input_text") or "", "brief": version.get("brief") or {},
                        "nodes": version.get("nodes") or []}, fn)
    return shape, used, secrets


async def instantiate(db: AsyncSession, principal: Principal, template_id: str, *, version: Optional[int] = None,
                      values: Optional[dict] = None, title: Optional[str] = None) -> dict:
    """A new job from a version with its parameters bound, at the approval gate (``awaiting_confirmation``) with the
    plan in place. Ideation and planning are skipped; approving it runs the job like any other."""
    from app.modules import runner_secrets
    from app.modules.quotas import enforce_new_job
    tpl = await get_template(db, principal, template_id)
    ver = await get_version(db, template_id, version)
    shape, used, secrets = bind(ver, values)
    nodes = validate_nodes(shape["nodes"])
    brief = shape["brief"] if isinstance(shape["brief"], dict) else {}
    meta = {"template_instance": {"template_id": template_id, "version_id": str(ver["id"]),
                                  "version": ver["version"], "name": tpl["name"], "params": used,
                                  "secret_names": secrets},
            "environment": {"substitutions": used}}
    job_title = (title or f"{tpl['name']} (v{ver['version']})").strip()[:200]
    # §17.3033 — the caller's jobs_per_day + LLM spend quota (429 when over), before the row exists
    await enforce_new_job(db, principal)
    job_id = str((await db.execute(text(
        "INSERT INTO jobs (title, input_text, refined_brief, research_data, status, owner, metadata) "
        "VALUES (:t, :i, CAST(:b AS jsonb), CAST(:rd AS jsonb), 'awaiting_confirmation', :o, CAST(:m AS jsonb)) "
        "RETURNING id"),
        {"t": job_title, "i": shape["input_text"] or job_title, "b": json.dumps(brief),
         "rd": json.dumps({"brief": brief, "template": {"template_id": template_id, "version": ver["version"]}}),
         "o": principal.identity, "m": json.dumps(meta)})).scalar_one())
    referenced = {d for n in nodes for d in n["depends_on"]}
    for i, n in enumerate(nodes):
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, description, node_type, status, depends_on, "
            " assigned_model, prompt_template, execution_order, tool, domain, is_output_node, is_deliverable, "
            " tool_config, planned_outputs) "
            "VALUES (:j, :k, :t, :d, :nt, 'pending', :deps, :am, :p, :o, :tool, :dom, :leaf, :deliv, "
            " CAST(:tc AS jsonb), CAST(:po AS jsonb))"),
            {"j": job_id, "k": n["node_key"], "t": n["title"][:500], "d": n.get("description"), "nt": n["node_type"],
             "deps": n["depends_on"], "am": n.get("assigned_model"), "p": n.get("prompt_template"), "o": i,
             "tool": n["tool"], "dom": n.get("domain"), "leaf": n["node_key"] not in referenced,
             "deliv": bool(n.get("is_deliverable")),
             "tc": json.dumps(n["tool_config"]) if n.get("tool_config") is not None else None,
             "po": json.dumps(n["planned_outputs"]) if n.get("planned_outputs") is not None else None})
    await db.execute(text(
        "INSERT INTO workflow_template_runs (job_id, template_id, version_id, params, created_by) "
        "VALUES (:j, :t, :v, CAST(:p AS jsonb), :by)"),
        {"j": job_id, "t": template_id, "v": str(ver["id"]), "p": json.dumps(used), "by": principal.identity})
    await db.commit()
    missing = sorted(set(secrets) - await runner_secrets.stored_names(db, secrets)) if secrets else []
    await _audit.record("template.instantiate", principal=principal, target_type="job", target_id=job_id,
                        detail={"template_id": template_id, "version": ver["version"], "params": sorted(used),
                                "secret_names": secrets})
    logger.info('event="template_instantiated" template=%s version=%s job=%s params=%s', template_id,
                ver["version"], job_id, sorted(used))
    return {"job_id": job_id, "status": "awaiting_confirmation", "template_id": template_id,
            "version": ver["version"], "params": used, "secret_names": secrets, "missing_secrets": missing,
            "node_count": len(nodes)}


# ── the run of an instantiated job ──────────────────────────────────────────
def template_instance(metadata: Any) -> Optional[dict]:
    md = _jsonish(metadata)
    ti = md.get("template_instance") if isinstance(md, dict) else None
    return ti if isinstance(ti, dict) else None


async def template_plan_ready(db: AsyncSession, job_id: str) -> Optional[dict]:
    """§17.3054 — planning for a job a template started: the plan is already stored, so the job moves
    ``planning → executing`` with it instead of drawing a new one (``dag_generator.generate_dag`` calls this first).
    None when the job is not a template instance with its plan (the planner runs as for any job)."""
    from app.modules.job_state import transition
    from app.utils.savepoint import savepoint
    try:
        async with savepoint(db):
            row = (await db.execute(text(
                "SELECT status, metadata, (SELECT count(*) FROM dag_nodes WHERE job_id = j.id) AS n "
                "FROM jobs j WHERE id = :j"), {"j": job_id})).mappings().first()
    except Exception as exc:     # the planner's own read follows; a job it cannot read is not a template run here
        logger.warning('event="template_plan_unread" job=%s err=%s', job_id, str(exc)[:200])
        return None
    ti = template_instance(row["metadata"]) if row else None
    if not ti or not isinstance(row["n"], int) or not row["n"]:
        return None
    if row["status"] not in ("planning", "running"):
        return {"error": f"Job is '{row['status']}', not planning", "job_id": job_id, "http_status": 409,
                "current_status": row["status"]}
    prior = await transition(db, job_id, to="executing", expected_from=("planning", "running"),
                             reason=f"template_plan: version {ti.get('version')} of template {ti.get('template_id')}")
    await db.commit()
    if prior is None:
        return {"error": "the job moved before its plan could start", "job_id": job_id, "http_status": 409}
    logger.info('event="template_plan_used" job=%s template=%s version=%s nodes=%s', job_id, ti.get("template_id"),
                ti.get("version"), row["n"])
    return {"job_id": job_id, "status": "executing", "task_count": int(row["n"]), "from_template": ti,
            "warnings": []}


# ── diff ───────────────────────────────────────────────────────────────────
def _text_diff(a: str, b: str, label: str) -> str:
    return "".join(difflib.unified_diff((a or "").splitlines(keepends=True), (b or "").splitlines(keepends=True),
                                        fromfile=f"{label} (before)", tofile=f"{label} (after)", n=2))


def diff_versions(a: dict, b: dict) -> dict:
    """Structural diff of two versions: nodes added / removed / changed (each changed field, and a unified diff of a
    changed prompt or description), edges added / removed, parameters added / removed / changed, the brief and the
    request text."""
    na = {n["node_key"]: n for n in a.get("nodes") or []}
    nb = {n["node_key"]: n for n in b.get("nodes") or []}
    changed = []
    for k in [k for k in nb if k in na]:
        x, y = na[k], nb[k]
        fields = {f: {"from": x.get(f), "to": y.get(f)} for f in _NODE_FIELDS
                  if f != "node_key" and x.get(f) != y.get(f)}
        if fields:
            diffs = {f: _text_diff(str(x.get(f) or ""), str(y.get(f) or ""), f"{k}.{f}")
                     for f in ("prompt_template", "description", "title") if f in fields}
            changed.append({"node_key": k, "fields": sorted(fields), "changes": fields, "text_diffs": diffs})
    ea = {tuple(e) for e in edges_of(list(na.values()))}
    eb = {tuple(e) for e in edges_of(list(nb.values()))}
    pa = {p["name"]: p for p in a.get("parameters") or []}
    pb = {p["name"]: p for p in b.get("parameters") or []}
    brief_a = json.dumps(a.get("brief") or {}, indent=2, sort_keys=True)
    brief_b = json.dumps(b.get("brief") or {}, indent=2, sort_keys=True)
    return {
        "from_version": a.get("version"), "to_version": b.get("version"),
        "nodes_added": [k for k in nb if k not in na], "nodes_removed": [k for k in na if k not in nb],
        "nodes_changed": changed,
        "edges_added": sorted([list(e) for e in eb - ea]), "edges_removed": sorted([list(e) for e in ea - eb]),
        "parameters_added": sorted(set(pb) - set(pa)), "parameters_removed": sorted(set(pa) - set(pb)),
        "parameters_changed": sorted(k for k in set(pa) & set(pb)
                                     if {f: pa[k].get(f) for f in ("type", "default", "secret")}
                                     != {f: pb[k].get(f) for f in ("type", "default", "secret")}),
        "brief_diff": _text_diff(brief_a, brief_b, "brief") if brief_a != brief_b else "",
        "input_text_diff": _text_diff(a.get("input_text") or "", b.get("input_text") or "", "request")
        if (a.get("input_text") or "") != (b.get("input_text") or "") else "",
    }


# ── run history ────────────────────────────────────────────────────────────
_TERMINAL = ("completed", "failed", "cancelled")


async def run_history(db: AsyncSession, principal: Principal, template_id: str, *,
                      version: Optional[int] = None, limit: int = 50) -> dict:
    """Each version's runs: the instantiated jobs (the caller's own unless admin or template owner), with status,
    duration and attributed LLM cost, and per version the success rate (completed / finished), mean duration of the
    finished runs and total cost."""
    tpl = await get_template(db, principal, template_id)
    every_run = can_write(principal, tpl)       # the owner (or an admin) sees every run; anyone else their own
    rows = [dict(r) for r in (await db.execute(text(
        "SELECT r.job_id, v.version, j.title, j.status, j.owner, j.created_at, j.completed_at, j.updated_at, "
        "  (SELECT COALESCE(sum(cost_usd), 0) FROM llm_call_logs l WHERE l.job_id = r.job_id) AS cost_usd, "
        "  (SELECT count(*) FROM llm_call_logs l WHERE l.job_id = r.job_id) AS llm_calls "
        "FROM workflow_template_runs r JOIN workflow_template_versions v ON v.id = r.version_id "
        "JOIN jobs j ON j.id = r.job_id WHERE r.template_id = :t "
        "AND (CAST(:v AS integer) IS NULL OR v.version = CAST(:v AS integer)) "
        "AND (CAST(:every AS boolean) OR j.owner = :me) ORDER BY r.created_at DESC"),
        {"t": template_id, "v": version, "every": every_run, "me": principal.identity})).mappings().all()]
    by_version: dict[int, dict] = {}
    runs = []
    for r in rows:
        end = r["completed_at"] if r["status"] in _TERMINAL else None
        if end is None and r["status"] in _TERMINAL:
            end = r["updated_at"]
        dur = (end - r["created_at"]).total_seconds() if end else None
        cost = float(r["cost_usd"] or 0)
        runs.append({"job_id": str(r["job_id"]), "version": r["version"], "title": r["title"], "status": r["status"],
                     "owner": r["owner"], "created_at": r["created_at"], "completed_at": r["completed_at"],
                     "duration_s": round(dur, 1) if dur is not None else None, "cost_usd": round(cost, 6),
                     "llm_calls": int(r["llm_calls"] or 0)})
        s = by_version.setdefault(r["version"], {"version": r["version"], "runs": 0, "completed": 0, "failed": 0,
                                                 "cancelled": 0, "running": 0, "_dur": [], "cost_usd": 0.0})
        s["runs"] += 1
        s[r["status"] if r["status"] in _TERMINAL else "running"] += 1
        if dur is not None and r["status"] == "completed":
            s["_dur"].append(dur)
        s["cost_usd"] += cost
    summary = []
    for v in sorted(by_version, reverse=True):
        s = by_version[v]
        finished = s["completed"] + s["failed"] + s["cancelled"]
        d = s.pop("_dur")
        s["success_rate"] = round(s["completed"] / finished, 4) if finished else None
        s["mean_duration_s"] = round(sum(d) / len(d), 1) if d else None
        s["cost_usd"] = round(s["cost_usd"], 6)
        s["mean_cost_usd"] = round(s["cost_usd"] / s["runs"], 6) if s["runs"] else None
        summary.append(s)
    return {"template_id": template_id, "versions": summary, "runs": runs[:max(1, min(int(limit), 500))]}
