"""§17.2354 — a value a GUEST reported is never pasted into the host's shell text (review 2026-12-12, scripts-1).

`read_services` built `pct exec N -- sh -c 'ls -1d {candidates} 2>/dev/null'` with the candidates taken from the
guest's own `WorkingDirectory=` and `ExecStart --data=`. A unit saying `WorkingDirectory=/opt/x'&id&'` closed the
single-quoted payload, and the Proxmox host's `/bin/sh` ran `id`. `_probe` sent it with no engine gate.

Fixed in two places, both tested here against the real producers:
* `remote_cmd` builds every such command from argv with `shlex.quote` at each splice, and guest-reported tokens are
  allow-listed (`safe_path`/`safe_name`) -- an injected value is dropped, never read;
* `mcp_client.call_tool` refuses an unsigned `run_readonly` that `read_only_command` refuses, for every caller.
"""
from __future__ import annotations

import shlex

import pytest

from app.modules import remote_cmd as rc
from app.modules import service_truth as st
from app.modules.assist_state_check import read_only_command

SS = ('State  Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n'
      'LISTEN 0      512          *:7878      *:*    users:(("Radarr",pid=127,fd=319))\n'
      'LISTEN 0      511          0.0.0.0:3001      0.0.0.0:*    users:(("node",pid=412,fd=19))\n')


def _show(unit: str, user: str, argv: str, wd: str) -> str:
    return (f"Id={unit}\nUser={user}\nGroup={user}\nActiveState=active\nLoadState=loaded\n"
            f"ExecStart={{ path=/opt/x ; argv[]={argv} ; }}\nWorkingDirectory={wd}\n")


SHOWS = {
    # clean: the commands must keep the exact shape the gates and the operator already know
    "radarr": _show("radarr.service", "radarr", "/opt/Radarr/Radarr -nobrowser -data=/var/lib/radarr", "/opt/Radarr"),
    # hostile: every guest-reported field carries a quote-breaking payload
    "node": _show("panel.service", "svc'&id&'", "/usr/bin/node --data=/x'&touch${IFS}/tmp/pwn&'",
                  "/opt/x'&id&'"),
}


async def _read(monkeypatch, ls_out: str = "") -> list[str]:
    sent: list[str] = []

    async def probe(spec, c):
        sent.append(c)
        if "ss -tlnp" in c:
            return True, SS
        if "ps -o pid=,unit=" in c:
            return True, "127 radarr.service\n412 panel.service\n"
        if "systemctl show" in c:
            for key, text in SHOWS.items():
                if c.rstrip("'").endswith(f" {key}") or f" {key}." in c or c.rstrip("'").endswith(key + "'"):
                    return True, text
            if "radarr" in c:
                return True, SHOWS["radarr"]
            if "panel" in c:
                return True, SHOWS["node"]
            return True, "LoadState=not-found\n"
        if c.split("sh -c ", 1)[-1].startswith("'ls -1d"):
            return True, ls_out
        if "'id " in c:
            return True, "uid=999(radarr) gid=996(radarr) groups=996(radarr)\n"
        return True, ""
    monkeypatch.setattr(st, "_probe", probe)
    await st.read_services(object(), "101")
    return sent


@pytest.mark.asyncio
async def test_an_injected_unit_field_never_reaches_a_command(monkeypatch):
    sent = await _read(monkeypatch)
    assert len(sent) >= 6
    for c in sent:
        assert "&id&" not in c and "pwn" not in c and "svc'" not in c, c
        assert read_only_command(c), c
        # the host's shell sees exactly three words after the prefix: `sh`, `-c`, one payload
        prefix, _, rest = c.partition(" -- ")
        assert prefix == "pct exec 101"
        argv = shlex.split(rest)
        if argv[0] == "sh":
            assert argv[1] == "-c" and len(argv) == 3, c


