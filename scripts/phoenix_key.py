#!/usr/bin/env python3
"""§17.3071 — mint the Phoenix SYSTEM API key the orchestrator's span exporter sends (`make phoenix-key`).

Phoenix (docker-compose.yml scaffold-phoenix) runs with authentication on once PHOENIX_SECRET is set in .env. Every
span the orchestrator exports then needs a key; a SYSTEM key belongs to Phoenix's system user, not to a person, so it
survives the admin's password changes and is revoked on its own.

    make phoenix-key                                  # = python3 scripts/phoenix_key.py
    python3 scripts/phoenix_key.py --name scaffold-orchestrator --url http://127.0.0.1:6006

It logs in as the admin (PHOENIX_ADMIN_EMAIL, default admin@localhost) with the bootstrap password PHOENIX_ADMIN_PASSWORD
(read from the environment or .env — never from argv), creates the key through Phoenix's REST API
(POST /v1/system/api_keys; API keys cannot mint keys, so a login session is required), and shows the key ONCE on
stdout with where to put it. Phoenix stores only a hash: a lost key is replaced by minting another and revoking the
old one in Phoenix's UI (Settings → API Keys).
"""
from __future__ import annotations

import argparse
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import phoenix_api  # noqa: E402

DEFAULT_NAME = "scaffold-orchestrator"


def mint(url: str, name: str, environ=None, *, timeout: float = 30) -> str:
    """Log in as the admin, create a SYSTEM key named ``name``, return the key. SystemExit names the cause."""
    opener = phoenix_api.admin_session(url, environ, timeout=timeout)
    out = phoenix_api.request_json(
        f"{url}/v1/system/api_keys",
        {"data": {"name": name, "description": "scaffold-engine OTLP span export and host scripts (§17.3071)"}},
        opener=opener, timeout=timeout)
    key = ((out or {}).get("data") or {}).get("key")
    if not key:
        raise SystemExit("Phoenix created no key (its answer had no data.key)")
    return key


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", default=None,
                    help=f"Phoenix base URL (default: $PHOENIX_URL or {phoenix_api.DEFAULT_PHOENIX_URL})")
    ap.add_argument("--name", default=DEFAULT_NAME, help="the key's name in Phoenix's key list")
    a = ap.parse_args(argv)
    url = (a.url or phoenix_api.phoenix_url()).rstrip("/")
    key = mint(url, a.name)
    print(f"Minted Phoenix SYSTEM key {a.name!r}. It is shown this once; Phoenix keeps only a hash.\n")
    print(f"PHOENIX_API_KEY={key}\n")
    print("Put that line in .env, then recreate the orchestrator so its span exporter sends it:\n"
          "    docker compose up -d scaffold-orchestrator\n"
          "Check: make deploy-smoke (the phoenix lines), or python3 scripts/phoenix_retention.py (reads with the key).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
