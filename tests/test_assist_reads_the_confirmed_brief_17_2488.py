"""§17.2488 — every assist reader grounds on the brief AS CONFIRMED
(`_post_confirm_brief`, §17.844), never on the stale `jobs.refined_brief`
column that lacks the operator's approval-gate answers. run_step_research,
the project recap, the replan context and add_step read the column directly."""
from __future__ import annotations

import pathlib
import re

MODULES = pathlib.Path(__file__).resolve().parents[1] / "app" / "modules"
# a whole-brief read of the column; `refined_brief->>'domain'` (one routing field) is not a brief read
_DIRECT = re.compile(r"SELECT\s+refined_brief\s*(?:,|FROM)", re.I)


def _offenders(path: pathlib.Path) -> list[str]:
    src = path.read_text(encoding="utf-8")
    allowed = ""
    if "async def _post_confirm_brief(" in src:
        i = src.index("async def _post_confirm_brief(")
        allowed = src[i:src.index("\ndef ", i)]
    out = []
    for m in _DIRECT.finditer(src):
        if allowed and allowed.find(m.group(0)) >= 0 and src.index(allowed) <= m.start() < src.index(allowed) + len(allowed):
            continue
        out.append(f"{path.name}:{src.count(chr(10), 0, m.start()) + 1}")
    return out


def test_no_assist_reader_selects_the_stale_brief():
    bad = [o for p in sorted(MODULES.glob("assist_*.py")) for o in _offenders(p)]
    assert bad == [], bad


def test_the_check_bites(tmp_path):
    f = tmp_path / "assist_x.py"
    f.write_text('q = "SELECT refined_brief FROM jobs WHERE id = :id"\n'
                 'r = "SELECT refined_brief->>\'domain\' FROM jobs"\n')
    assert _offenders(f) == ["assist_x.py:1"]
