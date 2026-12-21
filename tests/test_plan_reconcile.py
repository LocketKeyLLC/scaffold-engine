"""§17.1043 — plan reconciliation, fix-confirmed trigger (app/modules/plan_reconcile.py).

The homelab session's shape: the operator pasted a failure carrying the wrong
path, the fix reply named the right one, the operator's next paste showed it
working and the step was committed — and every later step still carried the
old path. These pin the deterministic correction rules, the pending-only
application, the operator-facing note, and the wiring into the commit path.
"""
from __future__ import annotations

import pathlib

import pytest

import app.modules.execution_agent  # noqa: F401 — load-bearing (real app.database)
from app.modules import plan_reconcile as pr

pytestmark = pytest.mark.asyncio

FAILING = ["root@pve:~# pct exec 111 -- bash -c 'cd /opt//opt/control-panel && node server.js'\n"
           "bash: line 1: cd: /opt//opt/control-panel: No such file or directory"]
FIX = ["## Diagnosis\nThe path is doubled. The backend lives in `/opt/control-panel-backend`.\n"
       "```bash\npct exec 111 -- bash -c 'cd /opt/control-panel-backend && nohup node server.js &'\n```"]
CLOSING = ("root@pve:~# pct exec 111 -- ss -tlnp | grep 3001\n"
           "LISTEN 0 511 0.0.0.0:3001 users:((\"node\",pid=812))\n"
           "cd /opt/control-panel-backend worked")


def test_values_in_sees_paths_including_the_doubled_separator():
    kinds = {(v["kind"], v["value"]) for v in pr.values_in(FAILING[0])}
    assert ("path", "/opt//opt/control-panel") in kinds


def test_the_live_case_yields_one_path_correction():
    corr, declined = pr.derive_corrections(
        failing_pastes=FAILING, fix_replies=FIX, closing_paste=CLOSING,
        plan_text="Later step: cd /opt//opt/control-panel and restart")
    assert corr == [{"kind": "path", "old": "/opt//opt/control-panel", "new": "/opt/control-panel-backend"}]
    assert declined == []


def test_a_new_value_the_operator_never_confirmed_is_not_applied():
    corr, _ = pr.derive_corrections(failing_pastes=FAILING, fix_replies=FIX,
                                    closing_paste="ok done", plan_text="")
    assert corr == []


def test_an_old_value_still_present_in_the_closing_paste_is_not_superseded():
    corr, _ = pr.derive_corrections(
        failing_pastes=FAILING, fix_replies=FIX,
        closing_paste=CLOSING + "\nstill also using /opt//opt/control-panel for logs", plan_text="")
    assert corr == []


def test_two_candidates_of_one_kind_are_declined_not_guessed():
    fix = ["Use port 3001 or, if busy, port 3002."]
    corr, declined = pr.derive_corrections(
        failing_pastes=["curl: (7) Failed to connect to 127.0.0.1 port 8080"], fix_replies=fix,
        closing_paste="listening on port 3001 and port 3002", plan_text="")
    assert corr == [] and declined and declined[0]["kind"] == "port"


def test_a_port_correction_from_the_ledger_fact_counts_as_confirmed():
    corr, _ = pr.derive_corrections(
        failing_pastes=["connect to 127.0.0.1 port 8080: refused"], fix_replies=["Bind to port 3001 instead."],
        closing_paste="ok", plan_text="", confirmed_facts="control panel listens on port 3001")
    assert corr == [{"kind": "port", "old": "8080", "new": "3001"}]


def test_parent_directories_do_not_count_as_separate_path_candidates():
    """Live (scratch session f745ee6a): the fix named `/etc/nginx/conf.d/x.conf`
    and the operator listed `/etc/nginx/`; the parent directory must not make
    the pair ambiguous."""
    failing = ["ls: cannot access '/etc/nginx/sites-available/': No such file\nroot@u:~# ls /etc/nginx/\nconf.d nginx.conf"]
    fix = ["Create it at `/etc/nginx/conf.d/status.hamlet-labs.net.conf` (the include is /etc/nginx/conf.d/*.conf)."]
    closing = "root@u:~# ls -l /etc/nginx/conf.d/status.hamlet-labs.net.conf\n-rw-r--r-- 1 root root 210 status.hamlet-labs.net.conf\nOK"
    corr, declined = pr.derive_corrections(failing_pastes=failing, fix_replies=fix, closing_paste=closing,
                                           plan_text="Create /etc/nginx/sites-available/status.hamlet-labs.net")
    assert declined == []
    assert corr == [{"kind": "path", "old": "/etc/nginx/sites-available",
                     "new": "/etc/nginx/conf.d/status.hamlet-labs.net.conf"}]


