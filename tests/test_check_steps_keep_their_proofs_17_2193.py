"""§17.2193 / §17.2194 — a multi-goal step keeps what each paste proved; a check step's repairs are steps.

Measured (session 613dd1df, T37 "Validate entire build", 2026-09-11..17): 270 turns, 34 submits, none
accepted — each paste was judged against all ~7 goals with no memory of the last one — and 41 of its 74 fix
replies told the operator to change the system inside the check, which the verifier then refused as edits.

Fixture text below is shaped like the live session's, with made-up addresses (public repo).
"""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

from app.modules import assist_goal_ledger as gl
from app.modules.assist_check_step import is_check_step, writes_outside_proposal


TITLE = "Validate entire build"
TASK = "Check the firewall groups, the GPU in the AI VM, and that the control panel answers on 3001."
GPU_PASTE = ("aedefruscio@aiserver:~$ nvidia-smi -L\n"
             "GPU 0: Tesla P40 (UUID: GPU-00000000-1111-2222-3333-444444444444)\n")
PANEL_PASTE = ("root@pve:~# pct exec 111 -- ss -tlnp | grep :3001\n"
               "LISTEN 0 511 *:3001 *:* users:((\"node\",pid=152,fd=18))\n")
FW_PASTE = "root@pve:~# grep -n 'group' /etc/pve/firewall/cluster.fw\n5:[group management]\n29:[group dmz]\n"

GOALS_FIRST = [
    {"goal": "Firewall security groups exist", "status": "not_shown"},
    {"goal": "GPU visible in the AI VM", "status": "proven", "proof": "GPU 0: Tesla P40"},
    {"goal": "Control panel answers on 3001", "status": "not_shown"},
]


# ── the ledger, pure ─────────────────────────────────────────────────────────

def test_first_paste_names_the_goals_and_keeps_a_quoted_proof():
    led, st = gl.merge(None, GOALS_FIRST, evidence=GPU_PASTE, title=TITLE, task_prompt=TASK)
    assert led["goals"] == [g["goal"] for g in GOALS_FIRST]
    assert list(led["proven"]) == [gl._key("GPU visible in the AI VM")]
    assert st["proven_now"] == ["GPU visible in the AI VM"] and not st["all_proven"]
    assert gl.current(led, title=TITLE, task_prompt=TASK) is led


def test_a_proof_not_in_the_paste_is_not_proof():
    """The judge's word alone is not proof: its quote must be in the paste (modulo whitespace/case)."""
    judged = [dict(GOALS_FIRST[1], proof="GPU 0: Tesla V100"), GOALS_FIRST[0], GOALS_FIRST[2]]
    led, st = gl.merge(None, judged, evidence=GPU_PASTE, title=TITLE, task_prompt=TASK)
    assert led["proven"] == {} and st["unquoted"] == ["GPU visible in the AI VM"]
    assert gl.proof_in_paste("gpu 0:   TESLA p40", GPU_PASTE)
    assert not gl.proof_in_paste("P40", GPU_PASTE)                      # too short to mean anything


def test_later_pastes_add_up_and_a_failure_takes_a_goal_back():
    led, _ = gl.merge(None, GOALS_FIRST, evidence=GPU_PASTE, title=TITLE, task_prompt=TASK)
    led, st = gl.merge(led, [{"goal": "control panel answers on 3001", "status": "proven", "proof": "*:3001 *:*"}],
                       evidence=PANEL_PASTE, title=TITLE, task_prompt=TASK)
    assert st["proven_now"] == ["Control panel answers on 3001"] and len(led["proven"]) == 2
    assert "Still to show: Firewall security groups exist." in gl.progress_line(led)
    led2, st2 = gl.merge(led, [{"goal": "GPU visible in the AI VM", "status": "failed"}],
                         evidence="NVIDIA-SMI has failed", title=TITLE, task_prompt=TASK)
    assert gl._key("GPU visible in the AI VM") not in led2["proven"] and st2["failed_now"]
    led3, st3 = gl.merge(led, [{"goal": "Firewall security groups exist", "status": "proven",
                                "proof": "29:[group dmz]"}], evidence=FW_PASTE, title=TITLE, task_prompt=TASK)
    assert st3["all_proven"]


