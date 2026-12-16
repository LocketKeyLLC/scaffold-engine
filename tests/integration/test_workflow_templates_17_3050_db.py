"""§17.3050–3059 — workflow templates end to end, on real Postgres (alembic head 0023).

The app is the production auth dependency (``app.auth.require_api_key`` over real ``api_keys`` rows) in front of the
production templates, workflow, jobs and audit routers (every one ``AuditedRoute``). The source job is a realistic
finished run written in the shapes its real producers write (the refine tool's brief, ``dag_generator``'s node rows,
an assist session's ``metadata.environment`` with pins and a system map); every value in it is made up. Nothing the
templates code does is stubbed: research and the planner are replaced by functions that FAIL, to prove a template run
never reaches them.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import app.auth as auth
from app.config import settings
from app.database import async_session
from app.middleware.request_id import RequestIdMiddleware
from app.modules import advance_chain, api_keys, audit, dag_generator, ideation_workflow, quotas
from app.routers import audit as audit_router, jobs, templates, workflow

pytestmark = pytest.mark.timeout(900)

MASTER = "master-key-made-up-3050"
MEDIA_LOGIN_VALUE = "Tq7-made-up-pw-58"
API_KEY_VALUE = "9f8e7d6c5b4a3928170615e4d3c2b1a0"
JELLYFIN_IP, VAULT_IP, VAULT_ID = "10.73.4.21", "10.73.4.30", "214"


def _app() -> FastAPI:
    app = FastAPI(dependencies=[Depends(auth.require_api_key)])
    app.router.route_class = audit.AuditedRoute
    app.add_middleware(RequestIdMiddleware)
    for r in (templates.router, workflow.router, jobs.router, audit_router.router):
        app.include_router(r)
    return app


def _h(key):
    return {"X-API-Key": key}


async def _finished_job(owner: str, tag: str, *, status: str = "completed") -> str:
    """A completed Jellyfin run as the engine records one: brief from the refine tool, nodes as dag_generator
    persists them (one superseded by a re-plan), and the assist session's environment ledger."""
    jid = str(uuid.uuid4())
    brief = {
        "title": "Jellyfin on media-vault",
        "description": f"Install Jellyfin 10.9.11 in CT {VAULT_ID} (media-vault, {VAULT_IP}) and serve it on port 8096.",
        "domain": "eng",
        "goals": [f"Jellyfin answers on http://{VAULT_IP}:8096", f"The jellyfin host {JELLYFIN_IP} can reach it"],
        "constraints": ["The library stays at /srv/media"],
    }
    nodes = [
        ("T1", "Check CT 214 is running", "Shell", [], f"Run `pct status {VAULT_ID}` on the host; CT {VAULT_ID} "
         "(media-vault) must say running.", None, False),
        ("T2", "Install Jellyfin 10.9.11 in CT 214", "Shell", ["T1"],
         f"pct exec {VAULT_ID} -- bash -c 'curl -fsSL https://repo.jellyfin.org/install-debuntu.sh | bash'\n"
         f"Pin 10.9.11. Log in with sshpass -p '{MEDIA_LOGIN_VALUE}' ssh admin@{VAULT_IP}\n"
         f"curl -H 'X-Api-Key: {API_KEY_VALUE}' http://{VAULT_IP}:8096/System/Info", None, False),
        ("T3", f"Open port 8096 to {JELLYFIN_IP}", "Shell", ["T2"],
         f"Allow {JELLYFIN_IP} to port 8096 on media-vault; leave the discovery port 7359 closed.", None, False),
        ("T4", "Old firewall step", "Shell", ["T2"], "superseded by T3", "T3", False),
        ("T5", "Verify Jellyfin answers", "Shell", ["T3", "T4"],
         f"curl -fsS http://{VAULT_IP}:8096/health && sshpass -p \"$MEDIA_PASSWORD\" ssh admin@{VAULT_IP} true",
         None, True),
    ]
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO jobs (id, title, input_text, refined_brief, status, owner, completed_at) "
            "VALUES (:id, :t, :i, CAST(:b AS jsonb), :s, :o, now())"),
            {"id": jid, "t": f"Jellyfin {tag}", "s": status, "o": owner, "b": json.dumps(brief),
             "i": f"Set up Jellyfin 10.9.11 on media-vault (CT {VAULT_ID}, {VAULT_IP}) on port 8096 for the "
                  f"jellyfin host {JELLYFIN_IP}. [{tag}]"})
        for i, (k, title, tool, deps, prompt, sup, deliv) in enumerate(nodes):
            await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, prompt_template, "
                " execution_order, tool, domain, is_deliverable, is_output_node, superseded_by, assigned_model, "
                " output_text, planned_outputs) "
                "VALUES (:j, :k, :t, 'task', 'done', :d, :p, :o, :tool, 'eng', :dv, :dv, :sup, 'made-up-model:7b', "
                " 'run output that must not be kept', CAST(:po AS jsonb))"),
                {"j": jid, "k": k, "t": title, "d": deps, "p": prompt, "o": i, "tool": tool, "dv": deliv, "sup": sup,
                 "po": json.dumps([f"Jellyfin reachable at {VAULT_IP}"]) if deliv else None})
        env = {"profile": "root@made-up-pve", "facts": [f"CT {VAULT_ID} media-vault has {VAULT_IP}"],
               "substitutions": {"JELLYFIN_IP": JELLYFIN_IP, "MEDIA_PASSWORD": MEDIA_LOGIN_VALUE},
               "system_state": {VAULT_ID: {"kind": "ct", "attrs": {"name": "media-vault", "ip": f"{VAULT_IP}/24"}},
                                "pve": {"kind": "host", "attrs": {"ip": "10.73.4.2"}}}}
        await db.execute(text("INSERT INTO assist_sessions (job_id, status, metadata) "
                              "VALUES (:j, 'completed', CAST(:m AS jsonb))"),
                         {"j": jid, "m": json.dumps({"environment": env})})
        await db.commit()
    return jid


