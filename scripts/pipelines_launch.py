"""§17.3200 — open-webui-pipelines' entrypoint: serve the UNCHANGED upstream app behind a Bearer gate on every route.

The pinned pipelines server (ghcr.io/open-webui/pipelines, /app/main.py) checks its key only on some routes (models,
the pipelines list/add/upload/delete/reload). ``GET /{id}/valves``, ``GET /{id}/valves/spec``,
``POST /{id}/valves/update``, ``POST /{id}/filter/inlet|outlet`` and ``POST /chat/completions`` (and their ``/v1/``
twins) answer anyone who can reach port 9099 — every container on ai-network: read the valves, point the pipelines
at another engine, run chats as the pipelines' engine key.

docker-compose.yml mounts this file read-only into the container and runs it with the image's own python. It:

  1. refuses to start unless PIPELINES_API_KEY is set, at least MIN_KEY_LEN characters and not upstream's built-in
     default — never serves open;
  2. runs upstream's ``start.sh --mode setup`` (RESET_PIPELINES_DIR, PIPELINES_REQUIREMENTS_PATH, PIPELINES_URLS:
     what the image's own entrypoint does before serving);
  3. imports upstream ``main.app`` and serves it with uvicorn (HOST, PORT, UVICORN_LOOP, --forwarded-allow-ips '*',
     exactly as start.sh's run mode) wrapped in :class:`BearerGate`: ``Authorization: Bearer <PIPELINES_API_KEY>``,
     compared in constant time, on EVERY HTTP and websocket request except the allow-list ``OPEN`` (``GET /``, the
     static ``{"status": true}`` the container healthcheck curls). Anything else without the key answers 401.

Open WebUI sends ``Authorization: Bearer <key>`` on every call it makes here (models, chat completions, valves,
valves spec, valves update, filter inlet/outlet, pipelines list/add/upload/delete) — the key is OPENAI_API_KEYS,
the same OPENWEBUI_PIPELINES_KEY compose gives this container. Never prints the key.
"""
from __future__ import annotations

import hmac
import json
import os
import subprocess  # nosec B404 — runs the image's own start.sh with a fixed argv
import sys
from typing import Any, Awaitable, Callable, Mapping

MIN_KEY_LEN = 16
#: upstream config.py's fallback when PIPELINES_API_KEY is unset — public, so never a key
UPSTREAM_DEFAULT_KEY = "0p3n-w3bu!"  # nosec B105 — the public default this check refuses
#: (method, exact path) pairs served without the key: only the healthcheck's static status route
OPEN: frozenset[tuple[str, str]] = frozenset({("GET", "/"), ("HEAD", "/")})

Scope = Mapping[str, Any]
Receive = Callable[[], Awaitable[Mapping[str, Any]]]
Send = Callable[[Mapping[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class KeyRefused(SystemExit):
    """The key is unusable: the launcher exits instead of serving."""


def check_key(key: str | None) -> str:
    """Return the usable key, or raise :class:`KeyRefused` (a SystemExit) saying why — without echoing it."""
    k = (key or "").strip()
    if not k:
        raise KeyRefused("pipelines: PIPELINES_API_KEY is empty (OPENWEBUI_PIPELINES_KEY in .env) — refusing to serve "
                        "the pipelines without a key. Set it (openssl rand -hex 24) and restart.")
    if k == UPSTREAM_DEFAULT_KEY:
        raise KeyRefused("pipelines: PIPELINES_API_KEY is the upstream public default — refusing to serve. "
                        "Set OPENWEBUI_PIPELINES_KEY in .env to a random value (openssl rand -hex 24).")
    if len(k) < MIN_KEY_LEN:
        raise KeyRefused(f"pipelines: PIPELINES_API_KEY is shorter than {MIN_KEY_LEN} characters — refusing to serve. "
                        "Set OPENWEBUI_PIPELINES_KEY in .env to a random value (openssl rand -hex 24).")
    return k


def bearer_token(headers: list[tuple[bytes, bytes]] | Any) -> str | None:
    """The Bearer token of exactly one Authorization header, else None (none, several, or another scheme)."""
    values = [v for (n, v) in headers or () if n.lower() == b"authorization"]
    if len(values) != 1:
        return None
    try:
        scheme, _, token = values[0].decode("latin-1").strip().partition(" ")
    except Exception:
        return None
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    return token


class BearerGate:
    """ASGI middleware: every HTTP/websocket request needs ``Authorization: Bearer <key>`` unless it is in ``open``."""

    def __init__(self, app: ASGIApp, key: str, open: frozenset[tuple[str, str]] = OPEN) -> None:
        self.app = app
        self._key = check_key(key).encode()
        self.open = open

    def allowed(self, scope: Scope) -> bool:
        if scope.get("type") == "http" and (scope.get("method", ""), scope.get("path", "")) in self.open:
            return True
        token = bearer_token(scope.get("headers"))
        return token is not None and hmac.compare_digest(token.encode(), self._key)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope.get("type")
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        if kind in ("http", "websocket") and self.allowed(scope):
            await self.app(scope, receive, send)
            return
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if kind != "http":
            return  # an unknown scope type is never passed through
        body = json.dumps({"detail": "Not authenticated"}).encode()
        await send({"type": "http.response.start", "status": 401, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
            (b"www-authenticate", b"Bearer")]})
        await send({"type": "http.response.body", "body": body})


def gated_app(env: Mapping[str, str] = os.environ) -> BearerGate:
    """Upstream ``main.app`` (imported from the image's /app) behind the gate."""
    key = check_key(env.get("PIPELINES_API_KEY"))  # before importing upstream: no startup work without a key
    app_dir = env.get("PIPELINES_APP_DIR") or os.getcwd()
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    import main  # type: ignore[import-not-found]  # the image's /app/main.py

    return BearerGate(main.app, key)


def main_() -> int:
    env = os.environ
    check_key(env.get("PIPELINES_API_KEY"))
    print("pipelines: PIPELINES_API_KEY present; every route but GET / requires it", flush=True)
    rc = subprocess.call(["/bin/bash", "start.sh", "--mode", "setup"])  # noqa: S603 — the image's own script, fixed argv
    if rc != 0:
        print(f"pipelines: start.sh --mode setup exited {rc}", file=sys.stderr, flush=True)
        return rc
    import uvicorn  # the image's uvicorn

    uvicorn.run(gated_app(env), host=env.get("HOST") or "0.0.0.0",  # noqa: S104 — bridge; compose publishes loopback only
                port=int(env.get("PORT") or "9099"), forwarded_allow_ips="*",
                loop=env.get("UVICORN_LOOP") or "auto")
    return 0


if __name__ == "__main__":
    sys.exit(main_())
