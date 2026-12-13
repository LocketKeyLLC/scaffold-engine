"""§17.1618 — the engine deploys ITSELF onto a guest: an engine-owned template + scripts/deploy_on_guest.sh.

Live (job 0fb4ea7f T14 "Deploy engine services", 2026-10-16): the drafted deploy was not this engine at all (the OWUI
pipelines image as the "orchestrator", invented env names, the homelab password as the database password). The engine
had no way to put itself on a machine; now a step that says so is drafted from the engine's own repo and bootstrap.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import textwrap
from pathlib import Path

from app.modules import runbook_templates as rt

ROOT = Path(__file__).resolve().parent.parent
T14 = {"node_key": "T14", "title": "VM 110: deploy engine services", "description": "",
       "prompt_template": textwrap.dedent("""\
           Inside VM 110: deploy the scaffold engine's services. Settings:
           OLLAMA_COMPOSE_DIR=/opt/ollama
           SCAFFOLD_LAN_UI=1
           SCAFFOLD_LAN_ADDRESS=10.9.8.129
           MODEL_CODER=hf.co/peculiar-ragdoll/Cyber-Tiel-Coder-35B-A3B-GGUF:UD-IQ4_XS
           SCAFFOLD_API_KEY=should-never-travel
           """)}
TRUTH = type("T", (), {"gid": "110", "kind": "vm", "status": "running", "agent": False})()


def test_a_deploy_step_selects_the_engine_s_own_template():
    assert rt.select_template(T14, TRUTH) is rt.DEPLOY_SCAFFOLD_ENGINE
    other = {"title": "VM 110: install Docker", "prompt_template": "apt-get install docker"}
    assert rt.select_template(other, TRUTH) is rt.REACH_VM_SSH_AND_RUN


def test_settings_come_from_the_step_and_a_secret_name_never_travels():
    s = rt.deploy_settings(T14)
    assert "MODEL_CODER=hf.co/peculiar-ragdoll/Cyber-Tiel-Coder-35B-A3B-GGUF:UD-IQ4_XS" in s
    assert "OLLAMA_COMPOSE_DIR=/opt/ollama" in s and not any(x.startswith("SCAFFOLD_API_KEY") for x in s)


def test_the_rendered_runbook_clones_at_the_ref_runs_the_script_and_parses(monkeypatch):
    monkeypatch.setenv("SCAFFOLD_DEPLOY_REF", "some-branch")
    body = rt.render(rt.DEPLOY_SCAFFOLD_ENGINE, rt.values_for(rt.DEPLOY_SCAFFOLD_ENGINE, T14, TRUTH, {}, {}))
    assert "checkout --quiet --detach origin/some-branch" in body
    assert "bash /opt/scaffold-engine/scripts/deploy_on_guest.sh /root/scaffold-deploy.env" in body
    assert "should-never-travel" not in body
    script = re.search(r"### /tmp/in_vm_110.sh\n```bash\n(.*?)\n```", body, re.S).group(1)
    assert subprocess.run(["bash", "-n"], input=script, text=True).returncode == 0
    runs = [ln for ln in body.splitlines() if "bash /tmp/in_vm_110.sh" in ln and ln.startswith("MASS_PASSWORD")]
    # §17.1744 — three boot phases, then start, thirty waits, last
    assert [r.rsplit(" ", 1)[1] for r in runs[:4]] == ["boot", "boot", "boot", "start"]
    assert runs[-1].endswith(" last") and len(runs) == 35


def _fake(bindir: Path, name: str, body: str) -> None:
    f = bindir / name
    f.write_text("#!/bin/bash\n" + body)
    f.chmod(f.stat().st_mode | stat.S_IEXEC)


def test_bash_level_the_deploy_script_runs_twice_and_keeps_its_secrets(tmp_path):
    repo, bindir, units, ollama = tmp_path / "repo", tmp_path / "bin", tmp_path / "units", tmp_path / "ollama"
    for d in (repo / "scripts", bindir, units, ollama):
        d.mkdir(parents=True)
    for f in ("deploy_on_guest.sh", "scaffold_lan_gate.sh", "scaffold-lan-gate.service", "predeploy_dump.sh"):
        shutil.copy(ROOT / "scripts" / f, repo / "scripts" / f)
    (repo / "scripts" / "bootstrap.sh").write_text(
        "#!/usr/bin/env bash\nprintf 'SCAFFOLD_API_KEY=generated\\nMODEL_ROUTER=qwen3:4b\\n' > .env\n")
    (ollama / "docker-compose.yml").write_text("services: {}\n")
    log = tmp_path / "calls.log"
    _fake(bindir, "docker", f'echo "docker $*" >> {log}\ncase "$1 $2" in\n'
                            f'  "network inspect") [ -f {tmp_path}/net ] || exit 1;;\n'
                            f'  "network create") touch {tmp_path}/net;;\n'
                            '  "exec ollama") case "$4" in list) printf "NAME ID\\nqwen3:4b x\\n";;\n'
                            f'    pull) [ -f {tmp_path}/refuse ] && [[ "$5" == *cloud ]] && exit 1;;\n'
                            '    *) [ "$3" = cat ] && echo "ssh-ed25519 AAAAfakekey";; esac;;\n'
                            '  "compose config") echo \'{"volumes": {"open-webui": {"external": true, "name": "open-webui"}, '
                            '"cache": {}}}\';;\n'
                            '  "volume inspect") exit 1;;\n'
                            f'  "ps --format") [ -f {tmp_path}/pg ] && echo scaffold-postgres;;\n'
                            f'  "exec scaffold-postgres") [ -f {tmp_path}/pgfail ] && exit 1; echo PGDUMP;;\n'
                            f'  "inspect -f") [ -f {tmp_path}/labels ] && cat {tmp_path}/labels;;\nesac\nexit 0\n')
    (repo / "pipelines").mkdir()
    for n in ("curl", "systemctl", "chown"):
        _fake(bindir, n, f'echo "{n} $*" >> {log}\nexit 0\n')
    _fake(bindir, "iptables", f'echo "iptables $*" >> {log}\n[ "$1" = -C ] && exit 1\nexit 0\n')
    settings = tmp_path / "settings.env"
    settings.write_text(f"OLLAMA_COMPOSE_DIR={ollama}\nSCAFFOLD_LAN_UI=1\nSCAFFOLD_LAN_ADDRESS=10.9.8.129\n"
                        "SCAFFOLD_LAN_ALLOW=10.9.8.0/24\nMODEL_CODER=hf.co/x/coder:Q4\nCOMPOSE_PROFILES=owui\n"
                        "MODEL_CODER_PROVIDER=ollama\nMODEL_ROLE_LEARNING_ENABLED=false\nMODEL_CLOUD_HEAVY=qwen3.5:397b-cloud\n")
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "SCAFFOLD_SYSTEMD_DIR": str(units)}
    for _ in range(2):
        r = subprocess.run(["bash", "scripts/deploy_on_guest.sh", str(settings)], cwd=repo, env=env,
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
    dotenv = (repo / ".env").read_text()
    assert "SCAFFOLD_API_KEY=generated" in dotenv and "MODEL_CODER=hf.co/x/coder:Q4" in dotenv
    assert "COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml:docker-compose.lan-ui.yml" in dotenv
    assert "OLLAMA_COMPOSE_DIR" not in dotenv
    calls = log.read_text()
    assert calls.count("network create") == 1, "ai-network is created once"
    assert "ollama pull hf.co/x/coder:Q4" in calls and "ollama pull qwen3:4b" not in calls
    assert "ollama pull false" not in calls and "ollama pull ollama" not in calls
    assert "ollama pull qwen3.5:397b-cloud" in calls, "§17.1623 — the cloud fallback tag is registered by the deploy"
    assert "--ctorigdstport 3000" in calls and "--ctorigdstport 8000" in calls
    assert (ollama / "docker-compose.override.yml").read_text().count("ai-network") == 1
    assert str(repo) in (units / "scaffold-lan-gate.service").read_text()
    assert "volume create open-webui" in calls and "volume create cache" not in calls, "§17.1618e — external volumes only"
    assert "chown -R 1000:1000 pipelines" in calls, "§17.1621 — the pipelines container (uid 1000) writes its valves there"
    assert calls.index("chown -R") < calls.index("compose up -d --build"), "before the stack starts"
    # §17.1623 — the cloud is the FALLBACK: a refused cloud pull (daemon key not yet added) warns with the key and
    # the deploy still completes; a refused LOCAL pull still fails it.
    (tmp_path / "refuse").touch()
    r = subprocess.run(["bash", "scripts/deploy_on_guest.sh", str(settings)], cwd=repo, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "cloud tag qwen3.5:397b-cloud not registered" in r.stderr and "ssh-ed25519 AAAAfakekey" in r.stderr
    # §17.1631 -- Ollama is brought up with the compose files it RUNS with (live: VM 110's extra nogpu file, the P40
    # detached); a plain `up -d` would recreate it with the GPU reservation. A recorded file that is gone is dropped.
    (ollama / "docker-compose.nogpu.yml").write_text("services: {}\n")
    (tmp_path / "labels").write_text(f"{ollama}/docker-compose.yml,{ollama}/docker-compose.override.yml,"
                                     f"{ollama}/docker-compose.nogpu.yml,{ollama}/gone.yml\n")
    log.write_text("")
    r = subprocess.run(["bash", "scripts/deploy_on_guest.sh", str(settings)], cwd=repo, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    ups = [ln for ln in log.read_text().splitlines() if ln.startswith("docker compose") and ln.endswith("up -d")]
    assert ups == [f"docker compose -f {ollama}/docker-compose.yml -f {ollama}/docker-compose.override.yml "
                   f"-f {ollama}/docker-compose.nogpu.yml up -d"], ups
    # §17.2848 — with Postgres running, the deploy dumps it BEFORE the stack (and its migrations) starts ...
    (tmp_path / "pg").touch()
    log.write_text("")
    r = subprocess.run(["bash", "scripts/deploy_on_guest.sh", str(settings)], cwd=repo, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text()
    assert calls.index("exec scaffold-postgres pg_dump") < calls.index("compose up -d --build")
    dumps = sorted((repo / ".backups" / "predeploy").glob("*.dump"))
    assert len(dumps) == 1 and dumps[0].read_text() == "PGDUMP\n"
    # ... and a failed dump stops it: no copy, no migrations
    (tmp_path / "pgfail").touch()
    log.write_text("")
    r = subprocess.run(["bash", "scripts/deploy_on_guest.sh", str(settings)], cwd=repo, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "pre-deploy dump FAILED" in r.stderr
    assert "compose up -d --build" not in log.read_text()


def test_the_deploy_script_refuses_a_cpu_without_x86_64_v2():
    """§17.1618c — live, VM 110 on Proxmox's default kvm64: the orchestrator restarted forever on NumPy's X86_V2 check."""
    text = (ROOT / "scripts" / "deploy_on_guest.sh").read_text()
    assert "for f in sse4_2 popcnt ssse3 cx16 lahf_lm" in text and "--cpu host" in text
    pre = text.index("== 0."), text.index("== 1.")
    assert pre[0] < pre[1]