def test_plan_changes_touch_pending_nodes_only_and_flag_stale_walkthroughs():
    corr = [{"kind": "path", "old": "/opt//opt/control-panel", "new": "/opt/control-panel-backend"}]
    nodes = [
        {"node_key": "T36", "status": "done", "prompt_template": "cd /opt//opt/control-panel (done)"},
        {"node_key": "T37", "status": "done", "prompt_template": "the step just committed"},
        {"node_key": "T38", "status": "pending", "prompt_template": "Restart from /opt//opt/control-panel"},
        {"node_key": "T39", "status": "pending", "prompt_template": "Document the build"},
    ]
    steps = [
        {"node_key": "T38", "status": "pending", "guidance": "cd /opt//opt/control-panel && …"},
        {"node_key": "T39", "status": "pending", "guidance": None},
        {"node_key": "T36", "status": "committed", "guidance": "cd /opt//opt/control-panel"},
    ]
    out = pr.plan_changes(nodes, steps, corr, source_node_key="T37")
    assert [u["node_key"] for u in out["node_updates"]] == ["T38"]
    t38 = out["node_updates"][0]["prompt_template"]
    assert t38.startswith("Restart from /opt/control-panel-backend") and pr.PROVENANCE_PREFIX + " step T37" in t38
    assert out["guidance_resets"] == ["T38"]


def test_plan_changes_are_idempotent_and_do_not_match_inside_longer_values():
    corr = [{"kind": "ip", "old": "192.168.50.2", "new": "192.168.50.25"}]
    nodes = [{"node_key": "T5", "status": "pending", "prompt_template": "curl 192.168.50.25 and 192.168.50.2"}]
    out = pr.plan_changes(nodes, [], corr, source_node_key="T4")
    assert out["node_updates"][0]["prompt_template"].startswith("curl 192.168.50.25 and 192.168.50.25")
    again = pr.plan_changes([{"node_key": "T5", "status": "pending",
                              "prompt_template": out["node_updates"][0]["prompt_template"]}], [], corr,
                            source_node_key="T4")
    assert again["node_updates"] == []


def test_render_note_names_the_change_the_steps_and_the_rewrites():
    note = pr.render_note({
        "source_node_key": "T37",
        "node_updates": [{"node_key": "T38", "corrections": [
            {"kind": "path", "old": "/opt//opt/control-panel", "new": "/opt/control-panel-backend"}]}],
        "guidance_resets": ["T38"],
    })
    assert note.startswith("🔁 **Plan updated after step T37**")
    assert "`/opt//opt/control-panel` → `/opt/control-panel-backend` (path) in T38" in note
    assert "walkthrough for T38 will be rewritten" in note
    assert pr.render_note({}) == "" and pr.render_note({"node_updates": [], "guidance_resets": []}) == ""


async def test_the_trigger_is_off_by_valve_and_silent_without_a_fix(monkeypatch):
    monkeypatch.setattr(pr.settings, "plan_reconcile_enabled", False)
    assert await pr.reconcile_after_commit(db=None, session_id="s", job_id="j", node_key="T1", evidence="x") is None
    monkeypatch.setattr(pr.settings, "plan_reconcile_enabled", True)

    async def no_fix(**kw):
        return None
    monkeypatch.setattr(pr, "_fix_context", no_fix)
    assert await pr.reconcile_after_commit(db=None, session_id="s", job_id="j", node_key="T1", evidence="x") is None


def test_the_commit_path_and_both_surfaces_are_wired():
    root = pathlib.Path(__file__).resolve().parents[1]
    agent = (root / "app/modules/assist_agent.py").read_text()
    body = agent[agent.index("async def submit_step("):agent.index("async def _maybe_replan(")]
    assert "reconcile_after_commit(" in body and '"reconciliation": reconciliation' in body
    assert body.index("# Detect session completion.") < body.index("reconcile_after_commit(")  # runs last
    turn = (root / "app/modules/assist_turn.py").read_text()
    assert turn.count("_reconciliation_note(session_id") >= 2 and '"kind": "note"' in turn
    router = (root / "app/routers/assist.py").read_text()
    assert "reconciliation_note" in router
    spa = (root / "app/ui/static/views/assist.js").read_text()
    assert "res.reconciliation_note" in spa


