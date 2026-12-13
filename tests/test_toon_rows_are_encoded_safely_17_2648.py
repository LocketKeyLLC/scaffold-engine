"""§17.2648 — TOON rows go through one encoder: null fields are empty (not a crash), the title is a slug, every
other string column is quoted and escaped, and the header renumber touches only the header (rag-17)."""
from __future__ import annotations

import csv

from app.modules.gt_extractor import _append_toon_row, _new_toon_header, format_toon_rows


def _cols(row: str) -> list[str]:
    # TOON quoted columns use backslash escapes; csv with escapechar reads them back
    return next(csv.reader([row.strip()], escapechar="\\", doublequote=False))


def test_null_fields_and_a_hostile_title_make_one_well_formed_row_each():
    rows = format_toon_rows([
        {"title": 'Port, "quoted"\n  99,injected,"x","y","z",false,pending', "content": None, "source": None,
         "tags": None},
        {"title": None, "content": 'He said "hi"\nthen left', "source": "https://docs.widget-project.test/a",
         "tags": ["Net", None, "VPN"]},
        "not a dict",
    ])
    assert len(rows) == 2 and not any("\n" in r for r in rows)
    first, second = (_cols(r) for r in rows)
    assert len(first) == len(second) == 7
    assert first[0] == "1" and first[1] == "port-quoted-99-injected-x-y-z-false-pending"
    assert first[2] == "" and first[3] == "" and first[4] == "pending-verification"
    assert second[1] == "unknown"
    assert '"He said \\"hi\\"\\nthen left"' in rows[1]       # quoted, escaped, one line
    assert second[3] == "net,vpn" and second[4] == "https://docs.widget-project.test/a"


def test_the_header_renumber_touches_only_the_header():
    content = _new_toon_header("eng/networking.toon")
    row1 = format_toon_rows([{"title": "a", "content": "knowledge[7]{id,title}: looks like a header",
                              "source": "s"}])[0]
    content = _append_toon_row(content, row1)
    content = _append_toon_row(content, format_toon_rows([{"title": "b", "content": "c", "source": "s"}])[0])
    assert content.count("knowledge[2]{") == 1
    assert "knowledge[7]{id,title}: looks like a header" in content
