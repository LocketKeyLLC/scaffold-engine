"""§17.2179 — scripts/create_toon_v2.py creates the collection only when missing; a drop needs --force-drop AND the
name typed. It dropped `toon_v2` unconditionally, and OVERVIEW.md points people to it."""
from __future__ import annotations

import importlib.util
import pathlib

_spec = importlib.util.spec_from_file_location("create_toon_v2", pathlib.Path("scripts/create_toon_v2.py"))
ct = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ct)


class FakeClient:
    def __init__(self, exists: bool):
        self.exists, self.calls = exists, []

    def has_collection(self, name):
        return self.exists

    def get_collection_stats(self, name):
        return {"row_count": 12345}

    def drop_collection(self, name):
        self.calls.append(("drop", name))
        self.exists = False

    def create_collection(self, **kw):
        self.calls.append(("create", kw["collection_name"]))
        self.exists = True

    def describe_collection(self, name):
        return {"collection_name": name, "fields": [1, 2]}

    def prepare_index_params(self):          # what build_toon_v2_index_params asks of the client
        from pymilvus import MilvusClient
        return MilvusClient.prepare_index_params()


def _never(prompt):
    raise AssertionError("must not ask")


def test_an_existing_collection_is_left_alone(capsys):
    c = FakeClient(exists=True)
    assert ct.main([], client=c, ask=_never) == 0
    assert c.calls == [] and "12345 rows" in capsys.readouterr().out


def test_a_missing_collection_is_created():
    c = FakeClient(exists=False)
    assert ct.main([], client=c, ask=_never) == 0
    assert c.calls == [("create", "toon_v2")]


def test_force_drop_needs_the_name_typed(capsys):
    c = FakeClient(exists=True)
    assert ct.main(["--force-drop"], client=c, ask=lambda p: "yes") == 1
    assert c.calls == [] and "nothing was dropped" in capsys.readouterr().out
    c2 = FakeClient(exists=True)
    assert ct.main(["--force-drop"], client=c2, ask=lambda p: "toon_v2") == 0
    assert c2.calls == [("drop", "toon_v2"), ("create", "toon_v2")]


def test_importing_the_script_touches_nothing():
    # the module was imported above with no Milvus to talk to; its work is all inside main()
    import ast
    tree = ast.parse(pathlib.Path("scripts/create_toon_v2.py").read_text())
    top_calls = [n for stmt in tree.body if not isinstance(stmt, (ast.FunctionDef, ast.If))
                 for n in ast.walk(stmt) if isinstance(n, ast.Call)]
    assert top_calls == []
