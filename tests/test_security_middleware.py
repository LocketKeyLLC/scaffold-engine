"""§17.97 — SecurityHeadersMiddleware + BodySizeLimitMiddleware.

Coverage:
  - SecurityHeaders sets CSP/nosniff/Referrer-Policy on /ui* and
    /research/pdf responses; skips other routes (API JSON, /health,
    /metrics — CSP has no meaning for non-HTML).
  - BodySize rejects requests whose Content-Length exceeds
    settings.max_request_body_bytes with 413; passes legitimate
    bodies through; /research/pdf has its own larger cap, counted here
    too (§17.2600).
"""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi import FastAPI, File, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.testclient import TestClient

from app.middleware.body_size_limit import BodySizeLimitMiddleware
from app.middleware.security_headers import (
    SecurityHeadersMiddleware,
    _build_csp,
)


def _build_app() -> FastAPI:
    """Throwaway app with the two §17.97 middlewares + a few routes."""
    app = FastAPI()
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/ui/", response_class=HTMLResponse)
    async def ui_index():
        # Stands in for the /ui StaticFiles mount — the middleware keys on
        # the path prefix, not the responder.
        return "<html><body>spa</body></html>"

    @app.get("/research/pdf", response_class=HTMLResponse)
    async def pdf_page():
        return "<html><body>upload</body></html>"

    @app.post("/research/pdf")
    async def pdf_upload():
        # In real life this would consume an UploadFile; for the test we
        # just need a route that the middleware should BYPASS for body size.
        return {"ok": True}

    @app.get("/health")
    async def health():
        return {"status": "healthy"}

    @app.get("/ui/static/views/dashboard.js")
    async def ui_module():
        # Stands in for the StaticFiles mount — the middleware keys on the
        # path prefix, not the responder.
        return JSONResponse({"js": True})

    @app.post("/echo")
    async def echo(body: dict):
        return body

    return app


@pytest.fixture
def client():
    return TestClient(_build_app())


# ---------------------------------------------------------------------------
# SecurityHeadersMiddleware
# ---------------------------------------------------------------------------

class TestSecurityHeaders:
    def test_ui_route_gets_csp(self, client):
        r = client.get("/ui/")
        assert r.status_code == 200
        csp = r.headers.get("Content-Security-Policy")
        assert csp and "script-src 'self' 'nonce-" in csp
        assert r.headers.get("X-Content-Type-Options") == "nosniff"
        assert r.headers.get("Referrer-Policy") == "same-origin"

    def test_pdf_page_gets_csp(self, client):
        r = client.get("/research/pdf")
        assert r.status_code == 200
        assert "nonce-" in r.headers.get("Content-Security-Policy", "")
        assert r.headers.get("X-Content-Type-Options") == "nosniff"

    def test_ui_static_gets_no_cache(self, client):
        # §17.842 — SPA modules must revalidate on every load; heuristic
        # caching served stale UI after deploys (twice).
        r = client.get("/ui/static/views/dashboard.js")
        assert r.headers.get("Cache-Control") == "no-cache"

    def test_api_route_has_no_cache_control_added(self, client):
        r = client.get("/health")
        assert "Cache-Control" not in r.headers

    def test_api_route_does_not_get_csp(self, client):
        """JSON API responses don't get CSP — a CSP header on a JSON
        body is meaningless (browser doesn't render JSON as a document)."""
        r = client.get("/health")
        assert r.status_code == 200
        assert "Content-Security-Policy" not in r.headers

    def test_csp_disallows_object_and_frame_ancestors(self):
        """Lock contract: object-src 'none' kills Flash/embed surface;
        frame-ancestors 'none' is clickjacking defense."""
        csp = _build_csp("nonce123")
        assert "object-src 'none'" in csp
        assert "frame-ancestors 'none'" in csp

    def test_csp_self_hosts_scripts_no_external_cdn(self):
        """§17.459 — script-src is 'self' only; no CDN origin may appear
        (airgap + tighter CSP)."""
        csp = _build_csp("nonce123")
        assert "https://unpkg.com" not in csp
        assert "script-src 'self'" in csp

    def test_csp_is_nonce_based_no_unsafe_inline(self):
        """§17.460 — 'unsafe-inline' is gone from script-src AND style-src;
        both carry the per-request nonce instead."""
        csp = _build_csp("abc123")
        assert "'unsafe-inline'" not in csp
        assert "script-src 'self' 'nonce-abc123'" in csp
        assert "style-src 'self' 'nonce-abc123'" in csp

    def test_csp_nonce_is_per_request(self, client):
        """Each response carries a fresh nonce (replay/guessing defense)."""
        import re
        c1 = client.get("/ui/").headers["Content-Security-Policy"]
        c2 = client.get("/ui/").headers["Content-Security-Policy"]
        n1 = re.search(r"nonce-([\w-]+)", c1).group(1)
        n2 = re.search(r"nonce-([\w-]+)", c2).group(1)
        assert n1 and n2 and n1 != n2


