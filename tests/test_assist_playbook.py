"""§17.881 — commit-time reconciliation + session playbook + fix escalation."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import assist_memory, assist_render
from app.modules.assist_agent import _fix_failure_streak


# ── playbook merge (set_environment) ─────────────────────────────────────


async def test_set_environment_merges_playbook_deduped():
    from app.modules.assist_environment import set_environment
    db = mock_session()
    row = MagicMock()
    row.mappings.return_value.first.return_value = {"metadata": {
        "environment": {"playbook": {"proven": ["EXISTING entry from an earlier step"]}}}}
    db.execute = AsyncMock(return_value=row)
    env = await set_environment(
        session_id="s",
        playbook_proven=["tarball via servarr.com works"],
        playbook_ruled_out=["apt.servarr.com repo — unreachable from LXC"],
        db=db,
    )
    pb = env["playbook"]
    # §17.881b — the pre-existing entry MUST survive the merge (the first cut's
    # deserializer dropped `playbook`, so every later write clobbered it; this
    # assertion is deliberately on an entry NOT present in the adds).
    assert pb["proven"] == ["EXISTING entry from an earlier step",
                            "tarball via servarr.com works"]
    assert pb["ruled_out"] == ["apt.servarr.com repo — unreachable from LXC"]


async def test_playbook_survives_a_plain_fact_fold():
    """§17.881b — a facts-only set_environment call (the every-submit path)
    must not erase the playbook."""
    from app.modules.assist_environment import set_environment
    db = mock_session()
    row = MagicMock()
    row.mappings.return_value.first.return_value = {"metadata": {
        "environment": {"facts": ["old fact"],
                        "playbook": {"proven": ["servarr updatefile pattern"]}}}}
    db.execute = AsyncMock(return_value=row)
    env = await set_environment(session_id="s", facts=["new fact"], db=db)
    assert env["playbook"] == {"proven": ["servarr updatefile pattern"]}
    assert "new fact" in env["facts"]


# ── renderer ─────────────────────────────────────────────────────────────


def test_render_playbook_block_binding_language():
    block = assist_render.render_playbook_block({
        "playbook": {"proven": ["P1"], "ruled_out": ["R1"]}})
    assert "BINDING" in block
    assert "P1" in block and "R1" in block
    assert "do NOT prescribe these again" in block


def test_render_playbook_block_empty_is_blank():
    assert assist_render.render_playbook_block({}) == ""
    assert assist_render.render_playbook_block({"playbook": {"proven": []}}) == ""


def test_session_memory_carries_playbook_and_survives_budget():
    env = {
        "profile": "root@pve single shell",
        "facts": [f"fact number {i} about the system with some length" for i in range(60)],
        "playbook": {"proven": ["<app>.servarr.com updatefile tarball works"],
                     "ruled_out": ["apt.servarr.com repo unreachable"]},
    }
    block = assist_render.render_session_memory(env, [], budget=2000)
    assert "Session playbook" in block
    assert "updatefile tarball works" in block  # never budget-dropped
    assert len(block) <= 2100


# ── reconcile apply ──────────────────────────────────────────────────────


async def test_reconcile_on_commit_retires_and_folds(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "assist_commit_reconcile_enabled", True)
    calls = {}

    async def fake_set_env(**kw):
        calls.update(kw)
        return {}

    fake_resp = SimpleNamespace()
    with patch("app.modules.assist_agent.get_environment",
               new=AsyncMock(return_value={"facts": [
                   "prowlarr is not installed in container 102",
                   "Host is Proxmox VE 9.2",
               ]})), \
         patch("app.modules.assist_agent.set_environment", new=fake_set_env), \
         patch("app.model_router.tool_call", new=AsyncMock(return_value=fake_resp)), \
         patch("app.utils.tool_call_args.read_tool_args", return_value={
             "retire_facts": ["prowlarr is not installed in container 102",
                              "NOT IN LEDGER — must be ignored"],
             "proven_methods": ["servarr updatefile tarball works"],
             "ruled_out_approaches": ["apt.servarr.com repo unreachable"],
         }):
        db = mock_session()
        row = MagicMock()
        row.mappings.return_value.first.return_value = {"title": "T", "prompt_template": "p"}
        db.execute = AsyncMock(return_value=row)
        res = await assist_memory.reconcile_on_commit(
            session_id="s", node_key="T14", evidence="service active; HTTP 200", db=db)
    assert res == {"retired": 1, "proven": 1, "ruled_out": 1}
    # only the VERBATIM ledger echo retired; hallucinated retire ignored
    assert calls["retract_facts"] == ["prowlarr is not installed in container 102"]
    assert calls["playbook_proven"] == ["servarr updatefile tarball works"]
    assert calls["playbook_ruled_out"] == ["apt.servarr.com repo unreachable"]


async def test_reconcile_valve_off_noop(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "assist_commit_reconcile_enabled", False)
    res = await assist_memory.reconcile_on_commit(
        session_id="s", node_key="T14", evidence="x", db=mock_session())
    assert res == {"retired": 0, "proven": 0, "ruled_out": 0}


# ── failure streak ───────────────────────────────────────────────────────


def _turn(i, role, content, kind=None):
    return {"id": i, "role": role,
            "kind": kind or ("fix" if role == "assistant" else "message"),
            "content": content}


async def test_fix_failure_streak_counts_all_fixes_since_claim():
    """§17.882 — an interleaved Guide press must NOT reset the count (live: 5
    fixes, zero escalations, because a guide sat between them). The SQL filters
    to kind='fix'; streak = all of them.

    §17.916 — the COMMANDS now additionally require evidence the operator RAN
    them; the streak itself still counts every fix, because burning fixes is
    the escalation signal regardless."""
    db = mock_session()
    rows = MagicMock()
    rows.mappings.return_value.all.return_value = [
        _turn(1, "assistant", "## Fix\n```bash\ncurl -L https://bad.example\n```"),
        _turn(2, "operator", "root@pve:~# curl -L https://bad.example\ncurl: (6) Could not resolve host"),
        _turn(3, "assistant", "try\n```bash\ntar -xzf /tmp/x.tar.gz\n```"),
        _turn(4, "operator", "root@pve:~# tar -xzf /tmp/x.tar.gz\ngzip: stdin: not in gzip format"),
        _turn(5, "assistant", "plain prose fix, no fence"),
    ]
    # §17.886(#6) — ONE node-scoped query; no presented_at filter (claim-repair
    # re-stamps must not zero the streak).
    db.execute = AsyncMock(return_value=rows)
    streak, cmds = await _fix_failure_streak(session_id="s", node_key="T16", db=db)
    assert streak == 3
    assert "curl -L https://bad.example" in cmds and "tar -xzf" in cmds


async def test_fix_failure_streak_zero_when_no_fix_turns():
    db = mock_session()
    rows = MagicMock(); rows.mappings.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=rows)
    streak, cmds = await _fix_failure_streak(session_id="s", node_key="T16", db=db)
    assert streak == 0 and cmds == ""


# ── §17.882 — code-enforced no-repeat gate ───────────────────────────────


def test_find_repeated_failed_detects_command_and_url():
    from app.modules.assist_guide import find_repeated_failed
    failed = 'curl -L "https://radarr.video/api/v1/update/master/updatefile?os=linux&arch=x64" -o /tmp/Radarr.tar.gz'
    out = ('## Fix\n```bash\ncurl -L "https://radarr.video/api/v1/update/master/'
           'updatefile?os=linux&arch=x64" -o /tmp/Radarr.tar.gz\n```')
    hits = find_repeated_failed(out, failed)
    assert hits  # the identical dead command is caught deterministically


def test_find_repeated_failed_clean_on_different_method():
    from app.modules.assist_guide import find_repeated_failed
    failed = 'curl -L "https://radarr.video/api/v1/update" -o /tmp/R.tar.gz'
    out = ('```bash\ncurl -fsSL https://api.github.com/repos/Radarr/Radarr/'
           'releases/latest\n```')
    assert find_repeated_failed(out, failed) == []


def test_error_focus_query_picks_error_line():
    from app.modules.assist_guide import _error_focus_query
    err = ("root@radarr:~# curl -L ...\n"
           "  % Total ...\n"
           "gzip: stdin: not in gzip format\n"
           "tar: Child returned status 1\n")
    q = _error_focus_query("Install Radarr in LXC 103", err)
    # §17.909 — the deterministic query is now the SYMPTOM alone. The step title
    # is not lost: `_research_prepass` runs alongside it anchored on
    # `ctx.base_prompt`, so task context is already a separate query. Requiring
    # both in ONE string is what let "Install PalWorld server" ride six
    # consecutive Ubuntu-installer queries and steer retrieval at SteamCMD.
    assert "not in gzip format" in q
    assert len(q) <= 130




def _fix_ctx():
    from app.modules.assist_guide import StepContext
    return StepContext(
        node_key="T16", title="Install Radarr in LXC 103", tool="Shell",
        domain=None, system_prompt="sys", base_prompt="install radarr",
        upstream_outputs={}, upstream_truncated_keys=[], grounding="",
        grounding_kind=None, assembled_prompt="## Task\ninstall radarr",
    )

@pytest.fixture
def verification_off(monkeypatch):
    """§17.1027 — these tests count model draws to prove the INTEGRITY gate
    regenerates exactly once; the answer-verification stage (its own draw,
    its own tests in test_assist_evidence.py) is switched off here."""
    from app.modules import assist_evidence
    monkeypatch.setattr(assist_evidence.settings, "assist_answer_verification_enabled", False)


@pytest.mark.asyncio
async def test_generate_fix_regen_gate_blocks_repeat(verification_off):
    """First draw repeats the failed command → ONE regeneration; the clean
    regen is returned with no warning banner."""
    from app.modules import assist_guide
    from app.modules.assist_guide import generate_fix, StepContext
    failed = 'curl -L "https://radarr.video/api/v1/update" -o /tmp/R.tar.gz'
    bad = f'## Fix\n```bash\n{failed}\n```'
    good = '## Fix\n```bash\ncurl -fsSL https://api.github.com/repos/Radarr/Radarr/releases/latest\n```'
    draws = [SimpleNamespace(text=bad, success=True, error=None, model="m", raw={}),
             SimpleNamespace(text=good, success=True, error=None, model="m", raw={})]
    with patch.object(assist_guide.model_router, "chat",
                      new=AsyncMock(side_effect=draws)) as chat:
        res = await generate_fix(
            ctx=_fix_ctx(), error_text="gzip: stdin: not in gzip format",
            research=False, node_key="T16",
            failure_streak=2, failed_commands=failed,
        )
    assert chat.await_count == 2
    assert "api.github.com" in res["fix"]
    assert "Repeat warning" not in res["fix"]
    assert res["guidance_meta"]["repeat_violations"] == []


@pytest.mark.asyncio
async def test_generate_fix_warning_banner_when_regen_still_repeats():
    from app.modules import assist_guide
    from app.modules.assist_guide import generate_fix, StepContext
    failed = 'curl -L "https://radarr.video/api/v1/update" -o /tmp/R.tar.gz'
    bad = f'## Fix\n```bash\n{failed}\n```'
    draws = [SimpleNamespace(text=bad, success=True, error=None, model="m", raw={}),
             SimpleNamespace(text=bad, success=True, error=None, model="m", raw={})]
    with patch.object(assist_guide.model_router, "chat",
                      new=AsyncMock(side_effect=draws)):
        res = await generate_fix(
            ctx=_fix_ctx(), error_text="gzip: stdin: not in gzip format",
            research=False, node_key="T16",
            failure_streak=1, failed_commands=failed,
        )
    assert res["fix"].startswith("⚠️ **Check before you run this:**")  # §17.883 unified banner (§17.2191 wording)
    assert res["guidance_meta"]["repeat_violations"]


# ── §17.882 — plan correction from ruled-out lessons ─────────────────────


@pytest.mark.asyncio
async def test_plan_correction_stages_proposal_on_domain_match():
    from app.modules.assist_memory import _propose_plan_correction
    db = mock_session()
    rows = MagicMock()
    rows.mappings.return_value.all.return_value = [
        {"node_key": "T17", "prompt_template": "Install Sonarr via the apt.servarr.com repository"},
        {"node_key": "T18", "prompt_template": "Configure quality profiles in the UI"},
    ]
    db.execute = AsyncMock(return_value=rows)
    # §17.2516 — through the REAL stager (a fake one hid that the proposal had no `action`,
    # so the shared sink refused it and every Apply 500'd).
    from app.modules import assist_notes
    staged = {}
    real_stage = assist_notes._stage_replan_proposal

    async def spy_stage(**kw):
        staged.update(kw)
        return await real_stage(**kw)
    with patch("app.modules.assist_notes._stage_replan_proposal", new=spy_stage):
        await _propose_plan_correction(
            session_id="s",
            ruled=["apt.servarr.com apt repository — fails to resolve DNS inside the containers"],
            proven=["GitHub tarball install to /opt with systemd unit"],
            db=db,
        )
    assert [a["node_key"] for a in staged["affected"]] == ["T17"]
    assert staged["affected"][0]["action"] == "revise"
    assert "GitHub tarball" in staged["affected"][0]["proposed_change"]
    assert staged["note_kind"] == "constraint"
    # the staged patch is what /replan/apply hands to apply_note_replan — every action is one it acts on
    from app.modules.assist_replan import KNOWN_ACTIONS
    import json as _json
    patch_arg = next(c.args[1]["patch"] for c in db.execute.await_args_list
                     if len(c.args) > 1 and isinstance(c.args[1], dict) and "patch" in c.args[1])
    props = _json.loads(patch_arg)["pending_replan"]["proposals"]
    assert props and all(pr["action"] in KNOWN_ACTIONS for pr in props)


@pytest.mark.asyncio
async def test_stage_refuses_a_proposal_the_sink_cannot_apply():
    """§17.2516 — the old §17.882 shape (no action, `required_change`) is refused at stage time,
    beside a valid one: a bad producer fails at its own call site, never as a stuck card."""
    from app.modules.assist_notes import _stage_replan_proposal
    db = mock_session()
    for bad in ([{"node_key": "T17", "current_assumption": "x", "required_change": "y"}],
                [{"node_key": "T1", "action": "revise", "proposed_change": "ok"},
                 {"node_key": "T2", "action": "rename", "proposed_change": "?"}],
                [{"action": "drop"}]):
        with pytest.raises(ValueError, match="unknown action or no node_key"):
            await _stage_replan_proposal(session_id="s", note_text="n", note_kind="constraint",
                                         affected=bad, db=db)
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_replan_apply_maps_an_unappliable_proposal_to_409():
    from fastapi import HTTPException
    from app.routers import assist as assist_router
    db = mock_session()
    with patch.object(assist_router.assist_agent, "get_session", AsyncMock(return_value={"id": "s"})), \
         patch.object(assist_router.assist_agent, "apply_pending_replan",
                      AsyncMock(side_effect=ValueError("apply_note_replan: unknown proposal action(s) ['None']"))):
        with pytest.raises(HTTPException) as ei:
            await assist_router.assist_replan_apply(
                "eba60360-4153-4c7b-a0ee-c42d99768eb1", SimpleNamespace(decision="apply"), db=db)
    assert ei.value.status_code == 409 and ei.value.detail["error_code"] == "replan_not_applicable"


@pytest.mark.asyncio
async def test_plan_correction_silent_when_no_match():
    from app.modules.assist_memory import _propose_plan_correction
    db = mock_session()
    rows = MagicMock()
    rows.mappings.return_value.all.return_value = [
        {"node_key": "T18", "prompt_template": "Configure quality profiles"}]
    db.execute = AsyncMock(return_value=rows)
    called = {}
    async def fake_stage(**kw):
        called["yes"] = True
    with patch("app.modules.assist_notes._stage_replan_proposal", new=fake_stage):
        await _propose_plan_correction(
            session_id="s", ruled=["apt.servarr.com repo dead"], proven=[], db=db)
    assert not called


def test_find_repeated_failed_ignores_local_verification_urls():
    """§17.882b — localhost/RFC1918 health-check URLs recur legitimately in
    every fix; only EXTERNAL URLs (the dead download hosts) are repeat signal."""
    from app.modules.assist_guide import find_repeated_failed
    failed = ('curl -L "https://radarr.video/api/v1/update" -o /tmp/R.tar.gz\n'
              'curl -s http://localhost:7878\n'
              'curl -s http://192.168.50.21:9696')
    out = ('```bash\ncurl -fsSL https://api.github.com/repos/Radarr/Radarr/releases/latest\n```\n'
           'then verify:\n```bash\ncurl -s -o /dev/null -w "%{http_code}" http://localhost:7878\n```')
    assert find_repeated_failed(out, failed) == []


# ── §17.883 — URL provenance + variation skeletons ───────────────────────


def test_url_skeleton_matches_version_guess_variations():
    from app.modules.assist_guide import _url_skeleton
    a = _url_skeleton("https://github.com/Radarr/Radarr/releases/latest/download/Radarr.master.linux-core-x64.tar.gz")
    b = _url_skeleton("https://github.com/Radarr/Radarr/releases/download/v5.3.3/Radarr.master.linux-core-x64.tar.gz")
    c = _url_skeleton("https://github.com/Radarr/Radarr/releases/download/v5.3.0/Radarr.master.linux-core-x64.tar.gz")
    assert a == b == c
    d = _url_skeleton("https://github.com/Sonarr/Sonarr/releases/latest/download/S.tar.gz")
    assert d != a


def test_find_repeated_failed_catches_version_variation():
    """The live guess-cycle: three 'different' URLs, one failing endpoint
    family — all now count as repeats."""
    from app.modules.assist_guide import find_repeated_failed
    failed = 'curl -L "https://github.com/Radarr/Radarr/releases/latest/download/Radarr.master.linux-core-x64.tar.gz" -o /tmp/R.tar.gz'
    out = ('```bash\ncurl -L "https://github.com/Radarr/Radarr/releases/download/'
           'v5.3.0/Radarr.master.linux-core-x64.tar.gz" -o /tmp/R.tar.gz\n```')
    assert find_repeated_failed(out, failed)


def test_find_novel_urls_flags_ungrounded_and_passes_grounded():
    from app.modules.assist_guide import find_novel_urls
    corpus = ("## Research\n[1] (web: https://wiki.servarr.com/radarr/installation) "
              "query: install\nSome content mentioning "
              "https://github.com/Radarr/Radarr/releases as the release page.")
    draft = ("```bash\ncurl -L https://github.com/Radarr/Radarr/releases/download/"
             "v9.9.9/invented.tar.gz -o /tmp/R.tar.gz\n```\n"
             "```bash\ncurl -s https://api.github.com/repos/Radarr/Radarr/releases/latest | grep browser_download_url\n```\n"
             "See https://wiki.servarr.com/radarr/installation "
             "and check http://localhost:7878 after.")
    novel = find_novel_urls(draft, corpus)
    assert any("v9.9.9" in n for n in novel)          # invented + consumed → flagged
    assert all("api.github.com" not in n for n in novel)  # read-only discovery → exempt
    assert all("wiki.servarr.com" not in n for n in novel)  # grounded/prose → clean
    assert all("localhost" not in n for n in novel)   # local → exempt


@pytest.mark.asyncio
async def test_generate_fix_novel_url_gate_regenerates(verification_off):
    """A draft with an invented URL at escalation triggers ONE regen; the
    discovery-command regen (no external URLs) is returned clean."""
    from app.modules import assist_guide
    from app.modules.assist_guide import generate_fix
    invented = '## Fix\n```bash\ncurl -L https://github.com/Radarr/Radarr/releases/download/v9.9.9/x.tar.gz -o /tmp/R.tar.gz\n```'
    discovery = ('## Fix\n```bash\ncurl -s https://api.github.com/repos/Radarr/Radarr/releases/latest '
                 '| grep browser_download_url\n```')
    convo = ""  # §17.883b — read-only discovery needs no provenance
    draws = [SimpleNamespace(text=invented, success=True, error=None, model="m", raw={}),
             SimpleNamespace(text=discovery, success=True, error=None, model="m", raw={})]
    with patch.object(assist_guide.model_router, "chat",
                      new=AsyncMock(side_effect=draws)) as chat:
        res = await generate_fix(
            ctx=_fix_ctx(), error_text="tar: not in gzip format",
            research=False, node_key="T16",
            failure_streak=3, failed_commands="curl -L https://radarr.video/api/x -o /tmp/R.tar.gz",
            conversation=convo,
        )
    assert chat.await_count == 2
    assert "api.github.com" in res["fix"]
    assert "Check before you run this" not in res["fix"]
    assert res["guidance_meta"]["novel_url_violations"] == []


# ── §17.887 — guide integrity gate (#8) ──────────────────────────────────


def test_guide_integrity_warning_flags_repeat_and_novel():
    from app.modules.assist_guide import guide_integrity_warning
    failed = 'curl -L "https://radarr.video/api/x" -o /tmp/R.tar.gz'
    guide = ('```bash\ncurl -L "https://radarr.video/api/x" -o /tmp/R.tar.gz\n```\n'
             '```bash\nwget https://invented.example/pkg.tar.gz\n```')
    warn = guide_integrity_warning(guide, "no grounding here", failed)
    # §17.906 — wording: a remedy that ran cleanly but did not resolve the
    # step is "already tried", not "already failed".
    assert "ALREADY TRIED" in warn and "not traceable" in warn


def test_guide_integrity_warning_clean_guide_silent():
    from app.modules.assist_guide import guide_integrity_warning
    guide = '```bash\nsystemctl status radarr\n```'
    assert guide_integrity_warning(guide, "corpus", "") == ""


# ── §17.906 — the command half of the no-repeat gate was DEAD ────────────
#
# find_repeated_failed wrapped the whole "\n\n"-joined failed-command list in
# ONE fence, so _normalized_commands collapsed every failed command into a
# single whitespace-joined blob. Set-membership could then never match an
# individual command, so the gate returned [] whenever MORE THAN ONE command
# had failed — i.e. in every real troubleshooting session. Every pre-existing
# test used exactly one failed command, which is why it survived. Live cost
# (session 613dd1df / T23): `qm destroy 106 --purge` prescribed FOUR times with
# no warning banner across a 27-hour Ubuntu-install loop.


def test_find_repeated_failed_catches_repeat_in_multi_command_window():
    """THE regression: the same draft, one vs. many failed commands."""
    from app.modules.assist_guide import find_repeated_failed
    draft = "## Do this next\n```bash\nqm destroy 106 --purge\n```"
    one = "qm destroy 106 --purge"
    many = ("qm destroy 106 --purge\n\nqm start 106\n\n"
            "qm set 106 --scsi0 local-lvm:100\n\nlsblk")
    assert find_repeated_failed(draft, one) == ["qm destroy 106 --purge"]
    # pre-§17.906 this returned [] purely because the window held >1 command
    assert find_repeated_failed(draft, many) == ["qm destroy 106 --purge"]


def test_find_repeated_failed_catches_line_lifted_into_new_block():
    """A failed one-liner re-prescribed as one line of a fresh multi-line
    block: block-only granularity matched nothing (live turn 1382 re-issued
    `qm set 106 --boot order=ide2` this way, after it had already errored with
    'device ide2 does not exist')."""
    from app.modules.assist_guide import find_repeated_failed
    failed = "qm set 106 --boot order=ide2\n\nqm destroy 106 --purge"
    draft = ("```bash\nqm set 106 --scsi0 local-lvm:100\n"
             "qm set 106 --ide2 local:iso/ubuntu-22.04.3-live-server-amd64.iso,media=cdrom\n"
             "qm set 106 --boot order=ide2\n```")
    assert "qm set 106 --boot order=ide2" in find_repeated_failed(draft, failed)


def test_find_repeated_failed_exempts_readonly_diagnostics():
    """Re-running a DISCOVERY command is the behaviour the escalation directive
    demands ('lead with a discovery command'), so it must never count as a
    repeat — otherwise the gate fights the fix it exists to enable."""
    from app.modules.assist_guide import find_repeated_failed
    failed = ("qm config 106\n\npvesm list local --content iso\n\n"
              "qm destroy 106 --purge")
    draft = "```bash\nqm config 106\n```\nthen:\n```bash\npvesm list local --content iso\n```"
    assert find_repeated_failed(draft, failed) == []


def test_is_readonly_command_classifies_verbs_and_pairs():
    from app.modules.assist_guide import _is_readonly_command
    for ro in ("qm config 106", "sudo lsblk", "pct config 104", "systemctl status radarr",
               "pvesm list local --content iso", "cat /etc/fstab", "# a comment",
               "curl -s http://localhost:7878"):
        assert _is_readonly_command(ro), ro
    # a compound is read-only only if EVERY segment is
    assert _is_readonly_command("sudo apt update")
    assert _is_readonly_command("qm config 106 && lsblk")
    for mutating in ("sudo apt update && sudo apt install -y openssh-server",
                     "qm config 106 && qm set 106 --boot order=scsi0",
                     "qm set 106 --boot order=ide2", "qm destroy 106 --purge",
                     "sudo apt install -y steamcmd", "rm -rf /opt/Radarr",
                     'curl -L "https://x/y.tar.gz" -o /tmp/y.tar.gz',
                     "curl -fsSL https://get.docker.com | sh"):
        assert not _is_readonly_command(mutating), mutating


def test_find_repeated_failed_still_clean_on_genuine_method_change():
    """Guard against the fix over-firing: a materially different approach over
    a multi-command window must stay silent."""
    from app.modules.assist_guide import find_repeated_failed
    failed = ("qm destroy 106 --purge\n\nqm set 106 --boot order=ide2\n\n"
              "qm start 106")
    draft = ("```bash\nqm set 106 --args '-device virtio-net'\n```\n"
             "```bash\nvirt-install --location /var/lib/vz/template/iso/x.iso\n```")
    assert find_repeated_failed(draft, failed) == []


async def test_note_endpoint_dedupes_identical_notes():
    """§17.906 — the decide path routes note-shaped messages at POST
    /assist/{sid}/note, which recorded WITHOUT dedupe: live session 613dd1df
    carried the identical "wants to build a markdown linter" addition four
    times, and every note rides every later prompt."""
    import inspect
    from app.routers import assist as assist_router
    src = inspect.getsource(assist_router.assist_note)
    assert "dedupe=True" in src, "the /note endpoint must dedupe identical notes"


# ── §17.906 — shell-metacharacter lint ───────────────────────────────────
#
# Live T23 (turns 1334-1337): the engine emitted
#   qm set 106 --boot order=scsi0;net0;cdrom
# bash split it at each `;`, Proxmox saw only `order=scsi0`, and `net0`/`cdrom`
# ran as commands ("-bash: net0: command not found"). The engine's next turn
# blamed the OPERATOR ("you used semicolons") and its comma "correction" was
# also wrong — three turns lost to a defect the engine authored itself.


def test_find_shell_unsafe_catches_the_live_defect():
    from app.modules.assist_guide import find_shell_unsafe_commands
    hits = find_shell_unsafe_commands(
        "```bash\nqm set 106 --boot order=scsi0;net0;cdrom\n```")
    assert len(hits) == 1
    assert hits[0]["token"] == "order=scsi0;net0;cdrom"


def test_find_shell_unsafe_catches_unquoted_url_ampersand():
    from app.modules.assist_guide import find_shell_unsafe_commands
    assert find_shell_unsafe_commands(
        "```bash\ncurl http://h/a?x=1&y=2 -o /tmp/f\n```")
    # quoting it makes it correct
    assert find_shell_unsafe_commands(
        '```bash\ncurl "http://h/a?x=1&y=2" -o /tmp/f\n```') == []


def test_find_shell_unsafe_silent_on_legitimate_shell():
    """Over-firing here would be worse than the bug: these are all correct."""
    from app.modules.assist_guide import find_shell_unsafe_commands
    for ok in (
        "```bash\nqm set 106 --boot order=scsi0,net0,cdrom\n```",      # commas
        "```bash\nqm create 106 --net0 virtio,bridge=vmbr0\n```",      # value w/ =
        "```bash\nqm set 106 --ide2 local:iso/u.iso,media=cdrom\n```",
        "```bash\nFOO=1; echo $FOO\n```",          # TRAILING ; is a separator
        "```bash\nsudo apt update && sudo apt install -y steamcmd\n```",
        r"```bash" "\n" r"find . -name '*.txt' -exec rm {} \;" "\n" r"```",  # escaped \;
        "```bash\n# note: order=a;b\n```",                     # comment
        "```bash\njournalctl -u radarr | grep -i error\n```",  # pipe, no '='
    ):
        assert find_shell_unsafe_commands(ok) == [], ok


def test_guide_integrity_warning_flags_shell_unsafe():
    from app.modules.assist_guide import guide_integrity_warning
    warn = guide_integrity_warning(
        "```bash\nqm set 106 --boot order=scsi0;net0;cdrom\n```", "corpus", "")
    assert "SPLIT" in warn


# ── §17.907 — inspect before you mutate ──────────────────────────────────
#
# The METHOD failure behind the live boot-order cycle. Turns 1333-1341 issued
# five state-changing commands in a row — order=scsi0;net0;cdrom, then commas,
# then order=cdrom, then order=ide2, then attaching ide2 — and never ran
# `qm config 106`, whose output names the real boot order and real devices,
# i.e. the answer. §17.906 stops it REPEATING a failure; that still leaves it
# free to guess something NEW every turn. This makes it look first.


def test_find_guess_before_look_flags_the_live_boot_order_guesses():
    from app.modules.assist_guide import find_guess_before_look
    for guess in (
        "```bash\nqm set 106 --boot order=scsi0,net0,cdrom\n```",
        "```bash\nqm set 106 --boot order=cdrom\n```",
        "```bash\nqm set 106 --boot order=ide2\n```",
        "```bash\nqm destroy 106 --purge\n```",
    ):
        hits = find_guess_before_look(guess)
        assert hits, guess
        assert hits[0]["command"].startswith("qm ")


def test_find_guess_before_look_passes_when_it_looks_first():
    from app.modules.assist_guide import find_guess_before_look
    # the turn that would have ENDED the cycle
    assert find_guess_before_look(
        "## Do this next\n```bash\nqm config 106\n```\nthen paste the output.") == []
    # look, then change, in one draft
    assert find_guess_before_look(
        "```bash\nqm config 106 | grep -E 'boot|ide2'\n```\n"
        "```bash\nqm set 106 --boot order=scsi0\n```") == []


def test_find_guess_before_look_ignores_prose_and_comments():
    """A prose answer ('click Cancel update and reboot') prescribes no command
    at all — there is nothing to look at first, and gating it would block the
    correct answer to the operator's actual Ubuntu-installer question."""
    from app.modules.assist_guide import find_guess_before_look
    assert find_guess_before_look("Click **Cancel update and reboot**.") == []
    assert find_guess_before_look("```bash\n# first, check the console\n```") == []


