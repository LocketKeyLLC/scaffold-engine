r"""§17.2890 — the run-path gates are a REGISTRY, every path applies every gate registered for it, and every refusal
a run path returns names a stable code (review 2026-12-12, runs-13).

The coverage test walks the code: from the ``"refused"`` a path returns, back through every assignment that feeds
it, to the gate calls. A gate called there and not registered for the path fails; a gate registered for the path
and not called there fails. Live gap it found: the assist route (`/assist/{sid}/run`) ran only the runner's allow
list, so a walkthrough block could put a secret on `pct exec`'s command line that a job step was refused for."""
from __future__ import annotations

import ast
import contextlib
import pathlib
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import run_gates as rg
from app.modules import supervised_runs as sr

ROOT = pathlib.Path(__file__).resolve().parents[1]

#: calls inside a refusal expression that are not gates: containers, the code tagger, the masking of a value the
#: operator typed, the fail-closed runner (its gates are the tuples it is handed), and the two readers of the step's
#: own material that only feed a gate its arguments
NOT_GATES = {"list", "dict", "str", "set", "len", "sorted", "any", "all", "isinstance", "get", "join", "append",
             "strip", "lower", "startswith", "split", "with_codes", "mask_secrets", "judge_each_gate",
             "acceptance_checks", "_inline_programs", "getattr", "enumerate", "zip", "format", "replace", "items",
             "values", "keys", "add", "extend", "search", "match", "findall", "sub", "group", "fill_what_the_engine_holds",
             "max", "min", "next", "iter", "range", "int", "bool", "tuple", "frozenset", "repr", "type"}


def _fn(path: str) -> ast.AST:
    fname, name = rg.RUN_PATH_CODE[path]
    tree = ast.parse((ROOT / fname).read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)


def _call_name(c: ast.Call) -> str:
    f = c.func
    return f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")


def _gate_refs(node: ast.AST) -> set[str]:
    """Gate names referenced in an expression: calls, and the `("name", fn)` pairs handed to judge_each_gate."""
    out: set[str] = set()
    for c in ast.walk(node):
        if isinstance(c, ast.Call):
            out.add(_call_name(c))
        if isinstance(c, ast.Tuple) and len(c.elts) == 2 and isinstance(c.elts[0], ast.Constant) \
                and isinstance(c.elts[0].value, str):
            e = c.elts[1]
            out.add(e.id if isinstance(e, ast.Name) else getattr(e, "attr", ""))
    return out - {""}


_PASS_THROUGH = {"list", "sorted", "tuple", "with_codes"}


def _top(node) -> tuple[set[str], set[str]]:
    """``(names, gates)`` an expression's VALUE is made of: the names it adds together and the gates it calls --
    never the arguments a gate is handed (those are the block it judges, not refusals)."""
    if node is None:
        return set(), set()
    if isinstance(node, ast.Name):
        return {node.id}, set()
    parts: list = []
    if isinstance(node, ast.BinOp):
        parts = [node.left, node.right]
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        parts = list(node.elts)
    elif isinstance(node, (ast.ListComp, ast.GeneratorExp)):
        parts = [node.elt] + [g.iter for g in node.generators]
    elif isinstance(node, ast.IfExp):
        parts = [node.body, node.orelse]
    elif isinstance(node, (ast.Starred, ast.Await)):
        parts = [node.value]
    elif isinstance(node, ast.Call):
        name = _call_name(node)
        if name in _PASS_THROUGH:
            parts = list(node.args)
        elif name == "judge_each_gate":
            return set(), _gate_refs(ast.Tuple(elts=list(node.args), ctx=ast.Load())) - {"judge_each_gate"}
        else:
            return set(), ({name} - NOT_GATES)
    names: set[str] = set()
    gates: set[str] = set()
    for p in parts:
        n, g = _top(p)
        names |= n
        gates |= g
    return names, gates


