"""§17.434 — sandbox-backed exec-smoke for CodeGen node output.

Executes the node's own Python (module top-level) in the scaffold-coderunner
sandbox to catch RUNTIME / module-level errors that the §17.428 ast.parse gate
and the §17.429 LLM verifier miss (NameError, a bad call at import time, a
typo'd attribute, etc.). Fail-SOFT by design:

  pass  — module executed cleanly (exit 0)
  fail  — a genuine runtime error (non-zero exit with a traceback that is NOT
          an unresolved import) → fed into the W.1 retry loop
  skip  — no Python to run / sandbox disabled or unreachable / unresolved
          import (the sibling-module-not-present case, §17.367 multi-file) /
          ambiguous timeout. None of these are treated as a defect.

So a CodeGen node is only ever FAILED here on a definite, reproducible runtime
error in self-contained code — never on the multi-file import situation, and
never when the sandbox is off (the orchestrator gates the call on
settings.codegen_execution_check_enabled + a configured coderunner_url).
"""
from __future__ import annotations

import logging
import re
import sys
from dataclasses import dataclass

from app.modules.execution_codegen_gate import python_code_blocks
from app.sandbox.client import run_code

logger = logging.getLogger("scaffold")

_NO_MODULE_RE = re.compile(r"^ModuleNotFoundError: No module named '([^']+)'", re.M)
_IMPORT_ERROR_RE = re.compile(r"^ImportError: (.*)$", re.M)


def _import_miss(stderr: str) -> bool:
    """Did the module fail only because something it imports is not IN the sandbox (a sibling module of a multi-file
    step, §17.367, or a third-party package the sandbox lacks)? That is "cannot run standalone", not a defect.

    §17.2175 — any `ImportError` used to count, so a typo was a skip: `from collections import OrderedDictt` raises
    `ImportError: cannot import name 'OrderedDictt' from 'collections'` and passed the gate. Now:
    - `ModuleNotFoundError` for a module outside the standard library → skip (sibling or uninstalled package);
      for a standard-library name (`collections.abcd`, a mistyped submodule) → a defect.
    - `ImportError: cannot import name …` → a defect: the module WAS found and does not have that name.
    - any other `ImportError` (a shared library the sandbox lacks: `libGL.so.1: cannot open shared object`) → skip.
    """
    text = stderr or ""
    last_no_mod = _NO_MODULE_RE.findall(text)
    if last_no_mod:
        top = last_no_mod[-1].split(".", 1)[0]
        return top not in sys.stdlib_module_names
    errs = _IMPORT_ERROR_RE.findall(text)
    if errs:
        return not any("cannot import name" in e for e in errs)
    return False


def _is_cli_args_required(stderr: str, exit_code: int) -> bool:
    """§17.497 — a CLI entry-point invoked with no argv exits 2 via argparse
    ("the following arguments are required"). The sandbox runs `python
    solution.py` with no args, so a *correct* required-arg CLI exits 2 — that's
    "can't run standalone without args", NOT a code defect. Detect argparse's
    signature (usage:/error: + exit 2) so it classifies as skip, same spirit as
    the import-miss skip. Mirror for both the executor verify gate and the model
    A/B harness."""
    low = (stderr or "").lower()
    return exit_code == 2 and "usage:" in low and "error:" in low


class Verdict(str):
    """§17.3810 — a verdict word that also carries what the run printed (``.output``): it reaches the reviewer
    through the executor's one `_exec_ran = _chk.verdict` line unchanged (that function is at pyright's limit)."""
    output: str

    def __new__(cls, word: str, output: str = "") -> "Verdict":
        v = super().__new__(cls, word)
        v.output = output
        return v


@dataclass
class ExecCheckResult:
    verdict: str  # "pass" | "skip" | "fail"
    reason: str
    output: str = ""   # §17.3810 — on a pass, the last lines it printed (the reviewer reads them)

    def __post_init__(self) -> None:
        self.verdict = Verdict(str(self.verdict), self.output)


_PRINTED_KEEP = 40


def _printed(stdout: str) -> str:
    lines = [ln for ln in (stdout or "").splitlines() if ln.strip()]
    return "\n".join(lines[-_PRINTED_KEEP:])[-4000:]


_TEST_BLOCK_RE = re.compile(r"^(?:FAIL|ERROR): ", re.M)
_TEST_FAILURES_KEEP = 8000