def test_guess_before_look_gate_is_streak_gated():
    """Below the escalation threshold a direct fix is usually right; a
    mandatory discovery step there would just add a round trip to every fix."""
    import inspect
    from app.modules import assist_guide
    src = inspect.getsource(assist_guide.generate_fix)
    # §17.2147 — called through the gate runner, still behind the streak threshold
    call = 'run_gate("look_before_change", find_guess_before_look, draft, default=[])'
    assert call in src
    after = src[src.index(call) + len(call):]
    assert after.lstrip().startswith("if failure_streak >= settings.assist_fix_streak_threshold else []")


# ── §17.908 — disowning a confirmed fact ─────────────────────────────────
#
# Live T23 turn 1377, in ONE message: "The previous command failed because it
# contained a placeholder (`ubuntu-22.04.3-live-server-amd64.iso`) instead of
# the actual filename … which does not exist" — and then it prescribed a command
# using that exact string. The facts ledger, written from the operator's own
# `pvesm list` output, recorded that ISO as present on local storage.

_ISO = "ubuntu-22.04.3-live-server-amd64.iso"
_ENV = {"facts": [
    "The following ISOs are available on local storage: "
    f"{_ISO} and ubuntu-26.04-live-server-amd64.iso.",
]}
_LIVE_1377 = (
    "## Diagnosis\nThe previous command failed because it contained a "
    f"placeholder (`{_ISO}`) instead of the actual filename. The computer tried "
    f"to find a file literally named `{_ISO}`, which does not exist."
)


