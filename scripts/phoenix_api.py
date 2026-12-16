"""§17.3070 — the one way a host script talks to Phoenix: its URL, its API key, and an authenticated request.

Stdlib only (host scripts run outside the orchestrator image). Used by scripts/phoenix_retention.py and
scripts/phoenix_key.py; deploy_smoke.sh reads the same PHOENIX_API_KEY line with deploy_lib.sh's dl_env_value.

A value is read from the process environment first, else from the LAST ``NAME=`` line of $SCAFFOLD_ENV_FILE (default:
the repo's .env). The .env file is read as text, never sourced (bash strips JSON quotes and the shell copy then wins
over compose's own read); one pair of surrounding quotes is removed. A key is sent only as a request header, never
on a command line and never printed.
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import pathlib
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping

REPO = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_PHOENIX_URL = "http://127.0.0.1:6006"


def env_value(name: str, environ: Mapping[str, str] | None = None) -> str:
    """``name`` from the environment, else the last ``name=`` line of the env file; "" when neither has it."""
    env = os.environ if environ is None else environ
    if env.get(name):
        return env[name]
    path = pathlib.Path(env.get("SCAFFOLD_ENV_FILE") or REPO / ".env")
    try:
        text = path.read_text()
    except OSError:
        return ""
    pat = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}=(.*)$")
    value = ""
    for line in text.splitlines():
        m = pat.match(line.rstrip("\r"))
        if m:
            value = m.group(1)
    value = value.rstrip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value


def phoenix_url(environ: Mapping[str, str] | None = None) -> str:
    return (env_value("PHOENIX_URL", environ) or DEFAULT_PHOENIX_URL).rstrip("/")


def api_key(environ: Mapping[str, str] | None = None) -> str:
    return env_value("PHOENIX_API_KEY", environ).strip()


def auth_headers(key: str) -> dict[str, str]:
    """The header Phoenix reads an API key from; empty when there is no key (Phoenix with auth off)."""
    return {"Authorization": f"Bearer {key}"} if key else {}


class PhoenixAuthError(SystemExit):
    """Phoenix answered 401/403: the key is missing, wrong or revoked. The message names the fix, never the key."""


def request_json(url: str, payload: Any | None = None, *, key: str = "", method: str | None = None,
                 headers: Mapping[str, str] | None = None, opener: urllib.request.OpenerDirector | None = None,
                 timeout: float = 30) -> Any:
    """POST ``payload`` as JSON (GET when None) with the key's header; the decoded JSON answer (None when empty)."""
    hdrs = {"Accept": "application/json", **auth_headers(key), **(headers or {})}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        hdrs["Content-Type"] = "application/json"
    if not url.startswith(("http://", "https://")):
        raise SystemExit(f"Phoenix URL must be http(s): {url!r}")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)  # noqa: S310 — scheme checked above
    try:
        with (opener or urllib.request.build_opener()).open(req, timeout=timeout) as resp:
            body = resp.read().decode()
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            hint = ("the PHOENIX_API_KEY in .env was refused (revoked, or minted on another Phoenix volume): "
                    "mint a new one with `make phoenix-key`") if key else (
                    "Phoenix runs with authentication on and no PHOENIX_API_KEY is set: "
                    "mint one with `make phoenix-key` and put it in .env")
            raise PhoenixAuthError(f"Phoenix answered {exc.code} for {url}: {hint}") from None
        raise SystemExit(f"Phoenix answered {exc.code} for {url}: {exc.read().decode(errors='replace')[:300]}") from None
    return json.loads(body) if body.strip() else None


DEFAULT_ADMIN_EMAIL = "admin@localhost"


def admin_session(base_url: str, environ: Mapping[str, str] | None = None, *,
                  timeout: float = 30) -> urllib.request.OpenerDirector:
    """An opener holding an admin login session (Phoenix's access-token cookies).

    Some calls take no API key: minting a key ("API keys cannot mint keys") and admin-only mutations such as the
    retention policy (a SYSTEM key gets "Only admin can perform this action"). The admin is PHOENIX_ADMIN_EMAIL
    (default admin@localhost) with the bootstrap password PHOENIX_ADMIN_PASSWORD, both read from the environment or
    .env — never from argv.
    """
    password = env_value("PHOENIX_ADMIN_PASSWORD", environ)
    if not password:
        raise SystemExit("PHOENIX_ADMIN_PASSWORD is not set (environment or .env): it is the admin bootstrap password "
                         "scaffold-phoenix was started with (docker-compose.yml passes it to Phoenix as "
                         "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD).")
    email = env_value("PHOENIX_ADMIN_EMAIL", environ) or DEFAULT_ADMIN_EMAIL
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    try:
        request_json(f"{base_url.rstrip('/')}/auth/login", {"email": email, "password": password},
                     opener=opener, timeout=timeout)
    except PhoenixAuthError as exc:
        if "answered 403" in str(exc):
            raise SystemExit(
                "Phoenix refused the admin login (403): the admin still has the default 'admin' password, which "
                "Phoenix makes you reset first. Set PHOENIX_ADMIN_PASSWORD in .env before scaffold-phoenix starts "
                "with auth on (Phoenix applies it while the default is unchanged), or change the password in "
                "Phoenix's UI and set PHOENIX_ADMIN_PASSWORD to match.") from None
        raise SystemExit(
            f"Phoenix refused the admin login (401) for {email!r}: PHOENIX_ADMIN_PASSWORD does not match, or Phoenix "
            "runs with authentication off (set PHOENIX_SECRET in .env and recreate scaffold-phoenix).") from None
    return opener


def base_of(url: str) -> str:
    """``scheme://host:port`` of a Phoenix endpoint URL (``…/graphql`` → the base)."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"
