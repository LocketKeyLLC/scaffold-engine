"""§17.3920 — a two-part number that is a measurement, a list item, or a literal in source code is not a release.

Live (algorithm benchmark job 62bcf026, T13 and T16, 2026-12-27): with §17.3900's `0.NN` rule, the steps' reports
still noted "`1.00` (version)" -- from the per-question score list "0.00/0.00/0.00/1.00" -- and T16 "`1.12` (version)"
-- "B = 1.12 km/s" and the harness's `_cand("B", 1.12, "km/s")` carried into the final package. Over the 886 two-part
values in the 1,040 stored step outputs, the rules drop 45 version flags (sizes in GB/GiB/MiB/kB, "Up 15.16
seconds", "56.99 W", the two above), add none, and every dropped one is a measurement.
"""
from __future__ import annotations

from pathlib import Path

from app.modules import assist_evidence as ev

FIX = Path(__file__).parent / "fixtures"
T13 = (FIX / "t13_test_record_2026_12_27.txt").read_text()
T16 = (FIX / "t16_package_excerpts_2026_12_27.txt").read_text()


def _versions(text: str) -> set[str]:
    return {f["value"] for f in ev.extract_specifics(text) if f["kind"] == "version"}


def test_the_live_test_record_and_package_state_no_version():
    assert "0.00/0.00/0.00/1.00" in T13 and "scored D at 1.00" in T13
    assert '_cand("B", 1.12, "km/s")' in T16 and "B = 1.12 km/s" in T16
    assert _versions(T13) == set()
    assert _versions(T16) == set()


def test_measurements_are_not_versions():
    for line in ("transfer: 3.03 GiB received, 31.94 GiB sent",
                 "dist/index.html  17.67 kB │ gzip: 3.70 kB",
                 "Up 15.16 seconds.",
                 "(Prowlarr) | WEBRip-1080p | 7.75 GB | seeders=4",
                 "KV buffer size =    80.00 MiB",
                 "the engine's own template 76, 56.99 W, 125.00 W",
                 "escape speed 11.2 km/s, not 1.12 km/s"):
        assert _versions(line) == set(), line


def test_releases_read_as_before():
    cases = {"Ubuntu 22.04 LTS": {"22.04"}, "Collecting grimp>=3.17 (from import-linter)": {"3.17"},
             "apt purge -y linux-image-6.12-rt-amd64": {"6.12"}, "FROM python:3.12-slim": {"3.12"},
             "Downloading idna-3.20-py3-none-any.whl": {"3.20"}, "upgrade to kernel 6.12 and Node 18.17.1": {"6.12", "18.17.1"},
             "```bash\npip install import-linter==2.15\n```": {"2.15"},       # a shell fence stays prose
             '```python\nCLIENT_VERSION = "2.31.0"\nTHRESHOLD = 1.12\n```': {"2.31.0"}}
    for line, want in cases.items():
        assert _versions(line) == want, (line, _versions(line))
