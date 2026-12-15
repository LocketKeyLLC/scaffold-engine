"""§17.2910 — every route in idempotency.IDEMPOTENT_ROUTES declares the Idempotency-Key header in the real app's
OpenAPI (the contract clients read) and its handler goes through run_idempotent; the fingerprint and key rules.
The DB behaviour (one job for concurrent retries, replay, 422, scoping, expiry) is
tests/integration/test_idempotency_key_17_2910_db.py."""
from __future__ import annotations

import inspect

import pytest

from app.modules import idempotency


@pytest.fixture(scope="module")
def spec():
    from app.main import app
    return app.openapi()


def _header_params(spec, method, path):
    op = spec["paths"][path][method.lower()]
    return {p["name"] for p in op.get("parameters", []) if p.get("in") == "header"}


def test_every_idempotent_route_declares_the_header(spec):
    assert len(idempotency.IDEMPOTENT_ROUTES) >= 3
    for method, path in idempotency.IDEMPOTENT_ROUTES:
        assert idempotency.HEADER in _header_params(spec, method, path), (method, path)
    # and the gate can tell: a route that does not honour it does not declare it
    assert idempotency.HEADER not in _header_params(spec, "POST", "/ideate/confirm")


def test_every_idempotent_route_runs_through_run_idempotent():
    from app.routers import assist, workflow
    seen = set()
    for r in [*workflow.router.routes, *assist.router.routes]:
        for method in getattr(r, "methods", ()) or ():
            if (method, getattr(r, "path", None)) in idempotency.IDEMPOTENT_ROUTES:
                assert "run_idempotent(" in inspect.getsource(r.endpoint), r.path
                seen.add((method, r.path))
    assert seen == set(idempotency.IDEMPOTENT_ROUTES)


def test_the_fingerprint_reads_the_json_not_its_formatting():
    a = idempotency.request_fingerprint("POST", "/ideate/start", "", b'{"idea": "x", "quick": false}')
    b = idempotency.request_fingerprint("post", "/ideate/start", "", b'{"quick":false,"idea":"x"}')
    assert a == b
    others = {
        idempotency.request_fingerprint("POST", "/ideate/start", "", b'{"idea": "y", "quick": false}'),
        idempotency.request_fingerprint("POST", "/ideate", "", b'{"idea": "x", "quick": false}'),
        idempotency.request_fingerprint("POST", "/ideate/start", "q=1", b'{"idea": "x", "quick": false}'),
        idempotency.request_fingerprint("POST", "/ideate/start", "", b"not json"),
    }
    assert a not in others and len(others) == 4


def test_key_rules_and_scope():
    assert idempotency._valid_key("4f1c2a9e-0b7d-4c39-9a51-2e8f6d3b7c10")
    for bad in ("", "x" * 256, "has space", "tab\tkey", "é"):
        assert not idempotency._valid_key(bad), bad
    from app.authz import Principal
    a = idempotency.principal_scope(Principal(identity="alice-2910", role="user", key_id=1))
    b = idempotency.principal_scope(Principal(identity="alice-2910", role="user", key_id=2))
    assert a != b                                   # two keys of one owner never share a stored response
