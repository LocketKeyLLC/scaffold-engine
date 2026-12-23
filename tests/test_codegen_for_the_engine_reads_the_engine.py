"""§17.1749 — a CodeGen step writing code for the engine itself is shown the engine, and refused when it reaches for
an engine module, name, setting or package that does not exist.

Live (job 2772acae "Paper-trading research lab in scaffold engine", 2026-10-22): the steps were never shown the engine
and guessed `app.clients.searxng`, `app.utils.searxng`, `settings.SEARXNG_BASE_URL`, `engine.secrets_store`,
`import websocket`, `requests` and `psycopg2` -- each behind try/except, so a wrong guess fell through to a made-up
default. The programs below are cut down from those outputs; names in them are the live ones, the bodies are not.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

import app.modules.execution_agent  # noqa: F401 — load-bearing (real app.database)
from app.modules import engine_source as es

LIVE_BRIEF = {
    "title": "Paper-trading research lab in scaffold engine",
    "description": "Add a paper-trading research lab to the scaffold engine's own codebase so the engine can research, "
                   "propose, and track US stock trades without risking money.",
    "goals": ["Add a paper-trading research lab module to this repository's code that researches, proposes, and "
              "tracks US stock trades using a free Alpaca paper-trading account."],
}

NEWS_CLIENT = '''```python
import requests
from app.config import settings


def _url():
    try:
        return getattr(settings, "SEARXNG_BASE_URL", "http://localhost:8080")
    except Exception:
        return "http://localhost:8080"


def _search(q):
    try:
        from app.clients.searxng import search
        return search(query=q)
    except Exception:
        pass
    try:
        from app.utils.searxng import searxng_search
        return searxng_search(query=q)
    except Exception:
        pass
    return requests.get(_url() + "/search", params={"q": q}).json()
```'''

PAPER_CLIENT = '''```python
import os
from engine.secrets_store import get_secret
PAPER_BASE_URL = os.environ.get("ALPACA_PAPER_BASE_URL", "https://paper-api.alpaca.markets")
```'''

GROUNDED = '''```python
import logging
import httpx
from sqlalchemy import text
from app.config import settings
from app.database import async_session
from app.modules.runner_secrets import values_for
from app.utils.http_clients import get_searxng_client
from alpaca_client import submit_order
from app.modules.paper_lab.risk_controls import check_max_position

logger = logging.getLogger("scaffold")
PAPER_BASE_URL = "https://paper-api.alpaca.markets"


async def news(q):
    r = await get_searxng_client().get(settings.searxng_url + "/search", params={"q": q, "format": "json"})
    return r.json()


async def keys():
    async with async_session() as db:
        return await values_for(db, ["ALPACA_PAPER_KEY_ID"])


def window():
    return settings.lab_proposal_hour
```'''

# what the job's own steps write: T9 `alpaca_client.py`, T11 `risk_controls.py`, and a settings field T2 adds
SIBLINGS = {"alpaca_client", "risk_controls"}
SIBLING_NAMES = {"submit_order", "check_max_position", "lab_proposal_hour"}


# ── which jobs it is for ──────────────────────────────────────────────────────

def test_the_live_brief_targets_the_engine():
    assert es.targets_the_engine(LIVE_BRIEF)
    assert es.targets_the_engine({"description": "Add a dashboard to the scaffold engine itself."})
    assert es.targets_the_engine({"goals": ["Extend the engine's own codebase with a CSV export."]})


@pytest.mark.parametrize("brief", [
    {"title": "VM 110: redeploy engine services", "description": "Redeploy the scaffold-engine on VM 110 at main."},
    {"description": "Build a k3s cluster from old laptops with the AI VM as head, to add compute for the engine."},
    {"description": "Write a Python CLI that renames photos by date.", "goals": ["A tool in its own repository."]},
    {"description": "Configure the VPN kill-switch for CT 105."},
    {}, None,
])
def test_other_jobs_are_left_alone(brief):
    assert not es.targets_the_engine(brief)


# ── the refusal ──────────────────────────────────────────────────────────────

def test_the_live_news_client_is_refused_for_each_guess():
    found = es.unresolved_refs(NEWS_CLIENT, SIBLINGS, SIBLING_NAMES)
    joined = "\n".join(found)
    assert "the engine has no module `app.clients.searxng`" in joined
    assert "the engine has no module `app.utils.searxng`" in joined
    assert "`settings.SEARXNG_BASE_URL`: the engine has no such setting (it has `searxng_url`" in joined
    assert "`import requests`: blocking HTTP" in joined
    assert len(found) == 4, found


def test_a_missing_setting_is_told_what_to_do_and_not_offered_a_stranger():
    """§17.1753 — live (T3's redraft): `getattr(settings, "edgar_user_agent", None) or DEFAULT` was refused, and the
    hint offered `multi_user_enabled` because both contain "user"."""
    found = es.unresolved_refs('```python\nfrom app.config import settings\nua = getattr(settings, "edgar_user_agent", None)\n```')
    assert len(found) == 1 and "`settings.edgar_user_agent`: the engine has no such setting" in found[0]
    assert "multi_user_enabled" not in found[0]
    assert "module constant" in found[0] and "values_for" in found[0]  # §17.1776


def test_an_invented_package_is_refused():
    found = es.unresolved_refs(PAPER_CLIENT, SIBLINGS, SIBLING_NAMES)
    assert found == ["`from engine.secrets_store import …`: `engine` is not installed in the engine"]


def test_a_name_missing_from_a_real_module_is_refused_with_what_it_has():
    found = es.unresolved_refs("```python\nfrom app.modules.runner_secrets import get_secret\n```")
    assert len(found) == 1 and "`app.modules.runner_secrets` has no `get_secret`" in found[0]
    assert "values_for" in found[0]


def test_code_written_against_the_engine_and_its_siblings_passes():
    assert es.unresolved_refs(GROUNDED, SIBLINGS, SIBLING_NAMES) == []


def test_without_the_siblings_their_names_are_refused():
    """The sibling allowance is what makes `from alpaca_client import …` pass -- it is not a blanket pass."""
    found = "\n".join(es.unresolved_refs(GROUNDED))
    assert "`alpaca_client` is not installed" in found
    assert "`settings.lab_proposal_hour`" in found


def test_the_job_own_code_is_read_from_its_steps():
    mods, names = es.job_own_code([
        "Implement Alpaca paper client: Python module `alpaca_client.py` with submit_order",
        "```python\ndef submit_order(symbol, qty):\n    ...\nlab_proposal_hour: int = 8\n```",
    ])
    assert "alpaca_client" in mods and {"submit_order", "lab_proposal_hour"} <= names


def test_non_python_and_unparsable_blocks_are_not_its_business():
    assert es.unresolved_refs("```sql\nSELECT 1;\n```\n```python\ndef broken(:\n```") == []


# ── §17.1754 the engine's capabilities, named ────────────────────────────────

def test_every_name_the_capability_list_promises_exists_in_the_engine():
    """The list is hand-written: when code moves, this fails instead of the list going blind (a gate goes blind when
    code moves)."""
    gone = [(m, n) for c in es.CAPABILITIES for m, names in c["names"].items() for n in names
            if not es._signature_of(m, n)]
    assert gone == []
    assert all(m in es.module_index() for c in es.CAPABILITIES for m in c["names"])


def test_the_live_approval_step_is_shown_the_decision_pause():
    t14 = {"title": "Implement approve-before-run step",
           "prompt_template": "Python module `approval_step.py` with `request_approval(proposal) -> bool`. Reuses the "
                              "engine's existing approve-before-run runner-step pattern."}
    assert [c["name"] for c in es.capabilities_for(t14)][0] == "operator approval (approve-before-run)"
    b = es.block_for(t14)
    assert "async def open_decision_job(db, *, title: str, decisions: list, owner: str | None, on_answer: str | None, start: bool)" in b     # §17.1764
    assert "never input()" in b


def test_a_step_that_names_no_capability_is_shown_none():
    assert es.capabilities_for({"title": "Implement FINRA data client",
                                "prompt_template": "Fetch short interest files and parse them."}) == []


def test_input_in_engine_code_is_refused():
    found = es.unresolved_refs("```python\ndef request_approval(p):\n    return input('approve? ') == 'y'\n```")
    assert len(found) == 1 and "decision pause" in found[0]


def test_a_missing_setting_is_never_offered_a_pydantic_method():
    """§17.1754 — live (T17): `backtest_model_name` was offered `model_copy`, `model_dump`."""
    found = es.unresolved_refs("```python\nfrom app.config import settings\nm = settings.backtest_model_name\n```")
    assert len(found) == 1 and "model_copy" not in found[0] and "model_dump" not in found[0]


# ── §17.1756 a call to an engine function matches its signature ──────────────

# the live T14 (third draft): the decision pause, used -- but its coroutine never awaited
LIVE_T14 = """```python
from app.database import async_session
from app.modules.decision_pause import frame_decision, park_awaiting_decision

async def request_approval(proposal, *, job_id=None):
    brief = str(proposal)
    frame = frame_decision({"key": "paper_trade_approval"}, brief=brief, upstream={"proposal": proposal})
    async with async_session() as db:
        await park_awaiting_decision(db, job_id, "paper_trade_approval", frame)
    return False
```"""


def test_the_live_unawaited_coroutine_is_refused():
    found = [f for f in es.unresolved_refs(LIVE_T14) if "given a" not in f and "executor's own half" not in f]
    assert len(found) == 1 and found[0].startswith(
        "`frame_decision(…)` is `async def` in the engine: `await` it (called bare, it returns a coroutine, not a result)")
    assert found[0].endswith("the signature is `async frame_decision(node: dict, *, brief: str = …, upstream: str = …)`")   # §17.1785


@pytest.mark.parametrize("ok", [
    "frame = await frame_decision({}, brief='b')",
    "t = frame_decision({}, brief='b')\nresult = await t",
    "import asyncio\nres = await asyncio.gather(frame_decision({}), frame_decision({}))",
    "import asyncio\ntask = asyncio.create_task(frame_decision({}))",
    "async def f():\n    return frame_decision({})",
])
def test_a_coroutine_that_is_awaited_or_handed_on_passes(ok):
    src = "```python\nfrom app.modules.decision_pause import frame_decision\n" + ok + "\n```"
    assert es.unresolved_refs(src) == [], ok


def test_a_discarded_coroutine_and_one_passed_as_a_value_are_refused():
    for bad in ("frame_decision({})",
                "await park_awaiting_decision(db, 'j', {'node_key': 'A'}, frame_decision({}))"):
        src = ("```python\nfrom app.modules.decision_pause import frame_decision, park_awaiting_decision\n"
               + bad + "\n```")
        assert any("frame_decision(…)` is `async def`" in f for f in es.unresolved_refs(src)), bad


def test_argument_shapes_are_checked_against_the_real_signature():
    src = ("```python\nfrom app.modules.runner_secrets import values_for\n"
           "async def keys(db):\n"
           "    a = await values_for(db, ['A'], 'extra')\n"
           "    b = await values_for(db, names=['A'])\n"
           "    c = await values_for(db)\n```")
    found = "\n".join(es.unresolved_refs(src))
    assert "takes at most 2 positional argument(s) (db, wanted); it was given 3" in found
    assert "has no parameter `names`" in found
    assert "missing required argument(s) `wanted`" in found


def test_async_generators_and_context_managers_are_not_awaitables():
    shape = es.module_index()["app.database"]["funcs"]["get_db"]
    assert shape["async"] is False                                       # `async def … yield`: iterated, not awaited


def test_the_engines_own_source_passes_its_own_call_check():
    """The engine calls these functions correctly: 50 bare-coroutine calls in it (gather, wait_for, heartbeat wrappers,
    async generators) are the false positives the first version of this check produced."""
    from pathlib import Path
    bad = []
    for p in sorted(es.ENGINE_PKG.rglob("*.py")):
        for f in es.unresolved_refs("```python\n" + Path(p).read_text() + "\n```"):
            if "async def` in the engine" in f or "positional" in f or "has no parameter" in f or "missing required" in f:
                bad.append((p.name, f[:100]))
    assert bad == []


def test_test_code_may_import_the_engines_test_tooling():
    """§17.1757 — live (T22 "Write integration tests"): refused for `import pytest`."""
    src = "```python\nimport pytest\nimport pytest_asyncio\nfrom hypothesis import given\n```"
    assert es.unresolved_refs(src) == []


def test_the_test_tooling_list_matches_requirements_dev():
    from pathlib import Path
    req = es.ENGINE_PKG.parent / "requirements-dev.txt"
    if not req.exists():
        pytest.skip("requirements-dev.txt is not in this image")
    pinned = {line.split("==")[0].strip().lower().replace("-", "_") for line in req.read_text().splitlines()
              if "==" in line and not line.lstrip().startswith("#")}
    tools = {p for p in pinned if p.startswith("pytest") or p in {"hypothesis", "mutmut"}}
    assert tools == set(es.TEST_TOOLING), (tools ^ set(es.TEST_TOOLING))


# ── what the step is shown ───────────────────────────────────────────────────

def test_the_block_shows_the_real_engine():
    b = es.block_for({"title": "Implement news signal client", "prompt_template": "Fetch news via SearXNG."},
                     SIBLINGS)
    assert "async def values_for(db, wanted: list)" in b                       # real signature, read from the source
    assert "names: engine, async_session" in b                           # a module-level name, not only defs
    assert "def get_searxng_client()" in b
    assert "app.modules: " in b and "runner_secrets" in b                 # the package layout
    assert "alpaca_client" in b and "risk_controls" in b                  # the job's own modules
    # §17.2099 — the bound is block_for's own: it fits itself under BLOCK_BUDGET (a fixed 9000/9500 here turned main
    # red twice in 4 days as the engine gained public names; the enlarged-engine test below proves the fit)
    assert len(b) <= es.BLOCK_BUDGET
    assert "left out to fit" not in b                                     # today the whole engine listing fits


_JOB_MODULES = {m: {"node": "T1", "names": set(), "defined": set(), "classes": {}, "returns": {},
                    "funcs": {f"run_{m}": {"required": [], "optional": [], "kwonly": [], "varargs": False,
                                           "varkw": False, "coroutine": True}}}
                for m in ("alpaca_client", "risk_controls")}


def _enlarged_index(real: dict) -> dict:
    """The real engine, grown far past the budget: 400 new packages in the layout and every core module's 14 listed
    signatures ~200 characters long."""
    big = {k: dict(v) for k, v in real.items()}
    for mod in es._CORE:
        big[mod]["public"] = [f"def grown_{i}(" + ", ".join(f"p{j}: int" for j in range(20)) + ")" for i in range(14)]
    for i in range(400):
        big[f"app.grown_package_{i:03d}.grown_module_with_a_long_name"] = {
            "doc": "grown", "names": set(), "public": [], "values": [], "funcs": {}}
    return big


@pytest.mark.parametrize("budget", [es.BLOCK_BUDGET, 6000])
def test_the_block_fits_its_budget_however_large_the_engine_grows(monkeypatch, budget):
    """§17.2099 — block_for keeps itself under its budget by leaving out the least relevant engine listings, and
    names what it left out; the step's own module, the job's modules and the conventions are always shown."""
    real = es.module_index()
    node = {"title": "Implement news_signal_client.py", "prompt_template": "Fetch news via SearXNG.", "tool": "CodeGen"}
    whole = es.block_for(node, SIBLINGS, budget=10 ** 7, modules=_JOB_MODULES)
    monkeypatch.setattr(es, "module_index", lambda: _enlarged_index(real))
    grown = es.block_for(node, SIBLINGS, budget=10 ** 7, modules=_JOB_MODULES)
    assert len(grown) > 3 * es.BLOCK_BUDGET and len(grown) > len(whole)        # the enlarged engine is really over it
    b = es.block_for(node, SIBLINGS, budget=budget, modules=_JOB_MODULES)
    assert len(b) <= budget
    assert "**This step writes `app/modules/news_signal_client.py`**" in b    # the step's own module
    assert "### This job's modules" in b and "alpaca_client: " in b and "risk_controls: " in b
    assert "### Conventions\n" + es.CONVENTIONS in b
    assert "**web search and news (SearXNG)**" in b                           # what the step's text names
    marker = [ln for ln in b.splitlines() if "left out to fit the block's budget" in ln]
    assert len(marker) == 1 and "the layout of `app.utils`" in marker[0] and "more packages" in marker[0]
    assert "`app.model_router`" in marker[0]                                 # the last core module goes first
    if budget == es.BLOCK_BUDGET:
        # the core module the step's text reaches and the engine's own module list outlast the rest
        assert "`app.utils.http_clients` -- " in b and "\n    app.modules: " in b
        assert "`app.utils.http_clients`" not in marker[0]


def test_the_block_is_cut_last_in_first_out_and_its_floor_still_fits():
    """§17.2099 — the last-listed layout line goes first; at every budget each core listing is either shown or named
    as left out; and when even the never-cut pieces exceed the budget the text is still cut to it."""
    node = {"title": "Implement news signal client", "prompt_template": "Fetch news via SearXNG."}
    whole = es.block_for(node, SIBLINGS, budget=10 ** 7)
    last_head = [ln for ln in whole.splitlines() if ln.startswith("    app")][-1].split(":")[0].strip()
    first_cut = es.block_for(node, SIBLINGS, budget=len(whole) - 1)
    assert first_cut.endswith(f"    … left out to fit the block's budget: the layout of `{last_head}`\n")
    assert first_cut.replace(f"    … left out to fit the block's budget: the layout of `{last_head}`\n", "") \
        == whole.replace(next(ln + "\n" for ln in whole.splitlines() if ln.startswith(f"    {last_head}: ")), "")
    for budget in range(len(whole) - 1, 2000, -250):
        b = es.block_for(node, SIBLINGS, budget=budget)
        assert len(b) <= budget
        said = next((ln for ln in b.splitlines() if "left out to fit the block's budget" in ln), "")
        if b.endswith("\n    …\n"):                                     # below the floor: a plain cut, checked below
            continue
        for m in es._CORE:
            assert (f"`{m}` -- " in b) != (f"`{m}`" in said), (budget, m)
    for budget in (1, 5, 50, 300):
        assert len(es.block_for(node, SIBLINGS, budget=budget)) <= budget


def test_the_block_leaves_out_hooks_and_private_modules():
    """§17.2097 — what the engine calls at startup/shutdown or through model_overrides, and an `_x` module, is never
    a step's to import: not listed. What a step does call stays."""
    b = es.block_for({"title": "Implement news signal client", "prompt_template": "Fetch news via SearXNG."},
                     SIBLINGS)
    for hook in ("init_clients", "close_clients", "rebuild_client", "def close_client", "set_runtime_model",
                 "set_runtime_provider", "clear_runtime_model", "clear_runtime_provider"):
        assert hook not in b, hook
    assert "_rag_entry" not in b and "_rag_protocol" not in b and "_measure" not in b
    for kept in ("def get_searxng_client()", "async def values_for(db, wanted: list)", "def get_model(",
                 "async def embed(", "async def set_secret(", "def mask_url_credentials("):
        assert kept in b, kept
    # the hooks still exist in the engine -- only the block leaves them out
    assert any(d.startswith("def init_clients") for d in es.module_index()["app.utils.http_clients"]["public"])


def test_a_hook_is_told_by_its_name_shape():
    keep = ["def get_model(role: str, overrides: dict | None)", "async def embed(text: list | str)",
            "class Settings", "def initialize_thing()", "async def closest_match(x)", "def set_secret(db)"]
    drop = ["def init_clients()", "async def close_clients()", "def rebuild_client(name: str)",
            "def clear_runtime_model(role: str)", "def set_runtime_provider(role: str, provider: str)",
            "def reset_cache()"]
    assert [d for d in keep + drop if es._for_a_step(d)] == keep


def test_settings_are_offered_only_for_a_rare_word_in_the_title():
    assert es.matching_settings({"reddit", "signal", "client"})[:1] == ["reddit_max_posts"]
    assert es.matching_settings({"order", "executor"}) == []              # "order" is common: not offered


# ── the production path ──────────────────────────────────────────────────────

def _session(db):
    f = MagicMock()
    f.return_value.__aenter__ = AsyncMock(return_value=db)
    f.return_value.__aexit__ = AsyncMock(return_value=False)
    return f


async def _run(output: str, brief: dict, *, exec_check: bool = False, node_extra: dict | None = None,
               chat_tokens: int = 1, outputs: list[str] | None = None, job_extra: dict | None = None):
    from app.modules import execution_agent as xa
    db = mock_session(); db.commit = AsyncMock()
    rows = MagicMock(); rows.mappings.return_value.all.return_value = [
        {"node_key": "T9", "title": "Implement Alpaca paper client",
         "description": "", "prompt_template": "Python module `alpaca_client.py`", "output_text": ""}]
    db.execute = AsyncMock(return_value=rows)
    job = AsyncMock(return_value={"id": "job-1", "status": "running", "refined_brief": brief, **(job_extra or {})})
    node = AsyncMock(return_value={
        "id": "node-7", "node_key": "T7", "title": "Implement news signal client", "tool": "CodeGen",
        "prompt_template": "Python module `news_client.py`: fetch news via the engine's SearXNG.", "domain": None,
        "depends_on": [], "assigned_model": None, "retry_count": 0, "last_verification_reason": None,
        **(node_extra or {})})
    captured: dict = {"calls": [], "db": db}
    queue = list(outputs or [])

    async def chat(messages, **kw):
        captured["calls"].append(messages)
        captured["prompt"] = messages[-1]["content"]
        captured["max_tokens"] = kw.get("max_tokens")
        return SimpleNamespace(text=queue.pop(0) if queue else output, success=True, model="m", error=None,
                               tool_calls=None,
                               fallback_used=False, prompt_tokens=1, retries=0,
                               tokens_completion=chat_tokens)   # §17.1986 — ModelResponse's real field name
    set_status = AsyncMock()
    verify = AsyncMock(return_value=("pass", "fine", 0.9))
    with patch.object(xa.settings, "execution_optimize_enabled", False), \
         patch.object(xa.settings, "best_of_n_enabled", False), \
         patch.object(xa.settings, "node_token_streaming_enabled", False), \
         patch.object(xa.settings, "codegen_execution_check_enabled", exec_check), \
         patch.object(xa.settings, "coderunner_url", "http://coderunner:8010" if exec_check else xa.settings.coderunner_url), \
         patch("app.modules.execution_agent.async_session", _session(db)), \
         patch("app.modules.execution_agent._get_job", job), \
         patch("app.modules.execution_agent._get_next_node", node), \
         patch("app.modules.execution_agent._fetch_upstream_outputs", new=AsyncMock(return_value={})), \
         patch("app.modules.execution_agent.fetch_upstream_flagged", new=AsyncMock(return_value=set())), \
         patch("app.modules.execution_agent._fetch_rag_context", new=AsyncMock(return_value="")), \
         patch("app.modules.execution_agent.model_router.chat", new=chat), \
         patch("app.modules.execution_agent._verify_codegen_output", new=verify), \
         patch("app.modules.execution_agent._set_node_status", new=set_status), \
         patch("app.modules.execution_agent._log_execution", new=AsyncMock()):
        try:
            await xa.execute_next_node("job-1")
        except Exception as exc:                                  # the persistence tail is not under test
            captured["raised"] = exc
    reasons = [str(c.kwargs.get("verification_reason") or "") for c in set_status.call_args_list]
    return captured, reasons, verify


@pytest.mark.asyncio
async def test_the_executor_shows_the_engine_and_fails_the_live_guess():
    captured, reasons, verify = await _run(NEWS_CLIENT, LIVE_BRIEF)
    assert "## The engine's own code (read from the running engine, §17.1749)" in captured["prompt"]
    hit = [r for r in reasons if "§17.1749" in r]
    assert hit and "app.clients.searxng" in hit[0], reasons
    verify.assert_not_awaited()                                   # refused before the LLM verifier is spent


@pytest.mark.asyncio
async def test_the_executor_leaves_another_jobs_code_alone():
    captured, reasons, verify = await _run(NEWS_CLIENT, {"description": "Write a news CLI.", "goals": ["A CLI."]})
    assert "§17.1749" not in captured["prompt"]
    assert not [r for r in reasons if "§17.1749" in r]
    verify.assert_awaited()
