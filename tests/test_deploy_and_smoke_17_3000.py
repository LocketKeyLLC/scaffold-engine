"""§17.3000 — `make deploy` brings every service of every running compose profile onto the checkout, then a smoke
test proves it.

The real scripts (scripts/deploy.sh, deploy_smoke.sh, deploy_lib.sh, deploy_helper.py, engine_key.sh,
assist_inflight_check.sh, predeploy_dump.sh) run under bash in a scratch copy of the repo layout, with `docker` and
`curl` stand-ins first on PATH. The stand-ins answer from a state file and record every call. The compose model they
hand back is built from the repo's real docker-compose.yml, so a service or profile added there is in the fixture."""
from __future__ import annotations

import http.server
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading

import pytest
import yaml

REPO = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = ("deploy.sh", "deploy_smoke.sh", "deploy_lib.sh", "deploy_helper.py", "engine_key.sh",
           "assist_inflight_check.sh", "predeploy_dump.sh", "engine_version.sh", "lan_setup.sh", "scaffold_lan_name.sh",
           "phoenix_auth.py", "phoenix_api.py", "phoenix_key.py",   # §17.3190 deploy turns Phoenix's sign-in on
           "pipelines_auth_check.sh",   # §17.3202 the pipelines server answers only with its key
           "pipelines_key_check.sh", "pipelines_valves_scrub.py")   # §17.3232/3233 the pipelines hold no master key
KEY = "made-up-deploy-smoke-key-7f3a"
PIPES_KEY = "made-up-pipelines-key-3e8b1c"
#: §17.3233 — GET /admin/frontdoor/owui on an install where Open WebUI holds its own key (shared mode)
FD_SHARED = {"mode": "shared", "on": False, "pipelines_token_configured": True, "key_readable": False, "key_id": None,
             "shared_key_id": 7, "shared_key_readable": True, "shared_key_collected_at": "2026-12-19T10:00:00+00:00"}
#: §17.3060 — the commit the rig's engine reports; the scratch repo is not a checkout, so it is told this one
COMMIT = "0123456789abcdef0123456789abcdef01234567"

BASH = shutil.which("bash") or "/bin/bash"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

sys.path.insert(0, str(REPO / "scripts"))
import deploy_helper as dh  # noqa: E402

# ── stand-ins ────────────────────────────────────────────────────────────────

_FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_STATE"]))
args = sys.argv[1:]
rec = {"argv": args, "env": {k: v for k, v in os.environ.items()
       if k.startswith("SCAFFOLD_CTXHASH_") or k in ("VERILATOR_MAKE_JOBS", "SCAFFOLD_API_KEY",
                                                       "ENGINE_COMMIT", "ENGINE_VERSION")}}
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"docker": rec}) + "\n")
cs = state["containers"]
if args[0] == "compose":
    if "config" in args:
        print(json.dumps(state["model"]))
    if "build" in args and state.get("build_fail"):
        sys.exit(1)
    sys.exit(0)
if args[0] == "ps":
    fmt = args[args.index("--format") + 1]
    for name, c in cs.items():
        print(name if ".Names" in fmt else c["service"])
    sys.exit(0)
if args[0] == "inspect":
    c = cs.get(args[-1])
    if c is None:
        print("[]"); sys.exit(1)
    st = {"Status": c["status"], "StartedAt": "2026-12-15T10:00:00Z"}
    if c.get("health"):
        st["Health"] = {"Status": c["health"]}
    print(json.dumps([{"State": st, "Config": {"Image": c["image"]}}]))
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    img = args[-1]
    if img not in state["image_labels"]:
        sys.exit(1)
    print(state["image_labels"][img]); sys.exit(0)
if args[:2] == ["volume", "inspect"]:
    sys.exit(0 if args[-1] in state["volumes"] else 1)
if args[0] == "exec":
    cmd = " ".join(args[2:])
    if cmd == "printenv SCAFFOLD_API_KEY" and args[1] == "open-webui-pipelines":   # §17.3233: set at all?
        sys.exit(0 if state.get("pipes_master_env") else 1)
    if "frontdoor/owui/credential" in cmd:            # §17.3233: the pipelines collect their key (mode + role only)
        print(state.get("collect", "OK shared admin")); sys.exit(0)
    if "assist_turn_runs" in cmd:
        print(state.get("inflight", 0)); sys.exit(0)
    if "alembic_version" in cmd:
        print(state["db_head"]); sys.exit(0)
    if "pg_dump" in cmd:
        sys.stdout.write("PGDMP-made-up"); sys.exit(0)
    sys.exit(0 if state["probe_ok"].get(args[1], True) else 1)
if args[0] == "logs":
    sys.stdout.write(state["orch_log"]); sys.exit(0)
if args[0] in ("stop", "start"):
    sys.exit(0)
if args[0] == "run":
    if state.get("run_fail"):
        sys.exit(1)
    sys.stdout.write("made-up-tar-bytes"); sys.exit(0)
sys.exit(0)
'''

_FAKE_CURL = r'''#!/usr/bin/env python3
import json, os, sys
from urllib.parse import urlsplit
state = json.load(open(os.environ["FAKE_STATE"]))
args = sys.argv[1:]
headers, out, wfmt, url, data = [], None, None, None, None
i = 0
while i < len(args):
    a = args[i]
    if a == "-H":
        h = args[i + 1]; i += 1
        headers += sys.stdin.read().splitlines() if h == "@-" else [h]
    elif a == "-o":
        out = args[i + 1]; i += 1
    elif a == "-w":
        wfmt = args[i + 1]; i += 1
    elif a == "--max-time":
        i += 1
    elif a == "--data-binary":
        data = args[i + 1]; i += 1
    elif a.startswith("http"):
        url = a
    i += 1
