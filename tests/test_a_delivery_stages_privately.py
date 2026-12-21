"""§17.3350 — deliver.sh decodes and fills into a PRIVATE directory, never through a predictable /tmp name.

deliver.sh runs as root on the delivery host. A carried file (one whose text would break the runbook) was decoded
with `echo … | base64 -d > /tmp/scaffold-dev-<step>--<path>`, and a secret-holding file had the real credential
filled in place at its /tmp name. A shell `>` to a predictable /tmp name follows a symlink another local user
planted there (or truncates a file that user owns), and that user can then read what lands there -- the filled-in
secret included. Only the kernel's fs.protected_symlinks / fs.protected_regular stood in the way.

These tests RUN the rendered deliver.sh with `pct` / `qm` stubbed on PATH. The stage root and mktemp's TMPDIR
point into the test's tmp_path, so no real /tmp name a delivery would use is touched and no real qm/pct runs.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess

import pytest

from app.modules import develop as dv
from app.modules import supervised_runs as sr

SECRET = 'm4de-up/t0ken"with|odd&chars'  # noqa: S105 — made-up value
MARK = dv.SECRET_MARK.format(name="APP_TOKEN")
PLAIN = "module.exports = 'plain';\n"
CFG = '{"token": "' + MARK + '"}\n'
CARRIED = "notes\n```\n## a heading line\ntoken=" + MARK + "\n"          # a fence -> carried base64
FILES = {"/opt/app/a.js": PLAIN, "/opt/app/config/c.json": CFG, "/opt/app/README.md": CARRIED}
CREDS = {"APP_TOKEN": dv.RUNNER_HELD}
NODE = {"node_key": "T9"}

_PCT = """#!/bin/bash
echo "pct $*" >> "$STUB_LOG"
grep -rl -F -- "$LEAK_NEEDLE" "$STUB_SHARED" >> "$STUB_LEAKS" 2>/dev/null || true
case "$1" in
  status) echo "status: running";;
  push) echo "$3" >> "$STUB_SRCS"; echo "$(basename "$4") $(stat -c %a "$3")" >> "${STUB_MODES:-/dev/null}"; cp "$3" "$STUB_PUSHED/$(basename "$4")";;
  exec) shift 2; [ "$1" = "--" ] && shift
        if [ "$1" = "systemctl" ] && [ "$2" = "restart" ] && [ -n "${STUB_FAIL_RESTART:-}" ]; then exit 1; fi
        if [ "$1" = "systemctl" ] && [ "$2" = "is-active" ]; then echo active; fi;;
esac
"""

_QM = """#!/bin/bash
echo "qm $*" >> "$STUB_LOG"
grep -rl -F -- "$LEAK_NEEDLE" "$STUB_SHARED" >> "$STUB_LEAKS" 2>/dev/null || true
case "$1" in
  status) echo "status: running";;
  guest)
    if [[ " $* " == *" --pass-stdin "* ]]; then
      p="${@: -1}"; p="${p#cat > }"; cat > "$STUB_PUSHED/$(basename "$p")"
    elif [[ "$*" == *"systemctl restart"* ]] && [ -n "${STUB_FAIL_RESTART:-}" ]; then exit 1
    elif [[ "$*" == *"systemctl is-active"* ]]; then echo active
    fi;;
