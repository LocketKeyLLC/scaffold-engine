"""§17.4370 / §17.4380 — a loop that reaches the network through a held module is judged like one that reaches it
directly, and a block does not write, itself, a file a held program writes.

Live (job c937f020 T12 "Run harness scoring", fifth draft, 2027-01-02): `/tmp/t12_score.py` looped over
`questions[start:end]` calling `harness._score_one_question` (Ollama, `timeout=OLLAMA_TIMEOUT_S`, 180 s), run in the
foreground as `… 0 10` and `… 10 20` -- the batches §17.1276's own advice teaches; at ~22 s a question, 10 take ~220 s
against a 180 s command. And it wrote scores.json with the raw replies, where harness.py's `load_or_score` writes each
question's scores normalised to sum to 1 (tests/fixtures/c937f020_t12_held_loop_2027_01_02.json; held files:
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
T12 = json.loads((FX / "c937f020_t12_held_loop_2027_01_02.json").read_text())
HELD = json.loads((FX / "c937f020_held_files_2027_01_01.json").read_text())
HARNESS = hf.HeldFile("62bcf026", "harness.py", HELD["files"]["harness.py"])
ENGINE = hf.HeldFile("62bcf026", "engine.py", HELD["files"]["engine.py"])
T10 = hf.HeldFile("c937f020", "T10.md", "## prediction\n", kind="output")
NODE = {"node_key": "T12", "held_files": [ENGINE, HARNESS, T10]}
CMDS, FILES = T12["commands"], T12["files"]


def _script(body: str) -> list[dict]:
    return [{"path": "/tmp/s.py", "content": body}]


# ── §17.4370 ────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_held_modules_network_functions_and_timeout_are_read():
    net = sr._held_network_functions(NODE["held_files"])
    fns, timeout = net["harness"]
    assert {"_request_scores_once", "_score_one_question", "score_with_ollama", "load_or_score", "run"} <= fns
    assert timeout == 180.0
    assert "engine" not in net                                   # engine.py reaches nothing off the machine


def test_the_live_loop_is_refused_through_held_code_and_was_passed_before():
    assert sr.loops_the_network_without_a_budget(CMDS, FILES) == []          # the blind spot: no held code known
    refused = sr.loops_the_network_without_a_budget(CMDS, FILES, NODE["held_files"])
    assert len(refused) == 1
    why = refused[0]["why"]
    assert "`harness._score_one_question`" in why and "timeout of 180 seconds" in why
    assert "nohup python3" in why and "TIME LIMIT" in why
    assert any(m in why for m in sr._SHAPE_REFUSALS)


def test_a_detached_run_a_quick_held_call_and_a_short_timeout_are_left_alone():
    run = _script("import harness\nharness.run(seed=0)\n")                      # no loop: one call, run detached
    assert sr.loops_the_network_without_a_budget(["nohup python3 /tmp/s.py > /tmp/l 2>&1 &"], run,
                                                 NODE["held_files"]) == []
    quick = _script("import engine\nfor q in qs[0:5]:\n    engine.infer(q, [])\n")   # engine.py: no network
    assert sr.loops_the_network_without_a_budget(["python3 /tmp/s.py"], quick, NODE["held_files"]) == []
    short = hf.HeldFile("x", "api.py", "import urllib.request\nT = 10\n"
                        "def get(u):\n    return urllib.request.urlopen(u, timeout=T)\n")
    loop = _script("import api\nfor u in urls[0:5]:\n    api.get(u)\n")        # 5 × 10 s fits
    assert sr.loops_the_network_without_a_budget(["python3 /tmp/s.py"], loop, [short]) == []
    aliased = _script("from harness import _score_one_question as score\nfor q in qs[0:2]:\n    score(q)\n")
    assert sr.loops_the_network_without_a_budget(["python3 /tmp/s.py"], aliased, NODE["held_files"])


def test_the_batching_advice_now_names_the_detached_way_for_slow_items():
    body = "import urllib.request\nfor e in public:\n    urllib.request.urlopen(e)\n"
    why = sr.loops_the_network_without_a_budget(["python3 /tmp/s.py"], _script(body))[0]["why"]
    assert "no batch is safe: start the work detached" in why
    assert "never a loop over batches inside one script" in why               # §17.1276's advice is kept


# ── §17.4380 ────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_files_a_program_writes_are_read_from_its_source():
    assert js.files_written(FILES[0]["content"]) == {"scores.json"}            # via SCORES + ".tmp" and os.replace
    shapes = {w["file"]: w["function"] for w in js.written_shapes(HARNESS.content)}
    assert shapes == {"scores.json": "load_or_score", "benchmark_comparison.json": "run"}
    assert js.files_written("from pathlib import Path\nPath('/a') .joinpath('b')\nPath('/x/out.json').write_text('{}')\n") \
        == {"out.json"}
    assert js.files_written("import json\njson.load(open('/x/scores.json'))\n") == set()
    assert js.files_written("def (") == set()


def test_the_live_script_is_refused_for_writing_the_harness_file():
    refused = sr.writes_a_file_a_held_program_writes(CMDS, FILES, NODE)
    assert len(refused) == 1
    why = refused[0]["why"]
    assert "writes `scores.json` itself" in why and "harness.py writes it in `load_or_score`" in why
    assert any(m in why for m in sr._SHAPE_REFUSALS)
    assert sr._WHOSE_GAP["writes a file a held program writes"] == "drafter"


def test_calling_the_program_reading_its_file_or_writing_another_passes():
    ok = [
        "import harness\nqs = harness.load_task_set('t.jsonl')\nharness.load_or_score(qs, '/srv/b/scores.json')\n",
        "import json\nr = json.load(open('/srv/b/benchmark_comparison.json'))\nprint(r['smoke_run'])\n",
        "import json\nr = json.load(open('/srv/b/scores.json'))\n"
        "open('/srv/b/summary.txt', 'w').write(str(len(r['scores'])))\n",
    ]
    for body in ok:
        assert sr.writes_a_file_a_held_program_writes(["python3 /tmp/s.py"], _script(body), NODE) == [], body
    assert sr.writes_a_file_a_held_program_writes(CMDS, FILES, {"held_files": [T10]}) == []
    # the held program itself, written onto the machine by the engine, is not the block's own code
    held_copy = [{"path": HARNESS.path, "content": HARNESS.content, "verbatim": True}]
    assert sr.writes_a_file_a_held_program_writes([f"cp {HARNESS.path} /srv/b/harness.py"], held_copy, NODE) == []


def test_frame_run_runs_both_and_both_are_registered():
    src = inspect.getsource(sr.frame_run)
    assert 'loops_the_network_without_a_budget(cmds, shape_files, node.get("held_files"))' in src
    assert "writes_a_file_a_held_program_writes(cmds, files, node)" in src
    assert "writes_a_file_a_held_program_writes" in {g.name for g in run_gates.RUN_GATES}
