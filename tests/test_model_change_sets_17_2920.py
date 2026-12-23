"""§17.2920 — every model-config mutation goes through ONE recorded write path (static parity).

``app.modules.model_overrides.apply_model_changes`` reads the before-image, writes, and records a change-set naming
the caller; ``POST /models/undo`` can only restore what was recorded. These checks keep anything from writing a model
role around it:

* only ``model_overrides.py`` writes the ``model_overrides`` table, and only ``config.py``/``model_overrides.py``
  mutate a role's live model/provider (``set_runtime_*`` / ``clear_runtime_*``);
* inside ``model_overrides.py`` the write statements run only in ``apply_model_changes``;
* every call to a writer passes ``actor=`` (no anonymous change);
* every non-GET route on the model routers is classified: a model-config route reaches a writer with the caller's
  ``principal.identity``; any other route reaches none. A new route fails here until it is classified.

The behavioural half (each route really leaves a change-set naming its caller) is
tests/integration/test_model_undo_17_2921_db.py.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from tests.conftest import mock_session

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"

_TABLE_WRITE = re.compile(r"\b(?:INSERT\s+INTO|DELETE\s+FROM|UPDATE)\s+model_overrides\b", re.I)
_RUNTIME_MUTATORS = {"set_runtime_model", "set_runtime_provider", "clear_runtime_model", "clear_runtime_provider"}
#: the functions that change model config; each must be told who is acting
WRITERS = {"apply_model_changes", "set_override", "clear_override", "clear_all_overrides", "undo_change_set",
           "apply_profile", "clear_profile", "accept_proposal"}

#: (method, path) → the endpoint name, for every non-GET route on the routers that own model config
MODEL_CONFIG_ROUTES = {
    ("PUT", "/models/roles/{role}"): "put_model_role",
    ("DELETE", "/models/roles/{role}"): "delete_model_role",
    ("DELETE", "/models/roles"): "delete_all_model_roles",
    ("POST", "/models/undo"): "undo_model_change",
    ("POST", "/config/profile"): "apply_profile_endpoint",
    ("DELETE", "/config/profile"): "clear_profile_endpoint",
    ("POST", "/models/proposals/{proposal_id}/accept"): "accept_proposal_endpoint",
}
#: non-GET routes on the same routers that change no model role (connections are credentials; probes read)
OTHER_ROUTES = {
    ("PUT", "/models/connections/{provider}"),
    ("DELETE", "/models/connections/{provider}"),
    ("POST", "/models/connections/{provider}/test"),
    ("PUT", "/models/default-provider"),
    ("POST", "/models/probe"),
    ("POST", "/models/proposals/{proposal_id}/dismiss"),
}


def _py_files(base: Path):
    return [p for p in base.rglob("*.py") if "__pycache__" not in p.parts]


def table_writers(sources: dict[str, str]) -> set[str]:
    """Files whose text writes the model_overrides table."""
    return {name for name, src in sources.items() if _TABLE_WRITE.search(src)}


def _called_name(node: ast.Call) -> str | None:
    f = node.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None


def runtime_mutators(sources: dict[str, str]) -> set[str]:
    """Files that call a set_runtime_* / clear_runtime_* mutator."""
    out = set()
    for name, src in sources.items():
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Call) and _called_name(node) in _RUNTIME_MUTATORS:
                out.add(name)
    return out


def anonymous_writer_calls(sources: dict[str, str]) -> list[str]:
    """``file:line name`` for each writer call without an ``actor=`` keyword (``**kw`` passthrough counts)."""
    out = []
    for name, src in sources.items():
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Call) and _called_name(node) in WRITERS:
                kws = {k.arg for k in node.keywords}
                if "actor" not in kws and None not in kws:
                    out.append(f"{name}:{node.lineno} {_called_name(node)}")
    return out


def _sources(base: Path) -> dict[str, str]:
    return {str(p.relative_to(ROOT)): p.read_text() for p in _py_files(base)}


@pytest.fixture(scope="module")
def app_sources() -> dict[str, str]:
    srcs = _sources(APP)
    srcs.update(_sources(ROOT / "scripts"))
    return srcs


def test_only_model_overrides_writes_the_table(app_sources):
    assert table_writers(app_sources) == {"app/modules/model_overrides.py"}


def test_only_config_and_model_overrides_mutate_a_live_role(app_sources):
    assert runtime_mutators(app_sources) <= {"app/config.py", "app/modules/model_overrides.py"}
    assert "app/modules/model_overrides.py" in runtime_mutators(app_sources)


def test_the_write_statements_run_only_inside_apply_model_changes():
    tree = ast.parse((APP / "modules" / "model_overrides.py").read_text())
    users: dict[str, set[str]] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for n in ast.walk(fn):
                if isinstance(n, ast.Name) and n.id in {"_UPSERT", "_UPSERT_EXACT", "_DELETE", "_INSERT_CHANGE_SET"}:
                    users.setdefault(n.id, set()).add(fn.name)
    assert users == {k: {"apply_model_changes"} for k in ("_UPSERT", "_UPSERT_EXACT", "_DELETE", "_INSERT_CHANGE_SET")}


def test_every_writer_call_names_its_actor(app_sources):
    assert anonymous_writer_calls(app_sources) == []


def test_the_detectors_bite_on_a_planted_bypass():
    """Detector proof: a hit AND a correct miss, in multi-file input."""
    planted = {
        "app/x.py": 'await db.execute(text("UPDATE model_overrides SET model = :m"))\nset_runtime_model("model_coder", "m")\n',
        "app/y.py": 'await set_override("model_coder", "m", db)\nawait clear_override("model_coder", db, actor=who)\n',
        "app/z.py": 'x = "SELECT role FROM model_overrides"\nawait apply_model_changes(db, {}, **kw)\n',
    }
    assert table_writers(planted) == {"app/x.py"}
    assert runtime_mutators(planted) == {"app/x.py"}
    assert anonymous_writer_calls(planted) == ["app/y.py:1 set_override"]


def _routes():
    from app.routers import model_proposals, models, profiles
    out = {}
    for r in (models.router, profiles.router, model_proposals.router):
        for route in r.routes:
            for m in route.methods - {"GET", "HEAD", "OPTIONS"}:
                out[(m, route.path)] = route.endpoint
    return out


def _reaches_writer_with_principal(fn) -> bool:
    import inspect
    tree = ast.parse(inspect.getsource(fn).lstrip())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called_name(node) in WRITERS:
            for k in node.keywords:
                if k.arg == "actor" and ast.unparse(k.value) == "principal.identity":
                    return True
    return False


def test_every_mutation_route_is_classified_and_records_its_caller():
    routes = _routes()
    assert set(routes) == set(MODEL_CONFIG_ROUTES) | OTHER_ROUTES, (
        "classify the new route: MODEL_CONFIG_ROUTES (goes through apply_model_changes) or OTHER_ROUTES")
    for key, name in MODEL_CONFIG_ROUTES.items():
        fn = routes[key]
        assert fn.__name__ == name, key
        assert _reaches_writer_with_principal(fn), f"{key} does not record the caller through a model writer"
    for key in OTHER_ROUTES:
        assert not _reaches_writer_with_principal(routes[key]), key


def test_undoable_scopes_are_an_allow_list_that_excludes_the_profile():
    from app.modules import model_overrides as mo
    assert mo.UNDOABLE_SCOPES == {"role", "roles-reset", "proposal", "undo"}
    assert mo.SCOPES - mo.UNDOABLE_SCOPES == {"profile", "profile-off"}


@pytest.mark.asyncio
async def test_a_change_without_an_actor_or_with_a_bad_role_writes_nothing():
    from unittest.mock import AsyncMock

    from app import config
    from app.modules import model_overrides as mo
    db = mock_session()
    before = config.settings.model_coder
    for kwargs, changes in (
        ({"actor": "", "scope": "role"}, {"model_coder": {"model": "m:1b"}}),
        ({"actor": "a", "scope": "nope"}, {"model_coder": {"model": "m:1b"}}),
        ({"actor": "a", "scope": "role"}, {"model_coder": {"model": "m:1b"}, "model_reranker": {"model": "r"}}),
        ({"actor": "a", "scope": "role"}, {"model_coder": {"model": "m:1b", "provider": "nope"}}),
        ({"actor": "a", "scope": "role"}, {"model_coder": {"model": "  "}}),
    ):
        with pytest.raises(ValueError):
            await mo.apply_model_changes(db, changes, **kwargs)
    assert db.execute.await_count == 0 and db.commit.await_count == 0
    assert config.settings.model_coder == before


@pytest.mark.asyncio
async def test_a_failed_write_restores_the_live_settings_of_every_role():
    """A multi-role change lands whole or not at all: the DB failing mid-way leaves no role half-switched."""
    from unittest.mock import AsyncMock, MagicMock

    from app import config
    from app.modules import model_overrides as mo
    ok = MagicMock()
    ok.mappings.return_value.all.return_value = []
    calls = {"n": 0}

    async def _execute(stmt, params=None):
        if "INSERT INTO model_overrides" in str(stmt):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("db went away")
        return ok

    db = mock_session()
    db.execute = AsyncMock(side_effect=_execute)
    snap = (config.settings.model_coder, config.settings.model_general)
    with pytest.raises(RuntimeError):
        await mo.apply_model_changes(db, {"model_coder": {"model": "c:1b"}, "model_general": {"model": "g:1b"}},
                                     actor="a", scope="role")
    assert (config.settings.model_coder, config.settings.model_general) == snap
    db.rollback.assert_awaited()
    db.commit.assert_not_awaited()