def refusal_feeding_gates(path: str) -> set[str]:
    """Every gate whose result reaches a ``"refused"`` the path returns (through any chain of assignments)."""
    fn = _fn(path)
    feed: set[str] = set()
    gates: set[str] = set()
    for d in ast.walk(fn):
        if isinstance(d, ast.Dict):
            for k, v in zip(d.keys, d.values, strict=True):
                if isinstance(k, ast.Constant) and k.value == "refused" and v is not None:
                    n, g = _top(v)
                    feed |= n
                    gates |= g
    assigns: list[tuple[set[str], ast.AST]] = []
    for a in ast.walk(fn):
        if isinstance(a, (ast.Assign, ast.AugAssign, ast.AnnAssign)) and a.value is not None:
            targets = a.targets if isinstance(a, ast.Assign) else [a.target]
            assigns.append(({n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)}, a.value))
    frontier = set(feed)
    while frontier:
        nxt: set[str] = set()
        for tnames, value in assigns:
            if tnames & frontier:
                n, g = _top(value)
                gates |= g
                nxt |= n - feed
        feed |= nxt
        frontier = nxt
    return gates


def path_calls(path: str) -> set[str]:
    return _gate_refs(_fn(path))


def test_the_registry_is_well_formed():
    names = [g.name for g in rg.RUN_GATES]
    assert len(names) == len(set(names)) and len(names) >= 70
    for g in rg.RUN_GATES:
        src = (ROOT / "app" / "modules" / f"{g.module}.py").read_text(encoding="utf-8")
        assert f"def {g.symbol}(" in src, (g.name, g.module, g.symbol)
        assert g.kind == "run" and g.surfaces and set(g.surfaces) <= set(rg.ALL_PATHS), g.name
        assert g.since.startswith("§17.") and g.what, g.name


@pytest.mark.parametrize("path", rg.ALL_PATHS)
def test_every_gate_registered_for_a_path_is_applied_there(path):
    called = path_calls(path)
    missing = [g.name for g in rg.gates_for(path) if rg.call_symbol(g) not in called]
    assert not missing, f"{path} ({rg.RUN_PATH_CODE[path][1]}) does not apply {missing}"


@pytest.mark.parametrize("path", rg.ALL_PATHS)
def test_every_gate_a_path_applies_is_registered_for_it(path):
    """The other direction: a new `refused = refused + new_gate(…)` that nobody registered fails here."""
    registered = {rg.call_symbol(g) for g in rg.gates_for(path)}
    unregistered = sorted(refusal_feeding_gates(path) - registered)
    assert not unregistered, f"{path}: gates feeding its refusals but not registered for it: {unregistered}"


def test_the_walk_bites_on_a_path_that_lacks_a_gate():
    """The detector proves itself: on today's assist route the final-text gates are found, and stripping one from a
    copy of the source is reported missing."""
    assert {"secret_output_refusals", "secret_command_line_refusals", "destructive_rewrites",
            "gate_block"} <= refusal_feeding_gates(rg.RUN_ASSIST)
    src = (ROOT / "app" / "routers" / "assist.py").read_text(encoding="utf-8")
    stripped = src.replace("_sr.secret_command_line_refusals(commands, [], [], policy, targets=False)", "[]")
    assert stripped != src
    fn = next(n for n in ast.walk(ast.parse(stripped)) if isinstance(n, ast.AsyncFunctionDef) and n.name == "assist_run_block")
    assert "secret_command_line_refusals" not in _gate_refs(fn)


def test_every_marker_has_one_stable_code_in_marker_order():
    assert list(rg.REFUSAL_CODES) == list(sr._SHAPE_REFUSALS), "codes are keyed on the registered markers, in order"
    codes = list(rg.REFUSAL_CODES.values()) + [rg.NOT_ALLOWED_CODE, rg.DENYLIST_CODE, rg.UNCLASSIFIED_CODE]
    assert len(codes) == len(set(codes)) and all(c and c == c.lower() and " " not in c for c in codes)
    # a code is written once, never derived: these are the ones the UI/logs/tests may already key on
    assert rg.REFUSAL_CODES["is spliced into `pct exec`'s command line"] == "spliced_into_pct_exec_command_line"
    assert rg.REFUSAL_CODES["has not been confirmed as one of this lab's machines"] == "has_not_been_confirmed_one_lab_machines"


