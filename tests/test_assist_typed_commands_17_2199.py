"""§17.2199 — every phrase the SPA sends or teaches is one the server's PRODUCTION matchers route.

Park / unpark / add-a-step existed only as typed phrases matched server-side (assist_park,
assist_policy._override) and appeared nowhere in the UI. The ⋯ More menu and the rail now send them, and
the "?" panel lists them under "Commands you can type". A phrase the server stops understanding — or a
help entry teaching one it never did — must fail HERE, not in front of the operator: so the strings are
read out of assist.js and fed to the real functions, not to a copy of their regexes.
"""
from __future__ import annotations

import pathlib
import re

import pytest

from app.modules import assist_park, assist_policy

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = (ROOT / "app" / "ui" / "static" / "views" / "assist.js").read_text(encoding="utf-8")
TURN_SRC = (ROOT / "app" / "modules" / "assist_turn.py").read_text(encoding="utf-8")


def _js_const(name: str) -> str:
    m = re.search(rf'export const {name} = "([^"]+)";', SRC)
    assert m, f"{name} not found in assist.js"
    return m.group(1)


def _js_template(fn: str) -> str:
    """The template literal a one-line `export function fn(nk) { return `...`; }` builds."""
    m = re.search(rf"export function {fn}\((\w+)\) \{{ return `([^`]*)`; \}}", SRC)
    assert m, f"{fn} not found in assist.js"
    return m.group(2).replace("${" + m.group(1) + "}", "{}")


def _help_commands() -> list[str]:
    m = re.search(r"commands:\s*\{", SRC)
    assert m, "ASSIST_HELP.commands not found"
    block = SRC[m.end():SRC.index("},", m.end())]
    keys = re.findall(r'"((?:[^"\\]|\\.)*)"\s*:', block)
    assert len(keys) >= 4, keys
    return keys


def _routes(phrase: str) -> str | None:
    """Which server route the phrase takes, by the production functions (None = left to the model)."""
    if assist_park.unpark_target(phrase):
        return "unpark"
    action, reason, patch = assist_policy._override("question", phrase, {})
    if reason == "park_request" and patch.get("park"):
        return "park"
    if action == "add_step":
        return "add_step"
    return None


def test_the_park_item_sends_what_the_server_parks_on():
    cmd = _js_const("PARK_COMMAND")
    assert assist_park.is_park_request(cmd)
    assert _routes(cmd) == "park"
    # whatever the model said, the deterministic override parks
    for model_said in ("question", "note", "submit", "skip"):
        assert assist_policy._override(model_said, cmd, {})[1] == "park_request"


@pytest.mark.parametrize("nk", ["T12", "ADD4", "T137"])
def test_the_unpark_button_sends_what_the_server_unparks(nk):
    cmd = _js_template("unparkCommand").format(nk)
    assert assist_park.unpark_target(cmd) == nk


def test_the_add_step_item_is_routed_and_names_its_task():
    tpl = "add a step to {}"
    assert 'return w ? `add a step to ${w}` : "";' in SRC, "addStepCommand's shape changed — update this test"
    for what in ("open port 8096 on the firewall", "install the local runner on the AI VM"):
        cmd = tpl.format(what)
        assert _routes(cmd) == "add_step"
        # it carries its own task, so add_step drafts from it instead of resolving a previous proposal
        assert not assist_policy.is_bare_add_step_request(cmd)


def test_every_command_the_help_panel_teaches_is_routed():
    samples = {"…": "open port 8096 on the firewall"}
    taught = _help_commands()
    routed = {}
    for key in taught:
        phrase = key
        for k, v in samples.items():
            phrase = phrase.replace(k, v)
        routed[key] = _routes(phrase)
    missing = [k for k, r in routed.items() if r is None]
    assert not missing, f"the help panel teaches phrase(s) the server does not route: {missing}"
    assert set(routed.values()) == {"park", "unpark", "add_step"}, routed


def test_a_correct_miss_is_left_to_the_model():
    """Hits alone prove nothing: ordinary operator lines must NOT be read as these commands."""
    for line in ("the port is parked behind the router", "where do I park the VM disk?",
                 "unpark it please", "what does this step do?"):
        assert _routes(line) is None, line


def test_the_dot_counts_the_servers_own_pulse_interval():
    """The page counts MISSED PULSES; its interval must be the server's, or "3 missed" means nothing."""
    server = re.search(r"^_PULSE_EVERY_S = (\d+)$", TURN_SRC, re.M)
    page = re.search(r"^export const PULSE_EVERY_MS = (\d+);$", SRC, re.M)
    assert server and page
    assert int(page.group(1)) == int(server.group(1)) * 1000


# ── §17.2204 — the Park dialog's reason travels with the request ─────────────

@pytest.mark.parametrize("reason", ["the router only lets me set DNS servers", "needs a new license: ask finance"])
def test_the_park_dialog_sends_a_reason_the_server_keeps(reason):
    assert 'return r ? `${PARK_COMMAND} — ${r}` : PARK_COMMAND;' in SRC, "parkCommand's shape changed — update"
    cmd = f"{_js_const('PARK_COMMAND')} — {reason}"
    assert _routes(cmd) == "park"
    assert assist_park.park_reason(cmd) == reason


@pytest.mark.parametrize("msg", ["park this please tell me what parking does", "can you park this?",
                                 "how do I park this step later"])
def test_a_question_about_parking_is_not_a_park_request(msg):
    assert not assist_park.is_park_request(msg) and assist_park.park_reason(msg) is None
