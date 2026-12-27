"""§17.3850 — a step is "observed" (hands-on) when its PROSE says to check a command's result, not when the command's
own words do.

Live (job 62bcf026 T13, 2026-12-27): a text-only step ("Append to the design document ... Text only") carried an
operator review saying the operator ran (`python3 harness.py`, ... then `python3 cli.py report`). The only observation
word in that sentence was the `report` subcommand; the step was classified hands-on, sent to an unreachable runner, and
the job blocked.
"""
from __future__ import annotations

import json
from pathlib import Path

from app.modules.step_classify import step_is_hands_on

T13 = json.loads((Path(__file__).parent / "fixtures" / "t13_text_step_quoting_a_report_command_2026_12_27.json")
                 .read_text())


def _step(text: str) -> dict:
    return {"node_key": "T1", "title": "Record the result", "description": "", "prompt_template": text, "tool": "LLM"}


def test_the_live_text_step_is_not_hands_on():
    assert step_is_hands_on(T13) == (False, "")


def test_a_command_named_report_or_status_alone_observes_nothing():
    for cmd in ("python3 cli.py report", "systemctl status jellyfin"):
        assert step_is_hands_on(_step(f"Earlier the operator ran `{cmd}` on the laptop.")) == (False, "")


def test_an_observation_said_in_the_prose_still_makes_it_hands_on():
    on, why = step_is_hands_on(_step("Run `systemctl status jellyfin` and confirm it shows active (running)."))
    assert on and why.startswith("observed:systemctl status jellyfin")
    on, why = step_is_hands_on(_step("Done when `ip -brief link show veth105i0` reports master vmbr0."))
    assert on and why.startswith("observed:")