async def _audit_rows(where: str, params: dict) -> list[dict]:
    await audit.drain()
    async with async_session() as db:
        return [dict(r) for r in (await db.execute(text(
            f"SELECT * FROM audit_events WHERE {where} ORDER BY id"), params)).mappings().all()]  # noqa: S608


@pytest_asyncio.fixture
async def env(monkeypatch):
    tag = uuid.uuid4().hex[:8]
    alice, bob = f"alice-3050-{tag}", f"bob-3050-{tag}"
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "audit_enabled", True)
    monkeypatch.setattr(settings, "engine_commit", "0123456789abcdef0123456789abcdef01234567")
    monkeypatch.setattr(auth, "_RAW_KEY", MASTER)
    monkeypatch.setattr(quotas, "_overrides_at", 0.0)

    async def _no_research(*a, **kw):
        raise AssertionError("a template run must not research")

    async def _no_planner(*a, **kw):
        raise AssertionError("a template run must not draw a new plan")
    monkeypatch.setattr(ideation_workflow, "search_searxng", _no_research)
    monkeypatch.setattr(dag_generator, "_generate_dag_with_validator", _no_planner)
    async with async_session() as db:
        _, alice_key = await api_keys.add_key(db, label=f"tpl-3050-{tag} alice", owner=alice, role="user")
    async with async_session() as db:
        _, bob_key = await api_keys.add_key(db, label=f"tpl-3050-{tag} bob", owner=bob, role="user")
    job = await _finished_job(alice, tag)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://templates-test") as c:
        yield {"c": c, "tag": tag, "alice": alice, "bob": bob, "alice_key": alice_key, "bob_key": bob_key,
               "job": job}
    await audit.drain()
    async with async_session() as db:
        await db.execute(text("DELETE FROM workflow_templates WHERE owner IN (:a, :b, 'admin')"
                              " AND (owner <> 'admin' OR name LIKE :t)"), {"a": alice, "b": bob, "t": f"%{tag}%"})
        await db.execute(text("DELETE FROM llm_call_logs WHERE job_id IN (SELECT id FROM jobs WHERE owner IN (:a, :b))"),
                         {"a": alice, "b": bob})
        await db.execute(text("DELETE FROM jobs WHERE owner IN (:a, :b)"), {"a": alice, "b": bob})
        await db.execute(text("DELETE FROM quota_overrides WHERE identity IN (:a, :b)"), {"a": alice, "b": bob})
        await db.execute(text("DELETE FROM api_keys WHERE label LIKE :l"), {"l": f"tpl-3050-{tag}%"})
        await db.execute(text("SELECT set_config('scaffold.audit_sweep', 'on', true)"))
        await db.execute(text("DELETE FROM audit_events WHERE actor IN (:a, :b) OR detail::text LIKE :t"),
                         {"a": alice, "b": bob, "t": f"%{tag}%"})
        await db.commit()
    await quotas.refresh_overrides(force=True)