def test_find_contradicted_facts_catches_the_live_disowned_iso():
    from app.modules.assist_guide import find_contradicted_facts
    hits = find_contradicted_facts(_LIVE_1377, _ENV)
    assert [h["value"] for h in hits] == [_ISO]


def test_contradiction_window_survives_dots_inside_the_value():
    """REGRESSION — the first cut scoped the claim to a SENTENCE via `[^.!?]*`.
    The values here are filenames full of dots, so the sentence regex stopped
    INSIDE `ubuntu-22.04.3-...` and matched nothing on the real turn. A
    character window around the claim word has no such boundary problem."""
    from app.modules.assist_guide import find_contradicted_facts
    assert find_contradicted_facts(_LIVE_1377, _ENV)


def test_find_contradicted_facts_silent_when_the_value_is_genuinely_unknown():
    """Saying an UNCONFIRMED value does not exist is correct and common."""
    from app.modules.assist_guide import find_contradicted_facts
    assert find_contradicted_facts(
        "The file `totally-made-up.iso` does not exist.", _ENV) == []


def test_find_contradicted_facts_needs_both_a_claim_and_a_known_value():
    from app.modules.assist_guide import find_contradicted_facts
    # known value, no fake-claim wording
    assert find_contradicted_facts(f"Attach `{_ISO}` to the VM.", _ENV) == []
    # claim wording, no facts at all
    assert find_contradicted_facts(_LIVE_1377, {"facts": []}) == []
    assert find_contradicted_facts(_LIVE_1377, None) == []


