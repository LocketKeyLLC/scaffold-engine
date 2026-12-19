#!/usr/bin/env python3
"""§17.3232 — take the engine's MASTER key out of the Open WebUI pipelines' saved valves (pipelines/<name>/valves.json).

Until §17.3230 the pipelines reached the engine with the master key (SCAFFOLD_API_KEY), and installs saved it as
``api_key`` in all five valves files (``make sync-api-key`` wrote it there). Those files are plain text on disk that
every Open WebUI admin can read through the valves API. The pipelines now collect their own engine-managed key, so a
saved ``api_key`` that equals the master key is only a leak: this blanks it, automatically, on ``make deploy`` (and
``make sync-api-key``), so a standard user has nothing to do.

* Runs on the HOST, where the master key already is (.env), so the key never goes back into the pipelines container.
  The key is read as text from the environment's SCAFFOLD_API_KEY, else every ``SCAFFOLD_API_KEY=`` line of the .env
  file (never sourced), plus SCAFFOLD_PREVIOUS_API_KEY when a rotation passes the old one. Values are compared by
  SHA-256 digest in constant time; no key, digest or fingerprint is ever printed.
* Only a saved key EQUAL to a master key is blanked: a different key the operator typed by hand stays (it is an
  explicit override while Open WebUI is one shared workspace).
* Each file is backed up first (``.backups/pipelines-valves/<UTC time>/<name>.valves.json``, folders 0700, files
  0600), then replaced atomically with its own mode kept.
* ``--check`` changes nothing: one ``PASS``/``FAIL`` line (``make doctor`` and the deploy smoke test read it) and exit
  status 1 when a file still holds the master key.

Usage: pipelines_valves_scrub.py [--repo DIR] [--env-file FILE] [--check]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v


def master_keys(env_file: Path) -> list[str]:
    """Every value the engine's master key may have here (environment first, then each .env line)."""
    keys = [os.environ.get("SCAFFOLD_API_KEY", ""), os.environ.get("SCAFFOLD_PREVIOUS_API_KEY", "")]
    try:
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s.startswith("export "):
                s = s[len("export "):].lstrip()
            if s.startswith("SCAFFOLD_API_KEY="):
                keys.append(_unquote(s.split("=", 1)[1]))
    except OSError:
        pass
    return [k for k in dict.fromkeys(k.strip() for k in keys) if k]


def _digest(v: str) -> bytes:
    return hashlib.sha256(v.encode("utf-8", "surrogateescape")).digest()


def holds_master(saved: object, digests: list[bytes]) -> bool:
    if not isinstance(saved, str) or not saved.strip():
        return False
    d = _digest(saved.strip())
    hit = False
    for want in digests:                      # no early exit: the same work for a hit and a miss
        hit |= hmac.compare_digest(d, want)
    return hit


def valves_files(pipelines_dir: Path) -> list[Path]:
    """Every pipeline's valves.json (the ``_*`` vendor-helper folders hold no pipeline, §17.250)."""
    return sorted(p for p in pipelines_dir.glob("*/valves.json") if not p.parent.name.startswith("_"))


def _load(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def _write_private(path: Path, raw: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(raw)


def scrub(repo: Path, env_file: Path, *, stamp: str | None = None) -> tuple[list[str], list[str]]:
    """Blank every saved api_key equal to a master key. Returns (cleared names, problems)."""
    digests = [_digest(k) for k in master_keys(env_file)]
    if not digests:
        return [], []
    cleared: list[str] = []
    problems: list[str] = []
    backup_root = repo / ".backups" / "pipelines-valves" / (stamp or datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ"))
    for path in valves_files(repo / "pipelines"):
        name = path.parent.name
        data = _load(path)
        if data is None or not holds_master(data.get("api_key"), digests):
            continue
        try:
            raw = path.read_bytes()
            _private_dir(repo / ".backups")
            _private_dir(backup_root.parent)
            _private_dir(backup_root)
            backup = backup_root / f"{name}.valves.json"
            _write_private(backup, raw)
            data["api_key"] = ""
            mode = os.stat(path).st_mode & 0o7777
            fd, tmp = tempfile.mkstemp(prefix=".valves.", suffix=".tmp", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2)
                    fh.write("\n")
                os.chmod(tmp, mode)
                os.replace(tmp, path)
            except BaseException:
                if os.path.exists(tmp):
                    os.unlink(tmp)
                raise
        except OSError as exc:
            problems.append(f"pipelines/{name}/valves.json: {type(exc).__name__}: {exc.strerror or exc}")
            continue
        cleared.append(name)
        print(f"  removed the engine's master key from pipelines/{name}/valves.json "  # noqa: T201
              f"(backup: {backup.relative_to(repo)})")
    return cleared, problems


def check(repo: Path, env_file: Path) -> int:
    digests = [_digest(k) for k in master_keys(env_file)]
    files = valves_files(repo / "pipelines")
    if not digests:
        print("SKIP  pipelines valves: no SCAFFOLD_API_KEY known here (environment or .env) to compare with")  # noqa: T201
        return 0
    bad = [p.parent.name for p in files if holds_master((_load(p) or {}).get("api_key"), digests)]
    if bad:
        print(f"FAIL  pipelines valves: {', '.join(f'pipelines/{n}/valves.json' for n in bad)} still hold the engine's "  # noqa: T201
              "master key (run make deploy: it removes it, keeping a backup)")
        return 1
    print(f"PASS  pipelines valves: none of the {len(files)} valves files holds the engine's master key")  # noqa: T201
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", type=Path, default=REPO)
    ap.add_argument("--env-file", type=Path, default=None)
    ap.add_argument("--check", action="store_true", help="change nothing; PASS/FAIL line, exit 1 on a hit")
    a = ap.parse_args(argv)
    repo = a.repo.resolve()
    env_file = a.env_file or Path(os.environ.get("SCAFFOLD_ENV_FILE") or repo / ".env")
    if a.check:
        return check(repo, env_file)
    cleared, problems = scrub(repo, env_file)
    for p in problems:
        print(f"  could not clear {p}", file=sys.stderr)  # noqa: T201
    if cleared:
        print(f"  pipelines valves: the master key removed from {len(cleared)} file(s)")  # noqa: T201
    return 2 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
