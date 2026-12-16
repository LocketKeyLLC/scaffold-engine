"""§17.2246 / §17.2247 / §17.2249 — alerts say when they reach nobody; disk and Docker volumes alert; the
Tier 2 / golden evals run nightly on this machine and their outcome alerts.

Live 2026-12-06: ALERT_WEBHOOK_URL and ALERT_FILE_PATH were unset (alerts went to system_alerts, which no UI reads,
and the log); nothing watched free disk or the 27.9 GB Phoenix volume; the Goldens workflow had reported "NOT RUN"
every night and Tier 2 was gated off. The shell scripts run for real with `docker` / `make` / `curl` / `systemctl`
stand-ins on PATH; the threshold checks run against the test database.
"""
from __future__ import annotations

import json
import logging
import pathlib
import shutil
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.auth import require_api_key
from app.config import settings
from app.observability import alerts, thresholds

REPO = pathlib.Path(__file__).resolve().parents[1]
_WEBHOOK = "https://ntfy.lan.invalid/topic-s3cr3t-path"
_KEY = {"X-API-Key": settings.scaffold_api_key.get_secret_value()}  # §17.2940 — /health detail is for keyed callers


# ── §17.2246 — where alerts go ──────────────────────────────────────────────

@pytest.mark.parametrize("webhook, file_path, db, reaches, push, stored", [
    ("", "", True, False, [], ["system_alerts", "log"]),
    ("", "/var/log/scaffold/alerts.jsonl", True, False, [], ["system_alerts", "file", "log"]),
    ("", "", False, False, [], ["log"]),
    (_WEBHOOK, "", True, True, ["webhook"], ["system_alerts", "log"]),
])
def test_alert_destinations_say_whether_anyone_is_told(monkeypatch, webhook, file_path, db, reaches, push, stored):
    monkeypatch.setattr(settings, "alert_webhook_url", webhook)
    monkeypatch.setattr(settings, "alert_file_path", file_path)
    monkeypatch.setattr(settings, "alert_db_enabled", db)
    d = alerts.alert_destinations()
    assert d["reaches_someone"] is reaches and d["push"] == push and d["stored"] == stored
    assert "s3cr3t" not in json.dumps(d), "the destination report must never carry the webhook URL"


@pytest.mark.parametrize("webhook, warned", [("", True), (_WEBHOOK, False)])
def test_the_startup_log_says_alerts_reach_nobody(monkeypatch, caplog, webhook, warned):
    monkeypatch.setattr(settings, "alert_webhook_url", webhook)
    log = logging.getLogger("scaffold.test_2246")
    with caplog.at_level(logging.WARNING, logger="scaffold.test_2246"):
        assert alerts.warn_if_no_destination(log) is warned
    lines = [r.getMessage() for r in caplog.records]
    assert any("alerts_have_no_destination" in m and "ALERT_WEBHOOK_URL is unset" in m for m in lines) is warned
    main_src = (REPO / "app" / "main.py").read_text()
    assert "warn_if_no_destination(logger)" in main_src     # the lifespan calls it


@pytest.fixture
def client():
    from app.main import app
    app.dependency_overrides[require_api_key] = lambda: "test"
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(require_api_key, None)


@pytest.mark.parametrize("webhook", ["", _WEBHOOK])
def test_health_carries_the_destination_and_warns_when_there_is_none(client, monkeypatch, webhook):
    monkeypatch.setattr(settings, "alert_webhook_url", webhook)
    resp = client.get("/health", headers=_KEY)
    body = resp.json()
    assert body["checks"]["alerts"]["reaches_someone"] is bool(webhook)
    assert (alerts.NO_DESTINATION_WARNING in body["warnings"]) is (not webhook)
    assert "s3cr3t" not in resp.text, "/health is unauthenticated; a webhook path is its credential"
    from app.native_chat.renderers import health
    shown = health(body)                                    # the operator's "health" in chat
    assert ("alerts have no destination" in shown) is (not webhook)
    assert ("- alerts: no_destination" in shown) is (not webhook) and ("- alerts: pushed" in shown) is bool(webhook)


# ── §17.2247 — disk free ────────────────────────────────────────────────────

_GIB = 1024 ** 3


