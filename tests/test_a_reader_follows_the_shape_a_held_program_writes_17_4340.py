"""§17.4340 / §17.4350 — a reader of the JSON a held program writes follows the shape the program writes it in; and a
long run is waited for generously.

Live (job c937f020 T12 "Run harness scoring", 2027-01-02): twice the drafter printed the results with
`[print('tau', e['tau'], …) for e in r['engine_by_tau']]`; job 62bcf026's harness.py writes `"engine_by_tau":
engine_results` with `engine_results[tau] = {…}` -- keyed by cut-off, so the loop gives the keys and `e['tau']` stops
with a TypeError after the whole scoring run. The third draft also waited 2 × 170 s for 20 scoring calls measured at
20-24 s each (tests/fixtures/c937f020_t12_json_shape_2027_01_02.json; the held files:
tests/fixtures/c937f020_held_files_2027_01_01.json; the home folder masked).
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path

from app.modules import held_files as hf
from app.modules import json_shapes as js
from app.modules import run_gates
from app.modules import supervised_runs as sr

FX = Path(__file__).parent / "fixtures"
T12 = json.loads((FX / "c937f020_t12_json_shape_2027_01_02.json").read_text())
HELD = json.loads((FX / "c937f020_held_files_2027_01_01.json").read_text())
HARNESS = hf.HeldFile("62bcf026", "harness.py", HELD["files"]["harness.py"])
ENGINE = hf.HeldFile("62bcf026", "engine.py", HELD["files"]["engine.py"])
NODE = {"node_key": "T12", "held_files": [ENGINE, HARNESS]}


def _shapes() -> dict:
    return {w["file"]: w for w in js.written_shapes(HARNESS.content)}


def test_the_harness_writes_are_read_from_its_source():
    shapes = _shapes()
    assert set(shapes) == {"scores.json", "benchmark_comparison.json"}
    cmp_ = shapes["benchmark_comparison.json"]["shape"]
    assert cmp_["kind"] == "object" and cmp_["complete"]
    assert {"smoke_run", "seed", "cutoffs", "baseline", "engine_by_tau"} <= set(cmp_["keys"])
    tau = cmp_["keys"]["engine_by_tau"]
    assert tau["kind"] == "keyed" and tau["by"] == "tau"
    assert {"accuracy", "correct", "total", "refusal_rate", "refusals"} <= set(tau["of"]["keys"])
    assert set(cmp_["keys"]["baseline"]["keys"]) >= {"accuracy", "correct", "total"}
    scores = shapes["scores.json"]["shape"]
    assert scores["keys"]["scores"]["kind"] == "keyed" and scores["keys"]["scores"]["by"] == "q['id']"


def test_the_outline_the_drafter_reads_shows_it_first():
    text = hf.outline(HARNESS)
    assert text.startswith("The JSON it writes")
    assert "`benchmark_comparison.json`: {smoke_run" in text
    assert "engine_by_tau: keyed by `tau` (each key a JSON string) → {accuracy, correct, total, refusal_rate" in text


def test_the_live_reader_is_refused():
    refused = sr.reads_a_written_json_against_its_shape(T12["commands"], [], T12["verify"], NODE)
    assert len(refused) == 1
    r = refused[0]
    assert r["command"].startswith("cd /home/operator/bench/trap-benchmark && python3 -c")
    assert "`e['tau']`" in r["why"] and "keyed by `tau`" in r["why"] and "`.items()`" in r["why"]
    assert any(m in r["why"] for m in sr._SHAPE_REFUSALS)
    assert sr._WHOSE_GAP["reads the JSON a held program writes against its shape"] == "drafter"


def test_the_reader_written_to_the_shape_passes_and_a_wrong_key_does_not():
    fixed = [c.replace("[print('tau', e['tau'], '| accuracy', e['accuracy']",
                       "[print('tau', t, '| accuracy', e['accuracy']").replace("for e in r['engine_by_tau']]",
                                                                           "for t, e in r['engine_by_tau'].items()]")
             for c in T12["commands"]]
    assert fixed != T12["commands"]
    assert sr.reads_a_written_json_against_its_shape(fixed, [], T12["verify"], NODE) == []
    values = ["python3 -c \"import json; r=json.load(open('/x/benchmark_comparison.json')); "
              "[print(e['accuracy']) for e in r['engine_by_tau'].values()]; print(r['smoke_run'])\""]
    assert sr.reads_a_written_json_against_its_shape(values, [], [], NODE) == []
    wrong = ["python3 -c \"import json; r=json.load(open('benchmark_comparison.json')); print(r['baseline']['acc'])\""]
    refused = sr.reads_a_written_json_against_its_shape(wrong, [], [], NODE)
    assert len(refused) == 1 and "reads `acc`" in refused[0]["why"] and "KeyError" in refused[0]["why"]
    script = [{"path": "/tmp/report.py", "content": (
        "import json\nwith open('/srv/b/benchmark_comparison.json') as f:\n    r = json.load(f)\n"
        "for e in r['engine_by_tau']:\n    print(e['accuracy'])\n")}]
    refused = sr.reads_a_written_json_against_its_shape(["python3 /tmp/report.py"], script, [], NODE)
    assert len(refused) == 1 and "`e['accuracy']`" in refused[0]["why"]


def test_what_cannot_be_told_is_left_alone():
    # another file, no held program, an object with a `**` spread, a keyed map indexed by a value, syntax errors
    other = ["python3 -c \"import json; r=json.load(open('other.json')); [print(e['x']) for e in r['engine_by_tau']]\""]
    assert sr.reads_a_written_json_against_its_shape(other, [], [], NODE) == []
    assert sr.reads_a_written_json_against_its_shape(T12["commands"], [], T12["verify"], {"held_files": []}) == []
    spread = "import json\ndef w(p, extra):\n    with open(p or 'o.json', 'w') as f:\n        json.dump({'a': 1, **extra}, f)\n"
    shapes = {"o.json": ("w.py", js.written_shapes(spread)[0]["shape"])}
    assert js.reads_against("import json\nr = json.load(open('o.json'))\nprint(r['b'])\n", shapes) == []
    keyed = {"benchmark_comparison.json": ("harness.py", _shapes()["benchmark_comparison.json"]["shape"])}
    assert js.reads_against("import json\nr = json.load(open('benchmark_comparison.json'))\n"
                            "print(r['engine_by_tau']['0.0']['accuracy'])\n", keyed) == []
    assert js.reads_against("import json\nr = json.load(open(", keyed) == []
    assert js.written_shapes("def (") == []


def test_the_rule_says_wait_generously():
    rule = sr.long_work_rule()
    assert "at least TWICE how long you expect" in rule and "an extra one costs nothing" in rule
    assert "count 30 s a call unless a step measured it" in rule
    assert "timeout 170 sh -c 'until test -f <what it writes last>; do sleep 10; done' || true" in rule


def test_frame_run_runs_the_check_and_the_gate_is_registered():
    assert "reads_a_written_json_against_its_shape(cmds, files, verify, node)" in inspect.getsource(sr.frame_run)
    assert "reads_a_written_json_against_its_shape" in {g.name for g in run_gates.RUN_GATES}
