"""Click entry point for ``scaffold``.

Sprint H ships the read-mostly + ideate/confirm flows. Sprint U.3 adds
output legibility: every command's --help has an Examples: block, every
output ends with a "Next:" line where it makes sense, and `jobs status`
renders the orchestrator's `next_actions` field as a copy-pasteable list.
"""
from __future__ import annotations

import json as _json
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # `Path` is imported function-locally at call sites to keep module import
    # light; this makes the string annotations (`"Path | None"`) resolvable to
    # type checkers and linters without adding a runtime import.
    from pathlib import Path

import click
from scaffold_client import new_idempotency_key

from scaffold_cli import __version__
from scaffold_cli.client import CLIError, Client
from scaffold_cli.config import provenance_security_note, resolve_config
from scaffold_cli import project as _project


# ---------------------------------------------------------------------------
# Shared rendering helpers
# ---------------------------------------------------------------------------

def _render_next_actions(data: dict) -> None:
    """Render the orchestrator's ``next_actions`` field (audit item 10)
    as a colored bulleted block, written to stdout.

    §17.195 — filter + per-action field selection delegated to the SDK's
    shared helpers (``scaffold_client.next_actions``). The CLI retains
    its own loop so it can color the clickable token with ``click.secho``
    — the SDK's ``format_block`` is markdown/plain text-only.
    """
    from scaffold_client.next_actions import action_clickable, filter_renderable
    renderable = filter_renderable(data.get("next_actions") or [])
    if not renderable:
        return
    click.echo("")
    click.secho("Next steps:", fg="cyan", bold=True)
    for a in renderable:
        clickable, desc = action_clickable(a)
        if clickable is not None:
            click.echo("  • ", nl=False)
            click.secho(clickable, fg="cyan", nl=False)
            click.echo(f"   — {desc}")
        else:
            click.echo(f"  • {desc}")


def _hint(text: str) -> None:
    """Print a single 'Next:' hint line in the conventional cyan."""
    click.echo("")
    click.secho(f"Next: {text}", fg="cyan")


def _run_stream(coro_factory, *, label: str, interrupted) -> Any:
    """§17.2798 — run one streaming command's coroutine with the SAME error and
    Ctrl-C handling for every streaming command.

    The streaming commands each had their own ``asyncio.run`` guard and they
    drifted: ``research topic|url|github|openapi`` caught only Ctrl-C, so a 401
    or a 5xx printed the message AND a Python traceback. A ``ScaffoldError`` or
    a mid-stream transport error now prints one red line and exits 1; Ctrl-C
    prints ``interrupted`` (a string, or a callable evaluated at that moment so
    it can name a run id learned mid-stream) and exits 130."""
    import asyncio

    import httpx
    from scaffold_client import ScaffoldError

    try:
        return asyncio.run(coro_factory())
    except ScaffoldError as exc:
        click.secho(f"{label} failed: {exc}", fg="red", err=True)
        sys.exit(1)
    except httpx.HTTPError as exc:
        click.secho(f"{label}: the stream dropped ({type(exc).__name__}: {exc})", fg="red", err=True)
        sys.exit(1)
    except KeyboardInterrupt:
        msg = interrupted() if callable(interrupted) else interrupted
        click.secho(f"\n{msg}", fg="yellow")
        sys.exit(130)


#: §17.2802 — the assist calls that run the model (start's first plan read, a
#: submit's verifier/sandbox) took the 30 s default and errored client-side
#: after the server had committed. Matches the pipeline's assist_guide_timeout.
_ASSIST_TURN_TIMEOUT = 180.0
#: §17.2802 — how long `ideate` / `project new` follow Phase 1 before handing back.
_PHASE1_WAIT_SECONDS = 3600.0
_PHASE1_POLL_SECONDS = 3.0


def _ideate_and_wait(cfg, payload: dict, *, announce: bool = True) -> dict:
    """§17.2802 — start Phase 1 with ``POST /ideate/start`` (returns the job id at
    once, runs refine + feasibility in the background) and follow it on
    ``GET /jobs/{id}`` until it leaves ``refining``.

    ``POST /ideate`` ran Phase 1 inside the request on the CLI's 30 s default
    timeout: on CPU or a slow cloud model the CLI printed a timeout while the
    server went on to create the job, and running the command again created a
    duplicate. Now the job exists (and is printed) before any long wait, a slow
    Phase 1 only lengthens the poll, and Ctrl-C leaves it running. Returns the
    ``/ideate``-shaped dict the renderers read: job_id, status, feasibility,
    refined_brief."""
    import time

    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            # §17.2911 — one key for this idea: a retry after a dropped connection gets the same job back
            started = c.post("/ideate/start", json=payload, idempotency_key=new_idempotency_key())
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    job_id = started.get("job_id") if isinstance(started, dict) else None
    if not job_id:
        click.secho(f"the orchestrator returned no job_id: {started!r}", fg="red", err=True)
        sys.exit(1)
    if announce:
        click.secho(f"job {job_id} created — refining the idea (Phase 1) …", dim=True, err=True)
    detail: dict = {**started, "status": started.get("status") or "refining"}
    deadline = time.monotonic() + _PHASE1_WAIT_SECONDS
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            while detail.get("status") in ("refining", "pending") and time.monotonic() < deadline:
                time.sleep(_PHASE1_POLL_SECONDS)
                got = c.get(f"/jobs/{job_id}")
                if isinstance(got, dict):
                    detail = {**got, "job_id": job_id}
    except CLIError as exc:
        click.secho(f"{exc}\nThe job exists; `scaffold jobs status {job_id}` shows where it is.",
                    fg="red", err=True)
        sys.exit(1)
    except KeyboardInterrupt:
        click.secho(f"\nstopped waiting — Phase 1 keeps going on the server; "
                    f"`scaffold jobs status {job_id}` shows it.", fg="yellow")
        sys.exit(130)
    if detail.get("status") in ("refining", "pending"):
        click.secho(f"Phase 1 is still running after {int(_PHASE1_WAIT_SECONDS)} s — "
                    f"`scaffold jobs status {job_id}` shows when it is ready.", fg="yellow", err=True)
    return detail


def _read_job_status(cfg, job_id: str) -> str | None:
    """The job's real status (``/exec/status`` → ``job_status``), or None when
    it cannot be read. §17.2799 — a run is reported by what the job says."""
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get(f"/exec/status/{job_id}")
    except CLIError:
        return None
    from scaffold_client.run_outcome import job_status_of
    return job_status_of(data)


def _print_run_outcome(outcome: dict, *, last_node: str | None = None) -> None:
    """Print a ``scaffold_client.run_outcome.describe_run_end`` result."""
    colour = {"completed": "green", "failed": "red", "waiting": "cyan"}.get(outcome["state"], "yellow")
    click.echo("")
    click.secho(outcome["headline"], fg=colour, bold=True)
    if outcome.get("detail"):
        click.echo(f"  {outcome['detail']}")
    if last_node and not outcome.get("completed"):
        click.echo(f"  last step seen: {last_node}")
    _hint(outcome["cli_hint"])


# ---------------------------------------------------------------------------
# Root group
# ---------------------------------------------------------------------------

ROOT_EPILOG = """
\b
Examples:
  scaffold version                          show CLI version + config source
  scaffold doctor                           probe orchestrator /health
  scaffold ideate "build a markdown linter" submit an idea (Phase 1)
  scaffold confirm <job_id>                 approve and run Phase 2 + execute
  scaffold jobs list --limit 10             recent jobs
  scaffold jobs status <job_id>             one job's full state + next steps

Configuration priority:
  --api-url / --api-key flags  >  $SCAFFOLD_API_URL / $SCAFFOLD_API_KEY env  >
  ~/.scaffold/config.toml  >  walked-up .env  >  default http://localhost:8000
"""


@click.group(
    help="Terminal client for Scaffold Engine.",
    epilog=ROOT_EPILOG,
)
@click.option(
    "--api-url", envvar="SCAFFOLD_API_URL_FLAG", default=None,
    help="Orchestrator base URL (overrides env / config / .env).",
)
@click.option(
    "--api-key", envvar="SCAFFOLD_API_KEY_FLAG", default=None,
    help="Orchestrator API key (overrides env / config / .env).",
)
@click.pass_context
def cli(ctx: click.Context, api_url: str | None, api_key: str | None) -> None:
    cfg = resolve_config(flag_url=api_url, flag_key=api_key)
    ctx.ensure_object(dict)
    ctx.obj["cfg"] = cfg


# ---------------------------------------------------------------------------
# version
# ---------------------------------------------------------------------------

VERSION_EPILOG = """
\b
Examples:
  scaffold version                  show version + where config came from
"""


@cli.command(
    help="Print the CLI version and where its config came from.",
    epilog=VERSION_EPILOG,
)
@click.pass_context
def version(ctx: click.Context) -> None:
    cfg = ctx.obj["cfg"]
    click.echo(f"scaffold-cli {__version__}")
    click.echo(f"  api_url: {cfg.api_url}  ({cfg.source})")
    click.echo(f"  api_key: {'set' if cfg.api_key else 'unset'}")
    note = provenance_security_note(cfg)
    if note:
        click.secho(f"  ⚠ {note}", fg="yellow", err=True)


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------

DOCTOR_EPILOG = """
\b
Examples:
  scaffold doctor                       probe orchestrator at default URL
  scaffold --api-url http://h:8000 doctor   probe a remote orchestrator
"""


@cli.command(
    help="Probe orchestrator /health and print a per-subsystem summary.",
    epilog=DOCTOR_EPILOG,
)
@click.pass_context
def doctor(ctx: click.Context) -> None:
    cfg = ctx.obj["cfg"]
    note = provenance_security_note(cfg)
    if note:
        click.secho(f"⚠ {note}", fg="yellow", err=True)
    click.echo(f"Probing {cfg.api_url}/health …")
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/health")
    except CLIError as exc:
        click.secho(f"FAIL  {exc}", fg="red", err=True)
        _hint("scaffold doctor again once the orchestrator is up; or `make doctor` for the full host-side audit.")
        sys.exit(1)

    if not isinstance(data, dict):
        click.echo(f"unexpected response: {data!r}")
        sys.exit(1)

    if data.get("detail") == "liveness":
        # §17.2940 — the engine answered key-less: only its verdict, no per-subsystem detail.
        verdict = str(data.get("status", "?"))
        click.secho(f"  {verdict:<10}", fg="green" if verdict == "healthy" else "red", nl=False)
        click.echo("engine (no per-subsystem detail: no valid API key was sent)")
        _hint("set SCAFFOLD_API_KEY (or pass --api-key) to see each subsystem.")
        if verdict != "healthy":
            sys.exit(1)
        return

    checks = data.get("checks", {})
    if not checks:
        click.echo(_json.dumps(data, indent=2))
        return

    UP = {"up", "ok", "healthy", "true"}
    DOWN = {"down", "fail", "error", "unhealthy"}
    any_down = False
    for name, info in checks.items():
        status = info.get("status", "?") if isinstance(info, dict) else str(info)
        latency = info.get("latency_ms") if isinstance(info, dict) else None
        if status.lower() in UP:
            color = "green"
        elif status.lower() in DOWN:
            color = "red"
            any_down = True
        else:
            color = "yellow"
        latency_str = f"  {latency} ms" if latency is not None else ""
        click.secho(f"  {status:<10}", fg=color, nl=False)
        click.echo(f"{name}{latency_str}")

    if any_down:
        _hint("`make doctor --explain` for what each subsystem does and why it might be down.")
        sys.exit(1)


# ---------------------------------------------------------------------------
# ideate
# ---------------------------------------------------------------------------

IDEATE_EPILOG = """
\b
Examples:
  scaffold ideate "build a markdown linter"
  scaffold ideate "build me a CLI tool that gzips files older than 7 days"
  scaffold ideate --domain eng "optimize my python build pipeline"
  scaffold ideate --json "build X" | jq -r '.job_id'

After this returns, the job is in `awaiting_confirmation`. Approve it with
`scaffold confirm <job_id>` to start research + execution.
"""


@cli.command(
    help="Submit an idea: orchestrator refines + assesses feasibility.",
    epilog=IDEATE_EPILOG,
)
@click.argument("idea", nargs=-1, required=True)
@click.option(
    "--domain", default=None,
    help="Optional domain hint (eng/llm/rag/spec/prompt).",
)
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON response.")
@click.pass_context
def ideate(
    ctx: click.Context,
    idea: tuple[str, ...],
    domain: str | None,
    as_json: bool,
) -> None:
    idea_text = " ".join(idea).strip()
    if not idea_text:
        raise click.UsageError("idea text is required")

    cfg = ctx.obj["cfg"]
    payload: dict = {"idea": idea_text}
    if domain:
        payload["domain"] = domain

    data = _ideate_and_wait(cfg, payload, announce=not as_json)       # §17.2802

    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return

    job_id = data.get("job_id") if isinstance(data, dict) else None
    status = data.get("status") if isinstance(data, dict) else None
    click.echo(f"job_id: {job_id}")
    click.echo(f"status: {status}")
    feasibility = data.get("feasibility") if isinstance(data, dict) else None
    if isinstance(feasibility, dict):
        verdict = "feasible" if feasibility.get("feasible") else "blocked"
        confidence = feasibility.get("confidence")
        click.echo(f"feasibility: {verdict}  (confidence={confidence})")
        summary = feasibility.get("summary")
        if summary:
            click.echo(f"  {summary}")

    if status == "awaiting_confirmation" and job_id:
        _hint(f"scaffold confirm {job_id}")


# ---------------------------------------------------------------------------
# confirm
# ---------------------------------------------------------------------------

CONFIRM_EPILOG = """
\b
Examples:
  scaffold confirm <job_id>                     Phase 2 only (curl-equivalent)
  scaffold confirm <job_id> use bash            with feedback
  scaffold confirm <job_id> --chain             Phase 2 → DAG → execute_all
  scaffold confirm <job_id> --json              raw JSON of Phase 2 result

Without `--chain`, this matches the orchestrator's curl behavior: Phase 2
runs and stops. Subsequent steps require `scaffold dag` + `scaffold exec`,
or another tool. With `--chain`, the full OWUI-style auto-chain runs
(Phase 2 → /dag → /execute/all SSE), often 30+ minutes on CPU.
"""


@cli.command(
    help="Confirm an ideated job to start research + planning.",
    epilog=CONFIRM_EPILOG,
)
@click.argument("job_id")
@click.argument("feedback", nargs=-1)
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON response.")
@click.option("--chain", is_flag=True,
              help="After Phase 2, also generate the DAG and execute it (SSE-streamed). "
                   "Mirrors the OWUI /confirm auto-chain.")
