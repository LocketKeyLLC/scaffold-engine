"""§17.4130 — a Shell step that runs the job's own program in the engine's sandbox is run there.

Live (job 62bcf026 T12 "Smoke-test in sandbox", 2026-12-27): "Run the program and harness inside the engine's sandbox
on a small sample … No shell execution on the operator's machine — this is the engine's own sandbox." The plan tagged it
`Shell`, and every Shell step goes to the operator's runner (§17.1186) -- or is parked as hands-on before it is claimed
(`step_is_hands_on`: tool:shell). The runner was unreachable, the step was held, and the operator skipped it; the
engine's sandbox, which already runs every code step with the job's files beside it (§17.3640), was never asked.

Now such a step is not hands-on, and when it is claimed the engine drafts the commands (`python <job file> …`, the
step's own words deciding which), runs them in order in ONE sandbox run with the job's finished code files, and records
what each printed and returned as the step's output. Every command exiting 0 finishes the step; any other result fails
it with the same record. Nothing in the record is written by a model.
"""
from __future__ import annotations

import json
import logging
import re
import shlex
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import text

logger = logging.getLogger("scaffold")

#: the step asks for the ENGINE's sandbox, not a machine
_SANDBOX_RE = re.compile(r"\bengine'?s\s+(?:own\s+)?sandbox\b|\b(?:in|inside)\s+(?:the|a|its)\s+sandbox\b", re.I)
#: ... and names no machine to run on
_MACHINE_RE = re.compile(r"\b[\w.-]+@[\w.-]+\b|\bpct\s+exec\b|\bqm\s+guest\b|\bssh\s", re.I)
_PY = ("python", "python3")
_ARG_RE = re.compile(r"^[\w./=:,+%-]{1,200}$")
_MAX_COMMANDS = 8
#: §17.4131 — the sandbox's own bounds per request (docker/coderunner/server.py: timeout_s and cpu_seconds le=300);
#: the commands share them. Live (T12 rerun, 13:39): three commands asked for 390 s and the sandbox refused (422).
_SANDBOX_MAX_S, _SPARE_S = 300, 20
_SHOWN_LINES = 40


def wants_sandbox(node: dict) -> bool:
    """A Shell step whose text asks for the engine's sandbox and names no machine."""
    n = node or {}
    if str(n.get("tool") or "").strip().lower() != "shell":
        return False
    words = "\n".join(str(n.get(k) or "") for k in ("title", "description", "prompt_template"))
    return bool(_SANDBOX_RE.search(words)) and not _MACHINE_RE.search(words)


def parse_plan(reply: str, files: dict[str, str]) -> list[list[str]]:
    """The commands a reply names, one per line: `python <one of the job's files> [simple args]`; anything else is
    dropped (no shell, no other program, no file the job does not have)."""
    fence = re.search(r"```(?:commands|bash|sh|text)?\s*\n(.*?)```", reply or "", re.S)
    body = fence.group(1) if fence else (reply or "")
    plan: list[list[str]] = []
    for line in body.splitlines():
        line = line.strip().lstrip("$").strip()
        try:
            argv = shlex.split(line)
        except ValueError:
            continue
        if len(argv) < 2 or argv[0] not in _PY or argv[1] not in files or not all(_ARG_RE.match(a) for a in argv[2:]):
            continue
        if not _options_exist(argv, files[argv[1]]):
            continue
        argv[0] = "python"
        if argv not in plan:
            plan.append(argv)
    return plan[:_MAX_COMMANDS]


def _cli_lines(src: str) -> list[str]:
    """Each `add_parser(…)` / `add_argument(…)` call whole (they span lines: live, cli.py's options were invisible
    line by line, and the model guessed a `--limit` that does not exist)."""
    import ast
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return []
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr in ("add_parser", "add_argument", "add_subparsers")]
    calls.sort(key=lambda n: (n.lineno, n.col_offset))
    return [" ".join(ast.unparse(n).split())[:300] for n in calls][:60]


def _options_exist(argv: list[str], src: str) -> bool:
    """Every `--option` the command passes is named in the file's source (an invented option fails the run for
    nothing the program did)."""
    return all(f"'{a.split('=')[0]}'" in src or f'"{a.split("=")[0]}"' in src for a in argv[2:] if a.startswith("--"))