# ── §17.916 — "already tried" must mean the OPERATOR RAN IT ──────────────
#
# §17.906 read PRESCRIPTIONS only, so a command the operator never executed
# counted as an exhausted remedy: it blocked legitimate re-prescription and
# stapled a false "repeats something already tried" banner above fixes whose
# content was correct. Proven live — driving /fix to verify §17.914 wrote
# prescriptions the operator never saw, and the next fix was flagged for them.


async def test_prescriptions_the_operator_never_ran_are_not_repeats():
    db = mock_session()
    rows = MagicMock()
    rows.mappings.return_value.all.return_value = [
        _turn(1, "assistant", "```bash\nqm set 106 --boot order=scsi0\n```"),
        # the operator replies, but never runs it and reports no shell error
        _turn(2, "operator", "I will try that later, but first — what does scsi0 mean?"),
    ]
    db.execute = AsyncMock(return_value=rows)
    streak, cmds = await _fix_failure_streak(session_id="s", node_key="T1", db=db)
    assert streak == 1          # the fix still counts toward escalation
    assert cmds == ""           # but nothing was TRIED


async def test_an_echoed_command_counts_as_tried():
    """The live shape: the operator pastes `root@pve:~# <cmd>` with its output."""
    db = mock_session()
    rows = MagicMock()
    rows.mappings.return_value.all.return_value = [
        _turn(1, "assistant", "```bash\nqm destroy 106 --purge\n```"),
        _turn(2, "operator", "root@pve:~# qm destroy 106 --purge\n  Logical volume removed."),
    ]
    db.execute = AsyncMock(return_value=rows)
    _s, cmds = await _fix_failure_streak(session_id="s", node_key="T1", db=db)
    assert "qm destroy 106 --purge" in cmds


