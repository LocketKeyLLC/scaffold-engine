"""§17.3110 — PostgreSQL 18 on a NEW volume, the 16 volume kept for rollback, and every Postgres the engine runs (the
live service, the sandbox's scratch database, CI's service container) on the one pinned image. Every value is read
from docker-compose.yml / the workflow, so a change there is what these tests see.
"""
from __future__ import annotations

import pathlib
import re

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
SVC = COMPOSE["services"]["scaffold-postgres"]
IMAGE = SVC["image"]
WORKFLOW = ROOT / ".github/workflows/test.yml"


def _major(image: str) -> int:
    m = re.fullmatch(r"postgres:(\d+)(?:\.\d+)?@sha256:[0-9a-f]{64}", image)
    assert m, f"{image!r} is not postgres:<major>[.<minor>]@sha256:<digest>"
    return int(m.group(1))


def _data_dir_parent(major: int) -> str:
    """Where the image's data lives. From 18 the official image keeps PGDATA in /var/lib/postgresql/<major>/docker,
    declares VOLUME /var/lib/postgresql, and its entrypoint REFUSES to start with anything mounted at the old
    /var/lib/postgresql/data (rehearsal 2026-12-16: "Error: in 18+, these Docker images are configured to store
    database data in a format which is compatible with pg_ctlcluster")."""
    return "/var/lib/postgresql" if major >= 18 else "/var/lib/postgresql/data"


def _named_mounts(svc: dict) -> list[tuple[str, str]]:
    out = []
    for m in svc.get("volumes", []):
        src, dst = m.split(":")[:2]
        if not src.startswith(("./", "/")):
            out.append((src, dst))
    return out


def test_the_live_service_is_postgres_18_pinned_by_digest():
    assert _major(IMAGE) == 18


def test_every_postgres_service_in_compose_runs_the_one_image():
    pg = {name: s["image"] for name, s in COMPOSE["services"].items() if str(s.get("image", "")).startswith("postgres:")}
    assert {"scaffold-postgres", "scaffold-enginetest-db"} <= set(pg), pg
    assert set(pg.values()) == {IMAGE}, pg


@pytest.mark.skipif(not WORKFLOW.exists(), reason="workflow not mounted")
def test_ci_service_container_runs_the_compose_image():
    wf = yaml.safe_load(WORKFLOW.read_text())
    images = [svc["image"] for job in wf["jobs"].values() for svc in (job.get("services") or {}).values()
              if "postgres" in str(svc.get("image", ""))]
    assert images and set(images) == {IMAGE}, images


def test_the_data_volume_mounts_where_the_image_keeps_its_data():
    (key, target), = _named_mounts(SVC)
    assert target == _data_dir_parent(_major(IMAGE)), target
    # the sandbox's scratch database: tmpfs, at the same place
    tmpfs = COMPOSE["services"]["scaffold-enginetest-db"]["tmpfs"]
    assert [t.split(":")[0] for t in tmpfs] == [_data_dir_parent(_major(IMAGE))], tmpfs


def test_18_has_its_own_external_volume_and_16_is_kept_unmounted_for_rollback():
    (key, _), = _named_mounts(SVC)
    vols = COMPOSE["volumes"]
    assert key == "postgres-data-18"
    assert vols[key] == {"external": True, "name": "scaffold-postgres-data-18"}
    assert vols["postgres-data"] == {"external": True, "name": "scaffold-postgres-data"}
    for name, svc in COMPOSE["services"].items():
        for src, _ in _named_mounts(svc):
            assert src != "postgres-data", f"{name} still mounts the PostgreSQL 16 volume"


def test_the_service_keeps_its_uid_init_schema_and_healthcheck():
    assert SVC["user"] == "999:999"   # the image's postgres uid: no root entrypoint, cap_drop ALL holds
    assert "ALL" in SVC["cap_drop"]
    assert any(m.endswith(":/docker-entrypoint-initdb.d/init.sql:ro") for m in SVC["volumes"])
    assert "pg_isready" in " ".join(SVC["healthcheck"]["test"])
    assert SVC["environment"]["POSTGRES_DB"] == "scaffold_engine"


def test_the_setup_scripts_create_and_check_the_volume_compose_mounts():
    (key, _), = _named_mounts(SVC)
    name = COMPOSE["volumes"][key]["name"]
    assert f'ensure_volume "{name}"' in (ROOT / "scripts/bootstrap.sh").read_text()
    assert re.search(rf"local vols=\([^)]*\b{re.escape(name)}(\s|\))", (ROOT / "scripts/install.sh").read_text())
    assert re.search(rf"for vol in [^;]*\b{re.escape(name)}(\s|;)", (ROOT / "scripts/doctor.sh").read_text())
    # and none of them still creates/checks the 16 volume as if it were the live one
    for script in ("bootstrap.sh", "install.sh"):
        text = (ROOT / "scripts" / script).read_text()
        assert not re.search(r'(ensure_volume "|vols=\([^)]*)scaffold-postgres-data(?![-\w])', text), script
