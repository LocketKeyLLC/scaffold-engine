"""§17.2482 — the streamed walkthrough (the SPA path) runs the SAME post-draft
gates as the non-stream guide, through one pipeline (``apply_draft_gates``).

Before: generate_guidance_stream ran coherence + banned values only, so a
walkthrough that presupposed its own step was done (§17.919, "the password
created during the installation…" on an *Install Ubuntu* step) or drove a VM
with `pct` (§17.898) streamed, was persisted and replayed uncorrected. And the
non-stream guide's grounding re-draft accepted a candidate that re-introduced a
banned value or a wrong-kind command (it checked presupposed completion only).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import settings
from app.modules import assist_guide
from app.modules.prompt_assembly import StepContext

pytestmark = pytest.mark.asyncio

_ENV = {"facts": ["VM 106 (media-vm) is a QEMU virtual machine on the Proxmox host."]}


def _ctx(title: str) -> StepContext:
    return StepContext(
        node_key="T5", title=title, tool="shell", domain=None,
        system_prompt="sys", base_prompt=title,
        upstream_outputs={}, upstream_truncated_keys=[], grounding="",
        grounding_kind=None, assembled_prompt=title,
    )


def _resp(text: str):
    r = MagicMock()
    r.success, r.text, r.error, r.model = True, text, None, "fake"
    return r


async def _run_stream(draft: str, title: str, *, chat_text: str = ""):
    async def _fake_stream(*a, **k):
        for piece in draft.split("\n"):
            yield piece + "\n"

    persisted: dict = {}

    async def _fake_persist(**kw):
        persisted.update(kw)

    events: list[dict] = []
    with patch.object(settings, "assist_placeholder_resolver_enabled", False), \
         patch.object(assist_guide, "read_cached_guidance", new=AsyncMock(return_value=None)), \
         patch.object(assist_guide, "persist_guidance", new=_fake_persist), \
         patch.object(assist_guide.model_router, "stream_chat", new=_fake_stream), \
         patch.object(assist_guide.model_router, "chat", new=AsyncMock(return_value=_resp(chat_text))):
        async for ev in assist_guide.generate_guidance_stream(
                session_id="s1", node_key="T5", ctx=_ctx(title), research=False,
                environment=_ENV, db=MagicMock()):
            events.append(ev)
    return events, persisted


_PRESUPPOSED = (
    "## 👉 Do this next\n"
    "Ubuntu Server has been installed on VM 106, so log in with the password created during setup.\n\n"
    "📍 In: the VM 106 Console (noVNC)\n```bash\nsudo apt update\n```\n"
)


async def test_the_stream_cautions_a_walkthrough_that_presupposes_its_step():
    events, persisted = await _run_stream(_PRESUPPOSED, "Install Ubuntu Server on VM 106")
    deltas = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "⚠️ **Caution:**" in deltas                       # streamed to the screen
    assert "⚠️ **Caution:**" in persisted["guidance"]        # and in the saved copy
    assert persisted["guidance_meta"]["status"] == "ready"


_WRONG_KIND = (
    "## 👉 Do this next\nGrow the disk of VM 106.\n\n"
    "📍 On: the Proxmox host shell (root@pve)\n```bash\npct resize 106 rootfs +20G\n```\n"
)
_RIGHT_KIND = (
    "## 👉 Do this next\nGrow the disk of VM 106.\n\n"
    "📍 On: the Proxmox host shell (root@pve)\n```bash\nqm resize 106 scsi0 +20G\n```\n"
)


async def test_the_stream_corrects_a_wrong_resource_kind_with_a_replace_frame():
    events, persisted = await _run_stream(_WRONG_KIND, "Grow the disk of VM 106", chat_text=_RIGHT_KIND)
    replaces = [e for e in events if e["type"] == "replace"]
    assert replaces and "qm resize 106" in replaces[-1]["text"]
    assert "qm resize 106" in persisted["guidance"] and "pct resize 106" not in persisted["guidance"]
    assert persisted["guidance_meta"]["resource_kind_violations"] == []


async def test_the_stream_flags_a_wrong_resource_kind_the_redraw_keeps():
    events, persisted = await _run_stream(_WRONG_KIND, "Grow the disk of VM 106", chat_text=_WRONG_KIND)
    deltas = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "pct resize 106" in persisted["guidance"]
    assert persisted["guidance_meta"]["resource_kind_violations"]
    assert assist_guide.resource_kind_warning(persisted["guidance_meta"]["resource_kind_violations"]) in deltas


async def test_a_clean_stream_is_untouched_by_the_pipeline():
    events, persisted = await _run_stream(_RIGHT_KIND, "Grow the disk of VM 106")
    assert not [e for e in events if e["type"] == "replace"]
    assert "Caution" not in persisted["guidance"]
    assert persisted["guidance_meta"]["resource_kind_violations"] == []


# ── the grounding re-draft's candidate is held to every draft gate ──

@pytest.mark.parametrize("cand,gate", [
    (_WRONG_KIND, "resource_kind"),
    (_PRESUPPOSED.replace("VM 106", "VM 107"), "presupposed_completion"),
    ("Use host `oldbox.lan` for this.\n```bash\nssh root@oldbox.lan\n```", "banned_values"),
])
async def test_a_regenerated_candidate_that_trips_a_draft_gate_is_rejected(cand, gate):
    env = dict(_ENV, banned_values=[{"value": "oldbox.lan", "reason": "decommissioned"}])
    title = "Install Ubuntu Server on VM 107" if gate == "presupposed_completion" else "Grow the disk of VM 106"
    assert gate in assist_guide.draft_candidate_hits(cand, environment=env, title=title)
    assert assist_guide.draft_candidate_hits(_RIGHT_KIND, environment=env, title=title) == []


def test_the_guide_grounding_regen_uses_the_shared_candidate_check():
    import inspect
    src = inspect.getsource(assist_guide.generate_guidance)
    assert "draft_candidate_hits(cand" in src
    # and a regenerated replacement gets the flag / suggestion block back
    assert 'if _vreport_guide.get("regenerated"):' in src and "await _post_enforce(text_out)" in src
