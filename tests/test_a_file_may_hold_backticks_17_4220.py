"""§17.4220 — a file written through the runbook may hold backticks: it ends at its fence's own closing line.

Live (job c937f020 T8, 2027-01-02 03:27): a script that finds T19's ```jsonl block holds
`if ln.strip().startswith("```jsonl"):`; the first ``` anywhere ended the file there, the engine's compile gate refused
the cut file, and the step fell to "I'll do it myself". The draft is the live one (home folder masked).
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

from app.modules import supervised_runs as sr

F = json.loads((Path(__file__).parent / "fixtures" / "c937f020_t8_fence_in_file_2027_01_02.json").read_text())


def test_the_live_script_is_carried_whole_and_compiles():
    files = {f["path"]: f["content"] for f in sr.file_writes(F["runbook"])}
    src = files["/tmp/t8_emit_task_set.py"]
    assert 'if ln.strip().startswith("```jsonl"):' in src
    ast.parse(src)                                                   # whole: it compiles
    assert "/tmp/t8_report.py" in files and ast.parse(files["/tmp/t8_report.py"])


def test_a_longer_fence_holds_a_markdown_file_with_its_own_fence():
    rb = ("## Write these files\n\n### /tmp/notes.md\n````markdown\n# Notes\n\n## Not a section\n\n### Not a file\n"
          "```bash\necho hi\n```\n````\n\n## Run this\n\n```bash\ncat /tmp/notes.md\n```\n")
    files = sr.file_writes(rb)
    assert [f["path"] for f in files] == ["/tmp/notes.md"]
    assert files[0]["content"] == "# Notes\n\n## Not a section\n\n### Not a file\n```bash\necho hi\n```\n"
    assert sr.runbook_commands(rb) == ["cat /tmp/notes.md"]          # the Run section is still found after it


def test_plain_files_read_exactly_as_before():
    rb = ("## Write these files\n\n### /tmp/a.py\n```python\nprint(1)\n```\n\n### /tmp/b.sh\n```bash\necho 2\n```\n"
          "\n## Run this\n\n```bash\npython3 /tmp/a.py\n```\n")
    assert sr.file_writes(rb) == [{"path": "/tmp/a.py", "content": "print(1)\n"},
                                  {"path": "/tmp/b.sh", "content": "echo 2\n"}]
    assert sr.file_writes("## Write these files\n\n### /tmp/x.py\nprose only\n") == []
    assert sr.file_writes("## Write these files\n\n### /tmp/x.py\n```python\nprint(1)\n") == []   # unclosed
    assert sr.file_writes("## Run this\n\n```bash\necho\n```\n") == []


def test_a_stray_fence_line_in_code_is_refused_but_markdown_may_hold_one():
    bad = sr.file_writes_will_not_work([{"path": "/tmp/x.py", "content": "print(1)\n```python\nprint(2)\n"}])
    assert len(bad) == 1 and "holds a Markdown fence line" in bad[0]["why"]
    assert any(m in bad[0]["why"] for m in sr._SHAPE_REFUSALS)                          # redrafted, not parked
    assert sr.file_writes_will_not_work([{"path": "/tmp/n.md", "content": "# N\n```bash\necho\n```\n"}]) == []
    assert sr.file_writes_will_not_work([{"path": "/tmp/t.py", "content": 'if s.startswith("```"):\n    pass\n'}]) == []
