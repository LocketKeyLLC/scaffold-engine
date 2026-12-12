"""§17.2363 — a show name from the step title reaches the guest's shell as ONE inert argument (review 2026-12-12,
runs2-4). The completeness rewrite stripped only `"`/`\\` and spliced the title into `"{show}"` inside the
guest's `sh -c`, so `$(…)`, backticks and `$VAR` in a planner-written title ran as root in the guest."""
from __future__ import annotations

import shlex
import subprocess

from app.modules import service_truth as st
from app.modules import supervised_runs as sr

SONARR = st.ServiceTruth(guest="104", unit="sonarr.service", name="sonarr", ports=("8989",))


def _run_for(show: str) -> str:
    node = {"title": f"Check {show} completeness", "description": "every season and episode",
            "prompt_template": ""}
    cmds, _v, notes = sr.rewrite_completeness_check(node, ["true"], ["true"], [SONARR], {})
    assert notes, show
    return cmds[0]


def test_every_hostile_title_is_one_literal_argument_in_the_guest():
    for show in ("Scrubs", "$(touch /tmp/pwn)", "`id`", "It's $HOME", 'A "quoted" one', "back\\slash"):
        run = _run_for(show)
        argv = shlex.split(run)
        assert argv[:5] == ["pct", "exec", "104", "--", "sh"] and argv[5] == "-c" and len(argv) == 7
        payload = argv[6]
        # what the guest's shell hands the program: a real shell runs the real payload, with an empty library
        probe = "curl() { echo '[]'; }; " + payload
        out = subprocess.run(["sh", "-c", probe], capture_output=True, text=True, timeout=20).stdout
        assert out.strip() == f"RESULT: NOT IN LIBRARY ({show})", (show, out)


def test_a_plain_title_keeps_its_shape():
    assert _run_for("Scrubs").endswith(' "Scrubs"\'')
    assert sr.shell_data_arg("--series=How I Met Your Mother") == '"--series=How I Met Your Mother"'
    assert sr.shell_data_arg("$(id)") == "'$(id)'"
