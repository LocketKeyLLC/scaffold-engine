"""§17.4230 — a held file named only inside a file the block writes is written too, and the draft sees the opening of
each earlier output it holds.

Live (job c937f020 T8, 2027-01-02 04:25): the block ran `python3 /tmp/t8_emit.py`, and that script opened T19's and
T6's outputs at their held paths. No command named them, so neither was attached and the script would stop on a
missing file; told only T6's path and size, it also looked for `**Q1**` lines where T6 heads each question `## Q1 — …`.
The frame and T6's output are the live ones (tests/fixtures/c937f020_t8_paths_in_script_2027_01_02.json; the home
folder masked).
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path

from app.modules import held_files as hf
from app.modules import supervised_runs as sr

F = json.loads((Path(__file__).parent / "fixtures" / "c937f020_t8_paths_in_script_2027_01_02.json").read_text())
T6 = hf.HeldFile("c937f020", "T6.md", F["t6_output"], kind="output")
T19 = hf.HeldFile("c937f020", "T19.md", '{"id": "Q1", "key": "B"}\n', kind="output")
T4 = hf.HeldFile("c937f020", "T4.md", "## The 20 questions\n", kind="output")


def _texts():
    return list(F["commands"]) + list(F["verify"]) + [f["content"] for f in F["files"]]


def test_the_live_commands_alone_name_no_held_file():
    assert hf.attach([], list(F["commands"]) + list(F["verify"]), [T6, T19, T4]) == []


def test_paths_named_in_the_script_are_written_and_an_unnamed_one_is_not():
    files = hf.attach([], _texts(), [T6, T19, T4])
    assert sorted(f["path"] for f in files) == ["/tmp/scaffold-c937f020-T19.md", "/tmp/scaffold-c937f020-T6.md"]
    assert all(f["verbatim"] for f in files)
    assert next(f for f in files if f["path"] == T6.path)["content"] == F["t6_output"]


def test_frame_run_passes_the_drafts_file_text_to_attach():
    src = inspect.getsource(sr.frame_run)
    call = src[src.index("_held.attach("):src.index("_held.attach(") + 300]
    assert 'f.get("content")' in call and "for f in files" in call


def test_the_draft_sees_the_opening_of_an_earlier_output():
    block = hf.held_block([T6])
    assert "`/tmp/scaffold-c937f020-T6.md`" in block and "Its opening:" in block
    assert "    ## Q1" in block                                     # T6's real heading, as a parser must match it
    assert "a file this block writes" in block
    assert "…(cut)" in block and len(block) < hf.HEAD_CHARS + 1_500   # 10 kB output: only its opening
    short = hf.held_block([T4])
    assert "    ## The 20 questions" in short and "…(cut)" not in short