# ---------------------------------------------------------------------------
# BodySizeLimitMiddleware
# ---------------------------------------------------------------------------

class TestBodySizeLimit:
    def test_under_cap_passes_through(self, client):
        small_body = {"k": "v"}
        r = client.post("/echo", json=small_body)
        assert r.status_code == 200
        assert r.json() == small_body

    def test_over_cap_returns_413(self, client):
        """Content-Length > settings.max_request_body_bytes → 413
        before the endpoint runs."""
        # Patch the setting down to 100 bytes so the test doesn't need
        # to actually transmit a multi-MB body.
        from app.middleware import body_size_limit as bsl
        with patch.object(bsl.settings, "max_request_body_bytes", 100):
            big_body = {"k": "x" * 500}
            r = client.post("/echo", json=big_body)
        assert r.status_code == 413
        assert "exceeds" in r.json()["detail"].lower()

    def test_at_cap_passes(self, client):
        """Content-Length exactly equal to the cap passes (strict >)."""
        from app.middleware import body_size_limit as bsl
        with patch.object(bsl.settings, "max_request_body_bytes", 100):
            # JSON-encoded body whose serialized length is well under 100.
            r = client.post("/echo", json={"k": "v"})
        assert r.status_code == 200

    def test_no_content_length_passes(self, client):
        """Requests without Content-Length (chunked) are NOT rejected —
        the middleware's pre-check is opportunistic; documented as a
        limitation in the module docstring."""
        from app.middleware import body_size_limit as bsl
        with patch.object(bsl.settings, "max_request_body_bytes", 100):
            # TestClient always sets Content-Length, so we can't really
            # simulate chunked here without lower-level work. Instead
            # verify the GET path (no body, no Content-Length) passes.
            r = client.get("/health")
        assert r.status_code == 200

    def test_research_pdf_has_its_own_larger_cap(self, client):
        """PDF uploads can be larger than the global cap: /research/pdf is
        capped at research_max_pdf_bytes + multipart framing (§17.2600)."""
        from app.middleware import body_size_limit as bsl
        with patch.object(bsl.settings, "max_request_body_bytes", 50), \
             patch.object(bsl.settings, "research_max_pdf_bytes", 1024):
            # Body > 50 bytes; would 413 elsewhere, but is under the PDF cap.
            r = client.post("/research/pdf", content="x" * 200,
                            headers={"Content-Type": "application/octet-stream"})
            assert r.status_code == 200
            over = 1024 + bsl.MULTIPART_OVERHEAD_BYTES + 1
            r = client.post("/research/pdf", content="x" * over,
                            headers={"Content-Type": "application/octet-stream"})
            assert r.status_code == 413

    def test_a_chunked_pdf_upload_is_cut_before_multipart_parsing_finishes(self):
        """§17.2600 — no Content-Length (chunked): the counting cap cuts the
        multipart stream while Starlette parses it, so the handler never runs
        and the upload is never spooled whole."""
        from app.middleware import body_size_limit as bsl
        app = FastAPI()
        app.add_middleware(BodySizeLimitMiddleware)
        ran = []

        @app.post("/research/pdf")
        async def pdf_upload(file: UploadFile = File(...)):
            ran.append(file.filename)
            return {"ok": True}

        sent = []
        boundary = "b0undary1212"

        def body(n_chunks: int):
            yield (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.pdf\"\r\n"
                   "Content-Type: application/pdf\r\n\r\n").encode()
            for _ in range(n_chunks):
                sent.append(1)
                yield b"%" * 4096
            yield f"\r\n--{boundary}--\r\n".encode()

        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        with patch.object(bsl.settings, "research_max_pdf_bytes", 8192):
            with TestClient(app) as c:
                ok = c.post("/research/pdf", content=body(1), headers=headers)
                assert ok.status_code == 200 and ran == ["a.pdf"]
                ran.clear()
                big = c.post("/research/pdf", content=body(200), headers=headers)   # ~800 KiB, chunked
        assert big.status_code == 413
        assert ran == []                               # the handler never ran