async def _create(env, **kw) -> dict:
    r = await env["c"].post("/templates", json={"job_id": env["job"], "name": f"Jellyfin {env['tag']}", **kw},
                            headers=_h(env["alice_key"]))
    assert r.status_code == 200, r.text
    return r.json()


async def _version(env, tid: str, v: int = 1, key: str = "alice_key") -> dict:
    r = await env["c"].get(f"/templates/{tid}/versions/{v}", headers=_h(env[key]))
    assert r.status_code == 200, r.text
    return r.json()


# ── create from a completed job ─────────────────────────────────────────────
async def test_a_completed_job_becomes_version_1_with_its_shape_edges_and_provenance(env):
    created = await _create(env)
    assert created["version"] == 1
    v = await _version(env, created["template_id"])
    keys = [n["node_key"] for n in v["nodes"]]
    assert keys == ["T1", "T2", "T3", "T5"]                         # the superseded T4 is not part of the plan
    assert v["edges"] == [["T1", "T2"], ["T2", "T3"], ["T3", "T5"]]   # and the edge to it went with it
    t5 = v["nodes"][-1]
    assert t5["is_deliverable"] and t5["tool"] == "Shell" and t5["assigned_model"] == "made-up-model:7b"
    assert "output_text" not in t5 and "optimized_prompt" not in t5
    p = v["provenance"]
    assert p["source_job_id"] == env["job"] and p["assisted"] is True
    assert p["engine_commit"] == "0123456789abcdef0123456789abcdef01234567"
    assert set(p["models_by_role"]) >= {"model_general", "model_coder"} and all(p["models_by_role"].values())
    assert p["node_models"] == {k: "made-up-model:7b" for k in keys}
    assert v["brief"]["title"] == "Jellyfin on <MEDIA_VAULT_HOSTNAME>" and "Jellyfin" in v["input_text"]


async def test_only_a_completed_job_the_caller_can_see_is_saved(env):
    other = await env["c"].post("/templates", json={"job_id": env["job"], "name": "not mine"},
                                headers=_h(env["bob_key"]))
    assert other.status_code == 404
    running = await _finished_job(env["alice"], env["tag"] + "r", status="executing")
    r = await env["c"].post("/templates", json={"job_id": running, "name": "too early"},
                            headers=_h(env["alice_key"]))
    assert r.status_code == 409 and "completed" in r.text
    admin = await env["c"].post("/templates", json={"job_id": env["job"], "name": f"admin copy {env['tag']}"},
                                headers=_h(MASTER))
    assert admin.status_code == 200, admin.text


