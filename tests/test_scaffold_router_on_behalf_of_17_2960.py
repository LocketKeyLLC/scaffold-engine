"""§17.2960 — every engine call a pipeline makes names the OWUI user it is for (pipelines half).

OWUI hands each ``pipe()`` call its user (``body["user"]`` from the pipelines server, ``__user__`` for a function).
The engine can only tell OWUI users apart if every call carries ``X-Scaffold-On-Behalf-Of``: the calls made on the
turn itself, the ones its worker threads make, and those of a streamed reply that the server resumes step by step
(two users' replies interleave on the same worker). Only the HTTP session is replaced; the router and the four small
pipelines run their real code. Run with ``--noconftest`` (the pipelines lane).
"""
from __future__ import annotations

import ast
import importlib.util
import shutil
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests._scaffold_router_setup import Pipeline, _make_response, _mod

ROOT = Path(__file__).resolve().parents[1] / "pipelines"
HEADER = "X-Scaffold-On-Behalf-Of"
KEY = "svc-key-made-up-2960"


def _user(uid: str) -> dict:
    # the shape OWUI sends; its role claim must not matter
    return {"id": uid, "email": f"{uid}@lab.test", "name": uid, "role": "admin"}


class _Recorder:
    """Stands in for the module's requests.Session: records each call's headers (and its thread)."""

    def __init__(self, response=None):
        self.calls: list[dict] = []
        self.response = response if response is not None else _make_response(200, {})

    def _rec(self, url, **kw):
        self.calls.append({"url": url, "headers": dict(kw.get("headers") or {})})
        return self.response

    def get(self, url, **kw):
        return self._rec(url, **kw)

    def post(self, url, **kw):
        return self._rec(url, **kw)


@pytest.fixture
def pipe(monkeypatch):
    p = Pipeline()
    p.valves.api_key = KEY
    rec = _Recorder(_make_response(200, {"total_jobs": 0, "status_counts": {}, "recent_jobs": []}))
    monkeypatch.setattr(_mod, "_HTTP_SESSION", rec)
    p._rec = rec
    return p


def _turn(p, msg, body, **kw):
    return "".join(c for c in p.pipe(msg, "scaffold_router", [{"role": "user", "content": msg}], body, **kw)
                   if isinstance(c, str))


def test_a_turn_sends_its_owui_user_on_every_engine_call(pipe):
    _turn(pipe, "/status", {"user": _user("owui-user-a")})
    assert pipe._rec.calls, "the turn made no engine call"
    assert all(c["headers"].get(HEADER) == "owui-user-a" for c in pipe._rec.calls), pipe._rec.calls
    assert all(c["headers"].get("X-API-Key") == KEY for c in pipe._rec.calls)


def test_dunder_user_is_read_too(pipe):
    _turn(pipe, "/status", {}, __user__=_user("owui-user-f"))
    assert pipe._rec.calls and all(c["headers"].get(HEADER) == "owui-user-f" for c in pipe._rec.calls)


def test_no_user_keeps_todays_headers(pipe):
    _turn(pipe, "/status", {})
    assert pipe._rec.calls
    assert all(c["headers"] == {"X-API-Key": KEY} for c in pipe._rec.calls), pipe._rec.calls
    # and nothing leaks out of a turn: after it, a call made outside any turn carries no user
    _turn(pipe, "/status", {"user": _user("owui-user-a")})
    assert pipe._auth_headers() == {"X-API-Key": KEY}


def test_two_users_interleaved_on_one_worker_each_keep_their_own_identity(pipe, monkeypatch):
    """The pipelines server resumes each reply's generator on whatever worker is free, so two users' turns
    interleave; each engine call must still name ITS user."""

    def _two_calls(self, user_message, model_id, messages, body):
        self._handle_command("/status")
        yield "one "
        self._handle_command("/status")
        yield "two"

    monkeypatch.setattr(Pipeline, "_pipe_turn", _two_calls)
    ga = pipe.pipe("hi", "m", [], {"user": _user("owui-user-a")})
    gb = pipe.pipe("hi", "m", [], {"user": _user("owui-user-b")})
    for g in (ga, gb, ga, gb):
        next(g)
    seen = [c["headers"].get(HEADER) for c in pipe._rec.calls]
    assert seen == ["owui-user-a", "owui-user-b", "owui-user-a", "owui-user-b"]


def test_a_worker_thread_carries_the_user(pipe, monkeypatch):
    """_post_with_keepalive makes its engine call on a worker thread (§17.201)."""
    def _turn_gen(self, user_message, model_id, messages, body):
        ok, _res = yield from self._post_with_keepalive("http://engine.lab.test:8000/ideate", {"idea": "x"}, 5)
        yield "done" if ok else "failed"

    monkeypatch.setattr(Pipeline, "_pipe_turn", _turn_gen)
    out = _turn(pipe, "hi", {"user": _user("owui-user-c")})
    assert out.endswith("done")
    assert [c["headers"].get(HEADER) for c in pipe._rec.calls] == ["owui-user-c"]


def test_a_disconnect_still_cleans_up_as_the_user(pipe, monkeypatch):
    seen: list = []

    def _turn_gen(self, user_message, model_id, messages, body):
        try:
            yield "first"
            yield "never"
        finally:
            seen.append(self._auth_headers().get(HEADER))

    monkeypatch.setattr(Pipeline, "_pipe_turn", _turn_gen)
    g = pipe.pipe("hi", "m", [], {"user": _user("owui-user-d")})
    next(g)
    g.close()
    assert seen == ["owui-user-d"]