def test_codes_read_real_refusals():
    from app.modules.assist_supervised import gate_block
    _ok, refused = gate_block(["qm stop 105", "rm -rf /", "echo $(id)"], ["systemctl restart"])
    coded = rg.with_codes(refused)
    assert [r["code"] for r in coded][:2] == [rg.NOT_ALLOWED_CODE, rg.DENYLIST_CODE]
    assert coded[2]["code"] in rg.REFUSAL_CODES.values()
    leak = sr.secret_command_line_refusals(
        ["pct exec 101 -- sh -c 'curl -s \"http://127.0.0.1:8096/Users/New?Password='\"$JELLYFIN_ADMIN_PASSWORD\"'\"'"],
        [], [], {"secrets": ["JELLYFIN_ADMIN_PASSWORD"]}, targets=False)
    assert rg.with_codes(leak)[0]["code"] == "spliced_into_pct_exec_command_line"
    assert rg.with_codes([{"command": "x", "why": "something nobody registered"}])[0]["code"] == rg.UNCLASSIFIED_CODE
    assert rg.with_codes([{"command": "x", "why": "redirect", "code": "kept"}])[0]["code"] == "kept"


def test_a_frame_names_the_code_of_every_refusal():
    from types import SimpleNamespace
    rb = ("## Run this\n\n```bash\nSSHPASS=\"$MASS_PASSWORD\" sshpass -e ssh admin@10.20.30.99 hostname\n"
          "echo $(cat /etc/hostname) > /tmp/x\n```\n\n## Verify\n\n- `hostname`\n")
    policy = {"allow": ["ANY"], "sudo": True, "helper": "24", "secrets": ["MASS_PASSWORD"]}
    frame = sr.frame_run({"node_key": "T2", "title": "Look at the laptop", "description": "Read its hostname."}, rb,
                         SimpleNamespace(name="pve-runner", headers={}), policy, env={"facts": ["host at 10.20.30.2"]})
    assert len(frame["refused"]) >= 2
    assert all(r.get("code") and r["code"] != rg.UNCLASSIFIED_CODE for r in frame["refused"]), frame["refused"]
    assert "has_not_been_confirmed_one_lab_machines" in {r["code"] for r in frame["refused"]}


@pytest.mark.asyncio
async def test_resolve_run_names_the_code_of_a_refusal_it_returns():
    waiting = {"commands": ["echo hi > /etc/motd"], "refused": [{"command": "echo hi > /etc/motd",
                                                                "why": "a redirect is not allowed here"}]}
    out = await sr.resolve_run(AsyncMock(), "j", "T1", "run", waiting)
    assert out["outcome"] == "not_runnable" and out["refused"][0]["code"] == "redirect"


@pytest.mark.asyncio
async def test_the_assist_route_refuses_a_secret_on_the_guest_command_line_with_its_code():
    """The parity the registry asks for, driven: a walkthrough block the job path refuses is refused here too,
    before anything runs."""
    import app.routers.assist as ar
    from app.authz import ADMIN_PRINCIPAL
    from app.modules import assist_local_runner as lr
    from app.modules import assist_supervised as sw
    from app.modules import assist_turn as at
    at._RECENT_BLOCKS.clear()
    spec = MagicMock(); spec.name = "pve-runner"
    block = ("pct exec 101 -- sh -c 'curl -s \"http://127.0.0.1:8096/Users/New?Name=mark&Password='\"$JELLYFIN_MARK_PASSWORD\"'\"'\n"
             "systemctl restart jellyfin")
    run_block = AsyncMock()
    with contextlib.ExitStack() as st:
        for p in (patch.object(ar.assist_agent, "get_session",
                               AsyncMock(return_value={"status": "active", "current_node_key": "T4"})),
                  patch.object(lr, "runner_spec", AsyncMock(return_value=spec)),
                  patch.object(ar.settings, "mcp_tool_enabled", True),
                  patch.object(sw, "write_policy", AsyncMock(return_value={"allow": ["ANY"], "secrets": []})),
                  patch.object(sw, "run_block", run_block),
                  patch.object(at, "reserve_turn_run", AsyncMock(return_value="run-1"))):
            st.enter_context(p)
        out = await ar.assist_run_block("eba60360-4153-4c7b-a0ee-c42d99768eb1",
                                        MagicMock(block=block, node_key="T4", history=[]), MagicMock(),
                                        db=mock_session(), principal=ADMIN_PRINCIPAL)
    assert out["executed"] == [] and out["run_id"] is None
    assert [r["code"] for r in out["refused"]] == ["spliced_into_pct_exec_command_line"]
    run_block.assert_not_awaited()
