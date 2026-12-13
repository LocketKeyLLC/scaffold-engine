"""§17.2449 — the develop kit's writeFile writes a large file without echoing it back, in both forms.

Before: `sudo tee PATH` copied the content to stdout; through the blocking form (execFileSync, default maxBuffer
1 MiB) a 2 MiB write threw ENOBUFS AFTER the remote write had landed, so the caller saw a failure for a write that
succeeded and skipped the chown. Driven in a real Node 20 with an `ssh` stub that runs the remote line locally.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
KIT = ROOT / "app" / "modules" / "develop_kit" / "node"
STUB = ROOT / "tests" / "fixtures" / "kit_ssh_local"

_PROG = r"""
const fs = require('fs');
const r = require('/k/remote.js');
const host = { address: 'h', user: 'u' };
const big = 'x'.repeat(2 * 1024 * 1024) + '\nend\n';
(async () => {
  const out = {};
  try { r.writeFile(host, '/w/sync.txt', big, { owner: 'svc:svc' }); out.sync = 'ok'; }
  catch (e) { out.sync = e.message.slice(0, 200); }
  try { await r.promises.writeFile(host, '/w/async.txt', big, { owner: 'svc:svc' }); out.async = 'ok'; }
  catch (e) { out.async = e.message.slice(0, 200); }
  r.writeFile(host, '/w/sync.txt', 'short\n');             // a shorter write leaves no tail of the longer file
  out.sync_len = fs.statSync('/w/async.txt').size;
  out.short = fs.readFileSync('/w/sync.txt', 'utf8');
  console.log(JSON.stringify(out));
})();
"""


def test_a_two_mib_write_succeeds_in_both_forms_and_echoes_nothing(tmp_path):
    if shutil.which("docker") is None:
        pytest.skip("needs docker to run Node 24")
    if subprocess.run(["docker", "image", "inspect", "node:24-alpine"], capture_output=True).returncode != 0:
        pytest.skip("needs the node:24-alpine image")
    r = subprocess.run(["docker", "run", "--rm", "-v", f"{KIT}:/k:ro", "-v", f"{STUB}:/stub:ro", "-v", f"{tmp_path}:/w",
                        "-e", "PATH=/stub:/usr/local/bin:/usr/bin:/bin", "node:24-alpine", "node", "-e", _PROG],
                       capture_output=True, text=True, timeout=180)
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["sync"] == "ok" and out["async"] == "ok", out
    assert out["sync_len"] == 2 * 1024 * 1024 + 5 and out["short"] == "short\n"
    assert (tmp_path / "chown.log").read_text().split("\n")[:2] == ["chown svc:svc /w/sync.txt", "chown svc:svc /w/async.txt"]
