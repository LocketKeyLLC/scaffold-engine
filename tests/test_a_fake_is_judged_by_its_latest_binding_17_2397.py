"""§17.2397 — a fake a helper builds is judged by the binding on the latest line before its use. A helper's scope is
built breadth-first, so a nested earlier binding (`if flag: c = MagicMock()`, line 3) was recorded after a later
top-level one (`c = AsyncMock()`, line 5) and won: a correct AsyncMock fake was refused as a MagicMock."""
from __future__ import annotations

from app.modules.engine_contracts import wrong_fakes

PATH = "tests/test_paper_x.py"
MODULES = {"paper_x": '''# app/modules/paper_x.py
async def fetch(client):
    r = await client.get("https://api.test.invalid/x")
    return r
'''}


def _files(test: str) -> dict[str, str]:
    return {PATH: "# " + PATH + "\n" + test}


def test_a_later_top_level_binding_wins_over_a_nested_earlier_one():
    nested = '''from unittest.mock import AsyncMock, MagicMock
from app.modules import paper_x

def make_client(flag):
    if flag:
        c = MagicMock()
    c = AsyncMock()
    return c

async def test_fetch():
    await paper_x.fetch(client=make_client(True))
'''
    assert wrong_fakes(_files(nested), MODULES, set()) == []


def test_a_later_magicmock_is_still_refused():
    flipped = '''from unittest.mock import AsyncMock, MagicMock
from app.modules import paper_x

def make_client(flag):
    if flag:
        c = AsyncMock()
    c = MagicMock()
    return c

async def test_fetch():
    await paper_x.fetch(client=make_client(True))
'''
    found = wrong_fakes(_files(flipped), MODULES, set())
    assert len(found) == 1 and "MagicMock" in found[0] and "(line 8)" in found[0], found
