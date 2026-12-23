"""§17.2195 / §17.2196 — no twin repair steps; a step blocked outside the operator's control can be parked.

Measured on the live plan: 29 ADD steps were near-copies of an earlier one ("Set static IP and gateway on
LXC 111's net0" ADD18/27/30, "Attach the Ubuntu 22.04.3 ISO to VM 110's ide2 CD-ROM" five times). On T37
the operator said four times that the router app "only gives you the option to fill out primary server and
secondary server" and got "open http://192.168.50.1" each time.

Fixture text is shaped like the live session's; addresses are made up (public repo).
"""
from __future__ import annotations

import uuid
from unittest.mock import patch
from tests.conftest import mock_session

import pytest
from sqlalchemy import text

from app.modules import assist_park as park
from app.modules.assist_step_twins import are_twins

ROUTER_SAYS = "On the spectrum app it only gives you the option to fill out primary server and secondary server. please help."


# ── §17.2195 — which steps are twins ─────────────────────────────────────────

@pytest.mark.parametrize("a,b,twins", [
    ("Set static IP and gateway on LXC 111's net0", "Set static IP and gateway on LXC 111's net0", True),
    ("Install the NVIDIA driver 580.173.02 on the Proxmox host", "Install NVIDIA driver 580.173.02 on the Proxmox host", True),
    ("Start the control-panel-backend PM2 process in LXC 111", "Start the control-panel backend under PM2 in LXC 111", True),
    ("Expand VM 106's disk to 100GB", "Expand VM 106 disk to ~100GB", True),
    # live ADD2/ADD3 — same words, different files: both were needed
    ("pve-runner: copy backend remote.js into guest 111 /opt/control-panel",
     "pve-runner: copy backend ue_settings.js into guest 111 /opt/control-panel", False),
    ("Set static IP and gateway on LXC 111's net0", "Start the control-panel backend in LXC 111", False),
    ("Resize VM 106's scsi0 disk to 40G", "Resize VM 106's scsi0 disk to 100G", False),
])
def test_twins(a, b, twins):
    assert are_twins(a, b) is twins


def test_a_machine_name_is_read_as_its_id():
    alias = {"control-panel": "111"}
    assert not are_twins("Start LXC container 111", "Start LXC container control-panel")
    assert are_twins("Start LXC container 111", "Start LXC container control-panel", alias)


# ── §17.2195 — add_step reuses an open twin (real database) ─────────────────

async def _seed(nodes):
    """nodes: [(node_key, title, node_status, step_status, depends_on)]; the session points at T37."""
    from app.database import async_session
    jid, sid = str(uuid.uuid4()), str(uuid.uuid4())
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:j, 'twin test', 'assisted_running')"),
                         {"j": jid})
        await db.execute(text("INSERT INTO assist_sessions (id, job_id, status, current_node_key) "
                              "VALUES (:s, :j, 'active', 'T37')"), {"s": sid, "j": jid})
        for i, (nk, title, ns, ss, deps) in enumerate(nodes):
            await db.execute(text(
                "INSERT INTO dag_nodes (id, job_id, node_key, title, status, depends_on, execution_order) "
                "VALUES (:id, :j, :nk, :t, :st, :deps, :o)"),
                {"id": str(uuid.uuid4()), "j": jid, "nk": nk, "t": title, "st": ns, "deps": list(deps), "o": i})
            await db.execute(text("INSERT INTO assist_steps (session_id, job_id, node_key, status) "
                                  "VALUES (:s, :j, :nk, :st)"), {"s": sid, "j": jid, "nk": nk, "st": ss})
        await db.commit()
    return jid, sid


async def _drop(jid):
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM assist_sessions WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


async def _add(sid, titles):
    from app.database import async_session
    from app.modules.assist_notes import add_step
    async with async_session() as db:
        return await add_step(session_id=sid, request=titles[0], before_node_key="T37",
                              steps=[{"title": t, "description": t} for t in titles], db=db)


async def _node(jid, nk):
    from app.database import async_session
    async with async_session() as db:
        return (await db.execute(text("SELECT node_key, depends_on FROM dag_nodes WHERE job_id = :j AND node_key = :n"),
                                 {"j": jid, "n": nk})).mappings().first()


async def _nodes(jid):
    from app.database import async_session
    async with async_session() as db:
        return [r[0] for r in (await db.execute(text("SELECT node_key FROM dag_nodes WHERE job_id = :j ORDER BY 1"),
                                                {"j": jid})).all()]


STATIC_IP = "Set static IP and gateway on LXC 111's net0"


