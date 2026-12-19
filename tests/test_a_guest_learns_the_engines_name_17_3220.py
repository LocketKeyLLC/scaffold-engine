"""§17.3220 — a guest that reaches the engine learns its LAN name instead of being handed a numeric address.

Since §17.3165 the engine is reached by NAME (``http://scaffold.local:8000``, mDNS, published by the laptop). A stock
Debian/Proxmox container or VM has no mDNS resolver (avahi-daemon + libnss-mdns), and `develop.engine_doc` handed every
developed step the engine's numeric address "today" -- which the next DHCP move broke. Now the guest is measured
(`getent hosts scaffold.local` through the same in-guest read channel as §17.1313's DNS read); a guest that does not
resolve gets ONE inserted step that installs its resolver, with its own done-check, and the step waits for it; only a
guest measured unable to take it (no apt-get, or the install step settled and the name still fails) gets the numeric
address -- labelled temporary, recorded as a session fact, and named in the address-change notice.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from app.modules import develop as dv
from app.modules import lan_presence
from app.modules import machine_truth as mt
from app.observability import alerts

NAME = "scaffold.local"
INV = {"cts": {"111": "running", "120": "running", "121": "running", "122": "stopped"},
       "vms": {"106": "running"}, "names": {"106": "palworld-server"}, "disks": {}}
# the drafted step: a panel route that reads the engine's own health, inside the guest
NODE = {"node_key": "ADD130", "title": "Panel shows the engine's own health",
        "description": "the panel calls scaffold-engine /health from container 120", "depends_on": ["ADD129"]}
PLAN = [{"node_key": "ADD129", "title": "Install the panel in container 120", "status": "done"},
        {"node_key": "ADD130", "title": NODE["title"], "status": "pending"}]
RESOLVES = (True, "10.44.0.42      scaffold.local\n")     # what `pct exec N -- getent hosts scaffold.local` prints
NOTHING = (True, "")                                    # the runner reports exit 0; getent printed nothing
APT = (True, "/usr/bin/apt-get\n")
NO_APT = (True, "")


@pytest.fixture
def lan(tmp_path, monkeypatch):
    """The engine shared on the LAN by name, at a made-up address today (the host's lan.json)."""
    state = tmp_path / "lan"
    state.mkdir()
    now = datetime.now(timezone.utc).isoformat()
    (state / "lan.json").write_text(json.dumps({
        "version": 1, "name": NAME, "address": "10.44.0.42", "interface": "eth9", "network": "10.44.0.0/24",
        "connected": True, "changed_at": now, "previous_address": "10.44.0.17", "updated_at": now,
        "publisher": {"available": True, "running": True, "error": None}}))
    for k in ("SCAFFOLD_LAN_ADDRESS", "SCAFFOLD_LAN_ALLOW", "SCAFFOLD_LAN_NAME", "SCAFFOLD_TRUSTED_HOSTS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SCAFFOLD_LAN_STATE_DIR", str(state))
    monkeypatch.setenv("SCAFFOLD_LAN_URL", "http://scaffold.local:8000")
    return state


def _truth(gid, read, apt=None, uptime=None):
    return mt.truth_from_texts(gid, inventory=INV, plan=PLAN, engine_name=NAME, engine_name_read=read, apt_read=apt,
                               guest_uptime=uptime)


def _rows(node, truth, plan, kinds=("no_engine_name", "engine_by_address")):
    return [r for r in mt.contradictions(node, truth, {"exists"}, plan) if r["kind"] in kinds]


# ── what the step needs and what the guest says ─────────────────────────────

def test_only_a_step_that_reaches_the_engine_by_name_measures_it(lan, monkeypatch):
    assert mt.engine_name_needed(NODE) == NAME
    assert mt.engine_name_needed({"title": "Point the panel at http://scaffold.local:8000"}) == NAME
    assert mt.engine_name_needed({"title": "Install Caddy in container 120"}) == "", "not about the engine"
    monkeypatch.setenv("SCAFFOLD_LAN_URL", "http://10.44.0.42:8000")
    assert mt.engine_name_needed(NODE) == "", "a URL by address needs no mDNS resolver"
    monkeypatch.delenv("SCAFFOLD_LAN_URL")
    assert mt.engine_name_needed(NODE) == "", "not shared on the LAN: nothing to resolve"


def test_three_guests_three_verdicts(lan):
    ok, no, bare = _truth("111", RESOLVES), _truth("120", NOTHING, APT), _truth("121", NOTHING, NO_APT)
    assert (ok.engine_name_resolves, no.engine_name_resolves, bare.engine_name_resolves) == (True, False, False)
    assert (no.has_apt, bare.has_apt) == (True, False)
    assert no.reads["getent hosts scaffold.local"] == "(printed nothing)"
    assert _truth("120", None).engine_name_resolves is None, "unread is unknown"
    assert _truth("120", NOTHING, APT, uptime=20.0).engine_name_resolves is None, "a guest 20 s old is not a verdict"
    assert [mt.engine_name_route(NODE, t, PLAN)["route"] for t in (ok, no, bare, _truth("120", None))] == \
        ["name", "install", "address", "unknown"]


# ── the plan: insert once, wait, or fall back ───────────────────────────────

def test_a_guest_that_resolves_gets_no_step(lan):
    assert _rows(NODE, _truth("111", RESOLVES), PLAN) == []


def test_a_guest_that_does_not_gets_one_install_step_with_its_own_check_and_the_step_waits(lan):
    rows = _rows(NODE, _truth("120", NOTHING, APT), PLAN)
    assert len(rows) == 1 and rows[0]["kind"] == "no_engine_name" and rows[0]["blocks"] is True
    ins = rows[0]["insert"]
    assert ins["node_key"] == "ADD131" and ins["title"] == "Let container 120 find the engine by name"
    d = ins["description"]
    assert "pct exec 120 -- env DEBIAN_FRONTEND=noninteractive apt-get install -y avahi-daemon libnss-mdns" in d
    assert "Done when `pct exec 120 -- getent hosts scaffold.local` prints an address" in d and "10.44.0.42" in d
    assert "mdns4_minimal [NOTFOUND=return]" in d and "rlimit-nproc" in d, "nsswitch read, the LXC rlimit note"
    assert rows[0]["waits"] == "ADD130" and "cannot resolve the engine's name" in rows[0]["fact"]
    # the inserted step itself is the fix: drafting it never inserts another
    assert _rows({"node_key": "ADD131", **ins}, _truth("120", NOTHING, APT), PLAN + [{**ins, "status": "pending"}]) == []


def test_a_vm_gets_the_same_step_through_its_agent(lan):
    ins = _rows({**NODE, "description": "the panel in VM 106 calls scaffold-engine"}, _truth("106", NOTHING, APT),
                PLAN)[0]["insert"]
    assert ins["title"] == "Let VM 106 find the engine by name"
    assert "qm guest exec 106 -- getent hosts scaffold.local" in ins["description"]
    assert "rlimit-nproc" not in ins["description"], "the container note is for containers"


def test_a_pending_fix_is_waited_for_not_inserted_again(lan):
    plan = PLAN + [{"node_key": "ADD131", "title": "Let container 120 find the engine by name", "status": "pending"}]
    rows = _rows(NODE, _truth("120", NOTHING, APT), plan)
    assert len(rows) == 1 and "insert" not in rows[0] and rows[0]["waits_for"] == "ADD131"


def test_a_guest_where_the_install_cannot_work_falls_back_labelled_and_recorded(lan):
    # no apt-get (measured)
    rows = _rows(NODE, _truth("121", NOTHING, NO_APT), PLAN)
    assert len(rows) == 1 and rows[0]["kind"] == "engine_by_address" and "insert" not in rows[0]
    assert rows[0]["blocks"] is False
    assert rows[0]["fact"].startswith("ENGINE MEASURED: CT 121 uses engine at 10.44.0.42 -- TEMPORARY")
    assert "no apt-get" in rows[0]["fact"]
    # the install step ran and the name still fails (multicast blocked on the bridge)
    plan = PLAN + [{"node_key": "ADD131", "title": "Let container 120 find the engine by name", "status": "failed"}]
    rows = _rows(NODE, _truth("120", NOTHING, APT), plan)
    assert len(rows) == 1 and rows[0]["kind"] == "engine_by_address" and "ADD131" in rows[0]["fact"]
    assert mt.handouts_from_sessions([{"job_id": "j", "metadata": {"environment": {"facts": [rows[0]["fact"]]}}}]) \
        == [{"machine": "CT 120", "address": "10.44.0.42", "job_id": "j"}]


def test_a_nameserver_fix_and_a_name_fix_get_two_keys_in_order(lan):
    t = mt.truth_from_texts("120", inventory=INV, plan=PLAN, dns=(True, ""), engine_name=NAME,
                            engine_name_read=NOTHING, apt_read=APT)
    rows = [r for r in mt.contradictions(NODE, t, {"exists", "network"}, PLAN) if r.get("insert")]
    assert [r["kind"] for r in rows] == ["no_dns", "no_engine_name"]
    assert [r["insert"]["node_key"] for r in rows] == ["ADD131", "ADD132"]
    assert rows[1]["insert"]["depends_on"] == ["ADD131"], "apt needs the nameserver first"


@pytest.mark.asyncio
async def test_reconcile_inserts_the_step_and_the_waiting_step_depends_on_it(lan, monkeypatch):
    from app.modules import node_editor
    import app.database as _db
    import app.modules.assist_environment as _ae
    calls = []

    class _S:
        async def __aenter__(self): return object()
        async def __aexit__(self, *a): return False
    monkeypatch.setattr(_db, "async_session", lambda: _S())

    async def fake_insert(job_id, spec, *, db, edited_by):
        calls.append(("insert", spec["node_key"], spec["title"]))
        return {"status": "ok", "node_key": spec["node_key"]}

    async def fake_edit(job_id, key, fields, *, db, cascade, edited_by):
        calls.append(("edit", key, fields, cascade))
        return {"status": "ok"}

    async def fake_place(job_id, key, before):
        calls.append(("place", key, before))
        return True

    async def no_facts(*a, **k):
        return None
    monkeypatch.setattr(node_editor, "insert_node", fake_insert)
    monkeypatch.setattr(node_editor, "edit_node", fake_edit)
    monkeypatch.setattr(mt, "place_before", fake_place)
    monkeypatch.setattr(_ae, "set_environment", no_facts)
    node = dict(NODE)
    did = await mt.reconcile_from_truth("job", node, _truth("120", NOTHING, APT), {"exists"}, PLAN)
    assert ("insert", "ADD131", "Let container 120 find the engine by name") in calls
    assert ("edit", "ADD130", {"depends_on": ["ADD129", "ADD131"]}, False) in calls
    assert ("place", "ADD131", "ADD130") in calls and "ADD130 now waits for ADD131" in did


# ── the read goes through the existing in-guest channel ─────────────────────

@pytest.mark.asyncio
async def test_the_name_is_read_inside_a_running_guest_only_when_asked(lan, monkeypatch):
    asked: list[str] = []

    async def fake_probe(spec, command):
        asked.append(command)
        if command.startswith("pct config"):
            return True, "net0: name=eth0,bridge=vmbr0,hwaddr=BC:24:11:00:00:01,type=veth\n"
        if command.endswith("getent hosts deb.debian.org"):
            return True, "151.101.2.132   deb.debian.org\n"
        if command.endswith("which apt-get"):
            return APT
        if command.endswith("/proc/uptime"):
            return True, "86400.00 1.00\n"
        return True, ""
    monkeypatch.setattr(mt, "_probe", fake_probe)
    t = await mt.read_guest_truth(object(), "120", INV, PLAN, engine_name=NAME)
    assert "pct exec 120 -- timeout 5 getent hosts scaffold.local" in asked and "pct exec 120 -- which apt-get" in asked
    assert t.engine_name_resolves is False and t.has_apt is True
    for args in ({"engine_name": ""}, {"engine_name": "scaffold.local; reboot"}):
        asked.clear()
        t = await mt.read_guest_truth(object(), "120", INV, PLAN, **args)
        assert not any("scaffold" in a for a in asked) and t.engine_name_resolves is None, args
    asked.clear()
    t = await mt.read_guest_truth(object(), "122", INV, PLAN, engine_name=NAME)
    assert not any("scaffold.local" in a for a in asked), "a stopped guest cannot be asked"


def test_the_pause_passes_the_name_and_the_truth():
    import inspect
    from app.modules import execution_agent
    src = inspect.getsource(execution_agent._pause_for_decision)
    assert "engine_name=machine_truth.engine_name_needed(run_node)" in src
    assert "develop.engine_doc(run_node, _truth, _plan_rows)" in src


# ── what the drafter is told ────────────────────────────────────────────────

def test_the_drafter_gets_the_address_only_when_the_guest_cannot_learn_the_name(lan):
    docs = {k: dv.engine_doc(NODE, t, PLAN) for k, t in
            (("name", _truth("111", RESOLVES)), ("install", _truth("120", NOTHING, APT)),
             ("address", _truth("121", NOTHING, NO_APT)), ("unknown", None))}
    assert all("http://scaffold.local:8000" in d for d in docs.values())
    assert [k for k, d in docs.items() if "10.44.0.42" in d] == ["address"]
    assert "TEMPORARY" in docs["address"] and "no apt-get" in docs["address"]
    assert "avahi-daemon" in docs["install"] and "never a numeric address" in docs["install"]


# ── the notice when the engine moves ────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_move_notice_names_the_machines_given_the_old_address(lan, monkeypatch):
    """Real Postgres: the handout fact is written by the real ledger writer and read back by the real query."""
    from app.database import async_session
    from app.modules.assist_environment import set_environment
    emitted: list[dict] = []

    async def emit(**kw):
        emitted.append(kw)
        return {"emitted": True}
    monkeypatch.setattr(alerts, "emit", emit)
    jid, sid = str(uuid.uuid4()), str(uuid.uuid4())
    fact_old = mt.handout_fact(_truth("121", NOTHING, NO_APT), "10.44.0.17", "it has no apt-get")
    fact_new = mt.handout_fact(_truth("123", NOTHING, NO_APT), "10.44.0.42", "it has no apt-get")
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:j, 'mdns test', 'assisted_running')"),
                         {"j": jid})
        await db.execute(text("INSERT INTO assist_sessions (id, job_id, status) VALUES (:s, :j, 'active')"),
                         {"s": sid, "j": jid})
        await db.commit()
        await set_environment(session_id=sid, facts=[fact_old, fact_new, "an unrelated fact"], db=db)
        await db.commit()
    try:
        mine = [h for h in await mt.numeric_handouts() if h["job_id"] == jid]
        assert sorted(h["machine"] for h in mine) == ["CT 121", "CT 123"]
        res = await lan_presence.tick()
        assert res["moved"] is True and len(emitted) == 1
        e = emitted[0]
        assert e["severity"] == "warning" and f"CT 121 (job {jid[:8]}, still at 10.44.0.17)" in e["message"]
        assert "CT 123" not in e["message"], "a machine already on the new address is not named"
        assert "http://10.44.0.42:8000" in e["message"] and "CT 121" in e["payload"]["machines_on_old_address"]
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM assist_sessions WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()


def test_a_move_with_no_handouts_still_says_nothing_to_do(lan):
    p = lan_presence.presence()
    title, msg = lan_presence.moved_message(p, [])
    assert "nothing to do" in msg and title == "The engine moved on your network"
    _, msg = lan_presence.moved_message(p, [{"machine": "CT 121", "address": "10.44.0.42", "job_id": "x"}])
    assert "nothing to do" in msg, "a machine already on the current address needs nothing"
