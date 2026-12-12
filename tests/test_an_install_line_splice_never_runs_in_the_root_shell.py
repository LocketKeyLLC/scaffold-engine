r"""§17.2439 — every value spliced into the runner install line stays ONE inert argument in the operator's root shell.

Before: `install_line` wrapped write/sudo prefixes in bare double quotes and left `--secrets-file` unquoted; a prefix
derived from an LLM-drafted runbook command (`supervised_runs.prefix_for('tee /etc/$(id)/x')` -> `tee /etc/$(id)/`)
ran `id` when the operator pasted the Machines-page line as root.
"""
from __future__ import annotations

import shlex
import subprocess

from app.modules import engine_setup as es
from app.modules import supervised_runs as sr


def test_a_drafted_command_with_shell_syntax_yields_no_prefix():
    for cmd in ("tee /etc/$(id)/x", "tee /etc/`reboot`/x", "systemctl $(reboot) x", "tee -a /etc/a;b/c",
                "cp x /etc/a|b/c", "tee '/etc/x y/z'"):
        assert sr.prefix_for(cmd) == "", cmd
    assert sr.prefix_for("tee -a /etc/caddy/Caddyfile") == "tee -a /etc/caddy/"      # the ordinary shapes still work
    assert sr.prefix_for("qm set 101 --memory 4096") == "qm set"


def test_every_splice_reaches_the_program_as_one_literal_argument(tmp_path):
    evil = ["tee /etc/$(touch pwned1)/", 'say "hi" `touch pwned2`', "it's", "qm set"]
    reads = ["cat /root/$(touch pwned3)"]
    line = es.install_line({"token": "abc$(touch pwned4)", "script_url": es.RUNNER_SCRIPT_FALLBACK_URL},
                           prefixes=evil, sudo_allow=reads, secrets_file="/etc/x y/$(touch pwned5).env")
    tail = line.split(" && python3 /tmp/local_runner_mcp.py ", 1)[1]
    argv = shlex.split(tail)                                   # what bash hands the program, word for word
    assert argv[argv.index("--write-allow") + 1:argv.index("--sudo-allow")] == evil
    assert argv[argv.index("--sudo-allow") + 1] == reads[0]
    assert argv[argv.index("--secrets-file") + 1] == "/etc/x y/$(touch pwned5).env"
    assert argv[argv.index("--token") + 1] == "abc$(touch pwned4)"
    subprocess.run(["bash", "-c", "printf '%s\\n' " + tail], cwd=tmp_path, check=True, capture_output=True)
    assert not list(tmp_path.glob("pwned*"))                    # nothing ran
    assert '"qm set"' in line                                   # a plain prefix keeps its readable form