def _fake_statvfs(table):
    def statvfs(path):
        if path not in table:
            raise FileNotFoundError(path)
        fsid, total_gib, free_gib = table[path]
        return SimpleNamespace(f_fsid=fsid, f_frsize=4096, f_blocks=int(total_gib * _GIB / 4096),
                               f_bavail=int(free_gib * _GIB / 4096))
    return statvfs


def test_measure_disk_reports_each_filesystem_once():
    rows = thresholds.measure_disk(
        ["/", "/var/log/scaffold", "/data", "/gone"],
        statvfs=_fake_statvfs({"/": (1, 225, 59), "/var/log/scaffold": (1, 225, 59), "/data": (2, 100, 4)}),
    )
    assert [r["path"] for r in rows] == ["/", "/data"]          # "/var/log/scaffold" is the same fs; "/gone" skipped
    assert rows[0]["free_gb"] == pytest.approx(59, abs=0.1) and rows[1]["free_pct"] == pytest.approx(4.0, abs=0.1)


async def test_low_disk_fires_per_filesystem_and_a_healthy_one_does_not(monkeypatch):
    monkeypatch.setattr(settings, "alert_disk_paths", ["/", "/data", "/scratch"])
    monkeypatch.setattr(settings, "alert_disk_free_min_gb", 20.0)
    monkeypatch.setattr(settings, "alert_disk_free_min_pct", 10.0)
    fake = _fake_statvfs({"/": (1, 225, 59), "/data": (2, 100, 4), "/scratch": (3, 1000, 50)})
    emit = AsyncMock(return_value={"emitted": True})
    summary = {"fired": []}
    with patch.object(thresholds._alerts, "emit", emit):
        out = await thresholds._check_disk_free(db=None, summary=summary, statvfs=fake)
    assert out["low"] == ["/data", "/scratch"]                 # 4 GB / 4 % ; 50 GB but 5 %
    kinds = [c.kwargs["kind"] for c in emit.await_args_list]
    assert kinds == ["disk.free_low", "disk.free_low"]
    first, second = (c.kwargs for c in emit.await_args_list)
    assert first["severity"] == "critical" and "4.0 GB free" in first["message"]
    assert second["severity"] == "warning" and "5.0% free < 10%" in second["message"]
    assert first["dedup_key"] != second["dedup_key"]


async def test_the_disk_alert_is_off_at_zero(monkeypatch):
    monkeypatch.setattr(settings, "alert_disk_free_min_gb", 0.0)
    monkeypatch.setattr(settings, "alert_disk_free_min_pct", 0.0)
    assert await thresholds._check_disk_free(db=None, summary={"fired": []}) is None


# ── §17.2247 — Docker volume sizes (recorded on the host) ───────────────────

async def _set_flag(key, value):
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM system_flags WHERE key = :k"), {"k": key})
        if value is not None:
            await db.execute(text("INSERT INTO system_flags (key, value) VALUES (:k, CAST(:v AS jsonb))"),
                             {"k": key, "v": json.dumps(value)})
        await db.commit()


async def _run_check(fn, **kw):
    from app.database import async_session
    summary = {"fired": []}
    emit = AsyncMock(return_value={"emitted": True})
    with patch.object(thresholds._alerts, "emit", emit):
        async with async_session() as db:
            out = await fn(db=db, summary=summary, **kw)
    return out, emit, summary


async def test_a_volume_over_its_limit_alerts_by_name(monkeypatch):
    monkeypatch.setattr(settings, "alert_volume_max_gb", 40.0)
    monkeypatch.setattr(settings, "alert_volume_max_gb_by_name", {"open-webui": 3.0, "milvus-data-v2": 0.0})
    now = datetime.now(timezone.utc)
    await _set_flag("volume_usage", {"at": (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"), "volumes": {
        "scaffold-engine_phoenix-data": 45_000_000_000, "scaffold-postgres-data": 670_700_000,
        "open-webui": 3_986_000_000, "milvus-data-v2": 99_000_000_000, "junk": "n/a"}})
    try:
        out, emit, summary = await _run_check(thresholds._check_volume_sizes, now=now)
        assert out["large"] == ["open-webui", "scaffold-engine_phoenix-data"]   # milvus: limit 0 = not watched
        assert out["age_hours"] == pytest.approx(2, abs=0.1)
        msgs = {c.kwargs["payload"]["volume"]: c.kwargs for c in emit.await_args_list}
        assert msgs["scaffold-engine_phoenix-data"]["kind"] == "disk.volume_large"
        assert "45.0 GB (limit 40 GB" in msgs["scaffold-engine_phoenix-data"]["message"]
        assert "phoenix_retention.py" in msgs["scaffold-engine_phoenix-data"]["message"]
        assert [f[0] for f in summary["fired"]] == ["disk.volume_large:open-webui",
                                                     "disk.volume_large:scaffold-engine_phoenix-data"]
    finally:
        await _set_flag("volume_usage", None)