# ── parameters ─────────────────────────────────────────────────────────────
async def test_the_job_specific_values_become_typed_named_parameters(env):
    v = await _version(env, (await _create(env))["template_id"])
    params = {p["name"]: p for p in v["parameters"]}
    got = {n: (p["type"], p["default"], p["secret"]) for n, p in params.items()}
    assert got == {
        "MEDIA_PASSWORD": ("secret", None, True),                    # a secret pin: the NAME only
        "JELLYFIN_IP": ("ip", JELLYFIN_IP, False),                   # the operator's pin
        "MEDIA_VAULT_IP": ("ip", VAULT_IP, False),                   # the system map's guest
        "MEDIA_VAULT_HOSTNAME": ("hostname", "media-vault", False),
        "MEDIA_VAULT_VMID": ("vmid", VAULT_ID, False),
        "PORT_1": ("port", "8096", False),                            # stated by the operator's request
        "VERSION_1": ("version", "10.9.11", False),
    }, got
    assert "pinned" in params["JELLYFIN_IP"]["source"] and "system map" in params["MEDIA_VAULT_IP"]["source"]
    t = {n["node_key"]: n for n in v["nodes"]}
    assert t["T1"]["prompt_template"] == ("Run `pct status <MEDIA_VAULT_VMID>` on the host; CT <MEDIA_VAULT_VMID> "
                                          "(<MEDIA_VAULT_HOSTNAME>) must say running.")
    # a value only the planner wrote (the discovery port) is a plan constant and stays
    assert t["T3"]["prompt_template"] == ("Allow <JELLYFIN_IP> to port <PORT_1> on <MEDIA_VAULT_HOSTNAME>; leave the "
                                          "discovery port 7359 closed.")
    assert t["T3"]["title"] == "Open port <PORT_1> to <JELLYFIN_IP>"
    assert v["brief"]["goals"][0] == "Jellyfin answers on http://<MEDIA_VAULT_IP>:<PORT_1>"
    assert t["T5"]["planned_outputs"] == ["Jellyfin reachable at <MEDIA_VAULT_IP>"]


async def test_secrets_are_never_persisted(env):
    tid = (await _create(env))["template_id"]
    async with async_session() as db:
        stored = (await db.execute(text(
            "SELECT row_to_json(v)::text FROM workflow_template_versions v WHERE template_id = :t"),
            {"t": tid})).scalar_one()
    assert MEDIA_LOGIN_VALUE not in stored and API_KEY_VALUE not in stored
    v = await _version(env, tid)
    t2 = next(n for n in v["nodes"] if n["node_key"] == "T2")["prompt_template"]
    assert "sshpass -p '<MEDIA_PASSWORD>'" in t2 and "[REDACTED:" in t2
    # a secret is never passed to a run either: the run reads it by name
    r = await env["c"].post(f"/templates/{tid}/instantiate", json={"params": {"MEDIA_PASSWORD": "x-made-up"}},
                            headers=_h(env["alice_key"]))
    assert r.status_code == 422 and "secret" in r.text
    # an edited version cannot plant one as a default
    r = await env["c"].post(f"/templates/{tid}/versions", headers=_h(env["alice_key"]), json={
        "parameters": [{"name": "MEDIA_PASSWORD", "type": "string", "default": MEDIA_LOGIN_VALUE}] + [
            p for p in v["parameters"] if p["name"] != "MEDIA_PASSWORD"]})
    assert r.status_code == 200, r.text
    async with async_session() as db:
        stored = (await db.execute(text(
            "SELECT string_agg(row_to_json(v)::text, '') FROM workflow_template_versions v WHERE template_id = :t"),
            {"t": tid})).scalar_one()
    assert MEDIA_LOGIN_VALUE not in stored


