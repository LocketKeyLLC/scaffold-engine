"""§17.3070–3073 — Phoenix runs WITH authentication: the exporter, the host scripts and the smoke test send its key.

§17.2881 had to switch Phoenix's auth off: the orchestrator's OTLP exporter sent no credentials, so Phoenix 23's
auth-on default 401'd every span. Now:
  * §17.3070 the exporter sends ``Authorization: Bearer <PHOENIX_API_KEY>`` (keeping OTEL_EXPORTER_OTLP_HEADERS), and
    scaffold-phoenix's entrypoint (scripts/phoenix_launch.py) turns auth on exactly when PHOENIX_SECRET is set;
  * §17.3071 `make phoenix-key` logs in as the admin and mints the SYSTEM key (POST /v1/system/api_keys);
  * §17.3072 scripts/phoenix_retention.py sends the key, and logs in for its admin-only --apply;
  * §17.3073 deploy_smoke.sh's test span carries the key (tests/test_deploy_and_smoke_17_3000.py).

The stub Phoenix below answers like the real one (checked against a throwaway arizephoenix/phoenix 23.0.0 container
from the pinned digest): /auth/login sets the access-token cookie, /v1/system/api_keys needs that session, OTLP and
GraphQL take the bearer key and answer 401 without it.
"""
from __future__ import annotations

import http.server
import io
import json
import logging
import os
import pathlib
import sys
import threading
from contextlib import redirect_stdout

import pytest
import yaml
from pydantic import SecretStr

from app.config import SECRET_MASK, masked_setting, settings
from app.observability import otel

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import phoenix_api  # noqa: E402
import phoenix_key  # noqa: E402
import phoenix_launch  # noqa: E402
import phoenix_retention  # noqa: E402

KEY = "made-up-phoenix-system-key-31c9"
ADMIN_PW = "made-up-Admin-pw-42"
COMPOSE = yaml.safe_load((REPO / "docker-compose.yml").read_text())


# ── a stub Phoenix on loopback ───────────────────────────────────────────────

class _Phoenix(http.server.BaseHTTPRequestHandler):
    calls: list[dict]
    auth_on: bool

    def log_message(self, *a) -> None:  # quiet
        pass

    def _answer(self, code: int, body: object = None, headers: dict | None = None) -> None:
        raw = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:  # noqa: N802 — http.server's name
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        auth = self.headers.get("Authorization") or ""
        cookie = self.headers.get("Cookie") or ""
        self.calls.append({"path": self.path, "authorization": auth, "cookie": cookie, "body": body})
        session = "phoenix-access-token=made-up-session" in cookie
        keyed = auth == f"Bearer {KEY}"
        if self.path == "/auth/login":
            creds = json.loads(body)
            if creds == {"email": "admin@localhost", "password": ADMIN_PW}:
                return self._answer(204, None, {"Set-Cookie": "phoenix-access-token=made-up-session; Path=/"})
            return self._answer(401, {"detail": "Invalid email and/or password"})
        if self.path == "/v1/system/api_keys":
            if not session:
                return self._answer(401 if not auth else 403, {"detail": "API keys cannot create API keys"})
            return self._answer(201, {"data": {"id": "U3lzdGVtQXBpS2V5OjE=", "name": json.loads(body)["data"]["name"],
                                               "key": KEY}})
        if self.auth_on and not (keyed or session):
            return self._answer(401, {"detail": "Unauthorized"})
        if self.path == "/graphql":
            q = json.loads(body)["query"]
            if q.lstrip().startswith("mutation") and not session:
                return self._answer(200, {"errors": [{"message": "Only admin can perform this action"}]})
            if q.lstrip().startswith("mutation"):
                return self._answer(200, {"data": {"patchProjectTraceRetentionPolicy": {"node": {"id": "p0"}}}})
            return self._answer(200, {"data": {"node": {"id": "p0", "rule": {"maxDays": 0.0}}}})
        if self.path == "/v1/traces":
            return self._answer(200, None)
        return self._answer(404, {"detail": "not found"})


