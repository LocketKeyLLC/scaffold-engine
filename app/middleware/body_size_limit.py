"""§17.97 — global request body size cap.

Pre-§17.97, the orchestrator relied on Pydantic per-field caps + the
per-endpoint PDF cap. No GLOBAL byte cap meant a token-holder posting
an oversized JSON body to (e.g.) /optimize or /ideate could exhaust
memory before any per-endpoint validation ran.

§17.2129 — the cap is now counted, not declared. The §17.97 form read only
``Content-Length``: a chunked (``Transfer-Encoding: chunked``) body has no
such header and skipped the check entirely. This is a pure ASGI middleware
that (1) still answers 413 up front when ``Content-Length`` already says the
body is too big, and (2) wraps ``receive`` and counts the bytes actually
delivered, raising ``HTTPException(413)`` the moment the running total passes
the cap. FastAPI re-raises an HTTPException from body reading as-is, and an
endpoint that reads ``request.body()`` itself gets it through the normal
exception handler — either way the client sees 413 and the oversize body is
never buffered whole.

The PDF endpoint has its own larger cap (research_max_pdf_bytes, 20 MB by
default) — this middleware skips /research/pdf so the upload flow keeps
working.
"""
from __future__ import annotations

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings


# Paths that legitimately accept larger bodies; bypass the global cap.
_BYPASS_PREFIXES = ("/research/pdf",)


def _too_large(cap: int) -> str:
    return f"Request body exceeds {cap}-byte cap"


class BodySizeLimitMiddleware:
    """Reject request bodies larger than ``settings.max_request_body_bytes``,
    whether or not the client declared a ``Content-Length``."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path", "").startswith(_BYPASS_PREFIXES):
            await self.app(scope, receive, send)
            return
        cap = settings.max_request_body_bytes
        for name, value in scope.get("headers") or []:
            if name == b"content-length":
                cl = value.decode("latin-1").strip()
                if cl.isdigit() and int(cl) > cap:
                    await JSONResponse({"detail": _too_large(cap)}, status_code=413)(
                        scope, receive, send,
                    )
                    return
                break

        received = 0

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > cap:
                    raise HTTPException(status_code=413, detail=_too_large(cap))
            return message

        await self.app(scope, counting_receive, send)
