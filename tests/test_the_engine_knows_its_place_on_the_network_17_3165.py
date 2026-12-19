"""§17.3165–3168 — everything the engine hands out names it by NAME, and the address only where a name cannot work.

Live (2026-12-18): the laptop's DHCP address moved .43 → .45 → .42; the runner install line, the phone's ntfy
subscription and every alert link carried the old address. lan.json here is written by the REAL producer
(scripts/scaffold_lan_name.sh `tick`, with `ip` / `avahi-publish` stand-ins), not hand-built.
"""
from __future__ import annotations

import json
import os
import pathlib
import signal
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.modules import develop, engine_setup, lan_access, lan_presence
from app.observability import alerts

ROOT = pathlib.Path(__file__).parents[1]
_IP = """#!/bin/bash
case "$*" in
  "-4 route get 1.1.1.1") echo "1.1.1.1 via 10.44.0.1 dev eth9 src $(cat "$IPSTATE") uid 1000";;
  "-4 -o addr show dev eth9") echo "2: eth9    inet $(cat "$IPSTATE")/24 brd 10.44.0.255 scope global eth9";;
esac
"""
_PUB = '#!/bin/bash\necho "$$" >> "$PIDS"\nexec -a avahi-publish sleep 300\n'


@pytest.fixture
def host(tmp_path, monkeypatch):
    """The host side: a state folder the real name service writes, and the engine pointed at it (overlay on)."""
    b = tmp_path / "bin"
    b.mkdir()
    for n, body in (("ip", _IP), ("avahi-publish", _PUB)):
        (b / n).write_text(body)
        (b / n).chmod(0o755)
    state = tmp_path / "lan"
    state.mkdir()
    (tmp_path / "ipstate").write_text("10.44.0.42")
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("SCAFFOLD_LAN")},
           "PATH": f"{b}:{os.environ['PATH']}", "SCAFFOLD_LAN_STATE_DIR": str(state),
           "SCAFFOLD_ENV_FILE": str(tmp_path / "none.env"), "IPSTATE": str(tmp_path / "ipstate"),
           "PIDS": str(tmp_path / "pids"), "SCAFFOLD_LAN_NAME_SETTLE": "0.2"}

    def tick(address: str | None = None) -> dict:
        if address:
            (tmp_path / "ipstate").write_text(address)
        r = subprocess.run(["bash", str(ROOT / "scripts/scaffold_lan_name.sh"), "tick"], env=env,  # noqa: S603, S607 — the repo script under test, fixed argv
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return json.loads((state / "lan.json").read_text())

    for k in ("SCAFFOLD_LAN_URL", "SCAFFOLD_LAN_ADDRESS", "SCAFFOLD_LAN_ALLOW", "SCAFFOLD_LAN_NAME",
              "SCAFFOLD_TRUSTED_HOSTS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SCAFFOLD_LAN_STATE_DIR", str(state))
    monkeypatch.setenv("SCAFFOLD_LAN_URL", "http://scaffold.local:8000")     # what docker-compose.lan.yml sets
    yield tick, state
    pids = tmp_path / "pids"
    for pid in (pids.read_text().split() if pids.exists() else []):
        try:
            os.kill(int(pid), signal.SIGKILL)
        except (OSError, ValueError):
            pass


# ── where the engine is ───────────────────────────────────────────────────────

def test_the_engine_reads_its_address_and_network_from_the_name_service(host):
    tick, _ = host
    tick()
    p = lan_presence.presence()
    assert p["present"] and not p["stale"] and p["address"] == "10.44.0.42" and p["network"] == "10.44.0.0/24"
    assert lan_presence.engine_url() == "http://scaffold.local:8000"
    assert lan_presence.current_address() == "10.44.0.42" and lan_presence.address_url() == "http://10.44.0.42:8000"
    assert lan_presence.runner_source() == "10.44.0.0/24"


def test_a_move_is_seen_without_any_setting_changing(host):
    tick, _ = host
    tick()
    tick("10.44.0.45")
    assert lan_presence.current_address() == "10.44.0.45"
    assert lan_presence.presence()["previous_address"] == "10.44.0.42"
    assert lan_presence.engine_url() == "http://scaffold.local:8000"          # what was handed out still works


def test_a_stale_file_is_flagged_and_a_missing_one_tolerated(host, monkeypatch, tmp_path):
    tick, state = host
    tick()
    future = datetime.now(timezone.utc) + timedelta(seconds=lan_presence.STALE_AFTER_S + 5)
    assert lan_presence.presence(now=future)["stale"] is True
    monkeypatch.setenv("SCAFFOLD_LAN_STATE_DIR", str(tmp_path / "nowhere"))
    monkeypatch.setenv("SCAFFOLD_LAN_ADDRESS", "10.44.0.43")                  # the deprecated setting: a fallback
    assert lan_presence.presence()["present"] is False and lan_presence.current_address() == "10.44.0.43"


# ── what it hands out ─────────────────────────────────────────────────────────

def test_the_install_line_uses_the_name_and_falls_back_to_the_address(host):
    tick, _ = host
    tick()
    line = engine_setup.fetch_runner("http://scaffold.local:8000/setup/runner/local_runner_mcp.py")
    assert line.startswith("(curl -fsSL http://scaffold.local:8000/setup/runner/local_runner_mcp.py -o "
                           "/tmp/local_runner_mcp.py || curl -fsSL http://10.44.0.42:8000/setup/runner/"
                           "local_runner_mcp.py -o /tmp/local_runner_mcp.py)")
    assert "sha256sum -c" in line                                             # one pin covers both downloads


def test_an_address_url_or_a_foreign_name_gets_no_fallback(host):
    tick, _ = host
    tick()
    assert not engine_setup.fetch_runner("http://10.44.0.42:8000/setup/runner/local_runner_mcp.py").startswith("(curl")
    assert not engine_setup.fetch_runner("http://other.local:8000/setup/runner/local_runner_mcp.py").startswith("(curl")


def test_the_runner_firewall_source_is_the_home_network_never_a_name():
    diag = {"class": "port_filtered", "detail": "timed out", "checks": {"host": "10.44.0.7", "port": 8790}}
    assert "--source 10.44.0.0/24 " in engine_setup.runner_repair_block(diag, engine_ip="10.44.0.0/24")
    # a learned URL's host can be the name: pvesh takes no name, so the target's /24 is used instead
    assert "--source 10.44.0.0/24 " in engine_setup.runner_repair_block(diag, engine_ip="scaffold.local")
    assert "--source 10.44.0.9 " in engine_setup.runner_repair_block(diag, engine_ip="10.44.0.9")


def test_the_name_and_todays_address_are_trusted_engine_hosts(host):
    tick, _ = host
    tick()
    assert engine_setup.trusted_engine_url("http://scaffold.local:8000") == "http://scaffold.local:8000"
    assert engine_setup.trusted_engine_url("http://10.44.0.42:8000") == "http://10.44.0.42:8000"
    assert engine_setup.trusted_engine_url("http://10.44.0.99:8000") == ""


def test_alert_links_use_the_name_unless_set_explicitly(host, monkeypatch):
    monkeypatch.setattr(settings, "alert_webhook_format", "ntfy")
    monkeypatch.setattr(settings, "alert_click_base_url", "")
    rec = {"kind": "needs_you.waiting", "severity": "warning", "message": "m",
           "payload": {"title": "t", "href": "/ui/#/job/1"}}
    assert alerts._webhook_request(rec, None)["headers"]["Click"] == "http://scaffold.local:8000/ui/#/job/1"
    monkeypatch.setattr(settings, "alert_click_base_url", "http://10.9.9.9:8000")
    assert alerts._webhook_request(rec, None)["headers"]["Click"] == "http://10.9.9.9:8000/ui/#/job/1"


def test_the_phone_subscribes_to_notifications_by_name(host, monkeypatch):
    monkeypatch.setattr(settings, "alert_webhook_format", "ntfy")
    monkeypatch.setattr(settings, "alert_webhook_url", "http://scaffold-ntfy/made-up-topic-3165")
    monkeypatch.setenv("NTFY_PORT", "8095")
    assert lan_presence.ntfy_subscribe_url() == "http://scaffold.local:8095/made-up-topic-3165"
    monkeypatch.setattr(settings, "alert_webhook_url", "https://hooks.made-up.test/x")
    assert lan_presence.ntfy_subscribe_url() == ""


def test_a_developed_step_is_told_the_name_not_the_address_today(host, monkeypatch):
    # §17.3220 — an unmeasured guest is told the name only: the engine installs the mDNS resolver where it is
    # missing, and hands the numeric address out only to a guest measured unable to learn the name
    tick, _ = host
    tick()
    node = {"title": "the panel reads the engine's own health", "description": "scaffold-engine /health"}
    doc = develop.engine_doc(node)
    assert "http://scaffold.local:8000" in doc and "10.44.0.42" not in doc and "avahi-daemon" in doc


# ── the one notification ──────────────────────────────────────────────────────

@pytest.fixture
def emitted(monkeypatch):
    seen: list[dict] = []

    async def emit(**kw):
        seen.append(kw)
        return {"emitted": True}
    monkeypatch.setattr(alerts, "emit", emit)

    async def no_handouts():           # §17.3220 — no machine holds the numeric address (the DB read is its own test)
        return []
    from app.modules import machine_truth
    monkeypatch.setattr(machine_truth, "numeric_handouts", no_handouts)
    return seen


async def test_a_move_sends_one_informational_notification(host, emitted):
    tick, _ = host
    tick()
    assert (await lan_presence.tick())["moved"] is False                       # first sight: nothing moved
    tick("10.44.0.45")
    res = await lan_presence.tick()
    assert res["moved"] is True and len(emitted) == 1
    e = emitted[0]
    assert e["kind"] == "lan.address_changed" and e["severity"] == "info"
    assert "moved to 10.44.0.45" in e["message"] and "http://scaffold.local:8000 follows it automatically" in e["message"]
    assert "nothing to do" in e["message"] and e["dedup_key"].startswith("lan.address_changed:10.44.0.45:")


async def test_an_old_move_is_not_announced_after_a_restart(host, emitted):
    tick, _ = host
    tick()
    tick("10.44.0.45")
    later = datetime.now(timezone.utc) + timedelta(seconds=lan_presence.MOVED_FRESH_S + 60)
    assert (await lan_presence.tick(now=later))["moved"] is False and not emitted


async def test_an_older_env_list_moves_into_the_access_file_once(host, monkeypatch, emitted):
    _, state = host
    monkeypatch.setenv("SCAFFOLD_LAN_ALLOW", "10.44.0.25,10.44.0.26")
    assert (await lan_presence.tick())["migrated"] is True
    doc = lan_access.load(str(state / "access.json"))            # the gate's own validator accepts it
    assert lan_access.allowed_sources(doc) == ["10.44.0.25", "10.44.0.26"]
    assert (await lan_presence.tick())["migrated"] is False


# ── the plain-language status ─────────────────────────────────────────────────

def _codes(st):
    return [p["code"] for p in st["problems"]]


def test_status_names_each_problem_with_what_to_do(host, monkeypatch, tmp_path):
    tick, state = host
    monkeypatch.delenv("SCAFFOLD_LAN_URL")
    assert _codes(lan_presence.status()) == ["not_shared"]
    monkeypatch.setenv("SCAFFOLD_LAN_URL", "http://scaffold.local:8000")
    st = lan_presence.status()
    assert _codes(st) == ["name_service_missing", "protection_missing"]
    assert st["problems"][0]["fix"] == {"kind": "command", "command": "make lan-name-install",
                                        "note": "Starts the name service on this computer (no password)."}
    tick()
    monkeypatch.setenv("SCAFFOLD_LAN_ADDRESS", "10.44.0.43")
    assert _codes(lan_presence.status()) == ["protection_old"]
    (state / "gate.json").write_text(json.dumps({"version": 2, "applied_at": datetime.now(timezone.utc).isoformat(),
                                                 "ok": False, "error": "device 1's address '8.8.8.8' is not an "
                                                 "address on a home network", "enabled": True, "allowed": []}))
    st = lan_presence.status()
    assert _codes(st) == ["protection_error"] and "8.8.8.8" in st["problems"][0]["means"]


def test_a_name_collision_offers_the_republish_button(host):
    tick, state = host
    tick()
    lan = json.loads((state / "lan.json").read_text())
    lan["publisher"] = {"available": True, "running": False, "error": "Failed to add address: Local name collision"}
    (state / "lan.json").write_text(json.dumps(lan))
    p = next(x for x in lan_presence.status()["problems"] if x["code"] == "name_not_published")
    assert "Another device on your network already answers to scaffold.local" in p["means"]
    assert p["fix"] == {"kind": "button", "action": "republish", "label": "Announce the name again"}


def test_this_device_is_recognized(host):
    tick, state = host
    tick()
    lan_access.write(str(state / "access.json"), {"version": 1, "enabled": True, "home_network": None,
                                                  "devices": [{"address": "10.44.0.25"}]})
    assert lan_presence.status("10.44.0.25")["this_device"] == {"address": "10.44.0.25", "is_engine_host": False,
                                                                "allowed": True}
    assert lan_presence.status("10.44.0.26")["this_device"]["allowed"] is False
    assert lan_presence.status("127.0.0.1")["this_device"]["is_engine_host"] is True


def test_the_status_view_writes_nothing(host, monkeypatch):
    _, state = host
    monkeypatch.setenv("SCAFFOLD_LAN_ALLOW", "10.44.0.25")
    lan_presence.status()
    assert not (state / "access.json").exists()                  # a view must not mutate; tick() moves the list