async def test_no_volume_record_is_unmeasured_not_an_alert(monkeypatch):
    monkeypatch.setattr(settings, "alert_volume_max_gb", 40.0)
    await _set_flag("volume_usage", None)
    out, emit, _ = await _run_check(thresholds._check_volume_sizes)
    assert out == {"measured_at": None, "large": []} and not emit.await_count


# ── §17.2249 — the nightly record ───────────────────────────────────────────

def _at(now, hours):
    return (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("record, kinds", [
    (None, []),
    ({"ok": True, "failed": [], "hours": 3}, []),
    ({"ok": False, "failed": ["goldens", "retrieval-golden"], "hours": 3}, ["evals.nightly_failed"]),
    ({"ok": True, "failed": [], "hours": 60}, ["evals.nightly_stale"]),
    ({"ok": False, "failed": ["integration-lane"], "hours": 60}, ["evals.nightly_failed", "evals.nightly_stale"]),
])
async def test_the_nightly_record_alerts_on_failure_and_staleness(monkeypatch, record, kinds):
    monkeypatch.setattr(settings, "alert_nightly_evals_max_age_hours", 36)
    now = datetime.now(timezone.utc)
    value = None if record is None else {"at": _at(now, record["hours"]), "ok": record["ok"],
                                         "failed": record["failed"], "log_dir": "/home/x/.cache/scaffold-nightly/1"}
    await _set_flag("last_nightly_evals", value)
    try:
        out, emit, _ = await _run_check(thresholds._check_nightly_evals, now=now)
        assert [c.kwargs["kind"] for c in emit.await_args_list] == kinds
        if record is None:
            assert out == {"last_at": None}
        if "evals.nightly_failed" in kinds:
            msg = emit.await_args_list[0].kwargs["message"]
            assert all(f in msg for f in record["failed"]) and "/home/x/.cache/scaffold-nightly/1" in msg
    finally:
        await _set_flag("last_nightly_evals", None)


async def test_a_failed_nightly_run_alerts_once_not_every_hour(monkeypatch):
    """§17.2277 — the hourly threshold tick re-fired evals.nightly_failed for the SAME run once the 1 h
    cooldown passed (4 identical alerts by mid-afternoon). Real emit + real system_alerts: the first alert
    is backdated 2 h, the run is checked again (suppressed), then a NEW failed run alerts once more."""
    from app.database import async_session
    monkeypatch.setattr(settings, "alert_nightly_evals_max_age_hours", 0)
    monkeypatch.setattr(settings, "alert_webhook_url", "")
    monkeypatch.setattr(settings, "alert_file_path", "")
    monkeypatch.setattr(settings, "alert_cooldown_seconds", 3600)
    now = datetime.now(timezone.utc)
    runs = [_at(now, 30), _at(now, 6)]

    async def check(at):
        await _set_flag("last_nightly_evals", {"at": at, "ok": False, "failed": ["integration-lane"],
                                               "log_dir": "/home/x/.cache/scaffold-nightly/1"})
        async with async_session() as db:
            await thresholds._check_nightly_evals(db=db, summary={"fired": []}, now=now)

    async def rows():
        async with async_session() as db:
            r = await db.execute(text("SELECT dedup_key FROM system_alerts WHERE kind = 'evals.nightly_failed' "
                                      "ORDER BY dedup_key"))
            return [x[0] for x in r]

    async def backdate():
        async with async_session() as db:
            await db.execute(text("UPDATE system_alerts SET created_at = created_at - interval '2 hours' "
                                  "WHERE kind = 'evals.nightly_failed'"))
            await db.commit()

    async with async_session() as db:
        await db.execute(text("DELETE FROM system_alerts WHERE kind = 'evals.nightly_failed'"))
        await db.commit()
    try:
        await check(runs[0])
        assert len(await rows()) == 1
        await backdate()  # the hour passes
        await check(runs[0])  # the same failed run, next hourly tick
        await check(runs[0])
        assert len(await rows()) == 1
        await check(runs[1])  # a NEW failed run alerts
        got = await rows()
        assert len(got) == 2 and len(set(got)) == 2
    finally:
        await _set_flag("last_nightly_evals", None)
        async with async_session() as db:
            await db.execute(text("DELETE FROM system_alerts WHERE kind = 'evals.nightly_failed'"))
            await db.commit()


async def test_evaluate_thresholds_reports_disk_volumes_and_nightly(monkeypatch):
    from app.database import async_session
    with patch.object(thresholds._alerts, "emit", AsyncMock(return_value={})):
        async with async_session() as db:
            summary = await thresholds.evaluate_thresholds(db)
    assert {"disk", "volumes", "nightly_evals"} <= set(summary)
    assert summary["disk"]["filesystems"], "the container's / must be measurable"


# ── the host scripts ────────────────────────────────────────────────────────

_FAKE_DOCKER = r"""#!/bin/bash
echo "docker $*" >> "$FAKE_LOG"
case "$1" in
  system) cat "$FAKE_DF_JSON" ;;
  exec) cat > "$FAKE_STDIN" ;;
esac
"""


def _bin(tmp: pathlib.Path, **extra: str) -> pathlib.Path:
    b = tmp / "bin"
    b.mkdir(exist_ok=True)
    tools = {"docker": _FAKE_DOCKER, "systemctl": '#!/bin/bash\necho "systemctl $*" >> "$FAKE_LOG"\n', **extra}
    for name, body in tools.items():
        (b / name).write_text(body)
        (b / name).chmod(stat.S_IRWXU)
    return b


def _repo(tmp: pathlib.Path, *, guard: bool = True) -> pathlib.Path:
    root = tmp / "repo"
    (root / "scripts").mkdir(parents=True)
    for f in ("record_volume_usage.sh", "nightly_evals.sh", "install_nightly_evals_timer.sh", "scorecard.py"):
        shutil.copy(REPO / "scripts" / f, root / "scripts" / f)
    shutil.copy(REPO / "Makefile", root / "Makefile")
    if guard:
        (root / "tests" / "_corpus_guard_site").mkdir(parents=True)
        shutil.copy(REPO / "tests" / "_corpus_guard_site" / "sitecustomize.py",
                    root / "tests" / "_corpus_guard_site" / "sitecustomize.py")
        shutil.copy(REPO / "tests" / "_live_write_guard.py", root / "tests" / "_live_write_guard.py")
    return root


def _run(script, tmp, *args, **env):
    e = {"PATH": f"{tmp / 'bin'}:/usr/local/bin:/usr/bin:/bin", "HOME": str(tmp / "home"), "FAKE_LOG": str(tmp / "calls.log"),
         "FAKE_STDIN": str(tmp / "stdin.sql"), "TMPDIR": str(tmp)} | {k: str(v) for k, v in env.items()}
    (tmp / "home").mkdir(exist_ok=True)
    return subprocess.run(["bash", str(script), *args], cwd=script.parents[1], env=e, capture_output=True,
                          text=True, timeout=60)


def test_record_volume_usage_parses_docker_sizes_and_records_them_as_a_variable(tmp_path):
    _bin(tmp_path)
    root = _repo(tmp_path)
    df = tmp_path / "df.json"
    df.write_text(json.dumps([
        {"Name": "scaffold-engine_phoenix-data", "Size": "27.89GB"}, {"Name": "scaffold-postgres-data", "Size": "670.7MB"},
        {"Name": "app", "Size": "12.25kB"}, {"Name": "scaffold-engine_searxng-cache", "Size": "0B"},
        {"Name": "x'; DROP TABLE jobs; --", "Size": "1GB"}, {"Name": "odd", "Size": "N/A"}]))
    r = _run(root / "scripts" / "record_volume_usage.sh", tmp_path, "--dry-run", FAKE_DF_JSON=df)
    assert r.returncode == 0, r.stderr
    rec = json.loads(r.stdout)
    assert rec["volumes"] == {"scaffold-engine_phoenix-data": 27_890_000_000, "scaffold-postgres-data": 670_700_000,
                              "app": 12_250, "scaffold-engine_searxng-cache": 0}
    assert "exec" not in (tmp_path / "calls.log").read_text(), "a dry run writes nothing"
    r = _run(root / "scripts" / "record_volume_usage.sh", tmp_path, FAKE_DF_JSON=df)
    assert r.returncode == 0, r.stderr
    call = [ln for ln in (tmp_path / "calls.log").read_text().splitlines() if " exec " in ln][-1]
    assert "-v rec={" in call and "phoenix" in call
    sql = (tmp_path / "stdin.sql").read_text()
    assert ":'rec'::jsonb" in sql and "phoenix" not in sql, "the record is a psql variable, never spliced into SQL"


_FAKE_MAKE = r"""#!/bin/bash
echo "make $*" >> "$FAKE_LOG"
for f in ${FAKE_MAKE_FAIL:-}; do [ "$1" = "$f" ] && { echo "boom in $1"; exit 2; }; done
echo "ok $1"
"""


def _nightly_bin(tmp):
    return _bin(tmp, make=_FAKE_MAKE, curl="#!/bin/bash\nexit ${FAKE_CURL_RC:-0}\n")


def test_nightly_dry_run_prints_the_plan_and_runs_nothing(tmp_path):
    _nightly_bin(tmp_path)
    root = _repo(tmp_path)
    r = _run(root / "scripts" / "nightly_evals.sh", tmp_path, "--dry-run")
    assert r.returncode == 0, r.stderr
    for step in ("make test-integration-lane INTEGRATION_LANE_LOG_DIR=", "make goldens", "make retrieval-golden\n",
                 "make retrieval-golden-v2\n"):
        assert step in r.stdout
    assert not (tmp_path / "calls.log").exists()


def test_nightly_runs_every_step_records_the_outcome_and_fails_when_one_fails(tmp_path):
    _nightly_bin(tmp_path)
    root = _repo(tmp_path)
    logs = tmp_path / "nightly"
    r = _run(root / "scripts" / "nightly_evals.sh", tmp_path, NIGHTLY_LOG_ROOT=logs, FAKE_MAKE_FAIL="goldens")
    assert r.returncode == 1 and "FAILED: goldens" in r.stdout
    calls = (tmp_path / "calls.log").read_text()
    order = [ln.split()[1] for ln in calls.splitlines() if ln.startswith("make ")]
    # a failure does not stop the night; §17.3053 the v2 retrieval set runs after the corpus set
    assert order == ["test-integration-lane", "goldens", "retrieval-golden", "retrieval-golden-v2"]
    (run_dir,) = list(logs.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["ok"] is False and summary["failed"] == ["goldens"]
    assert summary["steps"]["retrieval-golden"]["rc"] == 0 and summary["steps"]["goldens"]["rc"] == 2
    assert "boom in goldens" in (run_dir / "goldens.log").read_text()
    exec_line = [ln for ln in calls.splitlines() if ln.startswith("docker exec")][-1]
    assert '"failed": ["goldens"]' in exec_line and "last_nightly_evals" in (tmp_path / "stdin.sql").read_text()


def test_nightly_passes_clean_and_keeps_only_the_newest_logs(tmp_path):
    _nightly_bin(tmp_path)
    root = _repo(tmp_path)
    logs = tmp_path / "nightly"
    for i in range(5):
        (logs / f"2026010{i}T000000Z").mkdir(parents=True)
    r = _run(root / "scripts" / "nightly_evals.sh", tmp_path, "--no-record", NIGHTLY_LOG_ROOT=logs, NIGHTLY_KEEP=3)
    assert r.returncode == 0 and "nightly evals passed" in r.stdout, r.stdout + r.stderr
    assert len(list(logs.iterdir())) == 3
    assert "docker exec" not in (tmp_path / "calls.log").read_text()


@pytest.mark.parametrize("guard, env, code, why", [
    (False, {}, 3, "write guard"),
    (True, {"NIGHTLY_STEPS": "goldens rm-rf"}, 2, "unknown step"),
    (True, {"FAKE_CURL_RC": "7"}, 5, "stack is not up"),
])
def test_nightly_refuses_without_the_guard_an_unknown_step_or_a_down_stack(tmp_path, guard, env, code, why):
    _nightly_bin(tmp_path)
    root = _repo(tmp_path, guard=guard)
    r = _run(root / "scripts" / "nightly_evals.sh", tmp_path, **env)
    assert r.returncode == code and why in r.stderr
    assert "make " not in ((tmp_path / "calls.log").read_text() if (tmp_path / "calls.log").exists() else "")


def test_the_nightly_timer_unit_runs_the_recorder_then_the_evals(tmp_path):
    _bin(tmp_path)
    root = _repo(tmp_path)
    r = _run(root / "scripts" / "install_nightly_evals_timer.sh", tmp_path, "--print")
    assert r.returncode == 0 and not (tmp_path / "home" / ".config").exists()
    assert f"ExecStartPre=-/bin/bash {root}/scripts/record_volume_usage.sh" in r.stdout
    assert f"ExecStart=/bin/bash {root}/scripts/nightly_evals.sh" in r.stdout
    r = _run(root / "scripts" / "install_nightly_evals_timer.sh", tmp_path, "--at", "05:10")
    assert r.returncode == 0, r.stderr
    timer = (tmp_path / "home" / ".config" / "systemd" / "user" / "scaffold-nightly-evals.timer").read_text()
    assert "OnCalendar=*-*-* 05:10:00" in timer and "Persistent=false" in timer
    assert "enable --now scaffold-nightly-evals.timer" in (tmp_path / "calls.log").read_text()
    assert _run(root / "scripts" / "install_nightly_evals_timer.sh", tmp_path, "--at", "5am").returncode == 2


def _recipe(mk: str, target: str) -> str:
    import re
    return re.search(rf"^{re.escape(target)}:.*\n((?:\t.*\n)+)", mk, re.M).group(1)


def test_every_eval_the_nightly_runs_carries_the_corpus_write_guard():
    mk = (REPO / "Makefile").read_text()
    guard = mk.split("\n_EVAL_GUARD_ENV = ", 1)[1].split("\n", 1)[0]
    assert "SCAFFOLD_CORPUS_WRITE_GUARD=1" in guard and "PYTHONPATH=/code/tests/_corpus_guard_site:" in guard
    assert "REDIS_URL=$(DEAD_REDIS_URL)" in guard
    for target in ("goldens", "retrieval-golden", "retrieval-golden-v2"):
        body = _recipe(mk, target)
        assert body.count("docker run") == 1 and body.count("$(_EVAL_GUARD_ENV)") == 1, target
    assert "$(MAKE) retrieval-golden" in _recipe(mk, "ci-tier-2")
    assert "rm -f /tmp/ci-tier-2/retrieval_report_ci_tier_2.json" in _recipe(mk, "retrieval-golden")
    assert "scripts/nightly_evals.sh" in _recipe(mk, "nightly-evals")


def test_the_v2_retrieval_target_runs_the_corpus_targets_container_on_its_own_set():
    """§17.3053 — retrieval-golden-v2 is retrieval-golden's container (same image, network, user, mounts, guard)
    pointed at golden_set.json with its own report; a flag added to one and not the other fails here."""
    import re
    mk = (REPO / "Makefile").read_text()

    def run_flags(target):
        body = _recipe(mk, target)
        run = body[body.index("docker run"):body.index("python3 scripts/score_retrieval.py")]
        return [ln.strip(" \\\t") for ln in run.splitlines() if ln.strip(" \\\t")]

    corpus, v2 = run_flags("retrieval-golden"), run_flags("retrieval-golden-v2")
    host_tmp = re.compile(r'^-v "?(/tmp/ci-tier-2|\$\(RETRIEVAL_V2_REPORT_DIR\)):/host-tmp"?$')
    assert len(corpus) > 8
    assert [f for f in corpus if not host_tmp.match(f)] == [f for f in v2 if not host_tmp.match(f)]
    assert sum(bool(host_tmp.match(f)) for f in corpus) == sum(bool(host_tmp.match(f)) for f in v2) == 1
    body = _recipe(mk, "retrieval-golden-v2")
    assert "--golden tests/fixtures/golden_set.json" in body and "--output /host-tmp/retrieval_report_v2.json" in body
    assert 'rm -f "$(RETRIEVAL_V2_REPORT_DIR)/retrieval_report_v2.json"' in body
    assert "RETRIEVAL_V2_MIN_COV5" in body and "RETRIEVAL_V2_MIN_MRR" in body
    assert re.search(r"^RETRIEVAL_V2_REPORT_DIR \?= /tmp/ci-tier-2$", mk, re.M)
    nightly = (REPO / "scripts" / "nightly_evals.sh").read_text()
    assert "NIGHTLY_RETRIEVAL_V2_REPORT:-/tmp/ci-tier-2/retrieval_report_v2.json}" in nightly


# §17.3042 — the run keeps what it measured and writes its scorecard (never into the checkout's docs/).
_FAKE_MAKE_WITH_RESULTS = r"""#!/bin/bash
echo "make $*" >> "$FAKE_LOG"
case "$1" in
  goldens)
    mkdir -p .profiles
    for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
      p=true; [ "$i" = 12 ] && p=false
      printf '{"task": "routing", "model": "made-model:cloud", "golden": "g%s", "passed": %s, "resolved_model": "made-model:cloud"}\n' "$i" "$p"
    done > .profiles/ab_routing.jsonl ;;
  retrieval-golden)
    printf 'Queries:              2\nCoverage @5:          50.0%%\n' ;;
  retrieval-golden-v2)
    rep='{"total_queries": 20, "coverage_at_5": 0.8, "coverage_at_10": 0.85, "mean_title_mrr": 0.717, "per_query": []}'
    printf '%s\n' "$rep" > "$FAKE_V2_REPORT" ;;
esac
echo "ok $1"
"""


def test_nightly_keeps_its_results_meta_and_scorecard(tmp_path):
    _bin(tmp_path, make=_FAKE_MAKE_WITH_RESULTS, curl="#!/bin/bash\nexit 0\n")
    root = _repo(tmp_path)
    (root / ".profiles").mkdir()
    (root / ".profiles" / "ab_verifier.jsonl").write_text('{"task": "verifier", "passed": true}\n')  # last night's
    logs = tmp_path / "nightly"
    v2_report = tmp_path / "ci-tier-2" / "retrieval_report_v2.json"
    v2_report.parent.mkdir()
    r = _run(root / "scripts" / "nightly_evals.sh", tmp_path, "--no-record", NIGHTLY_LOG_ROOT=logs,
             NIGHTLY_RETRIEVAL_REPORT=tmp_path / "no-report.json", NIGHTLY_RETRIEVAL_V2_REPORT=v2_report,
             FAKE_V2_REPORT=v2_report)
    assert r.returncode == 0, r.stdout + r.stderr
    (run_dir,) = list(logs.iterdir())
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["commit"] is None   # not a git checkout here
    assert "tests/fixtures/golden_set.json" in meta["datasets"], "the v2 set's dataset is recorded at run start"
    # §17.3053 — the v2 report is kept under the name the scorecard reads, and the card measures the v2 set
    assert json.loads((run_dir / "results" / "retrieval_report_v2.json").read_text())["coverage_at_5"] == 0.8
    assert (run_dir / "results" / "ab_routing.jsonl").is_file()
    assert not (run_dir / "results" / "ab_verifier.jsonl").exists(), "a file the run did not write is not its result"
    card = json.loads((run_dir / "scorecard" / "scorecard.json").read_text())
    s = {x["id"]: x for x in card["suites"]}
    assert s["goldens-routing"]["metrics"][0]["value"] == round(11 / 12, 3)
    assert s["goldens-routing"]["models"]["general"]["id"] == "made-model:cloud"
    assert s["goldens-verifier"]["status"] == "not_measured"
    assert s["retrieval-golden-v2"]["status"] == "measured"
    assert s["retrieval-golden-v2"]["metrics"][0]["value"] == 0.8 and s["retrieval-golden-v2"]["step"]["rc"] == 0
    assert (run_dir / "scorecard" / "SCORECARD.md").is_file() and not (root / "docs").exists()


def test_make_scorecard_generates_then_checks():
    mk = (REPO / "Makefile").read_text()
    body = _recipe(mk, "scorecard")
    assert body.index("scorecard.py generate") < body.index("scorecard.py check")
    assert "scorecard.py check" in _recipe(mk, "scorecard-check")
