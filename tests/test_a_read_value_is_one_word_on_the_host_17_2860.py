"""§17.2860–2862 — the reads #1351 left string-built: a value is one literal word, never shell text.

Review 2026-12-12 (theme T2, "shell built from strings"): #1351 moved the engine's remote commands onto
`app.modules.remote_cmd` but left three families pasting a value into the text the Proxmox host's shell parses:

- `address_watch.stale_checks`: `pct exec N -- sh -c "grep … -e '{old}' …"` — `old` is a guest's address reading.
- `runbook_preconditions`: `sh -c 'grep -c "^\\[" {path}'` (the path is the DRAFT's own `>> "…"` target),
  `grep -c -F -- "{anchor}" {cand}` (the sed target from the draft), `grep -c -i -F -- "{name}" {cfg}` (a measured
  config path).
- `develop.journal_check`: `sh -c 'journalctl -u {unit} …'` (a measured unit name).

Each test hands the REAL producer hostile values (a quote, `$(…)`, a backtick, `;`, a newline), parses the produced
command back with `shlex.split` — at both levels when there is an inner `sh -c` — and finds the value as ONE
argument. Then the produced command is run through a real shell with stub `pct`/`grep`/`journalctl` that record
their argv: nothing the value carries runs, and the reader gets the value verbatim. Plain values give the same
argv as the old f-strings (and, where the old text had no quote to escape, the same bytes).
"""
from __future__ import annotations

import os
import pathlib
import shlex
import subprocess
import textwrap

import pytest

from app.modules import address_watch as aw
from app.modules import develop as dv
from app.modules import runbook_preconditions as rp
from app.modules.assist_state_check import read_only_command
from app.modules.service_truth import ServiceTruth

HOSTILE = [
    "a'b",
    "$(touch PWNED)",
    "`touch PWNED`",
    "x; touch PWNED",
    "x\ntouch PWNED",
    "\"; touch PWNED; \"",
    "x' ; touch PWNED ; '",
]
#: path-shaped versions (the precondition readers only act on absolute paths with no whitespace break)
HOSTILE_PATHS = [
    "/opt/a'b.conf",
    "/opt/$(touch PWNED).conf",
    "/opt/`touch PWNED`.conf",
    "/opt/x;touch PWNED;.conf",
    "/opt/x'&touch PWNED&'.conf",
]


# ------------------------------------------------------------------ a real shell with recording stubs


