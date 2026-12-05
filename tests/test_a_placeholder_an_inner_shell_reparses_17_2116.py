"""§17.2116/§17.2117 — a value spliced where a second shell parses it is checked by THAT shell's rule.

`check_inputs` classed `<NAME>` inside `sh -c '…'` / `pct exec N -- bash -c '…'` / `ssh host '…'` as `sq` and refused
only `'` and newline -- but the inner shell re-parses the script, so `bob; touch /tmp/pwned2` ran. A bare value with a
leading `-` became an option (`curl <URL>`, URL=`-o/etc/cron.d/x`). The rehearsal's chunked read put a single-quoted
path inside `sh -c "…"`, where `$` and backticks still expand.
"""
import asyncio
import shlex

import pytest

from app.modules.supervised_runs import check_inputs, placeholder_contexts, substitute

REFUSED = [
    ("pct exec 111 -- bash -c 'echo \"<NAME>\" > /etc/hostname'", "NAME", "x$(touch /tmp/pwned)"),
    ("sh -c 'useradd -m <USER>'", "USER", "bob; touch /tmp/pwned2"),
    ("ssh root@10.0.0.5 'systemctl restart <UNIT>'", "UNIT", "x;reboot"),
    ('bash -lc "useradd <USER>"', "USER", "bob; id"),
    ("su - app -c 'touch <FILE>'", "FILE", "a b"),
    ("curl <URL>", "URL", "-o/etc/cron.d/x"),
    ("ls <DIR>", "DIR", "~root"),
]
ACCEPTED = [
    ("echo '<GREETING>' > /tmp/x", "GREETING", "hello world; fine"),          # one shell: sq holds it
    ('echo "<KEY>" >> ~/.ssh/authorized_keys', "KEY", "ssh-rsa AAAA root@pve"),  # §17.1282's live case
    ("sh -c 'useradd -m <USER>'", "USER", "bob"),
    ("pct exec 111 -- bash -c 'echo \"<NAME>\" > /etc/hostname'", "NAME", "my host"),
    ("curl <URL>", "URL", "http://h:80/x"),
    ("ls <DIR>", "DIR", "/srv/a-b~c"),
]


def test_each_case_in_one_block_is_judged_by_its_own_context():
    names = [f"N{i}" for i in range(len(REFUSED) + len(ACCEPTED))]
    texts, values = [], {}
    for n, (cmd, ph, v) in zip(names, REFUSED + ACCEPTED, strict=True):
        texts.append(cmd.replace(f"<{ph}>", f"<{n}>"))
        values[n] = v
    clean, problems = check_inputs(names, values, texts)
    bad = {p["name"] for p in problems}
    assert bad == set(names[:len(REFUSED)]), problems
    assert set(clean) == set(names[len(REFUSED):])


@pytest.mark.parametrize("cmd,want", [
    ("sh -c 'useradd -m <X>'", {"sq", "inner_bare"}),
    ("pct exec 111 -- bash -c 'echo \"<X>\" > /etc/hostname'", {"sq", "inner_dq"}),
    ("echo '<X>'", {"sq"}),
    ("printf '%s' \"<X>\"", {"dq"}),
    ("curl <X>", {"bare"}),
])
def test_contexts(cmd, want):
    assert placeholder_contexts("X", [cmd]) == want


def test_an_accepted_value_substitutes_into_no_second_command():
    cmd = "sh -c 'useradd -m <USER>'"
    clean, problems = check_inputs(["USER"], {"USER": "bob"}, [cmd])
    assert not problems and substitute([cmd], clean) == ["sh -c 'useradd -m bob'"]


def test_the_chunked_read_quotes_the_whole_script(monkeypatch):
    from app.modules import rehearsal
    from app.modules import service_truth as st
    calls: list[str] = []
    path = "/opt/a$(touch /tmp/p)`id`.html"

    async def probe(spec, cmd):
        calls.append(cmd)
        if "stat -c" in cmd:
            return True, "3\n"
        return True, "YWJj\n"
    monkeypatch.setattr(st, "_probe", probe)
    assert asyncio.run(rehearsal._cat_in_chunks(None, "111", False, path)) == "abc"
    chunk = next(c for c in calls if "base64" in c)
    argv = shlex.split(chunk)
    assert argv[-3:-1] == ["sh", "-c"]
    assert shlex.split(argv[-1])[:3] == ["base64", "-w0", path]   # the outer shell hands the path over untouched
    assert '"' not in chunk.split(" sh -c ", 1)[1][:1]
