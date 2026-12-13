"""§17.1412 — a step that writes software is developed against the real files, tested, and
delivered by an engine-owned template; it is not drafted as one blind shell block.

ADD122 went through ~20 drafts and ~20 engine fixes (PRs #768–#787), each draft failing on a
new defect. The operator: "you are fixing a large number of small issues instead of
addressing all of the issues as a whole." The shared causes: the drafter never saw the files
it changed; it wrote the feature AND its delivery in one shell block; each attempt was a
fresh guess. These tests pin the redesign's parts.
"""
from __future__ import annotations

import base64
import inspect
import json
import pathlib
import re
import subprocess

import pytest

from app.modules import develop as dv
from app.modules import execution_agent
from app.modules import service_truth as st
from app.modules import supervised_runs as sr

FIX = pathlib.Path(__file__).parent / "fixtures"
ADD122 = json.loads((FIX / "add122_node_2026_10_07.json").read_text())
PANEL = st.ServiceTruth(guest="111", name="control-panel", unit="control-panel.service", user="",
                        ports=("3001",), workdir="/opt/control-panel-backend")
PAL = st.ServiceTruth(guest="106", vm=True, name="palworld", unit="palworld.service", user="steam",
                      workdir="/opt/palworld")
HOST = dv.host_for(ADD122, [PANEL, PAL])
FILES = {"/opt/control-panel-backend/server.js": "const express = require('express');\nconst app = express();\n"
                                                 "app.use(express.json());\napp.listen(3001);\n",
         "/opt/control-panel-backend/routes/palworld-settings.js": "module.exports = (app) => {};\n"}


# ── which steps are developed ───────────────────────────────────────────────

def test_the_live_add122_is_developed_on_the_panel():
    assert HOST is not None
    assert (HOST.guest, HOST.workdir, HOST.unit, HOST.vm) == ("111", "/opt/control-panel-backend", "control-panel.service", False)


@pytest.mark.parametrize("node,services", [
    ({"title": "Set onboot on VM 110", "description": "qm set 110 --onboot 1"}, [PANEL]),         # builds nothing
    ({"title": "LXC 111: implement the X capability", "description": "a route"}, [st.ServiceTruth(guest="111", name="x", unit="x.service")]),  # no directory
])
def test_a_step_that_is_not_software_in_a_service_directory_is_not(node, services):
    assert dv.host_for(node, services) is None


def test_a_build_node_without_a_named_host_falls_back_to_the_brief_target():
    # §17.1537 — a CodeGen node titled generically ("Create CSS variables") names no host of its
    # own; it must still deploy to the single developable service the JOB BRIEF names. Without this
    # the files are developed + verified but never written to the machine (live: control-panel job).
    node = {"title": "Create CSS variables", "tool": "CodeGen",
            "description": "Modify the existing stylesheet to add CSS variables for the dark theme."}
    # no brief → unchanged prior behavior: cannot resolve a host, so it is not developed.
    assert dv.host_for(node, [PANEL, PAL]) is None
    brief = ("Restyle the control panel. Deploy changes to container 111, rebuild the Vite UI and "
             "restart control-panel.service in /opt/control-panel-backend.")
    host = dv.host_for(node, [PANEL, PAL], brief=brief)
    assert host is not None and (host.guest, host.unit) == ("111", "control-panel.service")


def test_deploy_target_guest_from_the_brief():
    # §17.1538 — a CodeGen node names no guest, so the executor also measures the guest the brief
    # names as its deploy target; only then is the build-target service measured for host_for.
    from app.modules.execution_agent import deploy_target_guest
    brief = ("Restyle the panel. Deploy changes to container 111, rebuild the Vite UI and restart "
             "control-panel.service. Surface FlareSolverr (container 107) and Byparr (container 108).")
    assert deploy_target_guest(brief) == "111", "the deploy verb points at 111, not the surfaced 107/108"
    assert deploy_target_guest("just restyle it, no container named") == ""
    # §17.1540 — a surfaced container mentioned once inside a deploy-verb window must NOT make the
    # real (repeated) target look ambiguous: 111 appears 3×, 107 once → 111 wins.
    assert deploy_target_guest(
        "Deploy changes to container 111. Deploy via the runner to container 111. "
        "Newly deployed containers: FlareSolverr (container 107). Code deployed to container 111.") == "111"
    # genuine tie (two targets at the same top count) → refuse to guess
    assert deploy_target_guest("deploy to container 111 and redeploy container 120") == ""