keyed = any(h.lower().startswith("x-api-key:") for h in headers)
bearer = next((h.split(" ", 2)[2] for h in headers if h.lower().startswith("authorization: bearer ")), "")
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"curl": {"argv": args, "keyed": keyed, "bearer": bool(bearer), "url": url}}) + "\n")
u = urlsplit(url)
k = u.netloc + u.path + ("#key" if keyed and (u.netloc + u.path + "#key") in state["http"] else "")
if bearer and (u.netloc + u.path + "#bearer:" + bearer) in state["http"]:
    k = u.netloc + u.path + "#bearer:" + bearer
code, body = state["http"].get(k, [404, ""])
if out != "/dev/null":
    sys.stdout.write(body)
if wfmt:
    sys.stdout.write(str(code))
'''


def _interp(text: str) -> str:
    def sub(m: re.Match) -> str:
        inner = m.group(1)
        for sep in (":-", ":?", "-", "?"):
            if sep in inner:
                name, rest = inner.split(sep, 1)
                return rest if sep in (":-", "-") else "made-up"
        return ""
    return re.sub(r"\$\{([^}]+)\}", sub, text)


def _model(root: pathlib.Path) -> dict:
    """What `docker compose --profile '*' config --format json` gives, from the repo's own docker-compose.yml."""
    raw = yaml.safe_load(_interp((REPO / "docker-compose.yml").read_text()))
    services = {}
    for name, svc in raw["services"].items():
        out = {k: svc[k] for k in ("image", "container_name", "profiles", "healthcheck") if k in svc}
        if "build" in svc:
            b = dict(svc["build"])
            b["context"] = str((root / b.get("context", ".")).resolve())
            out["build"] = b
        services[name] = out
    return {"name": "scaffold-engine", "services": services}


def _healthy_state(root: pathlib.Path, model: dict) -> dict:
    present = {"open-webui": "owui", "pipelines": "owui", "scaffold-ntfy": "alerts",
               "scaffold-phoenix": "observability", "scaffold-coderunner": "sandbox"}
    containers, labels = {}, {}
    for name, svc in model["services"].items():
        if svc.get("profiles") and name not in present:
            continue
        containers[svc.get("container_name", name)] = {
            "service": name, "status": "running", "image": svc["image"],
            "health": "healthy" if svc.get("healthcheck") else None}
        if "build" in svc:
            ctx = pathlib.Path(svc["build"]["context"])
            labels[svc["image"]] = dh.context_hash(ctx) if ctx != root.resolve() else ""
    owui_tag = dh.image_tag(model["services"]["open-webui"]["image"])
    ui = dh.ui_build((REPO / "app/ui/static/prefs.js").read_text())
    return {
        "model": model, "containers": containers, "image_labels": labels, "volumes": ["open-webui"],
        "db_head": dh.alembic_heads(REPO / "alembic/versions")[0], "probe_ok": {}, "inflight": 0,
        "orch_log": '{"event": "startup complete", "level": "info"}\n',
        "http": {
            "orch:8000/health#key": [200, json.dumps({"status": "healthy", "detail": "full", "auth_enabled": True,
                                                      "engine": {"version": "v1.7.0", "commit": COMMIT,
                                                                 "dirty": False}})],
            "orch:8000/health": [200, json.dumps({"status": "healthy", "detail": "liveness", "auth_enabled": True})],
            "orch:8000/ui/static/prefs.js": [200, f'export const UI_BUILD = "{ui}";\n'],
            "owui:3000/api/version": [200, json.dumps({"version": owui_tag})],
            "phoenix:6006/v1/traces": [200, ""],
            "ntfy:8095/v1/health": [200, json.dumps({"healthy": True})],
            # §17.3202 — the gated pipelines server: 401 without its key (both route shapes), 200 with it
            "pipes:9099/scaffold_router/valves": [401, '{"detail": "Not authenticated"}'],
            "pipes:9099/v1/scaffold_router/valves": [401, '{"detail": "Not authenticated"}'],
            f"pipes:9099/scaffold_router/valves#bearer:{PIPES_KEY}": [200, "{}"],
            # §17.3233 — the engine holds Open WebUI's own key (shared mode)
            "orch:8000/admin/frontdoor/owui#key": [200, json.dumps(FD_SHARED)],
        },
    }


@pytest.fixture
def rig(tmp_path):
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    for s in SCRIPTS:
        shutil.copy2(REPO / "scripts" / s, root / "scripts" / s)
    shutil.copytree(REPO / "alembic" / "versions", root / "alembic" / "versions",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (root / "app/ui/static").mkdir(parents=True)
    shutil.copy2(REPO / "app/ui/static/prefs.js", root / "app/ui/static/prefs.js")
    # each docker/<sidecar>/ build context named in docker-compose.yml, with made-up content (docker/ itself is not
    # mounted into the test container; only its hash is compared)
    for ctx in re.findall(r"context: \./(docker/[a-z0-9_-]+)", (REPO / "docker-compose.yml").read_text()):
        (root / ctx).mkdir(parents=True, exist_ok=True)
        (root / ctx / "Dockerfile").write_text(f"FROM scratch\n# made-up {ctx}\n")
    (root / ".env").write_text(f'SCAFFOLD_API_KEY="{KEY}"\nCOMPOSE_PROFILES=owui,alerts\nPOSTGRES_USER=scaffold\n'
                               f'OPENWEBUI_PIPELINES_KEY={PIPES_KEY}\n')
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("docker", _FAKE_DOCKER), ("curl", _FAKE_CURL)):
        (bindir / name).write_text(body.replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1))
        (bindir / name).chmod(0o755)
    model = _model(root)
    state = _healthy_state(root, model)

    class Rig:
        def __init__(self):
            self.root, self.state, self.log = root, state, tmp_path / "calls.jsonl"

        def run(self, script: str, *args: str, **env: str) -> subprocess.CompletedProcess:
            sf = tmp_path / "state.json"
            sf.write_text(json.dumps(self.state))
            self.log.write_text("")
            e = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path), "FAKE_STATE": str(sf),
                 "FAKE_LOG": str(self.log), "API_URL": "http://orch:8000", "OWUI_URL": "http://owui:3000",
                 "PHOENIX_URL": "http://phoenix:6006", "NTFY_URL": "http://ntfy:8095", "SMOKE_WAIT_S": "0",
                 "PIPELINES_URL": "http://pipes:9099",
                 "SMOKE_POLL_S": "0", "ENGINE_COMMIT": COMMIT,
                 # §17.3190 — the automatic Phoenix sign-in step has its own tests below; elsewhere it is off
                 "PHOENIX_AUTH_AUTO": "false", **env}
            # fixed argv: bash on a script this fixture copied from the repo
            return subprocess.run([BASH, str(root / "scripts" / script), *args],  # noqa: S603
                                  env=e, capture_output=True, text=True, timeout=120)

        def calls(self, tool: str) -> list[dict]:
            return [json.loads(x)[tool] for x in self.log.read_text().splitlines() if tool in json.loads(x)]

        def compose(self, verb: str) -> list[dict]:
            return [c for c in self.calls("docker") if c["argv"][0] == "compose" and verb in c["argv"]]

    return Rig()


def _lines(out: str, word: str) -> list[str]:
    return [ln for ln in out.splitlines() if ln.startswith(word)]


# ── syntax ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("script", [s for s in SCRIPTS if s.endswith(".sh")])
def test_every_deploy_script_parses_under_bash_n(script):
    r = subprocess.run([BASH, "-n", str(REPO / "scripts" / script)],  # noqa: S603 — fixed argv, repo script
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ── the smoke test ───────────────────────────────────────────────────────────

def test_a_healthy_stack_passes_every_line_and_the_key_never_reaches_argv(rig):
    r = rig.run("deploy_smoke.sh", "--since", "2026-12-15T10:00:00Z")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not _lines(r.stdout, "FAIL")
    passes = "\n".join(_lines(r.stdout, "PASS"))
    for want in ("container open-webui", "container scaffold-phoenix", "container scaffold-ntfy",
                 "container scaffold-coderunner", "container scaffold-verilator", "with key: healthy",
                 "without key: liveness", "alembic_version", "UI_BUILD", "open-webui /api/version",
                 "phoenix: no 401", "phoenix: test span", "ntfy /v1/health", "sidecar scaffold-ngspice",
                 "sidecar scaffold-symbiyosys", "sidecar scaffold-rehearsal", "no ERROR lines",
                 f"engine commit: {COMMIT}", "pipelines: GET /scaffold_router/valves without the key is refused",
                 "pipelines: GET /v1/scaffold_router/valves without the key is refused",
                 "with a wrong key is refused", "with OPENWEBUI_PIPELINES_KEY answers 200",
                 # §17.3233 — and the pipelines hold no master key, but a working key of their own
                 "container's environment holds no SCAFFOLD_API_KEY", "holds the engine's master key",
                 "Open WebUI uses its own engine key #7", "collected their own engine key from inside the container"):
        assert want in passes, want
    curls = rig.calls("curl")
    assert curls and all(KEY not in " ".join(c["argv"]) and PIPES_KEY not in " ".join(c["argv"]) for c in curls)
    assert PIPES_KEY not in r.stdout + r.stderr
    assert any(c["keyed"] and c["url"].endswith("/health") for c in curls)
    assert any(not c["keyed"] and c["url"].endswith("/health") for c in curls)
    # observability is not in COMPOSE_PROFILES: it was found from the phoenix container
    assert "observability" in r.stdout.splitlines()[0]


@pytest.mark.parametrize("path", ["scaffold_router/valves", "v1/scaffold_router/valves"])
def test_an_open_pipelines_server_fails_the_smoke(rig, path):
    """§17.3202 — the pre-§17.3200 upstream: the valves answer without a key."""
    rig.state["http"][f"pipes:9099/{path}"] = [200, "{}"]
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 1
    fails = "\n".join(_lines(r.stdout, "FAIL"))
    assert f"GET /{path} without the key answered 200" in fails, r.stdout


def test_a_pipelines_server_with_another_key_fails_the_smoke(rig):
    del rig.state["http"][f"pipes:9099/scaffold_router/valves#bearer:{PIPES_KEY}"]
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 1 and "runs with another key" in r.stdout


def test_the_pipelines_check_is_skipped_without_the_owui_profile(rig):
    for cn in [cn for cn, c in rig.state["containers"].items() if c["service"] in ("pipelines", "open-webui")]:
        del rig.state["containers"][cn]
    r = rig.run("deploy_smoke.sh", COMPOSE_PROFILES="alerts")
    assert "----  pipelines: owui profile not running" in r.stdout, r.stdout
    assert not [c for c in rig.calls("curl") if "pipes:9099" in (c["url"] or "")]


def test_a_planted_span_401_fails_the_smoke(rig):
    rig.state["orch_log"] += ('{"event": "Failed to export spans batch code: 401, reason: Unauthorized", '
                              '"logger": "opentelemetry.exporter.otlp.proto.http.trace_exporter", "level": "error"}\n')
    rig.state["http"]["phoenix:6006/v1/traces"] = [401, "Unauthorized"]
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 1
    fails = "\n".join(_lines(r.stdout, "FAIL"))
    assert "phoenix: 1 'Failed to export spans" in fails
    assert "test span POST /v1/traces → 401" in fails
    assert "ERROR line(s)" in fails


PHX_KEY = "made-up-phoenix-system-key-5d1e"


def _phoenix_auth_on(rig, accepted_key: str = PHX_KEY) -> None:
    """Phoenix with auth on (§17.3073): unauthenticated spans 401, the minted key's spans 200."""
    rig.state["http"]["phoenix:6006/v1/traces"] = [401, "Unauthorized"]
    rig.state["http"][f"phoenix:6006/v1/traces#bearer:{accepted_key}"] = [200, ""]


def _phoenix_posts(rig) -> list[dict]:
    return [c for c in rig.calls("curl") if c["url"].endswith("/v1/traces")]


def test_phoenix_with_auth_passes_when_the_key_is_configured_and_it_never_reaches_argv(rig):
    _phoenix_auth_on(rig)
    with open(rig.root / ".env", "a") as f:
        f.write(f'PHOENIX_API_KEY="{PHX_KEY}"\n')
    r = rig.run("deploy_smoke.sh")
    assert "PASS  phoenix: test span POST /v1/traces (with PHOENIX_API_KEY) → 200" in r.stdout, r.stdout
    (post,) = _phoenix_posts(rig)
    assert post["bearer"] and PHX_KEY not in " ".join(post["argv"])


@pytest.mark.parametrize("env_line,expect", [
    ("", "→ 401: Phoenix runs with auth on and no PHOENIX_API_KEY is set (make phoenix-key)"),
    ('PHOENIX_API_KEY="made-up-revoked-key"\n', "(with PHOENIX_API_KEY) → 401: the key was refused"),
])
def test_phoenix_with_auth_still_fails_on_a_401(rig, env_line, expect):
    _phoenix_auth_on(rig)
    with open(rig.root / ".env", "a") as f:
        f.write(env_line)
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 1
    assert any(expect in ln for ln in _lines(r.stdout, "FAIL")), r.stdout
    (post,) = _phoenix_posts(rig)
    assert post["bearer"] == bool(env_line)


def test_a_stopped_container_fails_the_smoke(rig):
    rig.state["containers"]["open-webui"]["status"] = "exited"
    rig.state["containers"]["open-webui"]["health"] = "unhealthy"
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 1
    assert "FAIL  container open-webui: exited / unhealthy" in r.stdout


def test_a_removed_container_fails_the_smoke(rig):
    del rig.state["containers"]["scaffold-ntfy"]
    # ntfy's profile stays active through COMPOSE_PROFILES=alerts in .env
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 1
    assert "FAIL  container scaffold-ntfy: missing / missing" in r.stdout


@pytest.mark.parametrize("plant,expect", [
    (lambda s: s.update(db_head="0019_g6_undo_model_change_sets"), "alembic_version: database 0019"),
    (lambda s: s["http"].update({"orch:8000/ui/static/prefs.js": [200, 'export const UI_BUILD = "r1";']}),
     "UI_BUILD served r1"),
    (lambda s: s["http"].update({"owui:3000/api/version": [200, '{"version": "0.13.5"}']}),
     "open-webui /api/version 0.13.5"),
    (lambda s: s["http"].update({"orch:8000/health#key": [200, '{"status": "degraded", "detail": "full"}']}),
     "with key: status=degraded"),
    (lambda s: s["http"].update({"orch:8000/health": [200, '{"status": "healthy", "detail": "full", '
                                                           '"auth_enabled": true}']}),
     "without key: status=healthy detail=full"),
    (lambda s: s["http"].update({"ntfy:8095/v1/health": [200, '{"healthy": false}']}), "ntfy /v1/health: false"),
    (lambda s: s["probe_ok"].update({"scaffold-verilator": False}), "sidecar scaffold-verilator"),
    (lambda s: s.update(orch_log='{"event": "boom", "level": "critical"}\n'), "1 ERROR line(s)"),
    (lambda s: s["containers"]["scaffold-orchestrator"].update(health="unhealthy"),
     "container scaffold-orchestrator: running / unhealthy"),
])
def test_each_check_bites(rig, plant, expect):
    plant(rig.state)
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 1, r.stdout
    assert any(expect in ln for ln in _lines(r.stdout, "FAIL")), r.stdout


def test_a_smoke_without_a_key_fails_rather_than_passing_on_liveness(rig):
    (rig.root / ".env").write_text("COMPOSE_PROFILES=owui,alerts\n")
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 1
    assert "FAIL  orchestrator /health with key: no API key" in r.stdout


def test_profiles_with_no_container_and_not_in_compose_profiles_are_skipped(rig):
    for cn in ("scaffold-phoenix", "scaffold-coderunner"):
        del rig.state["containers"][cn]
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 0, r.stdout
    assert "----  phoenix: observability profile not running" in r.stdout
    assert "scaffold-coderunner" not in r.stdout


# ── make deploy ──────────────────────────────────────────────────────────────

def test_deploy_recreates_every_running_profile_and_builds_only_changed_sidecars(rig):
    # verilator's tree changed since its image was built; the other docker/* sidecars did not
    rig.state["image_labels"]["scaffold-verilator:local"] = "0" * 64
    r = rig.run("deploy.sh", SKIP_SMOKE="1")
    assert r.returncode == 0, r.stdout + r.stderr

    ups = rig.compose("up")
    assert ups, r.stdout
    final = ups[-1]["argv"]
    profiles = sorted(final[i + 1] for i, a in enumerate(final) if a == "--profile")
    assert profiles == ["alerts", "observability", "owui", "sandbox"]
    assert final[-3:] == ["up", "-d", "--no-build"]          # every service of those profiles
    assert ups[0]["argv"][-2:] == ["scaffold-enginetest", "scaffold-rehearsal"] or \
        ups[0]["argv"][-2:] == ["scaffold-rehearsal", "scaffold-enginetest"]

    pulls = rig.compose("pull")
    pulled = set(pulls[0]["argv"][pulls[0]["argv"].index("--quiet") + 1:])
    assert {"open-webui", "scaffold-phoenix", "scaffold-ntfy", "scaffold-postgres", "pipelines"} <= pulled
    assert not pulled & {"scaffold-orchestrator", "scaffold-verilator", "reranker", "queue"}

    builds = rig.compose("build")
    assert len(builds) == 1
    built = set(builds[0]["argv"][builds[0]["argv"].index("build") + 1:])
    assert built == {"scaffold-orchestrator", "scaffold-enginetest", "scaffold-verilator"}
    env = builds[0]["env"]
    assert env["VERILATOR_MAKE_JOBS"] == "1"
    assert env["SCAFFOLD_CTXHASH_SCAFFOLD_VERILATOR"] == dh.context_hash(rig.root / "docker" / "verilator")
    assert all("SCAFFOLD_API_KEY" not in c["env"] for c in rig.compose(""))
    # the pre-deploy dump ran first
    assert list((rig.root / ".backups" / "predeploy").glob("*.dump"))


def test_a_new_open_webui_image_backs_up_the_volume_first(rig):
    rig.state["containers"]["open-webui"]["image"] = "ghcr.io/open-webui/open-webui:v0.13.5@sha256:" + "a" * 64
    r = rig.run("deploy.sh", SKIP_SMOKE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    docker = [c["argv"] for c in rig.calls("docker")]
    stop = docker.index(["stop", "open-webui"])
    run = next(i for i, a in enumerate(docker) if a[0] == "run")
    up = next(i for i, a in enumerate(docker) if a[0] == "compose" and "up" in a)
    assert stop < run < up
    assert "open-webui:/data:ro" in docker[run] and docker[run][docker[run].index("--entrypoint") + 1] == "tar"
    backups = list((rig.root / ".backups" / "owui").glob("*_open-webui.tar.gz"))
    assert len(backups) == 1 and backups[0].read_text() == "made-up-tar-bytes"
    assert oct(backups[0].stat().st_mode & 0o777) == "0o600"


def test_an_unchanged_open_webui_image_is_not_backed_up(rig):
    r = rig.run("deploy.sh", SKIP_SMOKE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not [c for c in rig.calls("docker") if c["argv"][0] in ("run", "stop")]


def test_a_failed_open_webui_backup_stops_the_deploy_before_anything_is_recreated(rig):
    rig.state["containers"]["open-webui"]["image"] = "ghcr.io/open-webui/open-webui:v0.13.5"
    rig.state["run_fail"] = True
    r = rig.run("deploy.sh", SKIP_SMOKE="1")
    assert r.returncode == 1
    assert "volume backup FAILED" in r.stderr
    assert not rig.compose("up")
    assert ["start", "open-webui"] in [c["argv"] for c in rig.calls("docker")]


def test_in_flight_assist_turns_refuse_the_deploy(rig):
    rig.state["inflight"] = 2
    r = rig.run("deploy.sh", SKIP_SMOKE="1")
    assert r.returncode == 1 and "IN FLIGHT" in r.stdout
    assert not rig.compose("config") and not rig.compose("up")
    r = rig.run("deploy.sh", SKIP_SMOKE="1", FORCE_DEPLOY="1")
    assert r.returncode == 0, r.stdout + r.stderr


def test_deploy_ends_with_the_smoke_and_returns_its_status(rig):
    rig.state["containers"]["scaffold-phoenix"]["status"] = "exited"
    r = rig.run("deploy.sh")
    assert r.returncode == 1
    assert "FAIL  container scaffold-phoenix: exited" in r.stdout


# ── wiring ───────────────────────────────────────────────────────────────────

def test_make_deploy_runs_the_deploy_script_and_make_build_shares_the_in_flight_check():
    mk = (REPO / "Makefile").read_text()
    deploy = mk.split("\ndeploy:", 1)[1].split("\n\n", 1)[0]
    assert "scripts/deploy.sh" in deploy
    build = mk.split("\nbuild:", 1)[1].split("\n\n", 1)[0]
    assert "scripts/assist_inflight_check.sh" in build and "assist_turn_runs" not in build
    assert "deploy-smoke:" in mk and "scripts/deploy_smoke.sh" in mk


def test_every_docker_context_service_stamps_its_context_hash():
    """deploy.sh rebuilds a docker/<x>/ service only when the hash on its image differs; a service whose build
    carried no label would be rebuilt on every deploy, and one whose label read the wrong variable never."""
    raw = yaml.safe_load((REPO / "docker-compose.yml").read_text())
    ctx_services = {n: s for n, s in raw["services"].items()
                    if "build" in s and s["build"].get("context", ".").startswith("./docker/")}
    assert len(ctx_services) >= 5
    for name, svc in ctx_services.items():
        var = "SCAFFOLD_CTXHASH_" + name.upper().replace("-", "_")
        assert svc["build"].get("labels", {}).get("scaffold.build-context-hash") == "${" + var + ":-}", name


# ── helper units ─────────────────────────────────────────────────────────────

def test_context_hash_tracks_content_and_names_but_not_bytecode(tmp_path):
    d = tmp_path / "ctx"
    (d / "sub").mkdir(parents=True)
    (d / "a.py").write_text("x = 1\n")
    (d / "sub" / "b.txt").write_text("b")
    h0 = dh.context_hash(d)
    (d / "__pycache__").mkdir()
    (d / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"junk")
    assert dh.context_hash(d) == h0
    (d / "a.py").write_text("x = 2\n")
    h1 = dh.context_hash(d)
    assert h1 != h0
    (d / "sub" / "b.txt").rename(d / "sub" / "c.txt")
    assert dh.context_hash(d) != h1


def test_profiles_come_from_compose_profiles_and_every_present_container():
    model = {"services": {"a": {}, "w": {"profiles": ["owui"]}, "p": {"profiles": ["observability"]},
                          "c": {"profiles": ["sandbox"]}, "q": {"profiles": ["queue"]}}}
    assert dh.active_profiles(model, ["a", "p", "c"], "owui,alerts") == ["alerts", "observability", "owui",
                                                                         "sandbox"]
    assert dh.active_profiles(model, [], "") == []


def test_image_tag_and_alembic_head():
    assert dh.image_tag("ghcr.io/open-webui/open-webui:v0.14.0@sha256:" + "b" * 64) == "0.14.0"
    assert dh.image_tag("arizephoenix/phoenix@sha256:" + "c" * 64) == ""
    assert dh.image_tag("registry.local:5000/x/y:main") == "main"
    assert dh.alembic_heads(REPO / "alembic" / "versions") == [
        re.search(r'heads == \["([^"]+)"\]', (REPO / "tests/test_alembic.py").read_text()).group(1)]


def test_the_test_span_is_a_valid_otlp_request():
    pb = pytest.importorskip("opentelemetry.proto.collector.trace.v1.trace_service_pb2")
    req = pb.ExportTraceServiceRequest()
    req.ParseFromString(dh.otlp_span())
    span = req.resource_spans[0].scope_spans[0].spans[0]
    assert span.name == "deploy_smoke" and len(span.trace_id) == 16 and len(span.span_id) == 8
    assert span.end_time_unix_nano > span.start_time_unix_nano
    attrs = {kv.key: kv.value.string_value for kv in req.resource_spans[0].resource.attributes}
    assert attrs["openinference.project.name"] == "deploy-smoke"


# ── §17.3060: the running engine is the deployed commit ──────────────────────

@pytest.mark.parametrize("engine,expect", [
    ({"version": "v1.6.1", "commit": "f" * 40, "dirty": False}, f"running {'f' * 40} != deployed HEAD {COMMIT}"),
    ({"version": "unknown", "commit": "unknown", "dirty": False}, f"running unknown != deployed HEAD {COMMIT}"),
    (None, f"running ? != deployed HEAD {COMMIT}"),
])
def test_a_running_engine_on_another_commit_fails_the_smoke(rig, engine, expect):
    body = {"status": "healthy", "detail": "full", "auth_enabled": True}
    if engine is not None:
        body["engine"] = engine
    rig.state["http"]["orch:8000/health#key"] = [200, json.dumps(body)]
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 1, r.stdout
    assert any(expect in ln for ln in _lines(r.stdout, "FAIL  engine commit")), r.stdout


def test_a_smoke_with_nothing_to_compare_to_fails(rig):
    r = rig.run("deploy_smoke.sh", ENGINE_COMMIT="")
    assert r.returncode == 1
    assert "FAIL  engine commit: this is not a checkout and ENGINE_COMMIT is unset" in r.stdout


def test_deploy_passes_the_engine_commit_to_the_image_build(rig):
    r = rig.run("deploy.sh", SKIP_SMOKE="1", SKIP_PREDEPLOY_DUMP="1", ENGINE_VERSION="v9.9.9-made-up")
    assert r.returncode == 0, r.stdout + r.stderr
    builds = rig.compose("build")
    assert builds, "deploy built nothing"
    for b in builds:
        assert b["env"].get("ENGINE_COMMIT") == COMMIT and b["env"].get("ENGINE_VERSION") == "v9.9.9-made-up", b
    assert f"commit {COMMIT}; version v9.9.9-made-up" in r.stdout


# ── §17.3190 make deploy turns Phoenix's sign-in on by itself ────────────────────────────────────────────────────────
# A stub Phoenix on loopback answers like the real one (tests/test_phoenix_auth_17_3070.py checked those shapes
# against arizephoenix/phoenix 23): /auth/login sets the session cookie, /v1/system/api_keys needs that session. Like
# the real container recreated by `up -d`, it takes its admin password from the .env compose passes it
# (PHOENIX_ADMIN_PASSWORD → PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD), read at login time.
PHX_MINTED = "made-up-minted-phoenix-key-3190"


class _PhoenixForDeploy(http.server.BaseHTTPRequestHandler):
    env_path: pathlib.Path
    calls: list
    refuse_login: bool = False

    def log_message(self, *a) -> None:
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
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.calls.append(self.path)
        if self.path == "/auth/login":
            want = re.findall(r"^PHOENIX_ADMIN_PASSWORD=(.*)$", self.env_path.read_text(), re.M)
            creds = json.loads(body)
            if not self.refuse_login and want and creds == {"email": "admin@localhost", "password": want[-1]}:
                return self._answer(204, None, {"Set-Cookie": "phoenix-access-token=made-up; Path=/"})
            return self._answer(401, {"detail": "Invalid email and/or password"})
        if self.path == "/v1/system/api_keys" and "phoenix-access-token=made-up" in (self.headers.get("Cookie") or ""):
            return self._answer(201, {"data": {"id": "k1", "name": "scaffold-orchestrator", "key": PHX_MINTED}})
        return self._answer(401, {"detail": "Unauthorized"})


@pytest.fixture
def phx(rig):
    handler = type("H", (_PhoenixForDeploy,), {"env_path": rig.root / ".env", "calls": []})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield type("P", (), {"url": f"http://127.0.0.1:{srv.server_address[1]}", "handler": handler})()
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(5)


def _deploy_phx(rig, phx, **env):
    return rig.run("deploy.sh", SKIP_SMOKE="1", SKIP_PREDEPLOY_DUMP="1", PHOENIX_AUTH_AUTO="true",
                   PHOENIX_URL=phx.url, PHOENIX_AUTH_WAIT_S="0", **env)


def _env_backups(rig) -> list[pathlib.Path]:
    d = rig.root / ".backups" / "env"
    return sorted(d.glob("*.env")) if d.is_dir() else []


def _ups(rig) -> list[list[str]]:
    return [c["argv"][c["argv"].index("up"):] for c in rig.compose("up")]


def test_deploy_protects_phoenix_mints_the_key_and_recreates_the_orchestrator_printing_no_secret(rig, phx):
    before = (rig.root / ".env").read_bytes()
    r = _deploy_phx(rig, phx)
    assert r.returncode == 0, r.stdout + r.stderr
    text = (rig.root / ".env").read_text()
    secret = re.findall(r"^PHOENIX_SECRET=(.*)$", text, re.M)
    password = re.findall(r"^PHOENIX_ADMIN_PASSWORD=(.*)$", text, re.M)
    assert len(secret) == 1 and re.fullmatch(r"[0-9a-f]{64}", secret[0]) and re.search(r"\d", secret[0])
    assert len(password) == 1 and len(password[0]) >= 20
    assert re.findall(r"^PHOENIX_API_KEY=(.*)$", text, re.M) == [PHX_MINTED]
    assert text.startswith(before.decode()), "existing lines are kept as they were"
    for value in (secret[0], password[0], PHX_MINTED):
        assert value not in r.stdout + r.stderr, "a secret reached the deploy output"
    assert (rig.root / ".env").stat().st_mode & 0o777 == 0o600
    backups = _env_backups(rig)
    # two backups can share a second; their names then sort by the random suffix, so look for the pre-image by content
    assert len(backups) == 2 and before in [b.read_bytes() for b in backups]
    assert all(b.stat().st_mode & 0o777 == 0o600 for b in backups)
    # the secrets were in .env BEFORE the stack's recreate (so Phoenix came back protected), the key after
    out = r.stdout
    assert out.index("added PHOENIX_ADMIN_PASSWORD PHOENIX_SECRET") < out.index("up: every service") < \
        out.index("phoenix_auth: minted")
    assert _ups(rig)[-1] == ["up", "-d", "--no-build", "scaffold-orchestrator"]
    assert phx.handler.calls == ["/auth/login", "/v1/system/api_keys"]
    assert not (rig.root / ".backups/env/phoenix_auth.failed").exists()


def test_a_failed_mint_puts_env_back_restarts_phoenix_open_and_is_not_retried_every_deploy(rig, phx):
    before = (rig.root / ".env").read_bytes()
    phx.handler.refuse_login = True
    r = _deploy_phx(rig, phx)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (rig.root / ".env").read_bytes() == before, ".env is exactly as it was"
    assert "putting .env back" in r.stdout and "could not mint the Phoenix key" in r.stdout
    assert _ups(rig)[-1] == ["up", "-d", "--no-build", "scaffold-phoenix", "scaffold-orchestrator"]
    assert (rig.root / ".backups/env/phoenix_auth.failed").exists()
    n = len(_env_backups(rig))
    phx.handler.refuse_login = False
    r2 = _deploy_phx(rig, phx)
    assert r2.returncode == 0 and "not retried here" in r2.stdout and "make phoenix-auth" in r2.stdout
    assert (rig.root / ".env").read_bytes() == before and len(_env_backups(rig)) == n


@pytest.mark.parametrize("env_lines,expect", [
    ("PHOENIX_ENABLE_AUTH=false\n", "opted-out"),
    (f"PHOENIX_SECRET={'a1' * 20}\nPHOENIX_ADMIN_PASSWORD=made-up-pw\nPHOENIX_API_KEY=made-up-held-key\n", "present"),
])
def test_an_opted_out_or_finished_install_is_left_alone(rig, phx, env_lines, expect):
    with open(rig.root / ".env", "a") as fh:
        fh.write(env_lines)
    before = (rig.root / ".env").read_bytes()
    r = _deploy_phx(rig, phx)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"phoenix_auth: {expect}" in r.stdout
    assert (rig.root / ".env").read_bytes() == before and _env_backups(rig) == []
    assert phx.handler.calls == [] and _ups(rig)[-1][:3] == ["up", "-d", "--no-build"] and \
        "scaffold-orchestrator" not in _ups(rig)[-1]


def test_phoenix_auth_auto_false_skips_the_step(rig, phx):
    before = (rig.root / ".env").read_bytes()
    r = rig.run("deploy.sh", SKIP_SMOKE="1", SKIP_PREDEPLOY_DUMP="1", PHOENIX_URL=phx.url)   # the rig's default: off
    assert r.returncode == 0, r.stdout + r.stderr
    assert "the automatic step is off" in r.stdout
    assert (rig.root / ".env").read_bytes() == before and phx.handler.calls == []
# ── §17.3163/3164 — the engine on the home network ───────────────────────────

_LAN_STUBS = {
    "ip": '#!/bin/bash\ncase "$*" in\n  "-4 route get 1.1.1.1") echo "1.1.1.1 via 10.44.0.1 dev eth9 src 10.44.0.42";;\n'
          '  "-4 -o addr show dev eth9") echo "2: eth9    inet 10.44.0.42/24 scope global eth9";;\nesac\n',
    "systemctl": '#!/bin/bash\n[ "$2" = is-active ] && { echo active; exit 0; }\nexit 0\n',
}


def _lan_rig(rig, resolved: str):
    bindir = rig.root.parent / "bin"
    for name, body in {**_LAN_STUBS, "avahi-resolve":
                       f'#!/bin/bash\nprintf "%s\\t%s\\n" "$3" "{resolved}"\n'}.items():
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    state = rig.root.parent / ".cache/scaffold-ops/lan"
    state.mkdir(parents=True, exist_ok=True)
    from datetime import datetime, timezone
    (state / "lan.json").write_text(json.dumps({"name": "scaffold.local", "address": "10.44.0.42",
                                                "updated_at": datetime.now(timezone.utc).isoformat()}))
    env = (rig.root / ".env").read_text()
    (rig.root / ".env").write_text(env + "COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml\n")


def test_the_smoke_checks_the_network_name_when_the_engine_is_shared(rig):
    _lan_rig(rig, "10.44.0.42")
    r = rig.run("deploy_smoke.sh")
    assert "PASS  network name: scaffold.local resolves to 10.44.0.42" in r.stdout, r.stdout


def test_a_stale_network_name_fails_the_smoke(rig):
    _lan_rig(rig, "10.44.0.45")
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 1
    assert any("network name: scaffold.local resolves to 10.44.0.45, but this computer is at 10.44.0.42" in ln
               for ln in _lines(r.stdout, "FAIL")), r.stdout


def test_the_smoke_skips_the_name_when_the_engine_is_not_shared(rig):
    r = rig.run("deploy_smoke.sh")
    assert "----  network name: the engine is not shared on the home network" in r.stdout


def test_deploy_names_an_older_network_setup_and_the_one_command(rig, tmp_path):
    env = (rig.root / ".env").read_text()
    (rig.root / ".env").write_text(env + "COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml\n"
                                         "SCAFFOLD_LAN_ADDRESS=10.44.0.45\n")
    units = tmp_path / "units"
    units.mkdir()
    r = rig.run("deploy.sh", SKIP_SMOKE="1", SCAFFOLD_SYSTEMD_DIR=str(units))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "tied to one address, 10.44.0.45" in r.stdout
    assert f"bash {rig.root}/scripts/lan_setup.sh on" in r.stdout
    assert (tmp_path / ".cache/scaffold-ops/lan").is_dir()          # made before compose could make it root-owned


# ── §17.3232/3233 — the pipelines hold no master key ─────────────────────────

def _valves(rig, saved: dict) -> None:
    for name, key in saved.items():
        d = rig.root / "pipelines" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "valves.json").write_text(json.dumps({"api_key": key, "orchestrator_url": "http://orch:8000"}))


@pytest.mark.parametrize("plant,expect", [
    (lambda r: r.state.update(pipes_master_env=True), "still has SCAFFOLD_API_KEY (the engine's master key)"),
    (lambda r: _valves(r, {"scaffold_router": KEY, "gt_browser": "hand-typed-made-up"}),
     "pipelines/scaffold_router/valves.json still hold the engine's master key"),
    (lambda r: r.state.update(collect="OK shared refused-401"), "is not accepted by the engine (refused-401)"),
    (lambda r: r.state.update(collect="ERR the credential route answered 503 "), "could not collect their engine key"),
    (lambda r: r.state["http"].update({"orch:8000/admin/frontdoor/owui#key": [200, json.dumps(
        {**FD_SHARED, "mode": "per_user", "on": True, "key_readable": False})]}), "cannot read its key"),
    (lambda r: r.state["http"].update({"orch:8000/admin/frontdoor/owui#key": [200, json.dumps(
        {**FD_SHARED, "pipelines_token_configured": False})]}), "has no OPENWEBUI_PIPELINES_KEY"),
], ids=["env", "valves", "refused", "no-collect", "per-user-unreadable", "no-token"])
def test_a_master_key_left_in_the_pipelines_or_no_key_of_their_own_fails_the_smoke(rig, plant, expect):
    plant(rig)
    r = rig.run("deploy_smoke.sh")
    assert r.returncode == 1, r.stdout
    assert expect in "\n".join(_lines(r.stdout, "FAIL")), r.stdout
    assert KEY not in r.stdout + r.stderr, "the master key was printed"


def test_deploy_blanks_a_saved_master_key_keeps_a_hand_typed_one_and_restarts_the_pipelines(rig):
    _valves(rig, {"scaffold_router": KEY, "execution_handler": KEY, "dag_viewer": KEY,
                  "gt_browser": "hand-typed-made-up", "prompt_inspector": ""})
    r = rig.run("deploy.sh")
    assert r.returncode == 0, r.stdout + r.stderr
    saved = {p.parent.name: json.loads(p.read_text())["api_key"] for p in (rig.root / "pipelines").glob("*/valves.json")}
    assert saved == {"scaffold_router": "", "execution_handler": "", "dag_viewer": "", "gt_browser": "hand-typed-made-up",
                     "prompt_inspector": ""}
    backups = sorted(p.name for p in (rig.root / ".backups" / "pipelines-valves").glob("*/*.valves.json"))
    assert backups == ["dag_viewer.valves.json", "execution_handler.valves.json", "scaffold_router.valves.json"]
    ups = [c["argv"] for c in rig.compose("up")]
    assert any("--force-recreate" in a and a[-1] == "pipelines" for a in ups), ups
    # the clean-up runs BEFORE the stack is brought up (the pipelines then read blank valves)
    i_scrub = r.stdout.index("removed the engine's master key from pipelines/dag_viewer/valves.json")
    assert i_scrub < r.stdout.index("up: every service")
    assert KEY not in r.stdout + r.stderr


def test_deploy_without_a_saved_master_key_does_not_restart_the_pipelines_again(rig):
    _valves(rig, {"scaffold_router": "", "gt_browser": "hand-typed-made-up"})
    r = rig.run("deploy.sh")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not any("--force-recreate" in c["argv"] for c in rig.compose("up"))
    assert "none holds it" in r.stdout


def test_compose_gives_the_pipelines_no_master_key_and_the_engine_their_token():
    raw = yaml.safe_load((REPO / "docker-compose.yml").read_text())
    pipes = raw["services"]["pipelines"]
    names = [str(v).split("=", 1)[0] for v in pipes["environment"]]
    assert "SCAFFOLD_API_KEY" not in names and "env_file" not in pipes
    assert "PIPELINES_API_KEY" in names
    assert raw["services"]["scaffold-orchestrator"]["environment"]["OPENWEBUI_PIPELINES_KEY"] == \
        "${OPENWEBUI_PIPELINES_KEY:-}"
