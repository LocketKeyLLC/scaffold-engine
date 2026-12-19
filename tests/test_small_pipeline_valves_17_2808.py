"""§17.2808 — a pipelines restart keeps the values the operator set in the OWUI
valve UI (execution_handler, gt_browser, dag_viewer, prompt_inspector).

Each small pipeline's __init__ filled api_key from SCAFFOLD_API_KEY while its
valves still held the class defaults and then persisted EVERY field over
valves.json; the pipelines server reads valves.json only after __init__, so a
UI-set request_timeout / per_page / orchestrator_url / api_key was lost on every
restart. Each pipeline is loaded from a scratch copy of pipelines/ (so the real
valves.json files are never touched), constructed, then given the server's own
merge (``Valves(**{**model_dump(), **valves_json})``, open-webui-pipelines main.py).

§17.3230 — the engine key is no longer an env fallback: SCAFFOLD_API_KEY (the engine's master key) set in the
environment must NEVER reach the engine from a pipeline; an empty saved key sends no key unless the pipelines collected
their own from the engine (tests/test_pipelines_frontdoor_key_17_3180.py).
"""
from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1] / "pipelines"
PIDS = ("execution_handler", "gt_browser", "dag_viewer", "prompt_inspector")

if not (ROOT / "_vendor" / "_valves.py").exists():
    pytest.skip("pipelines/ not present in this image", allow_module_level=True)


def _load(tmp_path: Path, pid: str, saved: dict | None):
    pdir = tmp_path / "pipelines"
    shutil.copytree(ROOT / "_vendor", pdir / "_vendor", ignore=shutil.ignore_patterns("__pycache__"))
    (pdir / pid).mkdir(parents=True)
    shutil.copy(ROOT / pid / "valves.template.json", pdir / pid / "valves.template.json")
    shutil.copy(ROOT / f"{pid}.py", pdir / f"{pid}.py")
    if saved is not None:
        (pdir / pid / "valves.json").write_text(json.dumps(saved))
    spec = importlib.util.spec_from_file_location(f"{pid}_17_2808", pdir / f"{pid}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, pdir / pid / "valves.json"


def _server_start(mod, valves_json: Path):
    """What the pipelines server does: construct, then merge valves.json over it."""
    pipe = mod.Pipeline()
    data = json.loads(valves_json.read_text())
    pipe.valves = pipe.valves.__class__(**{**pipe.valves.model_dump(), **data})
    return pipe


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("SCAFFOLD_API_KEY", "env-key-made-up")
    monkeypatch.setenv("SCAFFOLD_REQUEST_TIMEOUT", "111")
    monkeypatch.delenv("SCAFFOLD_VALVES_ENV_OVERRIDE", raising=False)
    monkeypatch.delenv("SCAFFOLD_ORCHESTRATOR_URL", raising=False)


@pytest.mark.parametrize("pid", PIDS)
def test_operator_values_survive_a_restart(tmp_path, env, pid):
    saved = {"api_key": "", "orchestrator_url": "http://engine.lab.test:8000", "request_timeout": 900}
    if pid == "gt_browser":
        saved["per_page"] = 7
    mod, vj = _load(tmp_path, pid, saved)
    before = vj.read_bytes()
    pipe = _server_start(mod, vj)
    assert vj.read_bytes() == before, "valves.json was rewritten at start"
    if hasattr(pipe.valves, "request_timeout"):
        assert pipe.valves.request_timeout == 900
    if pid == "gt_browser":
        assert pipe.valves.per_page == 7
    # §17.3230 — an empty saved key never falls back to the env master key (nothing collected here: no key at all)
    assert mod._valves.auth_headers(pipe.valves) == {"X-API-Key": ""}
    assert mod._valves.base_url(pipe.valves) == "http://engine.lab.test:8000"


@pytest.mark.parametrize("pid", PIDS)
def test_a_saved_api_key_is_never_replaced(tmp_path, env, pid, monkeypatch):
    mod, vj = _load(tmp_path, pid, {"api_key": "operator-key-made-up"})
    pipe = _server_start(mod, vj)
    assert json.loads(vj.read_text())["api_key"] == "operator-key-made-up"
    assert mod._valves.auth_headers(pipe.valves)["X-API-Key"] == "operator-key-made-up"
    monkeypatch.setenv("SCAFFOLD_VALVES_ENV_OVERRIDE", "true")      # §17.3230 — not even then does the env key win
    assert mod._valves.auth_headers(pipe.valves)["X-API-Key"] == "operator-key-made-up"


@pytest.mark.parametrize("pid", ("execution_handler", "gt_browser"))
def test_int_env_fallback_only_for_keys_the_operator_did_not_save(tmp_path, env, pid):
    mod, vj = _load(tmp_path, pid, {"api_key": ""})
    pipe = _server_start(mod, vj)
    assert pipe.valves.request_timeout == 111
    assert "request_timeout" not in json.loads(vj.read_text())


def test_missing_valves_json_is_seeded_from_the_template_only(tmp_path, env):
    mod, vj = _load(tmp_path, "execution_handler", None)
    pipe = _server_start(mod, vj)
    tmpl = json.loads((vj.parent / "valves.template.json").read_text())
    assert json.loads(vj.read_text()) == tmpl                     # no env key written to disk
    assert mod._valves.auth_headers(pipe.valves)["X-API-Key"] == ""   # §17.3230 — and none sent from the env


def test_the_request_carries_the_resolved_key(tmp_path, env):
    """Production path: execution_handler's /exec status call sends the operator's hand-typed key (never the env
    master key, §17.3230) to the operator's orchestrator_url."""
    mod, vj = _load(tmp_path, "execution_handler",
                    {"api_key": "operator-key-made-up", "orchestrator_url": "http://engine.lab.test:8000"})
    pipe = _server_start(mod, vj)
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"job_id": "j", "job_status": "running", "nodes": []}
    mod._HTTP_SESSION.get = MagicMock(return_value=resp)
    pipe._status(["/exec", "status", "11111111-2222-4333-8444-555555555555"])
    args, kwargs = mod._HTTP_SESSION.get.call_args
    assert args[0].startswith("http://engine.lab.test:8000/exec/status/")
    assert kwargs["headers"] == {"X-API-Key": "operator-key-made-up"}
