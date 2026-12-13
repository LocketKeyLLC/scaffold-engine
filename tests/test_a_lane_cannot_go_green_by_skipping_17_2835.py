"""§17.2835 — under SCAFFOLD_CI=1 a skip for a repo file missing from the lane fails the run."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests import _lane_skips


@pytest.mark.parametrize("reason,counts", [
    ("docker/ is not mounted in this lane", True),
    ("docker/ is not in this image", True),
    ("Dockerfile not available inside container", True),
    ("requirements.txt not available inside the container lane", True),
    ("pyrightconfig.json is not in this image (CI's checkout has it)", True),
    ("host-only static gate — .github not mounted", False),
    ("host-only: OVERVIEW.md is not mounted into the container lane", False),
    ("needs root", False),
    ("needs docker to run Node 20", False),
])
def test_only_a_missing_repo_file_counts(reason, counts):
    assert _lane_skips.is_missing_file_skip(reason) is counts


def test_the_reason_is_read_from_a_real_skip_report_shape():
    # pytest's skipped TestReport.longrepr is (path, lineno, "Skipped: <reason>")
    rep = SimpleNamespace(longrepr=("tests/x.py", 3, "Skipped: docker/ is not in this image"), skipped=True)
    assert _lane_skips.is_missing_file_skip(_lane_skips.skip_reason(rep))


def test_it_is_enforced_only_in_ci():
    assert _lane_skips.enforced({"SCAFFOLD_CI": "1"})
    assert not _lane_skips.enforced({})


def test_the_ci_unit_lane_turns_it_on():
    from pathlib import Path

    wf = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "test.yml"
    if not wf.exists():
        pytest.skip("host-only: .github not mounted")
    assert "-e SCAFFOLD_CI=1" in wf.read_text()


def test_the_sandbox_tests_run_in_this_lane():
    """The lanes now mount docker/. Where one does not, this skips with the phrase the CI enforcement fails on."""
    from pathlib import Path

    if not (Path(__file__).resolve().parents[1] / "docker").is_dir():
        pytest.skip("docker/ is not mounted in this lane")
    assert (Path(__file__).resolve().parents[1] / "docker" / "coderunner" / "isolation.py").is_file()
    assert _lane_skips.is_missing_file_skip("docker/ is not mounted in this lane")
