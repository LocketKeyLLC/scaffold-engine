"""§17.2173 — a service's ports are the ports ITS processes listen on; a command the guest could not run is unread.

- `ports_of` matched a 4-character prefix: `jellyfin` and `jellyseerr` got each other's ports.
- the fallback took the last `/` segment of the whole argv: `/usr/bin/node /opt/control-panel/server.js` →
  `server.js`, which listens on nothing.
- `qm guest exec N -- sh -c 'ss -tlnp'` in a guest without `ss` exits 127 inside the guest, qm itself exits 0, and
  the guest was recorded as running no services.
"""
from __future__ import annotations

import pytest

from app.modules import service_truth as st

SS = ('State  Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n'
      'LISTEN 0      511          0.0.0.0:8096      0.0.0.0:*    users:(("jellyfin",pid=300,fd=9))\n'
      'LISTEN 0      511          0.0.0.0:5055      0.0.0.0:*    users:(("jellyseerr",pid=301,fd=9))\n'
      'LISTEN 0      511          0.0.0.0:3001      0.0.0.0:*    users:(("node",pid=412,fd=19))\n'
      'LISTEN 0      511          0.0.0.0:4000      0.0.0.0:*    users:(("node",pid=413,fd=19))\n')
SS_QBT = ('LISTEN 0 50 *:8080 *:* users:(("qbittorrent-nox",pid=88,fd=20))\n')


def test_jellyfin_and_jellyseerr_keep_their_own_ports():
    assert st.ports_of(SS, "jellyfin") == ("8096",)
    assert st.ports_of(SS, "jellyseerr") == ("5055",)
    assert st.ports_of(SS_QBT, "qbittorrent") == ("8080",)            # one name extends the other: still a match


def test_ports_by_pid():
    assert st.ports_of_pids(SS, {"412"}) == ("3001",)
    assert st.ports_of_pids(SS, {"413", "301"}) == ("5055", "4000")
    assert st.ports_of_pids(SS, set()) == ()


def _show(unit: str, exec_start: str) -> str:
    return (f"Id={unit}\nUser=\nGroup=\nActiveState=active\nLoadState=loaded\nWorkingDirectory=/opt/x\n"
            f"ExecStart={{ path={exec_start.split()[0]} ; argv[]={exec_start} ; ignore_errors=no }}\n")


@pytest.mark.asyncio
async def test_two_node_services_each_get_their_own_port(monkeypatch):
    async def probe(spec, c):
        if "ss -tlnp" in c:
            return True, SS
        if "ps -o pid=,unit=" in c:
            return True, ("  300 jellyfin.service\n  301 jellyseerr.service\n  412 control-panel.service\n"
                          "  413 other-api.service\n")
        if "systemctl show" in c:
            for u, ex in (("control-panel", "/usr/bin/node /opt/control-panel/server.js"),
                          ("other-api", "/usr/bin/node /opt/other/server.js"),
                          ("jellyseerr", "/usr/bin/jellyseerr"), ("jellyfin", "/usr/bin/jellyfin")):
                if c.rstrip("'").endswith(" " + u):
                    return True, _show(f"{u}.service", ex)
            return True, "LoadState=not-found\n"
        return True, ""
    monkeypatch.setattr(st, "_probe", probe)
    out = await st.read_services(object(), "111")
    got = {s.unit: s.ports for s in out}
    assert got == {"jellyfin.service": ("8096",), "jellyseerr.service": ("5055",),
                   "control-panel.service": ("3001",), "other-api.service": ("4000",)}


@pytest.mark.asyncio
async def test_without_the_pid_map_the_binary_not_the_script_is_matched(monkeypatch):
    ss = 'LISTEN 0 511 0.0.0.0:3001 0.0.0.0:* users:(("node",pid=412,fd=19))\n'

    async def probe(spec, c):
        if "ss -tlnp" in c:
            return True, ss
        if "ps -o" in c:
            return True, "-\n"
        if "systemctl show" in c and c.rstrip("'").endswith(" node"):
            return True, _show("control-panel.service", "/usr/bin/node /opt/control-panel/server.js")
        return True, "LoadState=not-found\n"
    monkeypatch.setattr(st, "_probe", probe)
    out = await st.read_services(object(), "111")
    assert [(s.unit, s.ports) for s in out] == [("control-panel.service", ("3001",))]


def test_a_command_the_guest_could_not_run_is_unread():
    assert st._did_not_run("sh: 1: ss: not found\n(guest exit code 127)")
    assert st._did_not_run("bash: line 1: ss: command not found")
    assert not st._did_not_run(SS)
    assert not st._did_not_run("(guest exit code 1)")
    assert not st._did_not_run("")


@pytest.mark.asyncio
async def test_read_services_on_a_guest_without_ss_is_a_gap_not_no_services(monkeypatch):
    import json

    from app.modules import assist_local_runner as lr
    from app.modules import mcp_client

    class Res:
        is_error = False
        structured = None
        text = json.dumps({"exitcode": 127, "exited": 1, "err-data": "sh: 1: ss: not found\n"})

    async def call_tool(spec, name, args):
        return Res()
    monkeypatch.setattr(mcp_client, "call_tool", call_tool)
    assert lr.unwrap_guest_exec("qm guest exec 106 -- sh -c 'ss -tlnp'", Res.text).endswith("(guest exit code 127)")
    assert await st.read_services(object(), "106", vm=True) is None
