"""§17.2607 — an unhandled 500 returned the exception's text to any caller: asyncpg/SQLAlchemy messages carry
SQL, constraint DETAIL values (another owner's row) and file paths. Only an admin principal reads it now; a
role=user key and an anonymous request get a generic body with the request_id an admin looks it up by."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.authz import ADMIN_PRINCIPAL, Principal
from app.middleware.error_logging import GENERIC_500_MESSAGE, ErrorLoggingMiddleware
from app.middleware.request_id import RequestIdMiddleware

DETAIL = 'duplicate key value violates unique constraint "jobs_title_key" DETAIL: Key (title)=(bob-secret-plan)'
WHO = {"user": Principal(identity="alice-1212", role="user", key_id=5), "admin": ADMIN_PRINCIPAL}


@pytest.fixture
def client():
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()

    class _CM:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *a):
            return False

    app = FastAPI()
    app.add_middleware(ErrorLoggingMiddleware)
    app.add_middleware(RequestIdMiddleware)

    @app.get("/boom")
    async def boom(request: Request):
        who = request.headers.get("x-who")
        if who:
            request.state.principal = WHO[who]
        raise RuntimeError(DETAIL)

    with patch("app.middleware.error_logging.async_session", lambda: _CM()):
        yield TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("who", ["user", None])
def test_a_non_admin_gets_a_generic_body_with_the_request_id(client, who):
    r = client.get("/boom", headers={"x-who": who} if who else {})
    assert r.status_code == 500
    body = r.json()
    assert body["error"] == "internal_error" and body["message"] == GENERIC_500_MESSAGE
    assert "bob-secret-plan" not in r.text and "RuntimeError" not in r.text
    assert body["request_id"]


def test_an_admin_reads_what_failed(client):
    r = client.get("/boom", headers={"x-who": "admin"})
    body = r.json()
    assert r.status_code == 500 and body["error"] == "RuntimeError" and "bob-secret-plan" in body["message"]
    assert body["request_id"]