async def test_an_open_twin_is_reused_not_inserted_again():
    jid, sid = await _seed([("ADD18", STATIC_IP, "pending", "pending", []),
                            ("T37", "Validate entire build", "pending", "presented", [])])
    try:
        res = await _add(sid, [STATIC_IP])
        assert res["count"] == 0 and res["reused"] == ["ADD18"] and res["node_key"] == "ADD18"
        assert await _nodes(jid) == ["ADD18", "T37"]
        assert list((await _node(jid, "T37"))["depends_on"]) == ["ADD18"]
        res = await _add(sid, [STATIC_IP])                 # the next state check proposes it again
        assert res["reused"] == ["ADD18"] and list((await _node(jid, "T37"))["depends_on"]) == ["ADD18"]
    finally:
        await _drop(jid)


async def test_a_chain_mixes_reused_and_new_steps_in_order():
    jid, sid = await _seed([("ADD18", STATIC_IP, "pending", "pending", []),
                            ("T37", "Validate entire build", "pending", "presented", [])])
    try:
        res = await _add(sid, [STATIC_IP, "Start the control-panel backend in LXC 111", STATIC_IP])
        assert [s["node_key"] for s in res["steps"]][0] == "ADD18" and res["count"] == 1
        new = res["steps"][1]["node_key"]
        assert new != "ADD18" and list((await _node(jid, new))["depends_on"]) == ["ADD18"]
        assert sorted((await _node(jid, "T37"))["depends_on"]) == sorted(["ADD18", new])
    finally:
        await _drop(jid)


@pytest.mark.parametrize("twin", [
    ("ADD18", STATIC_IP, "done", "committed", []),            # done: may genuinely need doing again
    ("ADD18", STATIC_IP, "pending", "pending", ["T37"]),      # waits on the anchor: reuse would be a cycle
])
async def test_a_done_twin_or_one_behind_the_anchor_is_not_reused(twin):
    jid, sid = await _seed([twin, ("T37", "Validate entire build", "pending", "presented", [])])
    try:
        res = await _add(sid, [STATIC_IP])
        assert res["count"] == 1 and res["reused"] == [] and res["node_key"] != "ADD18"
    finally:
        await _drop(jid)


# ── §17.2196 — the signals ───────────────────────────────────────────────────

@pytest.mark.parametrize("msg,hit", [
    (ROUTER_SAYS, True),
    ("i found that mac address but it wouldn't allow me to port forward.", True),
    ("There is no option to uncheck for the security update", True),
    ("it only gives you the option of using the app.", True),
    # a shell paste: "does not allow" is the PROGRAM talking — the evidence path, not a plea
    ("root@pve:~# pvesm set local --content iso\nstorage 'local' does not allow content type 'iso'", False),
    ("400 Parameter verification failed. command: value 'get-network-interfaces' does not have a value", False),
    ("the container is running now and caddy answers on 443", False),
    ("can you replace the place holders with names", False),
])
def test_says_not_possible(msg, hit):
    assert park.says_not_possible(msg) is hit


def test_repeats_itself():
    assert park.repeats_itself(ROUTER_SAYS, ["something else", ROUTER_SAYS.replace("please help.", "please help")])
    assert not park.repeats_itself(ROUTER_SAYS, ["The spectrum router only has Primary server"])
    assert not park.repeats_itself("add a step for this", ["add a step for this"])        # a command, not a plea
    own = "[local-runner] ran the walkthrough's read-only look-up through your local runner (pve-runner)"
    assert not park.repeats_itself(own, [own])
    assert park.signal(ROUTER_SAYS, [ROUTER_SAYS])["kind"] == "repeat"
    assert park.signal(ROUTER_SAYS, [])["kind"] == "not_possible"
    assert park.signal("ok thanks", ["ok thanks"]) is None                              # too short to be a plea
    assert park.signal("caddy is running now on the container", ["the panel answers on 3001"]) is None


def test_park_and_unpark_phrases():
    for m in ("park this", "Park it.", "ok, park this step", "please park this for now"):
        assert park.is_park_request(m), m
    for m in ("park this and add a step", "where do I park the VM", "parking"):
        assert not park.is_park_request(m), m
    assert park.unpark_target("unpark T37") == "T37" and park.unpark_target("resume add4") == "ADD4"
    assert park.unpark_target("unpark it") is None


def test_park_rides_the_skip_route_whatever_the_model_said():
    from app.modules.assist_policy import apply_deterministic_overrides
    out = apply_deterministic_overrides({"action": "question", "confidence": "low", "signals": {}}, "park this")
    assert out["action"] == "skip" and out["park"] is True and out["confidence"] == "high"


