"""§17.4180 — the files of the jobs a job builds on, written onto the machine by the engine itself.

A job that `builds_on` a finished job stands on that job's code (§17.1811, `engine_source.code_rows`), but the code
lives in the engine, not on the operator's machine. A hands-on step that needs it there could only ask for "the
folder holding job X's files" -- a folder that may never have existed. Live (job c937f020 T1, 2027-01-01 21:37): T1
asked for job 62bcf026's folder; no copy of its engine.py / harness.py / cli.py was anywhere under the operator's home.

The engine holds the exact bytes, so it writes them: each held file goes to ``/tmp/scaffold-<job8>-<name>`` through
the runner's file channel (the runner writes only under /tmp by default, into an existing directory), in the block
the operator approves -- the approval covers each file's path and digest. The step's own commands copy them where
the step needs them and check each against the digest the draft was given. The model never retypes the code.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass

from sqlalchemy import text

logger = logging.getLogger("scaffold")

#: where the runner's file channel may write (its default allow-list root) -- flat, so the parent always exists
HELD_DIR = "/tmp"  # noqa: S108 — the runner's write root, not a temp file of ours


@dataclass(frozen=True)
class HeldFile:
    job8: str
    name: str
    content: str
    #: §17.4200 — "code" (a file of a job this one builds on) or "output" (an earlier step of this job, as written)
    kind: str = "code"

    @property
    def path(self) -> str:
        return f"{HELD_DIR}/scaffold-{self.job8}-{self.name}"

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content.encode()).hexdigest()


async def builds_on_files(db, job_id: str) -> list[HeldFile]:
    """The finished code files of each job ``job_id`` builds on (its done CodeGen steps, named as the sandbox names
    them, `sibling_files`); [] when it builds on nothing."""
    from app.sandbox.job_files import sibling_files
    prior = (await db.execute(text(
        "SELECT CASE WHEN jsonb_typeof(metadata->'builds_on') = 'array' THEN metadata->'builds_on' ELSE '[]'::jsonb END "
        "FROM jobs WHERE id = :j"), {"j": job_id})).scalar() or []
    out: list[HeldFile] = []
    for jid in prior:
        rows = (await db.execute(text(
            "SELECT node_key, output_text FROM dag_nodes WHERE job_id = CAST(:j AS uuid) "
            "AND lower(coalesce(tool, '')) = 'codegen' AND status = 'done' AND output_text IS NOT NULL "
            "ORDER BY execution_order"), {"j": str(jid)})).mappings().all()
        files, _own = sibling_files([dict(r) for r in rows], "", "")
        out += [HeldFile(str(jid)[:8], name, body) for name, body in files.items() if body.strip()]
    return out


#: §17.4181 — how much of one held file's outline the draft is shown
OUTLINE_CHARS = 8_000


def outline(h: HeldFile) -> str:
    """§17.4181 — what a held file defines, as the sandbox step's plan sees it (`sandbox_step.plan_prompt`): its
    interface (constants, signatures, one-line docstrings) and, for a command line, each command and option whole.

    Live (job c937f020 T2, 2027-01-01 22:40): told only the held files' names and digests, T2 asked the operator for
    job 62bcf026's task_set.jsonl -- which harness.py embeds and writes itself (`ensure_task_set(path)`: "Write the
    embedded task set to `path` when it is missing"). T1's first draft had invented `harness.py --task-set … --out …`
    for the same reason."""
    if not h.name.endswith(".py"):
        return ""
    from app.modules.code_interface import python_interface
    from app.modules.sandbox_step import _cli_lines
    from app.modules.json_shapes import render, written_shapes
    iface = (python_interface(f"```python\n{h.content}\n```") or "").strip()
    cli = _cli_lines(h.content)
    # §17.4340 — the JSON it writes, shape first (ahead of the cut): a reader parses what the program writes
    writes = [f"- `{w['file'] or '(a file)'}`: {render(w['shape'])}" for w in written_shapes(h.content)]
    text_out = (("The JSON it writes (a reader follows this shape exactly):\n" + "\n".join(writes) + "\n") if writes
                else "") + iface + ("\nIts command line:\n" + "\n".join(cli) if cli else "")
    return text_out[:OUTLINE_CHARS] + (" …(cut)" if len(text_out) > OUTLINE_CHARS else "")


async def upstream_outputs(db, job_id: str, node: dict) -> list[HeldFile]:
    """§17.4200 — the outputs of the finished steps this step builds on (§17.4210: directly or through others; not
    Shell: a Shell step's output is its run record), each as the file ``<KEY>.md``, so a step that needs one on the
    machine names its path instead of asking the operator to type it out.

    Live (job c937f020 T5, 2027-01-02 01:20): the seed-0 placement script read `<BENCH_DIR>/source.json`, "the T4
    question content ... from a JSON file the operator supplies" -- T4's 20 questions, held in the engine, which no
    step would ever put on the laptop."""
    if not node.get("depends_on"):
        return []
    rows = (await db.execute(text(
        "SELECT node_key, depends_on, status, tool, output_text FROM dag_nodes WHERE job_id = :j "
        "ORDER BY execution_order"), {"j": job_id})).mappings().all()
    # §17.4210 — every step this one builds on, not only its direct ones. Live (job c937f020 T8, 2027-01-02 02:40):
    # T8 depends on T7 (the approval) alone, so it was given T7's decision and asked the operator where the approved
    # questions were -- T6's review file, two steps up, which the engine held.
    deps = {r["node_key"]: [str(d) for d in (r["depends_on"] or [])] for r in rows}
    seen: set[str] = set()
    todo = [str(d) for d in node.get("depends_on") or []]
    while todo:
        k = todo.pop()
        if k not in seen:
            seen.add(k)
            todo += deps.get(k, [])
    return [HeldFile(str(job_id)[:8], f"{r['node_key']}.md", str(r["output_text"]), kind="output") for r in rows
            if r["node_key"] in seen and r["status"] == "done" and str(r["tool"] or "").lower() != "shell"
            and str(r["output_text"] or "").strip()]


#: §17.4230 — how much of each earlier output's opening the draft is shown
HEAD_CHARS = 1_500


def head(h: HeldFile) -> str:
    """§17.4230 — the opening of an earlier step's output, indented under its path, so a script that parses it
    matches the real format.

    Live (job c937f020 T8, 2027-01-02 04:25): told only T6's path and size, T8's script looked for `**Q1**` lines;
    T6 heads each question `## Q1 — …` and flags `- A: … — **TEMPTING (R1)**: …`, so it found no tempting option
    and stopped."""
    body = h.content[:HEAD_CHARS] + ("\n…(cut)" if len(h.content) > HEAD_CHARS else "")
    return "\n  Its opening:\n" + "\n".join("    " + ln for ln in body.splitlines())


def held_block(held: list[HeldFile]) -> str:
    """The draft's view: what the engine holds, what each file defines (§17.4181), and how a step gets it on the
    machine ('' when nothing)."""
    outputs = [h for h in held if h.kind == "output"]
    held = [h for h in held if h.kind != "output"]
    tail = ""
    if outputs:                                    # §17.4200 — this job's earlier steps, as they were written
        tail = ("\n\nEARLIER STEPS' OUTPUTS ON THE MACHINE — the engine holds each output this step builds on "
                "and writes it to its path, exactly, when a command, a check or a file this block writes names that "
                "path. Read it there (a script parses it); never ask the operator to supply or retype it. A parser "
                "matches the format of the opening shown under each path (§17.4230), never a guessed one:\n"
                + "\n".join(f"- step {h.name[:-3]}'s output: `{h.path}` ({len(h.content.encode())} bytes)"
                             + head(h) for h in outputs))
    if not held:
        return tail
    jobs = ", ".join(dict.fromkeys(f"job {h.job8}" for h in held))
    lines = "\n".join(f"- `{h.name}` (from job {h.job8}): `{h.path}`, sha256 `{h.sha256}`" for h in held)
    shapes = "\n\n".join(f"`{h.name}` defines:\n{o}" for h in held if (o := outline(h)))
    return ("\n\nFILES THIS JOB BUILDS ON — " + jobs + "'s finished files are held by the ENGINE, not on this machine: "
            "there is no folder of " + jobs + " to find or ask for, so never ask the operator for one. If this step "
            "needs one of them on the machine, name its path below in a command (or in a file this block writes): the engine writes that exact file "
            "there before your commands run, in the block the operator approves. Copy it where the step needs it "
            "(`cp <held path> <folder>/<name>`) and check the copy (`sha256sum <folder>/<name>`, against the value "
            "below). Never retype, edit or write these files yourself, and do not copy one a step does not need:\n"
            + lines
            + ("\n\nWhat they define — use these functions, commands and options as they are; a file or value one "
               "of them writes or holds (an embedded data set, a default path) comes from it, never from the operator, "
               "and an option not listed here does not exist:\n" + shapes if shapes else "")) + tail


def attach(files: list[dict], texts: list[str], held: list[HeldFile] | None) -> list[dict]:
    """``files`` plus each held file whose path the block's commands, checks or written files name, with the
    engine's exact bytes (``verbatim``: never filled or scanned for placeholders). A file the draft wrote at a held
    path is replaced by the held bytes.

    §17.4230 — a path named only inside a file the draft writes counts too (``frame_run`` passes those files'
    text in ``texts``). Live (job c937f020 T8, 2027-01-02 04:25): the block ran `python3 /tmp/t8_emit.py`, and that script opened T19's and T6's outputs at their held
    paths; no command named them, so neither was written and the script would stop on a missing file."""
    if not held:
        return files
    block = "\n".join(str(t) for t in texts or [])
    named = [h for h in held if h.path in block]
    if not named:
        return files
    paths = {h.path for h in named}
    kept = [f for f in files or [] if str((f or {}).get("path") or "") not in paths]
    logger.info("held_files_attached files=%s", [h.path for h in named])
    return kept + [{"path": h.path, "content": h.content, "verbatim": True} for h in named]



def _signatures(source: str) -> tuple[dict, set[str], bool] | None:
    """§17.4240 — a held module's top-level functions as ``{name: ast.arguments}``, every top-level name it defines,
    and whether a star import makes that list incomplete (None when it does not parse)."""
    import ast
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    funcs: dict = {}
    names: set[str] = set()
    star = False
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[n.name] = n.args
            names.add(n.name)
        elif isinstance(n, ast.ClassDef):
            names.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                star = star or a.name == "*"
                names.add((a.asname or a.name).split(".")[0])
        elif isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                names.update(x.id for x in ast.walk(t) if isinstance(x, ast.Name))
        else:                                          # if/try at top level: names defined inside count too
            names.update(x.name for x in ast.walk(n) if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
            names.update(x.id for x in ast.walk(n) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store))
            star = star or any(a.name == "*" for x in ast.walk(n) if isinstance(x, ast.ImportFrom) for a in x.names)
    return funcs, names, star


def _bind_problem(args, call) -> str:
    """§17.4240 — why ``call`` does not bind to ``args`` (a function's ast.arguments), or '' when it does or cannot be
    told (a ``*x`` / ``**x`` in the call)."""
    import ast
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return ""
    pos = [a.arg for a in args.posonlyargs + args.args]
    posonly = {a.arg for a in args.posonlyargs}
    pos_required = pos[:len(pos) - len(args.defaults)]
    kwonly = [a.arg for a in args.kwonlyargs]
    kw_required = [a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is None]
    if len(call.args) > len(pos) and args.vararg is None:
        return f"with {len(call.args)} positional arguments where it takes {len(pos)}"
    given = set(pos[:len(call.args)])
    for k in call.keywords:
        if k.arg in given:
            return f"with `{k.arg}` given twice"
        if (k.arg not in pos and k.arg not in kwonly) or k.arg in posonly:
            if args.kwarg is None:
                return f"with an argument `{k.arg}` it does not take"
        given.add(k.arg)
    missing = [p for p in pos_required + kw_required if p not in given]
    return f"without its required argument{'s' if len(missing) > 1 else ''} " + ", ".join(f"`{m}`" for m in missing) \
        if missing else ""


def calls_against_held(files: list[dict], held: list[HeldFile] | None) -> list[dict]:
    """§17.4240 — a Python file the block writes that imports a held module and calls one of its functions in a way
    its signature refuses (a required argument left out, one it does not take, too many) or calls a name the module
    does not define: the script would stop with a TypeError / AttributeError on the machine. One finding a call
    (``path``, ``call``, ``problem``, ``held``, ``defines``; ``missing`` for a name the module lacks) -- the refusal's
    wording is `supervised_runs.calls_a_held_function_wrongly`'s.

    Live (job c937f020 T8, 2027-01-02 11:27): shown `def collapse_candidates(givens, candidates, tau)` in the held
    engine.py's outline, the script called `engine.collapse_candidates(givens, cands)`; every other part of it ran."""
    import ast
    mods = {h.name[:-3]: h for h in held or [] if h.kind != "output" and h.name.endswith(".py")}
    if not mods:
        return []
    sigs = {m: s for m, h in mods.items() if (s := _signatures(h.content)) is not None}
    out: list[dict] = []
    for f in files or []:
        path = str((f or {}).get("path") or "")
        if not path.endswith(".py") or (f or {}).get("verbatim"):
            continue
        try:
            tree = ast.parse(str(f.get("content") or ""))
        except SyntaxError:
            continue                                   # the compile gate says so
        mod_alias: dict[str, str] = {}
        fn_alias: dict[str, tuple[str, str]] = {}
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    if a.name in sigs:
                        mod_alias[a.asname or a.name] = a.name
            elif isinstance(n, ast.ImportFrom) and n.module in sigs and not n.level:
                for a in n.names:
                    if a.name != "*":
                        fn_alias[a.asname or a.name] = (n.module, a.name)
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            target = None
            if isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id in mod_alias:
                target = (mod_alias[n.func.value.id], n.func.attr)
            elif isinstance(n.func, ast.Name) and n.func.id in fn_alias:
                target = fn_alias[n.func.id]
            if target is None:
                continue
            mod, fn = target
            funcs, names, star = sigs[mod]
            shown = ast.unparse(n)[:120]
            if fn in funcs:
                problem = _bind_problem(funcs[fn], n)
                if problem:
                    out.append({"path": path, "call": shown, "problem": problem, "held": mods[mod].name,
                                "defines": f"def {fn}({ast.unparse(funcs[fn])})"})
            elif fn not in names and not star:
                out.append({"path": path, "call": shown, "problem": "", "held": mods[mod].name, "defines": "",
                            "missing": fn})
    return out