def test_every_nullable_bound_parameter_in_the_module_is_cast():
    """Live (scratch session f745ee6a): `(:since IS NULL OR created_at >= :since)`
    raised AmbiguousParameterError under asyncpg and the trigger silently did
    nothing on a real commit. Every `:since` / `:e` must be CAST."""
    src = (pathlib.Path(__file__).resolve().parents[1] / "app/modules/plan_reconcile.py").read_text()
    import re as _re
    bare = [m.group(0) for m in _re.finditer(r"(?<!CAST\()(?<!\w):(since|e)\b", src)]
    assert bare == [], bare


# ---- §17.1044 — the decision trigger --------------------------------------

NOTES = ("Options: (1) certbot --nginx (auto plugin) — fastest, but the plugin rewrites the server block; "
         "(2) certbot certonly --webroot — leaves Nginx config untouched, needs a webroot path; "
         "(3) DNS-01 with a Cloudflare token — no port 80 needed. Suggested: (2).")


def test_options_are_parsed_with_labels():
    opts = pr.parse_options(NOTES)
    assert [o["n"] for o in opts] == [1, 2, 3]
    assert opts[0]["label"].startswith("certbot --nginx") and opts[1]["label"].startswith("certbot certonly --webroot")
    assert pr.parse_options("no options here") == [] and pr.parse_options("(1) only one") == []


def test_the_trailing_suggestion_is_not_part_of_the_last_option():
    """Live (T5 of scratch job 9cbfa37d): "… (2) DNS-01 validation: … Suggested:
    certbot --nginx (HTTP-01). Record the operator's choice." made `certbot` and
    `--nginx` look shared, so option 1 had no distinctive terms."""
    notes = ("OPERATOR DECISION — options: (1) certbot --nginx (HTTP-01): Port 80 is reachable; tradeoff: no wildcard. "
             "(2) DNS-01 validation: Port 80 blocked; tradeoff: more setup than HTTP-01. "
             "Suggested: certbot --nginx (HTTP-01). Record the operator's choice.")
    opts = pr.parse_options(notes)
    assert [o["label"] for o in opts] == ["certbot --nginx (HTTP-01)", "DNS-01 validation"]
    assert "certbot" not in opts[1]["text"]
    assert {"certbot", "--nginx"} <= pr.option_terms(opts[0], [opts[1]])


def test_a_value_that_was_part_of_the_failure_is_never_a_new_value():
    """Live (session e7fcafb0): the fix reply named the MISSING directory and a
    ledger fact repeated it, so `/etc/nginx/sites-available` became a second
    'new' path candidate and the real pair was declined."""
    failing = ["ls: cannot access '/etc/nginx/sites-available/': No such file or directory"]
    fix = ["There is no /etc/nginx/sites-available here; create /etc/nginx/conf.d/status.hamlet-labs.net.conf instead."]
    corr, declined = pr.derive_corrections(
        failing_pastes=failing, fix_replies=fix,
        closing_paste="root@u:~# ls /etc/nginx/conf.d/status.hamlet-labs.net.conf\n/etc/nginx/conf.d/status.hamlet-labs.net.conf",
        plan_text="Create /etc/nginx/sites-available/x", confirmed_facts="this host has no /etc/nginx/sites-available directory")
    assert declined == [] and corr == [{"kind": "path", "old": "/etc/nginx/sites-available",
                                        "new": "/etc/nginx/conf.d/status.hamlet-labs.net.conf"}]


def test_numbered_lines_are_parsed_too():
    opts = pr.parse_options("Choose:\n1. Caddy — automatic HTTPS\n2. Nginx — manual certbot\n")
    assert [(o["n"], o["label"]) for o in opts] == [(1, "Caddy"), (2, "Nginx")]


def test_the_choice_is_read_from_a_number_or_from_distinctive_terms():
    opts = pr.parse_options(NOTES)
    assert pr.choose(opts, "Decision: option 2 — certonly with the webroot at /var/www/html.")["n"] == 2
    assert pr.choose(opts, "We will use the DNS-01 challenge with the Cloudflare token.")["n"] == 3
    assert pr.choose(opts, "Decision: go ahead.") is None