def test_the_brief_fallback_refuses_to_guess_when_two_services_are_named():
    # §17.1537 — UNAMBIGUOUS only: a brief that names two developable services does not resolve a
    # host (never deploy a step to the wrong one).
    node = {"title": "Create CSS variables", "tool": "CodeGen",
            "description": "Modify the existing stylesheet to add CSS variables for the dark theme."}
    brief = "work on container 111 (control-panel.service) and container 106 (palworld.service)"
    assert dv.host_for(node, [PANEL, PAL], brief=brief) is None


# ── what the model may write ─────────────────────────────────────────────────

@pytest.mark.parametrize("path,ok", [
    ("/opt/control-panel-backend/server.js", True),
    ("/opt/control-panel-backend/routes/new.js", True),
    ("/etc/systemd/system/control-panel.service", True),
    ("/etc/passwd", False),
    ("/opt/control-panel-backend/../../etc/shadow", False),
    ("relative/server.js", False),
    ("/opt/control-panel-backend/", False),
    ("/root/.ssh/authorized_keys", False),
])
def test_paths(path, ok):
    assert dv.allowed_path(path, HOST, ADD122) is ok


def test_a_directory_the_step_names_is_allowed():
    node = {"title": "LXC 111: build the frontend", "description": "create /opt/control-panel-ui with a page"}
    assert dv.allowed_path("/opt/control-panel-ui/index.html", HOST, node)
    assert not dv.allowed_path("/opt/other/index.html", HOST, node)


def test_a_named_file_permits_that_file_only_and_never_a_unit_directory():
    """§17.2435 — naming one unit (or one file) used to permit its whole directory."""
    node = {"title": "LXC 111: add the worker", "description": "edit /etc/systemd/system/panel-worker.service and "
            "/opt/panel-tools/config.json, and create files under /opt/panel-assets/"}
    assert dv.allowed_path("/etc/systemd/system/panel-worker.service", HOST, node)
    assert not dv.allowed_path("/etc/systemd/system/ssh.service", HOST, node)
    assert not dv.allowed_path("/etc/systemd/system/multi-user.target.wants/evil.service", HOST, node)
    assert dv.allowed_path("/opt/panel-tools/config.json", HOST, node)
    assert not dv.allowed_path("/opt/panel-tools/run.sh", HOST, node)
    assert dv.allowed_path("/opt/panel-assets/logo.svg", HOST, node)                 # a named directory still widens
    assert not dv.allowed_path("/opt/control-panel-backend/./x/../../../etc/x", HOST, node)
    unit_dir = {"title": "t", "description": "put units in /etc/systemd/system/"}
    assert not dv.allowed_path("/etc/systemd/system/ssh.service", HOST, unit_dir)
    assert dv.allowed_path(f"/etc/systemd/system/{HOST.unit}", HOST, unit_dir)       # its own unit, always


# ── the delivery is the engine's shape, and the engine's own parsers and gates accept it ──

def _staged(path: str) -> str:
    """§17.1413c — the flat staged name: the runner's write_file creates no directory."""
    return "/tmp/scaffold-dev-ADD122--" + path.strip("/").replace("/", "--")


def test_every_staged_file_sits_directly_in_tmp():
    """Live: a nested stage (/tmp/scaffold-dev/ADD122/opt/...) was refused by the runner --
    "'…' is not a directory on this machine" -- before anything ran."""
    for f in sr.file_writes(_delivery()):
        assert f["path"].rsplit("/", 1)[0] == "/tmp", f["path"]


