"""§17.2813 — the CI CLI/SDK suites test the CHECKOUT's code, not the image's.

The CLI imports ``scaffold_client``. The CI "CLI suite" step mounted only
``cli/``, so ``/code/sdk`` was the copy baked into the prebuilt image (main):
a branch that added an SDK name and a CLI test using it failed with
ImportError in CI while passing locally (``make test-cli`` mounts sdk/ through
``_TEST_MOUNTS``). Each client-suite step must mount every source tree it imports.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "test.yml"
MAKEFILE = ROOT / "Makefile"

# suite working dir → the checkout trees its code imports
NEEDS = {"/code/cli": ("cli", "sdk"), "/code/sdk": ("sdk",)}


def _docker_runs(text: str) -> list[str]:
    """Each `docker run ...` command in the workflow, continuation lines joined."""
    joined = re.sub(r"\\\s*\n\s*", " ", text)
    return [line.strip() for line in joined.splitlines() if "docker run" in line]


def test_each_client_suite_step_mounts_what_it_imports():
    runs = _docker_runs(WORKFLOW.read_text(encoding="utf-8"))
    seen = set()
    for cmd in runs:
        for workdir, trees in NEEDS.items():
            if f"-w {workdir} " not in cmd + " ":
                continue
            seen.add(workdir)
            missing = [t for t in trees if f'-v "$PWD/{t}:/code/{t}' not in cmd]
            assert not missing, f"CI step with -w {workdir} does not mount {missing} from the checkout: {cmd}"
    assert seen == set(NEEDS), f"client-suite steps not found in test.yml (scan went blind): {seen}"


def test_make_test_cli_mounts_sdk_too():
    mk = MAKEFILE.read_text(encoding="utf-8")
    mounts = re.search(r"^_TEST_MOUNTS = (.*?)(?:\n\S)", mk, re.S | re.M)
    assert mounts and "/code/sdk" in mounts.group(1) and "/code/cli" in mounts.group(1)
    assert re.search(r"^test-cli:.*\n\t\$\(_TEST_RUN\)", mk, re.M)