@pytest.fixture
def phoenix():
    calls: list[dict] = []
    handler = type("H", (_Phoenix,), {"calls": calls, "auth_on": True})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield type("P", (), {"url": f"http://127.0.0.1:{srv.server_address[1]}", "calls": calls,
                             "handler": handler})()
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(5)


@pytest.fixture
def no_env_file(monkeypatch, tmp_path):
    """Host scripts read .env as a fallback: point them at an empty one, and clear the inherited variables."""
    env_file = tmp_path / ".env"
    env_file.write_text("")
    monkeypatch.setenv("SCAFFOLD_ENV_FILE", str(env_file))
    for name in ("PHOENIX_API_KEY", "PHOENIX_ADMIN_PASSWORD", "PHOENIX_ADMIN_EMAIL", "PHOENIX_URL",
                 "OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS"):
        monkeypatch.delenv(name, raising=False)
    return env_file


# ── §17.3070 the exporter ────────────────────────────────────────────────────

@pytest.mark.parametrize("key,environ,want", [
    ("", {}, None),                                                       # no key: the SDK reads its env itself
    ("", {"OTEL_EXPORTER_OTLP_HEADERS": "x-a=1"}, None),
    (KEY, {}, {"authorization": f"Bearer {KEY}"}),
    (KEY, {"OTEL_EXPORTER_OTLP_HEADERS": "x-a=1,X-B=two"},
     {"x-a": "1", "x-b": "two", "authorization": f"Bearer {KEY}"}),
    (KEY, {"OTEL_EXPORTER_OTLP_HEADERS": "x-a=1", "OTEL_EXPORTER_OTLP_TRACES_HEADERS": "x-t=9"},
     {"x-t": "9", "authorization": f"Bearer {KEY}"}),                     # the traces-specific variable wins
    (KEY, {"OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic%20b3A="},
     {"authorization": "Basic b3A="}),                                    # an operator-set authorization wins
])
def test_exporter_headers(monkeypatch, key, environ, want):
    monkeypatch.setattr(settings, "phoenix_api_key", SecretStr(key))
    assert otel.exporter_headers(environ) == want


def _capture_server():
    seen: list[dict] = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a) -> None:
            pass

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


@pytest.mark.parametrize("key", [KEY, ""])
def test_init_tracing_exports_with_the_key_and_never_logs_it(monkeypatch, caplog, key):
    """The production path: init_tracing's exporter POSTs a real span to a loopback collector. The global provider and
    the httpx/asyncpg instrumentation are stubbed so the rest of the suite is not traced."""
    from opentelemetry import trace
    from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    srv, seen = _capture_server()
    captured: list = []
    monkeypatch.setattr(trace, "set_tracer_provider", captured.append)
    monkeypatch.setattr(HTTPXClientInstrumentor, "instrument", lambda self, **kw: None)
    monkeypatch.setattr(AsyncPGInstrumentor, "instrument", lambda self, **kw: None)
    monkeypatch.setattr(otel, "_initialized", False)
    monkeypatch.setattr(settings, "otel_enabled", True)
    monkeypatch.setattr(settings, "otel_otlp_endpoint", f"http://127.0.0.1:{srv.server_address[1]}/v1/traces")
    monkeypatch.setattr(settings, "phoenix_api_key", SecretStr(key))
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_HEADERS", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", raising=False)
    try:
        with caplog.at_level(logging.INFO, logger="scaffold.otel"):
            assert otel.init_tracing(None) is True
        (provider,) = captured
        try:
            with provider.get_tracer("t").start_as_current_span("phoenix-auth probe"):
                pass
            assert provider.force_flush(10_000)
        finally:
            provider.shutdown()
    finally:
        srv.shutdown()
        srv.server_close()
    assert seen, "the exporter sent nothing"
    assert seen[0].get("authorization") == (f"Bearer {key}" if key else None)
    line = next(r.getMessage() for r in caplog.records if "otel_initialized" in r.getMessage())
    assert f"phoenix_key={'set' if key else 'unset'}" in line
    assert not key or key not in caplog.text