def test_decision_changes_add_the_directive_downstream_and_flag_rejected_option_steps():
    opts = pr.parse_options(NOTES)
    chosen, rejected = opts[1], [opts[0], opts[2]]
    nodes = [
        {"node_key": "T2", "status": "done", "prompt_template": NOTES},
        {"node_key": "T5", "status": "pending", "prompt_template": "Write the HTTP block with the webroot location."},
        {"node_key": "T8", "status": "pending", "prompt_template": "Run certbot --nginx -d status.example.net so the plugin rewrites the server block."},
        {"node_key": "T14", "status": "pending", "prompt_template": "Configure monitors in the UI."},
        {"node_key": "T3", "status": "done", "prompt_template": "certbot --nginx was considered"},
    ]
    steps = [{"node_key": "T8", "status": "pending", "guidance": "sudo certbot --nginx -d … the plugin rewrites"},
             {"node_key": "T5", "status": "pending", "guidance": "tee the server block"}]
    out = pr.decision_changes(nodes, steps, source_node_key="T2", downstream={"T5", "T8"},
                              chosen=chosen, rejected=rejected)
    keys = {u["node_key"]: u for u in out["node_updates"]}
    assert set(keys) == {"T5", "T8"}
    assert keys["T8"]["reason"] == "names a rejected option" and keys["T5"]["reason"] == "depends on the decision"
    assert keys["T5"]["prompt_template"].endswith("do not apply as written.")
    assert "chosen (2) certbot certonly --webroot" in keys["T5"]["prompt_template"]
    assert out["guidance_resets"] == ["T8"]
    # idempotent: a node already carrying the directive is not updated again
    again = pr.decision_changes([dict(nodes[1], prompt_template=keys["T5"]["prompt_template"])], [],
                                source_node_key="T2", downstream={"T5"}, chosen=chosen, rejected=rejected)
    assert again["node_updates"] == []


def test_render_note_for_a_decision_names_choice_flags_and_the_proposal():
    note = pr.render_note({"trigger": "decision", "source_node_key": "T2",
                           "chosen": {"n": 2, "label": "certbot certonly --webroot"},
                           "node_updates": [{"node_key": "T5", "reason": "depends on the decision"},
                                            {"node_key": "T8", "reason": "names a rejected option"}],
                           "guidance_resets": ["T8"], "replan_proposal": {"proposals": [{}]}})
    assert note.startswith("🔁 **Decision at step T2 applied to the plan** — chosen (2) certbot certonly --webroot.")
    assert "T5, T8" in note and "T8 were written for an option you did not choose" in note
    assert "walkthrough for T8 will be rewritten" in note and "plan-change proposal" in note


def test_a_decision_commit_is_dispatched_by_node_type_and_the_turn_loop_forwards_the_proposal():
    root = pathlib.Path(__file__).resolve().parents[1]
    src = (root / "app/modules/plan_reconcile.py").read_text()
    body = src[src.index("async def reconcile_after_commit("):]
    assert 'node_type") or "").strip().lower() == "decision"' in body and "_decision_trigger(" in body
    assert body.index("_decision_trigger(") < body.index("_fix_context(")
    assert "assess_note_impact(" in src  # structural impact goes through surface-and-ask, never applied silently
    turn = (root / "app/modules/assist_turn.py").read_text()
    assert 'rec.get("replan_proposal")' in turn and "ASSIST_REPLAN_PROPOSAL, {\"proposal\": rec[\"replan_proposal\"]}" in turn


# ---- §17.1045 — the note trigger --------------------------------------------

PLAN = "T7: docker run -p 127.0.0.1:3001:3001 … T9: proxy_pass http://127.0.0.1:3001 … T14: mount /srv/old-data"


@pytest.mark.parametrize("note,expected", [
    ("Uptime Kuma will listen on port 3002 instead of 3001", ("port", "3001", "3002")),
    ("port 3001 → 3002 on this box", ("port", "3001", "3002")),
    ("I changed the data dir from /srv/old-data to /srv/kuma-data", ("path", "/srv/old-data", "/srv/kuma-data")),
    ("use port 3002, not 3001", ("port", "3001", "3002")),
    ("port 3001 is now 3002", ("port", "3001", "3002")),
])
def test_a_note_states_its_own_correction(note, expected):
    corr, declined = pr.note_corrections(note, PLAN)
    assert declined == [] and corr == [{"kind": expected[0], "old": expected[1], "new": expected[2]}]


