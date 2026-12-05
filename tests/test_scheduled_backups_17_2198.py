"""§17.2198 — backups are scheduled, recorded, copied off the disk when asked, taken before a deploy, and their
age is an alert.

Live 2026-12-05: the newest full backup was 99 days old (.backups/20260828_224811Z), the Milvus corpus had none
since, every copy sat on the engine's own disk, and nothing said so. The shell scripts are exercised for real
(bash, with `docker` / `rsync` / `systemctl` stand-ins on PATH); the alert runs against the real database.
"""
from __future__ import annotations

import json
import pathlib
import shutil
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.config import settings
from app.observability import thresholds

REPO = pathlib.Path(__file__).resolve().parents[1]


# ── stand-ins ────────────────────────────────────────────────────────────────

_FAKE_DOCKER = r"""#!/bin/bash
# records every call; answers the few shapes the scripts use
echo "$*" >> "$FAKE_LOG"
case "$1" in
  ps) printf '%s\n' ${FAKE_RUNNING:-scaffold-postgres scaffold-orchestrator} ;;
  exec)
    shift; shift   # exec <container>
    case "$*" in
      *pg_dump*) [ -n "${FAKE_PG_FAIL:-}" ] && exit 3; printf 'PGDMP-fake' ;;
      *python*) printf '{"id":1}\n{"id":2}\n{"id":3}\n' ;;
      *"SELECT count(*) FROM information_schema"*) echo 52 ;;
      *"SELECT count(*)"*) echo 7 ;;
      *"INSERT INTO system_flags"*) printf '%s' "$*" > "$FAKE_FLAG_SQL" ;;
    esac ;;
esac
"""

_FAKE_RSYNC = r"""#!/bin/bash
# rsync -a --bwlimit=N SRC DEST/ → cp -a SRC DEST/
echo "$*" >> "$FAKE_LOG"
src="${@: -2:1}"; dest="${@: -1}"
cp -a "$src" "$dest"
"""


def _bin(tmp: pathlib.Path) -> pathlib.Path:
    b = tmp / "bin"
    b.mkdir()
    for name, body in (("docker", _FAKE_DOCKER), ("rsync", _FAKE_RSYNC), ("git", "#!/bin/bash\necho abc1234\n"),
                       ("systemctl", '#!/bin/bash\necho "systemctl $*" >> "$FAKE_LOG"\n')):
        (b / name).write_text(body)
        (b / name).chmod(stat.S_IRWXU)
    return b


def _repo(tmp: pathlib.Path) -> pathlib.Path:
    """A throwaway repo root holding the real scripts (backup.sh writes .backups next to them)."""
    root = tmp / "repo"
    (root / "scripts").mkdir(parents=True)
    for f in ("backup.sh", "backup_prune.sh", "milvus_export.py", "predeploy_dump.sh", "install_backup_timer.sh"):
        shutil.copy(REPO / "scripts" / f, root / "scripts" / f)
    return root


def _run(script: pathlib.Path, tmp: pathlib.Path, *args, **env) -> subprocess.CompletedProcess:
    e = {"PATH": f"{tmp / 'bin'}:/usr/bin:/bin", "HOME": str(tmp / "home"), "FAKE_LOG": str(tmp / "calls.log"),
         "FAKE_FLAG_SQL": str(tmp / "flag.sql")} | {k: str(v) for k, v in env.items()}
    (tmp / "home").mkdir(exist_ok=True)
    return subprocess.run(["bash", str(script), *args], cwd=script.parents[1], env=e, capture_output=True,
                          text=True, timeout=60)


# ── backup.sh: the record and the off-disk copy ─────────────────────────────

def _flag_json(tmp: pathlib.Path) -> dict:
    sql = (tmp / "flag.sql").read_text()
    return json.loads(sql.split("VALUES ('last_backup', '", 1)[1].split("'::jsonb", 1)[0])