def test_the_key_is_a_secret_setting():
    assert masked_setting("phoenix_api_key", SecretStr(KEY)) == SECRET_MASK
    assert KEY not in repr(settings.model_copy(update={"phoenix_api_key": SecretStr(KEY)}))


# ── §17.3070 compose + the launcher ──────────────────────────────────────────

@pytest.mark.parametrize("env,auth,removed,warns", [
    # what compose passes when .env sets nothing: every value blank → auth OFF, blanks removed
    ({"PHOENIX_ENABLE_AUTH": "", "PHOENIX_SECRET": "", "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD": ""}, "false",
     {"PHOENIX_SECRET", "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD"}, 0),
    ({"PHOENIX_ENABLE_AUTH": " ", "PHOENIX_SECRET": "s" * 31 + "1",
      "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD": ADMIN_PW}, "true", set(), 0),
    ({"PHOENIX_ENABLE_AUTH": "FALSE", "PHOENIX_SECRET": "s" * 31 + "1"}, "false", set(), 0),
    ({"PHOENIX_ENABLE_AUTH": "true", "PHOENIX_SECRET": "", "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD": ""}, "true",
     {"PHOENIX_SECRET", "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD"}, 2),
    ({}, "false", set(), 0),
])
def test_launcher_decides_auth_from_the_secret(env, auth, removed, warns):
    env = dict(env)
    notes = phoenix_launch.resolve(env)
    assert env["PHOENIX_ENABLE_AUTH"] == auth          # always explicit: never Phoenix's host-based default
    assert not removed & env.keys()
    assert all(v.strip() for v in env.values()), "a blank value crash-loops Phoenix (TRUE/FALSE assert, 32-char rule)"
    assert sum("WARNING" in n for n in notes) == warns
    assert all(("s" * 31) not in n and ADMIN_PW not in n for n in notes)


def test_launcher_refuses_a_value_phoenix_would_reject():
    with pytest.raises(SystemExit, match="true or false"):
        phoenix_launch.resolve({"PHOENIX_ENABLE_AUTH": "maybe"})


def test_launcher_execs_phoenix_with_the_resolved_env(monkeypatch):
    seen = []
    monkeypatch.setattr(os, "execv", lambda path, argv: seen.append((path, argv, os.environ["PHOENIX_ENABLE_AUTH"])))
    monkeypatch.setenv("PHOENIX_SECRET", "")
    monkeypatch.setenv("PHOENIX_ENABLE_AUTH", "")
    phoenix_launch.main([])
    assert seen == [(sys.executable, [sys.executable, *phoenix_launch.PHOENIX_ARGV], "false")]
    assert "PHOENIX_SECRET" not in os.environ


def test_compose_runs_phoenix_through_the_launcher_and_passes_the_key_to_the_orchestrator():
    phx = COMPOSE["services"]["scaffold-phoenix"]
    target = phx["entrypoint"][-1]
    assert phx["entrypoint"] == ["python", target]
    assert f"./scripts/phoenix_launch.py:{target}:ro" in phx["volumes"]
    assert tuple(phx["command"]) == phoenix_launch.PHOENIX_ARGV
    env = phx["environment"]
    for want in ("PHOENIX_ENABLE_AUTH=${PHOENIX_ENABLE_AUTH:-}", "PHOENIX_SECRET=${PHOENIX_SECRET:-}",
                 "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD=${PHOENIX_ADMIN_PASSWORD:-}"):
        assert want in env
    assert COMPOSE["services"]["scaffold-orchestrator"]["environment"]["PHOENIX_API_KEY"] == "${PHOENIX_API_KEY:-}"


# ── host scripts: phoenix_api, §17.3071 phoenix_key, §17.3072 retention ──────

def test_env_value_reads_the_environment_then_the_last_env_file_line(no_env_file, monkeypatch):
    no_env_file.write_text('PHOENIX_API_KEY=old\nexport PHOENIX_API_KEY="made-up-quoted"\nOTHER=x\n')
    assert phoenix_api.api_key() == "made-up-quoted"
    monkeypatch.setenv("PHOENIX_API_KEY", "from-env")
    assert phoenix_api.api_key() == "from-env"
    assert phoenix_api.env_value("NOT_THERE") == ""