def test_a_lone_value_or_an_old_value_the_plan_never_had_is_not_a_correction():
    assert pr.note_corrections("my NAS is 10.20.0.40", PLAN) == ([], [])
    assert pr.note_corrections("port 8080 instead of 8081", PLAN) == ([], [])  # 8081 not in the plan
    assert pr.note_corrections("open port 3001 to 3010 in the firewall", PLAN) == ([], [])  # "X to Y" without "from"


def test_two_pairs_of_one_kind_in_a_note_are_declined():
    corr, declined = pr.note_corrections("port 3002 instead of 3001, and 9001 instead of 3001", PLAN)
    assert corr == [] and declined and declined[0]["kind"] == "port"


def test_plan_changes_carry_the_note_label_and_render_note_says_from_your_note():
    corr = [{"kind": "port", "old": "3001", "new": "3002"}]
    nodes = [{"node_key": "T9", "status": "pending", "prompt_template": "proxy_pass http://127.0.0.1:3001"}]
    out = pr.plan_changes(nodes, [], corr, source_node_key="T7", source_label="your note (T7)")
    assert "🔁 Updated after your note (T7): `3001` → `3002` (port)." in out["node_updates"][0]["prompt_template"]
    out.update({"trigger": "note", "source_node_key": "T7"})
    note = pr.render_note(out)
    assert note.startswith("🔁 **Plan updated from your note**") and "`3001` → `3002` (port) in T9" in note


async def test_the_note_trigger_is_valve_gated(monkeypatch):
    monkeypatch.setattr(pr.settings, "plan_reconcile_enabled", False)
    assert await pr.reconcile_after_note(db=None, session_id="s", job_id="j", note_text="3002 instead of 3001",
                                         note_kind="note", node_key="T7") is None


def test_the_note_endpoint_and_turn_loop_are_wired():
    root = pathlib.Path(__file__).resolve().parents[1]
    router = (root / "app/routers/assist.py").read_text()
    body = router[router.index("async def assist_note("):router.index("async def assist_add_step(")]
    assert "reconcile_after_note(" in body and 'out["reconciliation_note"] = render_note(rec)' in body
    assert body.index("assess_note_impact(") < body.index("reconcile_after_note(")
    turn = (root / "app/modules/assist_turn.py").read_text()
    note_fn = turn[turn.index("async def _note("):turn.index("async def _surface(")]
    assert "_reconciliation_note(session_id, nk, res, db)" in note_fn


def test_a_port_correction_keeps_the_container_side_of_a_docker_mapping():
    corr = [{"kind": "port", "old": "3001", "new": "3002"}]
    nodes = [{"node_key": "T3", "status": "pending",
              "prompt_template": "docker run -p 127.0.0.1:3001:3001 … then curl http://127.0.0.1:3001 and proxy_pass to 127.0.0.1:3001"}]
    out = pr.plan_changes(nodes, [], corr, source_node_key="T2")
    body = out["node_updates"][0]["prompt_template"].split("\n\n🔁")[0]
    assert "-p 127.0.0.1:3002:3001" in body
    assert "curl http://127.0.0.1:3002" in body and "proxy_pass to 127.0.0.1:3002" in body


# ---- §17.1046 — the substitution trigger ------------------------------------

def test_a_re_pinned_key_is_a_correction_and_a_new_key_is_not():
    corr, new_keys = pr.substitution_corrections(
        {"SERVER_IP": "10.20.0.5", "DOMAIN": "status.hamlet-labs.net", "PORT": "3001"},
        {"SERVER_IP": "10.20.0.50", "DOMAIN": "status.hamlet-labs.net", "PORT": "3001", "NAS_HOST": "nas01", "EMPTY": ""})
    assert corr == [{"kind": "ip", "old": "10.20.0.5", "new": "10.20.0.50", "key": "SERVER_IP"}]
    assert new_keys == ["NAS_HOST"]


