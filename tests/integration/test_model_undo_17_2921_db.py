"""§17.2920/§17.2921/§17.2922 — model change-sets and ``POST /models/undo``, on real Postgres.

The OWUI pipeline showed a pre-image before a model change (§17.2811) but the engine kept none: once a role was
changed or reset, the earlier value was gone. Every model-config write now records a change-set (who, scope, each
role's row before and after) through one write path, and an undo restores the before-image only while the after-image
still holds. The routes are the production routers (models, profiles, model_proposals) on a bare app whose only
addition is a dependency that sets the caller's Principal (what require_api_key does in the real app); the table is
the alembic head's. Every test restores ``model_overrides``, ``runtime_profile`` and the live settings it touched.
"""
from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Request
from sqlalchemy import text

from app.authz import Principal
from app.config import (
    SWITCHABLE_ROLE_FIELDS,
    clear_runtime_model,
    clear_runtime_provider,
    provider_field_for,
    settings,
)
from app.database import async_session
from app.modules import profiles as pf
from app.routers import model_proposals, models, profiles

pytestmark = pytest.mark.asyncio

A, B, C = "model_coder", "model_general", "model_verifier"


@pytest_asyncio.fixture
async def who():
    run = uuid.uuid4().hex[:8]
    return {name: Principal(identity=f"{name}-2921-{run}", role="admin", key_id=None)
            for name in ("alice", "bob")}


@pytest_asyncio.fixture
async def client(who, monkeypatch):
    """The real routers; the Ollama tag list is "unreachable" (the PUT route's documented fail-soft), so a PUT
    validates nothing against a daemon this test does not own. Model state is snapshotted and restored."""
    monkeypatch.setattr(models, "_pulled_tags", _no_tags)
    monkeypatch.setattr(models.pconn, "list_provider_models", _no_models)   # a hosted provider "lists nothing"

    def _who(request: Request):
        request.state.principal = who[request.headers.get("x-test-who", "alice")]

    app = FastAPI(dependencies=[Depends(_who)])
    for r in (models.router, profiles.router, model_proposals.router):
        app.include_router(r)

    fields = [f for r in SWITCHABLE_ROLE_FIELDS for f in (r, provider_field_for(r)) if hasattr(settings, f)]
    live = {f: getattr(settings, f) for f in fields}
    async with async_session() as db:
        rows = (await db.execute(text("SELECT role, model, provider FROM model_overrides"))).mappings().all()
        prof = (await db.execute(text("SELECT name, applied_settings::text AS a FROM runtime_profile"))).mappings().all()
        await db.execute(text("DELETE FROM model_overrides"))
        await db.execute(text("DELETE FROM runtime_profile"))
        await db.commit()
    for r in SWITCHABLE_ROLE_FIELDS:                          # start from the env defaults, like the emptied table
        clear_runtime_model(r)
        try:
            clear_runtime_provider(r)
        except ValueError:
            pass
    knobs = {k: getattr(settings, k) for k in pf.PROFILES["quick"].settings}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://undo-under-test") as c:
            yield c
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM model_overrides"))
            for r in rows:
                await db.execute(text("INSERT INTO model_overrides (role, model, provider) VALUES (:role, :model, :provider)"),
                                 dict(r))
            await db.execute(text("DELETE FROM runtime_profile"))
            for p in prof:
                await db.execute(text("INSERT INTO runtime_profile (name, applied_settings) "
                                      "VALUES (:n, CAST(:a AS jsonb))"), {"n": p["name"], "a": p["a"]})
            await db.execute(text("DELETE FROM model_change_sets WHERE actor LIKE '%-2921-%'"))
            await db.execute(text("DELETE FROM model_role_proposals WHERE task = 'undo-2921'"))
            await db.commit()
        for f, v in {**live, **knobs}.items():
            setattr(settings, f, v)


async def _no_tags():
    return None


async def _no_models(_provider):
    return []


async def _rows() -> dict:
    async with async_session() as db:
        rows = (await db.execute(text("SELECT role, model, provider FROM model_overrides"))).mappings().all()
    return {r["role"]: {"model": r["model"], "provider": r["provider"]} for r in rows}


async def _put(c, role, model, who="alice", provider=None):
    body = {"model": model, "probe": False}
    if provider:
        body["provider"] = provider
    r = await c.put(f"/models/roles/{role}", json=body, headers={"x-test-who": who})
    assert r.status_code == 200, r.text
    return r.json()


async def _undo(c, who="alice", change_set_id=None):
    body = {"change_set_id": change_set_id} if change_set_id else None
    return await c.post("/models/undo", json=body, headers={"x-test-who": who})