def test_retention_read_sends_the_key(phoenix, no_env_file, monkeypatch):
    no_env_file.write_text(f"PHOENIX_API_KEY={KEY}\n")
    with redirect_stdout(io.StringIO()) as out:
        assert phoenix_retention.main(["--url", f"{phoenix.url}/graphql"]) == 0
    assert "default retention policy now" in out.getvalue()
    assert [c["authorization"] for c in phoenix.calls] == [f"Bearer {KEY}"]
    assert KEY not in out.getvalue()


def test_retention_without_a_key_names_the_fix(phoenix, no_env_file):
    with pytest.raises(SystemExit, match="make phoenix-key"):
        phoenix_retention.main(["--url", f"{phoenix.url}/graphql"])
    assert phoenix.calls[0]["authorization"] == ""


def test_retention_apply_logs_in_as_the_admin(phoenix, no_env_file):
    no_env_file.write_text(f"PHOENIX_API_KEY={KEY}\nPHOENIX_ADMIN_PASSWORD={ADMIN_PW}\n")
    with redirect_stdout(io.StringIO()) as out:
        assert phoenix_retention.main(["--url", f"{phoenix.url}/graphql", "--apply"]) == 0
    assert "default retention policy set" in out.getvalue()
    paths = [c["path"] for c in phoenix.calls]
    assert paths == ["/graphql", "/auth/login", "/graphql"]
    patch = phoenix.calls[-1]
    assert "made-up-session" in patch["cookie"] and patch["authorization"] == ""


def test_retention_apply_with_only_the_key_reports_phoenix_s_refusal(phoenix, no_env_file):
    no_env_file.write_text(f"PHOENIX_API_KEY={KEY}\n")
    with redirect_stdout(io.StringIO()), pytest.raises(SystemExit, match="Only admin"):
        phoenix_retention.main(["--url", f"{phoenix.url}/graphql", "--apply"])


def test_phoenix_key_mints_with_an_admin_session(phoenix, no_env_file, monkeypatch):
    monkeypatch.setenv("PHOENIX_ADMIN_PASSWORD", ADMIN_PW)
    with redirect_stdout(io.StringIO()) as out:
        assert phoenix_key.main(["--url", phoenix.url]) == 0
    text = out.getvalue()
    assert f"PHOENIX_API_KEY={KEY}" in text and ".env" in text
    assert text.count(KEY) == 1, "the key is shown once"
    login, mint = phoenix.calls
    assert login["path"] == "/auth/login" and json.loads(login["body"])["password"] == ADMIN_PW
    assert mint["path"] == "/v1/system/api_keys" and "made-up-session" in mint["cookie"]
    assert json.loads(mint["body"])["data"]["name"] == phoenix_key.DEFAULT_NAME
    assert ADMIN_PW not in text


@pytest.mark.parametrize("password,match", [
    ("", "PHOENIX_ADMIN_PASSWORD is not set"),
    ("wrong", "does not match"),
])
def test_phoenix_key_fails_with_the_cause(phoenix, no_env_file, monkeypatch, password, match):
    if password:
        monkeypatch.setenv("PHOENIX_ADMIN_PASSWORD", password)
    with redirect_stdout(io.StringIO()) as out, pytest.raises(SystemExit, match=match):
        phoenix_key.main(["--url", phoenix.url])
    assert "PHOENIX_API_KEY=" not in out.getvalue()
    assert all(c["path"] != "/v1/system/api_keys" for c in phoenix.calls)


def test_make_target_and_docs():
    make = (REPO / "Makefile").read_text()
    assert "phoenix-key:" in make and "scripts/phoenix_key.py" in make
    example = (REPO / ".env.example").read_text()
    for name in ("PHOENIX_SECRET", "PHOENIX_ADMIN_PASSWORD", "PHOENIX_ENABLE_AUTH", "PHOENIX_API_KEY"):
        assert f"# {name}=" in example