def test_a_non_value_shaped_pin_gets_the_generic_kind_and_rewrites_word_bounded():
    corr, _ = pr.substitution_corrections({"HOSTNAME": "pve-old"}, {"HOSTNAME": "pve-new"})
    assert corr == [{"kind": "value", "old": "pve-old", "new": "pve-new", "key": "HOSTNAME"}]
    nodes = [{"node_key": "T4", "status": "pending", "prompt_template": "ssh root@pve-old; not pve-older"}]
    out = pr.plan_changes(nodes, [], corr, source_node_key="env", source_label="your environment pin")
    body = out["node_updates"][0]["prompt_template"]
    assert body.startswith("ssh root@pve-new; not pve-older") and "🔁 Updated after your environment pin:" in body


def test_a_new_pin_resets_walkthroughs_that_still_show_the_bare_placeholder():
    steps = [{"node_key": "T4", "status": "pending", "guidance": "ssh root@<SERVER_IP>"},
             {"node_key": "T5", "status": "pending", "guidance": "already 10.20.0.5"},
             {"node_key": "T3", "status": "committed", "guidance": "ssh root@<SERVER_IP>"}]
    assert pr.placeholder_resets(steps, ["SERVER_IP"]) == ["T4"]


def test_render_note_for_a_substitution():
    note = pr.render_note({"trigger": "substitution", "source_node_key": "env",
                           "node_updates": [{"node_key": "T4", "corrections": [
                               {"kind": "ip", "old": "10.20.0.5", "new": "10.20.0.50", "key": "SERVER_IP"}]}],
                           "guidance_resets": ["T4"]})
    assert note.startswith("🔁 **Plan updated from your environment pin**") and "`10.20.0.5` → `10.20.0.50` (ip) in T4" in note


async def test_the_substitution_trigger_is_valve_gated_and_silent_on_no_change(monkeypatch):
    monkeypatch.setattr(pr.settings, "plan_reconcile_enabled", False)
    assert await pr.reconcile_after_substitution(db=None, session_id="s", job_id="j",
                                                 old_subs={"A": "1"}, new_subs={"A": "2"}) is None
    monkeypatch.setattr(pr.settings, "plan_reconcile_enabled", True)
    assert await pr.reconcile_after_substitution(db=None, session_id="s", job_id="j",
                                                 old_subs={"A": "1"}, new_subs={"A": "1"}) is None


def test_the_env_endpoint_turn_loop_and_spa_are_wired():
    root = pathlib.Path(__file__).resolve().parents[1]
    router = (root / "app/routers/assist.py").read_text()
    body = router[router.index("async def assist_set_env("):router.index("async def assist_get_env(")]
    assert "reconcile_after_substitution(" in body and 'out["reconciliation_note"] = render_note(rec)' in body
    assert body.index("get_environment(") < body.index("set_environment(")  # old pins read BEFORE the update
    turn = (root / "app/modules/assist_turn.py").read_text()
    assert "_reconciliation_note(session_id, nk, _env_res, db)" in turn
    spa = (root / "app/ui/static/views/assist.js").read_text()
    assert "res?.reconciliation_note" in spa


def test_a_bare_port_pin_is_a_port_so_the_mapping_rule_applies():
    """Live (scratch session 33356054): KUMA_HOST_PORT 3001→3002 came out as kind
    `value` and rewrote `-p 127.0.0.1:3001:3001` to `3002:3002`."""
    corr, _ = pr.substitution_corrections({"KUMA_HOST_PORT": "3001"}, {"KUMA_HOST_PORT": "3002"})
    assert corr[0]["kind"] == "port"
    nodes = [{"node_key": "T6", "status": "pending", "prompt_template": "docker run -p 127.0.0.1:3001:3001 x; curl http://127.0.0.1:3001"}]
    body = pr.plan_changes(nodes, [], corr, source_node_key="env")["node_updates"][0]["prompt_template"]
    assert "-p 127.0.0.1:3002:3001 x; curl http://127.0.0.1:3002" in body
    corr2, _ = pr.substitution_corrections({"GATEWAY": "8080"}, {"GATEWAY": "8081"})
    assert corr2[0]["kind"] == "port"


# ---- §17.1047 — the plan-view diff + revert ---------------------------------

