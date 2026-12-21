"""§17.2309 — Your systems: the host's guests, addresses, services and logins, read-only and deterministic."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import your_systems as ys

pytestmark = pytest.mark.smoke

PCT = """VMID       Status     Lock         Name
102        running                 prowlarr
105        running                 airvpn
109        stopped                 bitmagnet
111        running                 control-panel
"""
QM = """      VMID NAME                 STATUS     MEM(MB)    BOOTDISK(GB) PID
       106 palworld             running    8192             100.00 2207
       110 ai-vm                running    49152            400.00 3011
"""
SS = """LISTEN 0      4096         0.0.0.0:9696      0.0.0.0:*    users:(("Prowlarr",pid=211,fd=245))
LISTEN 0      4096            [::]:9696         [::]:*    users:(("Prowlarr",pid=211,fd=246))
LISTEN 0      128          0.0.0.0:22        0.0.0.0:*    users:(("sshd",pid=90,fd=3))
LISTEN 0      511        127.0.0.1:3001      0.0.0.0:*    users:(("node",pid=400,fd=20))
"""


def test_guests_parse_from_both_listings_ids_ascending():
    g = ys.parse_guests(PCT, QM)
    assert [(x["id"], x["kind"], x["name"], x["status"]) for x in g] == [
        ("102", "container", "prowlarr", "running"), ("105", "container", "airvpn", "running"),
        ("106", "vm", "palworld", "running"), ("109", "container", "bitmagnet", "stopped"),
        ("110", "vm", "ai-vm", "running"), ("111", "container", "control-panel", "running")]


def test_listeners_one_per_port_noise_dropped_loopback_marked_and_unlinked():
    s = ys.parse_listeners(SS, "192.168.50.22")
    assert s == [
        {"name": "node", "port": 3001, "local_only": True, "url": ""},
        {"name": "Prowlarr", "port": 9696, "local_only": False, "url": "http://192.168.50.22:9696"},
    ]


def test_a_step_title_names_its_guests():
    assert ys.guests_named_in("Fix Control Panel Loading Sections on Container 111") == {"111"}
    assert ys.guests_named_in("VM 106: install the Palworld server") == {"106"}
    assert ys.guests_named_in("pct exec 105 -- wg show; check CT 109") == {"105", "109"}
    assert ys.guests_named_in("Install Jellyfin") == set()


def test_logins_land_on_the_guest_their_hint_names():
    guests = [{"id": "101", "name": "jellyfin", "services": [{"name": "jellyfin", "port": 8096}]},
              {"id": "111", "name": "control-panel", "services": [{"name": "node", "port": 3000}]}]
    left = ys.attach_logins(guests, [{"name": "JF_MARK", "hint": "Jellyfin login for user mark"},
                                     {"name": "PANEL_PW", "hint": "the control panel's login password"}])
    assert [lg["name"] for lg in guests[0]["logins"]] == ["JF_MARK"]
    assert [lg["name"] for lg in left] == ["PANEL_PW"]          # "control panel" ≠ "control-panel": unplaced, still shown


def _db(job_rows=()):
    db = MagicMock()
    res = MagicMock(); res.mappings.return_value.all.return_value = list(job_rows)
    db.execute = AsyncMock(return_value=res)
    return db


def test_an_unreadable_host_says_so_instead_of_listing_nothing():
    ys._CACHE.update(at=0.0, data=None)
    with patch("app.modules.assist_local_runner.runner_spec", new=AsyncMock(return_value=MagicMock(name="pve-runner"))), \
         patch("app.modules.runner_secrets.list_secrets", new=AsyncMock(return_value=[])), \
         patch("app.modules.service_truth._probe", new=AsyncMock(return_value=(None, "MCPError"))):
        out = asyncio.run(ys.read_systems(_db(), refresh=True))
    assert out["guests"] == [] and out["unread"] and "could not be read" in out["unread"][0]


def test_the_whole_read_with_a_container_that_could_not_be_read():
    ys._CACHE.update(at=0.0, data=None)
    answers = {"pct list": (True, PCT), "qm list": (True, QM),
               "pct exec 102 -- hostname -I": (True, "192.168.50.22 fd00::5"), "pct exec 102 -- ss -tlnpH": (True, SS),
               "pct exec 105 -- hostname -I": (True, "192.168.50.25"), "pct exec 105 -- ss -tlnpH": (None, "timed out"),
               "pct exec 111 -- hostname -I": (True, "192.168.50.31"), "pct exec 111 -- ss -tlnpH": (True, "")}

    async def probe(spec, cmd):
        return answers[cmd]
    from datetime import datetime, timezone
    rows = [{"id": "c28ddeb0-0000-4000-8000-000000000000", "title": "Extend homelab control panel", "status": "completed",
             "at": datetime(2026, 10, 14, tzinfo=timezone.utc), "step": "Fix Control Panel on Container 111"}]
    with patch("app.modules.assist_local_runner.runner_spec", new=AsyncMock(return_value={"name": "pve-runner"})), \
         patch("app.modules.runner_secrets.list_secrets", new=AsyncMock(return_value=[
             {"name": "P", "hint": "prowlarr admin", "for_operator": True}, {"name": "K", "hint": "api key", "for_operator": False}])), \
         patch("app.modules.service_truth._probe", new=probe):
        out = asyncio.run(ys.read_systems(_db(rows), refresh=True))
    by = {g["id"]: g for g in out["guests"]}
    assert out["runner"] == "pve-runner"
    assert by["102"]["ip"] == "192.168.50.22" and by["102"]["services"][1]["url"] == "http://192.168.50.22:9696"
    assert [lg["name"] for lg in by["102"]["logins"]] == ["P"]          # a service's own key never listed
    assert "could not be read" in by["105"]["unread"] and by["105"]["services"] == []
    assert by["111"]["services"] == [] and "unread" not in by["111"]
    assert by["111"]["jobs"][0]["title"] == "Extend homelab control panel"
    assert "guest agent" in by["106"]["unread"]                          # a running VM is not claimed empty
    assert by["109"]["services"] == [] and "unread" not in by["109"]     # stopped
    assert out["logins"] == []
