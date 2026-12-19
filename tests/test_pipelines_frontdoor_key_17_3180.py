"""§17.3180/3182 — the pipelines collect the engine-managed per-user key themselves (pipelines half).

When the operator turns per-person Open WebUI workspaces on in the engine console, every pipeline must send the key
the engine hands out at ``GET /frontdoor/owui/credential`` (asked with the pipelines server's OWN key,
PIPELINES_API_KEY) instead of its valve / SCAFFOLD_API_KEY — and go back to those when the engine says ``shared``.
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
        v._FD.update(at=float("-inf"), key="")
    try:
        yield type("E", (), {"url": f"http://127.0.0.1:{srv.server_address[1]}", "h": handler})()
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(5)
        _mod._valves._FD.update(at=float("-inf"), key="")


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

    # switched off in the console: a 401 drops the cache, the next call asks again and uses the valve key
    engine.h.answer = {"body": {"mode": "shared"}}
    pipe._drift_hint()                       # what every 401 site calls
    pipe._rec.calls.clear()
    _turn(pipe, "/status", {"user": _user("owui-a")})
    assert pipe._rec.calls and all(h["X-API-Key"] == VALVE_KEY for h in pipe._rec.calls)
    assert len(engine.h.seen) == 2


def test_no_token_or_an_engine_without_the_route_keeps_todays_key(pipe, engine, monkeypatch):
    engine.h.answer = {"code": 404, "body": {"detail": "not configured on this engine"}}
    assert pipe._auth_headers() == {"X-API-Key": VALVE_KEY}
    monkeypatch.delenv("PIPELINES_API_KEY")
    _mod._valves._FD.update(at=float("-inf"), key="")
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
