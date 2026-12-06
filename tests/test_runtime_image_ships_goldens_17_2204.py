"""§17.2204 — the runtime image carries every golden set role→model learning reads.

The first live learning cycle (2026-12-05 22:08) failed 8 of 8 roles with "No such file …
tests/fixtures/*_goldens.json": the runtime stage of the Dockerfile copies no tests/, and
scripts/model_ab.py reads its goldens from there. A static check (ci-tier-0, host pytest, no
container — the test lane does not mount the Dockerfile): every golden file model_ab names is
on disk and matched by a COPY in the runtime stage.
"""
from __future__ import annotations

import fnmatch
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
# Host-only like §17.1998's image test: the container lane (CI unit tests) does not mount the Dockerfile; this runs
# for real in `make ci-tier-0`, which lists it.
pytestmark = pytest.mark.skipif(not (ROOT / "Dockerfile").exists(),
                                reason="host-only static gate — runs in `make ci-tier-0`, not the container lane")


def _runtime_copies() -> list[str]:
    df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    start = df.index(" AS runtime")
    stage = df[start:df.index("\nFROM ", start)]
    return [ln.split()[-2] for ln in stage.splitlines() if ln.startswith("COPY ") and "--from" not in ln]


def _goldens_model_ab_reads() -> set[str]:
    src = (ROOT / "scripts" / "model_ab.py").read_text(encoding="utf-8")
    assert '_FIXTURES = Path(__file__).resolve().parent.parent / "tests/fixtures"' in src, \
        "model_ab's golden location changed — update this test"
    names = set(re.findall(r'_FIXTURES\s*/\s*"([^"]+\.json)"', src))
    assert len(names) >= 4, names
    return {f"tests/fixtures/{n}" for n in names}


def _shipped(path: str, copies: list[str]) -> bool:
    for src in copies:
        if src.endswith("/") and path.startswith(src):
            return True
        if fnmatch.fnmatch(path, src):
            return True
    return False


def test_every_golden_set_is_in_the_runtime_image():
    copies = _runtime_copies()
    for path in sorted(_goldens_model_ab_reads()):
        assert (ROOT / path).exists(), path
        assert _shipped(path, copies), f"{path} is not copied into the runtime image"


def test_the_check_sees_a_missing_copy():
    """The matcher itself: without the goldens COPY, the codegen set is not shipped."""
    copies = [c for c in _runtime_copies() if "_goldens.json" not in c]
    assert not _shipped("tests/fixtures/codegen_goldens.json", copies)
    assert _shipped("tests/labs/x.py", copies)


# §17.2205 — the goldens shipped, the code that scores them did not: the next live cycle (2026-12-06 12:08) failed
# model_coder on "No module named 'tests._codegen_golden_checks'" (scripts/model_ab.py imported it at call time; the
# dev image carries all of tests/, which hid it). The checker moved to app/modules/codegen_golden_checks.py; this
# reads every module the runtime stage ships and refuses an import of anything under tests/ the stage does not ship.

def _imports_of_tests(tree) -> list[str]:
    import ast
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names if a.name == "tests" or a.name.startswith("tests.")]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module \
                and (node.module == "tests" or node.module.startswith("tests.")):
            out += [f"{node.module}.{a.name}" for a in node.names]
    return out


def _module_shipped(mod: str, copies: list[str]) -> bool:
    """``tests.labs.x.y`` is shipped when some prefix of it is a shipped .py file or package directory."""
    parts = mod.split(".")
    for i in range(len(parts), 1, -1):
        base = "/".join(parts[:i])
        for cand in (f"{base}.py", f"{base}/__init__.py", f"{base}/"):
            if (ROOT / cand.rstrip("/")).exists() and _shipped(cand, copies):
                return True
    return False


def _unshipped_test_imports(copies: list[str]) -> list[str]:
    import ast
    bad = []
    for py in sorted(ROOT.rglob("*.py")):
        rel = py.relative_to(ROOT).as_posix()
        if rel.startswith((".", "internal/")) or "/." in rel or not _shipped(rel, copies):
            continue
        for mod in _imports_of_tests(ast.parse(py.read_text(encoding="utf-8"), rel)):
            if not _module_shipped(mod, copies):
                bad.append(f"{rel}: {mod}")
    return bad


def test_shipped_code_imports_nothing_the_image_lacks_from_tests():
    copies = _runtime_copies()
    assert _shipped("scripts/model_ab.py", copies) and _shipped("app/modules/codegen_golden_checks.py", copies)
    assert _unshipped_test_imports(copies) == []


def test_the_import_check_sees_an_unshipped_module():
    import ast
    copies = _runtime_copies()
    tree = ast.parse("def f():\n    from tests._codegen_golden_checks import check_golden\n")
    assert [m for m in _imports_of_tests(tree) if not _module_shipped(m, copies)] \
        == ["tests._codegen_golden_checks.check_golden"]
    assert _module_shipped("tests.labs", copies) or not (ROOT / "tests/labs").exists()