def test_every_entry_records_before_and_after_per_node():
    nodes = [{"node_key": "T4", "status": "pending", "prompt_template": "curl 127.0.0.1:3001"}]
    ups = pr.plan_changes(nodes, [], [{"kind": "port", "old": "3001", "new": "3002"}], source_node_key="T2")["node_updates"]
    d = pr.node_diffs(nodes, ups)
    assert d[0]["node_key"] == "T4" and d[0]["before"] == "curl 127.0.0.1:3001" and d[0]["after"].startswith("curl 127.0.0.1:3002")
    src = pathlib.Path(__file__).resolve().parents[1] / "app/modules/plan_reconcile.py"
    assert src.read_text().count('"changes": node_diffs(nodes, changes["node_updates"])') == 4  # all four triggers


def test_revertable_needs_pending_and_unchanged_text_and_not_already_reverted():
    entry = {"changes": [{"node_key": "T4", "before": "a", "after": "b"}, {"node_key": "T5", "before": "c", "after": "d"},
                         {"node_key": "T6", "before": "e", "after": "f"}]}
    nodes = [{"node_key": "T4", "status": "pending", "prompt_template": "b"},
             {"node_key": "T5", "status": "done", "prompt_template": "d"},
             {"node_key": "T6", "status": "pending", "prompt_template": "f-edited"}]
    assert [c["node_key"] for c in pr.revertable(entry, nodes)] == ["T4"]
    assert pr.revertable({**entry, "reverted_at": "2026-09-13T00:00:00Z"}, nodes) == []


def test_the_ledger_has_an_endpoint_a_plan_panel_and_a_cli_view():
    root = pathlib.Path(__file__).resolve().parents[1]
    router = (root / "app/routers/jobs.py").read_text()
    assert '@router.get("/jobs/{job_id}/reconciliation"' in router
    assert '@router.post("/jobs/{job_id}/reconciliation/{index}/revert"' in router
    assert "_visible_job_or_404(job_id, db, principal)" in router  # owner-scoped like /jobs/{id}
    spa = (root / "app/ui/static/views/plan.js").read_text()
    assert "/reconciliation`" in spa and "Plan changes" in spa and "/revert`" in spa and "plan-change-before" in spa
    cli = (root / "cli/scaffold_cli/main.py").read_text()
    assert '@jobs.command("changes"' in cli and "/reconciliation" in cli and "revert" in cli


# ---- §17.1048 — model-proposed corrections ----------------------------------

NODES_MP = [
    {"node_key": "T6", "status": "pending", "prompt_template": "ln -s the site file into sites-enabled and nginx -t to validate syntax."},
    {"node_key": "T9", "status": "pending", "prompt_template": "Add a 443 server block to the existing site file."},
    {"node_key": "T3", "status": "done", "prompt_template": "ln -s the site file into sites-enabled"},
]
EVIDENCE = ("This host's server uses a conf.d include, so the file is enabled by its presence — no symlink is needed. "
            "root@u:~# nginx -t && echo OK\nOK")


def test_grounded_proposals_keep_only_verbatim_grounded_rewrites_on_pending_steps():
    raw = [
        {"node_key": "T6", "old_text": "ln -s the site file into sites-enabled", "new_text": "no symlink is needed — the conf.d include enables the file", "reason": "conf.d"},
        {"node_key": "T6", "old_text": "restart the whole box", "new_text": "reboot", "reason": "not in the step"},
        {"node_key": "T9", "old_text": "existing site file", "new_text": "use a brand-new dashboard product instead", "reason": "invented"},
        {"node_key": "T3", "old_text": "ln -s the site file into sites-enabled", "new_text": "no symlink is needed", "reason": "done step"},
        {"node_key": "T6", "old_text": "nginx -t to validate syntax", "new_text": "nginx -t to validate syntax", "reason": "no-op"},
    ]
    kept, dropped = pr.grounded_proposals(raw, NODES_MP, evidence_text=EVIDENCE)
    assert [k["node_key"] for k in kept] == ["T6"] and kept[0]["action"] == "rewrite"
    assert kept[0]["current_assumption"] == "ln -s the site file into sites-enabled"
    assert sorted(d["why"] for d in dropped) == sorted([
        "old_text not verbatim in the step", "new_text not grounded in the fix or the operator's output",
        "node not pending", "no replacement"])


def test_a_provenance_line_is_never_a_rewrite_target():
    nodes = [{"node_key": "T6", "status": "pending", "prompt_template": "do x\n\n🔁 Updated after step T5: `a` → `b` (path)."}]
    raw = [{"node_key": "T6", "old_text": "🔁 Updated after step T5: `a` → `b` (path).", "new_text": "gone"}]
    kept, dropped = pr.grounded_proposals(raw, nodes, evidence_text="gone")
    assert kept == [] and dropped[0]["why"] == "old_text is a provenance line"


