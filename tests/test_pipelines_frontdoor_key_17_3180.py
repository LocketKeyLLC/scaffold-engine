"""§17.3180/3182/3230 — the pipelines collect their engine key themselves (pipelines half).

Every pipeline sends the key the engine hands out at ``GET /frontdoor/owui/credential`` (asked with the pipelines
server's OWN key, PIPELINES_API_KEY): while per-person workspaces are on, the per-user key; while Open WebUI is one
shared workspace, §17.3230, the pipelines' own engine-managed key (a valve key the operator typed by hand overrides it
then). NEVER SCAFFOLD_API_KEY from the environment: the pipelines container no longer has the master key.
The engine here is a real HTTP server on loopback answering like app/routers/frontdoor.py; the router and a small
pipeline run their real code (only the router's HTTP session is replaced to record headers). Run with
``--noconftest`` (the pipelines lane).
"""
from __future__ import annotations

import http.server
import importlib.util
import json
import shutil
import threading
import uuid
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import unquote

import pytest

from tests._scaffold_router_setup import Pipeline, _make_response, _mod

ROOT = Path(__file__).resolve().parents[1] / "pipelines"
TOKEN = "pipelines-token-made-up-3180-abcdef"  # noqa: S105 — a made-up test value
MANAGED = "sk-scaffold-made-up-managed-key-3180"
SHARED = "sk-scaffold-made-up-shared-key-3230"
MASTER = "sk-scaffold-made-up-master-key-3230"
VALVE_KEY = "valve-key-made-up-3180"
OBO, OBO_NAME = "X-Scaffold-On-Behalf-Of", "X-Scaffold-On-Behalf-Of-Name"


class _Engine(http.server.BaseHTTPRequestHandler):
    """The credential route as app/routers/frontdoor.py answers it."""
    answer: dict
    seen: list

    def log_message(self, *a) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 — http.server's name
        self.seen.append((self.path, self.headers.get("Authorization")))
        if self.path != "/frontdoor/owui/credential":
            code, body = 404, {"detail": "Not Found"}
        elif self.headers.get("Authorization") != f"Bearer {TOKEN}":
            code, body = 401, {"detail": "invalid pipelines key"}
        else:
            code, body = self.answer.get("code", 200), self.answer.get("body", {"mode": "shared"})
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def engine(monkeypatch):
    handler = type("H", (_Engine,), {"answer": {}, "seen": []})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    monkeypatch.setenv("PIPELINES_API_KEY", TOKEN)
    for v in (_mod._valves,):
        v._FD.update(at=float("-inf"), key="", mode="")
    try:
        yield type("E", (), {"url": f"http://127.0.0.1:{srv.server_address[1]}", "h": handler})()
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(5)
        _mod._valves._FD.update(at=float("-inf"), key="", mode="")


def _per_user(e, key=MANAGED):
    e.h.answer = {"body": {"mode": "per_user", "key": key}}


class _Recorder:
    def __init__(self):
        self.calls: list[dict] = []
        self.response = _make_response(200, {"total_jobs": 0, "status_counts": {}, "recent_jobs": []})

    def get(self, url, **kw):
        self.calls.append(dict(kw.get("headers") or {}))
        return self.response

    post = get


@pytest.fixture
def pipe(engine, monkeypatch):
    p = Pipeline()
    p.valves.api_key = VALVE_KEY
    p.valves.orchestrator_url = engine.url
    rec = _Recorder()
    monkeypatch.setattr(_mod, "_HTTP_SESSION", rec)
    p._rec = rec
    return p


def _user(uid, name="Zoë Example", email="zoe@lab.test"):
    return {"id": uid, "name": name, "email": email, "role": "admin"}


def _turn(p, msg, body):
    return "".join(c for c in p.pipe(msg, "scaffold_router", [{"role": "user", "content": msg}], body)
                   if isinstance(c, str))