def test_two_paths_that_flatten_alike_get_two_stage_files():
    """§17.2436 — /a--b/c.js and /a/b--c.js both flattened to …--a--b--c.js; the second write won."""
    files = {"/opt/control-panel-backend/a--b/c.js": "module.exports = 'one';\n",
             "/opt/control-panel-backend/a/b--c.js": "module.exports = 'two';\n",
             "/opt/control-panel-backend/server.js": "require('./a/b--c');\n"}
    rb = dv.render_delivery(ADD122, HOST, files, dv.done_checks(ADD122, HOST))
    writes = {f["path"]: f["content"] for f in sr.file_writes(rb)}
    assert len(writes) == len(files) + 1                                                # + deliver.sh
    sh = writes["/tmp/scaffold-dev-ADD122--deliver.sh"]
    for target, body in files.items():
        stage = next(p for p, c in writes.items() if c.strip() == body.strip())
        assert f"pct push 111 {stage} {target}" in sh, (stage, target)
    assert _staged("/opt/control-panel-backend/server.js") in writes                   # the readable name stays


def _delivery(files=FILES, host=HOST):
    return dv.render_delivery(ADD122, host, files, dv.done_checks(ADD122, host))


def test_the_steps_own_checks_are_the_verify():
    checks = dv.done_checks(ADD122, HOST)
    assert any("curl -s http://127.0.0.1:3001/api/palworld-settings" in c for c in checks)
    assert checks[-1] == "pct exec 111 -- systemctl is-active control-panel.service"


def test_the_runbook_parses_into_files_one_command_and_the_checks():
    rb = _delivery()
    files = {f["path"]: f["content"] for f in sr.file_writes(rb)}
    for p, c in FILES.items():
        assert files[_staged(p)].strip() == c.strip(), p
    assert "/tmp/scaffold-dev-ADD122--deliver.sh" in files
    assert sr.runbook_commands(rb) == ["bash /tmp/scaffold-dev-ADD122--deliver.sh"]
    assert sr.verify_commands(rb) == dv.done_checks(ADD122, HOST)


def test_the_delivery_script_is_valid_bash_and_does_the_whole_job():
    sh = {f["path"]: f["content"] for f in sr.file_writes(_delivery())}["/tmp/scaffold-dev-ADD122--deliver.sh"]
    assert subprocess.run(["bash", "-n"], input=sh, text=True).returncode == 0
    assert "tar czf \"$BACKUP\"" in sh, "backs up the directory first"
    for p in FILES:
        assert f"pct push 111 {_staged(p)} {p}" in sh
    assert "pct exec 111 -- systemctl restart control-panel.service" in sh
    assert "systemctl is-active control-panel.service" in sh


def test_the_delivery_passes_the_engines_own_shape_gates():
    rb = _delivery()
    files, cmds = sr.file_writes(rb), sr.runbook_commands(rb)
    assert sr.a_host_file_run_inside_a_guest(cmds, files) == []
    assert sr.variables_nothing_sets(cmds, files, {}) == []
    assert sr.a_pipe_the_guest_agent_never_reads(cmds, files) == []
    assert sr.the_agents_json_read_as_text(cmds, files) == []
    assert sr.json_used_as_shell_quoting(cmds, files) == []


def test_a_vm_service_is_delivered_through_its_agent_with_stdin():
    vm = dv.Host(guest="106", vm=True, workdir="/opt/app", unit="app.service", user="steam", group="steam")
    sh = {f["path"]: f["content"] for f in sr.file_writes(dv.render_delivery(ADD122, vm, {"/opt/app/a.js": "x"}, ["true"]))}
    sh = sh["/tmp/scaffold-dev-ADD122--deliver.sh"]
    assert "qm guest exec 106 --pass-stdin 1 -- sh -c" in sh and "chown steam:steam /opt/app/a.js" in sh
    assert subprocess.run(["bash", "-n"], input=sh, text=True).returncode == 0
    assert sr.a_pipe_the_guest_agent_never_reads(["bash /tmp/scaffold-dev-ADD122--deliver.sh"],
                                                 [{"path": "/tmp/scaffold-dev-ADD122--deliver.sh", "content": sh}]) == []


