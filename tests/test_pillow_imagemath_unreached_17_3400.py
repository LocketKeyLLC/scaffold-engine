"""§17.3400 — the pillow advisory CI ignores (CVE-2026-137940, GHSA-rr9w-vmjp-9cg9: ImageMath integer divide and
modulo trap on INT32_MIN / -1, no fixed release) is only safe to ignore while nothing reaches ImageMath.

Two halves: the engine's own code never names it, and no installed package outside PIL imports it (pillow comes in
through pdfplumber, pypdf, pdfminer.six, transformers and huggingface_hub). Either one changing means the ignore in
.github/workflows/ci.yml has to go, and the advisory must be dealt with.
"""
from __future__ import annotations

import pathlib
import sysconfig

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _mentions(base: pathlib.Path, skip: tuple[str, ...] = ()) -> list[str]:
    hits = []
    for p in base.rglob("*.py"):
        rel = p.relative_to(base).as_posix()
        if rel.startswith(skip):
            continue
        try:
            if "ImageMath" in p.read_text(encoding="utf-8", errors="ignore"):
                hits.append(rel)
        except OSError:
            continue
    return hits


def test_the_engine_never_calls_imagemath():
    hits = [h for d in ("app", "pipelines", "scripts", "cli", "sdk", "docker")
            for h in _mentions(ROOT / d) if (ROOT / d).is_dir()]
    assert hits == [], f"the engine now reaches pillow's ImageMath -- the §17.3400 CVE ignore no longer holds: {hits}"


def test_no_installed_package_outside_pil_imports_imagemath():
    site = pathlib.Path(sysconfig.get_paths()["purelib"])
    hits = _mentions(site, skip=("PIL/",))
    assert hits == [], f"an installed package now uses pillow's ImageMath -- the §17.3400 CVE ignore no longer holds: {hits}"