def test_a_single_goal_step_keeps_no_ledger_and_a_rewritten_step_drops_it():
    led, st = gl.merge(None, [GOALS_FIRST[1]], evidence=GPU_PASTE, title=TITLE, task_prompt=TASK)
    assert led is None and not st["all_proven"]
    led, _ = gl.merge(None, GOALS_FIRST, evidence=GPU_PASTE, title=TITLE, task_prompt=TASK)
    assert gl.current(led, title=TITLE, task_prompt=TASK + " Also DNS.") is None


# ── the shared verdict: ledger in, ledger out ────────────────────────────────

def _judge_db():
    db = MagicMock()
    r = MagicMock()
    r.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=r)
    return db


async def _judge(paste, verdict, ledger=None, *, keep=True, title=TITLE):
    from app.modules import assist_agent
    vss = AsyncMock(return_value=verdict)
    write = AsyncMock()
    with patch("app.modules.assist_guide.read_cached_guidance", AsyncMock(return_value=None)), \
         patch("app.modules.assist_guide.verify_step_success", vss), \
         patch.object(assist_agent, "_read_goal_ledger", AsyncMock(return_value=ledger)), \
         patch.object(assist_agent, "_write_goal_ledger", write):
        v = await assist_agent._judge_step_evidence(
            session_id="s", node_key="T37", evidence=paste,
            row={"title": title, "prompt_template": TASK, "tool": "LLM", "node_type": "task", "metadata": {}},
            db=_judge_db(), keep_ledger=keep)
    return v, vss, write


async def test_the_verdict_names_what_is_proven_and_what_is_left():
    v, vss, write = await _judge(GPU_PASTE, {"outcome": "incomplete", "reason": "Only the GPU is shown.",
                                             "goals": GOALS_FIRST})
    kw = vss.await_args.kwargs
    assert "list each one ONCE" in kw["goals_block"] and kw["check_step"] is True
    assert v["outcome"] == "incomplete"
    assert "Proven so far (1 of 3): GPU visible in the AI VM." in v["reason"]
    write.assert_awaited_once()
    assert write.await_args.kwargs["ledger"]["goals"][1] == "GPU visible in the AI VM"


async def test_the_last_missing_goal_completes_the_step():
    led, _ = gl.merge(None, GOALS_FIRST, evidence=GPU_PASTE, title=TITLE, task_prompt=TASK)
    led, _ = gl.merge(led, [{"goal": "Control panel answers on 3001", "status": "proven", "proof": "*:3001 *:*"}],
                      evidence=PANEL_PASTE, title=TITLE, task_prompt=TASK)
    v, vss, _ = await _judge(FW_PASTE, {"outcome": "incomplete", "reason": "Only the firewall is shown.",
                                        "goals": [{"goal": "Firewall security groups exist", "status": "proven",
                                                   "proof": "5:[group management]"}]}, ledger=led)
    assert "already proven by an earlier paste" in vss.await_args.kwargs["goals_block"]
    assert v["outcome"] == "succeeded" and v["grounded_by"] == "goal_ledger"


async def test_a_failed_verdict_is_never_overridden():
    led, _ = gl.merge(None, [dict(g, status="proven", proof=p) for g, p in zip(
        GOALS_FIRST, ["5:[group management]", "GPU 0: Tesla P40", "*:3001 *:*"], strict=True)],
        evidence=FW_PASTE + GPU_PASTE + PANEL_PASTE, title=TITLE, task_prompt=TASK)
    v, _, _ = await _judge("curl: (7) Failed to connect", {"outcome": "failed", "reason": "connection refused",
                                                             "goals": []}, ledger=led)
    assert v["outcome"] == "failed"


async def test_the_side_door_match_reads_the_ledger_but_never_writes_it():
    _, _, write = await _judge(GPU_PASTE, {"outcome": "incomplete", "reason": "r", "goals": GOALS_FIRST}, keep=False)
    write.assert_not_awaited()


