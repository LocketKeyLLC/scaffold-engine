"""§17.2286 — the research block tells the model what bash really does with
quotes and braces, and every fact it states holds in a real bash."""
from __future__ import annotations

import shutil
import subprocess

import pytest

from app.modules.assist_research_lib import SHELL_QUOTING_FACTS, _render_research_block

_BASH = shutil.which("bash")


def _bash(script: str) -> str:
    return subprocess.run([_BASH, "--norc", "--noprofile", "-c", script], capture_output=True,
                          text=True, check=True, env={"PATH": "/usr/bin:/bin", "X": "dollar"}).stdout


def test_the_research_block_carries_the_facts():
    block = _render_research_block([{"kind": "web", "query": "docker volume inspect format", "url": "u",
                                     "text": "Use single quotes so the shell does not expand the braces."}])
    assert SHELL_QUOTING_FACTS in block
    assert block.index(SHELL_QUOTING_FACTS) < block.index("Use single quotes so the shell")


@pytest.mark.skipif(_BASH is None, reason="no bash")
@pytest.mark.parametrize("script, expected", [
    # braces are never expanded inside quotes; a bare Go template is not brace-expanded
    ('printf "%s\\n" "{{.Mountpoint}}"', "{{.Mountpoint}}\n"),
    ("printf '%s\\n' '{{.Mountpoint}}'", "{{.Mountpoint}}\n"),
    ('printf "%s\\n" {{.Mountpoint}}', "{{.Mountpoint}}\n"),
    ('printf "%s\\n" "a{b,c}"', "a{b,c}\n"),
    # brace expansion needs a comma or `..` and no quotes
    ('printf "%s\\n" a{b,c}', "ab\nac\n"),
    ('printf "%s\\n" {1..2}', "1\n2\n"),
    # inside double quotes `$` and backticks expand; single quotes keep them
    ('printf "%s\\n" "{{ $X }}"', "{{ dollar }}\n"),
    ("printf '%s\\n' '{{ $X }}'", "{{ $X }}\n"),
    ('printf "%s\\n" "`echo hi`"', "hi\n"),
])
def test_every_stated_fact_holds_in_bash(script, expected):
    assert _bash(script) == expected
