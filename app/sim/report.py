"""
Report stage — the engineering-design pipeline's terminal renderer.

**Defining invariant:** the report is regenerable from the audit
tables alone. No LLM, no new data, no judgement calls beyond
"classify this measurement against this constraint." Same input rows
through the same code produce byte-identical output. That's what
makes the report an *attestation* rather than another LLM artefact.

What gets joined:

  specs ──┐
          ├─ design_name / kind / description / constraints / interfaces / environment
          │
  topology_selections ──┐
                        ├─ selected candidate at sizing.candidate_idx
                        │   (name / description / rationale / citations[])
                        │
  device_sizings ──┐
                   ├─ converged / iterations / final_params / final_netlist
                   │   final_measurements / errors / model_used
                   │
  sim_runs ──┐
             ├─ joined by sim_run_ids[] from the sizing row, one row
             │   per iteration of the §17.147 loop
             │
  Milvus chunks ──┐
                  ├─ best-effort fetch of cited entry_ids for content
                  │   snippets in the citations section. Missing chunks
                  │   render as "[content unavailable]" rather than
                  │   failing the report.

Per-constraint status classification uses §17.147's
``_check_constraints`` vocabulary — ``ok`` / ``out_of_tolerance``
/ ``violated_min`` / ``violated_max`` / ``not_measured`` / ``skipped``.
§17.617 (audit #42) — the report is deliberately criticality-BLIND where
the convergence gate is not: ``_classify_constraint`` labels EVERY unmeasured
measurable constraint ``not_measured`` (rendering its real criticality
alongside for honesty), whereas ``_check_constraints`` only turns an unmeasured
constraint into a convergence gap when it is ``required``. So the table can show
``not_measured`` rows on a run the sizer still called converged (all such rows
were preferred/best_effort). This is intentional, not a mirror-mismatch bug.

Non-converged sizings ARE renderable (per the §17.148 design choice):
the Markdown carries a prominent banner and the audit section
surfaces the errors. The wider pipeline still treats only
``converged = TRUE`` as ready-to-ship, but a non-converged report is
the right post-mortem artefact for "why did this attempt fail?"
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.sim.device_sizing import DEFAULT_TOLERANCE_PCT, _is_measurable_kind
from app.sim.dut_pin import IDENTICAL, NOT_RESIMULATED, RESIMULATED, delivery, same_dut, sha256_text
from app.utils.milvus_utils import escape_milvus_literal, get_client

logger = logging.getLogger("scaffold")

REPORT_SCHEMA_VERSION = "1.0.0"

# Cap on chunk content embedded inline. The full chunk lives in
# Milvus; the report carries a head-of-chunk snippet so an operator
# reading the Markdown sees enough to remember what the citation is
# without paging the corpus.
_SNIPPET_CHARS = 800


class ReportNotAvailableError(LookupError):
    """Raised when the requested sizing_id has no row."""


@dataclass
class ReportConstraint:
    id: str
    kind: str
    description: str
    target: float | None
    min: float | None
    max: float | None
    tolerance_pct: float | None
    unit: str
    criticality: str
    measured: float | None
    # Enum: "ok" | "out_of_tolerance" | "violated_min" | "violated_max"
    #       | "not_measured" | "skipped"
    status: str


@dataclass
class ReportCitation:
    entry_id: str
    title: str = ""
    snippet: str = ""
    source_url: str = ""
    available: bool = False


@dataclass
class ReportSimRun:
    sim_run_id: uuid.UUID
    iteration: int
    tool: str
    tool_version: str
    exit_code: int
    timed_out: bool
    duration_ms: int
    measurements: dict[str, float]
    verdict: str | None


@dataclass
class ReportDocument:
    report_schema_version: str
    generated_at: datetime
    sizing_id: uuid.UUID
    spec_id: uuid.UUID
    topology_selection_id: uuid.UUID
    candidate_idx: int
    converged: bool
    iterations: int
    design_name: str
    design_kind: str
    design_description: str
    spec_schema_version: str
    constraints: list[ReportConstraint] = field(default_factory=list)
    interfaces: list[dict[str, Any]] = field(default_factory=list)
    environment: dict[str, Any] = field(default_factory=dict)
    selected_topology: dict[str, str] = field(default_factory=dict)
    citations: list[ReportCitation] = field(default_factory=list)
    final_params: dict[str, str] = field(default_factory=dict)
    # §17.153 — kind discriminator + per-kind source fields. Analog
    # designs populate ``final_netlist`` (SPICE); digital designs
    # populate ``final_sv_source`` + ``top_module`` (SystemVerilog).
    # The unused field for each kind stays as the empty default.
    kind: str = "analog"
    final_netlist: str = ""
    final_sv_source: str = ""
    top_module: str = ""
    final_measurements: dict[str, float] = field(default_factory=dict)
    sim_runs: list[ReportSimRun] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    model_used: str = ""
    # §17.416 — formal-verification summary (digital designs only; defaults
    # for analog or not-yet-verified). Projected from the latest
    # formal_verifications row for this sizing's DUT — keeps the report
    # regenerable from the audit tables alone.
    formal_verdict: str | None = None
    formal_converged: bool | None = None
    formal_mode: str = ""
    formal_engine: str = ""
    formal_depth: int | None = None
    formal_depth_reached: int | None = None
    formal_iterations: int | None = None
    formal_properties: str = ""
    # §17.2694 — the DUT text the formal check actually ran on (the model's formal rewrite, not the simulated source)
    formal_dut: str = ""
    # §17.2971 — that DUT pinned: its sha256, whether the delivered source carries it (dut_pin.delivery: identical /
    # resimulated / not_resimulated), the re-simulation run and the delivered source when it is a re-simulated rewrite
    formal_dut_sha256: str = ""
    formal_delivery: str = ""
    formal_resim_run_id: uuid.UUID | None = None
    formal_delivered_source: str = ""


# ---------------------------------------------------------------------------
# DB joins
# ---------------------------------------------------------------------------

async def _fetch_sizing(db: AsyncSession, sizing_id: uuid.UUID) -> dict[str, Any]:
    """Fetch sizing row from device_sizings, falling back to
    digital_sizings (§17.153). Returns a dict with a synthesized
    ``kind`` field — ``'analog'`` or ``'digital'`` — so the caller can
    branch rendering without a second DB round-trip.

    Both tables carry the same column set except for the source-text
    column (``final_netlist`` for analog, ``final_sv_source`` + ``top_module``
    for digital). The returned dict normalises into a superset shape
    with both source columns populated for the relevant kind."""
    # Try analog first — the table that existed since §17.147.
    row = await db.execute(
        text(
            """
            SELECT id, spec_id, topology_selection_id, candidate_idx,
                   final_params, final_netlist, sim_run_ids, converged,
                   iterations, model_used, measurements_final, errors,
                   created_at
            FROM device_sizings
            WHERE id = :id
            """
        ),
        {"id": str(sizing_id)},
    )
    r = row.mappings().first()
    if r is not None:
        d = dict(r)
        d["kind"] = "analog"
        d["final_sv_source"] = ""
        d["top_module"] = ""
        return d

    # §17.152 — fall back to digital_sizings.
    row = await db.execute(
        text(
            """
            SELECT id, spec_id, topology_selection_id, candidate_idx,
                   final_params, final_sv_source, top_module,
                   sim_run_ids, converged, iterations, model_used,
                   measurements_final, errors, created_at
            FROM digital_sizings
            WHERE id = :id
            """
        ),
        {"id": str(sizing_id)},
    )
    r = row.mappings().first()
    if r is not None:
        d = dict(r)
        d["kind"] = "digital"
        d["final_netlist"] = ""  # not applicable
        return d

    raise ReportNotAvailableError(
        f"sizing {sizing_id} not found in device_sizings or digital_sizings"
    )


async def _fetch_spec(db: AsyncSession, spec_id: uuid.UUID) -> dict[str, Any]:
    row = await db.execute(
        text(
            """
            SELECT id, schema_version, spec_json
            FROM specs
            WHERE id = :id
            """
        ),
        {"id": str(spec_id)},
    )
    r = row.mappings().first()
    if r is None:
        raise ReportNotAvailableError(
            f"specs {spec_id} not found (referenced by sizing)"
        )
    return dict(r)


async def _fetch_topology_selection(
    db: AsyncSession, sel_id: uuid.UUID
) -> dict[str, Any]:
    row = await db.execute(
        text(
            """
            SELECT id, spec_id, candidates, rag_chunk_ids, model_used
            FROM topology_selections
            WHERE id = :id
            """
        ),
        {"id": str(sel_id)},
    )
    r = row.mappings().first()
    if r is None:
        raise ReportNotAvailableError(
            f"topology_selections {sel_id} not found (referenced by sizing)"
        )
    return dict(r)


async def _fetch_sim_runs(
    db: AsyncSession, sim_run_ids: list[Any]
) -> dict[uuid.UUID, dict[str, Any]]:
    """Fetch sim_runs rows by id. Returns a map keyed by UUID so the
    caller can look up in the order of ``sim_run_ids[]`` (which
    encodes iteration order — §17.147 appends per iter)."""
    if not sim_run_ids:
        return {}
    ids = [str(s) for s in sim_run_ids]
    row = await db.execute(
        text(
            """
            SELECT id, tool, tool_version, exit_code, timed_out,
                   duration_ms, measurements, verdict
            FROM sim_runs
            WHERE id = ANY(CAST(:ids AS uuid[]))
            """
        ),
        {"ids": ids},
    )
    out: dict[uuid.UUID, dict[str, Any]] = {}
    for r in row.mappings().all():
        rid = r["id"]
        if isinstance(rid, str):
            rid = uuid.UUID(rid)
        out[rid] = dict(r)
    return out


def formal_status(converged: bool | None, verdict: str | None, mode: str, depth: int | None,
                  delivered: str = IDENTICAL) -> str:
    """§17.2694 — the verdict line as what was shown: a bounded model check (the default, depth 20) found no
    counterexample within its bound -- it did not PROVE the properties; only mode=prove is a proof. §17.2971 -- a
    verdict about a DUT rewrite nobody re-simulated is not delivered with the design."""
    if not converged:
        return f"❌ {verdict} — not proven"
    if delivered == NOT_RESIMULATED:
        return (f"❌ NOT DELIVERED — {verdict} was about a rewrite of the DUT that was not re-simulated in the "
                "sizing's testbench; it does not cover the simulated design")
    if (mode or "").lower() == "prove":
        return "✅ PASS — properties proven (unbounded induction)"
    bound = f"{depth} cycles" if depth is not None else "the bound"
    return f"✅ PASS — no counterexample within {bound} (bounded model check, not a proof)"


async def _fetch_formal_for_sizing(
    db: AsyncSession, digital_sizing_id: uuid.UUID
) -> dict[str, Any] | None:
    """§17.416 — the latest ``formal_verifications`` row for a digital
    sizing's DUT, or None (analog designs, or digital ones not yet verified).
    Best-effort: a missing row just omits the formal section from the report."""
    row = await db.execute(
        text(
            """
            SELECT verdict, converged, mode, engine, depth, depth_reached,
                   iterations, properties_source, dut_source, sim_run_ids
            FROM formal_verifications
            WHERE digital_sizing_id = :dsid
            ORDER BY created_at DESC
            LIMIT 1
            """
        ),
        {"dsid": str(digital_sizing_id)},
    )
    r = row.mappings().first()
    if not r:
        return None
    out = dict(r)
    # §17.2971 -- the formal row's runs, with the source hash each ran on: the pinned DUT's re-simulation is one
    ids = [str(x) for x in (out.get("sim_run_ids") or [])]
    runs = (await db.execute(
        text("SELECT id, tool, netlist_sha256, exit_code, timed_out FROM sim_runs "
             "WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids})).mappings().all() if ids else []
    out["runs"] = [dict(x) for x in runs]
    return out


# ---------------------------------------------------------------------------
# Milvus best-effort chunk fetch
# ---------------------------------------------------------------------------

async def _fetch_chunk_content(
    entry_ids: list[str],
) -> dict[str, dict[str, str]]:
    """Best-effort fetch of chunk content by entry_id from Milvus.

    Returns a map keyed by entry_id. Missing entries are silently
    omitted — a citation that can't be resolved renders as
    ``[content unavailable]`` rather than failing the whole report.
    Reading the corpus is a query-time side-effect; the report is
    still regenerable from the DB alone if Milvus is unreachable.
    """
    if not entry_ids:
        return {}
    try:
        loop = asyncio.get_running_loop()
        client = await loop.run_in_executor(None, get_client)
        if client is None:
            return {}
        quoted = [f'"{escape_milvus_literal(e)}"' for e in entry_ids]
        expr = f"entry_id in [{', '.join(quoted)}]"

        def _sync():
            return client.query(
                collection_name="toon_v2",
                filter=expr,
                output_fields=["entry_id", "title", "canonical_text", "source_url"],
                limit=max(1, len(entry_ids) * 2),
            )

        rows = await loop.run_in_executor(None, _sync)
        return {
            r["entry_id"]: {
                "title": r.get("title", "") or "",
                "content": r.get("canonical_text", "") or "",
                "source_url": r.get("source_url", "") or "",
            }
            for r in rows
            if r.get("entry_id")
        }
    except Exception as exc:
        logger.warning("report.chunk_content_fetch_failed: %s", exc)
        return {}


# ---------------------------------------------------------------------------
# Constraint status classification
# ---------------------------------------------------------------------------

def _classify_constraint(
    c: dict[str, Any],
    measurements: dict[str, float],
) -> tuple[str, float | None]:
    """Same labelling rule §17.147's ``_check_constraints`` uses, but
    returns the *status enum* rather than a gap-description list.
    Status values match the strings in ``ReportConstraint.status``."""
    cid = c.get("id", "")
    kind = c.get("kind", "")
    measured = measurements.get(cid) if cid else None

    if measured is None:
        if _is_measurable_kind(kind):
            return "not_measured", None
        return "skipped", None

    target = c.get("target")
    cmin = c.get("min")
    cmax = c.get("max")

    if target is not None:
        tol_pct = c.get("tolerance_pct", DEFAULT_TOLERANCE_PCT)
        if abs(measured - target) > abs(target) * (tol_pct / 100.0):
            return "out_of_tolerance", measured

    if cmin is not None and measured < cmin:
        return "violated_min", measured

    if cmax is not None and measured > cmax:
        return "violated_max", measured

    return "ok", measured


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def build_report(
    sizing_id: uuid.UUID,
    *,
    db: AsyncSession,
    generated_at: datetime | None = None,
) -> ReportDocument:
    """Assemble a ``ReportDocument`` from the audit tables.

    Raises ``ReportNotAvailableError`` if any of the referenced rows
    are missing — these are programmer / data-integrity conditions
    (you can't generate a report for a sizing that doesn't exist),
    distinct from "the sizing is non-converged" (which is a normal
    state the report handles).

    ``generated_at`` is the only externally-injected non-deterministic
    field; callers can pass a fixed value for testing.
    """
    sizing = await _fetch_sizing(db, sizing_id)
    spec = await _fetch_spec(db, sizing["spec_id"])
    selection = await _fetch_topology_selection(
        db, sizing["topology_selection_id"]
    )
    sim_run_map = await _fetch_sim_runs(db, sizing["sim_run_ids"] or [])
    # §17.416 — formal-verification summary (digital DUTs only).
    formal = (
        await _fetch_formal_for_sizing(db, sizing["id"])
        if sizing.get("kind") == "digital" else None
    )

    candidates: list[Any] = selection["candidates"] or []
    candidate_idx = sizing["candidate_idx"]
    if not (0 <= candidate_idx < len(candidates)):
        raise ReportNotAvailableError(
            f"candidate_idx={candidate_idx} out of range for "
            f"selection {selection['id']}"
        )
    candidate: dict[str, Any] = candidates[candidate_idx] or {}
    citation_ids = [
        c for c in (candidate.get("citations") or []) if isinstance(c, str)
    ]
    chunk_map = await _fetch_chunk_content(citation_ids)

    spec_json: dict[str, Any] = spec["spec_json"] or {}
    design: dict[str, Any] = spec_json.get("design") or {}
    measurements_final: dict[str, float] = sizing["measurements_final"] or {}

    constraints: list[ReportConstraint] = []
    for c in spec_json.get("constraints") or []:
        status, measured = _classify_constraint(c, measurements_final)
        constraints.append(
            ReportConstraint(
                id=str(c.get("id", "")),
                kind=str(c.get("kind", "")),
                description=str(c.get("description", "")),
                target=c.get("target"),
                min=c.get("min"),
                max=c.get("max"),
                tolerance_pct=c.get("tolerance_pct"),
                unit=str(c.get("unit", "")),
                criticality=str(c.get("criticality", "required")),
                measured=measured,
                status=status,
            )
        )

    citations: list[ReportCitation] = []
    for cid in citation_ids:
        chunk = chunk_map.get(cid)
        if chunk:
            citations.append(
                ReportCitation(
                    entry_id=cid,
                    title=chunk["title"],
                    snippet=chunk["content"][:_SNIPPET_CHARS],
                    source_url=chunk["source_url"],
                    available=True,
                )
            )
        else:
            citations.append(ReportCitation(entry_id=cid, available=False))

    sim_runs_list: list[ReportSimRun] = []
    for iter_idx, raw in enumerate(sizing["sim_run_ids"] or [], start=1):
        key = uuid.UUID(str(raw)) if not isinstance(raw, uuid.UUID) else raw
        r = sim_run_map.get(key)
        if r is None:
            continue
        sim_runs_list.append(
            ReportSimRun(
                sim_run_id=key,
                iteration=iter_idx,
                tool=str(r["tool"]),
                tool_version=str(r["tool_version"]),
                exit_code=int(r["exit_code"]),
                timed_out=bool(r["timed_out"]),
                duration_ms=int(r["duration_ms"]),
                measurements=dict(r["measurements"] or {}),
                verdict=r.get("verdict"),
            )
        )

    formal_dut = str(formal.get("dut_source") or "") if formal else ""
    pin_state, pinned, resim_run = "", None, None
    if formal and formal_dut:
        pin_state, pinned, resim_run = delivery(formal_dut, str(sizing.get("final_sv_source") or ""),
                                                str(sizing.get("top_module") or "tb"), formal.get("runs") or [])

    return ReportDocument(
        report_schema_version=REPORT_SCHEMA_VERSION,
        generated_at=generated_at or datetime.now(timezone.utc),
        sizing_id=sizing["id"] if isinstance(sizing["id"], uuid.UUID)
                  else uuid.UUID(str(sizing["id"])),
        spec_id=sizing["spec_id"] if isinstance(sizing["spec_id"], uuid.UUID)
                else uuid.UUID(str(sizing["spec_id"])),
        topology_selection_id=(
            sizing["topology_selection_id"]
            if isinstance(sizing["topology_selection_id"], uuid.UUID)
            else uuid.UUID(str(sizing["topology_selection_id"]))
        ),
        candidate_idx=candidate_idx,
        converged=bool(sizing["converged"]),
        iterations=int(sizing["iterations"]),
        design_name=str(design.get("name", "")),
        design_kind=str(design.get("kind", "")),
        design_description=str(design.get("description", "")),
        spec_schema_version=str(spec["schema_version"]),
        constraints=constraints,
        interfaces=list(spec_json.get("interfaces") or []),
        environment=dict(spec_json.get("environment") or {}),
        selected_topology={
            "name": str(candidate.get("name", "")),
            "description": str(candidate.get("description", "")),
            "rationale": str(candidate.get("rationale", "")),
        },
        citations=citations,
        final_params=dict(sizing["final_params"] or {}),
        kind=str(sizing.get("kind", "analog")),
        final_netlist=str(sizing.get("final_netlist") or ""),
        final_sv_source=str(sizing.get("final_sv_source") or ""),
        top_module=str(sizing.get("top_module") or ""),
        final_measurements=measurements_final,
        sim_runs=sim_runs_list,
        errors=list(sizing["errors"] or []),
        model_used=str(sizing["model_used"] or ""),
        formal_verdict=(formal["verdict"] if formal else None),
        formal_converged=(
            bool(formal["converged"]) if formal and formal["converged"] is not None
            else None
        ),
        formal_mode=str(formal["mode"]) if formal else "",
        formal_engine=str(formal["engine"]) if formal else "",
        formal_depth=(formal["depth"] if formal else None),
        formal_depth_reached=(formal["depth_reached"] if formal else None),
        formal_iterations=(formal["iterations"] if formal else None),
        formal_properties=str(formal["properties_source"]) if formal else "",
        formal_dut=formal_dut,
        formal_dut_sha256=sha256_text(formal_dut) if formal_dut else "",
        formal_delivery=pin_state,
        formal_resim_run_id=(uuid.UUID(str(resim_run)) if resim_run else None),
        formal_delivered_source=(pinned or "") if pin_state == RESIMULATED else "",
    )


# ---------------------------------------------------------------------------
# Markdown rendering — pure, deterministic.
# ---------------------------------------------------------------------------

def _fmt_num(v: Any) -> str:
    """Stable scalar formatter — fixed precision so byte-identical
    output on repeated renders of the same doc."""
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return f"{v:.6g}"
    return str(v)


def render_markdown(doc: ReportDocument) -> str:
    """Render the report as Markdown. Pure function — same doc in,
    byte-identical string out. No LLM, no network, no clock reads."""
    lines: list[str] = []
    lines.append(f"# {doc.design_name or '<unnamed design>'}")
    lines.append("")

    if not doc.converged:
        lines.append(
            "> ⚠ **NOT CONVERGED** — this sizing attempt did not "
            "meet all required constraints. See the **Audit — "
            "Diagnostics** section below for the failure trail."
        )
        lines.append("")

    lines.append(f"- **Report schema:** {doc.report_schema_version}")
    lines.append(f"- **Kind:** {doc.kind}")
    lines.append(f"- **Sizing ID:** `{doc.sizing_id}`")
    lines.append(f"- **Spec ID:** `{doc.spec_id}`")
    lines.append(f"- **Topology selection ID:** `{doc.topology_selection_id}`")
    lines.append(f"- **Candidate index:** {doc.candidate_idx}")
    lines.append(f"- **Generated at:** {doc.generated_at.isoformat()}")
    lines.append(f"- **Converged:** {'yes' if doc.converged else 'no'}")
    lines.append(f"- **Iterations:** {doc.iterations}")
    lines.append(f"- **Model used:** `{doc.model_used or '<unknown>'}`")
    lines.append("")

    lines.append("## Spec")
    lines.append(f"- **Kind:** `{doc.design_kind}`")
    if doc.design_description:
        lines.append(f"- **Description:** {doc.design_description}")
    lines.append("")
    lines.append("### Constraints")
    lines.append(
        "| ID | Kind | Target | Min | Max | Tol % | Unit | Crit | "
        "Measured | Status |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for c in doc.constraints:
        lines.append(
            f"| `{c.id}` | {c.kind} | {_fmt_num(c.target)} | "
            f"{_fmt_num(c.min)} | {_fmt_num(c.max)} | "
            f"{_fmt_num(c.tolerance_pct)} | {c.unit or '—'} | "
            f"{c.criticality} | {_fmt_num(c.measured)} | "
            f"**{c.status}** |"
        )
    lines.append("")

    if doc.interfaces:
        lines.append("### Interfaces")
        lines.append("| ID | Direction | Kind |")
        lines.append("|---|---|---|")
        for iface in doc.interfaces:
            lines.append(
                f"| `{iface.get('id', '')}` | "
                f"{iface.get('direction', '')} | "
                f"{iface.get('kind', '')} |"
            )
        lines.append("")

    if doc.environment:
        lines.append("### Environment")
        for k in sorted(doc.environment.keys()):
            v = doc.environment[k]
            lines.append(f"- **{k}:** {v}")
        lines.append("")

    lines.append("## Topology")
    name = doc.selected_topology.get("name") or "<unnamed>"
    desc = doc.selected_topology.get("description") or ""
    rationale = doc.selected_topology.get("rationale") or ""
    lines.append(f"**{name}**")
    lines.append("")
    if desc:
        lines.append(desc)
        lines.append("")
    if rationale:
        lines.append("### Rationale")
        lines.append(rationale)
        lines.append("")

    if doc.citations:
        lines.append("### Citations")
        for cite in doc.citations:
            if cite.available:
                title = cite.title or "<untitled>"
                lines.append(f"- `{cite.entry_id}` — **{title}**")
                if cite.source_url:
                    lines.append(f"  - Source: {cite.source_url}")
                if cite.snippet:
                    snippet = cite.snippet.replace("\n", " ")
                    lines.append(f"  - > {snippet}")
            else:
                lines.append(
                    f"- `{cite.entry_id}` — *[content unavailable]*"
                )
        lines.append("")

    lines.append("## Sized Parameters")
    if doc.final_params:
        lines.append("| Component | Value |")
        lines.append("|---|---|")
        for k in sorted(doc.final_params.keys()):
            lines.append(f"| `{k}` | `{doc.final_params[k]}` |")
    else:
        lines.append("_(none recorded)_")
    lines.append("")

    measurable = [
        c for c in doc.constraints if c.status != "skipped"
    ]
    lines.append("## Measurements vs Targets")
    if measurable:
        lines.append("| Constraint | Target | Measured | Status |")
        lines.append("|---|---|---|---|")
        for c in measurable:
            if c.target is not None:
                target = (
                    f"{_fmt_num(c.target)} {c.unit}".strip()
                    if c.tolerance_pct is None
                    else f"{_fmt_num(c.target)} ±{_fmt_num(c.tolerance_pct)}% {c.unit}".strip()
                )
            else:
                lo = _fmt_num(c.min) if c.min is not None else "—"
                hi = _fmt_num(c.max) if c.max is not None else "—"
                target = f"[{lo}, {hi}] {c.unit}".strip()
            measured = (
                f"{_fmt_num(c.measured)} {c.unit}".strip()
                if c.measured is not None
                else "_(not measured)_"
            )
            lines.append(
                f"| `{c.id}` | {target} | {measured} | **{c.status}** |"
            )
    else:
        lines.append("_(no measurable constraints in spec)_")
    lines.append("")

    lines.append("## Sim Run Manifest")
    if doc.sim_runs:
        lines.append(
            "| Iter | Sim Run ID | Tool | Version | Exit | Timed Out "
            "| Duration ms | Measurements | Verdict |"
        )
        lines.append(
            "|---|---|---|---|---|---|---|---|---|"
        )
        for r in doc.sim_runs:
            meas = ", ".join(
                f"{k}={_fmt_num(v)}" for k, v in sorted(r.measurements.items())
            ) or "_(none)_"
            lines.append(
                f"| {r.iteration} | `{r.sim_run_id}` | {r.tool} | "
                f"{r.tool_version} | {r.exit_code} | "
                f"{'true' if r.timed_out else 'false'} | {r.duration_ms} | "
                f"{meas} | {r.verdict or '—'} |"
            )
    else:
        lines.append("_(no simulation runs recorded)_")
    lines.append("")

    # §17.416 — formal-verification section (digital designs that ran the
    # verify stage). Omitted entirely for analog / unverified designs.
    if doc.formal_verdict is not None:
        lines.append("## Formal Verification")
        status = formal_status(doc.formal_converged, doc.formal_verdict, doc.formal_mode, doc.formal_depth,
                               doc.formal_delivery or IDENTICAL)
        lines.append(f"- **Verdict:** {status}")
        depth_str = f"{doc.formal_mode}"
        if doc.formal_depth is not None:
            depth_str += f", depth {doc.formal_depth}"
        lines.append(f"- **Mode:** {depth_str}")
        if doc.formal_depth_reached is not None:
            lines.append(f"- **Depth reached:** {doc.formal_depth_reached}")
        if doc.formal_engine:
            lines.append(f"- **Engine:** `{doc.formal_engine}`")
        if doc.formal_iterations is not None:
            lines.append(f"- **Iterations:** {doc.formal_iterations}")
        if doc.formal_dut:
            lines.append("")
            lines.append("### DUT the formal check ran on")
            if doc.formal_dut_sha256:
                lines.append(f"Pinned: sha256 `{doc.formal_dut_sha256}`.")
            if same_dut(doc.formal_dut, doc.final_sv_source):
                lines.append("Identical to the DUT module in the simulated source below.")
            elif doc.formal_delivery == RESIMULATED:
                lines.append(f"The model's formal rewrite of the DUT, put in the sizing's testbench and re-simulated "
                             f"(sim run `{doc.formal_resim_run_id}`): the delivered source is that DUT (below).")
            else:
                lines.append("⚠ This is the model's formal rewrite of the DUT, not the simulated source below: the "
                             "formal verdict is about this text, which did not itself pass the Verilator simulation "
                             "-- it is not delivered with the design.")
            lines.append("```systemverilog")
            lines.append(doc.formal_dut.rstrip())
            lines.append("```")
        if doc.formal_properties:
            lines.append("")
            lines.append("### Properties (frozen SVA harness)")
            lines.append("```systemverilog")
            lines.append(doc.formal_properties.rstrip())
            lines.append("```")
        lines.append("")

    if doc.errors:
        lines.append("## Audit — Diagnostics")
        for e in doc.errors:
            lines.append(f"- {e}")
        lines.append("")

    # §17.153 — kind-aware source section. Analog renders the SPICE
    # netlist; digital renders the SystemVerilog source with the
    # testbench module name in the section title.
    if doc.kind == "digital" and doc.formal_delivered_source:
        top = doc.top_module or "tb"
        lines.append(f"## Delivered SystemVerilog Source — the pinned formal DUT, re-simulated (top: `{top}`)")
        lines.append("```systemverilog")
        lines.append(doc.formal_delivered_source.rstrip())
        lines.append("```")
        lines.append("")
    if doc.kind == "digital" and doc.final_sv_source:
        top = doc.top_module or "tb"
        lines.append(f"## Final SystemVerilog Source (top: `{top}`)")
        lines.append("```systemverilog")
        lines.append(doc.final_sv_source.rstrip())
        lines.append("```")
        lines.append("")
    elif doc.final_netlist:
        lines.append("## Final Netlist")
        lines.append("```spice")
        lines.append(doc.final_netlist.rstrip())
        lines.append("```")
        lines.append("")

    return "\n".join(lines)
