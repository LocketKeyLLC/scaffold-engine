#!/usr/bin/env python3
"""§17.3190 — Phoenix (the tracing UI) protected by default, with nothing to type: `make phoenix-auth`, and the step
`make deploy` runs by itself.

Before, protecting Phoenix took five expert steps: put PHOENIX_SECRET and PHOENIX_ADMIN_PASSWORD in .env, recreate
scaffold-phoenix, `make phoenix-key`, paste the printed PHOENIX_API_KEY into .env, recreate the orchestrator. Now:

    python3 scripts/phoenix_auth.py secrets   # .env gets PHOENIX_SECRET + PHOENIX_ADMIN_PASSWORD when missing
    python3 scripts/phoenix_auth.py key       # Phoenix running with auth on and no PHOENIX_API_KEY: mint it, save it
    python3 scripts/phoenix_auth.py status    # one line: protected or not, and why
    python3 scripts/phoenix_auth.py restore <backup>   # put a backup made by this script back

* New installs: install.sh writes both secrets into the first .env, so Phoenix starts protected whenever the
  observability profile is turned on, and `make deploy` mints the key the first time Phoenix runs.
* Existing installs: `make deploy` runs `secrets` before it recreates the stack (so Phoenix comes back protected)
  and `key` after; if minting fails right after this run turned auth on, deploy puts the .env backup back and
  Phoenix runs as before (scripts/deploy.sh). PHOENIX_ENABLE_AUTH=false in .env opts out; so does
  PHOENIX_AUTH_AUTO=false for the deploy step alone.

Each write first copies .env to .backups/env/<UTC time>.env (mode 600), then replaces the file atomically with the same
mode. .env is read as text, never sourced. No secret is printed, logged or put on a command line: the output says
only which names were added. The admin password is shown in the engine console (Settings › Traces) to an admin who
asks for it.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import re
import secrets
import shutil
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import phoenix_api  # noqa: E402
import phoenix_key  # noqa: E402

REPO = phoenix_api.REPO
_FALSE = ("false", "0", "no", "off")


def env_file() -> pathlib.Path:
    return pathlib.Path(os.environ.get("SCAFFOLD_ENV_FILE") or REPO / ".env")


def file_value(text: str, name: str) -> str:
    """The value of the last ``name=`` line in ``text`` (one pair of quotes removed), "" when absent."""
    pat = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}=(.*)$")
    value = ""
    for line in text.splitlines():
        m = pat.match(line.rstrip("\r"))
        if m:
            value = m.group(1).rstrip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value


def new_secret() -> str:
    """Phoenix's rule for PHOENIX_SECRET: at least 32 characters with a digit and a lowercase letter."""
    while True:
        s = secrets.token_hex(32)
        if re.search(r"\d", s) and re.search(r"[a-z]", s):
            return s


def new_password() -> str:
    return secrets.token_urlsafe(18)


def backup(path: pathlib.Path) -> pathlib.Path:
    """Copy .env to <repo>/.backups/env/<UTC time>.env, mode 600, before any write."""
    d = path.resolve().parent / ".backups" / "env"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    out = d / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{secrets.token_hex(3)}.env"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(path.read_bytes())
    return out


def write_values(path: pathlib.Path, values: dict[str, str], note: str) -> None:
    """Set each NAME=value in .env: an existing line is replaced in place, a missing one appended under ``note``.
    Atomic (temp file + rename); the result is mode 600."""
    text = path.read_text()
    lines = text.splitlines()
    added = []
    for name, value in values.items():
        pat = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}=")
        hits = [i for i, ln in enumerate(lines) if pat.match(ln)]
        if hits:
            for i in hits:
                lines[i] = f"{name}={value}"
        else:
            added.append(f"{name}={value}")
    if added:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"# {note}")
        lines.extend(added)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        os.chmod(tmp, 0o600)   # .env holds secrets: owner-only, whatever it was before
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def auth_opted_out(text: str) -> bool:
    return file_value(text, "PHOENIX_ENABLE_AUTH").strip().lower() in _FALSE