def test_a_backup_records_itself_for_the_engine(tmp_path):
    _bin(tmp_path)
    root = _repo(tmp_path)
    r = _run(root / "scripts" / "backup.sh", tmp_path)
    assert r.returncode == 0, r.stderr
    flag = _flag_json(tmp_path)
    assert flag["milvus_entities"] == 3 and flag["public_tables"] == 52 and flag["pg_bytes"] > 0
    assert (root / ".backups" / flag["dir"] / "manifest.json").exists()
    assert flag["copied_to"] == ""
    datetime.fromisoformat(flag["at"].replace("Z", "+00:00"))


def test_a_backup_is_copied_off_the_disk_when_a_copy_dir_is_named(tmp_path):
    _bin(tmp_path)
    root = _repo(tmp_path)
    copy = tmp_path / "offdisk"
    copy.mkdir()
    r = _run(root / "scripts" / "backup.sh", tmp_path, BACKUP_COPY_DIR=copy)
    assert r.returncode == 0, r.stderr
    flag = _flag_json(tmp_path)
    assert flag["copied_to"] == f"{copy}/{flag['dir']}"
    assert (copy / flag["dir"] / "manifest.json").exists()
    assert "--bwlimit=" in (tmp_path / "calls.log").read_text()


def test_a_copy_dir_that_is_not_there_keeps_the_local_backup_and_says_so(tmp_path):
    _bin(tmp_path)
    root = _repo(tmp_path)
    r = _run(root / "scripts" / "backup.sh", tmp_path, BACKUP_COPY_DIR=tmp_path / "missing")
    assert r.returncode == 0 and "not a writable directory" in r.stderr
    assert _flag_json(tmp_path)["copied_to"] == ""


# ── predeploy_dump.sh: a copy before every build ─────────────────────────────

def test_a_build_dumps_the_database_first_and_keeps_the_newest_five(tmp_path):
    _bin(tmp_path)
    root = _repo(tmp_path)
    pre = root / ".backups" / "predeploy"
    pre.mkdir(parents=True)
    for i in range(6):
        (pre / f"2026010{i}_000000Z_old.dump").write_text("x")
    r = _run(root / "scripts" / "predeploy_dump.sh", tmp_path)
    assert r.returncode == 0, r.stderr
    dumps = sorted(p.name for p in pre.glob("*.dump"))
    assert len(dumps) == 5 and dumps[-1].endswith("_abc1234.dump")
    assert (pre / dumps[-1]).read_text() == "PGDMP-fake"


def test_a_failed_dump_stops_the_build_and_leaves_no_partial_file(tmp_path):
    _bin(tmp_path)
    root = _repo(tmp_path)
    r = _run(root / "scripts" / "predeploy_dump.sh", tmp_path, FAKE_PG_FAIL=1)
    assert r.returncode == 1 and "not deploying" in r.stderr
    assert not list((root / ".backups" / "predeploy").glob("*"))


@pytest.mark.parametrize("env,expect", [({"FAKE_RUNNING": "something-else"}, "not running"),
                                        ({"SKIP_PREDEPLOY_DUMP": "1"}, "skipped")])
def test_no_postgres_or_an_explicit_skip_lets_the_build_go_on(tmp_path, env, expect):
    _bin(tmp_path)
    root = _repo(tmp_path)
    r = _run(root / "scripts" / "predeploy_dump.sh", tmp_path, **env)
    assert r.returncode == 0 and expect in r.stdout


def test_make_build_dumps_before_anything_is_rebuilt():
    mk = (REPO / "Makefile").read_text()
    body = mk.split("\nbuild:", 1)[1].split("\n\n", 1)[0]
    assert body.index("predeploy_dump.sh") < body.index("up -d --build")


# ── install_backup_timer.sh ──────────────────────────────────────────────────

def test_the_timer_runs_the_backup_nightly_and_catches_up(tmp_path):
    _bin(tmp_path)
    root = _repo(tmp_path)
    copy = tmp_path / "offdisk"
    copy.mkdir()
    r = _run(root / "scripts" / "install_backup_timer.sh", tmp_path, "--at", "04:15", "--copy-dir", copy)
    assert r.returncode == 0, r.stderr
    units = tmp_path / "home" / ".config" / "systemd" / "user"
    timer = (units / "scaffold-backup.timer").read_text()
    service = (units / "scaffold-backup.service").read_text()
    assert "OnCalendar=*-*-* 04:15:00" in timer and "Persistent=true" in timer
    assert f"ExecStart=/bin/bash {root}/scripts/backup.sh" in service
    assert f"Environment=BACKUP_COPY_DIR={copy}" in service
    assert "enable --now scaffold-backup.timer" in (tmp_path / "calls.log").read_text()