@click.pass_context
def confirm(
    ctx: click.Context,
    job_id: str,
    feedback: tuple[str, ...],
    as_json: bool,
    chain: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    payload: dict = {"job_id": job_id}
    if feedback:
        payload["feedback"] = " ".join(feedback)

    if chain and as_json:
        raise click.UsageError(
            "--json and --chain are incompatible: chain streams progress to "
            "stdout. Use one or the other."
        )

    click.echo(f"Confirming job {job_id} (this may take a few minutes) …")
    try:
        with Client(cfg.api_url, cfg.api_key, timeout=3600.0) as c:
            data = c.post("/ideate/confirm", json=payload)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return

    status = data.get("status") if isinstance(data, dict) else None
    click.echo(f"status: {status}")
    summary = data.get("workflow_summary") if isinstance(data, dict) else None
    if isinstance(summary, str) and summary:
        click.echo("")
        click.echo(summary)

    if chain:
        _confirm_chain_continue(cfg, job_id)
        return

    _hint(f"scaffold jobs status {job_id}")


def _confirm_chain_continue(cfg, job_id: str) -> None:
    """Continue the OWUI-style auto-chain after Phase 2 returned.

    Phase 2 already left the job in `planning`. Generate the DAG, then
    stream `/execute/all` to completion. Each step prints a banner so
    a user watching tail-f-style knows where they are.
    """
    # Phase 3 — generate DAG.
    click.echo("")
    click.secho("→ generating DAG …", fg="cyan", bold=True)
    try:
        with Client(cfg.api_url, cfg.api_key, timeout=1800.0) as c:
            dag_data = c.post("/dag", json={"job_id": job_id})
    except CLIError as exc:
        click.secho(f"DAG generation failed: {exc}", fg="red", err=True)
        sys.exit(1)
    if isinstance(dag_data, dict):
        n_nodes = dag_data.get("node_count") or len(dag_data.get("nodes") or [])
        if n_nodes:
            click.echo(f"  → {n_nodes} nodes generated")

    # Phase 4 — stream execute_all.
    click.echo("")
    click.secho("→ executing DAG …", fg="cyan", bold=True)
    from scaffold_client import AsyncClient
    from scaffold_client.run_outcome import RUN_TERMINAL_EVENTS, describe_run_end

    final_event: str | None = None
    final_data: Any = None
    last_node: str | None = None

    async def _run() -> None:
        nonlocal final_event, final_data, last_node
        async with AsyncClient(cfg.api_url, api_key=cfg.api_key, timeout=3600.0) as ac:
            async for evt in ac.aiter_execute_all(job_id):
                name = evt.get("event", "?")
                data = evt.get("data") or {}
                if isinstance(data, dict):
                    node_key = data.get("node_key")
                    if node_key:
                        last_node = node_key
                    snippet_keys = ("node_key", "status", "reason", "error")
                    snippet = " ".join(
                        f"{k}={data[k]}" for k in snippet_keys if k in data
                    )
                else:
                    snippet = str(data)[:60]
                click.secho(f"[{name}] ", fg="cyan", nl=False)
                click.echo(snippet)
                # §17.2799 — every way a run ends (a decision, a hands-on park,
                # the budget gate, a block, a failure), not just complete/failed.
                if name in RUN_TERMINAL_EVENTS:
                    final_event, final_data = name, data
                    break

    # §17.2796 — /execute/all is a detached run (§17.1007): Ctrl-C stops the
    # tail, not the run. It used to say the run would be finalized as cancelled.
    _run_stream(_run, label="execute_all",
                interrupted=(f"stopped following — the run keeps going on the server; "
                             f"`scaffold jobs cancel {job_id}` stops it."))

    outcome = describe_run_end(final_event, final_data, job_id=job_id,
                               job_status=_read_job_status(cfg, job_id))
    if outcome["completed"]:
        click.echo("")
        click.secho(f"✓ chain complete: {job_id}", fg="green", bold=True)
    _print_run_outcome(outcome, last_node=last_node)
    if outcome["state"] == "failed":
        sys.exit(1)


# ---------------------------------------------------------------------------
# jobs group
# ---------------------------------------------------------------------------

JOBS_EPILOG = """
\b
Examples:
  scaffold jobs list                         most recent 25
  scaffold jobs list --limit 50              50 most recent
  scaffold jobs list --status failed         filter by status
  scaffold jobs status <job_id>              full state + next steps
  scaffold jobs cancel <job_id>              stop a job (a run keeps going after Ctrl-C)

Job status reference:
  pending → refining → awaiting_confirmation → researching → planning →
  executing → running → completed | failed | cancelled | blocked
"""


@cli.group(help="List, inspect, and manage orchestrator jobs.", epilog=JOBS_EPILOG)
def jobs() -> None:
    pass


JOBS_LIST_EPILOG = """
\b
Examples:
  scaffold jobs list
  scaffold jobs list --limit 10
  scaffold jobs list --status running
  scaffold jobs list --json | jq '.total'
"""


@jobs.command("list", help="List recent jobs (default limit 25).", epilog=JOBS_LIST_EPILOG)
@click.option("--limit", default=25, type=int, show_default=True)
@click.option("--status", "status_filter", default=None,
              help="Filter by job status (e.g. completed, awaiting_confirmation).")
@click.option("--synthesized/--no-synthesized", "synthesized_filter",
              default=None,
              help="Filter to jobs whose compiled output was (or was not) "
                   "LLM-synthesized via the W.7 pass. Omit to see all. (X.9)")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON response.")
@click.pass_context
def jobs_list(
    ctx: click.Context,
    limit: int,
    status_filter: str | None,
    synthesized_filter: bool | None,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    params: dict = {"limit": limit}
    if status_filter:
        params["status"] = status_filter
    if synthesized_filter is not None:
        # X.9 — orchestrator accepts ?synthesized=true|false; pass the
        # bool directly (httpx serializes to lowercase JSON-style true/false).
        params["synthesized"] = "true" if synthesized_filter else "false"
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/jobs", params=params)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return

    rows = data.get("jobs", []) if isinstance(data, dict) else []
    if not rows:
        click.echo("(no jobs)")
        _hint('scaffold ideate "your idea here" to start one.')
        return

    click.echo(f"{'job_id':<38} {'status':<24} title")
    click.echo("-" * 80)
    for r in rows:
        jid = str(r.get("id", ""))[:36]
        st = str(r.get("status", ""))[:22]
        title = (r.get("title") or r.get("idea") or "")[:60]
        click.echo(f"{jid:<38} {st:<24} {title}")

    # Highlight a likely "next thing to do" — first job in awaiting_confirmation
    # is the most actionable; otherwise the first non-terminal one.
    NON_TERMINAL = {
        "pending", "refining", "awaiting_confirmation", "researching",
        "planning", "executing", "running", "blocked",
        "assisted_executing", "assisted_running", "assisted_paused",
    }
    awaiting = next((r for r in rows if r.get("status") == "awaiting_confirmation"), None)
    actionable = awaiting or next(
        (r for r in rows if r.get("status") in NON_TERMINAL), None,
    )
    if actionable:
        _hint(f"scaffold jobs status {actionable.get('id')}")


JOBS_STATUS_EPILOG = """
\b
Examples:
  scaffold jobs status <job_id>
  scaffold jobs status <job_id> --json
  scaffold jobs status <job_id> --json | jq '.next_actions'

The `Next steps:` block at the bottom is generated by the orchestrator's
recovery registry — every status maps to a list of valid next-step
commands with concrete job_id and node_key already filled in.
"""


@jobs.command("status", help="Show full status for a single job.", epilog=JOBS_STATUS_EPILOG)
@click.argument("job_id")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON response.")
@click.option("--costs", "show_costs", is_flag=True,
              help="Append cost + latency rollup (totals + per-(provider, model) breakdown).")
@click.pass_context
def jobs_status(ctx: click.Context, job_id: str, as_json: bool, show_costs: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get_or_none(f"/exec/status/{job_id}")
            costs_data = c.get_or_none(f"/jobs/{job_id}/costs") if show_costs else None
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if data is None:
        click.secho(f"job {job_id} not found", fg="yellow", err=True)
        _hint("scaffold jobs list to see what's available.")
        sys.exit(1)

    if as_json:
        # J.3.c — when --costs is set, embed the costs payload alongside
        # the status under a top-level `costs` key. Existing /exec/status
        # already returns a `costs` totals block (J.3.b); --costs adds
        # the breakdown. Keep both keys when present so consumers that
        # care about the breakdown see it without a separate request.
        if show_costs and costs_data is not None:
            data = dict(data)
            data["costs_breakdown"] = costs_data
        click.echo(_json.dumps(data, indent=2))
        return

    if not isinstance(data, dict):
        click.echo(_json.dumps(data, indent=2))
        return

    click.echo(f"job_id: {data.get('job_id', job_id)}")
    if (title := data.get("job_title")):
        click.echo(f"title:  {title}")
    if (status := data.get("job_status")):
        click.echo(f"status: {status}")

    counts = data.get("counts") or {}
    if counts:
        rendered = "  ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        click.echo(f"nodes:  {data.get('total_nodes', sum(counts.values()))} ({rendered})")
        # §17.1135 — `actionable` was on the wire (per node) and printed nowhere on any surface
        ready = [n.get("node_key") for n in (data.get("nodes") or []) if isinstance(n, dict) and n.get("actionable") and n.get("status") == "pending"]
        if ready:
            click.echo(f"ready:  {len(ready)} runnable now ({', '.join(str(k) for k in ready[:6])}{'…' if len(ready) > 6 else ''})")

    if (nxt := data.get("next_node")):
        click.echo(
            f"next:   {nxt.get('node_key')} — {nxt.get('title', '')[:60]}"
        )

    if (compiled := data.get("compiled_output")):
        click.echo("\ncompiled_output:")
        click.echo(compiled[:2000] + ("\n[… truncated]" if len(compiled) > 2000 else ""))

    # Audit item 10's structured next-step guidance, rendered as a copy-
    # pasteable bulleted block. Pulled from the response's `next_actions`
    # field (orchestrator's recovery registry, populated server-side).
    _render_next_actions(data)

    # J.3.c — cost rollup when --costs is set. Falls back to the totals
    # block that /exec/status already includes if the breakdown call
    # failed (e.g. transient orchestrator issue) so the operator still
    # sees something useful.
    if show_costs:
        _render_cost_rollup(data, costs_data)


def _render_cost_rollup(status_data: dict, costs_data: dict | None) -> None:
    """J.3.c — print cost totals + per-(provider, model) breakdown.

    Reads totals from the costs endpoint when available; falls back to
    the lightweight totals block on /exec/status (always present
    post-J.3.b) so the operator still gets numbers when the breakdown
    request failed.
    """
    totals = (
        costs_data
        if isinstance(costs_data, dict) and "total_cost_usd" in costs_data
        else (status_data.get("costs") or {})
    )
    if not totals:
        return

    click.echo()
    click.echo("costs:")
    # §17.289 — `data_source` was added in §17.284 so consumers can
    # distinguish "no calls yet" from "the rollup query failed and the
    # zeros are a fallback". Surface the error case here as a single-line
    # warning above the numbers — pre-§17.289 a busy job with a telemetry
    # outage rendered identically to a fresh job with no LLM calls.
    if totals.get("data_source") == "error":
        click.echo("  ⚠ telemetry query failed; figures may be stale or incomplete")
    cost = float(totals.get("total_cost_usd") or 0.0)
    click.echo(f"  total:    ${cost:.4f}")
    click.echo(f"  calls:    {totals.get('call_count', 0)}")
    click.echo(
        f"  tokens:   prompt={totals.get('total_prompt_tokens', 0)} "
        f"completion={totals.get('total_completion_tokens', 0)}"
    )
    latency_ms = int(totals.get("total_latency_ms") or 0)
    click.echo(f"  latency:  {latency_ms} ms ({latency_ms/1000:.1f}s)")

    breakdown = (costs_data or {}).get("by_provider") or []
    if breakdown:
        click.echo()
        click.echo("  by provider/model:")
        # Column widths: provider 12, model 24, calls 5, cost 10
        click.echo(
            f"    {'provider':<12} {'model':<24} "
            f"{'calls':>5}  {'cost':>10}  {'latency':>10}"
        )
        for row in breakdown:
            provider = (row.get("provider") or "")[:12]
            model = (row.get("model") or "")[:24]
            calls = row.get("calls", 0)
            row_cost = float(row.get("cost_usd") or 0.0)
            row_latency = int(row.get("latency_ms") or 0)
            click.echo(
                f"    {provider:<12} {model:<24} "
                f"{calls:>5}  ${row_cost:>9.4f}  {row_latency:>7} ms"
            )


JOBS_TRACES_EPILOG = """
\b
Examples:
  scaffold jobs traces <job_id>
  scaffold jobs traces <job_id> --kind chat --limit 20
  scaffold jobs traces <job_id> --full
  scaffold jobs traces <job_id> --json | jq '.traces[].response_content'

Traces carry the full prompt/response CONTENT of each LLM call (the
metrics live under `jobs status --costs`). They exist only for calls made
while the orchestrator's `trace_capture_enabled` valve was on — an empty
list with `capture: off` means capture was never enabled, not that the
job made no calls. Default view previews each field; --full prints it whole.
"""


def _preview(value, width: int = 200) -> str:
    """One-line preview of a trace content field for the human view: collapse
    newlines, cap width. Full content is available via --full or --json."""
    if value is None:
        return "—"
    text = " ".join(str(value).split())
    return text if len(text) <= width else text[:width] + " […]"


@jobs.command("traces", help="Show the LLM request/response traces for a job.",
              epilog=JOBS_TRACES_EPILOG)
@click.argument("job_id")
@click.option("--limit", default=50, type=int, show_default=True,
              help="Max trace rows (1–500).")
@click.option("--offset", default=0, type=int, show_default=True,
              help="Rows to skip, for paging a long run.")
@click.option("--kind", "kind_filter", default=None,
              help="Filter to one request_kind: generate | chat | tool_call | embed.")
@click.option("--full", "show_full", is_flag=True,
              help="Print full content of each field instead of a one-line preview.")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON response.")
@click.pass_context
def jobs_traces(
    ctx: click.Context,
    job_id: str,
    limit: int,
    offset: int,
    kind_filter: str | None,
    show_full: bool,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    params = {"limit": limit, "offset": offset}
    if kind_filter:
        params["kind"] = kind_filter
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/trace/" + job_id, params=params)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return

    if not isinstance(data, dict):
        click.echo(_json.dumps(data, indent=2))
        return

    if data.get("data_source") == "error":
        click.echo("⚠ trace query failed; results may be incomplete")

    traces = data.get("traces") or []
    capture = "on" if data.get("capture_enabled") else "off"
    click.echo(f"job_id:  {data.get('job_id', job_id)}")
    click.echo(f"capture: {capture}")
    click.echo(f"traces:  {len(traces)} (limit={data.get('limit', limit)} "
               f"offset={data.get('offset', offset)})")

    if not traces:
        if capture == "off":
            _hint("trace capture is off — enable the `trace_capture_enabled` "
                  "valve to record content on future runs.")
        else:
            _hint("no traces recorded for this job in this page/kind window.")
        return

    for t in traces:
        click.echo()
        status = "ok" if t.get("success") else "ERR"
        header = (f"#{t.get('id')}  {t.get('request_kind')}"
                  f"  {t.get('provider')}/{t.get('model')}  [{status}]")
        if (ck := t.get("call_kind")):
            header += f"  kind={ck}"
        latency = t.get("latency_ms")
        if latency is not None:
            header += f"  {latency}ms"
        click.echo(header)
        render = (lambda v: str(v) if v is not None else "—") if show_full else _preview
        if t.get("system_prompt"):
            click.echo(f"  system:   {render(t['system_prompt'])}")
        click.echo(f"  request:  {render(t.get('request_content'))}")
        click.echo(f"  response: {render(t.get('response_content'))}")
        if t.get("tool_calls"):
            click.echo(f"  tools:    {_json.dumps(t['tool_calls'])}")
        if t.get("error"):
            click.secho(f"  error:    {render(t['error'])}", fg="red")


# ---------------------------------------------------------------------------
# project — convenience wrappers (Sprint U.4)
# Higher-level commands that combine multiple endpoint calls and resolve
# nicknames to UUIDs. Every wrapper PRINTS the underlying raw command it's
# running so the user learns the long form too.
# ---------------------------------------------------------------------------

PROJECT_EPILOG = """
\b
Examples:
  scaffold project new "build a markdown linter"
                                start a project; assigns a friendly nickname
  scaffold project resume <nickname-or-uuid>
                                read job state, dispatch to next valid action
  scaffold project list         show projects with their nicknames

Nicknames are stored locally at ~/.scaffold/nicknames.json (or
$XDG_CONFIG_HOME/scaffold/nicknames.json). They map to job UUIDs;
either form works wherever a job_id is accepted.
"""


@cli.group(help="High-level project commands (with friendly nicknames).", epilog=PROJECT_EPILOG)
def project() -> None:
    pass


PROJECT_NEW_EPILOG = """
\b
Examples:
  scaffold project new "build a markdown linter"
  scaffold project new "make a script that gzips files older than 7 days"

Equivalent to:
  scaffold ideate "<text>"   (then bookkeep the nickname locally)
"""


@project.command("new", help="Submit an idea and assign a friendly nickname.",
                 epilog=PROJECT_NEW_EPILOG)
@click.argument("idea", nargs=-1, required=True)
@click.option("--domain", default=None,
              help="Optional domain hint (eng/llm/rag/spec/prompt).")
@click.option("--dry-run", is_flag=True,
              help="Print what would be sent without calling the orchestrator.")
@click.pass_context
def project_new(
    ctx: click.Context,
    idea: tuple[str, ...],
    domain: str | None,
    dry_run: bool,
) -> None:
    idea_text = " ".join(idea).strip()
    if not idea_text:
        raise click.UsageError("idea text is required")

    cfg = ctx.obj["cfg"]
    payload: dict[str, Any] = {"idea": idea_text}
    if domain:
        payload["domain"] = domain

    # Print what the equivalent direct call would be — keeps the user
    # learning the underlying surface.
    click.secho(f"→ scaffold ideate {' '.join(['--domain', domain]) if domain else ''} \"{idea_text}\"".replace("  ", " "),
                fg="bright_black")

    if dry_run:
        click.echo("(dry-run — no call made)")
        return

    data = _ideate_and_wait(cfg, payload)       # §17.2802

    job_id = data.get("job_id") if isinstance(data, dict) else None
    status = data.get("status") if isinstance(data, dict) else None

    if not job_id:
        click.echo(_json.dumps(data, indent=2))
        click.secho("warning: orchestrator response missing job_id; nickname not stored",
                    fg="yellow", err=True)
        return

    nickname = _project.make_nickname(idea_text, job_id)
    _project.add_nickname(nickname, job_id)

    click.echo(f"job_id:   {job_id}")
    click.echo(f"nickname: {nickname}")
    click.echo(f"status:   {status}")

    feasibility = data.get("feasibility") if isinstance(data, dict) else None
    if isinstance(feasibility, dict):
        verdict = "feasible" if feasibility.get("feasible") else "blocked"
        confidence = feasibility.get("confidence")
        click.echo(f"feasibility: {verdict}  (confidence={confidence})")
        summary = feasibility.get("summary")
        if summary:
            click.echo(f"  {summary}")

    if status == "awaiting_confirmation":
        _hint(f"scaffold project resume {nickname}")


PROJECT_RESUME_EPILOG = """
\b
Examples:
  scaffold project resume markdown-linter-a4f2
  scaffold project resume <uuid>
  scaffold project resume <name> --dry-run   show what it would do, don't run

Resume reads the job's current status, looks up the orchestrator's
recommended next action (the same registry that powers `jobs status`'s
"Next steps:" block), and dispatches it. For `awaiting_confirmation`
that's `confirm`; for `failed`/`blocked` it's `retry`/`skip` (you'll
be prompted to pick); for `completed` it prints the compiled output.
"""


@project.command("resume", help="Read a job's state and run the next valid action.",
                 epilog=PROJECT_RESUME_EPILOG)
@click.argument("name_or_uuid")
@click.option("--dry-run", is_flag=True,
              help="Print what would be done without calling the orchestrator.")
@click.pass_context
def project_resume(ctx: click.Context, name_or_uuid: str, dry_run: bool) -> None:
    cfg = ctx.obj["cfg"]
    job_id = _project.resolve(name_or_uuid)
    if not job_id:
        click.secho(f"unknown nickname or UUID: {name_or_uuid}", fg="red", err=True)
        _hint("scaffold jobs list to see available jobs.")
        sys.exit(1)

    nickname_label = (
        name_or_uuid if not _project.looks_like_uuid(name_or_uuid)
        else (_project.reverse_lookup(job_id) or "(no nickname)")
    )

    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get_or_none(f"/exec/status/{job_id}")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if data is None or not isinstance(data, dict):
        click.secho(f"job {job_id} not found on the orchestrator.", fg="red", err=True)
        sys.exit(1)

    status = data.get("job_status") or "unknown"
    from scaffold_client.next_actions import filter_renderable  # §17.1135 — the ONE noise filter
    actions = filter_renderable(data.get("next_actions") or [])

    click.echo(f"job:    {nickname_label}  ({job_id})")
    click.echo(f"status: {status}")

    if not actions:
        click.echo("(nothing actionable from this state)")
        if status == "completed" and (compiled := data.get("compiled_output")):
            click.echo("\ncompiled_output:")
            click.echo(compiled[:2000] + ("\n[… truncated]" if len(compiled) > 2000 else ""))
        return

    # Pick the first non-wait action as the default "resume" target.
    # If there are multiple, list them and bail to the user — we don't
    # auto-pick destructive actions like delete.
    primary = actions[0]
    primary_action = primary.get("action")
    primary_command = primary.get("command")

    click.echo("")
    click.secho("would run:", fg="cyan", bold=True)
    if primary_command:
        click.echo(f"  {primary_command}")
    else:
        click.echo(f"  {primary.get('method','GET')} {primary.get('endpoint','')}")
    click.echo(f"  ({primary.get('description','')})")

    if len(actions) > 1:
        click.echo("")
        click.echo("other valid actions:")
        for a in actions[1:]:
            cmd = a.get("command") or f"{a.get('method','GET')} {a.get('endpoint','')}"
            click.echo(f"  • {cmd}   — {a.get('description','')}")

    if dry_run:
        click.echo("\n(dry-run — no call made)")
        return

    # Translate the primary action into an actual SDK call. Today we
    # support the common cases — confirm, retry_node, skip_node — and
    # bail to the user for anything else (delete, view_output, assist
    # subcommands) since those are state-altering or interactive.
    if primary_action == "confirm":
        click.echo(f"\nConfirming {job_id} (this may take a few minutes) …")
        try:
            with Client(cfg.api_url, cfg.api_key, timeout=3600.0) as c:
                resp = c.post("/ideate/confirm", json={"job_id": job_id})
            click.echo(f"status: {resp.get('status') if isinstance(resp, dict) else '?'}")
            _hint(f"scaffold project resume {nickname_label}")
        except CLIError as exc:
            click.secho(str(exc), fg="red", err=True)
            sys.exit(1)
    elif primary_action == "view_output":
        if (compiled := data.get("compiled_output")):
            click.echo("\ncompiled_output:")
            click.echo(compiled)
        else:
            click.echo("(no compiled output stored)")
    else:
        click.echo(
            f"\nThis action ({primary_action}) is destructive or interactive. "
            "Run the command above manually if you intend it."
        )


PROJECT_LIST_EPILOG = """
\b
Examples:
  scaffold project list
  scaffold project list --status awaiting_confirmation

Same data as `scaffold jobs list`, but rows are annotated with their
local nicknames where one is registered.
"""


@project.command("list", help="List jobs with their local nicknames.",
                 epilog=PROJECT_LIST_EPILOG)
@click.option("--limit", default=25, type=int, show_default=True)
@click.option("--status", "status_filter", default=None)
@click.pass_context
def project_list(ctx: click.Context, limit: int, status_filter: str | None) -> None:
    cfg = ctx.obj["cfg"]
    params: dict = {"limit": limit}
    if status_filter:
        params["status"] = status_filter
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/jobs", params=params)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    rows = data.get("jobs", []) if isinstance(data, dict) else []
    if not rows:
        click.echo("(no jobs)")
        _hint('scaffold project new "your idea here"')
        return

    click.echo(f"{'nickname':<28} {'status':<22} {'job_id':<38} title")
    click.echo("-" * 110)
    for r in rows:
        jid = str(r.get("id", ""))
        nick = _project.reverse_lookup(jid) or "—"
        st = str(r.get("status", ""))[:20]
        title = (r.get("title") or r.get("idea") or "")[:30]
        click.echo(f"{nick[:26]:<28} {st:<22} {jid[:36]:<38} {title}")


# ---------------------------------------------------------------------------
# config — fetch and render orchestrator's loaded Settings (Sprint U.5)
# ---------------------------------------------------------------------------

CONFIG_EPILOG = """
\b
Examples:
  scaffold config show                       every setting (table)
  scaffold config show --filter model        only fields matching "model"
  scaffold config show --non-defaults        only overridden fields
  scaffold config show --json                machine-readable

Sensitive values (anything looking like a key/secret/token/password)
are redacted to (set) / (unset). For the actual values, read .env
directly or `docker exec scaffold-orchestrator env`.
"""


@cli.group(help="Inspect orchestrator configuration.", epilog=CONFIG_EPILOG)
def config() -> None:
    pass


@config.command("show", help="List every setting with current value, default, and description.")
@click.option("--filter", "filter_str", default=None,
              help="Substring filter on field name (case-insensitive).")
@click.option("--non-defaults", is_flag=True,
              help="Only show fields whose runtime value differs from the default.")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON response.")
@click.pass_context
def config_show(
    ctx: click.Context,
    filter_str: str | None,
    non_defaults: bool,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/config")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return

    if not isinstance(data, dict) or "fields" not in data:
        click.echo(_json.dumps(data, indent=2))
        return

    fields = data["fields"]
    if filter_str:
        f_lower = filter_str.lower()
        fields = [f for f in fields if f_lower in f["name"].lower()]
    if non_defaults:
        fields = [f for f in fields if not f.get("is_default", False)]

    if not fields:
        click.echo("(no fields match the filter)")
        return

    click.echo(f"{'name':<38} {'value':<30} {'default':<22}")
    click.echo("-" * 92)
    for f in fields:
        name = f["name"][:36]
        value = str(f["value"])[:28]
        default = str(f["default"])[:20]
        marker = " " if f.get("is_default", False) else "*"
        click.echo(f"{marker} {name:<36} {value:<30} {default:<22}")
    click.echo("")
    click.echo(f"Total: {len(fields)} fields  (* = overridden from default)")
    if not non_defaults and not filter_str:
        click.echo(f"Of the {data['count']} settings, {len(data.get('redacted', []))} are redacted (keys/secrets/tokens).")


# ---------------------------------------------------------------------------
# whatnow — global "what should I do next" view (Sprint U.6)
# ---------------------------------------------------------------------------

WHATNOW_EPILOG = """
\b
Examples:
  scaffold whatnow                       every job that needs attention
  scaffold whatnow --limit 5             cap at 5 most-recent
  scaffold whatnow --json                machine-readable

Lists every job in a non-terminal status (anything that's not
completed/cancelled) and prints each with its recommended next action
from the local STATUS_EXPLAIN registry. Run `scaffold project resume
<nickname-or-uuid>` for the actual server-rendered next-step (with
concrete job_id and node_key already substituted).
"""

# Statuses where the user has nothing useful to do — filtered out of whatnow.
_TERMINAL_STATUSES = frozenset({"completed", "cancelled"})


@cli.command(help="Show every job that needs attention plus its recommended next step.",
             epilog=WHATNOW_EPILOG)
@click.option("--limit", default=10, type=int, show_default=True,
              help="Cap on the number of non-terminal jobs to show.")
@click.option("--json", "as_json", is_flag=True, help="Print the raw structured response.")
@click.pass_context
def whatnow(ctx: click.Context, limit: int, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/jobs", params={"limit": 50})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    rows = data.get("jobs", []) if isinstance(data, dict) else []
    actionable = [r for r in rows if r.get("status") not in _TERMINAL_STATUSES][:limit]

    if as_json:
        # Enrich each row with the local recommended action lookup.
        out = []
        for r in actionable:
            status = r.get("status", "")
            info = _project.STATUS_EXPLAIN.get(status, {})
            out.append({
                "job_id": r.get("id"),
                "title": r.get("title"),
                "status": status,
                "headline": info.get("headline", ""),
                "valid_actions": info.get("valid_actions", []),
                "nickname": _project.reverse_lookup(r.get("id") or ""),
            })
        click.echo(_json.dumps(out, indent=2))
        return

    if not actionable:
        click.echo("Nothing needs your attention right now.")
        click.echo("")
        click.echo("All jobs are either completed or cancelled.")
        _hint('scaffold project new "your idea here"  to start something.')
        return

    click.secho(f"{len(actionable)} job(s) need attention:", bold=True)
    click.echo("")

    for r in actionable:
        jid = r.get("id", "")
        nick = _project.reverse_lookup(jid) or "—"
        title = (r.get("title") or "")[:50]
        status = r.get("status", "?")
        info = _project.STATUS_EXPLAIN.get(status, {})
        headline = info.get("headline", "(unknown status)")
        actions = info.get("valid_actions", [])

        # Pick the most "actionable" valid action — skip wait/view_output
        # which are passive — to prioritize ones the user actually needs.
        action_priority = ["confirm", "next_step", "submit", "retry_node",
                           "skip_node", "resume", "delete", "abandon"]
        primary = next(
            (a for a in action_priority if a in actions),
            actions[0] if actions else None,
        )

        click.secho(f"  {nick}", fg="cyan", nl=False)
        if nick == "—":
            click.echo(f" ({jid[:8]}…)", nl=True)
        else:
            click.echo(f"  ({jid[:8]}…)")
        click.echo(f"    title:   {title}")
        click.secho(f"    status:  {status}", fg="yellow")
        click.echo(f"    why:     {headline}")
        if primary:
            target = nick if nick != "—" else jid
            cmd_map = {
                "confirm": f"scaffold project resume {target}",
                "retry_node": f"scaffold project resume {target}  (registry will pick the failed node)",
                "skip_node":  f"scaffold project resume {target}  (registry will pick the blocked node)",
                "next_step":  f"scaffold project resume {target}",
                "submit":     f"scaffold project resume {target}",
                "resume":     f"scaffold project resume {target}",
                "delete":     f"scaffold jobs delete {jid}",
                "abandon":    f"# (manual) /assist done {jid}",
            }
            click.secho(f"    next:    {cmd_map.get(primary, primary)}", fg="green")
        click.echo("")


# ---------------------------------------------------------------------------
# explain — local lookup, no network call
# ---------------------------------------------------------------------------

EXPLAIN_EPILOG = """
\b
Examples:
  scaffold explain awaiting_confirmation
  scaffold explain failed
  scaffold explain                       list every status

Plain-English description + valid next-step actions for a given job
status. Local lookup; no orchestrator call required.
"""


@cli.command(help="Explain what a job status means and what you can do from it.",
             epilog=EXPLAIN_EPILOG)
@click.argument("status", required=False)
def explain(status: str | None) -> None:
    if not status:
        click.echo("Known job statuses:")
        for name in _project.STATUS_EXPLAIN:
            entry = _project.STATUS_EXPLAIN[name]
            click.secho(f"  {name:<26}", fg="cyan", nl=False)
            click.echo(entry["headline"])
        click.echo("")
        click.echo("Run `scaffold explain <status>` for full details.")
        return

    info = _project.STATUS_EXPLAIN.get(status)
    if info is None:
        click.secho(f"unknown status: {status}", fg="red", err=True)
        click.echo("Known statuses: " + ", ".join(_project.STATUS_EXPLAIN.keys()))
        sys.exit(1)

    click.secho(f"{status}", fg="cyan", bold=True)
    click.echo(f"  {info['headline']}")
    click.echo("")
    click.echo("What happens next:")
    click.echo(f"  {info['what_happens']}")
    click.echo("")
    click.echo("Valid actions from this state:")
    for a in info["valid_actions"]:
        click.echo(f"  • {a}")


# ---------------------------------------------------------------------------
# Sprint U.7 — CLI parity sweep: extend `jobs`, add `research`, `schedule`,
# `rag`, `optimize`, `skip`, `model`. Closes the gap with the OWUI surface
# so anything reachable in chat is also reachable from the terminal.
# ---------------------------------------------------------------------------

# ---- jobs find / rename / delete (extending the existing `jobs` group) ----

JOBS_FIND_EPILOG = """
\b
Examples:
  scaffold jobs find linter              jobs whose title contains "linter"
  scaffold jobs find "build a"           multi-word search (use quotes)
  scaffold jobs find --json kube         machine-readable
"""


JOBS_CHANGES_EPILOG = """
\b
Examples:
  scaffold jobs changes <job_id>
  scaffold jobs changes <job_id> --json
  scaffold jobs changes <job_id> --revert 2
"""


@jobs.command("changes", help="§17.1047 — the plan change ledger: what confirmed fixes, decisions, notes and pins changed in the steps ahead.",
              epilog=JOBS_CHANGES_EPILOG)
@click.argument("job_id")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON response.")
@click.option("--revert", "revert_index", type=int, default=None,
              help="Revert the entry with this index (pending steps, unchanged since).")
@click.pass_context
def jobs_changes(ctx: click.Context, job_id: str, as_json: bool, revert_index: int | None) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            if revert_index is not None:
                res = c.post(f"/jobs/{job_id}/reconciliation/{revert_index}/revert", json={})
                click.secho(f"reverted: {', '.join(res.get('reverted') or []) or 'nothing (already reverted, committed, or edited since)'}",
                            fg="green" if res.get("reverted") else "yellow")
            data = c.get_or_none(f"/jobs/{job_id}/reconciliation")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if data is None:
        click.secho(f"job {job_id} not found", fg="yellow", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    entries = data.get("entries") or []
    if not entries:
        click.echo("no plan changes recorded")
        return
    labels = {"fix_confirmed": "fix confirmed", "decision": "decision", "note": "note", "substitution": "env pin",
              "model_proposed": "proposed after a fix (approved)"}
    for e in entries:
        head = f"[{e.get('index')}] {labels.get(e.get('trigger'), e.get('trigger'))} @ {e.get('source_node_key') or '-'}  {str(e.get('at') or '')[:19]}"
        if e.get("reverted_at"):
            head += "  (reverted)"
        click.secho(head, fg="cyan", bold=True)
        if e.get("trigger") == "decision":
            ch = e.get("chosen") or {}
            click.echo(f"    chosen ({ch.get('n')}) {ch.get('label')}; not "
                       + ("; ".join(f"({o.get('n')}) {o.get('label')}" for o in e.get("rejected") or []) or "none"))
        for c in e.get("corrections") or []:
            click.echo(f"    {c.get('old')} -> {c.get('new')} ({c.get('kind')})")
        for chg in e.get("changes") or []:
            mark = " (revertable)" if chg.get("node_key") in (e.get("revertable") or []) else ""
            click.echo(f"    {chg.get('node_key')}{mark}")
            click.secho(f"      - {str(chg.get('before') or '')[:160]}", fg="red")
            click.secho(f"      + {str(chg.get('after') or '')[:160]}", fg="green")
        if e.get("guidance_resets"):
            click.echo(f"    walkthroughs rewritten: {', '.join(e['guidance_resets'])}")


@jobs.command("find", help="Search jobs by title substring.", epilog=JOBS_FIND_EPILOG)
@click.argument("query", nargs=-1, required=True)
@click.option("--limit", default=25, type=int, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON response.")
@click.pass_context
def jobs_find(
    ctx: click.Context,
    query: tuple[str, ...],
    limit: int,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    q = " ".join(query).strip()
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/jobs", params={"q": q, "limit": limit})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return

    rows = data.get("jobs", []) if isinstance(data, dict) else []
    total = data.get("total", 0)
    if not rows:
        click.echo(f"(no jobs match '{q}')")
        return

    click.echo(f"{len(rows)} of {total} matching '{q}':")
    click.echo(f"{'job_id':<38} {'status':<24} title")
    click.echo("-" * 80)
    for r in rows:
        jid = str(r.get("id", ""))[:36]
        st = str(r.get("status", ""))[:22]
        title = (r.get("title") or "")[:60]
        click.echo(f"{jid:<38} {st:<24} {title}")


JOBS_RENAME_EPILOG = """
\b
Examples:
  scaffold jobs rename <job_id> "markdown linter — final"
  scaffold jobs rename <job_id> renamed via CLI
"""


@jobs.command("rename", help="Rename a job (set its title).", epilog=JOBS_RENAME_EPILOG)
@click.argument("job_id")
@click.argument("title", nargs=-1, required=True)
@click.pass_context
def jobs_rename(ctx: click.Context, job_id: str, title: tuple[str, ...]) -> None:
    cfg = ctx.obj["cfg"]
    new_title = " ".join(title).strip()
    if not new_title:
        raise click.UsageError("title is required")
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.patch(f"/jobs/{job_id}", json={"title": new_title})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"renamed {data.get('id', job_id)[:8]}: ", nl=False, fg="green")
    click.echo(data.get("title", new_title))


@jobs.command(
    "synthesis",
    help="Set the per-job W.7 synthesis override (--on / --off / --auto).",
)
@click.argument("job_id")
@click.option("--on", "decision", flag_value="on",
              help="Force synthesis ON for this job.")
@click.option("--off", "decision", flag_value="off",
              help="Force synthesis OFF for this job.")
@click.option("--auto", "decision", flag_value="auto",
              help="Clear the override (job inherits the global setting).")
@click.pass_context
def jobs_synthesis(ctx: click.Context, job_id: str, decision: str | None) -> None:
    """X.6 — flip a job's per-call synthesis override.

    Maps to ``PATCH /jobs/{id}/synthesis``. The orchestrator stores the
    bool/null on ``jobs.compile_synthesis_override``; the next compile
    pass for this job consults it before falling back to the global
    ``settings.compile_synthesis_enabled`` flag.
    """
    if decision is None:
        raise click.UsageError(
            "exactly one of --on, --off, or --auto is required"
        )
    override: bool | None
    if decision == "on":
        override = True
    elif decision == "off":
        override = False
    else:  # "auto"
        override = None
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.patch(f"/jobs/{job_id}/synthesis", json={"override": override})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    rendered = (
        "auto (inherits global)" if data.get("override") is None
        else ("on" if data.get("override") else "off")
    )
    click.secho(
        f"synthesis override for {data.get('job_id', job_id)[:8]}: ",
        nl=False, fg="green",
    )
    click.echo(rendered)


JOBS_DELETE_EPILOG = """
\b
Examples:
  scaffold jobs delete <job_id>          confirmation prompt first
  scaffold jobs delete <job_id> --yes    skip confirmation (scripts/CI)

Hard-delete is final — cascades to dag_nodes, execution_logs, artifacts,
error_logs. Knowledge-base entries are NOT removed.
"""


@jobs.command("delete", help="Hard-delete a job (cascades to its DAG + logs).",
              epilog=JOBS_DELETE_EPILOG)
@click.argument("job_id")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def jobs_delete(ctx: click.Context, job_id: str, yes: bool) -> None:
    cfg = ctx.obj["cfg"]
    if not yes:
        click.confirm(f"Delete job {job_id}? (cascades to DAG + logs)", abort=True)
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            c.delete(f"/jobs/{job_id}")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"deleted {job_id[:8]}", fg="green")


@jobs.command("cancel", help="Stop a job — including a run that keeps going after you Ctrl-C its stream.")
@click.argument("job_id")
@click.option("--reason", default=None, help="Why (recorded on the job's history).")
@click.pass_context
def jobs_cancel(ctx: click.Context, job_id: str, reason: str | None) -> None:
    """§17.2796 — POST /jobs/{id}/cancel. /execute/all is a detached run
    (§17.1007): closing the CLI's stream does not stop it; this does."""
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.post(f"/jobs/{job_id}/cancel", json={"reason": reason} if reason else None)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    data = data if isinstance(data, dict) else {}
    if data.get("was_already_cancelled"):
        click.secho(f"{job_id[:8]} was already cancelled", fg="yellow")
    else:
        click.secho(f"cancelled {job_id[:8]} (was {data.get('status_before', '?')})", fg="green")


@jobs.command("cleanup", help="Sweep stale jobs (calls /jobs/cleanup).")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def jobs_cleanup(ctx: click.Context, yes: bool, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    if not yes:
        click.confirm(
            "Run stale-job reaper now? (resets orphans, cancels long-idle jobs)",
            abort=True,
        )
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.post("/jobs/cleanup", json={})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    if isinstance(data, dict):
        counts = {k: v for k, v in data.items() if isinstance(v, int)}
        if counts:
            click.secho("reaped:", fg="green", bold=True)
            for k, v in sorted(counts.items()):
                click.echo(f"  {k}: {v}")
        else:
            click.echo(_json.dumps(data, indent=2))


# ---- skip (top-level; needs both job_id and node_key per docs) ----

SKIP_EPILOG = """
\b
Examples:
  scaffold skip <job_id> <node_key>      mark a stuck node as skipped
  scaffold skip <job_id> verify_design   downstream nodes proceed

`/results <job_id>` for a failed/blocked job pre-fills both arguments.
"""


@cli.command(help="Mark a DAG node as skipped to unblock downstream execution.",
             epilog=SKIP_EPILOG)
@click.argument("job_id")
@click.argument("node_key")
@click.option("--reason", default=None, help="Why the step is skipped (recorded on the step).")
@click.pass_context
def skip(ctx: click.Context, job_id: str, node_key: str, reason: str | None) -> None:
    cfg = ctx.obj["cfg"]
    body = {"job_id": job_id, "node_key": node_key}
    if reason:
        body["reason"] = reason
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.post("/skip", json=body)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if isinstance(data, dict) and data.get("status") == "error":
        click.secho(str(data.get("message") or "skip refused"), fg="red", err=True)
        sys.exit(1)
    click.secho(f"skipped {node_key} on {job_id[:8]}", fg="green")
    if isinstance(data, dict) and (message := data.get("message")):
        click.echo(f"  {message}")          # §17.2065 — names the job's status after the skip
    elif isinstance(data, dict) and (status := data.get("status")):
        click.echo(f"  step status now: {status}")
    _hint(f"scaffold jobs status {job_id}")


# ---- research group ------------------------------------------------------

RESEARCH_EPILOG = """
\b
Examples:
  scaffold research topic "kubernetes pod lifecycle" --depth medium
  scaffold research url https://en.wikipedia.org/wiki/Embedding
  scaffold research github anthropics/anthropic-sdk-python
  scaffold research openapi https://petstore3.swagger.io/api/v3/openapi.json
  scaffold research list
  scaffold research find "kubernetes"

Subcommands:
  topic / url / github / openapi   start a detached run and follow it (Ctrl-C leaves it running)
  reply / cancel                   answer a paused session / stop a run
  list / find / rename / delete    manage saved sessions
"""


@cli.group(help="Run autonomous research or manage saved sessions.",
           epilog=RESEARCH_EPILOG)
def research() -> None:
    pass


def _print_stream_event(evt: dict) -> None:
    """One ``[event] first_key=value`` line per streamed frame."""
    name = evt.get("event", "?")
    data = evt.get("data", {})
    snippet = ""
    if isinstance(data, dict):
        first_key = next(iter(data), None)
        if first_key:
            snippet = f"{first_key}={str(data[first_key])[:60]}"
    else:
        snippet = str(data)[:80]
    click.secho(f"[{name}] ", fg="cyan", nl=False)
    click.echo(snippet)


#: §17.2800 — how many times a dropped research tail re-attaches (OWUI uses 3 too, §17.2222).
_RESEARCH_REATTACH_MAX = 3


def _stream_research(api_url: str, api_key: str | None, payload: dict | None = None, *,
                     reply: tuple[str, str] | None = None) -> None:
    """§17.2800 — start research as a DETACHED run and tail it to its end.

    This used to stream ``POST /research`` (or ``/research/reply``), which IS
    the run: the server finalizes the session ``cancelled`` (client_disconnect)
    when the client goes away — and the CLI went away itself, breaking out on
    the ``convergence`` frame, so every converged run lost its summary. Now
    ``POST /research/runs`` (or ``/research/runs/reply``) starts the run and
    ``GET /research/runs/{id}/stream`` tails it until the SERVER ends it; a
    dropped tail re-attaches after its last event (``Last-Event-ID``), and
    Ctrl-C leaves the run going (``scaffold research cancel <run_id>``)."""
    import httpx
    from scaffold_client import AsyncClient

    run: dict[str, Any] = {"id": "", "last": None}

    async def _run() -> None:
        async with AsyncClient(api_url, api_key=api_key, timeout=3600.0) as c:
            if reply is not None:
                started = await c.start_research_reply_run(*reply)
            else:
                started = await c.start_research_run(**(payload or {}))
            run["id"] = str((started or {}).get("run_id") or "") if isinstance(started, dict) else ""
            if not run["id"]:
                click.secho("research started but the orchestrator returned no run id — "
                            "check `scaffold research list`.", fg="yellow", err=True)
                return
            click.secho(f"run {run['id']} — it keeps going if this terminal closes "
                        f"(`scaffold research cancel {run['id']}` stops it)", dim=True)
            last_id: str | None = None
            for attempt in range(_RESEARCH_REATTACH_MAX + 1):
                try:
                    async for evt in c.aiter_research_run(run["id"], last_event_id=last_id):
                        last_id = evt.get("id") or last_id
                        run["last"] = evt
                        _print_stream_event(evt)
                    return
                except httpx.TransportError as exc:
                    if attempt == _RESEARCH_REATTACH_MAX:
                        raise
                    click.secho(f"(stream dropped: {type(exc).__name__} — re-attaching to run {run['id']})",
                                fg="yellow", err=True)

    _run_stream(_run, label="research",
                interrupted=lambda: ("stopped following — the research keeps going on the server"
                                     + (f"; `scaffold research cancel {run['id']}` stops it." if run["id"] else ".")))
    last = run["last"] or {}
    data = last.get("data") if isinstance(last.get("data"), dict) else {}
    if last.get("event") == "awaiting_reply":
        sid = data.get("session_id") or "<session_id>"
        _hint(f'scaffold research reply {sid} "<your answer>"')
    elif last.get("event") == "research_complete":
        _hint("scaffold research list")


@research.command("cancel", help="Stop a detached research run (closing its stream does not).")
@click.argument("run_id")
@click.pass_context
def research_cancel(ctx: click.Context, run_id: str) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.post(f"/research/runs/{run_id}/cancel")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if isinstance(data, dict) and data.get("cancelled"):
        click.secho(f"cancelled research run {run_id}", fg="green")
    else:
        click.secho(f"research run {run_id} was not running", fg="yellow")


@research.command("topic", help="Autonomous research on a topic — search → distill → ingest.")
@click.argument("topic_text", nargs=-1, required=True)
@click.option("--depth", type=click.Choice(["shallow", "medium", "deep"]),
              default="medium", show_default=True)
@click.option("--domain", default=None, help="Optional Milvus partition hint.")
@click.pass_context
def research_topic(
    ctx: click.Context,
    topic_text: tuple[str, ...],
    depth: str,
    domain: str | None,
) -> None:
    cfg = ctx.obj["cfg"]
    topic = " ".join(topic_text).strip()
    if not topic:
        raise click.UsageError("topic is required")
    payload = {"topic": topic, "depth": depth}
    if domain:
        payload["domain"] = domain
    click.echo(f"researching: {topic}  (depth={depth})")
    _stream_research(cfg.api_url, cfg.api_key, payload)


@research.command("url", help="Ingest a single web page (no search step).")
@click.argument("url")
@click.pass_context
def research_url(ctx: click.Context, url: str) -> None:
    cfg = ctx.obj["cfg"]
    click.echo(f"ingesting: {url}")
    _stream_research(cfg.api_url, cfg.api_key, {"topic": url, "depth": "shallow"})


@research.command("github", help="Ingest a GitHub repo's docs (README + docs/**).")
@click.argument("owner_repo")
@click.pass_context
def research_github(ctx: click.Context, owner_repo: str) -> None:
    cfg = ctx.obj["cfg"]
    click.echo(f"ingesting github:{owner_repo}")
    _stream_research(cfg.api_url, cfg.api_key, {"topic": f"github:{owner_repo}", "depth": "shallow"})


@research.command("openapi", help="Ingest an OpenAPI/Swagger spec (one entry per endpoint).")
@click.argument("spec_url")
@click.pass_context
def research_openapi(ctx: click.Context, spec_url: str) -> None:
    cfg = ctx.obj["cfg"]
    click.echo(f"ingesting openapi:{spec_url}")
    _stream_research(cfg.api_url, cfg.api_key, {"topic": f"openapi:{spec_url}", "depth": "shallow"})


@research.command("reply", help="Resume a paused autonomous research session.")
@click.argument("session_id")
@click.argument("message", nargs=-1, required=True)
@click.pass_context
def research_reply(
    ctx: click.Context, session_id: str, message: tuple[str, ...],
) -> None:
    """Answer a session that paused for clarification — a detached run, tailed
    like ``research topic`` (§17.2800)."""
    cfg = ctx.obj["cfg"]
    reply_text = " ".join(message).strip()
    if not reply_text:
        raise click.UsageError("reply message is required")
    click.echo(f"replying to {session_id}: {reply_text[:80]}")
    _stream_research(cfg.api_url, cfg.api_key, reply=(session_id, reply_text))


@research.command("pdf", help="Ingest a PDF document (multipart upload, streamed).")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, readable=True))
@click.option("--extractor", type=click.Choice(["auto", "pypdf", "plumber"]),
              default="auto", show_default=True)
@click.option("--domain", default=None, help="Optional Milvus partition hint.")
@click.pass_context
def research_pdf(
    ctx: click.Context, path: str, extractor: str, domain: str | None,
) -> None:
    """Streams /research/pdf — multipart upload + ingestion events."""
    from scaffold_client import AsyncClient

    cfg = ctx.obj["cfg"]
    click.echo(f"ingesting pdf: {path}  (extractor={extractor})")

    async def _run() -> None:
        async with AsyncClient(cfg.api_url, api_key=cfg.api_key, timeout=3600.0) as c:
            async for evt in c.aiter_research_pdf(
                path, extractor=extractor, domain=domain,
            ):
                _print_stream_event(evt)
                name = evt.get("event", "?")
                if name in ("research_complete", "ingestion_complete", "done"):  # §17.1133
                    break

    _run_stream(_run, label="pdf ingest", interrupted="interrupted — the PDF ingest stops with this stream.")


@research.command("list", help="List recent research sessions.")
@click.option("--limit", default=25, type=int, show_default=True)
@click.option("--status", "status_filter", default=None,
              help="Filter by session status (running, completed, failed, ...).")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def research_list(
    ctx: click.Context,
    limit: int,
    status_filter: str | None,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    params: dict = {"limit": limit}
    if status_filter:
        params["status"] = status_filter
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/research/sessions", params=params)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return

    rows = data.get("sessions", []) if isinstance(data, dict) else []
    total = data.get("total", 0)
    if not rows:
        click.echo("(no sessions)")
        return
    click.echo(f"{len(rows)} of {total}:")
    click.echo(f"{'session_id':<38} {'status':<14} {'depth':<8} {'entries':>8}  topic")
    click.echo("-" * 100)
    for r in rows:
        sid = str(r.get("id", ""))[:36]
        st = str(r.get("status", ""))[:12]
        dp = str(r.get("depth", ""))[:6]
        ent = r.get("total_entries_ingested", 0)
        topic = (r.get("topic") or "")[:50]
        click.echo(f"{sid:<38} {st:<14} {dp:<8} {ent:>8}  {topic}")


@research.command("find", help="Search research sessions by topic substring.")
@click.argument("query", nargs=-1, required=True)
@click.option("--limit", default=25, type=int, show_default=True)
@click.pass_context
def research_find(ctx: click.Context, query: tuple[str, ...], limit: int) -> None:
    cfg = ctx.obj["cfg"]
    q = " ".join(query).strip()
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/research/sessions", params={"q": q, "limit": limit})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    rows = data.get("sessions", []) if isinstance(data, dict) else []
    total = data.get("total", 0)
    if not rows:
        click.echo(f"(no sessions match '{q}')")
        return
    click.echo(f"{len(rows)} of {total} matching '{q}':")
    for r in rows:
        click.echo(f"  {str(r.get('id',''))[:8]}  {r.get('status',''):<14}  {(r.get('topic') or '')[:60]}")


@research.command("rename", help="Rename a research session (set its topic).")
@click.argument("session_id")
@click.argument("topic", nargs=-1, required=True)
@click.pass_context
def research_rename(ctx: click.Context, session_id: str, topic: tuple[str, ...]) -> None:
    cfg = ctx.obj["cfg"]
    new_topic = " ".join(topic).strip()
    if not new_topic:
        raise click.UsageError("topic is required")
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.patch(f"/research/sessions/{session_id}", json={"topic": new_topic})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"renamed {data.get('id', session_id)[:8]}: ", nl=False, fg="green")
    click.echo(data.get("topic", new_topic))


@research.command("delete", help="Hard-delete a research session (KB entries are kept).")
@click.argument("session_id")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def research_delete(ctx: click.Context, session_id: str, yes: bool) -> None:
    cfg = ctx.obj["cfg"]
    if not yes:
        click.confirm(f"Delete research session {session_id}? "
                      "(KB entries already in Milvus stay.)", abort=True)
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            c.delete(f"/research/sessions/{session_id}")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"deleted research session {session_id[:8]}", fg="green")


# ---- schedule group ------------------------------------------------------

SCHEDULE_EPILOG = """
\b
Examples:
  scaffold schedule list
  scaffold schedule add "0 9 * * 1" "kubernetes news" --depth medium
  scaffold schedule add "0 9 * * 1" "ny news" --tz America/New_York
  scaffold schedule delete 3

Cron format: minute hour day-of-month month day-of-week.
"""


@cli.group(help="Manage recurring research schedules.", epilog=SCHEDULE_EPILOG)
def schedule() -> None:
    pass


@schedule.command("list", help="List every saved schedule.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def schedule_list(ctx: click.Context, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/schedule")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    rows = data.get("schedules", []) if isinstance(data, dict) else []
    if not rows:
        click.echo("(no schedules)")
        _hint('scaffold schedule add "0 9 * * 1" "your topic"')
        return
    click.echo(f"{'id':<5} {'cron':<16} {'depth':<8} {'tz':<22} {'runs':>5}  topic")
    click.echo("-" * 90)
    for r in rows:
        click.echo(f"{r.get('id',''):<5} "
                   f"{r.get('cron_expression',''):<16} "
                   f"{r.get('depth',''):<8} "
                   f"{r.get('timezone',''):<22} "
                   f"{r.get('run_count',0):>5}  {(r.get('topic') or '')[:40]}")


@schedule.command("add", help="Create a new recurring research schedule.")
@click.argument("cron_expression")
@click.argument("topic", nargs=-1, required=True)
@click.option("--depth", type=click.Choice(["shallow", "medium", "deep"]),
              default="medium", show_default=True)
@click.option("--tz", "timezone", default="UTC", show_default=True,
              help="IANA timezone (e.g. America/New_York).")
@click.pass_context
def schedule_add(
    ctx: click.Context,
    cron_expression: str,
    topic: tuple[str, ...],
    depth: str,
    timezone: str,
) -> None:
    cfg = ctx.obj["cfg"]
    topic_text = " ".join(topic).strip()
    if not topic_text:
        raise click.UsageError("topic is required")
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.post("/schedule", json={
                "topic": topic_text,
                "cron_expression": cron_expression,
                "depth": depth,
                "timezone": timezone,
            })
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"scheduled #{data.get('id')}: ", fg="green", nl=False)
    click.echo(data.get("topic", topic_text))
    click.echo(f"  cron: {data.get('cron_expression')} ({data.get('timezone','UTC')})  depth: {data.get('depth')}")
    if (next_run := data.get("next_run_at")):
        click.echo(f"  next run: {next_run}")


@schedule.command("delete", help="Remove a saved schedule.")
@click.argument("schedule_id", type=int)
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def schedule_delete(ctx: click.Context, schedule_id: int, yes: bool) -> None:
    cfg = ctx.obj["cfg"]
    if not yes:
        click.confirm(f"Delete schedule #{schedule_id}?", abort=True)
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            c.delete(f"/schedule/{schedule_id}")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"deleted schedule #{schedule_id}", fg="green")


# ---- rag (knowledge-base query) -----------------------------------------

RAG_EPILOG = """
\b
Examples:
  scaffold rag "kubernetes pod lifecycle"
  scaffold rag --top-k 10 "embedding similarity"
  scaffold rag --json "milvus index" | jq '.results[0]'
"""


class _RagGroup(click.Group):
    """Routes bare ``scaffold rag <text...>`` to the ``query`` subcommand
    so the U.7 form keeps working after we promoted ``rag`` to a group.

    Heuristic: if the first non-flag argument doesn't match a known
    subcommand, prepend ``query``. Flags (``--top-k``, ``--json``, ``-h``)
    pass through unchanged because they belong to the subcommand.
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        first_positional = next((a for a in args if not a.startswith("-")), None)
        if first_positional is not None and first_positional not in self.commands:
            args = ["query"] + args
        return super().parse_args(ctx, args)


@cli.group(cls=_RagGroup, help="Query or audit the Milvus knowledge base.",
           epilog=RAG_EPILOG)
def rag() -> None:
    pass


@rag.command("query", help="Query the knowledge base.")
@click.argument("query", nargs=-1, required=True)
@click.option("--top-k", type=int, default=5, show_default=True)
@click.option("--domain", default=None, help="Restrict to one Milvus partition.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def rag_query(
    ctx: click.Context,
    query: tuple[str, ...],
    top_k: int,
    domain: str | None,
    as_json: bool,
) -> None:
    _run_rag_query(ctx, query, top_k, domain, as_json)


def _run_rag_query(
    ctx: click.Context,
    query: tuple[str, ...],
    top_k: int,
    domain: str | None,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    q = " ".join(query).strip()
    payload: dict = {"query": q, "top_k": top_k}
    if domain:
        payload["domain"] = domain
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.post("/rag", json=payload)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    results = data.get("results", []) if isinstance(data, dict) else []
    if not results:
        click.echo("(no results)")
        return
    for i, r in enumerate(results, 1):
        # §17.2804 — RagResultDict (app/modules/_rag_protocol.py): the text is
        # `content`, the score `scores.final` (confidence_score is the entry's
        # stored confidence). The CLI read `score` / `text`: 0.000 and blank.
        scores = r.get("scores") if isinstance(r.get("scores"), dict) else {}
        score = scores.get("final", r.get("confidence_score", 0.0)) or 0.0
        click.secho(f"#{i}  ", fg="cyan", nl=False)
        click.echo(f"score={float(score):.3f}  domain={r.get('domain','?')}"
                   + (f"  {r['title']}" if r.get("title") else ""))
        text_preview = (r.get("content") or "")[:200].replace("\n", " ")
        click.echo(f"     {text_preview}…")


@rag.command("dedup", help="Show the near-duplicate rejection log.")
@click.option("--limit", type=int, default=50, show_default=True)
@click.option("--offset", type=int, default=0, show_default=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def rag_dedup(
    ctx: click.Context, limit: int, offset: int, as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/rag/dedup", params={"limit": limit, "offset": offset})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    rows = (data or {}).get("entries", []) if isinstance(data, dict) else []
    total = (data or {}).get("total", len(rows))
    if not rows:
        click.echo("(no dedup entries)")
        return
    click.echo(f"{len(rows)} of {total}:")
    click.echo(f"{'action':<12} {'similarity':>10}  {'existing entry'}")
    click.echo("-" * 90)
    for r in rows:
        # Live shape uses `action_taken` + `similarity_score`; older test
        # fixtures used `action` + `similarity`. Accept both for symmetry
        # with `/status` field fallbacks.
        action = str(r.get("action_taken") or r.get("action", "?"))[:10]
        sim = r.get("similarity_score")
        if sim is None:
            sim = r.get("similarity")
        sim_s = f"{sim:>10.3f}" if isinstance(sim, (int, float)) else f"{'-':>10}"
        existing = str(r.get("existing_entry_id") or r.get("url") or "")[:60]
        click.echo(f"{action:<12} {sim_s}  {existing}")


# ---- optimize -----------------------------------------------------------

OPTIMIZE_EPILOG = """
\b
Examples:
  scaffold optimize "Please could you maybe write a function that..."
  scaffold optimize --skip-verify "rewrite this prompt to be terse"
"""


@cli.command(help="Optimize a prompt — strip filler, rewrite, verify.",
             epilog=OPTIMIZE_EPILOG)
@click.argument("prompt", nargs=-1, required=True)
@click.option("--skip-verify", is_flag=True,
              help="Skip the LLM verification step (faster, looser).")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def optimize(
    ctx: click.Context,
    prompt: tuple[str, ...],
    skip_verify: bool,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    p = " ".join(prompt).strip()
    if not p:
        raise click.UsageError("prompt is required")
    try:
        with Client(cfg.api_url, cfg.api_key, timeout=120.0) as c:
            data = c.post("/optimize", json={"prompt": p, "skip_verify": skip_verify})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    if isinstance(data, dict):
        click.secho("optimized:", fg="green", bold=True)
        click.echo(data.get("optimized_prompt", ""))
        if (score := data.get("clarity_score")) is not None:
            click.echo("")
            click.echo(f"clarity score: {score}")
        # §17.2183 — /optimize returns `intent_preserved`
        # (PromptOptimizeResult); `intent_verified` never existed, so the
        # line never printed.
        if (preserved := data.get("intent_preserved")) is not None:
            click.echo(f"intent preserved: {preserved}")


# ---- model group --------------------------------------------------------

MODEL_EPILOG = """
\b
Examples:
  scaffold model list                            current per-role model assignments
  scaffold model available                       models loaded on Ollama
  scaffold model providers                       which providers are registered + key status
  scaffold model set general claude-haiku-4-5 --provider anthropic
                                                 write MODEL_GENERAL + MODEL_GENERAL_PROVIDER to .env
                                                 AND remove any model_general pin from
                                                 pipelines/scaffold_router/valves.json
  scaffold model set router qwen3-vl:235b-instruct-cloud
                                                 swap a role's model; provider unchanged
  scaffold model unset coder                     remove MODEL_CODER override; orchestrator + pipeline
                                                 fall back to their Settings/template defaults
  scaffold model set general --dry-run ...       print the edits without writing
  scaffold model changes                         recent engine model changes (who, before -> after)
  scaffold model undo                            undo YOUR last engine model change (shows it, asks)
  scaffold model undo <change-set-id> --yes      undo that change-set without the prompt

§17.347. Writes .env (the orchestrator's role config). §17.2181: a
model_<role> key in pipelines/scaffold_router/valves.json is a per-job PIN
that beats the engine on every chat-launched job, so `set`/`unset` REMOVE
it — chat jobs then follow the engine's role. A role persisted through the
API (`/model set` in chat, the wizard) still beats .env: check
`scaffold model list`. Restart is NOT automatic —
the command prints the exact `docker restart ...` line and you decide
when to apply (in case a job is mid-flight).

Locked roles (`embedder`, `reranker`) are config-locked per the invariants
in OVERVIEW.md §15 — set/unset on those will error.
"""

# §17.347 — tunable model roles. Keep in sync with app/config.py Settings
# and pipelines/scaffold_router.py Valves. Roles in PIPELINE_HAS_VALVE have a
# per-job pin valve in pipelines/scaffold_router/valves.json, which `set` and
# `unset` remove (§17.2181 — a pin overrides the engine on chat jobs); roles
# only in TUNABLE_ROLES have no pipeline valve (currently just `cloud_heavy`).
TUNABLE_ROLES: tuple[str, ...] = (
    "general", "verifier", "coder", "router",
    "fallback", "cloud_alt", "cloud_heavy",
)
PIPELINE_HAS_VALVE: frozenset[str] = frozenset({
    "general", "verifier", "coder", "router", "fallback", "cloud_alt",
})
LOCKED_ROLES: frozenset[str] = frozenset({"embedder", "reranker", "embedder_pipeline"})
KNOWN_PROVIDERS: tuple[str, ...] = ("ollama", "openai", "anthropic")


def _resolve_repo_root(cwd: "Path | None" = None) -> "Path | None":
    """Find the directory holding the orchestrator's .env (walk up from cwd).

    Returns None if no .env found within 6 levels — caller decides whether
    that's fatal. The lookup mirrors ``cli/scaffold_cli/config.py``'s
    ``_walk_for_dotenv`` so behavior is consistent across the CLI.
    """
    from pathlib import Path
    cur = (cwd or Path.cwd()).resolve()
    for _ in range(6):
        if (cur / ".env").is_file():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent
    return None


def _update_env_var(env_path: "Path", key: str, value: str) -> str:
    """Write or update a ``KEY=value`` line in .env. Preserves all other
    lines verbatim (including comments and blank lines). Returns a
    short human-readable change description.

    If KEY is present (commented out OR active) the first active match is
    replaced. If KEY is only present commented-out, we append a new active
    line at the end (don't uncomment — the comment may carry intent).
    If KEY is absent entirely, append at the end.
    """
    lines = env_path.read_text().splitlines()
    new_line = f"{key}={value}"
    for i, ln in enumerate(lines):
        stripped = ln.lstrip()
        if stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        existing_key, _, _ = stripped.partition("=")
        if existing_key.strip() == key:
            if ln == new_line:
                return f"{key} already set to {value!r}"
            lines[i] = new_line
            env_path.write_text("\n".join(lines) + ("\n" if env_path.read_text().endswith("\n") else ""))
            return f"updated {key}={value!r}"
    # Not present as active line — append.
    text = env_path.read_text()
    sep = "" if text.endswith("\n") else "\n"
    env_path.write_text(text + sep + new_line + "\n")
    return f"added {key}={value!r}"


def _remove_env_var(env_path: "Path", key: str) -> str:
    """Remove the first active ``KEY=...`` line from .env. Comments
    referencing the key are left intact (they document intent).
    Returns a short human-readable change description.
    """
    lines = env_path.read_text().splitlines()
    keep: list[str] = []
    removed = False
    for ln in lines:
        stripped = ln.lstrip()
        if not removed and not stripped.startswith("#") and "=" in stripped:
            existing_key, _, _ = stripped.partition("=")
            if existing_key.strip() == key:
                removed = True
                continue  # drop this line
        keep.append(ln)
    if not removed:
        return f"{key} was not set (no change)"
    env_path.write_text("\n".join(keep) + ("\n" if env_path.read_text().endswith("\n") else ""))
    return f"removed {key}="


def _remove_pipeline_valve(valves_path: "Path", key: str) -> str:
    """Remove ``key`` from the OWUI pipeline's live valves.json. The
    valve falls back to its default on next pipeline restart — for a
    model_<role> valve that is empty, i.e. no per-job pin (§17.2181).
    """
    if not valves_path.is_file():
        return "pipeline valves file missing — no change"
    try:
        data = _json.loads(valves_path.read_text())
    except Exception:
        return "pipeline valves file unreadable — no change"
    if not isinstance(data, dict) or key not in data:
        return f"pipeline valve {key!r} not set — no change"
    prev = data.pop(key)
    valves_path.write_text(_json.dumps(data, indent=2) + "\n")
    return f"removed pipeline valve {key}= (was {prev!r})"


def _check_compose_shadow(repo_root: "Path", env_key: str) -> str | None:
    """§17.349 — catch the §17.348 silent-shadow class.

    Grep ``docker-compose.yml`` for an unparameterized ``<env_key>: <literal>``
    line. Docker Compose's ``environment:`` block wins over ``env_file:``,
    so if compose hardcodes the var, writing to ``.env`` has no effect —
    the operator restarts, sees no change, and the CLI looks broken.

    Returns a warning string when a shadow is found, or ``None`` if clean.
    Matches ONLY the ``KEY: bareword`` pattern; ``KEY: ${VAR:-default}`` is
    the correct form and is intentionally not flagged.
    """
    compose = repo_root / "docker-compose.yml"
    if not compose.is_file():
        return None
    try:
        text = compose.read_text()
    except Exception:
        return None
    # Match `<spaces>KEY: <value>` where value is NOT `$...` (the
    # parameterized form). The `KEY` must match env_key exactly to avoid
    # false positives on similar-named vars.
    import re
    pattern = re.compile(
        rf"^\s+{re.escape(env_key)}:\s+([^\s$\"'#].*?)\s*$",
        re.MULTILINE,
    )
    for m in pattern.finditer(text):
        value = m.group(1).strip()
        # Skip parameterized forms — defensive in case the regex matches
        # something weird.
        if value.startswith("$"):
            continue
        return (
            f"docker-compose.yml hardcodes {env_key}={value!r} in an "
            f"environment: block. Compose env wins over .env, so this "
            f"change will not take effect until you also parameterize "
            f"the compose line (see §17.348 for the pattern)."
        )
    return None


@cli.group(help="Inspect model role assignments and Ollama availability.",
           epilog=MODEL_EPILOG)
def model() -> None:
    pass


@model.command("list", help="Show current per-role model assignments (from /config).")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def model_list(ctx: click.Context, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/config")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    fields = data.get("fields", []) if isinstance(data, dict) else []
    rows = [f for f in fields if f["name"].startswith("model_")]

    if as_json:
        click.echo(_json.dumps(rows, indent=2))
        return
    if not rows:
        click.echo("(no model_* settings exposed by /config)")
        return
    click.echo(f"{'role':<32} {'value':<48} {'default?':<8}")
    click.echo("-" * 92)
    for r in rows:
        name = r["name"][:30]
        val = str(r["value"])[:46]
        is_default = "yes" if r.get("is_default") else "no"
        click.echo(f"{name:<32} {val:<48} {is_default:<8}")


@model.command("available", help="List models currently loaded on Ollama (via /health).")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def model_available(ctx: click.Context, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/health")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    ollama = (data or {}).get("checks", {}).get("ollama", {})
    models = ollama.get("models_loaded", [])
    if as_json:
        click.echo(_json.dumps(models, indent=2))
        return
    if not models:
        click.echo("(no models loaded — Ollama may be down)")
        return
    click.echo(f"{len(models)} models loaded on Ollama:")
    for m in sorted(models):
        click.echo(f"  {m}")


@model.command("providers", help="Show registered providers + API-key status (§17.347).")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def model_providers(ctx: click.Context, as_json: bool) -> None:
    """Hardcoded list of providers shipped with scaffold-engine plus a
    best-effort key/health check pulled from the orchestrator's /config.

    Keeps logic out of a new HTTP endpoint — the provider list changes
    rarely (Anthropic landed in §17.345; before that, a year between
    additions). When that cadence changes, replace this with a
    ``/config/providers`` query.
    """
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/config")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    fields = data.get("fields", []) if isinstance(data, dict) else []
    by_name = {f["name"]: f for f in fields}

    rows: list[dict[str, str]] = []
    for prov in KNOWN_PROVIDERS:
        key_field = {
            "ollama": None,  # no auth
            "openai": "openai_api_key",
            "anthropic": "anthropic_api_key",
        }.get(prov)
        if key_field is None:
            status, detail = "ready", "no auth required"
        else:
            f = by_name.get(key_field, {})
            val = str(f.get("value") or "").strip()
            # Pydantic SecretStr usually serializes as "**********" when set,
            # empty string when not. Treat any non-empty, non-asterisk as set.
            is_set = bool(val) and not all(c == "*" for c in val)
            # Asterisks-only is the SecretStr-set sentinel.
            if all(c == "*" for c in val) and val:
                is_set = True
            status = "ready" if is_set else "no API key"
            detail = f"{key_field} present" if is_set else f"set {key_field.upper()}"
        rows.append({"provider": prov, "status": status, "detail": detail})

    if as_json:
        click.echo(_json.dumps(rows, indent=2))
        return
    click.echo(f"{'provider':<12} {'status':<14} {'detail':<32}")
    click.echo("-" * 60)
    for r in rows:
        color = "green" if r["status"] == "ready" else "yellow"
        click.echo(f"{r['provider']:<12} ", nl=False)
        click.secho(f"{r['status']:<14}", fg=color, nl=False)
        click.echo(f" {r['detail']:<32}")


def _print_restart_hint(touched_pipeline: bool) -> None:
    """Print the canonical restart line. Operator decides timing —
    a `set` during a running job would interrupt work, so we never
    auto-restart (per the §17.347 design decision)."""
    containers = "scaffold-orchestrator"
    if touched_pipeline:
        containers += " open-webui-pipelines"
    click.echo("")
    click.secho("Next: ", fg="cyan", nl=False)
    click.echo(f"restart to apply — `docker restart {containers}`")
    click.secho("      ", nl=False)
    click.echo("(skip if no job is mid-flight; otherwise wait for it to finish)")


@model.command("set", help="Set a role's model + optional provider (§17.347).")
@click.argument("role")
@click.argument("model_name")
@click.option("--provider", "provider", default=None,
              help="Optional provider to set MODEL_<ROLE>_PROVIDER (ollama|openai|anthropic).")
@click.option("--repo-root", "repo_root", default=None,
              type=click.Path(file_okay=False, dir_okay=True, exists=True, resolve_path=True),
              help="Override .env discovery (defaults to walking up from cwd).")
@click.option("--dry-run", is_flag=True,
              help="Print the edits without writing them.")
def model_set(role: str, model_name: str, provider: str | None,
              repo_root: str | None, dry_run: bool) -> None:
    """Write .env (orchestrator) and remove any per-job pin for the role from
    pipelines/scaffold_router/valves.json, so chat-launched jobs follow the
    engine's role (§17.2181)."""
    from pathlib import Path

    role = role.lower().lstrip("-").replace("-", "_")
    if role in LOCKED_ROLES:
        click.secho(
            f"role {role!r} is config-locked (see OVERVIEW.md §15 — embedder dim "
            f"is locked at 512; reranker is a CrossEncoder singleton outside the "
            f"provider system). Refusing to write.", fg="red", err=True,
        )
        sys.exit(2)
    if role not in TUNABLE_ROLES:
        click.secho(
            f"unknown role {role!r}. Tunable roles: {', '.join(TUNABLE_ROLES)}",
            fg="red", err=True,
        )
        sys.exit(2)
    if provider is not None and provider not in KNOWN_PROVIDERS:
        click.secho(
            f"unknown provider {provider!r}. Known: {', '.join(KNOWN_PROVIDERS)}",
            fg="red", err=True,
        )
        sys.exit(2)

    root = Path(repo_root) if repo_root else _resolve_repo_root()
    if root is None:
        click.secho(
            "no .env found in cwd or parents (up to 6 levels). Run from the "
            "scaffold-engine repo root, or pass --repo-root.", fg="red", err=True,
        )
        sys.exit(2)
    env_path = root / ".env"
    valves_path = root / "pipelines" / "scaffold_router" / "valves.json"
    env_key = f"MODEL_{role.upper()}"
    pipeline_key = f"model_{role}"

    edits: list[str] = []
    if dry_run:
        edits.append(f"would set {env_key}={model_name!r} in {env_path}")
        if provider:
            edits.append(f"would set {env_key}_PROVIDER={provider!r} in {env_path}")
        if role in PIPELINE_HAS_VALVE:
            edits.append(f"would remove any {pipeline_key} pin from {valves_path}")
        for e in edits:
            click.echo(f"  - {e}")
        click.echo("(dry-run — no files changed)")
        return

    edits.append(_update_env_var(env_path, env_key, model_name))
    if provider:
        edits.append(_update_env_var(env_path, f"{env_key}_PROVIDER", provider))
    touched_pipeline = False
    if role in PIPELINE_HAS_VALVE:
        change = _remove_pipeline_valve(valves_path, pipeline_key)
        edits.append(change)
        touched_pipeline = change.startswith("removed")
    for e in edits:
        click.echo(f"  ✓ {e}")

    # §17.349 — warn if compose shadows this env var (closes the §17.348
    # silent-failure class on any future host that introduces such a line).
    for key_to_check in [env_key] + ([f"{env_key}_PROVIDER"] if provider else []):
        warning = _check_compose_shadow(root, key_to_check)
        if warning:
            click.echo("")
            click.secho(f"⚠ {warning}", fg="yellow")

    _print_restart_hint(touched_pipeline)


@model.command("unset", help="Remove a role override; reset to Settings/template default (§17.347).")
@click.argument("role")
@click.option("--repo-root", "repo_root", default=None,
              type=click.Path(file_okay=False, dir_okay=True, exists=True, resolve_path=True))
@click.option("--keep-provider", is_flag=True,
              help="Don't remove MODEL_<ROLE>_PROVIDER (only remove the model override).")
@click.option("--dry-run", is_flag=True)
def model_unset(role: str, repo_root: str | None,
                keep_provider: bool, dry_run: bool) -> None:
    """Inverse of `set`. Removes the override from .env and clears the
    pipeline valve so both surfaces fall back to their built-in defaults
    on restart (Settings defaults for the orchestrator, template defaults
    for the pipeline)."""
    from pathlib import Path

    role = role.lower().lstrip("-").replace("-", "_")
    if role in LOCKED_ROLES:
        click.secho(
            f"role {role!r} is config-locked; nothing to unset.", fg="yellow",
        )
        sys.exit(2)
    if role not in TUNABLE_ROLES:
        click.secho(
            f"unknown role {role!r}. Tunable roles: {', '.join(TUNABLE_ROLES)}",
            fg="red", err=True,
        )
        sys.exit(2)

    root = Path(repo_root) if repo_root else _resolve_repo_root()
    if root is None:
        click.secho(
            "no .env found. Run from the scaffold-engine repo root or pass --repo-root.",
            fg="red", err=True,
        )
        sys.exit(2)
    env_path = root / ".env"
    valves_path = root / "pipelines" / "scaffold_router" / "valves.json"
    env_key = f"MODEL_{role.upper()}"
    pipeline_key = f"model_{role}"

    edits: list[str] = []
    if dry_run:
        edits.append(f"would remove {env_key}= from {env_path}")
        if not keep_provider:
            edits.append(f"would remove {env_key}_PROVIDER= from {env_path}")
        if role in PIPELINE_HAS_VALVE:
            edits.append(f"would remove {pipeline_key}= from {valves_path}")
        for e in edits:
            click.echo(f"  - {e}")
        click.echo("(dry-run — no files changed)")
        return

    edits.append(_remove_env_var(env_path, env_key))
    if not keep_provider:
        edits.append(_remove_env_var(env_path, f"{env_key}_PROVIDER"))
    touched_pipeline = False
    if role in PIPELINE_HAS_VALVE:
        change = _remove_pipeline_valve(valves_path, pipeline_key)
        edits.append(change)
        touched_pipeline = change.startswith("removed")
    for e in edits:
        click.echo(f"  ✓ {e}")
    _print_restart_hint(touched_pipeline)


def _model_value(v) -> str:
    """§17.2923 — one ``model_overrides`` row as a person reads it (``None`` = no override: the env default)."""
    if not isinstance(v, dict):
        return "(env default)"
    return str(v.get("model") or "?") + (f" [{v['provider']}]" if v.get("provider") else "")


def _role_token(role: str) -> str:
    return role[len("model_"):] if role.startswith("model_") else role


@model.command("changes", help="Recent engine model changes: who, when, each role before -> after (§17.2922).")
@click.option("--limit", default=10, show_default=True, type=click.IntRange(1, 200))
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def model_changes(ctx: click.Context, limit: int, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/models/changes", params={"limit": limit})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    rows = (data or {}).get("changes", []) if isinstance(data, dict) else []
    if as_json:
        click.echo(_json.dumps(rows, indent=2))
        return
    if not rows:
        click.echo("(no recorded model changes)")
        return
    for cs in rows:
        mark = "" if cs.get("undoable") else "  (not undoable here)"
        click.echo(f"{cs.get('created_at', '?')}  {cs.get('scope', '?'):<12} by {cs.get('actor', '?')}  "
                   f"id={cs.get('id', '?')}{mark}")
        for role, ch in sorted((cs.get("changes") or {}).items()):
            click.echo(f"    {_role_token(role)}: {_model_value(ch.get('before'))} -> {_model_value(ch.get('after'))}")


@model.command("undo", help="Undo your most recent engine model change, or the change-set ID given (§17.2921).")
@click.argument("change_set_id", required=False)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def model_undo(ctx: click.Context, change_set_id: str | None, yes: bool, as_json: bool) -> None:
    """Shows what the undo will restore (the engine's dry run, every check included), asks, then undoes THAT
    change-set by id. The engine refuses (exit 1) if any role changed after it — it never overwrites a later
    change. An undo is itself a change: undoing again re-applies it."""
    cfg = ctx.obj["cfg"]
    preview_body: dict = {"dry_run": True}
    if change_set_id:
        preview_body["change_set_id"] = change_set_id
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            preview = c.post("/models/undo", json=preview_body)
            target = (preview or {}).get("undone") or {}
            if not as_json or not yes:
                click.echo(f"Undo the {target.get('scope', '?')} change by {target.get('actor', '?')} "
                           f"at {target.get('created_at', '?')} (id {target.get('id', '?')}):")
                for role, ch in sorted((target.get("changes") or {}).items()):
                    click.echo(f"    {_role_token(role)}: {_model_value(ch.get('after'))} -> "
                               f"{_model_value(ch.get('before'))}")
                click.echo("This applies to EVERY job, not just yours.")
            if not yes and not click.confirm("Restore these values?", default=False):
                click.echo("Nothing changed.")
                return
            done = c.post("/models/undo", json={"change_set_id": target.get("id")})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(done, indent=2))
        return
    cs = (done or {}).get("change_set") or {}
    click.secho(f"Restored. Recorded as change-set {cs.get('id', '?')} — `scaffold model undo` again re-applies it.",
                fg="green")


# ---------------------------------------------------------------------------
# assist group — Assistant Mode (human-in-the-loop) parity with OWUI
# ---------------------------------------------------------------------------

ASSIST_EPILOG = """
\b
Examples:
  scaffold assist start <job_id>                            open a session
  scaffold assist say <sid> "how do I open the router page?"  talk to the engine
  scaffold assist say <sid> "park this"                     typed commands too:
  scaffold assist say <sid> "unpark T37"                      park/unpark a step,
  scaffold assist say <sid> "add a step to back up configs"   add a step, a paste…
  scaffold assist next <session_id>                         claim next step
  scaffold assist submit <sid> <node> --output "ran ok"     record evidence
  scaffold assist submit <sid> <node> --file diff.patch     evidence from file
  scaffold assist submit <sid> <node> -                     read evidence from stdin
  scaffold assist skip <sid> <node>                         skip a step
  scaffold assist handoff <sid> <node> --mode single        let executor take it
  scaffold assist pause <sid>                               pause a session
  scaffold assist resume <sid>                              resume a session
  scaffold assist abandon <sid>                             abandon (--yes to skip prompt)
  scaffold assist friction add <sid> <node> "took 3 tries"  log a note
  scaffold assist friction list <sid>                       show all notes
  scaffold assist status <sid>                              session + step rollup

`say` is the same conversational turn the web UI's message box sends: the
engine decides what your words mean (a question, a result to verify, a
correction, a typed command) and the command prints its progress lines and
reply until the turn ends. Paste command output with `--file out.txt` or
`--file -` (stdin).

The OWUI ``/assist`` chat surface is stateless — paste the session_id in every
subcommand. CLI mirrors that contract for parity.
"""


@cli.group(help="Assistant Mode — drive a human-in-the-loop session.",
           epilog=ASSIST_EPILOG)
def assist() -> None:
    pass


@assist.command("start", help="Open an assist session for a planned job.")
@click.argument("job_id")
@click.option("--handoff-policy",
              type=click.Choice(["manual", "auto_on_skip", "auto_all_remaining"]),
              default=None,
              help="Default: manual (server-side default).")
@click.option("--replan-policy",
              type=click.Choice(["context_only", "selective", "full", "disabled"]),
              default=None,
              help="Default: context_only. Use 'disabled' for tests.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def assist_start(
    ctx: click.Context,
    job_id: str,
    handoff_policy: str | None,
    replan_policy: str | None,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    body: dict = {"job_id": job_id}
    if handoff_policy:
        body["handoff_policy"] = handoff_policy
    if replan_policy:
        body["replan_policy"] = replan_policy
    try:
        with Client(cfg.api_url, cfg.api_key, timeout=_ASSIST_TURN_TIMEOUT) as c:   # §17.2802
            data = c.post("/assist/start", json=body)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return

    sid = data.get("session_id") if isinstance(data, dict) else None
    click.secho(f"session: {sid}", fg="green")
    if isinstance(data, dict):
        if (status := data.get("status")):
            click.echo(f"  status: {status}")
        if (counts := data.get("step_counts")):
            click.echo(f"  steps: {counts}")
    if sid:
        _hint(f"scaffold assist next {sid}")


@assist.command("status", help="Session + step rollup (alias of `assist get`).")
@click.argument("session_id")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def assist_status(ctx: click.Context, session_id: str, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get(f"/assist/{session_id}")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    if not isinstance(data, dict):
        click.echo(repr(data))
        return
    click.echo(f"session: {data.get('id') or session_id}")
    click.echo(f"  job:    {data.get('job_id', '?')}")
    click.echo(f"  status: {data.get('status', '?')}")
    counts = data.get("step_counts") or {}
    if counts:
        click.echo(f"  steps:  {counts}")


def _follow_assist_turn(api_url: str, api_key: str | None, session_id: str, body: dict) -> int:
    """§17.2202 — POST /assist/{sid}/message (the turn the web UI sends) and
    print its frames until the turn ends, the way the OWUI pipeline renders
    them (assist_server_turn): status lines once each, answers verbatim, the
    streamed walkthrough under a heading, a step outcome as one line. Returns
    the exit code: 0 when the turn finished, 1 on an error or a cut stream."""
    import asyncio
    from scaffold_client import AsyncClient, ConflictError

    async def _run() -> int:
        last_status = ""
        guide_open = False
        async with AsyncClient(api_url, api_key=api_key, timeout=3600.0) as c:
            try:
                async for evt in c._stream("POST", f"/assist/{session_id}/message", json=body):
                    name = evt.get("event") or ""
                    data = evt.get("data")
                    data = data if isinstance(data, dict) else {}
                    if name == "assist_guide_delta":
                        if not guide_open:
                            click.secho("\n## How to do this step\n", bold=True)
                            guide_open = True
                        click.echo(data.get("text", ""), nl=False)
                    elif name == "assist_guide_replace":
                        click.secho(f"\n--- {data.get('reason') or 'Rewritten.'} "
                                    "Ignore the draft above — this is the walkthrough:\n", fg="yellow")
                        click.echo(data.get("text", ""))
                    elif name == "assist_guide_done":
                        if guide_open:
                            click.echo("")
                        guide_open = False
                    elif name == "assist_turn_status":
                        txt = (data.get("text") or "").strip()
                        if txt and txt != last_status:
                            last_status = txt
                            click.secho(f"· {txt}", dim=True)
                    elif name == "assist_answer":
                        txt = (data.get("text") or "").rstrip()
                        if txt:
                            click.echo(f"\n{txt}\n")
                    elif name == "assist_step_outcome":
                        st, nk = data.get("status") or "", data.get("node_key") or ""
                        if st == "committed":
                            click.secho(f"✓ Step {nk} committed.", fg="green")
                        elif st == "skipped":
                            click.secho(f"⏩ Step {nk} skipped.", fg="yellow")
                        elif data.get("verify_reason"):
                            click.secho(f"⚠ Not committed — {data['verify_reason']}", fg="yellow")
                    elif name == "assist_replan_proposal":
                        click.secho("A plan-change proposal is waiting — open this session in the "
                                    "web UI to apply or dismiss it.", fg="cyan")
                    elif name == "assist_turn_pulse":
                        click.secho(f"· …still working ({data.get('running_s', 0)}s)", dim=True)
                    elif name == "error":
                        click.secho(f"error: {data.get('detail') or 'the turn failed'}", fg="red", err=True)
                        return 1
                    elif name == "assist_turn_done":
                        return 0
            except ConflictError as exc:
                # §17.2145 — another turn (a different message) is still running on this session.
                click.secho(f"{exc}\nWait for it to finish (`scaffold assist status {session_id}`), "
                            "then send yours again.", fg="red", err=True)
                return 1
        click.secho("the stream ended before the turn finished — it may still complete on the "
                    "server; check the transcript in the web UI.", fg="yellow", err=True)
        return 1

    try:
        return asyncio.run(_run())
    except KeyboardInterrupt:
        click.secho("\nstopped following — the turn keeps running on the server.", fg="yellow")
        return 130
    except Exception as exc:
        click.secho(f"stream error: {exc}", fg="red", err=True)
        return 1


@assist.command("say", help="Send a conversational turn (a question, a paste, a typed "
                            "command such as 'park this', 'unpark T37' or 'add a step "
                            "to …') and print the engine's reply.")
@click.argument("session_id")
@click.argument("text", nargs=-1)
@click.option("--file", default=None,
              help="Read the message from a file (use '-' for stdin) — for pasted output.")
@click.option("--node", "node_key", default=None,
              help="The step this is about (default: the session's current step).")
@click.pass_context
def assist_say(ctx: click.Context, session_id: str, text: tuple[str, ...],
               file: str | None, node_key: str | None) -> None:
    cfg = ctx.obj["cfg"]
    message = _read_evidence(" ".join(text) if text else None, file).strip()
    if not message:
        raise click.UsageError('say what you want to tell the engine, e.g. '
                               f'scaffold assist say {session_id} "what is next?"')
    body: dict = {"message": message, "command": "message", "history": []}
    if node_key:
        body["node_key"] = node_key
    code = _follow_assist_turn(cfg.api_url, cfg.api_key, session_id, body)
    if code:
        sys.exit(code)


@assist.command("next", help="Claim the next pending step + assembled prompt.")
@click.argument("session_id")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def assist_next(ctx: click.Context, session_id: str, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key, timeout=_ASSIST_TURN_TIMEOUT) as c:   # §17.2802 — claims + premise check
            data = c.get(f"/assist/{session_id}/next")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    if not isinstance(data, dict):
        click.echo(repr(data))
        return
    node_key = data.get("node_key")
    if node_key is None:
        click.echo(f"(no claimable step — session status: {data.get('status', '?')})")
        if (counts := data.get("step_counts")):
            click.echo(f"  steps: {counts}")
        return
    click.secho(f"node: {node_key}" + (f" — {data['title']}" if data.get("title") else ""), fg="green")
    # §17.2804 — the step's task is `assembled_prompt` (upstream outputs folded
    # in) or `base_prompt` (assist_agent.get_next_step); the CLI read `prompt`,
    # which the engine never sends, so the task never printed.
    if (prompt := data.get("assembled_prompt") or data.get("base_prompt") or data.get("description")):
        click.echo("---")
        click.echo(prompt)
        click.echo("---")
    _hint(
        f'scaffold assist submit {session_id} {node_key} --output "<your evidence>"'
    )


def _read_evidence(output: str | None, file: str | None) -> str:
    """Resolve evidence text from --output / --file / stdin (`-`)."""
    if file:
        if file == "-":
            return sys.stdin.read()
        with open(file, "r", encoding="utf-8") as f:
            return f.read()
    if output is not None:
        return output
    return ""


@assist.command("submit", help="Record evidence for a step.")
@click.argument("session_id")
@click.argument("node_key")
@click.option("--output", default=None, help="Inline evidence string.")
@click.option("--file", default=None,
              help="Read evidence from file (use '-' for stdin).")
@click.option("--evidence-kind",
              type=click.Choice([
                  "text", "command_output", "file_diff",
                  "screenshot_ref", "url", "none",
              ]),
              default="text", show_default=True)
@click.option("--friction", "friction_note", default=None,
              help="Optional friction note recorded with the submit.")
@click.pass_context
def assist_submit(
    ctx: click.Context,
    session_id: str,
    node_key: str,
    output: str | None,
    file: str | None,
    evidence_kind: str,
    friction_note: str | None,
) -> None:
    cfg = ctx.obj["cfg"]
    evidence = _read_evidence(output, file)
    if not evidence and evidence_kind != "none":
        raise click.UsageError(
            "evidence is required — pass --output / --file / `--file -` (stdin)"
        )
    body: dict = {
        "node_key": node_key,
        "output": evidence,
        "evidence_kind": evidence_kind,
        "action": "submit",
    }
    if friction_note:
        body["friction_note"] = friction_note
    try:
        with Client(cfg.api_url, cfg.api_key, timeout=_ASSIST_TURN_TIMEOUT) as c:
            data = c.post(f"/assist/{session_id}/submit", json=body,
                          idempotency_key=new_idempotency_key())  # §17.2911 — the step commits once
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    _print_submit_outcome(session_id, node_key, data if isinstance(data, dict) else {})


#: §17.2803 — what POST /assist/{sid}/submit answers (200 for every one of them),
#: how the CLI says it, and whether the step was recorded. Mirrors the OWUI
#: handler's branches (pipelines/_vendor/_assist_handlers.py, §17.487/§17.689/§17.731/§17.1016).
_SUBMIT_OUTCOMES: dict[str, tuple[str, str]] = {
    "committed": ("green", "recorded {nk} as done"),
    "skipped": ("yellow", "{nk} skipped"),
    "handed_off": ("cyan", "{nk} handed to the engine"),
    "step_incomplete": ("yellow", "{nk} is not finished yet — NOT marked done"),
    "step_unverified": ("yellow", "{nk} could not be verified from that evidence — still open, NOT marked done"),
    "verification_failed": ("red", "{nk} failed its check — NOT marked done"),
    "deliberating": ("cyan", "{nk} is not settled yet — the engine assembled a proposal; nothing recorded"),
}


def _print_submit_outcome(session_id: str, node_key: str, data: dict) -> None:
    """§17.2803 — say what the engine did with the evidence. The CLI printed a
    green 'submitted <node>' and pointed at `assist next` for every 200,
    including the ones where the engine refused to commit the step."""
    st = str(data.get("status") or "")
    if data.get("no_op"):
        click.secho(f"{node_key} was already {st or '?'} — no change", fg="yellow")
        _hint(f"scaffold assist next {session_id}")
        return
    colour, text = _SUBMIT_OUTCOMES.get(st, ("yellow", "{nk}: step status " + (st or "?")))
    click.secho(text.format(nk=node_key), fg=colour, bold=st != "committed")
    verdict = data.get("success_verdict") if isinstance(data.get("success_verdict"), dict) else {}
    if st in ("step_incomplete", "step_unverified", "verification_failed"):
        if verdict.get("reason"):
            click.echo(f"  why: {verdict['reason']}")
        if verdict.get("suggestion"):
            click.echo(f"  next: {verdict['suggestion']}")
    elif st == "deliberating" and (msg := str(data.get("decision_message") or "").strip()):
        click.echo(msg)
    elif st == "committed" and verdict.get("outcome") in ("failed", "incomplete"):
        click.secho(f"  note: the check said {verdict['outcome']}: {verdict.get('reason', '')}", fg="yellow")
    if data.get("mirror_divergence"):
        click.secho("  the job's DAG row was already terminal — only the assist step was updated "
                    "(mirror divergence)", fg="yellow")
    if st in ("committed", "skipped", "handed_off"):
        nxt = data.get("next_node_key")
        _hint(f"scaffold assist next {session_id}" + (f"    # next step: {nxt}" if nxt else ""))
    elif st == "deliberating":
        _hint(f'scaffold assist say {session_id} "looks good"    # or say what to change')
    else:
        _hint(f'scaffold assist submit {session_id} {node_key} --output "<new evidence>"'
              f"    # or: scaffold assist skip {session_id} {node_key}")
    if st == "verification_failed":
        sys.exit(1)


@assist.command("skip", help="Skip a step (records action='skip').")
@click.argument("session_id")
@click.argument("node_key")
@click.pass_context
def assist_skip(ctx: click.Context, session_id: str, node_key: str) -> None:
    cfg = ctx.obj["cfg"]
    body = {
        "node_key": node_key,
        "evidence_kind": "none",
        "action": "skip",
    }
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            c.post(f"/assist/{session_id}/submit", json=body,
                   idempotency_key=new_idempotency_key())  # §17.2911
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"skipped {node_key}", fg="green")
    _hint(f"scaffold assist next {session_id}")


@assist.command("handoff", help="Hand a step (or rest of DAG) to the autonomous executor.")
@click.argument("session_id")
@click.argument("node_key")
@click.option("--mode", type=click.Choice(["single", "all_remaining"]),
              default="single", show_default=True)
@click.pass_context
def assist_handoff(
    ctx: click.Context,
    session_id: str,
    node_key: str,
    mode: str,
) -> None:
    """Streams SSE node events from /assist/{sid}/handoff."""
    from scaffold_client import AsyncClient

    cfg = ctx.obj["cfg"]
    click.echo(f"handoff: {node_key} (mode={mode})")

    async def _run() -> None:
        async with AsyncClient(cfg.api_url, api_key=cfg.api_key, timeout=3600.0) as c:
            async for evt in c.aiter_assist_handoff(
                session_id, node_key, mode=mode,
            ):
                _print_stream_event(evt)
                name = evt.get("event", "?")
                # §17.1133 — the handoff stream ends with assist_handoff_done / _noop;
                # the old set named events no emitter produces (node_completed died in §17.190)
                if name in ("assist_handoff_done", "assist_handoff_noop", "done", "error"):
                    break

    _run_stream(_run, label="handoff", interrupted="interrupted")   # §17.2798 — one guard for every stream
    _hint(f"scaffold assist status {session_id}")


@assist.command("pause", help="Pause an active session.")
@click.argument("session_id")
@click.pass_context
def assist_pause(ctx: click.Context, session_id: str) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            c.post(f"/assist/{session_id}/pause")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"paused {session_id}", fg="green")
    _hint(f"scaffold assist resume {session_id}")


@assist.command("resume", help="Resume a paused session.")
@click.argument("session_id")
@click.pass_context
def assist_resume(ctx: click.Context, session_id: str) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            c.post(f"/assist/{session_id}/resume")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"resumed {session_id}", fg="green")
    _hint(f"scaffold assist next {session_id}")


@assist.command("abandon", help="Abandon a session (DELETE).")
@click.argument("session_id")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def assist_abandon(ctx: click.Context, session_id: str, yes: bool) -> None:
    cfg = ctx.obj["cfg"]
    if not yes:
        click.confirm(f"Abandon assist session {session_id}?", abort=True)
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            c.delete(f"/assist/{session_id}")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"abandoned {session_id[:8]}", fg="green")


@assist.group("friction", help="Append or list friction notes for a session.")
def assist_friction_group() -> None:
    pass


@assist_friction_group.command("add", help="Record a friction note on a step.")
@click.argument("session_id")
@click.argument("node_key")
@click.argument("note", nargs=-1, required=True)
@click.pass_context
def assist_friction_add(
    ctx: click.Context,
    session_id: str,
    node_key: str,
    note: tuple[str, ...],
) -> None:
    cfg = ctx.obj["cfg"]
    note_text = " ".join(note).strip()
    if not note_text:
        raise click.UsageError("note text is required")
    body = {"node_key": node_key, "note": note_text}
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            c.post(f"/assist/{session_id}/friction", json=body)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho("friction recorded", fg="green")


@assist_friction_group.command("list", help="List every friction note for a session.")
@click.argument("session_id")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def assist_friction_list(
    ctx: click.Context, session_id: str, as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get(f"/assist/{session_id}/friction")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    notes = (data or {}).get("friction", []) if isinstance(data, dict) else []
    if not notes:
        click.echo("(no friction notes)")
        return
    click.echo(f"{len(notes)} note(s):")
    for n in notes:
        node = n.get("node_key", "?")
        ts = n.get("created_at", "")
        text = n.get("note", "")
        click.echo(f"  [{node}] {ts}  {text}")


# ---------------------------------------------------------------------------
# U.8.E — prompts + gt groups (CLI shims over existing SDK resources)
# ---------------------------------------------------------------------------

PROMPTS_EPILOG = """
\b
Examples:
  scaffold prompts list <job_id>                       all node prompts (preview)
  scaffold prompts get <job_id> <node_key>             one node's full prompt
  scaffold prompts history <job_id> <node_key>         revision audit trail
  scaffold prompts update <job_id> <node_key> --file new.txt
  cat new.txt | scaffold prompts update <id> <node> --file -

Updates create a new revision; the previous prompt stays in history.
"""


@cli.group(help="Read and edit per-node prompts + their revision history.",
           epilog=PROMPTS_EPILOG)
def prompts() -> None:
    pass


@prompts.command("list", help="List every node's current prompt for a job.")
@click.argument("job_id")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def prompts_list(ctx: click.Context, job_id: str, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get(f"/prompts/{job_id}")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    if not isinstance(data, dict):
        click.echo(repr(data))
        return
    nodes = data.get("nodes") or []
    total = data.get("node_count", len(nodes))
    click.echo(f"job: {data.get('job_id', job_id)}  ({len(nodes)} of {total} nodes)")
    if not nodes:
        click.echo("(no nodes — job may not have a DAG yet)")
        return
    # §17.2804 — the route sends template_preview / optimized_preview (the
    # prompt that runs is the optimized one when set); it never sent `prompt`,
    # `text` or `revision`, so every row printed blank.
    click.echo(f"{'key':<10} {'src':<4}  preview")
    click.echo("-" * 90)
    for n in nodes:
        key = str(n.get("node_key", ""))[:9]
        opt = n.get("optimized_preview") or ""
        src = "opt" if opt else ("tpl" if n.get("template_preview") else "-")
        preview = (opt or n.get("template_preview") or "")[:60].replace("\n", " ")
        click.echo(f"{key:<10} {src:<4}  {preview}")


@prompts.command("get", help="Show one node's full current prompt.")
@click.argument("job_id")
@click.argument("node_key")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def prompts_get(
    ctx: click.Context, job_id: str, node_key: str, as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get(f"/prompts/{job_id}/{node_key}")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    if isinstance(data, dict):
        click.echo(f"job: {data.get('job_id', job_id)}  node: {data.get('node_key', node_key)}"
                   + (f"  ({data['status']})" if data.get("status") else ""))
        # §17.2804 — the prompt that runs: optimized_prompt when set, else prompt_template.
        optimized = data.get("optimized_prompt") or ""
        click.echo("source: " + ("optimized_prompt" if optimized else "prompt_template"))
        click.echo("---")
        click.echo(optimized or data.get("prompt_template") or "")


@prompts.command("history", help="Show revision history for a node's prompt.")
@click.argument("job_id")
@click.argument("node_key")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def prompts_history(
    ctx: click.Context, job_id: str, node_key: str, as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get(f"/prompts/{job_id}/{node_key}/history")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    revs = (data or {}).get("revisions", []) if isinstance(data, dict) else []
    if not revs:
        click.echo("(no revisions)")
        return
    # §17.2804 — PromptRevision: revision_number / edited_at / prompt_text.
    click.echo(f"{len(revs)} revision(s) for {node_key}:")
    click.echo(f"{'rev':>4}  {'edited_at':<24} {'by':<12} preview")
    click.echo("-" * 90)
    for r in revs:
        rev = r.get("revision_number")
        rev_s = f"{rev:>4}" if isinstance(rev, int) else f"{'-':>4}"
        ts = str(r.get("edited_at") or "")[:23]
        who = str(r.get("edited_by") or "-")[:12]
        prompt = (r.get("prompt_text") or "")[:50].replace("\n", " ")
        click.echo(f"{rev_s}  {ts:<24} {who:<12} {prompt}")


@prompts.command("update", help="Set a node's prompt (creates a new revision).")
@click.argument("job_id")
@click.argument("node_key")
@click.option("--file", "file", required=True,
              help="Read prompt from file (use '-' for stdin). Multi-line OK.")
@click.pass_context
def prompts_update(
    ctx: click.Context, job_id: str, node_key: str, file: str,
) -> None:
    cfg = ctx.obj["cfg"]
    if file == "-":
        prompt_text = sys.stdin.read()
    else:
        with open(file, "r", encoding="utf-8") as f:
            prompt_text = f.read()
    if not prompt_text.strip():
        raise click.UsageError("prompt text is empty")
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.post(f"/prompts/{job_id}/{node_key}", json={"prompt": prompt_text})
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"updated prompt for {node_key}", fg="green")
    # §17.2804 — revision_number is the revision holding the PREVIOUS prompt (0: there was none).
    if isinstance(data, dict) and (rev := data.get("revision_number")):
        click.echo(f"  previous prompt saved as revision {rev}")


# ---- gt group ------------------------------------------------------------

GT_EPILOG = """
\b
Examples:
  scaffold gt stats                              corpus summary
  scaffold gt list --domain rag --per-page 10    paginated browse
  scaffold gt search "hybrid retrieval"          semantic search
  scaffold gt detail <entry_id>                  full content
  scaffold gt extract "kubernetes pod lifecycle" --queries "lifecycle hooks"

`extract` runs SearXNG → LLM distill → ingest as TOON entries (slow).
"""


@cli.group(help="Browse, search, and extract ground-truth corpus entries.",
           epilog=GT_EPILOG)
def gt() -> None:
    pass


@gt.command("stats", help="Domain + source-type counts across the corpus.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def gt_stats(ctx: click.Context, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/gt/stats")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    if not isinstance(data, dict):
        click.echo(repr(data))
        return
    total = data.get("total_entries", 0)
    click.secho(f"GT corpus — {total} total entries", bold=True)
    domains = data.get("domains") or {}
    if domains:
        click.echo("\ndomains:")
        for d, n in sorted(domains.items(), key=lambda kv: -kv[1]):
            click.echo(f"  {d:<10} {n}")
    sources = data.get("source_types") or {}
    if sources:
        click.echo("\nsource types:")
        for s, n in sorted(sources.items(), key=lambda kv: -kv[1]):
            click.echo(f"  {s:<22} {n}")


@gt.command("list", help="List TOON entries (paginated).")
@click.option("--page", type=int, default=1, show_default=True)
@click.option("--per-page", type=int, default=20, show_default=True)
@click.option("--domain", default=None, help="Filter to one domain.")
@click.option("--include-history", is_flag=True,
              help="Include superseded entries from the version chain.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def gt_list(
    ctx: click.Context,
    page: int,
    per_page: int,
    domain: str | None,
    include_history: bool,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    params: dict = {"page": page, "per_page": per_page}
    if domain:
        params["domain"] = domain
    if include_history:
        params["include_history"] = True
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/gt/list", params=params)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    rows = (data or {}).get("entries", []) if isinstance(data, dict) else []
    total = (data or {}).get("total", len(rows))
    total_pages = (data or {}).get("total_pages", 1)
    if not rows:
        click.echo("(no entries)")
        return
    click.echo(f"page {page}/{total_pages}, {len(rows)} of {total}:")
    click.echo(f"{'entry_id':<28} {'domain':<8} {'conf':>5}  title")
    click.echo("-" * 100)
    for r in rows:
        eid = str(r.get("entry_id", ""))[:26]
        dom = str(r.get("domain", ""))[:6]
        conf = r.get("confidence")
        conf_s = f"{conf:>5.2f}" if isinstance(conf, (int, float)) else f"{'-':>5}"
        title = (r.get("title") or "")[:50]
        click.echo(f"{eid:<28} {dom:<8} {conf_s}  {title}")


@gt.command("search", help="Semantic search across GT entries.")
@click.argument("query", nargs=-1, required=True)
@click.option("--top-k", type=int, default=10, show_default=True)
@click.option("--domain", default=None, help="Restrict to one domain.")
@click.option("--include-history", is_flag=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def gt_search(
    ctx: click.Context,
    query: tuple[str, ...],
    top_k: int,
    domain: str | None,
    include_history: bool,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    q = " ".join(query).strip()
    body: dict = {"query": q, "top_k": top_k}
    if domain:
        body["domain"] = domain
    if include_history:
        body["include_history"] = True
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.post("/gt/search", json=body)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    results = (data or {}).get("results", []) if isinstance(data, dict) else []
    if not results:
        click.echo("(no results)")
        return
    for i, r in enumerate(results, 1):
        score = r.get("score", 0.0)
        eid = r.get("entry_id", "")
        title = (r.get("title") or "")[:60]
        click.secho(f"#{i}  ", fg="cyan", nl=False)
        click.echo(f"score={score:.3f}  entry={eid}")
        if title:
            click.echo(f"     {title}")
        snippet = (r.get("snippet") or r.get("text") or "")[:200].replace("\n", " ")
        if snippet:
            click.echo(f"     {snippet}…")


@gt.command("detail", help="Show full content of one GT entry.")
@click.argument("entry_id")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def gt_detail(ctx: click.Context, entry_id: str, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get(f"/gt/detail/{entry_id}")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    if not isinstance(data, dict):
        click.echo(repr(data))
        return
    click.secho(f"entry: {data.get('entry_id', entry_id)}", bold=True)
    for k in ("title", "domain", "source_type", "confidence", "url"):
        v = data.get(k)
        if v is not None:
            click.echo(f"  {k}: {v}")
    body = data.get("content") or data.get("text") or data.get("toon") or ""
    if body:
        click.echo("---")
        click.echo(body)


@gt.command("extract", help="Extract GT entries via SearXNG + LLM (slow).")
@click.argument("topic", nargs=-1, required=True)
@click.option("--query", "queries", multiple=True,
              help="Extra search query (repeatable).")
@click.option("--push-to-github", is_flag=True,
              help="Also push the resulting TOON to ground_truths/ via gh.")
@click.option("--target-file", default=None,
              help="Override the target file path under ground_truths/.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def gt_extract(
    ctx: click.Context,
    topic: tuple[str, ...],
    queries: tuple[str, ...],
    push_to_github: bool,
    target_file: str | None,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    topic_text = " ".join(topic).strip()
    body: dict = {"topic": topic_text}
    if queries:
        body["queries"] = list(queries)
    if push_to_github:
        body["push_to_github"] = True
    if target_file:
        body["target_file"] = target_file
    try:
        # GT extraction loops through SearXNG + LLM distill — long-running.
        with Client(cfg.api_url, cfg.api_key, timeout=1800.0) as c:
            data = c.post("/gt", json=body)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    if isinstance(data, dict):
        # §17.2804 — gt_extractor.extract_ground_truths answers status
        # (extracted | empty | parse_failed | …) + entry_count; it never sent
        # `extracted`, so every run printed a green "extracted 0 entries".
        status = data.get("status") or "?"
        if status == "extracted":
            click.secho(f"extracted {data.get('entry_count', 0)} entries", fg="green", bold=True)
        else:
            click.secho(f"no entries extracted ({status})", fg="yellow" if status == "empty" else "red", bold=True)
            if data.get("error"):
                click.echo(f"  {data['error']}")
        for k in ("target_file", "search_results_used", "model_used"):
            if (v := data.get(k)) is not None:
                click.echo(f"  {k}: {v}")
        if isinstance(data.get("github"), dict):
            gh = data["github"]
            click.echo(f"  github: {gh.get('pr_url') or gh.get('status') or gh}")
        if status not in ("extracted", "empty"):
            sys.exit(1)


# ---------------------------------------------------------------------------
# U.8.B — small CLI verbs (logs, exec retry, status, dag)
# ---------------------------------------------------------------------------

LOGS_EPILOG = """
\b
Examples:
  scaffold logs <job_id>                       per-node state + output preview
  scaffold logs <job_id> --limit 200           paginate (default 50 nodes)
  scaffold logs <job_id> --include-output      full output text, not preview
  scaffold logs <job_id> --include-compiled    add the job's compiled_output
  scaffold logs <job_id> --json                machine-readable

The /logs/{id} endpoint returns the DAG-node history with each node's
status, confidence, and output preview — it is NOT a line-by-line log
stream. For container-level logs, use `make logs` / `make logs-jobs`.
"""


@cli.command(help="Show per-node execution state + output for a job.",
             epilog=LOGS_EPILOG)
@click.argument("job_id")
@click.option("--limit", type=int, default=50, show_default=True)
@click.option("--offset", type=int, default=0, show_default=True)
@click.option("--include-output", is_flag=True,
              help="Show full output_text instead of a 500-char preview.")
@click.option("--include-compiled", is_flag=True,
              help="Also include jobs.compiled_output in the response.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def logs(
    ctx: click.Context,
    job_id: str,
    limit: int,
    offset: int,
    include_output: bool,
    include_compiled: bool,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    params: dict = {"limit": limit, "offset": offset}
    if include_output:
        params["include_output"] = True
    if include_compiled:
        params["include_compiled"] = True
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get(f"/logs/{job_id}", params=params)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    if not isinstance(data, dict):
        click.echo(repr(data))
        return

    nodes = data.get("nodes") or []
    total = data.get("node_count", len(nodes))
    job_status = data.get("job_status", "?")
    click.echo(f"job: {data.get('job_id', job_id)}  status: {job_status}  ({len(nodes)} of {total} nodes)")

    if not nodes:
        click.echo("(no DAG nodes — job may not have been planned yet)")
        return

    # §17.447 (Phase B / B2) — "verify" labels the column as the verifier's
    # confidence in each node's output (not a retrieval/feasibility score).
    click.echo(f"{'key':<10} {'status':<10} {'verify':>6} {'tool':<10} preview")
    click.echo("-" * 100)
    for n in nodes:
        key = str(n.get("node_key", ""))[:9]
        st = str(n.get("status", ""))[:9]
        conf = n.get("confidence")
        conf_s = f"{conf:>5.2f}" if isinstance(conf, (int, float)) else f"{'-':>5}"
        tool = str(n.get("tool", ""))[:9]
        # §17.445 — the API field is `output_preview` (NodeLog); reading
        # `output_text` always yielded blank (latent bug fixed here).
        out = (n.get("output_preview") or "")[:60].replace("\n", " ")
        click.echo(f"{key:<10} {st:<10} {conf_s}  {tool:<10} {out}")
        # §17.445 (Phase A / A1) — show WHY a node failed/blocked.
        reason = n.get("failure_reason")
        if reason and n.get("status") in ("failed", "blocked"):
            click.secho(f"{'':<10}↳ why: {str(reason)[:96]}", fg="yellow")
        # §17.1040 — the executor's evidence report (§17.1039): values the
        # node stated that nothing it was given supports, and plan-only ones.
        ev = n.get("evidence") or {}
        if ev.get("unsupported"):
            click.secho(f"{'':<10}↳ unverified: {', '.join(str(v) for v in ev['unsupported'][:6])}", fg="yellow")
        if ev.get("plan_only"):
            click.secho(f"{'':<10}↳ from the plan, unconfirmed: {', '.join(str(v) for v in ev['plan_only'][:6])}", fg="blue")
        if ev.get("command_shape"):
            click.secho(f"{'':<10}↳ command mismatch: {', '.join(str(v) for v in ev['command_shape'][:4])}", fg="yellow")

    compiled = data.get("compiled_output")
    if compiled:
        click.echo("")
        click.secho("compiled_output:", fg="cyan", bold=True)
        click.echo(compiled if include_compiled else (compiled[:500] + "…" if len(compiled) > 500 else compiled))


# ---- exec group (retry) ---------------------------------------------------

EXEC_EPILOG = """
\b
Examples:
  scaffold exec retry <job_id> <node_key>      reset a failed node to pending
  scaffold exec retry abc T2                   ↑ shorthand UUIDs work too

Run `scaffold logs <job_id>` to see the failure context first.
"""


@cli.group("exec", help="Node-level execution control (retry, etc.).",
           epilog=EXEC_EPILOG)
def exec_() -> None:
    """Python identifier ``exec_`` keeps us off the ``exec`` builtin;
    Click publishes the group as ``scaffold exec`` via the ``name`` arg."""


@exec_.command("retry", help="Retry a failed/blocked DAG node.")
@click.argument("job_id")
@click.argument("node_key")
@click.pass_context
def exec_retry(ctx: click.Context, job_id: str, node_key: str) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.post(
                "/exec/retry", json={"job_id": job_id, "node_key": node_key},
            )
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    click.secho(f"retried {node_key} on {job_id[:8]}", fg="green")
    if isinstance(data, dict) and (status := data.get("status")):
        click.echo(f"  job status now: {status}")
    _hint(f"scaffold jobs status {job_id}")


# ---- status (multi-job) ---------------------------------------------------

STATUS_EPILOG = """
\b
Examples:
  scaffold status                          counts + recent jobs
  scaffold status --filter blocked         only one state
  scaffold status --limit 50               extend recent list
  scaffold status --json                   machine-readable

`scaffold whatnow` filters this to actionable jobs only.
"""


@cli.command(help="Multi-job state view (calls /status).",
             epilog=STATUS_EPILOG)
@click.option("--filter", "status_filter", default=None,
              help="Restrict the recent-jobs list to one status.")
@click.option("--limit", type=int, default=25, show_default=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def status(
    ctx: click.Context,
    status_filter: str | None,
    limit: int,
    as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    params: dict = {"limit": limit}
    if status_filter:
        # §17.2183 — the route's query param is `status` (status.py aliases
        # the Python name status_filter); `status_filter=` was silently
        # ignored and the list came back unfiltered.
        params["status"] = status_filter
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/status", params=params)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return

    if not isinstance(data, dict):
        click.echo(repr(data))
        return

    # §17.2183 — StatusResponse's real fields only (`counts`/`jobs`/`recent`
    # never existed on /status; the parity gate reads these against
    # docs/openapi.json).
    counts = data.get("status_counts") or {}
    if counts:
        click.secho("status counts:", fg="cyan", bold=True)
        for k in sorted(counts.keys()):
            click.echo(f"  {k:<24} {counts[k]}")
        click.echo("")

    rows = data.get("recent_jobs") or []
    if not rows:
        click.echo("(no recent jobs)")
        return
    click.secho(f"recent jobs ({len(rows)}):", fg="cyan", bold=True)
    click.echo(f"{'job_id':<10} {'status':<22} title")
    click.echo("-" * 90)
    for r in rows:
        jid = str(r.get("id") or r.get("job_id", ""))[:8]
        st = str(r.get("status", ""))[:20]
        title = (r.get("title") or "")[:58]
        click.echo(f"{jid:<10} {st:<22} {title}")

    # Surface the most-actionable recent job's next_actions block — same
    # pattern OWUI's /status renderer uses since U.7 (F2).
    most_actionable = next(
        (r for r in rows if r.get("status") not in ("completed", "cancelled")),
        None,
    )
    if most_actionable and most_actionable.get("next_actions"):
        _render_next_actions(most_actionable)


# ---- dag (read DAG structure) --------------------------------------------

DAG_EPILOG = """
\b
Examples:
  scaffold dag <job_id>                    table view (default)
  scaffold dag <job_id> --mermaid          markdown ```mermaid block
  scaffold dag <job_id> --json             raw response

Read-only; the autonomous chain regenerates DAGs through `/confirm`.
"""


@cli.command(help="Show a job's DAG structure.", epilog=DAG_EPILOG)
@click.argument("job_id")
@click.option("--mermaid", is_flag=True,
              help="Emit a fenced ```mermaid block for paste-into-docs use.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def dag(
    ctx: click.Context, job_id: str, mermaid: bool, as_json: bool,
) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get(f"/dag/{job_id}")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    if not isinstance(data, dict):
        click.echo(repr(data))
        return

    nodes = data.get("nodes") or data.get("dag_nodes") or []
    if mermaid:
        click.echo("```mermaid")
        click.echo("graph TD")
        for n in nodes:
            key = n.get("node_key") or n.get("key") or "?"
            title = (n.get("title") or "")[:30]
            click.echo(f"  {key}[{key}: {title}]")
        for n in nodes:
            key = n.get("node_key") or n.get("key") or "?"
            for dep in (n.get("depends_on") or []):
                click.echo(f"  {dep} --> {key}")
        click.echo("```")
        return

    if not nodes:
        click.echo("(no DAG nodes — job may not be in planning yet)")
        return
    click.echo(f"job: {data.get('job_id', job_id)}  status: {data.get('job_status', '?')}")
    click.echo(f"{'key':<10} {'status':<10} {'depends_on':<22} model")
    click.echo("-" * 90)
    for n in nodes:
        key = str(n.get("node_key") or n.get("key", ""))[:9]
        st = str(n.get("status", ""))[:9]
        deps = ",".join(n.get("depends_on") or [])[:20]
        model = str(n.get("assigned_model") or n.get("model", ""))[:30]
        click.echo(f"{key:<10} {st:<10} {deps:<22} {model}")


ERRORS_EPILOG = """
\b
Examples:
  scaffold errors resolve <error_id>                    mark resolved, no note
  scaffold errors resolve <error_id> --note "fixed by Q.4 retry bump"

Closes the §17.69-deferred operator surface for the M4 PATCH endpoint.
The error_id is the UUID printed by `GET /observability/errors`.
"""


@cli.group(help="Triage operator-side error_logs (resolve / un-resolve).",
           epilog=ERRORS_EPILOG)
def errors() -> None:
    pass


@errors.command(
    "resolve",
    help="Mark an error_log row resolved (or --unresolve to re-open it).",
)
@click.argument("error_id")
@click.option("--note", default=None,
              help="Free-form triage note stored on the row.")
@click.option("--unresolve", is_flag=True,
              help="Re-open the row instead of resolving it.")
@click.pass_context
def errors_resolve(
    ctx: click.Context,
    error_id: str,
    note: str | None,
    unresolve: bool,
) -> None:
    """§17.88 — flip ``error_logs.resolved`` for a single row.

    Maps to ``PATCH /observability/errors/{id}``. Default action is to
    mark the row resolved + stamp ``resolved_at = NOW()``; ``--unresolve``
    sends ``resolved=false`` which clears ``resolved_at``. The optional
    ``--note`` is stored on the row's ``resolution`` column for the next
    operator looking at the audit trail.
    """
    cfg = ctx.obj["cfg"]
    body: dict[str, Any] = {"resolved": not unresolve, "resolution": note}
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.patch(f"/observability/errors/{error_id}", json=body)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    state = "resolved" if data.get("resolved") else "un-resolved"
    click.secho(f"{state} {str(data.get('error_id', error_id))[:8]}", fg="green")
    if data.get("resolution"):
        click.echo(f"  note: {data['resolution']}")


@errors.command("list", help="List recent error_logs rows (oncall view).")
@click.option("--resolved/--unresolved", "resolved", default=None,
              help="Filter by resolved flag. Default shows all; "
                   "--unresolved = what's still broken.")
@click.option("--since", type=int, default=None, metavar="MIN",
              help="Only rows from the last MIN minutes.")
@click.option("--limit", type=int, default=50, show_default=True)
@click.pass_context
def errors_list(ctx, resolved, since, limit):
    """§17.446 (Phase B / B4) — read the error_logs the orchestrator records.

    Closes the gap where `scaffold errors resolve` needed a UUID the CLI
    couldn't list. Maps to ``GET /observability/errors``.
    """
    cfg = ctx.obj["cfg"]
    params: dict[str, Any] = {"limit": limit}
    if resolved is not None:
        params["resolved"] = str(resolved).lower()
    if since is not None:
        params["since_minutes"] = since
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/observability/errors", params=params)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    rows = data if isinstance(data, list) else (data.get("errors") or data.get("rows") or [])
    if not rows:
        click.echo("no error_logs rows match.")
        return
    click.echo(f"{'id':<10}{'type':<22}{'job':<10}{'res':<5}message")
    click.echo("-" * 92)
    for r in rows:
        eid = str(r.get("id", ""))[:8]
        etype = str(r.get("error_type", "") or "")[:21]
        job = str(r.get("job_id", "") or "")[:8]
        res = "yes" if r.get("resolved") else "no"
        msg = str(r.get("error_message", "") or "").replace("\n", " ")[:48]
        click.secho(f"{eid:<10}{etype:<22}{job:<10}{res:<5}{msg}",
                    fg=None if r.get("resolved") else "yellow")


@cli.group(help="Read system alerts (oncall view).")
def alerts() -> None:
    pass


@alerts.command("list", help="List recent system_alerts rows.")
@click.option("--kind", default=None, help="Filter by alert kind (exact match).")
@click.option("--since", type=int, default=None, metavar="MIN",
              help="Only alerts from the last MIN minutes.")
@click.option("--limit", type=int, default=100, show_default=True)
@click.pass_context
def alerts_list(ctx, kind, since, limit):
    """§17.446 (Phase B / B4) — read system_alerts. Maps to
    ``GET /observability/alerts`` (previously had no CLI reader)."""
    cfg = ctx.obj["cfg"]
    params: dict[str, Any] = {"limit": limit}
    if kind:
        params["kind"] = kind
    if since is not None:
        params["since_minutes"] = since
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get("/observability/alerts", params=params)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    rows = data if isinstance(data, list) else (data.get("alerts") or data.get("rows") or [])
    if not rows:
        click.echo("no alerts match.")
        return
    _sev_color = {"critical": "red", "warning": "yellow", "info": None}
    click.echo(f"{'id':<10}{'severity':<10}{'kind':<34}message")
    click.echo("-" * 92)
    for r in rows:
        aid = str(r.get("id", ""))[:8]
        sev = str(r.get("severity", "") or "")
        knd = str(r.get("kind", "") or "")[:33]
        msg = str(r.get("message", "") or "").replace("\n", " ")[:44]
        click.secho(f"{aid:<10}{sev:<10}{knd:<34}{msg}", fg=_sev_color.get(sev))


# §17.565 — artifacts: typed deliverables persisted per job.
@cli.group(help="List and fetch a job's persisted artifacts (deliverables).")
def artifacts() -> None:
    pass


@artifacts.command("list", help="List a job's artifacts.")
@click.argument("job_id")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON response.")
@click.pass_context
def artifacts_list(ctx: click.Context, job_id: str, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get(f"/jobs/{job_id}/artifacts")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    arts = (data or {}).get("artifacts") or []
    if not arts:
        click.echo("No artifacts for this job.")
        return
    click.echo(f"{'id':<10}{'type':<10}{'bytes':>8}  title")
    click.echo("-" * 60)
    for a in arts:
        click.echo(
            f"{str(a.get('id',''))[:8]:<10}{a.get('artifact_type','?'):<10}"
            f"{a.get('size_bytes',0):>8}  {a.get('title','')}"
        )
    click.echo(f"\n{len(arts)} artifact(s). Fetch one: scaffold artifacts get <id>")


@artifacts.command("get", help="Fetch one artifact's content.")
@click.argument("artifact_id")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON response.")
@click.pass_context
def artifacts_get(ctx: click.Context, artifact_id: str, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            data = c.get(f"/artifacts/{artifact_id}")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps(data, indent=2))
        return
    click.secho(
        f"# {data.get('title','')}  [{data.get('artifact_type','?')}]  "
        f"{data.get('size_bytes',0)} bytes",
        fg="cyan",
    )
    click.echo(data.get("content") or "")


# ---------------------------------------------------------------------------
# §17.3032 — the audit log (admin key) and §17.3034 — your own quota usage
# ---------------------------------------------------------------------------
AUDIT_EPILOG = """\b
Examples:
  scaffold audit                                  # newest 50 events
  scaffold audit --actor alice --since 2026-12-01
  scaffold audit --action key.                    # key mints and revokes
  scaffold audit --action "http:POST /jobs" --outcome refused
  scaffold audit --target 1234abcd-…              # everything done to one job
  scaffold audit --all --json > audit.json        # every page
"""


def _audit_credential(e: dict) -> str:
    if e.get("session_ref"):
        return f"sso:{str(e['session_ref'])[:8]}"
    if e.get("via_service"):
        return f"via {e['via_service']}"
    if e.get("key_id") is not None:
        return f"key#{e['key_id']}"
    return "master" if e.get("actor") else "-"


@cli.command("audit", help="Show the engine's audit log, newest first (admin key).", epilog=AUDIT_EPILOG)
@click.option("--actor", default=None, help="Exact identity.")
@click.option("--action", default=None, help="Action prefix (key. / sso. / secret. / http:POST /jobs).")
@click.option("--target", default=None, help="Exact target id (job id, key id, secret name …).")
@click.option("--outcome", type=click.Choice(["ok", "denied", "refused", "error"]), default=None)
@click.option("--since", default=None, help="ISO time or date (UTC).")
@click.option("--until", default=None, help="ISO time or date (UTC).")
@click.option("--limit", type=click.IntRange(1, 200), default=50, show_default=True, help="Events per page.")
@click.option("--cursor", default=None, help="Continue from a previous page's next_cursor.")
@click.option("--all", "all_pages", is_flag=True, help="Follow next_cursor to the end.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def audit(ctx: click.Context, actor: str | None, action: str | None, target: str | None, outcome: str | None,
          since: str | None, until: str | None, limit: int, cursor: str | None, all_pages: bool,
          as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    params = {k: v for k, v in {"actor": actor, "action": action, "target": target, "outcome": outcome,
                                "since": since, "until": until, "limit": limit}.items() if v not in (None, "")}
    events: list[dict] = []
    next_cursor = cursor
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            while True:
                page = c.get("/audit", params={**params, **({"cursor": next_cursor} if next_cursor else {})})
                page = page if isinstance(page, dict) else {}
                events.extend(page.get("events") or [])
                next_cursor = page.get("next_cursor")
                if not (all_pages and next_cursor):
                    break
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    if as_json:
        click.echo(_json.dumps({"events": events, "next_cursor": next_cursor}, indent=2, default=str))
        return
    if not events:
        click.echo("(no audit events match)")
        return
    for e in events:
        status = f"{e.get('outcome')}{' ' + str(e['status_code']) if e.get('status_code') else ''}"
        target_s = f"{e.get('target_type') or 'target'}={e['target_id']}" if e.get("target_id") else ""
        color = {"ok": None, "denied": "red", "refused": "yellow", "error": "red"}.get(e.get("outcome"))
        click.echo(f"{str(e.get('at'))[:19]}  ", nl=False)
        click.secho(f"{status:<12}", fg=color, nl=False)
        click.echo(f" {e.get('action')}  {e.get('actor') or 'anonymous'} ({e.get('role') or '-'}, "
                   f"{_audit_credential(e)})  {target_s}  {e.get('source_ip') or ''}".rstrip())
    if next_cursor:
        _hint(f"older events: scaffold audit --cursor '{next_cursor}' (or --all)")


@cli.command("usage", help="Show your own quota usage and when each limit resets.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def usage(ctx: click.Context, as_json: bool) -> None:
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            u = c.get("/me/usage")
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)
    u = u if isinstance(u, dict) else {}
    if as_json:
        click.echo(_json.dumps(u, indent=2, default=str))
        return
    click.echo(f"{u.get('identity')} ({u.get('role')})" + ("  — exempt (admin)" if u.get("exempt") else ""))
    for name, lim in (u.get("limits") or {}).items():
        money = name.startswith("llm_usd")
        fmt = (lambda v: f"${float(v or 0):.2f}") if money else (lambda v: str(int(float(v or 0))))
        cap = "no limit" if lim.get("unlimited") else fmt(lim.get("limit"))
        resets = f"  resets {str(lim['resets_at'])[:16]}Z" if lim.get("resets_at") else ""
        click.echo(f"  {name:<20} {fmt(lim.get('used')):>10} / {cap:<10}{resets}")


# ---------------------------------------------------------------------------
# §17.3050 — workflow templates: save a finished run, version it, diff it, run it again with new parameters
# ---------------------------------------------------------------------------
TEMPLATE_EPILOG = """\b
Examples:
  scaffold template save <job-id> --name "Jellyfin on a container"   # a completed job → version 1
  scaffold template list [--mine | --shared]
  scaffold template show <template-id> [--version 2]
  scaffold template run <template-id> -p JELLYFIN_IP=10.73.9.40 -p MEDIA_VAULT_VMID=215
  scaffold template run <template-id> --approve --execute             # straight through the approval gate
  scaffold template version <template-id> --job <later-job-id>        # a later run → a new version
  scaffold template version <template-id> --file edited.json          # an edited DAG → a new version
  scaffold template diff <template-id> 1 2
  scaffold template runs <template-id>                                # success rate, duration, cost per version
  scaffold template share <template-id> [--off]
"""


def _template_call(ctx: click.Context, fn):
    cfg = ctx.obj["cfg"]
    try:
        with Client(cfg.api_url, cfg.api_key) as c:
            return fn(c)
    except CLIError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(1)


def _template_params(pairs: tuple[str, ...]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in pairs:
        name, sep, value = p.partition("=")
        if not sep or not name.strip():
            click.secho(f"--param wants NAME=VALUE, got {p!r}", fg="red", err=True)
            sys.exit(2)
        out[name.strip()] = value
    return out


@cli.group(help="Workflow templates: save a finished run and run it again with new inputs.", epilog=TEMPLATE_EPILOG)
def template() -> None:
    pass


@template.command("list", help="Templates you can see (yours and shared ones).")
@click.option("--mine", "scope", flag_value="mine", help="Only yours.")
@click.option("--shared", "scope", flag_value="shared", help="Only shared ones.")
@click.option("--q", default=None, help="Name contains.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def template_list(ctx: click.Context, scope: str | None, q: str | None, as_json: bool) -> None:
    rows = _template_call(ctx, lambda c: c.get("/templates", params={k: v for k, v in
                                                                     {"scope": scope or "all", "q": q}.items() if v}))
    rows = rows if isinstance(rows, list) else []
    if as_json:
        click.echo(_json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        click.echo("(no templates — save one with: scaffold template save <completed-job-id> --name …)")
        return
    for t in rows:
        flags = ("shared" if t.get("shared") else "private") + ("" if t.get("can_edit") else ", read-only")
        click.echo(f"{t['template_id']}  v{t.get('latest_version') or '-':<3} {t['name']}  ({t.get('owner')}, {flags})")


@template.command("save", help="Save a completed job as a new template (version 1).")
@click.argument("job_id")
@click.option("--name", required=True)
@click.option("--description", default="")
@click.option("--shared", is_flag=True, help="Let every user read and run it.")
@click.pass_context
def template_save(ctx: click.Context, job_id: str, name: str, description: str, shared: bool) -> None:
    out = _template_call(ctx, lambda c: c.post("/templates", json={
        "job_id": job_id, "name": name, "description": description, "shared": shared}))
    click.echo(f"Saved template {out['template_id']} (version {out['version']}).")
    _hint(f"its parameters: scaffold template show {out['template_id']}")


@template.command("show", help="A template's versions, or one version's parameters and steps.")
@click.argument("template_id")
@click.option("--version", "version", type=int, default=None, help="Show this version in full (default: latest).")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def template_show(ctx: click.Context, template_id: str, version: int | None, as_json: bool) -> None:
    def go(c):
        t = c.get(f"/templates/{template_id}")
        v = c.get(f"/templates/{template_id}/versions/{version or t.get('latest_version') or 1}")
        return t, v
    t, v = _template_call(ctx, go)
    if as_json:
        click.echo(_json.dumps({"template": t, "version": v}, indent=2, default=str))
        return
    click.echo(f"{t['name']}  ({t.get('owner')}, {'shared' if t.get('shared') else 'private'})")
    for s in t.get("versions") or []:
        mark = "*" if s["version"] == v["version"] else " "
        click.echo(f" {mark} v{s['version']}  {str(s['created_at'])[:16]}  {s['node_count']} steps  {s.get('note') or ''}")
    click.echo(f"\nVersion {v['version']} parameters:")
    for p in v.get("parameters") or []:
        val = "(secret — stored by name, never here)" if p.get("secret") else (
            p.get("default") if p.get("default") not in (None, "") else "(required)")
        click.echo(f"  {p['name']:<28} {p.get('type', 'string'):<9} {val}")
    click.echo(f"\nSteps ({len(v.get('nodes') or [])}):")
    for n in v.get("nodes") or []:
        deps = f"  ← {', '.join(n['depends_on'])}" if n.get("depends_on") else ""
        click.echo(f"  {n['node_key']:<6} [{n.get('tool')}] {n.get('title')}{deps}")
    prov = v.get("provenance") or {}
    click.echo(f"\nFrom job {prov.get('source_job_id') or '-'} at engine {str(prov.get('engine_commit') or '-')[:12]}")


@template.command("run", help="Start a job from a template with your parameters (lands at the approval gate).")
@click.argument("template_id")
@click.option("-p", "--param", "params", multiple=True, help="NAME=VALUE (repeat). Others take their defaults.")
@click.option("--version", "version", type=int, default=None, help="Default: the latest.")
@click.option("--title", default=None)
@click.option("--approve", is_flag=True, help="Approve it at once (the server runs the chain).")
@click.option("--execute", is_flag=True, help="With --approve: run the steps automatically.")
@click.option("--assist", is_flag=True, help="With --approve: walk the steps with you (Assist).")
@click.pass_context
def template_run(ctx: click.Context, template_id: str, params: tuple[str, ...], version: int | None,
                 title: str | None, approve: bool, execute: bool, assist: bool) -> None:
    body = {"params": _template_params(params), **({"version": version} if version else {}),
            **({"title": title} if title else {})}

    def go(c):
        out = c.post(f"/templates/{template_id}/instantiate", json=body)
        chain = c.post(f"/jobs/{out['job_id']}/approve", json={"execute": execute, "assist": assist}) \
            if approve else None
        return out, chain
    out, chain = _template_call(ctx, go)
    click.echo(f"Job {out['job_id']} from v{out['version']} — {out['node_count']} steps, at the approval gate.")
    for k, v in (out.get("params") or {}).items():
        click.echo(f"  {k} = {v}")
    if out.get("missing_secrets"):
        click.secho(f"Store these secrets before it runs: {', '.join(out['missing_secrets'])}", fg="yellow")
    if chain is not None:
        click.echo(f"Approved: chain {chain.get('chain')} ({chain.get('phase') or 'starting'}).")
    else:
        _hint(f"approve it in the SPA, or: scaffold template run … --approve (job {out['job_id']})")


@template.command("version", help="Add a version: from a later completed job, or an edited DAG (JSON file).")
@click.argument("template_id")
@click.option("--job", "job_id", default=None, help="A later completed job.")
@click.option("--file", "path", type=click.Path(exists=True, dir_okay=False), default=None,
              help="JSON with any of nodes / brief / input_text / parameters (as `show --json` prints them).")
@click.option("--base", "base_version", type=int, default=None, help="Edit on top of this version (default latest).")
@click.option("--note", default="")
@click.pass_context
def template_version(ctx: click.Context, template_id: str, job_id: str | None, path: str | None,
                     base_version: int | None, note: str) -> None:
    if bool(job_id) == bool(path):
        click.secho("give exactly one of --job or --file", fg="red", err=True)
        sys.exit(2)
    body: dict[str, Any] = {"note": note}
    if job_id:
        body["job_id"] = job_id
    else:
        with open(path or "", encoding="utf-8") as fh:
            data = _json.load(fh)
        data = data.get("version", data) if isinstance(data, dict) else {}
        body.update({k: data[k] for k in ("nodes", "brief", "input_text", "parameters") if k in data})
        if base_version:
            body["base_version"] = base_version
    out = _template_call(ctx, lambda c: c.post(f"/templates/{template_id}/versions", json=body))
    click.echo(f"Added version {out['version']} to {template_id}.")


@template.command("diff", help="What changed between two versions.")
@click.argument("template_id")
@click.argument("from_version", type=int)
@click.argument("to_version", type=int)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def template_diff(ctx: click.Context, template_id: str, from_version: int, to_version: int, as_json: bool) -> None:
    d = _template_call(ctx, lambda c: c.get(f"/templates/{template_id}/diff",
                                            params={"from": from_version, "to": to_version}))
    if as_json:
        click.echo(_json.dumps(d, indent=2, default=str))
        return
    click.echo(f"v{from_version} → v{to_version}")
    for label, key in (("steps added", "nodes_added"), ("steps removed", "nodes_removed"),
                       ("parameters added", "parameters_added"), ("parameters removed", "parameters_removed"),
                       ("parameters changed", "parameters_changed")):
        if d.get(key):
            click.echo(f"  {label}: {', '.join(d[key])}")
    for e, sign in (("edges_added", "+"), ("edges_removed", "-")):
        for a, b in d.get(e) or []:
            click.echo(f"  {sign} {a} → {b}")
    for ch in d.get("nodes_changed") or []:
        click.echo(f"  ~ {ch['node_key']}: {', '.join(ch['fields'])}")
        for text_diff in (ch.get("text_diffs") or {}).values():
            for line in text_diff.splitlines():
                click.secho("      " + line, fg="green" if line.startswith("+") else "red" if line.startswith("-")
                            else None)
    if d.get("brief_diff"):
        click.echo("  brief changed")


@template.command("runs", help="Each version's runs: success rate, duration and LLM cost.")
@click.argument("template_id")
@click.option("--version", "version", type=int, default=None)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def template_runs(ctx: click.Context, template_id: str, version: int | None, as_json: bool) -> None:
    h = _template_call(ctx, lambda c: c.get(f"/templates/{template_id}/runs",
                                            params={"version": version} if version else None))
    if as_json:
        click.echo(_json.dumps(h, indent=2, default=str))
        return
    if not h.get("runs"):
        click.echo("(no runs yet — scaffold template run " + template_id + ")")
        return
    for s in h.get("versions") or []:
        rate = "-" if s.get("success_rate") is None else f"{100 * s['success_rate']:.0f}%"
        dur = "-" if s.get("mean_duration_s") is None else f"{s['mean_duration_s'] / 60:.1f} min"
        click.echo(f"v{s['version']}: {s['runs']} runs, {rate} succeeded, mean {dur}, ${s['cost_usd']:.4f}")
    for r in h["runs"]:
        dur = "-" if r.get("duration_s") is None else f"{r['duration_s'] / 60:.1f} min"
        click.echo(f"  {r['job_id']}  v{r['version']}  {r['status']:<10} {dur:>9}  ${r['cost_usd']:.4f}")


@template.command("share", help="Let every user read and run a template (--off to make it private again).")
@click.argument("template_id")
@click.option("--off", is_flag=True)
@click.pass_context
def template_share(ctx: click.Context, template_id: str, off: bool) -> None:
    _template_call(ctx, lambda c: c.patch(f"/templates/{template_id}", json={"shared": not off}))
    click.echo(f"{template_id} is now {'private' if off else 'shared'}.")


@template.command("delete", help="Delete a template and its versions (jobs it started stay).")
@click.argument("template_id")
@click.confirmation_option(prompt="Delete this template and every version?")
@click.pass_context
def template_delete(ctx: click.Context, template_id: str) -> None:
    _template_call(ctx, lambda c: c.delete(f"/templates/{template_id}"))
    click.echo(f"Deleted {template_id}.")


if __name__ == "__main__":
    cli()