def cmd_secrets(path: pathlib.Path) -> int:
    """Add PHOENIX_SECRET / PHOENIX_ADMIN_PASSWORD when missing. Prints ``added <names> (backup <file>)``,
    ``present`` or ``opted-out``."""
    if not path.exists():
        print("phoenix_auth: no .env here — nothing to do")
        return 0
    text = path.read_text()
    if auth_opted_out(text):
        print("phoenix_auth: opted-out (PHOENIX_ENABLE_AUTH=false in .env): Phoenix stays open")
        return 0
    want = {}
    if not file_value(text, "PHOENIX_SECRET"):
        want["PHOENIX_SECRET"] = new_secret()
    if not file_value(text, "PHOENIX_ADMIN_PASSWORD"):
        want["PHOENIX_ADMIN_PASSWORD"] = new_password()
    if not want:
        print("phoenix_auth: present")
        return 0
    saved = backup(path)
    write_values(path, want, "§17.3190 — Phoenix sign-in, generated by scripts/phoenix_auth.py (the console shows the "
                             "admin password: Settings › Traces)")
    print(f"phoenix_auth: added {' '.join(sorted(want))} (backup {saved})")
    return 0


def cmd_key(path: pathlib.Path, url: str, wait_s: float) -> int:
    """Mint and save PHOENIX_API_KEY when auth is configured and none is saved. Prints ``present``, ``auth-off``,
    ``opted-out`` or ``minted (backup <file>)``; exit 1 with the cause when minting fails."""
    text = path.read_text() if path.exists() else ""
    if auth_opted_out(text):
        print("phoenix_auth: opted-out (PHOENIX_ENABLE_AUTH=false in .env)")
        return 0
    if not file_value(text, "PHOENIX_SECRET"):
        print("phoenix_auth: auth-off (no PHOENIX_SECRET in .env; run: python3 scripts/phoenix_auth.py secrets)")
        return 0
    if file_value(text, "PHOENIX_API_KEY"):
        print("phoenix_auth: present")
        return 0
    env = {"SCAFFOLD_ENV_FILE": str(path)}
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        try:
            key = phoenix_key.mint(url, phoenix_key.DEFAULT_NAME, env, timeout=15)
            break
        except SystemExit as exc:
            # Phoenix still starting (connection refused) is worth waiting for; a refused login is not
            if time.monotonic() >= deadline or "refused the admin login" in str(exc):
                print(f"phoenix_auth: could not mint the Phoenix key: {exc}", file=sys.stderr)
                return 1
        except OSError:
            if time.monotonic() >= deadline:
                print(f"phoenix_auth: could not mint the Phoenix key: Phoenix does not answer at {url}",
                      file=sys.stderr)
                return 1
        time.sleep(3)
    saved = backup(path)
    write_values(path, {"PHOENIX_API_KEY": key}, "§17.3190 — the key the engine sends to Phoenix, minted by "
                                                 "scripts/phoenix_auth.py")
    del key
    print(f"phoenix_auth: minted (backup {saved})")
    return 0


def cmd_status(path: pathlib.Path) -> int:
    text = path.read_text() if path.exists() else ""
    if auth_opted_out(text):
        print("phoenix_auth: OPEN — PHOENIX_ENABLE_AUTH=false in .env (anyone who reaches port 6006 can read traces)")
    elif not file_value(text, "PHOENIX_SECRET"):
        print("phoenix_auth: OPEN — no PHOENIX_SECRET in .env (make phoenix-auth protects it)")
    elif not file_value(text, "PHOENIX_API_KEY"):
        print("phoenix_auth: PROTECTED, but the engine has no key to send its traces (make phoenix-auth mints it)")
    else:
        print("phoenix_auth: PROTECTED — sign in as admin@localhost; the console shows the password "
              "(Settings › Traces)")
    return 0


def cmd_restore(path: pathlib.Path, saved: pathlib.Path) -> int:
    if not saved.is_file():
        print(f"phoenix_auth: no backup at {saved}", file=sys.stderr)
        return 1
    shutil.copyfile(saved, path)
    os.chmod(path, 0o600)
    print(f"phoenix_auth: restored .env from {saved}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("secrets")
    k = sub.add_parser("key")
    k.add_argument("--url", default=None, help=f"Phoenix base URL (default $PHOENIX_URL or {phoenix_api.DEFAULT_PHOENIX_URL})")
    k.add_argument("--wait", type=float, default=0.0, help="seconds to wait for Phoenix to start answering")
    sub.add_parser("status")
    r = sub.add_parser("restore")
    r.add_argument("backup")
    a = ap.parse_args(argv)
    path = env_file()
    if a.cmd == "secrets":
        return cmd_secrets(path)
    if a.cmd == "key":
        return cmd_key(path, (a.url or phoenix_api.phoenix_url()).rstrip("/"), a.wait)
    if a.cmd == "status":
        return cmd_status(path)
    return cmd_restore(path, pathlib.Path(a.backup))


if __name__ == "__main__":
    sys.exit(main())