async def test_a_decision_step_has_no_ledger():
    from app.modules import assist_agent
    vss = AsyncMock(return_value={"outcome": "succeeded", "reason": "chose", "goals": GOALS_FIRST})
    with patch("app.modules.assist_guide.read_cached_guidance", AsyncMock(return_value=None)), \
         patch("app.modules.assist_guide.verify_step_success", vss), \
         patch.object(assist_agent, "_write_goal_ledger", AsyncMock()) as write:
        await assist_agent._judge_step_evidence(
            session_id="s", node_key="D1", evidence="option a",
            row={"title": "Choose the VLAN plan", "prompt_template": "", "tool": "LLM", "node_type": "decision",
                 "metadata": {}}, db=_judge_db(), keep_ledger=True)
    assert vss.await_args.kwargs["goals_block"] == "" and vss.await_args.kwargs["check_step"] is False
    write.assert_not_awaited()


# ── the judge prompt (production verify_step_success, model mocked) ─────────

async def test_the_judge_is_told_the_check_rule_and_the_goals_and_returns_them():
    from app.modules import assist_guide
    call = SimpleNamespace(arguments={"outcome": "incomplete", "reason": "r", "goals": GOALS_FIRST})
    resp = SimpleNamespace(success=True, tool_calls=[call])
    with patch.object(assist_guide.model_router, "tool_call", AsyncMock(return_value=resp)) as tc:
        v = await assist_guide.verify_step_success(
            title=TITLE, task_prompt=TASK, tool="LLM", evidence=GPU_PASTE,
            goals_block=gl.prompt_block(None), check_step=True)
    system, user = (m["content"] for m in tc.await_args.args[0])
    assert "never answer 'config edits are not allowed'" in system
    assert "list each one ONCE" in user
    assert tc.await_args.kwargs["max_tokens"] == 2048
    assert v["goals"] == GOALS_FIRST
    with patch.object(assist_guide.model_router, "tool_call", AsyncMock(return_value=resp)) as tc:
        await assist_guide.verify_step_success(title="Install Caddy", task_prompt="", tool="LLM", evidence="x")
    system, user = (m["content"] for m in tc.await_args.args[0])
    assert "CHECK" not in system and "goals" not in user and tc.await_args.kwargs["max_tokens"] == 1024


# ── real database: the column, the own-session write ─────────────────────────

async def test_the_ledger_survives_on_its_own_column_through_a_reopen():
    from app.database import async_session
    from app.modules import assist_agent
    jid, sid = str(uuid.uuid4()), str(uuid.uuid4())
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:j, 'ledger test', 'assisted_running')"),
                         {"j": jid})
        await db.execute(text("INSERT INTO assist_sessions (id, job_id, status, current_node_key) "
                              "VALUES (:s, :j, 'active', 'T37')"), {"s": sid, "j": jid})
        await db.execute(text("INSERT INTO dag_nodes (id, job_id, node_key, title, status) "
                              "VALUES (:i, :j, 'T37', :t, 'running')"), {"i": str(uuid.uuid4()), "j": jid, "t": TITLE})
        await db.execute(text("INSERT INTO assist_steps (session_id, job_id, node_key, status, evidence_meta) "
                              "VALUES (:s, :j, 'T37', 'presented', '{\"by\": \"human\"}')"), {"s": sid, "j": jid})
        await db.commit()
    try:
        led, _ = gl.merge(None, GOALS_FIRST, evidence=GPU_PASTE, title=TITLE, task_prompt=TASK)
        async with async_session() as db:
            assert await assist_agent._read_goal_ledger(session_id=sid, node_key="T37", db=db) is None
        await assist_agent._write_goal_ledger(session_id=sid, node_key="T37", ledger=led)
        async with async_session() as db:      # a reopen resets evidence_meta, never the ledger
            await db.execute(text("UPDATE assist_steps SET status = 'pending', evidence_meta = '{}'::jsonb "
                                  "WHERE session_id = :s"), {"s": sid})
            await db.commit()
            got = await assist_agent._read_goal_ledger(session_id=sid, node_key="T37", db=db)
        assert json.loads(json.dumps(got)) == json.loads(json.dumps(led))
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM assist_sessions WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()


# ── §17.2194 — which steps are checks, and what a check's fix may say ───────

@pytest.mark.parametrize("title,expected", [
    ("Validate entire build", True),
    ("Verify QEMU Guest Agent responds on VM 106", True),
    ("VM 110: verify GPU inference works", True),
    ("Audit existing Proxmox environment", True),
    ("Re-verify Radarr import status", True),
    ("Proxmox firewall: enforce the security groups on every guest", False),   # §17.1474's pattern said yes
    ("Verify the Caddyfile and fix the upstream port", False),
    ("Install Caddy on CT 120", False),
    ("Start VM 106 (palworld-server)", False),
])
async def test_which_steps_are_checks(title, expected):
    assert is_check_step(title) is expected