def _shell_run(tmp_path: pathlib.Path, cmd: str) -> list[list[str]]:
    """Run ``cmd`` through bash with stub `pct` (drops `exec N --`, runs the rest), `qm`, `grep` and `journalctl`
    (each records its argv). Returns the recorded argv lists; asserts nothing the value carried ran."""
    bindir, work = tmp_path / "bin", tmp_path / "work"
    bindir.mkdir(exist_ok=True)
    work.mkdir(exist_ok=True)
    log = tmp_path / "argv.log"
    rec = textwrap.dedent("""\
        #!/bin/sh
        { printf '%s' "$(basename "$0")"; for a in "$@"; do printf '\\037%s' "$a"; done; printf '\\036'; } >> "$ARGV_LOG"
        """)
    for name in ("grep", "journalctl"):
        (bindir / name).write_text(rec)
        (bindir / name).chmod(0o755)
    (bindir / "pct").write_text('#!/bin/sh\nshift 3\nexec "$@"\n')
    (bindir / "qm").write_text('#!/bin/sh\nshift 4\nexec "$@"\n')
    for name in ("pct", "qm"):
        (bindir / name).chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "ARGV_LOG": str(log), "HOME": str(work)}
    subprocess.run(["bash", "-c", cmd], cwd=work, env=env, timeout=20, check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert not (work / "PWNED").exists(), f"the value ran as code: {cmd!r}"
    assert not any(p.name == "PWNED" for p in tmp_path.rglob("PWNED")), cmd
    raw = log.read_text() if log.exists() else ""
    return [r.split("\x1f") for r in raw.split("\x1e") if r]


# ------------------------------------------------------------------ §17.2860 address_watch.stale_checks


def _old_stale_check(gid: str, vm: bool, old: str) -> str:
    """The pre-§17.2860 f-string, kept to prove a plain address gives the same argv."""
    skip = ("--exclude-dir=node_modules --exclude-dir=.git --exclude-dir=logs --exclude='*.bak*' --exclude='*.orig' "
            "--exclude='*.old' --exclude='*.log'")
    pre = f"qm guest exec {gid} --" if vm else f"pct exec {gid} --"
    if gid:
        return (f"{pre} sh -c \"grep -rIlE {skip} -e '{aw._addr_ere(old)}' /etc /opt /srv /home /root "
                f"2>/dev/null; true\"")
    return f"grep -rIlE -e '{aw._addr_ere(old)}' /etc/pve/firewall /etc/hosts 2>/dev/null; true"


def _stale(old: str, title: str) -> tuple:
    return ({"node_key": "T1", "title": title}, {"id": "104", "old": old, "new": "10.9.8.7"}, "CT 104")


def _guest_inner(cmd: str, prefix: list[str]) -> list[str]:
    outer = shlex.split(cmd)
    assert outer[:len(prefix)] == prefix and outer[len(prefix):len(prefix) + 2] == ["sh", "-c"], outer
    assert len(outer) == len(prefix) + 3, f"the payload is not ONE word: {outer}"
    return shlex.split(outer[-1])


def test_a_plain_address_gives_the_same_command_as_before():
    old = "10.20.30.40"
    for title, prefix, vm in (("Repoint container 104", ["pct", "exec", "104", "--"], False),
                              ("Repoint VM 104", ["qm", "guest", "exec", "104", "--"], True)):
        (c,) = aw.stale_checks([_stale(old, title)])
        was = _old_stale_check("104", vm, old)
        assert _guest_inner(c, prefix) == _guest_inner(was, prefix), (c, was)
        assert read_only_command(c, runner_side=True), c
    (c,) = aw.stale_checks([_stale(old, "Repoint the firewall rules")])
    assert c == _old_stale_check("", False, old)          # the host form is byte-identical
    assert read_only_command(c, runner_side=True), c


def test_a_hostile_address_is_one_pattern_word_in_the_guest_and_on_the_host(tmp_path):
    guest = aw.stale_checks([_stale(v, "Repoint container 104") for v in HOSTILE[:6]])
    host = aw.stale_checks([_stale(v, "Repoint the firewall rules") for v in HOSTILE[:6]])
    host += aw.stale_checks([_stale(v, "Repoint the firewall rules") for v in HOSTILE[6:]])
    assert len(guest) == 6 and len(host) == len(HOSTILE)
    for c, v in zip(guest, HOSTILE, strict=False):
        inner = _guest_inner(c, ["pct", "exec", "104", "--"])
        assert inner[inner.index("-e") + 1] == aw._addr_ere(v), (v, inner)
        assert inner[-2:] == ["2>/dev/null;", "true"], inner
        (g,) = [a for a in _shell_run(tmp_path, c) if a[0] == "grep"]
        assert g[g.index("-e") + 1] == aw._addr_ere(v), (v, g)
        assert g[-5:] == ["/etc", "/opt", "/srv", "/home", "/root"], g
        (tmp_path / "argv.log").unlink(missing_ok=True)
    for c, v in zip(host, HOSTILE, strict=True):
        argv = shlex.split(c)
        assert argv == ["grep", "-rIlE", "-e", aw._addr_ere(v), "/etc/pve/firewall", "/etc/hosts",
                        "2>/dev/null;", "true"], argv
        (g,) = [a for a in _shell_run(tmp_path, c) if a[0] == "grep"]
        assert g == ["grep", "-rIlE", "-e", aw._addr_ere(v), "/etc/pve/firewall", "/etc/hosts"], g
        (tmp_path / "argv.log").unlink(missing_ok=True)


# ------------------------------------------------------------------ §17.2861 runbook_preconditions reads


class _Spec:
    endpoint = "http://198.51.100.7:8790/mcp/"


class _Res:
    def __init__(self, text: str, is_error: bool = False):
        self.structured, self.text, self.is_error = None, text, is_error


def _transport(monkeypatch, answer):
    """Patch the TRANSPORT only, so the real `_read` and the real producers run."""
    seen: list[str] = []

    async def fake_call_tool(spec, tool, args, **kw):
        seen.append(args["command"])
        return _Res(answer(args["command"]))

    import app.modules.mcp_client as mc
    monkeypatch.setattr(mc, "call_tool", fake_call_tool)
    return seen


@pytest.mark.asyncio
async def test_a_drafted_append_target_is_one_word_to_grep(monkeypatch, tmp_path):
    seen = _transport(monkeypatch, lambda cmd: "3\n")
    texts = [f"echo 'k=v' >> \"{p}\"" for p in HOSTILE_PATHS]
    out = await rp.a_bare_append_lands_in_the_last_section(_Spec(), texts, "105")
    assert len(seen) == len(HOSTILE_PATHS), seen
    for c, p in zip(seen, HOSTILE_PATHS, strict=True):
        assert shlex.split(c) == ["pct", "exec", "105", "--", "grep", "-c", "^\\[", p], c
        calls = _shell_run(tmp_path, c)
        assert calls == [["grep", "-c", "^\\[", p]], (c, calls)
        (tmp_path / "argv.log").unlink(missing_ok=True)
    assert len(out) == len(HOSTILE_PATHS)                     # still judged: 3 sections, a bare append


@pytest.mark.asyncio
async def test_a_plain_append_target_reads_the_same_argv_as_before(monkeypatch):
    seen = _transport(monkeypatch, lambda cmd: "0\n")
    p = "/var/lib/qbittorrent/.config/qBittorrent/qBittorrent.conf"
    await rp.a_bare_append_lands_in_the_last_section(_Spec(), [f"echo 'k=v' >> {p}"], "105")
    was = f"pct exec 105 -- sh -c 'grep -c \"^\\[\" {p}'"
    (c,) = seen
    assert shlex.split(c)[4:] == shlex.split(shlex.split(was)[-1]), (c, was)
    assert read_only_command(c, runner_side=True), c


@pytest.mark.asyncio
async def test_a_drafted_sed_target_is_one_word_to_grep(monkeypatch, tmp_path):
    seen = _transport(monkeypatch, lambda cmd: "1\n")
    texts = [f"sed -i 's|<ContentType>.*</ContentType>|<ContentType>movies</ContentType>|' \"{p}\""
             for p in HOSTILE_PATHS]
    await rp.an_in_place_edit_the_file_cannot_match(_Spec(), texts, "101")
    assert len(seen) == len(HOSTILE_PATHS), seen
    for c, p in zip(seen, HOSTILE_PATHS, strict=True):
        assert shlex.split(c) == ["pct", "exec", "101", "--", "grep", "-c", "-F", "--", "</ContentType>", p], c
        assert _shell_run(tmp_path, c) == [["grep", "-c", "-F", "--", "</ContentType>", p]], c
        (tmp_path / "argv.log").unlink(missing_ok=True)


def _svc(cfg: str) -> ServiceTruth:
    return ServiceTruth(guest="103", unit="radarr.service", name="radarr", state="active", ports=("7878",),
                        data_dir="/var/lib/radarr", configs=(cfg,))


@pytest.mark.asyncio
async def test_a_measured_config_path_is_one_word_to_grep(monkeypatch, tmp_path):
    seen = _transport(monkeypatch, lambda cmd: "0\n")
    verify = ["pct exec 103 -- curl -s http://127.0.0.1:7878/api/v3/downloadclient"]
    for p in HOSTILE_PATHS:
        texts = [f"pct exec 103 -- sed -i 's|</Config>|<DownloadClient>x</DownloadClient></Config>|' {p}"]
        out = await rp.writes_where_the_check_does_not_read(_Spec(), texts, verify, [_svc(p)])
        assert len(out) == 1, (p, out)
    assert len(seen) == len(HOSTILE_PATHS), seen
    for c, p in zip(seen, HOSTILE_PATHS, strict=True):
        assert shlex.split(c) == ["pct", "exec", "103", "--", "grep", "-c", "-i", "-F", "--", "downloadclient", p]
        assert _shell_run(tmp_path, c) == [["grep", "-c", "-i", "-F", "--", "downloadclient", p]], c
        (tmp_path / "argv.log").unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_a_plain_config_path_reads_the_same_argv_as_before(monkeypatch):
    seen = _transport(monkeypatch, lambda cmd: "0\n")
    p = "/var/lib/radarr/config.xml"
    texts = [f"pct exec 103 -- sed -i 's|</Config>|<DownloadClient>x</DownloadClient></Config>|' {p}"]
    await rp.writes_where_the_check_does_not_read(
        _Spec(), texts, ["curl -s http://127.0.0.1:7878/api/v3/downloadclient"], [_svc(p)])
    (c,) = seen
    assert c == f"pct exec 103 -- grep -c -i -F -- downloadclient {p}"
    assert shlex.split(c) == shlex.split(f'pct exec 103 -- grep -c -i -F -- "downloadclient" {p}')
    assert read_only_command(c, runner_side=True), c


# ------------------------------------------------------------------ §17.2862 develop.journal_check


def _host(unit: str, vm: bool = False) -> dv.Host:
    return dv.Host(guest="111", vm=vm, workdir="/opt/panel", unit=unit)


def test_a_plain_unit_gives_byte_identical_journal_check():
    for vm, pre in ((False, "pct exec 111 --"), (True, "qm guest exec 111 --")):
        got = dv.journal_check(_host("panel-backend.service", vm))
        assert got == f"{pre} sh -c 'journalctl -u panel-backend.service --since -3min --no-pager -o cat | tail -n 40'"
        assert read_only_command(got, runner_side=True), got


def test_a_hostile_unit_is_one_word_to_journalctl(tmp_path):
    for u in HOSTILE:
        c = dv.journal_check(_host(u))
        inner = _guest_inner(c, ["pct", "exec", "111", "--"])
        assert inner[:3] == ["journalctl", "-u", u] and inner[3:] == [
            "--since", "-3min", "--no-pager", "-o", "cat", "|", "tail", "-n", "40"], inner
        calls = _shell_run(tmp_path, c)
        assert calls == [["journalctl", "-u", u, "--since", "-3min", "--no-pager", "-o", "cat"]], (u, calls)
        (tmp_path / "argv.log").unlink(missing_ok=True)


# ------------------------------------------------------------------ the gate bites on the old shape


def test_the_splice_rule_covers_these_modules():
    rule = (pathlib.Path(__file__).resolve().parent.parent / "rules" / "ast-grep" / "no-splice-into-sh-c.yml")
    files = rule.read_text()
    for m in ("app/modules/address_watch.py", "app/modules/runbook_preconditions.py", "app/modules/develop.py"):
        assert f"  - {m}\n" in files, m
    assert os.path.exists(rule)


def test_the_host_runner_still_takes_every_new_shape(monkeypatch):
    """The live pve-runner judges with its own `read_only` (shlex, not tree-sitter): the re-quoted text must still be
    a read there, or every one of these reads comes back refused and judges nothing."""
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
    import local_runner_mcp as r
    cs = aw.stale_checks([_stale("10.20.30.40", "Repoint container 104"),
                          _stale("10.20.30.40", "Repoint VM 104"),
                          _stale("10.20.30.40", "Repoint the firewall rules")])
    cs += [rp._guest_read("105", "grep", "-c", "^\\[", "/var/lib/q/qBittorrent.conf"),
           rp._guest_read("101", "grep", "-c", "-F", "--", "</ContentType>", "/var/lib/j/options.xml"),
           rp._guest_read("103", "grep", "-c", "-i", "-F", "--", "downloadclient", "/var/lib/radarr/config.xml"),
           dv.journal_check(_host("panel-backend.service")), dv.journal_check(_host("panel-backend.service", True))]
    assert len(cs) == 8
    for c in cs:
        ok, why = r.read_only(c)
        assert ok, (c, why)



# ------------------------------------------------------------------ §17.2863 sibling host-level pastes


def _sonarr(unit: str, data: str) -> ServiceTruth:
    return ServiceTruth(guest="104", unit=unit, name="sonarr", state="active", user="sonarr", group="sonarr",
                        argv="/opt/Sonarr/Sonarr -nobrowser", data_dir=data, ports=("8989",))


_T5 = {"node_key": "T5", "title": "Update Sonarr to 4.0.20.3014", "tool": "Shell"}


def test_an_arr_update_keeps_a_plain_unit_and_data_dir_byte_identical():
    from app.modules import arr_update as au
    cmds, verify, _ = au.block(_T5, [_sonarr("sonarr.service", "/var/lib/sonarr")])
    assert verify == ["pct exec 104 -- systemctl is-active sonarr.service"]
    assert cmds[-1].endswith(" 8989 v3 4.0.20.3014 /var/lib/sonarr/config.xml"), cmds[-1]


def test_an_arr_update_quotes_a_measured_unit_and_data_dir_on_the_host(tmp_path):
    from app.modules import arr_update as au
    for v in HOSTILE_PATHS:
        cmds, verify, _ = au.block(_T5, [_sonarr("sonarr.service", v)])
        argv = shlex.split(cmds[-1])
        assert argv[:6] == ["pct", "exec", "104", "--", "python3", "-c"] and argv[-1] == v + "/config.xml", argv
        assert len(argv) == 11, argv
    stub = tmp_path / "bin" / "systemctl"
    for u in ("son'arr.service", "x;touch PWNED.service", "$(touch PWNED).service", "a\\x2db.service"):
        _cmds, verify, _ = au.block(_T5, [_sonarr(u, "/var/lib/sonarr")])
        assert shlex.split(verify[0]) == ["pct", "exec", "104", "--", "systemctl", "is-active", u], verify
        stub.parent.mkdir(exist_ok=True)
        stub.write_text('#!/bin/sh\n{ printf systemctl; for a in "$@"; do printf \'\\037%s\' "$a"; done; '
                        'printf \'\\036\'; } >> "$ARGV_LOG"\n')
        stub.chmod(0o755)
        assert _shell_run(tmp_path, verify[0]) == [["systemctl", "is-active", u]], (u, verify)
        (tmp_path / "argv.log").unlink(missing_ok=True)


def test_an_api_route_check_quotes_the_measured_unit():
    from app.modules import api_route_check as arc
    plain = ServiceTruth(guest="111", unit="control-panel.service", name="control-panel", state="active",
                         ports=("3092",))
    assert "pct exec 111 -- systemctl is-active control-panel.service\n" in arc.runbook(plain, ["/api/a"], None)
    for u in ("cp'x.service", "x;touch PWNED.service", "$(touch PWNED).service"):
        svc = ServiceTruth(guest="111", unit=u, name="control-panel", state="active", ports=("3092",))
        for text in (arc.runbook(svc, ["/api/a"], None), arc.sections_runbook(svc, {"/api/a": ["x"]}, None)):
            line = text.split("## Verify\n\n```bash\n", 1)[1].split("\n", 1)[0]
            assert shlex.split(line) == ["pct", "exec", "111", "--", "systemctl", "is-active", u], line