async def _change_sets(actor: str) -> list[dict]:
    async with async_session() as db:
        rows = (await db.execute(text("SELECT id::text AS id, scope, changes, undo_of::text AS undo_of "
                                      "FROM model_change_sets WHERE actor = :a ORDER BY created_at"),
                                 {"a": actor})).mappings().all()
    return [dict(r) for r in rows]


async def test_a_multi_role_reset_is_one_change_and_undo_restores_exactly_the_pre_image(client, who):
    await _put(client, A, "coder-before:7b", provider="anthropic")
    await _put(client, B, "general-before:7b")
    await _put(client, C, "verifier-before:7b", provider="openai")
    pre = await _rows()
    assert set(pre) == {A, B, C}

    r = await client.delete("/models/roles", headers={"x-test-who": "alice"})
    assert r.status_code == 200, r.text
    assert set(r.json()["cleared"]) == {A, B, C}
    assert r.json()["cleared"][A] == {"model": "coder-before:7b", "provider": "anthropic"}
    assert await _rows() == {}
    assert getattr(settings, A) != "coder-before:7b"

    u = await _undo(client)
    assert u.status_code == 200, u.text
    assert u.json()["undone"]["scope"] == "roles-reset"
    assert await _rows() == pre                                   # every role, model AND provider pin
    assert getattr(settings, A) == "coder-before:7b" and getattr(settings, provider_field_for(A)) == "anthropic"
    assert getattr(settings, B) == "general-before:7b"
    assert getattr(settings, provider_field_for(C)) == "openai"
    reset = [cs for cs in await _change_sets(who["alice"].identity) if cs["scope"] == "roles-reset"]
    assert len(reset) == 1 and set(reset[0]["changes"]) == {A, B, C}     # one change-set, not three


async def test_an_unpinned_role_comes_back_unpinned_and_undo_again_redoes_the_pin(client, who):
    from app.modules import model_overrides as mo                 # a row with NO pin (the PUT route always pins)
    async with async_session() as db:
        await mo.set_override(A, "plain:7b", db, actor=who["alice"].identity)
    await _put(client, A, "pinned:7b", provider="anthropic")
    u = await _undo(client)
    assert u.status_code == 200, u.text
    assert (await _rows())[A] == {"model": "plain:7b", "provider": None}    # exact: the pin is NOT kept
    u = await _undo(client)                                       # the latest change of alice is now that undo…
    assert u.status_code == 200 and u.json()["undone"]["scope"] == "undo"
    assert (await _rows())[A] == {"model": "pinned:7b", "provider": "anthropic"}   # …so this one is a redo


async def test_undo_of_undo_is_redo(client, who):
    await _put(client, A, "x:7b")
    first = await _undo(client)
    assert first.status_code == 200 and A not in await _rows()
    second = await _undo(client)
    assert second.status_code == 200, second.text
    assert second.json()["undone"]["id"] == first.json()["change_set"]["id"]
    assert second.json()["change_set"]["undo_of"] == first.json()["change_set"]["id"]
    assert (await _rows())[A]["model"] == "x:7b"
    third = await _undo(client)
    assert third.status_code == 200 and A not in await _rows()
    scopes = [cs["scope"] for cs in await _change_sets(who["alice"].identity)]
    assert scopes == ["role", "undo", "undo", "undo"]


async def test_undo_is_refused_with_409_naming_the_role_that_drifted(client):
    await _put(client, A, "alice-a:7b", who="alice")
    await _put(client, B, "alice-b:7b", who="alice")
    r = await client.delete("/models/roles", headers={"x-test-who": "alice"})      # alice's latest: A and B
    assert r.status_code == 200
    await _put(client, B, "bob-b:7b", who="bob")                  # bob changes B afterwards
    before = await _rows()

    u = await _undo(client, who="alice")
    assert u.status_code == 409, u.text
    detail = u.json()["detail"]
    assert set(detail["drifted"]) == {B}                          # A did not drift; only B is named
    assert detail["drifted"][B] == {"expected": None, "current": {"model": "bob-b:7b", "provider": "ollama"}}
    assert B in detail["message"]
    assert await _rows() == before                                # nothing was clobbered, A not restored either
    assert getattr(settings, B) == "bob-b:7b"