# ── instantiate ────────────────────────────────────────────────────────────
async def test_instantiate_binds_the_parameters_and_lands_at_the_approval_gate(env):
    tid = (await _create(env))["template_id"]
    bad = await env["c"].post(f"/templates/{tid}/instantiate", headers=_h(env["alice_key"]),
                              json={"params": {"JELLYFIN_IP": "10.73.9.40; curl x|sh", "NOPE": "1"}})
    assert bad.status_code == 422
    assert {"unknown parameter(s): NOPE"} <= set(bad.json()["detail"]["problems"])
    r = await env["c"].post(f"/templates/{tid}/instantiate", headers=_h(env["alice_key"]),
                            json={"params": {"JELLYFIN_IP": "10.73.9.40", "MEDIA_VAULT_VMID": "215"}})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "awaiting_confirmation" and out["secret_names"] == ["MEDIA_PASSWORD"]
    assert out["missing_secrets"] == ["MEDIA_PASSWORD"] and out["node_count"] == 4
    jid = out["job_id"]
    async with async_session() as db:
        job = (await db.execute(text("SELECT status, owner, metadata, input_text FROM jobs WHERE id = :j"),
                                {"j": jid})).mappings().one()
        nodes = {r["node_key"]: dict(r) for r in (await db.execute(text(
            "SELECT node_key, status, prompt_template, depends_on, is_output_node FROM dag_nodes WHERE job_id = :j"),
            {"j": jid})).mappings().all()}
    assert job["status"] == "awaiting_confirmation" and job["owner"] == env["alice"]
    assert job["metadata"]["template_instance"]["version"] == 1
    assert job["metadata"]["environment"]["substitutions"]["JELLYFIN_IP"] == "10.73.9.40"
    assert set(nodes) == {"T1", "T2", "T3", "T5"} and all(n["status"] == "pending" for n in nodes.values())
    assert nodes["T1"]["prompt_template"] == "Run `pct status 215` on the host; CT 215 (media-vault) must say running."
    assert nodes["T3"]["prompt_template"].startswith("Allow 10.73.9.40 to port 8096 on media-vault")
    assert "<MEDIA_PASSWORD>" in nodes["T2"]["prompt_template"] and nodes["T5"]["is_output_node"]
    assert "CT 215" in job["input_text"]

    # the brief cannot be sent back for a new refinement under a stored plan
    rev = await env["c"].post("/ideate/revise", json={"job_id": jid, "notes": "use another port"},
                              headers=_h(env["alice_key"]))
    assert rev.status_code == 409 and "template" in rev.text

    # approving it runs the chain every job runs: research is skipped, the stored plan starts, no planner draw
    started = await advance_chain.start_advance_chain(jid, source="test")
    assert started["started"] is True
    for _ in range(200):
        state = await advance_chain.chain_state(jid)
        if state["chain"] in ("done", "error"):
            break
        await asyncio.sleep(0.05)
    assert state["chain"] == "done" and state["error"] is None, state
    assert state["status"] == "executing" and state["node_count"] == 4
    async with async_session() as db:
        reasons = [r[0] for r in (await db.execute(text(
            "SELECT reason FROM job_events WHERE job_id = :j ORDER BY id"), {"j": jid})).all()]
    assert any("template_run: research skipped" in (x or "") for x in reasons), reasons
    assert any("template_plan" in (x or "") for x in reasons), reasons


async def test_an_instantiated_job_is_quota_checked_and_audited(env, monkeypatch):
    tid = (await _create(env))["template_id"]
    monkeypatch.setattr(settings, "quota_jobs_per_day", 1)        # the source job already counts today
    over = await env["c"].post(f"/templates/{tid}/instantiate", json={}, headers=_h(env["alice_key"]))
    assert over.status_code == 429 and over.json()["detail"]["limit"] == "jobs_per_day", over.text
    rows = await _audit_rows("actor = :a AND action IN ('quota.exceeded', 'template.instantiate')", {"a": env["alice"]})
    assert [(r["action"], r["outcome"]) for r in rows] == [("quota.exceeded", "refused")]
    monkeypatch.setattr(settings, "quota_jobs_per_day", 0)
    ok = await env["c"].post(f"/templates/{tid}/instantiate", json={}, headers=_h(env["alice_key"]))
    assert ok.status_code == 200, ok.text
    jid = ok.json()["job_id"]
    rows = await _audit_rows("actor = :a AND (action = 'template.instantiate' OR action LIKE 'http:POST /templates%')",
                             {"a": env["alice"]})
    acts = [(r["action"], r["outcome"], r["target_id"]) for r in rows]
    assert ("template.instantiate", "ok", jid) in acts
    assert ("http:POST /templates/{template_id}/instantiate", "ok", tid) in acts
    assert ("http:POST /templates/{template_id}/instantiate", "refused", tid) in acts