def test_per_user_on_every_call_sends_the_collected_key_and_off_goes_back_to_the_valve(pipe, engine, capsys):
    _per_user(engine)
    _turn(pipe, "/status", {"user": _user("owui-a")})
    _turn(pipe, "/status", {"user": _user("owui-b", name="Bo", email="")})
    assert pipe._rec.calls and all(h["X-API-Key"] == MANAGED for h in pipe._rec.calls), pipe._rec.calls
    users = {h[OBO] for h in pipe._rec.calls}
    assert users == {"owui-a", "owui-b"}
    names = {h[OBO]: unquote(h[OBO_NAME]) for h in pipe._rec.calls}
    assert names == {"owui-a": "Zoë Example <zoe@lab.test>", "owui-b": "Bo"}
    assert all(h[OBO_NAME].isascii() for h in pipe._rec.calls), "a header value must be ASCII"
    # cached: one collection for every call of both turns, made with the pipelines' own token
    assert engine.h.seen == [("/frontdoor/owui/credential", f"Bearer {TOKEN}")]
    assert MANAGED not in capsys.readouterr().out, "the key was printed"

    # switched off in the console: a 401 drops the cache, the next call asks again; shared, the hand-typed valve key
    # overrides the pipelines' own shared key (§17.3230)
    engine.h.answer = {"body": {"mode": "shared", "key": SHARED}}
    pipe._drift_hint()                       # what every 401 site calls
    pipe._rec.calls.clear()
    _turn(pipe, "/status", {"user": _user("owui-a")})
    assert pipe._rec.calls and all(h["X-API-Key"] == VALVE_KEY for h in pipe._rec.calls)
    assert len(engine.h.seen) == 2


def test_no_token_or_an_engine_without_the_route_keeps_todays_key(pipe, engine, monkeypatch):
    engine.h.answer = {"code": 404, "body": {"detail": "not configured on this engine"}}
    assert pipe._auth_headers() == {"X-API-Key": VALVE_KEY}
    monkeypatch.delenv("PIPELINES_API_KEY")
    _mod._valves._FD.update(at=float("-inf"), key="", mode="")
    _per_user(engine)
    assert pipe._auth_headers() == {"X-API-Key": VALVE_KEY}
    assert len(engine.h.seen) == 1, "without its token the pipeline never asks"


def test_a_wrong_token_is_refused_and_the_valve_key_is_kept(pipe, engine, monkeypatch):
    monkeypatch.setenv("PIPELINES_API_KEY", "not-the-token-made-up")
    _per_user(engine)
    assert pipe._auth_headers()["X-API-Key"] == VALVE_KEY


def test_an_unreachable_engine_keeps_the_last_collected_key_and_retries_soon(pipe, engine, monkeypatch):
    _per_user(engine)
    assert pipe._auth_headers()["X-API-Key"] == MANAGED
    v = _mod._valves
    v._FD["at"] = float("-inf")              # the cache expired …
    monkeypatch.setattr(v, "_fetch_credential", MagicMock(side_effect=OSError("connection refused")))
    assert pipe._auth_headers()["X-API-Key"] == MANAGED          # … and the engine is down: keep the key
    assert v._FD["at"] > float("-inf")                           # retried within FRONTDOOR_RETRY_S, not every call


