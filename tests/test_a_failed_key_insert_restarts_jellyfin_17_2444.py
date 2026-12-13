"""§17.2444 — the Jellyfin key-create script starts Jellyfin again even when its INSERT fails.

Before: `systemctl stop jellyfin; INSERT; commit; systemctl start jellyfin` with nothing around the INSERT -- a
'database is locked' or a NOT NULL failure exited with a traceback and left the operator's media server stopped.
The engine's own script is run here against a scratch database and a `systemctl` that records its calls.
"""
import os
import sqlite3
import stat
import subprocess

from app.modules import machine_values as mv


def _run(tmp_path, *, fail: bool):
    db = tmp_path / "jellyfin.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE ApiKeys (Id INTEGER PRIMARY KEY, AccessToken TEXT, Name TEXT, AppName TEXT, "
              "DateCreated TEXT, DateLastActivity TEXT)")
    if fail:
        c.execute("CREATE TRIGGER no_keys BEFORE INSERT ON ApiKeys BEGIN SELECT RAISE(ABORT, 'database is locked'); END")
    c.commit()
    c.close()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "systemctl.log"
    fake = bindir / "systemctl"
    fake.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    script = mv._JELLYFIN_CREATE.replace(mv._JELLYFIN_DB, str(db))
    r = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                       env={**os.environ, "PATH": f"{bindir}:{os.environ.get('PATH', '')}"})
    return r, log.read_text().split("\n") if log.exists() else []


def test_a_failed_insert_still_starts_jellyfin(tmp_path):
    r, calls = _run(tmp_path, fail=True)
    assert r.returncode != 0 and "database is locked" in r.stderr
    assert [c for c in calls if c] == ["stop jellyfin", "start jellyfin"]


def test_a_good_insert_creates_the_key_and_starts_jellyfin(tmp_path):
    r, calls = _run(tmp_path, fail=False)
    assert r.returncode == 0 and "key created" in r.stdout
    assert [c for c in calls if c][:2] == ["stop jellyfin", "start jellyfin"]
    assert set(c for c in calls if c) == {"stop jellyfin", "start jellyfin"}
