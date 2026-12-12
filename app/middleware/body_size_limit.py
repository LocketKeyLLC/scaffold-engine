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

§17.2600 — /research/pdf is no longer exempt. It used to bypass this
middleware and rely on its handler's own cap, but ``file: UploadFile`` makes
Starlette parse the WHOLE multipart body into a spooled temp file (the
container's /tmp, a RAM-backed tmpfs shared with the sandboxes) before the
handler runs — a 1 GB chunked upload was spooled in full and only then
rejected. The cap is now per path (``cap_for``): the PDF route gets
``research_max_pdf_bytes`` plus multipart framing, counted here, so the stream
is cut while it is being parsed. The handler's ``read_capped`` stays as the
inner check on the file part itself.
"""
from __future__ import annotations

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings


#: §17.2600 — multipart framing around the file part (boundaries, part headers, the small form fields)
MULTIPART_OVERHEAD_BYTES = 64 * 1024


def cap_for(path: str) -> int:
    """§17.2600 — the byte cap for a request to ``path``. Every path has one; a path that takes a larger body gets
    a larger cap here, never a bypass."""
    if path.startswith("/research/pdf"):
        return settings.research_max_pdf_bytes + MULTIPART_OVERHEAD_BYTES
    return settings.max_request_body_bytes


def _too_large(cap: int) -> str:
    return f"Request body exceeds {cap}-byte cap"


class BodySizeLimitMiddleware:
    """Reject request bodies larger than the path's cap (``cap_for``: ``settings.max_request_body_bytes``, or
    the PDF upload's own), whether or not the client declared a ``Content-Length``."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        cap = cap_for(scope.get("path", ""))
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
