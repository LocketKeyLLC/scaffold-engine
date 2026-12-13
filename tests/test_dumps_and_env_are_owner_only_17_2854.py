"""§17.2854 — database dumps and a freshly generated .env are owner-only from creation.

predeploy_dump.sh / backup.sh wrote pg dumps under the ambient umask (-rw-rw-r-- on this host, 0002), and
bootstrap.sh wrote .env with a heredoc and only then chmod-ed it. §17.2180 had fixed the same shape in
sync_api_key.sh only.
"""
from __future__ import annotations

import os
import pathlib
import shutil
import stat
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _exe(path: pathlib.Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_a_predeploy_dump_is_owner_only_under_a_loose_umask(tmp_path):
    repo, b = tmp_path / "repo", tmp_path / "bin"
    (repo / "scripts").mkdir(parents=True)
    b.mkdir()
    shutil.copy(ROOT / "scripts" / "predeploy_dump.sh", repo / "scripts" / "predeploy_dump.sh")
    (repo / ".backups").mkdir(mode=0o775)         # made earlier, under the old umask
    _exe(b / "docker", 'case "$1" in ps) echo scaffold-postgres;; exec) echo DUMPBYTES;; esac\nexit 0\n')
    env = {**os.environ, "PATH": f"{b}:{os.environ['PATH']}"}
    r = subprocess.run(["bash", "-c", "umask 0002; exec bash scripts/predeploy_dump.sh"], cwd=repo, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    dumps = list((repo / ".backups" / "predeploy").glob("*.dump"))
    assert len(dumps) == 1 and dumps[0].read_text() == "DUMPBYTES\n"
    assert stat.S_IMODE(dumps[0].stat().st_mode) == 0o600
    assert stat.S_IMODE((repo / ".backups").stat().st_mode) == 0o700
    assert stat.S_IMODE((repo / ".backups" / "predeploy").stat().st_mode) == 0o700


def test_backup_sets_its_umask_before_any_file_is_written():
    src = (ROOT / "scripts" / "backup.sh").read_text()
    assert src.index("umask 077") < src.index("mkdir -p \"$DEST\"") < src.index("docker exec scaffold-postgres pg_dump")
    assert 'chmod 700 .backups "$DEST"' in src


def test_bootstrap_creates_the_env_file_0600_before_writing_secrets_into_it():
    src = (ROOT / "scripts" / "bootstrap.sh").read_text()
    create = src.index('( umask 077; : > "$ENV_FILE" )')
    assert create < src.index('cat > "$ENV_FILE" <<EOF')
    # a subshell umask: the SearXNG config a container reads keeps its mode
    assert "\numask 077" not in src


def test_doctor_flags_a_readable_dump():
    assert "-perm /077" in (ROOT / "scripts" / "doctor.sh").read_text()
