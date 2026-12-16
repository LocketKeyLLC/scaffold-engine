"""§17.3100 / §17.3101 — the milvus-standalone service runs Milvus 2.6 with the settings the 2026-12-16 rehearsal
proved durable (boot, graceful restart, `docker rm -f` + recreate, `compose down`/`up`), on a NEW volume, with the
2.5 volume kept for rollback. Every value is read from docker-compose.yml, so a change there is what these tests see.
"""
from __future__ import annotations

import ast
import pathlib
import re

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
SVC = COMPOSE["services"]["milvus-standalone"]
ENV = dict(e.split("=", 1) for e in SVC["environment"])
MOUNTS = [m.split(":") for m in SVC["volumes"]]


#: milvus-config/ is not mounted into the docker test lane; these run on the host in `make ci-tier-0`.
needs_config = pytest.mark.skipif(not (ROOT / "milvus-config").is_dir(),
                                  reason="host-only: needs milvus-config/ — runs in `make ci-tier-0`")


def _data_mount() -> tuple[str, str]:
    """(compose volume key, mount target) of the service's one named volume."""
    named = [(m[0], m[1]) for m in MOUNTS if not m[0].startswith(("./", "/"))]
    assert len(named) == 1, named
    return named[0]


def _under(path: str, root: str) -> bool:
    return pathlib.PurePosixPath(path).is_relative_to(pathlib.PurePosixPath(root))


def test_the_image_is_milvus_2_6_pinned_by_digest():
    assert re.fullmatch(r"milvusdb/milvus:v2\.6\.\d+@sha256:[0-9a-f]{64}", SVC["image"]), SVC["image"]


def test_2_6_standalone_settings():
    # without DEPLOY_MODE=STANDALONE 2.6 refuses embedded etcd ("can not be used under distributed mode")
    assert ENV["DEPLOY_MODE"] == "STANDALONE"
    assert ENV["ETCD_USE_EMBED"] == "true" and ENV["COMMON_STORAGETYPE"] == "local"


def test_etcd_and_the_scalar_indexes_live_on_the_volume():
    """§17.855: etcd on the volume. §17.3101: the working directory too — 2.6.28 writes the scalar index files
    relative to it, and on the image's /milvus they vanished with the container."""
    key, target = _data_mount()
    assert _under(ENV["ETCD_DATA_DIR"], target), (ENV["ETCD_DATA_DIR"], target)
    assert _under(SVC["working_dir"], target), (SVC["working_dir"], target)
    # Milvus finds its config relative to the working directory unless MILVUSCONF names it
    assert ENV["MILVUSCONF"].rstrip("/") == "/milvus/configs"


@needs_config
def test_every_milvus_config_file_named_is_mounted_from_the_repo():
    binds = {m[1]: m[0] for m in MOUNTS if m[0].startswith("./")}
    assert binds.get(ENV["ETCD_CONFIG_PATH"]) == "./milvus-config/embedEtcd.yaml"
    assert binds.get("/milvus/configs/user.yaml") == "./milvus-config/user.yaml"
    for src in binds.values():
        assert (ROOT / src).is_file() and (ROOT / src).stat().st_size > 0, src
    # every bind sits under the config dir MILVUSCONF names
    assert all(_under(t, ENV["MILVUSCONF"]) for t in binds)


@needs_config
def test_the_etcd_dir_is_set_in_one_place():
    """ETCD_DATA_DIR in compose is the one answer; user.yaml must not carry a second one."""
    overlay = yaml.safe_load((ROOT / "milvus-config/user.yaml").read_text()) or {}
    assert "etcd" not in overlay, overlay


def test_2_6_has_its_own_volume_and_2_5_is_kept_unmounted_for_rollback():
    key, _ = _data_mount()
    vols = COMPOSE["volumes"]
    assert key == "milvus-data-v3" and vols[key] == {"external": True, "name": "milvus-data-v3"}
    assert vols["milvus-data-v2"] == {"external": True, "name": "milvus-data-v2"}
    for name, svc in COMPOSE["services"].items():
        for m in svc.get("volumes", []):
            src = m.split(":")[0] if isinstance(m, str) else m.get("source")
            assert src != "milvus-data-v2", f"{name} still mounts the 2.5 volume"


def test_the_setup_scripts_create_and_check_the_volume_compose_mounts():
    key, _ = _data_mount()
    name = COMPOSE["volumes"][key]["name"]
    assert f'ensure_volume "{name}"' in (ROOT / "scripts/bootstrap.sh").read_text()
    assert re.search(rf"local vols=\([^)]*\b{name}\b", (ROOT / "scripts/install.sh").read_text())
    assert re.search(rf"for vol in [^;]*\b{name}\b", (ROOT / "scripts/doctor.sh").read_text())


def test_every_toon_v2_collection_is_created_by_the_one_helper():
    """§17.3100 — a script that builds its own create_collection call can drift from the engine's schema, indexes,
    partition count or isolation. Only milvus_utils.create_toon_v2_collection calls create_collection."""
    offenders = []
    for base in ("app", "scripts"):
        for p in sorted((ROOT / base).rglob("*.py")):
            tree = ast.parse(p.read_text(), str(p))
            owner: dict[int, str] = {}
            for fn in ast.walk(tree):                     # breadth-first: an inner function overwrites its outer one
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for node in ast.walk(fn):
                        owner[id(node)] = fn.name
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "create_collection"):
                    offenders.append(f"{p.relative_to(ROOT)}:{node.lineno} in {owner.get(id(node), '<module>')}")
    allowed = {o for o in offenders if o.startswith("app/utils/milvus_utils.py:") and o.endswith(
        "in create_toon_v2_collection")}
    assert allowed, "the helper itself must call create_collection"
    assert set(offenders) == allowed, sorted(set(offenders) - allowed)