def test_a_file_that_would_break_the_runbook_is_carried_base64_and_round_trips():
    tricky = "line one\n```\n## not a heading\n### nor this\n"
    rb = _delivery({"/opt/control-panel-backend/README.md": tricky})
    files = {f["path"]: f["content"] for f in sr.file_writes(rb)}
    assert _staged("/opt/control-panel-backend/README.md") not in files
    sh = files["/tmp/scaffold-dev-ADD122--deliver.sh"]
    b64 = re.search(r"echo ([A-Za-z0-9+/=]+) \| base64 -d", sh).group(1)
    assert base64.b64decode(b64).decode() == tricky
    assert "carried inside deliver.sh base64-encoded" in rb


# ── the model is shown the real files and its own last version ──────────────

def test_the_prompt_carries_the_current_files_the_previous_version_and_the_evidence():
    p = dv.build_prompt(ADD122, HOST, "SERVICES MEASURED …", {"/opt/control-panel-backend/server.js": "OLD SERVER"},
                        {"/opt/control-panel-backend/server.js": "MY VERSION"}, "- PUT 400", 2)
    assert "OLD SERVER" in p and "MY VERSION" in p and "- PUT 400" in p
    assert "unit control-panel.service" in p and "runs as root" in p


def test_scoring_puts_a_clean_frame_first_and_non_rehearsal_refusals_last():
    from app.modules import rehearsal as rh
    clean = {"commands": ["x"], "refused": []}
    rehearsal_only = {"commands": ["x"], "refused": [{"why": rh.MARK + " … PUT 400"}]}
    gate = {"commands": ["x"], "refused": [{"why": "a shape gate"}]}
    report = {"commands": [], "roundtrip": {"ok": False, "get_status": 200, "put_status": 400}}
    assert dv.score(clean, None) == 0 < dv.score(rehearsal_only, report) < dv.score(gate, None)


# ── wired: the shell chain never touches a developed frame ──────────────────

def test_the_pause_develops_instead_of_drafting_and_the_chain_stands_aside():
    src = inspect.getsource(execution_agent._pause_for_decision)
    # §17.1641 — the draft is now reached only when the step is neither developed nor an engine API check
    assert 'if not _developed and not runbook:\n                runbook = await supervised_runs.draft_runbook(' in src
    assert "frame = await _develop_the_step(_dev_host, frame)" in src
    assert "preconditions=await _pre_for(rb)" in src and "develop.render_delivery(" in src
    for guard in ("if fix and not _developed:", "_rehearsal_only(frame) and not _developed:",
                  'if not frame.get("commands") and not _developed:', 'or _developed) else supervised_runs.verify_not_runnable',
                  '_ro = "" if (_developed or frame.get("expects") or _engine_check) else',      # §17.1577/§17.1641 — a capability's frame is final too
                  '_missing = [] if (_developed or frame.get("expects") or _engine_check) else'):
        assert guard in src, guard


# ── §17.1413 — engine-owned building blocks ──────────────────────────────────

NODE_UNIT = "[Service]\nWorkingDirectory=/opt/control-panel-backend\nExecStart=/usr/bin/node server.js\n"
WS = {"/etc/systemd/system/control-panel.service": NODE_UNIT, "/opt/control-panel-backend/server.js": "x"}


def test_a_node_service_gets_the_kit_at_its_own_directory():
    kit = dv.kit_for(HOST, WS)
    assert sorted(kit) == ["/opt/control-panel-backend/scaffold-kit/remote.js",
                           "/opt/control-panel-backend/scaffold-kit/ue_settings.js"]
    assert "'sudo', 'dd', `of=${path}`" in kit["/opt/control-panel-backend/scaffold-kit/remote.js"]   # §17.2449
    assert "OptionSettings=(" in kit["/opt/control-panel-backend/scaffold-kit/ue_settings.js"]


def test_a_service_that_is_not_node_gets_no_kit_yet():
    assert dv.kit_for(HOST, {"/etc/systemd/system/control-panel.service": "ExecStart=/usr/bin/python3 app.py"}) == {}


