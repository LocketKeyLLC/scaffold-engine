"""§17.3070 — scaffold-phoenix's entrypoint: decide Phoenix's authentication from .env, then exec Phoenix.

docker-compose.yml mounts this file read-only into the Phoenix container and runs it with the image's own python
(the image is distroless: no shell to do this in). It exists because compose cannot express the rule, and Phoenix
cannot take the values compose would pass:

  * Phoenix 23 turns authentication ON by default for a non-loopback host (the container's 0.0.0.0), and the
    orchestrator's span exporter can only send a key once one is minted. So auth must be explicit (§17.2881), and it
    follows PHOENIX_SECRET: set → on, unset → off (today's hosts unchanged). PHOENIX_ENABLE_AUTH=true/false in .env
    overrides either way.
  * compose passes an unset ``${VAR:-}`` as an EMPTY string, and Phoenix refuses empties: PHOENIX_ENABLE_AUTH=""
    fails its TRUE/FALSE assert and PHOENIX_SECRET="" fails its 32-character rule — a crash loop. Blank values are
    dropped here before Phoenix reads them.

Never prints a secret: only which settings are present.
"""
from __future__ import annotations

import os
import sys
from typing import MutableMapping

#: blank → removed, so Phoenix sees "unset" rather than an invalid empty value
OPTIONAL = ("PHOENIX_ENABLE_AUTH", "PHOENIX_SECRET", "PHOENIX_ADMIN_SECRET", "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD")
_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off")
#: the image's own CMD (`docker image inspect`): an entrypoint override drops it, so it is the default argv here
PHOENIX_ARGV = ("-m", "phoenix.server.main", "serve")


def resolve(env: MutableMapping[str, str]) -> list[str]:
    """Normalize ``env`` in place; return the notes to print. SystemExit(2) on a value Phoenix would reject."""
    for name in OPTIONAL:
        if name in env and not env[name].strip():
            del env[name]
    explicit = env.get("PHOENIX_ENABLE_AUTH", "").strip().lower()
    if explicit in _TRUE:
        auth, why = True, "PHOENIX_ENABLE_AUTH"
    elif explicit in _FALSE:
        auth, why = False, "PHOENIX_ENABLE_AUTH"
    elif explicit:
        raise SystemExit(f"phoenix_launch: PHOENIX_ENABLE_AUTH must be true or false, got {explicit!r}")
    else:
        auth, why = bool(env.get("PHOENIX_SECRET")), "PHOENIX_SECRET " + ("set" if env.get("PHOENIX_SECRET") else "unset")
    env["PHOENIX_ENABLE_AUTH"] = "true" if auth else "false"
    notes = [f"phoenix_launch: authentication {'ON' if auth else 'OFF'} ({why})"]
    if auth:
        if not env.get("PHOENIX_SECRET"):
            notes.append("phoenix_launch: WARNING auth is on without PHOENIX_SECRET: Phoenix signs tokens with a "
                         "deployment-seed key and stores saved credentials under a publicly known key")
        if not env.get("PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD"):
            notes.append("phoenix_launch: WARNING no PHOENIX_ADMIN_PASSWORD: the admin keeps the default 'admin' "
                         "password, which must be reset in the UI before `make phoenix-key` can log in")
    return notes


def main(argv: list[str]) -> None:
    for note in resolve(os.environ):
        print(note, file=sys.stderr, flush=True)
    args = argv or list(PHOENIX_ARGV)
    os.execv(sys.executable, [sys.executable, *args])  # noqa: S606 — this interpreter, Phoenix's own module argv


if __name__ == "__main__":
    main(sys.argv[1:])