# ── the four small pipelines ────────────────────────────────────────────────

SMALL = {
    "execution_handler": f"/exec status {uuid.UUID(int=1)}",
    "gt_browser": "/gt stats",
    "dag_viewer": f"/dagviz {uuid.UUID(int=2)}",
    "prompt_inspector": f"/prompt list {uuid.UUID(int=3)}",
}


def _load_small(tmp_path: Path, pid: str):
    pdir = tmp_path / "pipelines"
    shutil.copytree(ROOT / "_vendor", pdir / "_vendor", ignore=shutil.ignore_patterns("__pycache__"))
    (pdir / pid).mkdir(parents=True)
    shutil.copy(ROOT / pid / "valves.template.json", pdir / pid / "valves.template.json")
    shutil.copy(ROOT / f"{pid}.py", pdir / f"{pid}.py")
    spec = importlib.util.spec_from_file_location(f"{pid}_17_2960", pdir / f"{pid}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("pid", sorted(SMALL))
def test_each_small_pipeline_sends_the_user(tmp_path, monkeypatch, pid):
    monkeypatch.setenv("SCAFFOLD_API_KEY", "master-key-made-up-never-sent")   # §17.3230 — never read
    monkeypatch.delenv("SCAFFOLD_VALVES_ENV_OVERRIDE", raising=False)
    mod = _load_small(tmp_path, pid)
    rec = _Recorder(MagicMock(status_code=500, text="made-up failure", json=MagicMock(return_value={})))
    monkeypatch.setattr(mod, "_HTTP_SESSION", rec)
    p = mod.Pipeline()
    p.valves.api_key = KEY            # a key the operator typed by hand (nothing collected from an engine here)
    p.pipe(SMALL[pid], "", [], {"user": _user("owui-user-e")})
    assert rec.calls, f"{pid}: the command made no engine call"
    assert all(c["headers"].get(HEADER) == "owui-user-e" for c in rec.calls), rec.calls
    rec.calls.clear()
    p.pipe(SMALL[pid], "", [], {})
    assert rec.calls and all(c["headers"] == {"X-API-Key": KEY} for c in rec.calls), rec.calls


# ── gates: one header helper, one user binding per pipe, no thread that drops the user ───────────────────────

def thread_starts(src: str) -> list[int]:
    """Lines that construct a ``Thread`` (``threading.Thread(...)``, ``_th.Thread(...)``, ``Thread(...)``)."""
    out = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None
            if name == "Thread":
                out.append(node.lineno)
    return out


def api_key_literals(src: str) -> list[int]:
    """Lines whose dict literal has an ``"X-API-Key"`` key (a header set built outside the helper)."""
    out = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Dict):
            for k in node.keys:
                if isinstance(k, ast.Constant) and k.value == "X-API-Key":
                    out.append(node.lineno)
    return out


def unbound_pipes(src: str) -> list[str]:
    """``Pipeline.pipe`` methods that do not bind the OWUI user (``_valves.acting_for`` / ``_valves.stream_for``)."""
    out = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ClassDef) and node.name == "Pipeline":
            for fn in node.body:
                if isinstance(fn, ast.FunctionDef) and fn.name == "pipe":
                    body = ast.unparse(fn)
                    if "_valves.acting_for(" not in body and "_valves.stream_for(" not in body:
                        out.append(fn.name)
    return out


def _sources() -> dict[str, str]:
    return {str(p.relative_to(ROOT)): p.read_text(encoding="utf-8")
            for p in sorted(ROOT.rglob("*.py")) if "__pycache__" not in p.parts}


def test_the_gates_bite_on_a_planted_defect():
    bad = (
        "import threading\n"
        "class Pipeline:\n"
        "    def pipe(self, user_message, model_id, messages, body):\n"
        "        threading.Thread(target=print).start()\n"
        "        return {'X-API-Key': 'k'}\n"
    )
    good = (
        "class Pipeline:\n"
        "    def pipe(self, user_message, model_id, messages, body, __user__=None):\n"
        "        with _valves.acting_for(body, __user__):\n"
        "            return _valves.auth_headers(self.valves)\n"
    )
    assert (thread_starts(bad), api_key_literals(bad), unbound_pipes(bad)) == ([4], [5], ["pipe"])
    assert (thread_starts(good), api_key_literals(good), unbound_pipes(good)) == ([], [], [])


def test_every_pipeline_routes_through_the_one_helper():
    src = _sources()
    assert len(src) > 5 and "scaffold_router.py" in src and "_vendor/_valves.py" in src
    helper = "_vendor/_valves.py"
    threads = {n: thread_starts(s) for n, s in src.items() if n != helper and thread_starts(s)}
    assert threads == {}, f"start threads with _valves.context_thread (it keeps the OWUI user): {threads}"
    assert thread_starts(src[helper]) and len(thread_starts(src[helper])) == 1
    keys = {n: api_key_literals(s) for n, s in src.items() if n != helper and api_key_literals(s)}
    assert keys == {}, f"build engine headers with _valves.engine_headers / auth_headers: {keys}"
    pipes = [n for n in src if "/" not in n]
    assert len(pipes) == 5
    unbound = {n: unbound_pipes(src[n]) for n in pipes if unbound_pipes(src[n])}
    assert unbound == {}, f"pipe() must bind the OWUI user: {unbound}"