def test_the_prompt_documents_the_kit_at_its_real_path():
    doc = dv.kit_doc(HOST, dv.kit_for(HOST, WS))
    assert "require('/opt/control-panel-backend/scaffold-kit/remote')" in doc
    assert "Never build an ssh command line yourself" in doc
    p = dv.build_prompt(ADD122, HOST, "facts", WS, None, "", 1, doc)
    assert "THE ENGINE'S KIT" in p


def test_the_kit_is_delivered_with_every_version_and_the_model_cannot_overwrite_it():
    src = inspect.getsource(execution_agent._pause_for_decision)
    assert "files = {p: c for p, c in files.items() if p not in kit}" in src
    assert "develop.render_delivery(run_node, host, {**files, **kit}, _checks," in src     # §17.1584 — the delivery's own checks
    rb = dv.render_delivery(ADD122, HOST, {**FILES, **dv.kit_for(HOST, WS)}, ["true"])
    staged = {f["path"] for f in sr.file_writes(rb)}
    assert _staged("/opt/control-panel-backend/scaffold-kit/remote.js") in staged


def test_every_round_logs_its_evidence():
    src = inspect.getsource(execution_agent._pause_for_decision)
    assert "develop.evidence_of(fr)[:400]" in src


def test_the_rehearsal_gets_the_measured_units_and_users():
    src = inspect.getsource(execution_agent._pause_for_decision)
    assert "known_units=[" in src and 'users=[{"user": s.user, "uid": s.uid' in src


# ── §17.1413b — the acceptance test is stated, and the exchange is always shown ──

TARGET = {"get": "http://127.0.0.1:3001/api/palworld-settings", "put": "http://127.0.0.1:3001/api/palworld-settings",
          "config": "/opt/palworld/Pal/Saved/Config/LinuxServer/PalWorldSettings.ini",
          "baseline": "/opt/palworld/DefaultPalWorldSettings.ini"}


def test_the_test_is_stated_up_front():
    """Live: six rounds stalled on GET `{"settings": {...}}` vs a PUT that took the body as the map
    itself -- the model was never told the test is GET, then PUT exactly that body."""
    t = dv.test_contract(TARGET)
    assert "GET http://127.0.0.1:3001/api/palworld-settings" in t
    assert "with body B EXACTLY" in t and "must accept exactly the shape the GET returns" in t
    assert "DefaultPalWorldSettings.ini" in t
    assert dv.test_contract(None) == ""
    assert "THE TEST THE ENGINE RUNS" in dv.build_prompt(ADD122, HOST, "f", {}, None, "", 1, "", t)


def test_the_pause_hands_the_test_to_every_round():
    src = inspect.getsource(execution_agent._pause_for_decision)
    assert "develop.test_contract(_rh_target)" in src


def test_a_put_that_succeeded_but_mangled_the_file_shows_the_exchange():
    from app.modules import rehearsal as rh
    rep = {"commands": [], "roundtrip": {
        "ok": False, "get_status": 200, "get_body": '{"settings":{"Difficulty":"None"}}',
        "put_status": 200, "put_body": '{"ok":true}', "header_kept": True, "expected_keys": 122, "got_keys": 1,
        "extra": ["settings"], "file_after": "[/Script/Pal.PalGameWorldSettings]\nOptionSettings=(settings=[object Object])"}}
    why = rh.refusal_from(rep)[0]["why"]
    assert 'what the test sent: GET answered `{"settings":{"Difficulty":"None"}}`' in why
    assert "the PUT answered 200" in why
    assert "settings=[object Object]" in why


# ── §17.1414 — the step's own check decides the test ─────────────────────────

ADD123 = json.loads((FIX / "add123_node_2026_10_07.json").read_text())
RADARR = st.ServiceTruth(guest="103", name="radarr", configs=("/var/lib/radarr/config.xml",))
PAL_CFG = st.ServiceTruth(guest="106", vm=True, name="palworld",
                          configs=("/opt/palworld/Pal/Saved/Config/LinuxServer/PalWorldSettings.ini",
                                   "/opt/palworld/DefaultPalWorldSettings.ini"))