def _test_failures(stderr: str) -> str:
    """§17.3680 — every failing test of a unittest run, not the last 15 lines (which hold the last one). Live (job
    62bcf026 T7, 2026-12-26): "FAILED (failures=5)", and the refusal showed one; each attempt fixed what it was shown.
    Each block is kept from its `FAIL:`/`ERROR:` head to its assertion (at most 12 lines), then the summary line."""
    text = stderr or ""
    if not _TEST_BLOCK_RE.search(text):
        return ""
    out: list[str] = []
    for block in re.split(r"^={20,}\s*$", text, flags=re.M):
        body = block.strip()
        if not _TEST_BLOCK_RE.match(body):
            continue
        lines = [ln for ln in body.splitlines() if not re.fullmatch(r"-{20,}\s*", ln)]
        lines = lines[:1] + lines[1:][-11:]
        out.append("\n".join(lines).split("\n\nRan ", 1)[0].strip())
    summary = [ln for ln in text.splitlines() if re.match(r"^(?:Ran \d+ tests?|FAILED \()", ln)]
    joined = "\n\n".join(out + ["\n".join(summary)]).strip()
    return joined if len(joined) <= _TEST_FAILURES_KEEP else joined[:_TEST_FAILURES_KEEP] + "\n… (cut)"


def _format_fail(stderr: str, exit_code: int, stdout: str = "") -> str:
    """§17.3660 — a run that ended itself (`sys.exit(1)` after printing why, no traceback) is reported by what it
    printed. Live (job 62bcf026 T9, 2026-12-26): the harness's consistency check printed "CONSISTENCY CHECK FAILED --
    refusing to run. Q3: key eliminated, Q17: key eliminated" on stdout and exited 1; the refusal kept stderr alone,
    which was empty, so the step was told "exit 1" and nothing else, and its next two attempts returned the draft
    unchanged."""
    tail = _test_failures(stderr) or "\n".join((stderr or "").strip().splitlines()[-15:])
    if "Traceback (most recent call last)" in (stderr or ""):
        return (
            "§17.434 sandbox execution gate: the generated code does not run — "
            f"executing the module raised a runtime error (exit {exit_code}). Fix it "
            "so the module imports/executes cleanly:\n\n" + tail
        )
    out = "\n".join((stdout or "").strip().splitlines()[-25:])
    said = (f"Its last lines of output:\n\n{out}" if out else "It printed nothing on standard output.") + (
        f"\n\nIts error output:\n\n{tail}" if tail else "")
    return (
        "§17.434 sandbox execution gate: the generated code does not run — "
        f"running the module (`python solution.py`, no arguments) ended with exit {exit_code} and no traceback: "
        "the program stopped itself. Read why from what it printed, and fix that. " + said
    )


async def codegen_exec_smoke(output: str, *, timeout_s: float = 20.0,
                             siblings: dict[str, str] | None = None) -> ExecCheckResult:
    """Run the node's Python module top-level in the sandbox; classify the result.

    §17.3640 — ``siblings``: the job's other code files (``job_files.sibling_files``), put beside ``solution.py`` so a
    module that imports them runs for real instead of skipping as "sibling module not present"."""
    blocks = python_code_blocks(output)                    # §17.3690 — a bare module too
    if not blocks:
        return ExecCheckResult("skip", "no python block to execute")

    # §17.1777 — a step's module and its tests are separate blocks, each with `from __future__ import annotations`;
    # joined, the second one lands mid-file and Python refuses the whole thing (live, job f00ea97f T18, twice). The
    # joined file carries each __future__ import once, at the top.
    futures = sorted({ln.strip() for b in blocks for ln in b.splitlines() if ln.strip().startswith("from __future__ import")})
    bodies = ["\n".join(ln for ln in b.splitlines() if not ln.strip().startswith("from __future__ import")) for b in blocks]
    src = "\n".join(futures) + ("\n\n" if futures else "") + "\n\n".join(bodies)
    res = await run_code(
        {**(siblings or {}), "solution.py": src},
        ["python", "solution.py"],
        timeout_s=timeout_s,
        cpu_seconds=int(timeout_s) + 5,
        mem_mb=512,
    )

    if res.error is not None:
        # disabled / unreachable / bad shape — never a code defect.
        return ExecCheckResult("skip", f"sandbox unavailable: {res.error}")
    if res.timed_out:
        return ExecCheckResult("skip", "execution timed out (ambiguous — not treated as a failure)")
    if res.ok:
        return ExecCheckResult("pass", "module executed cleanly", _printed(getattr(res, "stdout", "") or ""))

    stderr = res.stderr or ""
    if _import_miss(stderr):
        return ExecCheckResult("skip", "unresolved import — sibling module not present in the sandbox")
    if _is_cli_args_required(stderr, res.exit_code):
        return ExecCheckResult("skip", "CLI entry-point requires arguments — can't run standalone in the sandbox")
    return ExecCheckResult("fail", _format_fail(stderr, res.exit_code, res.stdout or ""))


