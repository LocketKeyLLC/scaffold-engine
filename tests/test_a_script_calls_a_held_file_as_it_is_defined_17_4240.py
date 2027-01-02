"""§17.4240 — a script the block writes that calls a held module's function against its signature is refused (a shape
refusal: the step is redrafted).

Live (job c937f020 T8, 2027-01-02 11:27): shown `def collapse_candidates(givens, candidates, tau)` in the held
engine.py's outline, the script called `engine.collapse_candidates(givens, cands)` and would have stopped with a
TypeError; every other part of it ran. The script and job 62bcf026's engine.py are the live ones
(tests/fixtures/c937f020_t8_held_call_2027_01_02.json, tests/fixtures/c937f020_held_files_2027_01_01.json; the home
folder masked).
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path

from app.modules import held_files as hf
from app.modules import run_gates
from app.modules import supervised_runs as sr

FX = Path(__file__).parent / "fixtures"
T8 = json.loads((FX / "c937f020_t8_held_call_2027_01_02.json").read_text())
HELD = json.loads((FX / "c937f020_held_files_2027_01_01.json").read_text())
ENGINE = hf.HeldFile("62bcf026", "engine.py", HELD["files"]["engine.py"])
HARNESS = hf.HeldFile("62bcf026", "harness.py", HELD["files"]["harness.py"])
T6 = hf.HeldFile("c937f020", "T6.md", "## Q1\n", kind="output")
NODE = {"node_key": "T8", "held_files": [ENGINE, HARNESS, T6]}


def _script(body: str) -> list[dict]:
    return [{"path": "/tmp/t.py", "content": body}]


def test_the_live_script_is_refused_for_the_missing_tau_alone():
    refused = sr.calls_a_held_function_wrongly(T8["files"], NODE)
    assert len(refused) == 1
    why = refused[0]["why"]
    assert "engine.collapse_candidates(givens, cands)" in why and "required argument `tau`" in why
    assert "def collapse_candidates(givens: Dict, candidates: List[Dict], tau: float)" in why
    assert any(m in why for m in sr._SHAPE_REFUSALS)                     # redrafted, not parked
    assert sr._WHOSE_GAP["calls a held file's function against its signature"] == "drafter"


def test_the_live_script_with_tau_passes():
    fixed = [{**f, "content": f["content"].replace("collapse_candidates(givens, cands)",
                                                    'collapse_candidates(givens, cands, float("-inf"))')}
             for f in T8["files"]]
    assert sr.calls_a_held_function_wrongly(fixed, NODE) == []


def test_each_wrong_shape_is_refused_and_each_right_one_is_not():
    bad = {
        "import engine\nengine.collapse_candidates({}, [], 0.0, 1)\n": "4 positional arguments where it takes 3",
        "import engine\nengine.collapse_candidates({}, [], tau=0, tua=1)\n": "an argument `tua` it does not take",
        "import engine\nengine.collapse_candidates({}, [], 0.0, tau=1)\n": "`tau` given twice",
        "import engine as e\ne.collapse({}, [])\n": "defines no `collapse`",
        "from engine import collapse_candidates as cc\ncc({})\n": "required arguments `candidates`, `tau`",
    }
    for body, want in bad.items():
        refused = sr.calls_a_held_function_wrongly(_script(body), {"held_files": [ENGINE]})
        assert len(refused) == 1 and want in refused[0]["why"], (body, refused)
    good = [
        "import engine\nengine.infer({}, [])\nengine.collapse_candidates(givens={}, candidates=[], tau=0)\n",
        "import engine\nargs = ({}, [], 0)\nengine.collapse_candidates(*args)\n",     # cannot be told: left alone
        "import engine\nprint(engine.LABELS)\nengine.RULE_NAMES.get('R1')\n",       # a module value, not a missing name
        "import json\njson.dumps({})\n",                                             # not a held module
        "import engine\nengine.collapse_candidates({}, [],\n",                      # does not parse: the compile gate's
    ]
    for body in good:
        assert hf.calls_against_held(_script(body), [ENGINE]) == [], body
    assert hf.calls_against_held([{"path": "/tmp/t.sh", "content": "engine.infer()"}], [ENGINE]) == []
    assert hf.calls_against_held([{"path": "/tmp/engine.py", "content": "x(", "verbatim": True}], [ENGINE]) == []
    assert hf.calls_against_held(_script("import engine\nengine.infer()\n"), None) == []


def test_frame_run_runs_the_check_and_the_gate_is_registered():
    src = inspect.getsource(sr.frame_run)
    assert "calls_a_held_function_wrongly(files, node)" in src
    assert "calls a held file's function against its signature" in sr._SHAPE_REFUSALS
    assert "calls_a_held_function_wrongly" in {g.name for g in run_gates.RUN_GATES}
