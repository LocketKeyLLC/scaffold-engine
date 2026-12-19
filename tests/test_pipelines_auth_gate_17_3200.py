"""§17.3200–3202 — the Open WebUI pipelines server answers only with its key, on EVERY route but ``GET /``.

The pinned image's /app/main.py checks ``PIPELINES_API_KEY`` only on models and the pipelines list/add/upload/
delete/reload; the valves read/spec/update, filter inlet/outlet and chat-completions routes (and their ``/v1/``
twins) answered anyone on ai-network (verified 2026-12-19 on a throwaway container of the pinned digest: 200 without
a key). scripts/pipelines_launch.py is now the container's entrypoint: it serves the unchanged upstream app behind
``BearerGate`` and refuses to start without a usable key.

The fixture app below has upstream's route shapes (methods + paths copied from the pinned image's main.py), and its
own ``get_current_user``-style check on the routes upstream protects, so "the gate refused" is not confused with
"upstream refused". scripts/pipelines_auth_check.sh (shared by `make doctor` and the deploy smoke test) runs under
bash against a real uvicorn server of the gated / ungated fixture.
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from typing import Annotated

import pytest
import yaml
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.testclient import TestClient

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import pipelines_launch as pl  # noqa: E402

KEY = "made-up-pipelines-key-7d2c4e9a"
BASH = shutil.which("bash") or "/bin/bash"

#: every route of the pinned upstream main.py (ghcr.io/open-webui/pipelines@sha256:b48e9bc3…), method + path
UPSTREAM_ROUTES = [
    ("GET", "/models"), ("GET", "/v1/models"),
    ("GET", "/"), ("GET", "/v1"),
    ("GET", "/pipelines"), ("GET", "/v1/pipelines"),
    ("POST", "/pipelines/add"), ("POST", "/v1/pipelines/add"),
    ("POST", "/pipelines/upload"), ("POST", "/v1/pipelines/upload"),
    ("DELETE", "/pipelines/delete"), ("DELETE", "/v1/pipelines/delete"),
    ("POST", "/pipelines/reload"), ("POST", "/v1/pipelines/reload"),
    ("GET", "/{pipeline_id}/valves"), ("GET", "/v1/{pipeline_id}/valves"),
    ("GET", "/{pipeline_id}/valves/spec"), ("GET", "/v1/{pipeline_id}/valves/spec"),
    ("POST", "/{pipeline_id}/valves/update"), ("POST", "/v1/{pipeline_id}/valves/update"),
    ("POST", "/{pipeline_id}/filter/inlet"), ("POST", "/v1/{pipeline_id}/filter/inlet"),
    ("POST", "/{pipeline_id}/filter/outlet"), ("POST", "/v1/{pipeline_id}/filter/outlet"),
    ("POST", "/chat/completions"), ("POST", "/v1/chat/completions"),
]
#: the routes upstream left open (no Depends(get_current_user)) — the defect
UPSTREAM_OPEN = [r for r in UPSTREAM_ROUTES if "{pipeline_id}" in r[1] or r[1].endswith("/chat/completions")]


def _answer(path: str):
    async def handler(request: Request) -> dict:
        return {"route": path}
    return handler


def _upstream_shaped_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(a: FastAPI):  # the lifespan must reach the inner app (upstream loads its pipelines there)
        a.state.started = True
        yield

    app = FastAPI(lifespan=lifespan)
    app.state.started = False

    def current_user(cred: Annotated[HTTPAuthorizationCredentials, Depends(HTTPBearer())]) -> str:  # upstream shape
        if cred.credentials != KEY:
            raise HTTPException(401, "Invalid API key")
        return KEY

    protected = {"/models", "/pipelines", "/pipelines/add", "/pipelines/upload", "/pipelines/delete",
                 "/pipelines/reload"}
    for method, path in UPSTREAM_ROUTES:
        bare = path.removeprefix("/v1") or "/"
        deps = [Depends(current_user)] if bare in protected else []

        app.add_api_route(path, _answer(path), methods=[method], dependencies=deps)

    @app.websocket("/ws")
    async def ws(sock: WebSocket) -> None:
        await sock.accept()
        await sock.send_text("hello")
        await sock.close()
    return app


def _client(app=None) -> TestClient:
    return TestClient(pl.BearerGate(app or _upstream_shaped_app(), KEY))


def _concrete(path: str) -> str:
    return path.replace("{pipeline_id}", "scaffold_router")


def _call(c: TestClient, method: str, path: str, headers: dict | None = None):
    return c.request(method, _concrete(path), headers=headers or {}, json={} if method in ("POST", "DELETE") else None)


# ── the gate ────────────────────────────────────────────────────────────────

def test_the_formerly_open_routes_are_the_ones_the_live_defect_named():
    assert len(UPSTREAM_OPEN) == 12  # valves, valves/spec, valves/update, filter inlet/outlet, chat — ×2 (/v1)


@pytest.mark.parametrize("method,path", UPSTREAM_OPEN)
def test_every_formerly_open_route_is_refused_without_the_key(method, path):
    ungated = TestClient(_upstream_shaped_app())
    assert _call(ungated, method, path).status_code == 200  # the defect, on the fixture: open
    r = _call(_client(), method, path)
    assert r.status_code == 401 and r.json() == {"detail": "Not authenticated"}
    assert r.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("method,path", [r for r in UPSTREAM_ROUTES if r != ("GET", "/")])
@pytest.mark.parametrize("bad", ["Bearer wrong-key-made-up-000000", f"Bearer {KEY}x", f"Basic {KEY}", "Bearer ",
                                 KEY, f"Bearer {KEY[:-1]}"])
def test_every_route_but_the_health_one_refuses_a_wrong_key(method, path, bad):
    assert _call(_client(), method, path, {"Authorization": bad}).status_code == 401


@pytest.mark.parametrize("method,path", UPSTREAM_ROUTES)
@pytest.mark.parametrize("header", [f"Bearer {KEY}", f"bearer {KEY}", f"BEARER   {KEY}  "])
def test_every_route_accepts_the_key(method, path, header):
    r = _call(_client(), method, path, {"Authorization": header})
    assert r.status_code == 200 and r.json() == {"route": path}


def test_only_get_slash_is_open():
    c = _client()
    assert c.get("/").status_code == 200
    assert c.head("/").status_code in (200, 405)  # passed through to the app, never refused by the gate
    for method, path in [("POST", "/"), ("GET", "/v1"), ("GET", "/docs"), ("GET", "/openapi.json"),
                         ("OPTIONS", "/scaffold_router/valves"), ("GET", "/nope"), ("GET", "/?x=/models")]:
        if path == "/?x=/models":  # the query string is not part of the path: still the open route
            assert c.get(path).status_code == 200
            continue
        assert c.request(method, path).status_code == 401, (method, path)
    assert pl.OPEN == frozenset({("GET", "/"), ("HEAD", "/")})


@pytest.mark.parametrize("path", ["//", "/./", "/%2F", "", "/ "])
def test_a_raw_path_that_only_looks_like_slash_is_refused(path):
    """At the ASGI level (a client would normalize these): only the exact path ``/`` is open."""
    import asyncio
    sent: list[dict] = []

    async def inner(scope, receive, send):  # pragma: no cover — must never be reached
        raise AssertionError("passed through")

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(msg):
        sent.append(msg)
    scope = {"type": "http", "method": "GET", "path": path, "headers": []}
    asyncio.run(pl.BearerGate(inner, KEY)(scope, receive, send))
    assert sent[0]["status"] == 401


def test_two_authorization_headers_are_refused_even_if_one_is_right():
    scope_headers = [(b"authorization", f"Bearer {KEY}".encode()), (b"authorization", b"Bearer other")]
    assert pl.bearer_token(scope_headers) is None
    assert pl.bearer_token([(b"Authorization", f"Bearer {KEY}".encode())]) == KEY


def test_the_lifespan_reaches_the_inner_app():
    app = _upstream_shaped_app()
    with TestClient(pl.BearerGate(app, KEY)):
        assert app.state.started is True


def test_a_websocket_needs_the_key_too():
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with _client().websocket_connect("/ws") as ws:
            ws.receive_text()
    with _client().websocket_connect("/ws", headers={"Authorization": f"Bearer {KEY}"}) as ws:
        assert ws.receive_text() == "hello"


def test_the_compare_is_constant_time():
    src = (REPO / "scripts" / "pipelines_launch.py").read_text()
    assert "hmac.compare_digest(" in src
    assert not re.search(r"token\s*==\s*|==\s*self\._key", src)


# ── fail closed ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [None, "", "   ", "0p3n-w3bu!", "short-key-15chr", "\t\n"])
def test_an_unusable_key_refuses_to_start(bad):
    with pytest.raises(SystemExit) as e:
        pl.check_key(bad)
    assert e.value.code and "refusing" in str(e.value.code)
    if bad and bad.strip():
        assert bad.strip() not in str(e.value.code)  # the message never echoes the key
    with pytest.raises(SystemExit):
        pl.BearerGate(_upstream_shaped_app(), bad)  # type: ignore[arg-type]


def test_a_16_character_key_is_enough():
    assert pl.check_key(" abcdefghijklmnop ") == "abcdefghijklmnop"


def _fake_upstream(tmp_path: pathlib.Path) -> pathlib.Path:
    d = tmp_path / "app"
    d.mkdir()
    (d / "main.py").write_text(
        "import pathlib\n"
        "pathlib.Path(__file__).with_name('imported').write_text('yes')\n"
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        "@app.get('/')\nasync def status():\n    return {'status': True}\n"
        "@app.get('/{pipeline_id}/valves')\nasync def valves(pipeline_id: str):\n    return {'id': pipeline_id}\n")
    return d


def test_gated_app_refuses_before_importing_upstream(tmp_path, monkeypatch):
    d = _fake_upstream(tmp_path)
    monkeypatch.delitem(sys.modules, "main", raising=False)
    with pytest.raises(SystemExit):
        pl.gated_app({"PIPELINES_API_KEY": "", "PIPELINES_APP_DIR": str(d)})
    assert not (d / "imported").exists()  # no upstream startup work without a key


def test_gated_app_wraps_the_upstream_app(tmp_path, monkeypatch):
    d = _fake_upstream(tmp_path)
    monkeypatch.delitem(sys.modules, "main", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    try:
        app = pl.gated_app({"PIPELINES_API_KEY": KEY, "PIPELINES_APP_DIR": str(d)})
    finally:
        sys.modules.pop("main", None)
    assert isinstance(app, pl.BearerGate) and (d / "imported").exists()
    c = TestClient(app)
    assert c.get("/").json() == {"status": True}
    assert c.get("/scaffold_router/valves").status_code == 401
    assert c.get("/scaffold_router/valves", headers={"Authorization": f"Bearer {KEY}"}).json() == \
        {"id": "scaffold_router"}


def test_the_launcher_runs_no_setup_without_a_key(monkeypatch):
    calls = []
    monkeypatch.setattr(pl.subprocess, "call", lambda *a, **k: calls.append(a) or 0)
    monkeypatch.setenv("PIPELINES_API_KEY", "")
    with pytest.raises(SystemExit):
        pl.main_()
    assert calls == []


def test_the_launcher_stops_when_setup_fails(monkeypatch):
    calls = []
    monkeypatch.setattr(pl.subprocess, "call", lambda argv, **k: calls.append(argv) or 3)
    monkeypatch.setenv("PIPELINES_API_KEY", KEY)
    assert pl.main_() == 3
    assert calls == [["/bin/bash", "start.sh", "--mode", "setup"]]  # upstream's own setup step, then (on 0) uvicorn


# ── compose wiring ──────────────────────────────────────────────────────────

COMPOSE = yaml.safe_load((REPO / "docker-compose.yml").read_text())


def test_the_pipelines_service_serves_through_the_gate():
    svc = COMPOSE["services"]["pipelines"]
    assert svc["entrypoint"] == ["python", "/opt/scaffold/pipelines_launch.py"]
    assert "command" not in svc  # start.sh's own "main:app" is never reached
    assert "./scripts/pipelines_launch.py:/opt/scaffold/pipelines_launch.py:ro" in svc["volumes"]
    # the launcher lives outside the writable ./pipelines tree (a pipeline could rewrite it there)
    assert not any(v.startswith("./scripts") and ":/app/pipelines" in v for v in svc["volumes"])


def test_the_healthcheck_hits_the_one_open_route():
    test = COMPOSE["services"]["pipelines"]["healthcheck"]["test"]
    url = test[-1]
    assert re.fullmatch(r"http://127\.0\.0\.1:9099/", url), url
    assert ("GET", "/") in pl.OPEN


def test_open_webui_and_the_pipelines_share_one_key_variable():
    pipes = COMPOSE["services"]["pipelines"]["environment"]
    owui = COMPOSE["services"]["open-webui"]["environment"]
    assert "PIPELINES_API_KEY=${OPENWEBUI_PIPELINES_KEY:-}" in pipes
    assert "OPENAI_API_KEYS=${OPENWEBUI_PIPELINES_KEY:-}" in owui  # OWUI sends it as Bearer on every call
    assert "OPENAI_API_BASE_URLS=http://pipelines:9099" in owui


# ── scripts/pipelines_auth_check.sh against a real server ───────────────────

class _Server:
    def __init__(self, app) -> None:
        import uvicorn
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error",
                                                    lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)
        assert self.server.started
        return self

    def __exit__(self, *a) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


def _check(port: int, tmp_path: pathlib.Path, env_key: str | None = KEY) -> subprocess.CompletedProcess:
    env_file = tmp_path / ".env"
    env_file.write_text(f'OPENWEBUI_PIPELINES_KEY="{env_key}"\n' if env_key is not None else "")
    env = {k: v for k, v in os.environ.items() if k != "OPENWEBUI_PIPELINES_KEY"}
    env.update(SCAFFOLD_ENV_FILE=str(env_file), PIPELINES_URL=f"http://127.0.0.1:{port}")
    return subprocess.run([BASH, str(REPO / "scripts" / "pipelines_auth_check.sh")],  # noqa: S603 — repo script
                          env=env, capture_output=True, text=True, timeout=60)


needs_curl = pytest.mark.skipif(shutil.which("curl") is None, reason="needs curl")


def test_the_check_parses_under_bash_n():
    r = subprocess.run([BASH, "-n", str(REPO / "scripts" / "pipelines_auth_check.sh")],  # noqa: S603
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@needs_curl
def test_the_check_passes_on_the_gated_server(tmp_path):
    with _Server(pl.BearerGate(_upstream_shaped_app(), KEY)) as s:
        r = _check(s.port, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    lines = r.stdout.splitlines()
    assert len([ln for ln in lines if ln.startswith("PASS")]) == 4 and not [ln for ln in lines if "FAIL" in ln]
    assert KEY not in r.stdout + r.stderr


@needs_curl
def test_the_check_fails_on_the_open_upstream(tmp_path):
    with _Server(_upstream_shaped_app()) as s:
        r = _check(s.port, tmp_path)
    assert r.returncode == 1
    fails = [ln for ln in r.stdout.splitlines() if ln.startswith("FAIL")]
    assert len(fails) == 3, r.stdout  # both unkeyed shapes + the wrong key were answered 200
    assert any("/v1/scaffold_router/valves without the key answered 200" in f for f in fails)
    assert KEY not in r.stdout + r.stderr


@needs_curl
def test_the_check_fails_when_the_container_has_another_key(tmp_path):
    with _Server(pl.BearerGate(_upstream_shaped_app(), "made-up-other-key-0a1b2c3d")) as s:
        r = _check(s.port, tmp_path)
    assert r.returncode == 1 and "runs with another key" in r.stdout


@needs_curl
def test_the_check_fails_without_a_key_to_check_with(tmp_path):
    with _Server(pl.BearerGate(_upstream_shaped_app(), KEY)) as s:
        r = _check(s.port, tmp_path, env_key=None)
    assert r.returncode == 1 and "OPENWEBUI_PIPELINES_KEY is not set" in r.stdout


def test_the_check_never_puts_the_key_on_argv():
    src = (REPO / "scripts" / "pipelines_auth_check.sh").read_text()
    assert "-H @-" in src and 'printf \'Authorization: Bearer %s\\n\' "$key"' in src


# ── make doctor ─────────────────────────────────────────────────────────────

def _doctor_block() -> str:
    src = (REPO / "scripts" / "doctor.sh").read_text()
    m = re.search(r"^# §17\.3202.*?^fi$", src, re.S | re.M)
    assert m, "the §17.3202 pipelines-auth block is missing from scripts/doctor.sh"
    return m.group(0)


@needs_curl
@pytest.mark.parametrize("gated", [True, False])
def test_doctor_reports_the_gate(tmp_path, gated):
    env_file = tmp_path / ".env"
    env_file.write_text(f"OPENWEBUI_PIPELINES_KEY={KEY}\n")
    app = _upstream_shaped_app()
    with _Server(pl.BearerGate(app, KEY) if gated else app) as s:
        fake = ('pass(){ echo "PASS $*"; }; fail(){ echo "FAIL $*"; }\n'
                "docker() { printf 'open-webui-pipelines\\n'; }\n"
                f'REPO_ROOT="{REPO}"; ENV_FILE="{env_file}"\n')
        env = {k: v for k, v in os.environ.items() if k != "OPENWEBUI_PIPELINES_KEY"}
        env["PIPELINES_URL"] = f"http://127.0.0.1:{s.port}"
        r = subprocess.run([BASH, "-c", fake + _doctor_block()], env=env,  # noqa: S603 — fixed argv
                           capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    if gated:
        assert r.stdout.count("PASS") == 4 and "FAIL" not in r.stdout, r.stdout
    else:
        assert "FAIL pipelines: GET /scaffold_router/valves without the key answered 200" in r.stdout
    assert KEY not in r.stdout
