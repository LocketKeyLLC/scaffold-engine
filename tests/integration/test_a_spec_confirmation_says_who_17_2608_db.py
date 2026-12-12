"""§17.2608 — confirmed_by was the literal 'api_key' for every principal and a re-confirm overwrote it, so the
attestation gate could not say who approved the spec a design was built on. Now it is the caller's identity,
and every confirm / unconfirm is appended to spec_confirmations (real Postgres, alembic head)."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from app.authz import Principal
from app.database import async_session
from app.routers.specs import post_confirm, post_unconfirm
from tests.integration.test_specs_router_db import inserted_spec  # noqa: F401 — the fixture

pytestmark = pytest.mark.asyncio


async def test_every_confirmation_is_kept_with_who_gave_it(inserted_spec):  # noqa: F811
    spec_id = await inserted_spec(confirmed=False)
    alice = Principal(identity="alice-1212", role="user", key_id=3)
    carol = Principal(identity="carol-1212", role="admin", key_id=4)
    async with async_session() as db:
        first = await post_confirm(uuid.UUID(spec_id), db=db, principal=alice)
        second = await post_confirm(uuid.UUID(spec_id), db=db, principal=carol)
        gone = await post_unconfirm(uuid.UUID(spec_id), db=db, principal=alice)
    assert (first.confirmed_by, second.confirmed_by, gone.confirmed_by) == ("alice-1212", "carol-1212", None)
    async with async_session() as db:
        rows = (await db.execute(text(
            "SELECT action, by_identity, spec_sha256 IS NOT NULL AS hashed FROM spec_confirmations "
            "WHERE spec_id = :s ORDER BY id"), {"s": spec_id})).all()
    assert [tuple(r) for r in rows] == [("confirmed", "alice-1212", True), ("confirmed", "carol-1212", True),
                                        ("unconfirmed", "alice-1212", True)]
