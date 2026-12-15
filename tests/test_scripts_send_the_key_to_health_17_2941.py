"""§17.2941 — the host scripts that read /health's detail send X-API-Key, read without sourcing .env and never on argv.

Runs the real scripts/engine_key.sh under bash with the real curl against a local HTTP server that records what
arrives; a PATH shim in front of curl records curl's argv (what `ps` would show)."""
from __future__ import annotations

import http.server
import json
import os
import pathlib
import re
import shutil
import subprocess
import threading

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
HELPER = REPO / "scripts" / "engine_key.sh"

pytestmark = pytest.mark.skipif(shutil.which("curl") is None or shutil.which("bash") is None,
                                reason="needs bash and curl")


@pytest.fixture
def server():
    seen: list[dict] = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append({"path": self.path, "key": self.headers.get("X-API-Key")})
            body = json.dumps({"status": "healthy", "detail": "full" if self.headers.get("X-API-Key") else "liveness"})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", seen
    srv.shutdown()


@pytest.fixture
def curl_shim(tmp_path):
    """A `curl` first on PATH that records its argv and then runs the real curl."""
    real = shutil.which("curl")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "argv.log"
    shim = bindir / "curl"
    shim.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{log}"\nexec "{real}" "$@"\n')
    shim.chmod(0o755)
    return bindir, log


def _run(url, env_file, bindir, env_key=None):
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": os.environ.get("HOME", "/tmp"),
           "SCAFFOLD_ENV_FILE": str(env_file)}
    if env_key is not None:
        env["SCAFFOLD_API_KEY"] = env_key
    script = f'. "{HELPER}"; scaffold_curl -sS --max-time 5 "{url}/health"'
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("line,expected", [
    ('SCAFFOLD_API_KEY=made-up-plain-key', "made-up-plain-key"),
    ('SCAFFOLD_API_KEY="made-up-double-quoted"', "made-up-double-quoted"),
    ("SCAFFOLD_API_KEY='made-up-single-quoted'", "made-up-single-quoted"),
    ('export SCAFFOLD_API_KEY=made-up-exported', "made-up-exported"),
    ('SCAFFOLD_API_KEY=made-up-crlf\r', "made-up-crlf"),
    ('SCAFFOLD_API_KEY=made-up-with=equals', "made-up-with=equals"),
])
def test_the_key_is_read_from_env_file_and_sent_off_argv(server, curl_shim, tmp_path, line, expected):
    url, seen = server
    bindir, log = curl_shim
    env_file = tmp_path / ".env"
    env_file.write_text("POSTGRES_PASSWORD=made-up-pg\nOTHER_SCAFFOLD_API_KEY=not-this-one\n"
                        "SCAFFOLD_API_KEY=an-earlier-line-loses\n" + line + "\nMODEL_X='{\"a\": 1}'\n")
    r = _run(url, env_file, bindir)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["detail"] == "full"
    assert [s["key"] for s in seen] == [expected]
    argv = log.read_text()
    assert "/health" in argv, "the shim must have run (else this test proves nothing)"
    assert expected not in argv and "X-API-Key" not in argv, f"the key reached curl's argv: {argv!r}"


def test_the_environment_wins_over_the_file(server, curl_shim, tmp_path):
    url, seen = server
    bindir, log = curl_shim
    env_file = tmp_path / ".env"
    env_file.write_text("SCAFFOLD_API_KEY=made-up-file-key\n")
    r = _run(url, env_file, bindir, env_key="made-up-env-key")
    assert r.returncode == 0, r.stderr
    assert [s["key"] for s in seen] == ["made-up-env-key"]
    assert "made-up-env-key" not in log.read_text()


def test_no_key_anywhere_sends_no_header(server, curl_shim, tmp_path):
    url, seen = server
    bindir, _ = curl_shim
    r = _run(url, tmp_path / "missing.env", bindir)
    assert r.returncode == 0, r.stderr
    assert [s["key"] for s in seen] == [None]
    assert json.loads(r.stdout)["detail"] == "liveness"


def test_the_helper_never_sources_the_env_file():
    src = HELPER.read_text()
    code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
    assert not re.search(r"(^|[;&|]\s*)(source|\.)\s+\S*env", code, re.M), "the helper must read .env as text"


# The gate: a script that reads /health's detail (`checks`) must fetch /health through scaffold_curl.
_READS_DETAIL = re.compile(r"""\.checks\.|\["checks"\]|\['checks'\]|"checks\"""")
_PLAIN_CURL_HEALTH = re.compile(r"(?<![\w-])curl\b[^\n]*/health\b")


def _violations(text: str) -> list[str]:
    if not _READS_DETAIL.search(text) or "/health" not in text:
        return []
    return [ln.strip() for ln in text.splitlines()
            if _PLAIN_CURL_HEALTH.search(ln) and "scaffold_curl" not in ln and not ln.lstrip().startswith("#")]


def test_the_gate_bites_on_the_pre_fix_shapes():
    old_doctor = ('HEALTH_JSON="$(curl -sf --max-time 5 http://localhost:8000/health 2>/dev/null || true)"\n'
                  'status="$(printf \'%s\' "$HEALTH_JSON" | jq -r ".checks.${sub}.status")"\n')
    old_repop = ('PRE_COUNT="$(curl -sS --max-time 5 "$ORCHESTRATOR_URL/health" \\\n'
                 '    | python3 -c \'import json,sys; print(json.load(sys.stdin)["checks"]["milvus"]["entry_count"])\')"\n')
    liveness_only = 'if curl -sf http://localhost:8000/health >/dev/null; then echo up; fi\n'
    assert len(_violations(old_doctor)) == 1 and len(_violations(old_repop)) == 1
    assert _violations(liveness_only) == []
    assert _violations(old_doctor.replace("$(curl ", "$(scaffold_curl ")) == []


def test_every_script_that_reads_the_detail_sends_the_key():
    files = sorted((REPO / "scripts").glob("*.sh"))
    readers = [f.name for f in files if _READS_DETAIL.search(f.read_text()) and "/health" in f.read_text()]
    assert {"doctor.sh", "repopulate_kb.sh", "repopulate_kb_tier_a.sh"} <= set(readers), readers
    bad = {f.name: v for f in files if (v := _violations(f.read_text()))}
    assert bad == {}, bad
    for name in readers:
        text = (REPO / "scripts" / name).read_text()
        assert "engine_key.sh" in text, name
        assert not re.search(r'-H\s+"X-Api?-Key:\s*\$', text, re.I), f"{name} still puts the key on argv"


def test_make_health_sends_the_key():
    mk = (REPO / "Makefile").read_text()
    recipe = mk.split("\nhealth:", 1)[1].split("\n\n", 1)[0]
    assert "scaffold_curl" in recipe and "engine_key.sh" in recipe