@pytest.mark.asyncio
async def test_a_clean_unit_reads_in_the_shape_it_always_had(monkeypatch):
    sent = await _read(monkeypatch, ls_out="/var/lib/radarr/config.xml\n")
    assert "pct exec 101 -- sh -c 'ss -tlnp'" in sent
    assert "pct exec 101 -- sh -c 'id radarr'" in sent
    ls = [c for c in sent if "ls -1d" in c and "radarr" in c]
    assert ls == ["pct exec 101 -- sh -c 'ls -1d /var/lib/radarr/config.xml /var/lib/radarr/radarr.conf "
                  "/var/lib/radarr/settings.json /opt/Radarr/config.xml /opt/Radarr/*.ini /opt/Radarr/*.conf "
                  "/opt/Radarr/*/Saved/Config/*/*.ini /var/lib/radarr/.config/*/*.conf /var/lib/radarr/*.conf "
                  "/etc/radarr/*.xml 2>/dev/null'"]


@pytest.mark.asyncio
async def test_a_file_name_the_guest_printed_is_not_read_further(monkeypatch):
    sent = await _read(monkeypatch, ls_out="/var/lib/radarr/config.xml\n/var/lib/radarr/a';reboot;'.conf\n")
    assert not any("reboot" in c for c in sent)
    assert any("stat -c \"%U:%G %a %n\" /var/lib/radarr/config.xml" in c for c in sent)


def test_the_helper_quotes_every_splice_and_keeps_safe_words_bare():
    assert rc.in_guest_sh("101", False, rc.script("ls", "-1d", "/a/b", rc.Raw("2>/dev/null"))) == \
        "pct exec 101 -- sh -c 'ls -1d /a/b 2>/dev/null'"
    hostile = rc.in_guest_sh("101", True, rc.script("ls", "/x'&id&'"))
    assert shlex.split(hostile) == ["qm", "guest", "exec", "101", "--", "sh", "-c", "ls '/x'\"'\"'&id&'\"'\"''"]
    assert shlex.split(shlex.split(hostile)[-1]) == ["ls", "/x'&id&'"]
    assert rc.glob("/opt/a b", "/*.ini") == "'/opt/a b'/*.ini"
    with pytest.raises(ValueError):
        rc.glob("/opt", "/*;id")
    with pytest.raises(ValueError):
        rc.guest_prefix("101; id")
    assert [rc.safe_path(p) for p in ("/var/lib/radarr", "/x'&id&'", "relative", "/a/../etc", "/a b")] == \
        ["/var/lib/radarr", "", "", "", ""]
    assert [rc.safe_name(n) for n in ("radarr", "svc'&id&'", "-rf", "a@b.service")] == \
        ["radarr", "", "", "a@b.service"]
    assert rc.ssh("root@10.9.8.7", "cat /etc/hostname") == "ssh -o BatchMode=yes root@10.9.8.7 'cat /etc/hostname'"
    with pytest.raises(ValueError):
        rc.ssh("-oProxyCommand=id", "true")


def test_a_heredoc_delimiter_is_never_a_line_of_the_body():
    body = "echo a\nSCAFFOLD\nREMOTE\n"
    seen = {rc.heredoc_delimiter("SCAFFOLD", body) for _ in range(5)}
    assert len(seen) == 5 and not (seen & set(body.split("\n")))


@pytest.mark.asyncio
async def test_call_tool_refuses_an_unsigned_read_that_is_not_read_only(monkeypatch):
    from app.modules import mcp_client
    sessions: list = []

    async def _no_session(spec, fn):
        sessions.append(spec)
        raise AssertionError("a refused read must never open a session")
    monkeypatch.setattr(mcp_client, "_with_session", _no_session)
    spec = mcp_client.McpServerSpec(name="pve-runner", transport="stdio", command="true")
    for bad in ("pct exec 101 -- sh -c 'ls -1d /x'&touch${IFS}/tmp/pwn&'/config.xml 2>/dev/null'",
                "pct exec 101 -- sh -c 'id svc'&rm -rf /tmp/x&''"):
        with pytest.raises(mcp_client.McpToolError, match="not read-only"):
            await mcp_client.call_tool(spec, "run_readonly", {"command": bad, "timeout_s": 5})
    assert sessions == []
    # a read still goes through (to the transport, which this test does not have)
    with pytest.raises(Exception) as got:
        await mcp_client.call_tool(spec, "run_readonly", {"command": "pct exec 101 -- sh -c 'ss -tlnp'"})
    assert "not read-only" not in str(got.value)
    assert len(sessions) == 1
