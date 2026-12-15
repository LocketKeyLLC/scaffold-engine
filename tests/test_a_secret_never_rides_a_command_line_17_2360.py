"""§17.2360–§17.2362 — the secret-in-a-command-line gates (review 2026-12-12: runs2-2, runs-4, runs2-7).

§17.2360: `pct exec N -- curl -H "X-Api-Key: $KEY"` (no `sh -c`) put the held key into pct exec's argv and seven of
the engine's own capability checks emitted that shape; the gate saw only `sh -c` and only `commands`.
§17.2361: a secret typed at approval is `<NAME>` in the frame and `$NAME` only after resolve_run's rewrite; the
gates now run again on the final text (one shared set).
§17.2362: the known-machine gate read only command lines and IPv4 literals; it now reads the written files and
ssh-family login targets that are names.
"""
from __future__ import annotations

import inspect

from app.modules import supervised_runs as sr

POLICY = {"allow": ["ANY"], "secrets": ["SONARR_API_KEY", "MASS_PASSWORD"], "held": []}


def test_a_plain_guest_exec_with_a_host_expanded_secret_is_refused():
    lines = ['pct exec 104 -- curl -s -H "X-Api-Key: $SONARR_API_KEY" http://127.0.0.1:8989/api/v3/series',
             "pct exec 104 -- sh -c 'curl -s -H \"X-Api-Key: $SONARR_API_KEY\" http://127.0.0.1:8989/'",  # guest-side
             'pct exec 104 -- curl -s -H @- http://127.0.0.1:8989/api/v3/series <<< "X-Api-Key: $SONARR_API_KEY"',
             'qm guest exec 106 -- env P="$MASS_PASSWORD" true']
    got = [sr.secret_in_a_guest_exec_command_line([ln], POLICY) for ln in lines]
    assert [bool(g) for g in got] == [True, False, False, True]


def test_every_capability_check_passes_the_gate_it_used_to_fail():
    """The engine's own checks: each `check = (f'pct exec {gid} -- curl …` builder carries the key on stdin."""
    src = inspect.getsource(sr)
    assert 'X-Api-Key: $' not in "".join(ln for ln in src.splitlines()
                                         if ln.strip().startswith(("check = (f'pct exec", "f'-w", "f'\"http"))
                                         and "<<<" not in ln)
    for app, gid in (("sonarr", "104"), ("radarr", "103")):
        line = (f'pct exec {gid} -- curl -s --fail-with-body -o /dev/null -w "{app} library HTTP %{{http_code}}" '
                f'-H @- "http://127.0.0.1:8989/api/v3/series" <<< "X-Api-Key: ${app.upper()}_API_KEY"')
        assert sr.secret_in_a_guest_exec_command_line([line], {"secrets": [f"{app.upper()}_API_KEY"]}) == []


def test_the_gate_reads_the_checks_too():
    bad = 'pct exec 104 -- curl -s -H "X-Api-Key: $SONARR_API_KEY" http://127.0.0.1:8989/api/v3/queue'
    assert sr.secret_command_line_refusals(["true"], [bad], [], POLICY, targets=False)
    assert sr.secret_command_line_refusals(["true"], ["pct exec 104 -- true"], [], POLICY, targets=False) == []


def test_a_secret_typed_at_approval_is_judged_after_the_rewrite():
    drafted = 'pct exec 101 -- sh -c "curl -s -d password=<JELLYFIN_ADMIN_PASSWORD> http://127.0.0.1:8096/x"'
    # the frame's shape: a placeholder no `$NAME` gate matches
    assert sr.secret_in_a_guest_exec_command_line([drafted], {"secrets": []}) == []
    final, problem = sr.secret_ref_rewrite(drafted, "JELLYFIN_ADMIN_PASSWORD")
    assert not problem and "$JELLYFIN_ADMIN_PASSWORD" in final
    pol = {"secrets": [], "held": ["JELLYFIN_ADMIN_PASSWORD"]}
    assert sr.secret_command_line_refusals([final], [], [], pol, targets=False)
    # and resolve_run runs that set after the rewrite, with the typed names held
    rr = inspect.getsource(sr.resolve_run)
    assert rr.index("secret_ref_rewrite(c, name)") < rr.index("secret_command_line_refusals(") \
        < rr.index("_files = [{")
    assert '[i["name"] for i in secrets_asked]' in rr


ENV = {"system_state": {"101": {"kind": "ct", "attrs": {"hostname": "media", "ip": "10.20.30.41"}}},
       "facts": {"host": "10.20.30.2"}}


def test_a_secret_in_a_written_script_to_an_unknown_machine_is_refused():
    script = {"path": "/tmp/login.sh", "content": (
        'IP=10.20.30.99\n'
        'SSHPASS="$MASS_PASSWORD" sshpass -e ssh -o StrictHostKeyChecking=no "root@$IP" true\n')}
    out = sr.a_secret_sent_to_an_unconfirmed_machine(['MASS_PASSWORD="$MASS_PASSWORD" bash /tmp/login.sh'],
                                                     POLICY, ENV, files=[script])
    assert len(out) == 1 and "10.20.30.99" in out[0]["why"] and out[0]["command"].startswith("/tmp/login.sh: ")


def test_a_hostname_login_target_must_be_a_known_machine():
    base = 'SSHPASS="$MASS_PASSWORD" sshpass -e ssh admin@{h} true'
    assert sr.a_secret_sent_to_an_unconfirmed_machine([base.format(h="laptop3")], POLICY, ENV)
    assert sr.a_secret_sent_to_an_unconfirmed_machine([base.format(h="media")], POLICY, ENV) == []
    assert sr.a_secret_sent_to_an_unconfirmed_machine([base.format(h="10.20.30.41")], POLICY, ENV) == []
    # §17.2893 — a target in a variable nothing resolves is no longer waved through as "run-time": it is refused
    out = sr.a_secret_sent_to_an_unconfirmed_machine(
        ['ssh -o BatchMode=yes "$USER_NAME@$IP" "sudo -S true" <<< "$MASS_PASSWORD"'], POLICY, ENV)
    assert len(out) == 1 and sr.UNRESOLVED_LOGIN_TARGET in out[0]["why"]


def test_a_placeholder_secret_to_an_unknown_address_is_refused_at_frame_time():
    out = sr.a_secret_sent_to_an_unconfirmed_machine(
        ["sshpass -p <LAPTOP_PASSWORD> ssh root@10.20.30.77 true"], {"secrets": []}, ENV)
    assert out and "10.20.30.77" in out[0]["why"]
