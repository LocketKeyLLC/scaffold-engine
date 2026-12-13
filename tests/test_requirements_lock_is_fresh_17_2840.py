"""§17.2840 — the hash-locked graphs agree with the requirements files, and every install uses them.

requirements*.txt pin direct deps only; the transitive graph floated at every build (orjson arrived through
pymilvus unpinned; the 2026-12-12 image held urllib3 2.8.0 / msgpack 1.2.4, versions no file named). `make lock`
compiles requirements{,-torch,-dev,-ci}.lock with sha256 hashes and the Dockerfile / CI install them with
--require-hashes --no-deps. This gate (ci-tier-0 and the unit lanes; no network) fails when a requirements file
moves without a re-lock — a Dependabot pip bump included — or an install goes back to a bare `-r *.txt`.
"""
from __future__ import annotations

import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
LOCKS = {
    "requirements.lock": ("requirements.txt", "requirements-torch.txt"),
    "requirements-dev.lock": ("requirements-dev.txt", "requirements-torch.txt"),
    "requirements-ci.lock": ("requirements-ci.txt",),
    "requirements-torch.lock": ("requirements-torch.txt",),
}
pytestmark = pytest.mark.skipif(not (ROOT / "requirements.lock").exists(),
                                reason="requirements.lock not mounted in this lane")

_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;#\\]+)", re.M)


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def direct_pins(path: pathlib.Path, seen=None) -> dict[str, str]:
    """name -> version of every `name==ver` line, following `-r other.txt` includes."""
    seen = seen or set()
    if path in seen:
        return {}
    seen.add(path)
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        m = re.match(r"^-r\s+(\S+)", line)
        if m:
            out.update(direct_pins(path.parent / m.group(1), seen))
            continue
        m = _PIN.match(line)
        if m:
            out[_norm(m.group(1))] = m.group(2)
    return out


def locked(path: pathlib.Path) -> dict[str, tuple[str, int]]:
    """name -> (version, number of hashes) for every entry of a uv/pip-compile hashed lock."""
    text = path.read_text()
    out: dict[str, tuple[str, int]] = {}
    for m in re.finditer(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+) \\\n((?:    --hash=sha256:[0-9a-f]{64}(?: \\)?\n)+)",
                         text, re.M):
        out[_norm(m.group(1))] = (m.group(2), m.group(3).count("--hash=sha256:"))
    return out


def _version_matches(want: str, have: str) -> bool:
    return have == want or have.startswith(want + "+")      # torch 2.14.0 → 2.14.0+cpu (the CPU index build)


@pytest.mark.parametrize("lock", sorted(LOCKS))
def test_every_direct_pin_is_locked_at_its_version(lock):
    entries = locked(ROOT / lock)
    assert len(entries) >= 1
    stale = []
    for src in LOCKS[lock]:
        for name, ver in direct_pins(ROOT / src).items():
            got = entries.get(name)
            if got is None or not _version_matches(ver, got[0]):
                stale.append(f"{src}: {name}=={ver} → {lock}: {got[0] if got else 'absent'}")
    assert not stale, "the lock is stale — run `make lock`:\n" + "\n".join(stale)


@pytest.mark.parametrize("lock", sorted(LOCKS))
def test_every_locked_entry_carries_a_hash(lock):
    text = (ROOT / lock).read_text()
    names = re.findall(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==", text, re.M)
    entries = locked(ROOT / lock)
    assert len(names) == len(entries), f"{lock}: an entry has no --hash"
    assert all(n >= 1 for _, n in entries.values())


def test_the_stale_check_bites(tmp_path):
    (tmp_path / "r.txt").write_text("fastapi==9.9.9\n-r s.txt\n")
    (tmp_path / "s.txt").write_text("httpx[http2]==0.29.0  # pinned\n")
    lock = tmp_path / "r.lock"
    lock.write_text("fastapi==0.165.1 \\\n    --hash=sha256:" + "a" * 64 + "\n"
                    "httpx==0.29.0 \\\n    --hash=sha256:" + "b" * 64 + " \\\n    --hash=sha256:" + "c" * 64 + "\n")
    pins, entries = direct_pins(tmp_path / "r.txt"), locked(lock)
    assert pins == {"fastapi": "9.9.9", "httpx": "0.29.0"}
    assert entries == {"fastapi": ("0.165.1", 1), "httpx": ("0.29.0", 2)}
    assert [n for n, v in pins.items() if not _version_matches(v, entries[n][0])] == ["fastapi"]


def test_the_image_and_ci_install_the_locks_with_hashes():
    df = (ROOT / "Dockerfile").read_text()
    installs = re.findall(r"pip install[^\n]*(?:\\\n[^\n]*)*", df)
    reqs = [i for i in installs if " -r " in i]
    assert reqs and all("--require-hashes" in i and ".lock" in i for i in reqs), reqs
    assert not re.search(r"pip install[^\n]*\"(?:torch|setuptools)==", df), "an inline pin outside the lock"
    for wf in ("ci.yml", "retrieval-quality.yml"):
        path = ROOT / ".github" / "workflows" / wf
        if path.exists():
            assert not re.search(r"pip install -r requirements-ci\.txt", path.read_text()), wf