def test_a_post_check_is_not_rehearsed_as_a_settings_round_trip():
    """Live: ADD123 (a POST that asks Radarr for a film) was rehearsed as a GET/PUT round trip on
    Radarr's config and 404'd eight rounds running on a GET that never existed."""
    from app.modules import rehearsal as rh
    assert rh.roundtrip_target(ADD123, [PANEL, RADARR]) is None
    assert rh.roundtrip_target(ADD122, [PANEL, PAL_CFG]) is not None


def test_a_write_check_is_the_runs_last_step_with_curl_fail():
    """The verify channel carries reads only (it silently dropped the POST); the sandbox cannot reach
    Radarr. So the step's own POST runs last in the approved block, and an HTTP error fails the run."""
    host = dv.host_for(ADD123, [PANEL, RADARR]) or HOST
    assert dv.done_checks(ADD123, host) == ["pct exec 111 -- systemctl is-active control-panel.service"]
    acc = dv.acceptance_checks(ADD123)
    assert len(acc) == 1 and "curl -f -s -X POST" in acc[0] and "/api/media-request" in acc[0]
    rb = dv.render_delivery(ADD123, host, FILES, dv.done_checks(ADD123, host), acc)
    assert sr.runbook_commands(rb)[-1] == acc[0]
    assert sr.runbook_commands(rb)[0].startswith("bash /tmp/scaffold-dev-ADD123--deliver.sh")


def test_a_read_check_stays_in_verify_and_adds_no_acceptance():
    assert dv.acceptance_checks(ADD122) == []
    assert any("curl -s http://127.0.0.1:3001/api/palworld-settings" in c for c in dv.done_checks(ADD122, HOST))


@pytest.mark.parametrize("cmd,expect", [
    ("pct exec 111 -- curl -s -X POST -d '{}' http://127.0.0.1:3001/a", "curl -f -s -X POST"),
    ("pct exec 111 -- curl -fsS -X POST -d '{}' http://127.0.0.1:3001/a", "curl -fsS -X POST"),   # already -f
    ("pct exec 111 -- curl --fail -X POST -d '{}' http://127.0.0.1:3001/a", "curl --fail -X POST"),
])
def test_curl_gets_fail_once(cmd, expect):
    assert dv.acceptance_checks({"description": f"Done when `{cmd}` answers."}) == [cmd.replace(cmd[cmd.index("curl"):cmd.index(" -X")], expect.rsplit(" -X", 1)[0])]


def test_the_pause_passes_the_acceptance_checks_to_the_delivery():
    src = inspect.getsource(execution_agent._pause_for_decision)
    assert "develop.acceptance_checks(run_node)" in src


def test_a_codegen_build_node_is_exempt_from_the_own_check_refusal():
    # §17.1543 — the own-check gate stops a step proven only by `is-active` (faked by the restart).
    # A CodeGen node delivers file CONTENT (judged by the develop content gates + the plan's verify
    # nodes), so it is exempt — else every control-panel build node was refused for no own check.
    codegen = {"title": "Create CSS variables", "tool": "CodeGen",
               "description": "Define CSS variables for the dark theme in the stylesheet."}
    assert dv.own_check_refusal(codegen, HOST) == []
    # a non-CodeGen develop step with no own check is still refused (the §17.1418 behavior)
    shell = {"title": "Wire the panel route", "description": "Add the route to server.js."}
    assert dv.own_check_refusal(shell, HOST) != []


def test_host_spans_a_sibling_ui_dir_the_brief_names():
    # §17.1544 — the control-panel app is backend (/opt/control-panel-backend, the unit WorkingDirectory)
    # PLUS a Vite UI at /opt/control-panel-ui. host_for must include the sibling UI dir so a restyle is
    # read from and written to the UI, not misplaced in the backend workdir.
    class _Svc:
        def __init__(s, **k): [setattr(s, a, v) for a, v in k.items()]
    svc = _Svc(guest="111", vm=False, unit="control-panel.service",
               workdir="/opt/control-panel-backend", user="root", group="root", name="control-panel")
    node = {"title": "Restyle the control panel UI", "tool": "CodeGen",
            "description": "Restyle the SPA. Frontend source lives in /opt/control-panel-ui; backend in /opt/control-panel-backend."}
    host = dv.host_for(node, [svc], brief="Build the control-panel; UI in /opt/control-panel-ui, API in /opt/control-panel-backend.")
    assert host is not None
    assert "/opt/control-panel-ui" in host.extra_dirs, host.extra_dirs
    # files under the UI dir are now writable; an unrelated /opt path is not
    assert dv.allowed_path("/opt/control-panel-ui/src/App.css", host, node)
    assert dv.allowed_path("/opt/control-panel-backend/server.js", host, node)
    assert not dv.allowed_path("/opt/some-other-app/x.js", host, node)