esac
"""


class Rig:
    def __init__(self, tmp_path: pathlib.Path, monkeypatch, vm: bool, files: dict | None = None):
        self.shared = tmp_path / "shared-tmp"            # stands in for the host's world-writable /tmp
        self.private_root = tmp_path / "mktemp"         # where mktemp -d puts the private dir
        self.pushed = tmp_path / "guest"
        self.bin = tmp_path / "bin"
        for d in (self.shared, self.private_root, self.pushed, self.bin):
            d.mkdir()
        self.log, self.leaks, self.srcs = tmp_path / "calls.log", tmp_path / "leaks.log", tmp_path / "srcs.log"
        for f in (self.log, self.leaks, self.srcs):
            f.write_text("")
        monkeypatch.setattr(dv, "STAGE_ROOT", str(self.shared / "scaffold-dev"))
        (self.bin / "pct").write_text(_PCT)
        (self.bin / "qm").write_text(_QM)
        for f in ("pct", "qm"):
            (self.bin / f).chmod(0o755)
        self.host = (dv.Host(guest="106", vm=True, workdir="/opt/app", unit="app.service") if vm else
                     dv.Host(guest="111", vm=False, workdir="/opt/app", unit="app.service"))
        rb = dv.render_delivery(NODE, self.host, files or FILES, ["true"], [], CREDS)
        self.writes = {f["path"]: f["content"] for f in sr.file_writes(rb)}
        self.script = str(self.shared / "scaffold-dev-T9--deliver.sh")
        assert sr.runbook_commands(rb) == [f'APP_TOKEN="$APP_TOKEN" bash {self.script}']

    def staged(self, path: str) -> pathlib.Path:
        return self.shared / ("scaffold-dev-T9--" + path.strip("/").replace("/", "--"))

    def write_staged(self):
        """What the runner's write_file does before the run line: every visible file and deliver.sh."""
        for path, content in self.writes.items():
            pathlib.Path(path).write_text(content)

    def run(self, **extra) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(PATH=f"{self.bin}:{env['PATH']}", TMPDIR=str(self.private_root), APP_TOKEN=SECRET,
                   LEAK_NEEDLE="m4de-up", STUB_SHARED=str(self.shared), STUB_LOG=str(self.log),
                   STUB_LEAKS=str(self.leaks), STUB_SRCS=str(self.srcs), STUB_PUSHED=str(self.pushed), **extra)
        return subprocess.run(["bash", self.script], env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("vm", [False, True], ids=["ct", "vm"])
def test_a_planted_symlink_is_never_written_through_and_the_secret_stays_private(tmp_path, monkeypatch, vm):
    """(a) + (d) — a symlink pre-planted at the carried file's old /tmp name is never followed; the secret is in no
    file outside the private dir at any push; the guest still gets the right bytes with the secret filled in."""
    rig = Rig(tmp_path, monkeypatch, vm)
    rig.write_staged()
    victim = tmp_path / "attacker-reads-this"
    planted = rig.staged("/opt/app/README.md")
    assert str(planted) not in rig.writes, "the README is carried, not written by the runner"
    planted.symlink_to(victim)
    r = rig.run()
    assert r.returncode == 0, r.stderr
    assert not victim.exists(), "the carried file was decoded through the planted symlink"
    assert rig.leaks.read_text() == "", f"the secret sat in the shared dir during the run: {rig.leaks.read_text()}"
    assert SECRET not in r.stdout + r.stderr
    # the visible original the runner wrote still holds only the marker until the trap removes it
    assert not rig.staged("/opt/app/config/c.json").exists()
    # (d) the right bytes on the guest, the secret filled in (JSON-escaped in the .json)
    assert (rig.pushed / "a.js").read_text() == PLAIN
    assert json.loads((rig.pushed / "c.json").read_text()) == {"token": SECRET}
    assert (rig.pushed / "README.md").read_text() == CARRIED.replace(MARK, SECRET)
    # (c) the private dir was used and is gone
    if not vm:
        srcs = rig.srcs.read_text().split()
        assert any(s.startswith(str(rig.private_root) + "/") for s in srcs), srcs
        assert str(rig.staged("/opt/app/a.js")) in srcs, "a plain visible file is pushed from its verified /tmp name"
    assert list(rig.private_root.iterdir()) == [], "the private dir outlived the run"


@pytest.mark.parametrize("victim_path", ["/opt/app/a.js", "/opt/app/config/c.json"], ids=["plain", "secret"])
def test_a_staged_file_swapped_for_a_symlink_is_refused_before_anything_is_pushed(tmp_path, monkeypatch, victim_path):
    """(b) + (c) — a runner-written file replaced by a symlink stops the script before any backup or push; the
    private dir is removed on that failure too."""
    rig = Rig(tmp_path, monkeypatch, vm=False)
    rig.write_staged()
    elsewhere = tmp_path / "planted-content"
    elsewhere.write_text(PLAIN if victim_path.endswith(".js") else CFG)
    swapped = rig.staged(victim_path)
    swapped.unlink()
    swapped.symlink_to(elsewhere)
    r = rig.run()
    assert r.returncode != 0
    assert "is not the file the runner wrote" in r.stderr
    assert rig.log.read_text() == "", f"something ran on the guest: {rig.log.read_text()}"
    assert list(rig.pushed.iterdir()) == []
    assert SECRET not in elsewhere.read_text()
    assert list(rig.private_root.iterdir()) == [], "the private dir outlived a refused run"


def test_the_private_dir_is_gone_when_a_later_step_fails(tmp_path, monkeypatch):
    """(c) — a failure after the push (the restart) still removes the private dir and the staged secret copy."""
    rig = Rig(tmp_path, monkeypatch, vm=False)
    rig.write_staged()
    r = rig.run(STUB_FAIL_RESTART="1")
    assert r.returncode != 0
    assert "pct push" in rig.log.read_text(), "the failure came after the push"
    srcs = rig.srcs.read_text().split()
    assert any(s.startswith(str(rig.private_root) + "/") for s in srcs), srcs
    assert list(rig.private_root.iterdir()) == []
    assert not rig.staged("/opt/app/config/c.json").exists()


def test_the_private_stage_passes_the_engines_own_shape_gates(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, vm=False)
    sh = rig.writes[rig.script]
    assert subprocess.run(["bash", "-n"], input=sh, text=True, check=False).returncode == 0
    assert sh.count("trap ") == 1, "one EXIT trap: a second would replace the first"
    cmds, files = [f'APP_TOKEN="$APP_TOKEN" bash {rig.script}'], [{"path": p, "content": c} for p, c in rig.writes.items()]
    assert sr.variables_nothing_sets(cmds, files, {"secrets": ["APP_TOKEN"]}) == []
    assert sr.a_pipe_the_guest_agent_never_reads(cmds, files) == []
    assert not sr.is_develop_delivery([]) and sr.is_develop_delivery(
        [{"path": "/tmp/scaffold-dev-T9--deliver.sh", "content": ""}])


def test_a_carried_file_without_a_secret_keeps_its_old_mode(tmp_path, monkeypatch):
    """§17.3351 — umask 077 is for what holds the key: a carried page with no secret is decoded under the caller's
    umask (0644 under 022, as before), since `pct push` may copy the source's mode into the guest; the secret-
    holding copy is still 0600."""
    page = "<p>docs</p>\n```\n## a heading line\n"                 # a fence -> carried, no marker
    rig = Rig(tmp_path, monkeypatch, vm=False, files={**FILES, "/opt/app/page.md": page})
    rig.write_staged()
    modes = tmp_path / "modes.log"
    old = os.umask(0o022)
    try:
        r = rig.run(STUB_MODES=str(modes))
    finally:
        os.umask(old)
    assert r.returncode == 0, r.stderr
    got = dict(line.split() for line in modes.read_text().splitlines())
    assert got["page.md"] == "644", got
    assert got["README.md"] == "600" and got["c.json"] == "600", got
    assert (rig.pushed / "page.md").read_text() == page
    assert list(rig.private_root.iterdir()) == [], "the private dir outlived the run"
