"""§17.3232 — scripts/pipelines_valves_scrub.py takes the engine's master key out of the pipelines' saved valves.

Older installs saved SCAFFOLD_API_KEY as ``api_key`` in all five pipelines/<name>/valves.json (plain files every Open
WebUI admin can read through the valves API). ``make deploy`` / ``make sync-api-key`` run this on the host: a saved key
EQUAL to the master key is blanked (backed up first, 0600 in 0700 folders, the file's own mode kept), a different
hand-typed key stays, and ``--check`` (make doctor, the deploy smoke) fails while one is left. Run against a scratch
repo with the real script; nothing secret is printed.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "pipelines_valves_scrub.py"
MASTER = "sk-scaffold-made-up-master-3232"
OLD = "sk-scaffold-made-up-old-master-3232"
NAMES = ("scaffold_router", "execution_handler", "dag_viewer", "gt_browser", "prompt_inspector")


def _repo(tmp_path: Path, saved: dict, env_line: str = f'SCAFFOLD_API_KEY="{MASTER}"\n') -> Path:
    root = tmp_path / "repo"
    for name, key in saved.items():
        d = root / "pipelines" / name
        d.mkdir(parents=True)
        (d / "valves.json").write_text(json.dumps({"api_key": key, "orchestrator_url": "http://orch:8000",
                                                   "request_timeout": 900}))
        (d / "valves.json").chmod(0o640)
    (root / ".env").write_text("POSTGRES_USER=scaffold\n" + env_line)
    return root


def _run(root: Path, *args: str, **env: str) -> subprocess.CompletedProcess:
    e = {k: v for k, v in os.environ.items() if k not in ("SCAFFOLD_API_KEY", "SCAFFOLD_PREVIOUS_API_KEY",
                                                          "SCAFFOLD_ENV_FILE")}
    e.update(env)
    return subprocess.run([sys.executable, "-I", str(SCRIPT), "--repo", str(root), *args],  # noqa: S603 — repo script
                          env=e, capture_output=True, text=True, timeout=60)


def _saved(root: Path) -> dict:
    return {p.parent.name: json.loads(p.read_text())["api_key"] for p in (root / "pipelines").glob("*/valves.json")}


def test_only_the_master_key_is_blanked_backed_up_and_check_tells_before_and_after(tmp_path):
    root = _repo(tmp_path, {"scaffold_router": MASTER, "execution_handler": MASTER, "dag_viewer": f" {MASTER} ",
                            "gt_browser": "hand-typed-made-up", "prompt_inspector": "",
                            "_vendor_leftover": MASTER})          # a `_*` folder holds no pipeline: not touched
    before = _run(root, "--check")
    assert before.returncode == 1 and before.stdout.startswith("FAIL")
    for n in ("scaffold_router", "execution_handler", "dag_viewer"):
        assert f"pipelines/{n}/valves.json" in before.stdout
    assert "gt_browser" not in before.stdout and "_vendor_leftover" not in before.stdout

    r = _run(root)
    assert r.returncode == 0, r.stderr
    assert _saved(root) == {"scaffold_router": "", "execution_handler": "", "dag_viewer": "",
                            "gt_browser": "hand-typed-made-up", "prompt_inspector": "", "_vendor_leftover": MASTER}
    vj = root / "pipelines" / "scaffold_router" / "valves.json"
    assert json.loads(vj.read_text())["request_timeout"] == 900 and oct(vj.stat().st_mode & 0o777) == "0o640"
    [stamp] = list((root / ".backups" / "pipelines-valves").iterdir())
    backups = sorted(stamp.iterdir())
    assert [b.name for b in backups] == ["dag_viewer.valves.json", "execution_handler.valves.json",
                                         "scaffold_router.valves.json"]
    assert {oct(b.stat().st_mode & 0o777) for b in backups} == {"0o600"}
    assert {oct(p.stat().st_mode & 0o777) for p in (root / ".backups", stamp.parent, stamp)} == {"0o700"}
    assert json.loads((stamp / "scaffold_router.valves.json").read_text())["api_key"] == MASTER
    assert MASTER not in r.stdout + r.stderr + before.stdout + before.stderr, "the master key was printed"

    after = _run(root, "--check")
    assert after.returncode == 0 and after.stdout.startswith("PASS")
    again = _run(root)
    assert again.returncode == 0 and again.stdout == ""          # nothing left to do: silent, no new backup
    assert len(list((root / ".backups" / "pipelines-valves").iterdir())) == 1


@pytest.mark.parametrize("env_line,env", [
    (f"export SCAFFOLD_API_KEY='{MASTER}'\n", {}),
    (f"SCAFFOLD_API_KEY=first-made-up\nSCAFFOLD_API_KEY={MASTER}\n", {}),
    ("", {"SCAFFOLD_API_KEY": MASTER}),
    (f"SCAFFOLD_API_KEY={MASTER}\n", {"SCAFFOLD_PREVIOUS_API_KEY": OLD}),
], ids=["export-quoted", "last-of-two", "environment", "previous-key"])
def test_the_master_key_is_read_from_every_place_it_can_be(tmp_path, env_line, env):
    root = _repo(tmp_path, {n: MASTER for n in NAMES[:2]} | {"dag_viewer": OLD, "gt_browser": "hand-typed-made-up"},
                 env_line)
    r = _run(root, **env)
    assert r.returncode == 0, r.stderr
    want_old = "" if "SCAFFOLD_PREVIOUS_API_KEY" in env else OLD
    assert _saved(root) == {"scaffold_router": "", "execution_handler": "", "dag_viewer": want_old,
                            "gt_browser": "hand-typed-made-up"}


def test_no_master_key_known_changes_nothing_and_check_says_so(tmp_path):
    root = _repo(tmp_path, {"scaffold_router": MASTER}, env_line="")
    assert _run(root).returncode == 0 and _saved(root) == {"scaffold_router": MASTER}
    chk = _run(root, "--check")
    assert chk.returncode == 0 and chk.stdout.startswith("SKIP")


def test_an_unwritable_folder_is_named_and_the_run_fails(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    root = _repo(tmp_path, {"scaffold_router": MASTER, "gt_browser": MASTER})
    (root / "pipelines" / "gt_browser").chmod(0o500)
    try:
        r = _run(root)
    finally:
        (root / "pipelines" / "gt_browser").chmod(0o700)
    assert r.returncode == 2 and "could not clear pipelines/gt_browser/valves.json" in r.stderr
    assert _saved(root) == {"scaffold_router": "", "gt_browser": MASTER}
    assert MASTER not in r.stdout + r.stderr