def plan_prompt(step_text: str, files: dict[str, str]) -> str:
    from app.modules.code_interface import python_interface
    parts = []
    for name, src in sorted(files.items()):
        iface = python_interface(f"```python\n{src}\n```") or ""
        cli = _cli_lines(src)
        main = "runs as a program (has `if __name__ == \"__main__\"`)" if "__main__" in src else "a module (no main)"
        parts.append(f"### {name} — {main}\n{iface[:3000]}" + (("\ncommand-line options:\n" + "\n".join(cli)) if cli else ""))
    return ("THE STEP:\n" + step_text.strip() + "\n\nTHE JOB'S FILES (all in one directory):\n\n" + "\n\n".join(parts)
            + "\n\nWrite the commands that carry out this step in the engine's sandbox: one per line, in the order to "
            "run them, inside one ```commands block, each exactly `python <file> [arguments]` with a file above. They "
            "run in one directory, so a file an earlier command writes is there for a later one. The sandbox has no "
            f"network (no Ollama, no internet): leave out any command that needs it -- asking a model, a web API or a "
            f"download -- since it cannot work here. Use only the options listed. At most {_MAX_COMMANDS} commands; no "
            "shell syntax, pipes or redirects.")


PLAN_SYSTEM = ("You plan a smoke run of a finished program in an isolated sandbox. Reply with the ```commands block "
               "only.")

#: runs the commands in order in one directory; one JSON line per command, after a marker the program cannot print
DRIVER = r'''
import json, subprocess, sys
spec = json.load(open("_sandbox_plan.json"))
for argv in spec["plan"]:
    try:
        p = subprocess.run([sys.executable] + argv[1:], capture_output=True, text=True, timeout=spec["each_s"])
        r = {"argv": argv, "rc": p.returncode, "out": p.stdout[-6000:], "err": p.stderr[-3000:]}
    except subprocess.TimeoutExpired as e:
        r = {"argv": argv, "rc": "timeout", "out": str(e.stdout or "")[-6000:], "err": str(e.stderr or "")[-3000:]}
    print("\x1eSANDBOX-STEP " + json.dumps(r), flush=True)
'''


