"""Uninstall dev-only deps in the runtime image.

Reads requirements-dev.txt, extracts package names (ignoring comments,
markers, version pins, extras), and uninstalls them via pip.
"""
from __future__ import annotations
import re
import subprocess
import sys
from pathlib import Path


def extract_names(req_file: Path) -> list[str]:
    names: list[str] = []
    for raw in req_file.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        name = re.split(r"[<>=!~\[\s;]", line, maxsplit=1)[0].strip()
        if name:
            names.append(name)
    return names


def main() -> int:
    # §17.3334 — the requirements file is named by the caller (the Dockerfile passes it); no predictable /tmp default
    if len(sys.argv) != 2:
        print("usage: _prune_dev_deps.py <requirements-dev.txt>", file=sys.stderr)
        return 2
    names = extract_names(Path(sys.argv[1]))
    if not names:
        return 0
    # this interpreter's own pip (not whichever `pip` is first on PATH); argv list, no shell; the names are the
    # image's own requirements-dev.txt
    return subprocess.call([sys.executable, "-m", "pip", "uninstall", "-y", *names])  # noqa: S603 — see above


if __name__ == "__main__":
    sys.exit(main())
