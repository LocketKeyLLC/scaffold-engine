"""§17.2179b/c, §17.2180, §17.2180c — the ops scripts, run in bash against temp dirs (no docker, no live state).

- backup retention counted partial dirs (no manifest.json): 6 failed runs + 1 good one deleted every good backup;
  a failed run left its partial dir behind.
- restore under `set -e` ended silently after a partial pg_restore, skipping the verification.
- bootstrap-host checked the pre-§17.214 layout (repo + data-root on an external mount, ~/scaffold-engine a symlink).
- sync_api_key rewrote .env / valves.json / ~/.bashrc through a temp file created under the umask: 0600 became 0664.
- `make goldens` / `make test-db` piped the gating command into a filter, so the filter's exit decided.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import re
import shutil
import stat
import subprocess

import pytest

ROOT = pathlib.Path(__file__).parents[1]


def _bin(tmp: pathlib.Path, name: str, body: str) -> None:
    b = tmp / "bin"
    b.mkdir(exist_ok=True)
    f = b / name
    f.write_text("#!/bin/bash\n" + body + "\n")
    f.chmod(f.stat().st_mode | stat.S_IEXEC)


def _env(tmp: pathlib.Path, **kw) -> dict:
    return {**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "TERM": "dumb", **kw}


# ── backup retention ──────────────────────────────────────────────────────────

def _backups(tmp, good: list[str], partial: list[str]) -> pathlib.Path:
    d = tmp / ".backups"
    for ts in good:
        (d / ts).mkdir(parents=True)
        (d / ts / "manifest.json").write_text("{}")
    for ts in partial:
        (d / ts).mkdir(parents=True)
        (d / ts / "pg_scaffold_engine.dump.gz").write_text("")
        old = 1_700_000_000
        os.utime(d / ts, (old, old))
    (d / "eng_partition_pre_x.json").write_text("{}")
    return d


def test_six_failed_runs_and_one_good_one_keep_every_good_backup(tmp_path):
    good = [f"2026120{i}_020000Z" for i in range(1, 8)]                        # 7 good: 01..07
    partial = [f"2026120{i}_030000Z" for i in range(2, 8)]                     # 6 failed runs, newer than most
    d = _backups(tmp_path, good + ["20261208_020000Z"], partial)
    r = subprocess.run(["bash", str(ROOT / "scripts/backup_prune.sh"), str(d), "7", str(d / "20261208_020000Z")],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    left = sorted(p.name for p in d.iterdir())
    # 7 complete backups besides the run in progress: all kept; the 6 dead partial runs removed (the old prune
    # counted them as backups and deleted 01..06)
    assert left == sorted(good + ["20261208_020000Z", "eng_partition_pre_x.json"]), left


def test_retention_prunes_only_complete_backups_beyond_n(tmp_path):
    good = [f"202612{i:02d}_020000Z" for i in range(1, 11)]
    d = _backups(tmp_path, good, [])
    r = subprocess.run(["bash", str(ROOT / "scripts/backup_prune.sh"), str(d), "3"], capture_output=True, text=True)
    assert r.returncode == 0
    assert sorted(p.name for p in d.iterdir() if p.is_dir()) == good[-3:]


def test_a_partial_dir_of_a_run_in_progress_is_spared_and_an_old_one_removed(tmp_path):
    d = _backups(tmp_path, ["20261201_020000Z"], ["20261130_020000Z"])
    (d / "20261202_020000Z").mkdir()                                              # in progress, fresh
    r = subprocess.run(["bash", str(ROOT / "scripts/backup_prune.sh"), str(d), "7", str(d / "20261202_020000Z")],
                       capture_output=True, text=True)
    assert r.returncode == 0 and "removed partial" in r.stdout
    assert sorted(p.name for p in d.iterdir() if p.is_dir()) == ["20261201_020000Z", "20261202_020000Z"]


def test_retention_refuses_zero(tmp_path):
    d = _backups(tmp_path, ["20261201_020000Z"], [])
    assert subprocess.run(["bash", str(ROOT / "scripts/backup_prune.sh"), str(d), "0"]).returncode == 2
    assert (d / "20261201_020000Z").exists()


def _repo_copy(tmp_path) -> pathlib.Path:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    for f in ("backup.sh", "backup_prune.sh", "restore.sh", "milvus_export.py", "milvus_import.py"):
        shutil.copy(ROOT / "scripts" / f, repo / "scripts" / f)
    (repo / ".env").write_text("POSTGRES_USER=scaffold\n")
    return repo


def test_a_failed_backup_leaves_no_partial_dir(tmp_path):
    repo = _repo_copy(tmp_path)
    _bin(tmp_path, "docker", 'case "$1 $2" in "ps --format") printf "scaffold-postgres\\nscaffold-orchestrator\\n";;'
                             ' "exec scaffold-postgres") echo "pg_dump: error: connection failed" >&2; exit 1;;'
                             ' *) exit 0;; esac')
    r = subprocess.run(["bash", str(repo / "scripts/backup.sh")], capture_output=True, text=True, env=_env(tmp_path))
    assert r.returncode != 0
    assert "removed the partial" in r.stderr
    assert not any((repo / ".backups").iterdir())


def test_a_complete_backup_is_kept_and_counted(tmp_path):
    repo = _repo_copy(tmp_path)
    _bin(tmp_path, "docker", 'case "$1 $2" in "ps --format") printf "scaffold-postgres\\nscaffold-orchestrator\\n";;'
                             ' "exec scaffold-postgres") case "$*" in *pg_dump*) echo dump;; *) echo 5;; esac;;'
                             ' "exec scaffold-orchestrator") echo "{}";;'
                             ' *) exit 0;; esac')
    r = subprocess.run(["bash", str(repo / "scripts/backup.sh")], capture_output=True, text=True, env=_env(tmp_path))
    assert r.returncode == 0, r.stderr
    (dest,) = list((repo / ".backups").iterdir())
    assert (dest / "manifest.json").exists() and '"jobs": 5' in (dest / "manifest.json").read_text()


# ── restore ───────────────────────────────────────────────────────────────────

def test_a_failed_pg_restore_is_reported_and_still_verified(tmp_path):
    repo = _repo_copy(tmp_path)
    b = repo / ".backups" / "20261201_020000Z"
    b.mkdir(parents=True)
    for f in ("pg_scaffold_engine.dump.gz", "toon_v2.jsonl.gz"):
        subprocess.run(["bash", "-c", f"echo x | gzip > {b / f}"], check=True)
    (b / "manifest.json").write_text('{"postgres": {"jobs": 5, "dag_nodes": 9}}')
    (repo / ".backups" / "20261202_020000Z").mkdir()                     # a newer run that died: no manifest
    _bin(tmp_path, "docker", 'case "$*" in "ps --format"*) printf "scaffold-postgres\\nscaffold-orchestrator\\n";;'
                             ' *pg_restore*) cat >/dev/null; echo "pg_restore: error: could not execute query" >&2;'
                             ' exit 1;; *python*) cat >/dev/null;; *"FROM jobs"*) echo 5;; *"FROM dag_nodes"*) echo 9;;'
                             ' esac')
    r = subprocess.run(["bash", str(repo / "scripts/restore.sh"), "--yes"], capture_output=True, text=True,
                       env=_env(tmp_path))
    assert "restoring from .backups/20261201_020000Z" in r.stdout                  # the newest COMPLETE one
    assert "POSTGRES RESTORE FAILED" in r.stderr and "pg_restore exit 1" in r.stderr
    assert "verifying against manifest" in r.stdout and "postgres matches manifest" in r.stdout
    assert r.returncode == 1


# ── bootstrap-host ────────────────────────────────────────────────────────────

def _bootstrap(tmp_path, canonical: pathlib.Path, daemon: str) -> subprocess.CompletedProcess:
    dj = tmp_path / "daemon.json"
    dj.write_text(daemon)
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    # ONLY these tools: no docker on PATH, so the ai-network/volume steps just warn and never touch the host
    for tool in ("python3", "readlink", "dirname"):
        if not (b / tool).exists():
            (b / tool).symlink_to(shutil.which(tool))
    env = {"PATH": str(b), "HOME": str(tmp_path), "TERM": "dumb",
           "SCAFFOLD_REPO_PATH": str(canonical), "SCAFFOLD_DAEMON_JSON": str(dj)}
    return subprocess.run(["/bin/bash", str(ROOT / "scripts/bootstrap-host.sh"), "check"], capture_output=True,
                          text=True, env=env)


def test_bootstrap_host_accepts_the_nvme_layout(tmp_path):
    r = _bootstrap(tmp_path, ROOT, "{}")
    out = r.stdout + r.stderr
    assert "is the repo (a real directory)" in out and "sets no other data-root" in out
    assert r.returncode == 0, out


def test_bootstrap_host_flags_the_old_external_mount_layout(tmp_path):
    link = tmp_path / "scaffold-engine"
    link.symlink_to(ROOT)
    r = _bootstrap(tmp_path, link, '{"data-root": "/mnt/old-ssd/docker"}')
    out = r.stdout + r.stderr
    assert r.returncode == 2
    assert "pre-§17.214 layout" in out and "data-root=/mnt/old-ssd/docker" in out


def test_bootstrap_host_no_longer_names_a_personal_mount():
    assert "/mnt/" not in (ROOT / "scripts/bootstrap-host.sh").read_text()


# ── sync_api_key keeps the files' modes ───────────────────────────────────────

def test_sync_api_key_keeps_env_valves_and_bashrc_private(tmp_path):
    from tests.test_sync_api_key import _run_script, _seed_repo
    repo = _seed_repo(tmp_path, env_key="sk-scaffold-old-1234567890")
    for vj in repo.glob("pipelines/*/valves.json"):     # §17.3232 — a saved master key is rewritten (blanked)
        vj.write_text('{"api_key": "sk-scaffold-old-1234567890"}')
    bashrc = tmp_path / ".bashrc"
    bashrc.write_text("export SCAFFOLD_API_KEY=old\n")
    for p in [repo / ".env", bashrc, *repo.glob("pipelines/*/valves.json")]:
        p.chmod(0o600)
    old = os.umask(0o002)
    try:
        _run_script(repo, bashrc, "sk-scaffold-newkey1234567890abcdef12345678")
    finally:
        os.umask(old)
    modes = {str(p.relative_to(tmp_path)): oct(p.stat().st_mode & 0o777)
             for p in [repo / ".env", bashrc, *repo.glob("pipelines/*/valves.json")]}
    assert set(modes.values()) == {"0o600"}, modes
    assert "newkey" in (repo / ".env").read_text()


def test_sync_api_key_creates_a_missing_env_private(tmp_path):
    from tests.test_sync_api_key import _run_script, _seed_repo
    repo = _seed_repo(tmp_path)
    bashrc = tmp_path / ".bashrc"
    bashrc.write_text("")
    old = os.umask(0o002)
    try:
        _run_script(repo, bashrc, "sk-scaffold-newkey1234567890abcdef12345678")
    finally:
        os.umask(old)
    assert oct((repo / ".env").stat().st_mode & 0o777) == "0o600"


# ── Makefile: the gating command's exit decides ───────────────────────────────

def _goldens_payload() -> str:
    mk = (ROOT / "Makefile").read_text()
    m = re.search(r'scaffold-engine:dev sh -c "(python scripts/model_ab\.py.*?)" \|\| exit 1', mk)
    assert m, "goldens recipe not found"
    return m.group(1).replace("$(or $(REPEAT),1)", "1").replace("$$", "$").replace('\\"', '"')


@pytest.mark.parametrize("rc", [0, 3])
def test_goldens_fails_when_model_ab_fails(tmp_path, rc):
    _bin(tmp_path, "python", f'echo \'{{"event": "x"}}\'; echo "result line"; exit {rc}')
    payload = _goldens_payload().replace("/tmp/ab.log", str(tmp_path / "ab.log")).replace("\\$", "$")
    r = subprocess.run(["sh", "-c", payload], capture_output=True, text=True,
                       env=_env(tmp_path, task="routing", model="m"))
    assert r.returncode == rc and "result line" in r.stdout and '"event"' not in r.stdout


def _checker():
    spec = importlib.util.spec_from_file_location("check_pipe_exit", ROOT / "scripts/check_pipe_exit.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


OLD_RECIPES = """goldens:
\t@for task in a b; do \\
\t\tdocker run --rm --network ai-network scaffold-engine:dev sh -c "python scripts/model_ab.py --task $$task 2>&1 | grep -vE '^x' | tail -4" || exit 1; \\
\tdone
test-db:
\t@$(_TEST_RUN) sh -c 'python -m app.migrations && alembic upgrade head' 2>&1 | grep -vE '^\\{"event"' || true
ok-lines:
\t@set -o pipefail; docker run --rm img pytest -q | tail -3
\t@docker inspect x --format '{{.Config.Image}}' | grep -q ':dev$$'
\t@KEY=$$(grep -E '^KEY=' .env | head -1); echo "$$KEY"
\t$(THROWAWAY_DEV) img sh -c 'pytest -q && ls -la /code/.profiles | tail -2'
"""


def test_the_checker_flags_exactly_the_unguarded_gates():
    found = _checker().findings(OLD_RECIPES)
    assert [n for n, _ in found] == [2, 6], found


def test_the_makefile_has_no_unguarded_gate():
    assert _checker().findings((ROOT / "Makefile").read_text()) == []
