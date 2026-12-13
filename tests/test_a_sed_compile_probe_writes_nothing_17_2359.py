"""§17.2359 — the §17.1617 sed compile probe runs a DRAFTED program in the orchestrator; it must write nothing
(review 2026-12-12, runs2-1). GNU sed opens a `w FILE` output while PARSING, so `sed -n -e 's/a/b/w FILE'
</dev/null` truncated FILE at frame time. Now `--sandbox`, in an empty directory: the file is untouched and the
program is refused for reaching outside the file it edits."""
from __future__ import annotations

import shutil

import pytest

from app.modules import supervised_runs as sr

pytestmark = pytest.mark.skipif(not shutil.which("sed"), reason="needs sed")


def test_a_w_flag_writes_nothing_and_is_refused(tmp_path):
    victim = tmp_path / "victim.conf"
    victim.write_text("keep me\n")
    other = tmp_path / "made.txt"
    cmds = [f"sed -i 's/a/b/w {victim}' /etc/app.conf",
            f"sed -i -e '1w {other}' /etc/app.conf",
            "sed -i 's/^port=.*/port=8080/' /etc/app.conf"]
    out = sr.a_sed_program_that_does_not_compile(cmds)
    assert victim.read_text() == "keep me\n" and not other.exists()
    assert [o["command"][:22] for o in out] == [cmds[0][:22], cmds[1][:22]]
    assert all("OUTSIDE the file it edits" in o["why"] for o in out)


def test_a_broken_program_is_still_refused_and_a_good_one_is_not():
    bad = "sed -i '/^\\[group ai\\]$/,/^$/ { /^IN DROP/ i IN ACCEPT' /etc/pve/firewall/cluster.fw"
    out = sr.a_sed_program_that_does_not_compile([bad, "sed -n 's/x/y/p' /etc/hosts"])
    assert len(out) == 1 and "sed rejects this program" in out[0]["why"]