def test_the_timer_without_a_copy_dir_names_none(tmp_path):
    _bin(tmp_path)
    root = _repo(tmp_path)
    r = _run(root / "scripts" / "install_backup_timer.sh", tmp_path)
    assert r.returncode == 0, r.stderr
    service = (tmp_path / "home" / ".config" / "systemd" / "user" / "scaffold-backup.service").read_text()
    assert "BACKUP_COPY_DIR" not in service


@pytest.mark.parametrize("args", [("--at", "3am"), ("--copy-dir", "/nonexistent/dir")])
def test_the_timer_refuses_bad_arguments(tmp_path, args):
    _bin(tmp_path)
    root = _repo(tmp_path)
    assert _run(root / "scripts" / "install_backup_timer.sh", tmp_path, *args).returncode == 2


# ── the engine: backup.stale ─────────────────────────────────────────────────

async def _set_flag(value):
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM system_flags WHERE key = 'last_backup'"))
        if value is not None:
            await db.execute(text("INSERT INTO system_flags (key, value) VALUES ('last_backup', CAST(:v AS jsonb))"),
                             {"v": json.dumps(value)})
        await db.commit()


async def _check(**kw):
    from app.database import async_session
    summary = {"fired": []}
    emit = AsyncMock(return_value={"emitted": True})
    with patch.object(thresholds._alerts, "emit", emit):
        async with async_session() as db:
            out = await thresholds._check_backup_age(db=db, summary=summary, **kw)
    return out, emit, summary


@pytest.mark.parametrize("age_h,fires", [(None, True), (50, True), (10, False)])
async def test_an_old_or_missing_backup_is_an_alert(monkeypatch, age_h, fires):
    monkeypatch.setattr(settings, "alert_backup_max_age_hours", 36)
    now = datetime.now(timezone.utc)
    await _set_flag(None if age_h is None else
                    {"at": (now - timedelta(hours=age_h)).strftime("%Y-%m-%dT%H:%M:%SZ"), "copied_to": ""})
    try:
        out, emit, summary = await _check(now=now)
        assert bool(emit.await_count) is fires
        if fires:
            kw = emit.await_args.kwargs
            assert kw["kind"] == "backup.stale" and kw["dedup_key"] == "backup.stale"
            assert ("No backup has been recorded" in kw["message"]) is (age_h is None)
            assert summary["fired"][0][0] == "backup.stale"
        else:
            assert out["age_hours"] == pytest.approx(10, abs=0.1)
    finally:
        await _set_flag(None)


async def test_the_alert_is_off_at_zero_and_silent_on_a_value_it_cannot_read(monkeypatch):
    monkeypatch.setattr(settings, "alert_backup_max_age_hours", 0)
    out, emit, _ = await _check()
    assert out is None and not emit.await_count
    monkeypatch.setattr(settings, "alert_backup_max_age_hours", 36)
    await _set_flag({"at": "yesterday-ish"})
    try:
        out, emit, _ = await _check()
        assert out is None and not emit.await_count
    finally:
        await _set_flag(None)


async def test_evaluate_thresholds_reports_the_backup(monkeypatch):
    from app.database import async_session
    monkeypatch.setattr(settings, "alert_backup_max_age_hours", 36)
    await _set_flag({"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "copied_to": "/mnt/x/1"})
    try:
        with patch.object(thresholds._alerts, "emit", AsyncMock(return_value={})):
            async with async_session() as db:
                summary = await thresholds.evaluate_thresholds(db)
        assert summary["backup"]["copied_to"] == "/mnt/x/1" and summary["backup"]["age_hours"] < 1
    finally:
        await _set_flag(None)