async def test_a_shell_error_next_turn_counts_as_tried_without_an_echo():
    """Operators often paste only the OUTPUT. A shell error in the turn
    immediately after a prescription is proof they ran it."""
    db = mock_session()
    rows = MagicMock()
    rows.mappings.return_value.all.return_value = [
        _turn(1, "assistant", "```bash\nqm set 106 --boot order=ide2\n```"),
        _turn(2, "operator", "-bash: qm: invalid bootorder: device 'ide2' does not exist"),
    ]
    db.execute = AsyncMock(return_value=rows)
    _s, cmds = await _fix_failure_streak(session_id="s", node_key="T1", db=db)
    assert "qm set 106 --boot order=ide2" in cmds


async def test_a_vague_complaint_is_not_proof_of_execution():
    """Only a SHELL error counts for the no-echo path — 'it didn't work' is not
    evidence that any particular command was run."""
    db = mock_session()
    rows = MagicMock()
    rows.mappings.return_value.all.return_value = [
        _turn(1, "assistant", "```bash\nqm set 106 --boot order=ide2\n```"),
        _turn(2, "operator", "that didn't seem to help much"),
    ]
    db.execute = AsyncMock(return_value=rows)
    _s, cmds = await _fix_failure_streak(session_id="s", node_key="T1", db=db)
    assert cmds == ""