def test_the_offer_trails_and_leads_when_the_reply_repeats_itself():
    prev = "## 👉 Do this next\n**Open a web browser and go to your router's admin page:**\n```\nhttp://192.168.50.1\n```"
    same = "## 👉 Do this next\n**Open the router's web admin page now:**\n```\nhttp://192.168.50.1\n```\nThen tell me."
    other = "## 👉 Do this next\n```\ntailscale ip -4\n```"
    text_, rep = park.with_offer(other, node_key="T37", previous_reply=prev)
    assert not rep and text_.startswith("## 👉") and text_.rstrip().endswith("when it's unblocked.")
    text_, rep = park.with_offer(same, node_key="T37", previous_reply=prev)
    assert rep and text_.startswith("⏸ **This opens with the same suggestion as my last reply.**")
    assert "reply **park this**" in text_ and "**unpark T37**" in text_


def test_the_engine_note_names_the_quote_and_forbids_the_repeat():
    note = park.engine_note({"kind": "repeat", "quote": ROUTER_SAYS})
    assert "MORE THAN ONCE" in note and "only gives you the option" in note and "Do NOT repeat" in note


# ── §17.2196 — the turn: offer, park, unpark (real database, model and guide stubbed) ──

async def _collect(gen):
    return [e async for e in gen]


async def _noop_guide(*a, **k):
    if False:
        yield None


async def test_the_ask_path_offers_parking_when_the_operator_repeats_themselves():
    from app.database import async_session
    from app.modules import assist_agent, assist_turn
    jid, sid = await _seed([("T37", "Validate entire build", "pending", "presented", [])])
    try:
        async with async_session() as db:
            for c in (ROUTER_SAYS, ROUTER_SAYS):
                await db.execute(text("INSERT INTO assist_turns (session_id, job_id, node_key, role, kind, content) "
                                      "VALUES (:s, :j, 'T37', 'operator', 'message', :c)"), {"s": sid, "j": jid, "c": c})
            await db.execute(text("INSERT INTO assist_turns (session_id, job_id, node_key, role, kind, content) "
                                  "VALUES (:s, :j, 'T37', 'assistant', 'ask', :c)"),
                             {"s": sid, "j": jid, "c": "**Open the router admin page:**\n```\nhttp://192.168.50.1\n```"})
            await db.commit()
        seen = {}

        async def _research(**kw):
            seen["q"] = kw["question"]
            return {"answer": "**Open the router admin page:**\n```\nhttp://192.168.50.1\n```", "node_key": "T37"}

        async with async_session() as db:
            with patch.object(assist_agent, "run_step_research", side_effect=_research), \
                 patch.object(assist_agent, "ingest_turn", side_effect=lambda **k: None), \
                 patch("app.modules.assist_decide.decide_turn",
                       return_value={"action": "question", "confidence": "high", "plan_impact": "none"}):
                evs = await _collect(assist_turn._run_turn_inner(
                    session_id=sid, message=ROUTER_SAYS, command="message", node_key="T37",
                    history=[], db=db, handled={}))
        answers = [e[1]["text"] for e in evs if e[1].get("kind") == "ask" and "text" in e[1]]
        assert "MORE THAN ONCE" in seen["q"]
        assert answers and answers[-1].startswith("⏸ **This opens with the same suggestion")
    finally:
        await _drop(jid)


async def test_park_then_unpark_round_trip():
    from app.database import async_session
    from app.modules import assist_turn
    jid, sid = await _seed([("T37", "Validate entire build", "running", "presented", []),
                            ("T38", "Back up the configs", "pending", "pending", [])])
    try:
        async with async_session() as db:
            await db.execute(text("UPDATE dag_nodes SET status = 'pending' WHERE job_id = :j"), {"j": jid})
            await db.execute(text("INSERT INTO assist_turns (session_id, job_id, node_key, role, kind, content) "
                                  "VALUES (:s, :j, 'T37', 'operator', 'message', :c)"),
                             {"s": sid, "j": jid, "c": "i found that mac address but it wouldn't allow me to port forward."})
            await db.commit()
        with patch.object(assist_turn, "_claim_and_guide", _noop_guide):
            async with async_session() as db:
                evs = await _collect(assist_turn._park_flow(sid, "T37", [], db))
            async with async_session() as db:
                st = (await db.execute(text("SELECT status, evidence_meta, friction_note FROM assist_steps "
                                            "WHERE session_id = :s AND node_key = 'T37'"), {"s": sid})).mappings().first()
            assert st["status"] == "skipped"
            assert "wouldn't allow me to port forward" in st["evidence_meta"]["parked"]["reason"]
            assert "parked:" in (st["friction_note"] or "")
            assert any("**Parked T37**" in (e[1].get("text") or "") for e in evs)
            async with async_session() as db:      # T38 was never parked
                evs = await _collect(assist_turn._unpark_flow(sid, "T38", [], db))
            assert any("isn't parked" in (e[1].get("text") or "") for e in evs)
            async with async_session() as db:
                await _collect(assist_turn._unpark_flow(sid, "T37", [], db))
            async with async_session() as db:
                st = (await db.execute(text("SELECT status FROM assist_steps WHERE session_id = :s AND node_key = 'T37'"),
                                       {"s": sid})).scalar()
            assert st in ("presented", "pending")
    finally:
        await _drop(jid)


