"""§17.2357 / §17.2358 — the service gates (review 2026-12-12, engine3-3 / engine3-4).

§17.2357: `with_constants` used a drafted constant as a regex REPLACEMENT (`"^\\d+ lines"` -> `bad escape \\d`), and
frame_run evaluated four service gates as one expression in one `except Exception: log`, so all four refusals were
dropped for that draft. The value is now text, and each gate fails closed on its own (`judge_each_gate`).

§17.2358: the port -> guest map kept the FIRST service per port, so a loopback port two guests both listen on was
rewritten into whichever guest came first.
"""
from __future__ import annotations

from unittest.mock import MagicMock

from app.modules import service_truth as st
from app.modules import supervised_runs as sr


def test_a_constant_with_regex_escapes_is_substituted_as_text():
    text = 'LOG_PATTERN="^\\d+ lines"\nBACK="\\1-\\g<0>"\ngrep -E "${LOG_PATTERN}" /var/log/x; echo $BACK'
    out = st.with_constants(text)
    assert 'grep -E "^\\d+ lines" /var/log/x; echo \\1-\\g<0>' in out


def test_one_gate_that_raises_refuses_and_the_others_still_judge():
    def boom(*_a):
        raise ValueError("cannot parse")
    got = sr.judge_each_gate((("first", lambda *a: [{"command": "c1", "why": "w1"}]), ("broken", boom),
                              ("third", lambda *a: [{"command": "c3", "why": "w3"}])), ["x"], [], [])
    assert [g["command"] for g in got] == ["c1", "", "c3"]
    assert "`broken` check could not judge this block" in got[1]["why"] and "§17.2357" in got[1]["why"]


def _svc(name, guest, ports, address=""):
    return st.ServiceTruth(guest=guest, unit=f"{name}.service", name=name, state="active", ports=tuple(ports),
                           address=address)


def test_a_frame_with_a_gate_that_raises_offers_no_run(monkeypatch):
    def boom(*_a):
        raise RuntimeError("gate defect")
    monkeypatch.setattr(st, "a_redirect_sudo_does_not_cover", boom)
    spec = MagicMock(); spec.name = "pve-runner"; spec.headers = {"X-Runner-Token": "t"}
    policy = {"allow": ["ANY"], "sudo": True, "helper": "23", "held": [], "held_logins": []}
    node = {"node_key": "T1", "title": "Read the radarr unit", "tool": "Shell", "prompt_template": "read it"}
    draft = "## Run this\n\n```bash\npct exec 103 -- systemctl status radarr\n```\n"
    frame = sr.frame_run(node, draft, spec, policy, services=[_svc("radarr", "103", ["7878"])])
    assert any("a_redirect_sudo_does_not_cover" in r["why"] for r in frame["refused"])
    assert "run" not in {o["id"] for o in frame["options"]}


def test_a_port_two_guests_listen_on_is_not_moved_into_either():
    a, b = _svc("qbittorrent-nox", "105", ["8080"]), _svc("panel", "111", ["8080", "3001"])
    for services in ([a, b], [b, a]):
        cmds, verify, notes = st.send_loopback_into_its_guest([], ["curl -s http://127.0.0.1:8080/"], services)
        assert verify == ["curl -s http://127.0.0.1:8080/"] and notes == []
    # a port only one of them holds still moves
    _c, verify, _n = st.send_loopback_into_its_guest([], ["curl -s http://127.0.0.1:3001/"], [a, b])
    assert verify[0].startswith("pct exec 111 -- sh -c ")


def test_the_refusal_names_every_guest_that_holds_the_port():
    a, b = _svc("qbittorrent-nox", "105", ["8080"]), _svc("panel", "111", ["8080"])
    for services in ([a, b], [b, a]):
        out = st.loopback_on_the_host(["curl -s http://127.0.0.1:8080/"], [], services)
        assert len(out) == 1 and "guest 105" in out[0]["why"] and "guest 111" in out[0]["why"]