def test_render_note_mentions_a_proposal_with_or_without_value_changes():
    only = pr.render_note({"trigger": "fix_confirmed", "source_node_key": "T5", "node_updates": [],
                           "guidance_resets": [], "replan_proposal": {"proposals": [{}]}})
    assert only.startswith("🔁 The fix at step T5 may change how later steps are worded")
    both = pr.render_note({"trigger": "fix_confirmed", "source_node_key": "T5",
                           "node_updates": [{"node_key": "T6", "corrections": [{"kind": "path", "old": "/a", "new": "/b"}]}],
                           "guidance_resets": [], "replan_proposal": {"proposals": [{}]}})
    assert "`/a` → `/b` (path) in T6" in both and "plan-change proposal" in both


def test_the_prompt_names_no_technology():
    """The domain-vocabulary gate scans this module; the opening must stay generic."""
    for word in ("nginx", "docker", "certbot", "proxmox", "ubuntu", "apt"):
        assert word not in pr._PROPOSE_OPENING.lower()


def test_proposals_are_staged_not_applied_and_confirm_goes_through_the_rewrite_path():
    root = pathlib.Path(__file__).resolve().parents[1]
    src = (root / "app/modules/plan_reconcile.py").read_text()
    stage = src[src.index("async def _stage_model_proposals("):src.index("async def _fix_context(")]
    assert "_stage_replan_proposal(" in stage and "UPDATE dag_nodes" not in stage
    replan = (root / "app/modules/assist_replan.py").read_text()
    assert 'p.get("action") == "rewrite"' in replan and "apply_rewrite_proposals(" in replan
    turn = (root / "app/modules/assist_turn.py").read_text()
    fn = turn[turn.index("async def _reconciliation_note("):turn.index("async def _claim_and_guide(")]
    assert fn.index('rec.get("replan_proposal")') < fn.index("if not note:")  # proposal even without a note
    spa = (root / "app/ui/static/views/assist.js").read_text()
    assert "rewrite: { icon:" in spa and "reworded" in spa


async def test_model_proposals_are_valve_gated(monkeypatch):
    monkeypatch.setattr(pr.settings, "plan_reconcile_model_proposals_enabled", False)
    assert await pr._stage_model_proposals(db=None, session_id="s", node_key="T1", nodes=[], ctx={"failing": [], "fixes": ["x"]},
                                           closing="y", confirmed_facts="") is None


def test_a_quoted_phrase_matches_the_step_modulo_whitespace_quotes_and_case():
    """Live (session e23e60d1): the model quoted the step's own command with
    different spacing/backticks and the proposal was dropped as 'not verbatim'."""
    step = "Starts from T5. Run ln -s /etc/nginx/sites-available/status.hamlet-labs.net /etc/nginx/sites-enabled/. Does NOT test or reload."
    assert pr.locate_phrase("run `ln -s /etc/nginx/sites-available/status.hamlet-labs.net  /etc/nginx/sites-enabled/`", step) \
        == "Run ln -s /etc/nginx/sites-available/status.hamlet-labs.net /etc/nginx/sites-enabled/"
    assert pr.locate_phrase("symlink the file into sites-enabled", step) is None
    raw = [{"node_key": "T6", "old_text": "run `ln -s /etc/nginx/sites-available/status.hamlet-labs.net /etc/nginx/sites-enabled/`",
            "new_text": "No symlink is needed: the conf.d include enables the file", "reason": "conf.d"}]
    kept, _ = pr.grounded_proposals(raw, [{"node_key": "T6", "status": "pending", "prompt_template": step}],
                                    evidence_text="this server uses conf.d; no symlink is needed")
    assert kept and kept[0]["current_assumption"].startswith("Run ln -s /etc/nginx/sites-available")


def test_fix_context_keeps_only_failure_shaped_pastes_when_any_exist():
    src = (pathlib.Path(__file__).resolve().parents[1] / "app/modules/plan_reconcile.py").read_text()
    body = src[src.index("async def _fix_context("):src.index("async def reconcile_after_commit(")]
    assert 'derive_need(t).kind == "error"' in body and "or before_fix" in body
