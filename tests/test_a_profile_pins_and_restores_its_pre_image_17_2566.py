"""§17.2566/§17.2567 — profiles: the per-job --quick merge pins the provider its tags need; turning a profile off
restores the operator's own overrides (model + provider pin) and knob values it replaced.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from app.modules import profiles as pf


def test_quick_merge_pins_ollama_and_a_callers_role_keeps_its_own_provider():
    quick = pf.quick_model_map()
    assert len(quick) >= 2
    merged = pf.merge_quick_overrides(None)
    for role, tag in quick.items():
        assert merged[role] == tag and merged[f"{role}_provider"] == "ollama"
    role = next(iter(quick))
    mine = pf.merge_quick_overrides({role: "gpt-5", f"{role}_provider": "openai"})
    assert mine[role] == "gpt-5" and mine[f"{role}_provider"] == "openai"
    bare = pf.merge_quick_overrides({role: "gpt-5"})                 # no provider given: no quick pin under it
    assert bare[role] == "gpt-5" and f"{role}_provider" not in bare
    other = [r for r in quick if r != role][0]
    assert bare[f"{other}_provider"] == "ollama"
    from app.config import role_provider_name
    assert role_provider_name(other, merged) == "ollama"


@pytest.mark.integration
async def test_clearing_a_profile_restores_the_operators_override_and_knobs():
    from app.config import settings
    from app.database import async_session
    from app.modules.model_overrides import clear_override, list_overrides, list_provider_overrides, set_override
    quick = pf.PROFILES["quick"]
    role = next(iter(quick.models))
    knob, _val = next(iter(quick.settings.items()))
    knob_before = getattr(settings, knob)
    try:
        async with async_session() as db:
            await db.execute(text("DELETE FROM runtime_profile"))
            await db.commit()
            await set_override(role, "claude-opus-test", db, provider="anthropic", actor="test-2566")
            await pf.apply_profile("quick", db, actor="test-2566")
            await pf.apply_profile("quick", db, actor="test-2566")                   # re-applied: the pre-image is not overwritten
            assert (await list_overrides(db))[role] == quick.models[role]
            await pf.clear_profile(db, actor="test-2566")
            assert (await list_overrides(db))[role] == "claude-opus-test"
            assert (await list_provider_overrides(db))[role] == "anthropic"
            assert getattr(settings, role) == "claude-opus-test"
            assert getattr(settings, knob) == knob_before
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM runtime_profile"))
            await db.commit()
            for r in quick.models:
                try:
                    await clear_override(r, db, actor="test-2566")
                except ValueError:
                    pass
            await db.execute(text("DELETE FROM model_change_sets WHERE actor = 'test-2566'"))   # §17.2920 records
            await db.commit()
        setattr(settings, knob, knob_before)