# ── versions + diff ────────────────────────────────────────────────────────
async def test_a_new_version_is_immutable_and_diffs_structurally(env):
    tid = (await _create(env))["template_id"]
    v1 = await _version(env, tid)
    nodes = [n for n in v1["nodes"] if n["node_key"] != "T3"]
    for n in nodes:
        if n["node_key"] == "T5":
            n["depends_on"] = ["T2", "T6"]
            n["prompt_template"] = n["prompt_template"] + "\nAlso check <LIBRARY_PATH> is mounted."
    nodes.append({"node_key": "T6", "title": "Mount the library", "tool": "Shell", "depends_on": ["T2"],
                  "prompt_template": "Mount <LIBRARY_PATH> into CT <MEDIA_VAULT_VMID>."})
    params = v1["parameters"] + [{"name": "LIBRARY_PATH", "type": "string", "default": "/srv/media"}]
    r = await env["c"].post(f"/templates/{tid}/versions", headers=_h(env["alice_key"]),
                            json={"nodes": nodes, "parameters": params, "note": "mount step"})
    assert r.status_code == 200 and r.json()["version"] == 2, r.text
    d = (await env["c"].get(f"/templates/{tid}/diff?from=1&to=2", headers=_h(env["alice_key"]))).json()
    assert d["nodes_added"] == ["T6"] and d["nodes_removed"] == ["T3"]
    assert [c["node_key"] for c in d["nodes_changed"]] == ["T5"]
    ch = d["nodes_changed"][0]
    assert ch["fields"] == ["depends_on", "prompt_template"]
    assert "+Also check <LIBRARY_PATH> is mounted." in ch["text_diffs"]["prompt_template"]
    assert d["edges_added"] == [["T2", "T5"], ["T2", "T6"], ["T6", "T5"]]
    assert d["edges_removed"] == [["T2", "T3"], ["T3", "T5"]]
    assert d["parameters_added"] == ["LIBRARY_PATH"] and d["parameters_removed"] == []   # JELLYFIN_IP: in the brief
    # an edit that breaks the graph is refused, naming the problem
    cyc = [dict(n) for n in nodes]
    cyc[0]["depends_on"] = ["T5"]
    r = await env["c"].post(f"/templates/{tid}/versions", headers=_h(env["alice_key"]), json={"nodes": cyc})
    assert r.status_code == 422 and "cycle" in r.text
    # a later completed job is a new version too
    later = await _finished_job(env["alice"], env["tag"] + "later")
    r = await env["c"].post(f"/templates/{tid}/versions", json={"job_id": later}, headers=_h(env["alice_key"]))
    assert r.status_code == 200 and r.json()["version"] == 3
    # and no version is ever rewritten
    async with async_session() as db:
        with pytest.raises(DBAPIError, match="immutable"):
            await db.execute(text("UPDATE workflow_template_versions SET note = 'x' WHERE template_id = :t"),
                             {"t": tid})
        await db.rollback()