def test_a_small_pipeline_sends_the_collected_key_too(tmp_path, engine, monkeypatch):
    _per_user(engine)
    pdir = tmp_path / "pipelines"
    shutil.copytree(ROOT / "_vendor", pdir / "_vendor", ignore=shutil.ignore_patterns("__pycache__"))
    (pdir / "gt_browser").mkdir(parents=True)
    shutil.copy(ROOT / "gt_browser" / "valves.template.json", pdir / "gt_browser" / "valves.template.json")
    shutil.copy(ROOT / "gt_browser.py", pdir / "gt_browser.py")
    spec = importlib.util.spec_from_file_location(f"gt_browser_3180_{uuid.uuid4().hex[:6]}", pdir / "gt_browser.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("SCAFFOLD_API_KEY", VALVE_KEY)
    monkeypatch.setenv("SCAFFOLD_ORCHESTRATOR_URL", engine.url)
    monkeypatch.delenv("SCAFFOLD_VALVES_ENV_OVERRIDE", raising=False)
    rec = _Recorder()
    rec.response = MagicMock(status_code=500, text="made-up failure", json=MagicMock(return_value={}))
    monkeypatch.setattr(mod, "_HTTP_SESSION", rec)
    p = mod.Pipeline()
    p.valves.orchestrator_url = engine.url
    p.pipe("/gt stats", "", [], {"user": _user("owui-e")})
    assert rec.calls and all(h["X-API-Key"] == MANAGED and h[OBO] == "owui-e" for h in rec.calls), rec.calls


# ── §17.3230 — shared mode: the pipelines' own key, never the master key ──────────────────────────────────────

def _shared(e, key=SHARED):
    e.h.answer = {"body": {"mode": "shared", "key": key}}


def test_shared_every_call_sends_the_pipelines_own_key_and_per_user_replaces_it(pipe, engine, monkeypatch, capsys):
    monkeypatch.setenv("SCAFFOLD_API_KEY", MASTER)          # even if it were there, it is never read
    pipe.valves.api_key = ""                                 # what make deploy leaves (§17.3232)
    _shared(engine)
    _turn(pipe, "/status", {"user": _user("owui-a")})
    _turn(pipe, "/status", {"user": _user("owui-b", name="Bo", email="")})
    assert pipe._rec.calls and {h["X-API-Key"] for h in pipe._rec.calls} == {SHARED}, pipe._rec.calls
    assert {h[OBO] for h in pipe._rec.calls} == {"owui-a", "owui-b"}
    assert engine.h.seen == [("/frontdoor/owui/credential", f"Bearer {TOKEN}")]   # one collection, cached

    # per-person workspaces switched on: the per-user key wins over everything — also over a hand-typed valve
    pipe.valves.api_key = VALVE_KEY
    _per_user(engine)
    pipe._drift_hint()
    pipe._rec.calls.clear()
    _turn(pipe, "/status", {"user": _user("owui-a")})
    assert pipe._rec.calls and {h["X-API-Key"] for h in pipe._rec.calls} == {MANAGED}

    # back to shared, the shared key rotated in the console: the valve (hand-typed) overrides, else the new key
    _shared(engine, SHARED + "-rotated")
    pipe._drift_hint()
    pipe._rec.calls.clear()
    _turn(pipe, "/status", {"user": _user("owui-a")})
    assert {h["X-API-Key"] for h in pipe._rec.calls} == {VALVE_KEY}
    pipe.valves.api_key = ""
    pipe._rec.calls.clear()
    _turn(pipe, "/status", {"user": _user("owui-b")})
    assert {h["X-API-Key"] for h in pipe._rec.calls} == {SHARED + "-rotated"}
    out = capsys.readouterr().out
    assert SHARED not in out and MANAGED not in out and MASTER not in out, "a key was printed"


@pytest.mark.parametrize("answer", [
    {"code": 404, "body": {"detail": "not configured on this engine"}},
    {"code": 401, "body": {"detail": "invalid pipelines key"}},
    {"code": 200, "body": {"mode": "shared"}},               # an older engine: no key in the answer
    {"code": 200, "body": {"mode": "shared", "key": ""}},
], ids=["404", "401", "no-key", "empty-key"])
def test_nothing_collected_sends_no_key_never_the_env_master_key(pipe, engine, monkeypatch, answer):
    """Fail closed: the engine then answers 401 and the chat says so in plain words."""
    monkeypatch.setenv("SCAFFOLD_API_KEY", MASTER)
    monkeypatch.setenv("SCAFFOLD_VALVES_ENV_OVERRIDE", "true")
    pipe.valves.api_key = ""
    engine.h.answer = answer
    assert pipe._auth_headers() == {"X-API-Key": ""}
    assert _mod._valves.key_for(engine.url, "") == ""


def test_an_engine_refusal_says_what_to_do_in_plain_words_and_collects_again(pipe, engine):
    pipe.valves.api_key = ""
    _shared(engine)
    assert pipe._auth_headers()["X-API-Key"] == SHARED
    _shared(engine, SHARED + "-new")
    hint = pipe._drift_hint()                       # what every 401 site appends
    assert "Settings, Access, Open WebUI" in hint and "30 seconds" in hint and "make doctor" in hint
    assert "SCAFFOLD_API_KEY" not in hint and "valves.json" not in hint
    assert pipe._auth_headers()["X-API-Key"] == SHARED + "-new"
    assert len(engine.h.seen) == 2


def test_a_small_pipeline_sends_the_shared_key_and_never_the_env_master_key(tmp_path, engine, monkeypatch):
    pdir = tmp_path / "pipelines"
    shutil.copytree(ROOT / "_vendor", pdir / "_vendor", ignore=shutil.ignore_patterns("__pycache__"))
    (pdir / "dag_viewer").mkdir(parents=True)
    shutil.copy(ROOT / "dag_viewer" / "valves.template.json", pdir / "dag_viewer" / "valves.template.json")
    shutil.copy(ROOT / "dag_viewer.py", pdir / "dag_viewer.py")
    spec = importlib.util.spec_from_file_location(f"dag_viewer_3230_{uuid.uuid4().hex[:6]}", pdir / "dag_viewer.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("SCAFFOLD_API_KEY", MASTER)
    monkeypatch.setenv("SCAFFOLD_ORCHESTRATOR_URL", engine.url)
    p = mod.Pipeline()
    p.valves.orchestrator_url = engine.url
    assert mod._valves.auth_headers(p.valves) == {"X-API-Key": ""}        # nothing collected yet: 404 → no key
    _shared(engine)
    mod._valves.note_unauthorized()
    assert mod._valves.auth_headers(p.valves) == {"X-API-Key": SHARED}


# ── gate: no pipeline reads the engine's master key from its environment ──────────────────────────────────────

def master_key_env_reads(src: str) -> list[int]:
    """Lines that read SCAFFOLD_API_KEY from the environment: ``os.getenv("SCAFFOLD_API_KEY")``,
    ``os.environ.get(...)``, ``os.environ[...]``, or a mapping value naming it (an env-fallback table)."""
    import ast
    hits = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) \
                and node.args[0].value == "SCAFFOLD_API_KEY":
            hits.append(node.lineno)
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) \
                and node.slice.value == "SCAFFOLD_API_KEY":
            hits.append(node.lineno)
        elif isinstance(node, ast.Dict) and any(isinstance(v, ast.Constant) and v.value == "SCAFFOLD_API_KEY"
                                                for v in node.values):
            hits.append(node.lineno)
    return hits


def test_the_master_key_gate_bites():
    bad = ('import os\nk = os.getenv("SCAFFOLD_API_KEY", "")\nj = os.environ["SCAFFOLD_API_KEY"]\n'
           'm = {"api_key": "SCAFFOLD_API_KEY"}\nn = os.environ.get("SCAFFOLD_ORCHESTRATOR_URL")\n')
    assert master_key_env_reads(bad) == [2, 3, 4]


def test_no_pipeline_reads_the_engine_master_key_from_its_environment():
    files = sorted(ROOT.glob("*.py")) + sorted((ROOT / "_vendor").glob("*.py"))
    assert len(files) >= 6, files
    hits = {f.name: master_key_env_reads(f.read_text()) for f in files}
    assert {k: v for k, v in hits.items() if v} == {}, "a pipeline reads SCAFFOLD_API_KEY from its environment"
