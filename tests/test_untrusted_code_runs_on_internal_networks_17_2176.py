"""§17.2176 — every service that runs untrusted (LLM-generated) code is on INTERNAL networks only.

scaffold-coderunner was on the external ai-network: generated code reached scaffold-redis (no requirepass),
Postgres, the orchestrator and the internet. The rehearsal/enginetest sandboxes (§17.1409) already sat on an internal
network the orchestrator joins; the coderunner now does the same.

Every compose service must be classified here, so a new sidecar is a decision, not a default.
"""
from __future__ import annotations

import pathlib

import yaml

COMPOSE = yaml.safe_load(pathlib.Path("docker-compose.yml").read_text())

#: run code an LLM wrote (or a draft's commands) -- internal networks only
#: §17.2686 — the EDA oracles too: they run model-written netlists/HDL (Verilator compiles and runs C++), so they left
#: ai-network for the internal `simnet` and gave up their loopback probe ports (parked under §17.2176)
EDA = {"scaffold-ngspice", "scaffold-verilator", "scaffold-symbiyosys"}
UNTRUSTED = {"scaffold-coderunner", "scaffold-rehearsal", "scaffold-enginetest", "scaffold-enginetest-db"} | EDA
TRUSTED = {"open-webui", "pipelines", "reranker", "queue", "searxng", "scaffold-postgres", "scaffold-orchestrator",
           "milvus-standalone", "scaffold-redis", "scaffold-phoenix",
           "scaffold-ntfy"}  # §17.2280 — the alert push receiver: runs no job code; its LAN port is for the phone


def _nets(svc: dict) -> list[str]:
    n = svc.get("networks") or []
    return list(n) if isinstance(n, (list, dict)) else []


def test_every_service_is_classified():
    assert set(COMPOSE["services"]) == UNTRUSTED | TRUSTED, \
        sorted(set(COMPOSE["services"]) ^ (UNTRUSTED | TRUSTED))


def test_untrusted_code_services_are_on_internal_networks_only():
    networks = COMPOSE["networks"]
    bad = {}
    for name in UNTRUSTED:
        svc = COMPOSE["services"][name]
        nets = _nets(svc)
        assert nets, f"{name} has no networks: it would land on the default (non-internal) one"
        external = [n for n in nets if not (networks.get(n) or {}).get("internal")]
        if external or svc.get("network_mode") or svc.get("ports"):
            bad[name] = {"non_internal": external, "network_mode": svc.get("network_mode"), "ports": svc.get("ports")}
    assert not bad, bad


def test_the_orchestrator_reaches_each_untrusted_service():
    orch = set(_nets(COMPOSE["services"]["scaffold-orchestrator"]))
    for name in UNTRUSTED - {"scaffold-enginetest-db"}:
        assert orch & set(_nets(COMPOSE["services"][name])), name


def test_the_coderunner_has_its_own_network_and_runs_each_job_as_its_own_user():
    cr = COMPOSE["services"]["scaffold-coderunner"]
    assert _nets(cr) == ["coderunner"] and COMPOSE["networks"]["coderunner"] == {"internal": True}
    # only the coderunner and the orchestrator share it: generated code cannot reach the other sandboxes' services
    on_it = sorted(n for n, s in COMPOSE["services"].items() if "coderunner" in _nets(s))
    assert on_it == ["scaffold-coderunner", "scaffold-orchestrator"]
    assert cr.get("user") == "0:0" and cr.get("cap_drop") == ["ALL"]
    assert sorted(cr.get("cap_add") or []) == ["CHOWN", "SETGID", "SETUID"]
    assert "no-new-privileges:true" in (cr.get("security_opt") or []) and cr.get("read_only") is True


def test_the_eda_sidecars_share_simnet_with_the_orchestrator_only():
    """§17.2686 -- generated netlists/HDL reach the orchestrator's API at most, never Redis, Postgres or the internet."""
    assert COMPOSE["networks"]["simnet"] == {"internal": True}
    for name in EDA:
        assert _nets(COMPOSE["services"][name]) == ["simnet"], name
        assert not COMPOSE["services"][name].get("ports"), name
    on_it = sorted(n for n, s in COMPOSE["services"].items() if "simnet" in _nets(s))
    assert on_it == sorted(EDA | {"scaffold-orchestrator"})
