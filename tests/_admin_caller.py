"""§17.2607 — a dependency that makes a throwaway test app's request an ADMIN's (the operator's), the way
require_api_key does for the master key. An unhandled 500 shows what failed only to an admin principal, so the
tests that read the wire error type build their apps with ``FastAPI(dependencies=[Depends(admin_caller)])``."""
from __future__ import annotations

from fastapi import Request

from app.authz import ADMIN_PRINCIPAL


def admin_caller(request: Request) -> None:
    request.state.principal = ADMIN_PRINCIPAL