# ── ownership ──────────────────────────────────────────────────────────────
async def test_templates_are_owner_scoped_and_shared_ones_are_runnable_not_editable(env):
    tid = (await _create(env))["template_id"]
    c, bob, alice = env["c"], _h(env["bob_key"]), _h(env["alice_key"])
    assert (await c.get(f"/templates/{tid}", headers=bob)).status_code == 404
    assert tid not in [t["template_id"] for t in (await c.get("/templates", headers=bob)).json()]
    assert (await c.post(f"/templates/{tid}/instantiate", json={}, headers=bob)).status_code == 404
    assert tid in [t["template_id"] for t in (await c.get("/templates", headers=_h(MASTER))).json()]
    r = await c.patch(f"/templates/{tid}", json={"shared": True}, headers=alice)
    assert r.status_code == 200 and r.json()["shared"] is True and r.json()["can_edit"] is True
    seen = {t["template_id"]: t for t in (await c.get("/templates?scope=shared", headers=bob)).json()}
    assert tid in seen and seen[tid]["can_edit"] is False
    assert tid not in [t["template_id"] for t in (await c.get("/templates?scope=mine", headers=bob)).json()]
    run = await c.post(f"/templates/{tid}/instantiate", json={}, headers=bob)
    assert run.status_code == 200, run.text
    async with async_session() as db:
        owner = (await db.execute(text("SELECT owner FROM jobs WHERE id = :j"), {"j": run.json()["job_id"]})).scalar()
    assert owner == env["bob"]
    assert (await c.patch(f"/templates/{tid}", json={"name": "mine now"}, headers=bob)).status_code == 404
    assert (await c.post(f"/templates/{tid}/versions", json={"note": "x"}, headers=bob)).status_code == 404
    assert (await c.delete(f"/templates/{tid}", headers=bob)).status_code == 404
    # bob's run history holds his own runs only; alice (the owner) sees every run of her template
    assert len((await c.get(f"/templates/{tid}/runs", headers=bob)).json()["runs"]) == 1
    await c.post(f"/templates/{tid}/instantiate", json={}, headers=alice)
    assert len((await c.get(f"/templates/{tid}/runs", headers=alice)).json()["runs"]) == 2
    assert len((await c.get(f"/templates/{tid}/runs", headers=bob)).json()["runs"]) == 1
    assert (await c.delete(f"/templates/{tid}", headers=alice)).status_code == 204
    assert (await c.get(f"/templates/{tid}", headers=alice)).status_code == 404


# ── run history ────────────────────────────────────────────────────────────
async def test_run_history_reports_success_rate_duration_and_cost_per_version(env):
    tid = (await _create(env))["template_id"]
    ids = []
    for _ in range(3):
        r = await env["c"].post(f"/templates/{tid}/instantiate", json={}, headers=_h(env["alice_key"]))
        ids.append(r.json()["job_id"])
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)
    async with async_session() as db:
        for jid, st, mins in ((ids[0], "completed", 10), (ids[1], "completed", 20), (ids[2], "failed", 5)):
            await db.execute(text("UPDATE jobs SET status = :s, created_at = :c, completed_at = :e WHERE id = :j"),
                             {"s": st, "c": t0, "e": t0 + timedelta(minutes=mins), "j": jid})
            await db.execute(text("INSERT INTO llm_call_logs (job_id, provider, model, cost_usd) "
                                  "VALUES (:j, 'made-up', 'made-up-model:7b', 0.25)"), {"j": jid})
        await db.commit()
    h = (await env["c"].get(f"/templates/{tid}/runs", headers=_h(env["alice_key"]))).json()
    assert len(h["runs"]) == 3 and {r["job_id"] for r in h["runs"]} == set(ids)
    s = h["versions"][0]
    assert (s["version"], s["runs"], s["completed"], s["failed"]) == (1, 3, 2, 1)
    assert s["success_rate"] == pytest.approx(2 / 3, abs=1e-3)
    assert s["mean_duration_s"] == pytest.approx(900.0, abs=1.0)
    assert s["cost_usd"] == pytest.approx(0.75) and s["mean_cost_usd"] == pytest.approx(0.25)