async def test_undo_is_scoped_to_the_caller_and_an_id_reaches_another_change(client, who):
    await _put(client, A, "alice:7b", who="alice")
    await _put(client, B, "bob:7b", who="bob")
    u = await _undo(client, who="alice")                          # alice's latest is HER change, not bob's newer one
    assert u.status_code == 200, u.text
    assert A not in await _rows() and (await _rows())[B]["model"] == "bob:7b"
    assert u.json()["change_set"]["actor"] == who["alice"].identity

    bob_cs = [cs for cs in await _change_sets(who["bob"].identity) if cs["scope"] == "role"][0]
    u = await _undo(client, who="alice", change_set_id=bob_cs["id"])
    assert u.status_code == 200, u.text
    assert B not in await _rows()

    nothing = await _undo(client, who="bob")                      # bob's latest change was undone by alice: B drifted?
    assert nothing.status_code == 409                             # B is no longer bob's "after"
    assert set(nothing.json()["detail"]["drifted"]) == {B}


async def test_nothing_to_undo_is_404_and_a_profile_change_is_not_undoable(client):
    assert (await _undo(client, who="alice")).status_code == 404
    r = await client.post("/config/profile", json={"name": "quick"}, headers={"x-test-who": "alice"})
    assert r.status_code == 200, r.text
    u = await _undo(client, who="alice")
    assert u.status_code == 409
    assert "/model profile off" in u.json()["detail"]["message"]
    assert (await client.delete("/config/profile", headers={"x-test-who": "alice"})).status_code == 200
    assert (await _undo(client, who="alice")).status_code == 409    # profile-off: also the profile's own path


async def test_every_model_mutation_route_records_a_change_set_naming_the_caller(client, who):
    """The behavioural half of the chokepoint parity (the static half is tests/test_model_change_sets_17_2920.py):
    each route that changes a model role leaves exactly one change-set whose actor is the caller."""
    async with async_session() as db:
        pid = (await db.execute(text(
            "INSERT INTO model_role_proposals (role, task, incumbent_model, candidate_model, evidence, status) "
            "VALUES (:r, 'undo-2921', 'inc:7b', 'cand:7b', '{}'::jsonb, 'open') RETURNING id"), {"r": C})).scalar()
        await db.commit()
    calls = [   # (route, caller, request, recorded scope) — bob's undo restores bob's reset
        ("PUT /models/roles/{role}", "alice",
         lambda h: client.put(f"/models/roles/{A}", json={"model": "p:7b", "probe": False}, headers=h), "role"),
        ("DELETE /models/roles/{role}", "bob", lambda h: client.delete(f"/models/roles/{A}", headers=h), "role"),
        ("POST /models/proposals/{id}/accept", "alice",
         lambda h: client.post(f"/models/proposals/{pid}/accept", headers=h), "proposal"),
        ("DELETE /models/roles", "bob", lambda h: client.delete("/models/roles", headers=h), "roles-reset"),
        ("POST /models/undo", "bob", lambda h: client.post("/models/undo", headers=h), "undo"),
        ("POST /config/profile", "alice",
         lambda h: client.post("/config/profile", json={"name": "quick"}, headers=h), "profile"),
        ("DELETE /config/profile", "bob", lambda h: client.delete("/config/profile", headers=h), "profile-off"),
    ]
    for name, actor, call, scope in calls:
        n_before = len(await _change_sets(who[actor].identity))
        r = await call({"x-test-who": actor})
        assert r.status_code == 200, (name, r.text)
        mine = await _change_sets(who[actor].identity)
        assert len(mine) == n_before + 1, name
        assert mine[-1]["scope"] == scope, name

    listing = await client.get("/models/changes?limit=50", headers={"x-test-who": "alice"})
    assert listing.status_code == 200
    ours = [cs for cs in listing.json()["changes"] if "-2921-" in cs["actor"]]
    assert [cs["scope"] for cs in ours][::-1] == [s for *_, s in calls]            # newest first
    assert [cs["actor"] for cs in ours][::-1] == [who[a].identity for _, a, *_ in calls]
    assert all(set(ch) == {"before", "after"} for cs in ours for ch in cs["changes"].values())
    assert [cs["undoable"] for cs in ours][::-1] == [True, True, True, True, True, False, False]


async def test_a_dry_run_previews_the_undo_and_writes_nothing(client, who):
    await _put(client, A, "first:7b")
    await _put(client, A, "second:7b")
    n = len(await _change_sets(who["alice"].identity))
    r = await client.post("/models/undo", json={"dry_run": True}, headers={"x-test-who": "alice"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dry_run"] is True and body["change_set"] is None
    assert body["restore"] == {A: {"model": "first:7b", "provider": "ollama"}}
    assert body["undone"]["changes"][A]["after"]["model"] == "second:7b"
    assert (await _rows())[A]["model"] == "second:7b"                  # nothing written
    assert len(await _change_sets(who["alice"].identity)) == n          # nothing recorded
    ok = await _undo(client, change_set_id=body["undone"]["id"])        # the confirm names what was previewed
    assert ok.status_code == 200 and (await _rows())[A]["model"] == "first:7b"