def sandbox_spec(plan: list[list[str]]) -> dict:
    """The plan and each command's share of the sandbox's one run (§17.4131)."""
    return {"plan": plan, "each_s": max(10, (_SANDBOX_MAX_S - _SPARE_S) // max(1, len(plan)))}


@dataclass
class Outcome:
    status: str          # "done" | "failed"
    output: str
    reason: str


def results_of(stdout: str) -> list[dict]:
    out = []
    for line in (stdout or "").split("\n"):       # not splitlines(): it breaks lines at \x1e, the marker itself
        line = line.rstrip("\r")
        if line.startswith("\x1eSANDBOX-STEP "):
            try:
                out.append(json.loads(line.split(" ", 1)[1]))
            except ValueError:
                continue
    return out


def _tail(s: str) -> str:
    lines = (s or "").rstrip().split("\n")
    cut = len(lines) - _SHOWN_LINES
    return (f"… ({cut} earlier lines not shown)\n" + "\n".join(lines[-_SHOWN_LINES:])) if cut > 0 else "\n".join(lines)


def record(files: dict[str, str], results: list[dict], plan: list[list[str]], stopped: str = "",
           when: datetime | None = None) -> Outcome:
    # §17.4132 — the record says when it ran. Live (T13 rerun, 2027-01-01 14:5x): T13 rewrote §3.1 from T12's sandbox
    # run but kept its heading "Smoke test, 2026-12-27" -- the hand run's date; T12's record gave no other
    at = f" on {when.astimezone(timezone.utc):%Y-%m-%d at %H:%M} UTC" if when else ""
    head = (f"Run in the engine's sandbox{at} (isolated, no network, not the operator's machine), the job's finished "
            "files side by side in one directory: " + ", ".join(sorted(files)) + ".\n")
    lines = [head]
    for i, r in enumerate(results, 1):
        cmd = " ".join(r.get("argv") or [])
        lines.append(f"{i}. `{cmd}` — exit code {r.get('rc')}")
        if (r.get("out") or "").strip():
            lines.append("```text\n" + _tail(r["out"]) + "\n```")
        if (r.get("err") or "").strip():
            lines.append("stderr:\n```text\n" + _tail(r["err"]) + "\n```")
    planned = len(plan)
    bad = [r for r in results if r.get("rc") != 0]
    unrun = plan[len(results):]
    if unrun:
        lines.append("Not run: " + "; ".join(f"`{' '.join(a)}`" for a in unrun)
                     + (f" -- {stopped}" if stopped else "") + ".")
    if bad or unrun:
        verdict = (f"Result: {planned - len(bad) - len(unrun)} of {planned} commands exited 0"
                   + ("; did not: " + ", ".join(f"`{' '.join(r.get('argv') or [])}` ({r.get('rc')})" for r in bad)
                      if bad else "") + (f"; {len(unrun)} not run" if unrun else "") + ".")
        lines.append(verdict)
        return Outcome("failed", "\n".join(lines), verdict)
    verdict = f"Result: all {planned} commands exited 0."
    lines.append(verdict)
    return Outcome("done", "\n".join(lines), verdict)


async def _job_files(db, job_id: str, node_key: str) -> dict[str, str]:
    from app.sandbox.job_files import sibling_files
    rows = (await db.execute(text(
        "SELECT node_key, output_text FROM dag_nodes WHERE job_id = :j AND lower(coalesce(tool, '')) = 'codegen' "
        "AND status = 'done' AND output_text IS NOT NULL ORDER BY execution_order"), {"j": job_id})).mappings().all()
    files, _own = sibling_files([dict(r) for r in rows], node_key, "")
    return files


async def run_sandbox_step(db, job_id: str, node: dict) -> Outcome | None:
    """The step's run in the engine's sandbox; None when it is not such a step (it is then handed back as any Shell
    step is) -- not asking for the sandbox, in a job that deploys to a machine, or with no finished code to run."""
    if not wants_sandbox(node):
        return None
    from app import model_router
    from app.modules.step_classify import deploy_target_guest
    from app.sandbox.client import run_code
    from app.utils.llm_retry import chat_until_nonempty
    node_key = str(node.get("node_key") or "")
    brief = (await db.execute(text("SELECT refined_brief FROM jobs WHERE id = :j"), {"j": job_id})).scalar()
    if deploy_target_guest(str(brief or "")):
        return None
    files = await _job_files(db, job_id, node_key)
    if not files:
        return None
    step_text = str(node.get("prompt_template") or node.get("description") or node.get("title") or "")
    try:
        # a thinking model spends a small budget on reasoning and returns nothing (live replay: '' at the default);
        # the executor's empty-guard redraws, with the reasoning turned off as the last rescue (§17.465, §17.1483)
        resp = await chat_until_nonempty(model_router.chat, [{"role": "system", "content": PLAN_SYSTEM},
                                                             {"role": "user", "content": plan_prompt(step_text, files)}],
                                         {"role": "model_general"}, temperature=0.2, max_tokens=4096,
                                         label=f"sandbox-plan {node_key}", think_off_rescue=True)
        plan = parse_plan(str(getattr(resp, "text", "") or ""), files)
    except Exception as exc:                       # noqa: BLE001 — recorded as the step's failure below
        logger.warning("sandbox_step_plan_failed job=%s node=%s err=%r", job_id, node_key, exc)
        plan = []
    if not plan:
        why = "no runnable command could be drafted for this step (each must be `python <one of the job's files> …`)"
        return Outcome("failed", f"Not run in the engine's sandbox: {why}.", why)
    logger.info("sandbox_step_plan job=%s node=%s commands=%s", job_id, node_key, [" ".join(a) for a in plan])
    started = datetime.now(timezone.utc)
    res = await run_code({**files, "_sandbox_plan.json": json.dumps(sandbox_spec(plan)),
                          "_run_sandbox_plan.py": DRIVER},
                         ["python", "_run_sandbox_plan.py"], timeout_s=_SANDBOX_MAX_S, cpu_seconds=_SANDBOX_MAX_S,
                         mem_mb=1024)
    if res.error is not None:
        why = f"the engine's sandbox did not run it ({res.error})"
        return Outcome("failed", f"Not run: {why}. Commands planned: "
                       + "; ".join(f"`{' '.join(a)}`" for a in plan) + ".", why)
    stopped = ("the sandbox stopped the run at its time limit" if res.timed_out else
               f"the run ended with exit code {res.exit_code}" + (f": {_tail(res.stderr)[-600:]}" if res.stderr else ""))
    out = record(files, results_of(res.stdout), plan, stopped, when=started)
    logger.info("sandbox_step_ran job=%s node=%s status=%s %s", job_id, node_key, out.status, out.reason)
    return out