async def test_a_prescription_with_no_later_operator_turn_is_not_tried():
    """The last fix in a session has not been acted on yet."""
    db = mock_session()
    rows = MagicMock()
    rows.mappings.return_value.all.return_value = [
        _turn(1, "operator", "root@pve:~# qm start 106"),
        _turn(2, "assistant", "```bash\nqm set 106 --boot order=scsi0\n```"),
    ]
    db.execute = AsyncMock(return_value=rows)
    _s, cmds = await _fix_failure_streak(session_id="s", node_key="T1", db=db)
    assert cmds == ""


async def test_still_broken_retires_a_prescription_even_if_unrun():
    """§17.917 — §17.916 correctly stopped counting un-run commands as tried,
    and thereby licensed a repeat: live turn 1446 "You still have not fixed the
    ubuntu server install and it getting hung up on the install" → turn 1447
    re-issued the same commands. Whether or not the operator ran it, they have
    said it did not resolve the step."""
    db = mock_session()
    rows = MagicMock()
    rows.mappings.return_value.all.return_value = [
        _turn(1, "assistant", "```bash\nqm set 106 --boot order=scsi0\n```"),
        _turn(2, "operator",
              "You still have not fixed the ubuntu server install and it "
              "getting hung up on the install"),
    ]
    db.execute = AsyncMock(return_value=rows)
    _s, cmds = await _fix_failure_streak(session_id="s", node_key="ADD5", db=db)
    assert "qm set 106 --boot order=scsi0" in cmds


async def test_a_neutral_reply_still_does_not_retire_a_prescription():
    """The §17.916 contract must survive: only a PERSISTENCE assertion counts,
    not any reply."""
    db = mock_session()
    rows = MagicMock()
    rows.mappings.return_value.all.return_value = [
        _turn(1, "assistant", "```bash\nqm set 106 --boot order=scsi0\n```"),
        _turn(2, "operator", "ok, what does scsi0 mean?"),
    ]
    db.execute = AsyncMock(return_value=rows)
    _s, cmds = await _fix_failure_streak(session_id="s", node_key="ADD5", db=db)
    assert cmds == ""