async def test_a_reason_given_with_the_park_request_wins():
    """§17.2204 — "park this — <reason>" (the ⋯ More dialog) keeps THAT reason over earlier messages."""
    from app.database import async_session
    from app.modules import assist_turn
    jid, sid = await _seed([("T37", "Validate entire build", "running", "presented", [])])
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO assist_turns (session_id, job_id, node_key, role, kind, content) "
                                  "VALUES (:s, :j, 'T37', 'operator', 'message', :c)"),
                             {"s": sid, "j": jid, "c": "it wouldn't allow me to port forward."})
            await db.commit()
        with patch.object(assist_turn, "_claim_and_guide", _noop_guide):
            async with async_session() as db:
                await _collect(assist_turn._park_flow(sid, "T37", [], db,
                                                      request="park this — the ISP modem is locked"))
            async with async_session() as db:
                meta = (await db.execute(text("SELECT evidence_meta FROM assist_steps WHERE session_id = :s "
                                              "AND node_key = 'T37'"), {"s": sid})).scalar()
        assert meta["parked"]["reason"] == "the ISP modem is locked"
    finally:
        await _drop(jid)


async def test_a_park_turn_with_a_reason_keeps_it_without_asking_the_model():
    """§17.2204 — the whole turn: "park this — <reason>" is routed before the model (§17.2200) and the
    reason given in it is the one kept."""
    from app.database import async_session
    from app.modules import assist_agent, assist_turn
    jid, sid = await _seed([("T37", "Validate entire build", "pending", "presented", [])])
    try:
        async def _no_model(*a, **k):
            raise AssertionError("a park request must not reach the decide model")
        with patch.object(assist_turn, "_claim_and_guide", _noop_guide), \
             patch.object(assist_agent, "ingest_turn", side_effect=lambda **k: None), \
             patch("app.model_router.tool_call", side_effect=_no_model), \
             patch("app.model_router.chat", side_effect=_no_model):
            async with async_session() as db:
                await _collect(assist_turn._run_turn_inner(
                    session_id=sid, message="park this — the ISP modem is locked", command="message",
                    node_key="T37", history=[], db=db, handled={}))
        async with async_session() as db:
            meta = (await db.execute(text("SELECT evidence_meta FROM assist_steps WHERE session_id = :s "
                                          "AND node_key = 'T37'"), {"s": sid})).scalar()
        assert meta["parked"]["reason"] == "the ISP modem is locked"
    finally:
        await _drop(jid)


# ── §17.2522 — park is a skip whatever the handoff policy ─────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["auto_on_skip", "auto_all_remaining"])
async def test_a_park_under_an_auto_handoff_policy_hands_nothing_to_the_executor(policy):
    """Through the REAL /submit body: the park flow's skip under auto_on_skip / auto_all_remaining used to
    spawn the autonomous executor (single step / the rest of the plan) while the transcript said parked.
    Control: the same skip from the plain /submit route still follows the policy."""
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.modules import assist_agent, assist_turn
    from app.routers import assist as ar
    sess = {"status": "active", "handoff_policy": policy, "current_node_key": "T37"}
    spawn = MagicMock()
    submit_step = AsyncMock(return_value={"status": "skipped", "node_key": "T37", "committed": False})
    db = mock_session()
    db.execute = AsyncMock(return_value=MagicMock(rowcount=1))
    with patch.object(assist_agent, "get_session", AsyncMock(return_value=sess)), \
         patch.object(assist_agent, "ingest_turn", AsyncMock()), \
         patch.object(assist_agent, "spawn_handoff_background", spawn), \
         patch.object(assist_agent, "capture_execution_context", AsyncMock(return_value=None)), \
         patch.object(assist_agent, "submit_step", submit_step), \
         patch.object(assist_agent, "record_friction", AsyncMock()), \
         patch.object(assist_turn, "_durable_note", _no_events), \
         patch.object(assist_turn, "_claim_and_guide", _no_events):
        ev = [e async for e in assist_turn._park_flow("s", "T37", [], db,
                                                      request="park this — the ISP router can't forward ports")]
        spawn.assert_not_called()
        assert submit_step.await_args.kwargs["action"] == "skip"
        assert ("assist_step_outcome", {"node_key": "T37", "status": "skipped"}) in ev
        out = await ar.assist_submit("s", ar.AssistSubmitInput(node_key="T37", output="skip", action="skip"), db=db)
    assert out["status"] == "auto_handoff"           # control: the route itself still honours the policy
    spawn.assert_called_once()


async def _no_events(*a, **k):
    return
    yield  # pragma: no cover