T37_FIX_WRITES = """## 👉 Do this next
**Run this now:**
```bash
pct exec 120 -- truncate -s 0 /etc/caddy/Caddyfile
```
## Diagnosis
The Caddyfile is incomplete.
"""
T37_FIX_HIDDEN_WRITES = """## Fix
```bash
pve-firewall stop
pct exec 111 -- systemd-run --unit=control-panel --working-directory=/opt/control-panel-backend node server.js
```
"""
READ_ONLY_FIX = """## 👉 Do this next
```bash
pct exec 120 -- systemctl status caddy --no-pager -l
pct exec <ID> -- journalctl -u <service> --no-pager -n 30
wget -qO- --timeout=5 http://192.0.2.20:8096 >/dev/null && echo up
curl -s -o /dev/null -w "%{http_code}\\n" http://192.0.2.25:3001 2>&1
```

## Needs its own step
Get the Caddy container a TLS certificate:
```bash
pct exec 120 -- systemctl restart caddy
```
Reply **"add a step for this"**.
"""


async def test_a_check_fix_that_changes_the_system_is_caught():
    assert writes_outside_proposal(T37_FIX_WRITES) == ["pct exec 120 -- truncate -s 0 /etc/caddy/Caddyfile"]
    assert len(writes_outside_proposal(T37_FIX_HIDDEN_WRITES)) == 2


async def test_reads_placeholders_and_the_proposed_repair_are_not_writes():
    assert writes_outside_proposal(READ_ONLY_FIX) == []


# ── the fix path (production generate_fix, model mocked) ────────────────────

def _ctx(title):
    from app.modules.assist_guide import StepContext
    return StepContext(node_key="T37", title=title, tool="LLM", domain=None, system_prompt="sys",
                       base_prompt=TASK, upstream_outputs={}, upstream_truncated_keys=[], grounding="",
                       grounding_kind=None, assembled_prompt="## Task\n" + TASK)


def _msgs(call) -> list:
    return call.args[0] if call.args else call.kwargs.get("messages") or []


async def _fix(title, drafts):
    from app.modules import assist_evidence, assist_guide
    resps = [SimpleNamespace(text=d, success=True, error=None, model="m", raw={}) for d in drafts]
    with patch.object(assist_evidence.settings, "assist_answer_verification_enabled", False), \
            patch.object(assist_guide.model_router, "chat", new=AsyncMock(side_effect=resps)) as chat:
        out = await assist_guide.generate_fix(ctx=_ctx(title), error_text="curl: (7) Failed to connect",
                                              research=False, node_key="T37")
    return out, chat


async def test_a_check_fix_is_told_the_rule_and_a_writing_draft_is_regenerated():
    out, chat = await _fix(TITLE, [T37_FIX_WRITES, READ_ONLY_FIX])
    first_system = _msgs(chat.await_args_list[0])[0]["content"]
    assert "THIS STEP IS A CHECK" in first_system
    assert chat.await_count == 2
    assert "REGENERATION NOTICE" in _msgs(chat.await_args_list[1])[1]["content"]
    assert "truncate -s 0" in _msgs(chat.await_args_list[1])[1]["content"]
    assert "systemctl status caddy" in out["fix"] and "truncate" not in out["fix"]


async def test_a_regeneration_that_still_writes_is_kept_under_a_plain_warning():
    out, chat = await _fix(TITLE, [T37_FIX_WRITES, T37_FIX_WRITES])
    assert chat.await_count == 2
    assert out["fix"].startswith("⚠️ **Check before you run this:** this is a check step")
    assert "**add a step to**" in out["fix"]


async def test_a_repair_step_fix_is_untouched():
    out, chat = await _fix("Repair the incomplete Caddyfile in LXC 120", [T37_FIX_WRITES])
    assert chat.await_count == 1
    assert "THIS STEP IS A CHECK" not in _msgs(chat.await_args_list[0])[0]["content"]
    assert "truncate -s 0" in out["fix"]