_PRODUCER_FAILED = 97


#: §17.3810 — the writer ran cleanly and wrote no such file: nothing to read it from, not the reader's fault
_NOT_WRITTEN = 98


def _reader_driver(producer: str, funcs: list[str], data: str = "") -> str:
    calls = "\n".join(f"print('calling {f}()', flush=True)\n_r = solution.{f}()" for f in funcs)
    return (
        "import runpy, sys, traceback\n"
        "try:\n"
        f"    runpy.run_path({producer!r}, run_name='__main__')\n"
        "except SystemExit as e:\n"
        f"    if e.code not in (0, None):\n        sys.exit({_PRODUCER_FAILED})\n"
        "except BaseException:\n"
        f"    traceback.print_exc()\n    sys.exit({_PRODUCER_FAILED})\n"
        + (f"import os\nif not os.path.exists({data!r}):\n    sys.exit({_NOT_WRITTEN})\n" if data else "")
        + "import solution\n" + calls + "\n"
    )


async def reader_smoke(output: str, siblings: dict[str, str], producer: str, data: str, funcs: list[str], *,
                       timeout_s: float = 40.0) -> ExecCheckResult:
    """§17.3770 — run the sibling that writes ``data`` (``python producer``), then call the step's own functions that
    read it, on what it wrote. A producer that fails or times out, or a sandbox that is off, is a skip."""
    blocks = python_code_blocks(output)
    if not blocks:
        return ExecCheckResult("skip", "no python block to execute")
    futures = sorted({ln.strip() for b in blocks for ln in b.splitlines() if ln.strip().startswith("from __future__ import")})
    bodies = ["\n".join(ln for ln in b.splitlines() if not ln.strip().startswith("from __future__ import")) for b in blocks]
    src = "\n".join(futures) + ("\n\n" if futures else "") + "\n\n".join(bodies)
    res = await run_code(
        {**siblings, "solution.py": src, "_reader_check.py": _reader_driver(producer, funcs, data)},
        ["python", "_reader_check.py"],
        timeout_s=timeout_s,
        cpu_seconds=int(timeout_s) + 5,
        mem_mb=512,
    )
    if res.error is not None:
        return ExecCheckResult("skip", f"sandbox unavailable: {res.error}")
    if res.timed_out:
        return ExecCheckResult("skip", "reader run timed out (ambiguous — not treated as a failure)")
    if res.ok:
        return ExecCheckResult("pass", f"read {data} as {producer} wrote it: {', '.join(f + '()' for f in funcs)} ran cleanly",
                               _printed(res.stdout or ""))
    if res.exit_code == _NOT_WRITTEN:
        logger.warning("reader_smoke_not_written producer=%s data=%s", producer, data)
        return ExecCheckResult("skip", f"{producer} ran and wrote no {data}")
    if res.exit_code == _PRODUCER_FAILED or _import_miss(res.stderr or ""):
        return ExecCheckResult("skip", f"{producer} did not write {data} in the sandbox")
    tail = "\n".join((res.stderr or "").strip().splitlines()[-15:])
    called = [ln[len("calling "):] for ln in (res.stdout or "").splitlines() if ln.startswith("calling ")]
    return ExecCheckResult("fail", (
        f"§17.3770 sandbox execution gate: this step reads `{data}`, which `{producer}` writes. The engine ran "
        f"`{producer}` so the file exists as it really is, then called "
        f"`{called[-1] if called else funcs[0]}` from this step's code, and it raised on that file:\n\n{tail}\n\n"
        f"Read `{data}` the way `{producer}` writes it -- its interface above says what each field and each list "
        f"item holds."))