def test_host_does_not_pull_in_a_venv_or_unrelated_sibling():
    class _Svc:
        def __init__(s, **k): [setattr(s, a, v) for a, v in k.items()]
    svc = _Svc(guest="111", vm=False, unit="control-panel.service",
               workdir="/opt/control-panel-backend", user="root", group="root", name="control-panel")
    node = {"title": "Build", "tool": "CodeGen",
            "description": "Build the backend in /opt/control-panel-backend (its python env is /opt/control-panel-venv)."}
    host = dv.host_for(node, [svc], brief="Backend /opt/control-panel-backend; venv /opt/control-panel-venv; /opt/unrelated-tool.")
    assert host is not None
    assert host.extra_dirs == (), host.extra_dirs  # venv excluded (name); unrelated excluded (prefix)


def test_served_entries_finds_the_express_static_root():
    # §17.1546 — the backend serves a sibling dir as-is; the served page is that dir's index.html,
    # NOT the React src/ or the unused dist/.
    ws = {
        "/opt/control-panel-backend/server.js":
            "const path=require('path');\napp.use(express.static(path.join(__dirname, '..', 'control-panel-ui')));\n",
        "/opt/control-panel-ui/index.html": "<html><head><style>body{background:#f5f7fa}</style></head></html>",
        "/opt/control-panel-ui/src/App.css": ":root{--bg:#0d1117}",
    }
    served = dv.served_entries(ws)
    assert "/opt/control-panel-ui/index.html" in served, served
    assert "/opt/control-panel-ui/src/App.css" not in served


def test_restyle_that_misses_the_served_file_is_refused():
    # §17.1546 — a dark-theme restyle writing src/App.css, when the served standalone index.html has
    # inline styles and links nothing, will not be seen → refuse and point at the served file.
    ws = {
        "/opt/control-panel-backend/server.js":
            "app.use(express.static(path.join(__dirname, '..', 'control-panel-ui')));",
        "/opt/control-panel-ui/index.html": "<html><head><style>body{background:#f5f7fa}</style></head><body></body></html>",
    }
    served = dv.served_entries(ws)
    node = {"title": "Restyle the control panel to the dark theme", "tool": "CodeGen"}
    files = {"/opt/control-panel-ui/src/App.css": ":root{--bg:#0d1117}"}
    refused = dv.restyle_missed_the_served_file(node, files, served, ws)
    assert refused and "serves" in refused[0]["why"].lower(), refused
    # editing the served index.html itself passes
    ok = dv.restyle_missed_the_served_file(node, {"/opt/control-panel-ui/index.html": "x"}, served, ws)
    assert ok == []
    # a non-visual change is not gated
    assert dv.restyle_missed_the_served_file({"title": "Add a health route"}, files, served, ws) == []


def test_restyle_gate_silent_for_a_build_pipeline_spa():
    # §17.1546 — when the served file is a BUILD artifact (dist/), editing src/ is the right edit, so
    # the gate must stay silent (no misfire on a real SPA).
    ws = {
        "/opt/app/server.js": "app.use(express.static(path.join(__dirname, 'dist')));",
        "/opt/app/dist/index.html": "<html><script src='/assets/main.js'></script></html>",
    }
    served = dv.served_entries(ws)
    node = {"title": "Restyle the app dark theme", "tool": "CodeGen"}
    files = {"/opt/app/src/App.css": ":root{--bg:#0d1117}"}
    assert dv.restyle_missed_the_served_file(node, files, served, ws) == []
