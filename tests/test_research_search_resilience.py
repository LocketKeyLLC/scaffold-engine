"""§17.983-984 — search that returns nothing must say WHY, and planning must
use the same hardened path as everything else.

Both found by the §17.982 end-to-end run against the live box.

The engine's entire research capability was inert and nothing said so. SearXNG
answered HTTP 200 with zero results for every query because every default engine
was suspended:

    brave      Suspended: too many requests
    duckduckgo CAPTCHA
    google     Suspended: access denied
    startpage  Suspended: CAPTCHA

`unresponsive_engines` is in that same response and appeared NOWHERE in the
codebase, so "search is down" and "nothing matched" were indistinguishable —
which is why §17.976 found 19 guided steps with zero sources and no failure
logged against any of them. SearXNG was also the one dependency /health never
checked, because the container's own healthcheck proves only that it listens.

Measured against the live instance at that moment: `bing` returned 10 results
for the same query the default set returned 0 for.
"""
import inspect

import pytest


# ── §17.984 — planning used the blocked default set, with no fallback ─────

def test_planning_search_uses_the_curated_engines_not_categories():
    """§17.712 hardened execution_agent and §17.729 hardened
    assist_research_lib. gt_extractor — the one PLANNING uses — was never done,
    so it still asked for `categories=general`: the broad default set, which is
    both flood-prone and exactly the set that gets CAPTCHA'd.

    §17.2221 — planning now goes through the one search
    (`research_extractors.searxng_search`); the rule is checked there."""
    from app.modules import gt_extractor, research_extractors

    assert "searxng_search(" in inspect.getsource(gt_extractor.search_searxng)
    src = inspect.getsource(research_extractors.searxng_search)
    assert '"categories"' not in src
    assert "_engines_for_category" in src


def test_planning_search_retries_on_empty():
    from app.modules import research_extractors

    src = inspect.getsource(research_extractors.searxng_search)
    assert "SEARXNG_FALLBACK_ENGINES" in src
    # The retry must be conditional on empty, or every query costs two calls.
    # Anchored on the USE, not the import — the name appears in both, and
    # indexing the first occurrence catches the import line instead.
    assert src.index("if not results:") < src.rindex("SEARXNG_FALLBACK_ENGINES")


def test_no_caller_is_left_on_categories_general():
    """The sweep — this pattern has now been fixed three times in three
    modules, which is how it survived in the fourth."""
    from app.modules import assist_research_lib, execution_agent, gt_extractor

    for mod in (gt_extractor, execution_agent, assist_research_lib):
        src = inspect.getsource(mod)
        for line in src.splitlines():
            s = line.strip()
            if '"categories": "general"' in s and not s.startswith("#"):
                raise AssertionError(f"{mod.__name__}: {s}")


# ── §17.983 — an empty result names the suspended engines ────────────────


def test_an_empty_search_logs_the_suspended_engines():
    """§17.2221 — every caller (research, planning, execution, assist) goes
    through `research_extractors.searxng_search`; the outage line lives there."""
    from app.modules import research_extractors

    src = inspect.getsource(research_extractors.searxng_search)
    assert "unresponsive_engines" in src
    assert "suspended_engines" in src


def test_the_empty_log_is_a_warning_not_an_info():
    """`results=0` was already logged at INFO and read as ordinary. The whole
    point is that this one is not ordinary."""
    from app.modules import research_extractors

    src = inspect.getsource(research_extractors.searxng_search)
    i = src.index("searxng_empty")
    assert "logger.warning" in src[max(0, i - 120):i]


# ── §17.983 — /health watches the search backend now ─────────────────────


def _healthz_client(status: int = 200):
    from unittest.mock import AsyncMock, MagicMock

    resp = MagicMock()
    resp.status_code = status
    resp.text = "OK"
    client = MagicMock()
    client.get = AsyncMock(return_value=resp)
    return client


@pytest.mark.asyncio
async def test_health_reports_degraded_when_every_engine_is_suspended():
    """§17.2178 — the engines' state comes from what a REAL search recorded, not from a search of its own."""
    from unittest.mock import patch

    from app import health
    from app.modules.research_extractors import _engines_for_category, note_engine_health

    asked = _engines_for_category("general")
    note_engine_health(asked, [[e, "Suspended: too many requests" if e == "brave" else "CAPTCHA"]
                               for e in asked.split(",")])
    client = _healthz_client()
    with patch("app.utils.http_clients.get_searxng_client", return_value=client):
        out = await health._check_searxng()
    assert out["status"] == "degraded"
    assert any(d[0] == asked.split(",")[0] for d in out["suspended_engines"])
    assert out["engines_observed_age_s"] is not None
    assert "hint" in out


@pytest.mark.asyncio
async def test_health_reports_degraded_when_the_backbone_is_cooling_down():
    """Engines that failed three real searches in a row cool down; with fewer than the floor left, degraded."""
    from unittest.mock import patch

    from app import health
    from app.modules.research_extractors import _engines_for_category, note_engine_health

    asked = _engines_for_category("general")
    for _ in range(3):
        note_engine_health(asked, [[e, "timeout"] for e in asked.split(",")])
    note_engine_health(asked.split(",")[0], [])          # one recovers: still below the floor of two
    with patch("app.utils.http_clients.get_searxng_client", return_value=_healthz_client()):
        out = await health._check_searxng()
    assert out["status"] == "degraded" and len(out["cooling_engines"]) == len(asked.split(",")) - 1


@pytest.mark.asyncio
async def test_health_reports_up_when_results_come_back():
    from unittest.mock import patch

    from app import health
    from app.modules.research_extractors import _engines_for_category, note_engine_health

    note_engine_health(_engines_for_category("general"), [])
    with patch("app.utils.http_clients.get_searxng_client", return_value=_healthz_client()):
        out = await health._check_searxng()
    assert out["status"] == "up"


@pytest.mark.asyncio
async def test_health_is_up_before_any_search_has_run():
    from unittest.mock import patch

    from app import health

    with patch("app.utils.http_clients.get_searxng_client", return_value=_healthz_client()):
        out = await health._check_searxng()
    assert out["status"] == "up" and out["engines_observed_age_s"] is None


@pytest.mark.asyncio
async def test_a_searxng_that_answers_healthz_with_an_error_is_down():
    from unittest.mock import patch

    from app import health

    with patch("app.utils.http_clients.get_searxng_client", return_value=_healthz_client(502)):
        out = await health._check_searxng()
    assert out["status"] == "down" and out["http_status"] == 502


@pytest.mark.asyncio
async def test_health_never_raises_on_a_dead_backend():
    from unittest.mock import MagicMock, patch

    from app import health

    client = MagicMock()
    client.get.side_effect = RuntimeError("connection refused")
    with patch("app.utils.http_clients.get_searxng_client", return_value=client):
        out = await health._check_searxng()
    assert out["status"] == "down"
    assert "error" in out


def test_searxng_is_in_the_health_payload():
    """It was the one dependency /health never watched — the container reports
    healthy because its own check proves only that it is listening."""
    from app import health

    src = inspect.getsource(health.build_health_response)
    assert '"searxng": searxng' in src


def test_a_degraded_backend_does_not_flip_the_top_level_status():
    """§17.171 precedent: a sidecar's state is surfaced, not escalated. A
    suspended engine set is degraded research, not a dead engine."""
    from app import health

    src = inspect.getsource(health.build_health_response)
    i = src.index('"searxng": searxng')
    # The status computation must not consider it.
    tail = src[i:]
    assert 'searxng' not in tail.split('"status"')[-1][:400]


# ---------------------------------------------------------------------------
# §17.985 — the probe must report on the engines research ACTUALLY queries,
# and must not eat the container healthcheck's budget.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_health_probes_the_engine_set_research_actually_queries():
    """§17.985 — it sent a bare /search with NO `engines`, i.e. the default set
    §17.984 had just stopped using, so it graded engines no caller queries.

    §17.2178 — and then it searched that set itself, every 300 s: 98% of all
    search traffic, keeping brave/mojeek/stackoverflow rate-limited. It now asks
    SearXNG's `/healthz` (no upstream engine) and grades the set research
    queries from research's own searches.
    """
    from unittest.mock import patch

    from app import health
    from app.modules.research_extractors import CATEGORY_ENGINES, _GENERAL_BACKBONE

    client = _healthz_client()
    with patch("app.utils.http_clients.get_searxng_client", return_value=client):
        out = await health._check_searxng()

    # §17.3480 — plus SearXNG's own /config (which engines it LOADED); neither asks an upstream engine
    assert [c.args[0] for c in client.get.await_args_list] == ["/healthz", "/config"]
    assert all("params" not in c.kwargs for c in client.get.await_args_list)  # no query, no engines: nothing upstream
    assert out["engines"] == [e for e in CATEGORY_ENGINES.get("general", _GENERAL_BACKBONE).split(",") if e]


def test_the_health_probe_never_searches():
    """§17.2178 — the probe's source names no `/search` request at all."""
    from app import health

    src = inspect.getsource(health._check_searxng)
    assert '"/search"' not in src and '"q":' not in src


@pytest.mark.asyncio
async def test_health_probe_is_bounded_by_a_total_budget():
    """§17.985 — httpx applies `timeout=` PER PHASE, so a slow connect plus a
    slow read can exceed it. Measured with searxng paused, the old 8.0 per-phase
    timeout put /health at 8.03s against the healthcheck's 10s budget.
    """
    import asyncio as _a
    from unittest.mock import MagicMock, patch

    from app import health

    async def _never_answers(*a, **kw):
        await _a.sleep(30)

    client = MagicMock()
    client.get = _never_answers
    with patch("app.utils.http_clients.get_searxng_client", return_value=client), \
            patch.object(health, "_SEARXNG_PROBE_BUDGET_S", 0.05):
        out = await _a.wait_for(health._check_searxng(), timeout=5)

    assert out["status"] == "down"
    assert "timeout" in out["error"]


def test_health_probe_runs_concurrently_with_the_other_checks():
    """§17.985 — it was `await _check_searxng()` AFTER the gather, so its
    latency ADDED to the endpoint rather than overlapping."""
    from app import health

    src = inspect.getsource(health.build_health_response)
    # §17.2940 — the key-less liveness branch has its own 3-probe gather first; this is about the full one
    gathers = [g[:g.index("return_exceptions=True")] for g in src.split("await asyncio.gather(")[1:]]
    gather = next(g for g in gathers if "_check_redis()" in g)
    assert "_check_searxng()" in gather, "probe must be gathered, not awaited after"
    assert "searxng = await _check_searxng()" not in src


def test_health_probe_hint_does_not_overclaim():
    """§17.985 — the old hint asserted "research will return nothing until this
    clears", which the live run disproved: both callers retry on the wider
    SEARXNG_FALLBACK_ENGINES net, a superset of the backbone this probes."""
    from app import health

    src = inspect.getsource(health._check_searxng)
    assert "research will return nothing until this clears" not in src


@pytest.mark.asyncio
async def test_health_probe_error_string_has_no_dangling_colon():
    """§17.985 — several httpx errors carry an empty str(), which rendered in
    the operator's face as a bare "ReadTimeout: "."""
    from unittest.mock import MagicMock, patch

    import httpx

    from app import health

    client = MagicMock()
    client.get = MagicMock(side_effect=httpx.ReadTimeout(""))
    with patch("app.utils.http_clients.get_searxng_client", return_value=client):
        out = await health._check_searxng()
    assert out["status"] == "down"
    assert out["error"] == "ReadTimeout"


# ── §17.988 — every SearXNG path applies the §17.729 relevance gate ──────


def test_no_searxng_caller_is_left_without_the_relevance_gate():
    """The sweep, by DISCOVERY rather than by a hand-kept list.

    `relevant_search_results` documents itself as defending "every SearXNG
    path against keyword-matcher pollution". It did not: `gt_extractor` — the
    one feeding PLANNING — never called it, which is the same module and the
    same function family §17.984 found missing the curated engine list. A
    hard-coded list of modules is how a fifth copy survives four fixes, so
    this walks the package and asks every module that queries SearXNG.
    """
    import pathlib

    # §17.2178 — `_check_searxng` no longer searches at all (it asks /healthz), so
    # nothing is exempt: a module that issues a /search must gate its results.
    exempt: set[str] = set()

    app_dir = pathlib.Path(inspect.getsourcefile(
        __import__("app.modules.gt_extractor", fromlist=["x"]))).parent.parent
    offenders = []
    for path in sorted(app_dir.rglob("*.py")):
        src = path.read_text()
        # A module that issues a SearXNG /search query must also gate results.
        if "get_searxng_client" not in src or '"/search"' not in src:
            continue
        rel = str(path.relative_to(app_dir.parent))
        if rel in exempt:
            continue
        if "relevant_search_results" not in src:
            offenders.append(rel)
    assert not offenders, (
        "these modules query SearXNG but never apply the §17.729 relevance "
        f"gate: {offenders}")


def test_the_gate_drops_keyword_matcher_junk():
    """The live failure, as data: with four of five engines suspended, `bing`
    keyword-matched the LEADING word of the query and returned an electronics
    retailer and two dictionaries for a markdown-to-PDF question."""
    from app.modules.research_extractors import relevant_search_results

    query = "best local markdown to pdf libraries for python cpu"
    results = [
        {"title": "Best Buy | Official Online Store",
         "content": "Shop Best Buy for electronics, computers, appliances"},
        {"title": "BEST Definition & Meaning - Merriam-Webster",
         "content": "The meaning of BEST is excelling all others."},
        {"title": "BEST | English meaning - Cambridge Dictionary",
         "content": "BEST definition: of the highest quality"},
        {"title": "GitHub - jgm/pandoc: Universal markup converter",
         "content": "Pandoc converts markdown to pdf and many other formats"},
    ]
    kept = relevant_search_results(query, results)
    assert len(kept) == 1, [r["title"] for r in kept]
    assert kept[0]["title"].startswith("GitHub - jgm/pandoc")


def test_the_gate_is_applied_on_both_the_primary_and_fallback_paths():
    """The 0-results fallback re-queries a WIDER engine net — the one most
    likely to return junk — so gating only the primary would leak it back in."""
    from app.modules import research_extractors

    src = inspect.getsource(research_extractors.searxng_search)
    assert "relevant_search_results(" in src
    # §17.2221 — one `_kept` filter (the gate + the caller's keep), applied to both answers.
    assert "results = _kept(raw)" in src and "fb_kept = _kept(fb_raw)" in src, (
        "expected the gate on both the primary query and the fallback re-query")


# ── §17.991 — the probe must not be a share of the load it watches ──────


@pytest.mark.asyncio
async def test_the_probe_reuses_a_recent_reading_instead_of_requerying():
    """§17.985 pointed the probe at the same engine backbone research uses, and
    a FAILED search is not cached by SearXNG — so every /health poll became five
    real upstream engine requests. Measured on this box: `duckduckgo: engine
    timeout` fired every 15s around the clock (4.6/min) with the engine
    completely idle, which is what `brave: too many requests` and startpage's
    hour-long CAPTCHA suspension were responding to. After: 0.0/min.
    """
    from unittest.mock import AsyncMock, MagicMock, patch

    from app import health

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"results": [{"url": "x"}], "unresponsive_engines": []}
    client = MagicMock()
    client.get = AsyncMock(return_value=resp)

    with patch("app.utils.http_clients.get_searxng_client", return_value=client):
        first = await health._check_searxng()
        for _ in range(9):
            again = await health._check_searxng()

    assert [c.args[0] for c in client.get.await_args_list].count("/healthz") == 1, (
        "ten polls must cost ONE probe, not ten")
    assert first["status"] == again["status"] == "up"
    # The age of the reading is reported, so a cached value is never mistaken
    # for a live one.
    assert "cached_age_s" not in first
    assert "cached_age_s" in again


@pytest.mark.asyncio
async def test_the_cached_reading_expires():
    """A frozen cache would be worse than none — /health would report a stale
    `up` through a real outage."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from app import health

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"results": [{"url": "x"}], "unresponsive_engines": []}
    client = MagicMock()
    client.get = AsyncMock(return_value=resp)

    with patch("app.utils.http_clients.get_searxng_client", return_value=client), \
            patch.object(health, "_SEARXNG_PROBE_TTL_S", 0.0):
        await health._check_searxng()
        await health._check_searxng()

    assert [c.args[0] for c in client.get.await_args_list].count("/healthz") == 2, "an expired reading must be re-probed"


@pytest.mark.asyncio
async def test_a_failure_is_cached_too_so_an_outage_is_not_hammered():
    """The pathological case: an engine outage makes every probe fail, and an
    uncached failure path would re-query hardest exactly when the engines are
    least able to answer."""
    from unittest.mock import MagicMock, patch

    from app import health

    client = MagicMock()
    client.get = MagicMock(side_effect=RuntimeError("connection refused"))
    with patch("app.utils.http_clients.get_searxng_client", return_value=client):
        first = await health._check_searxng()
        again = await health._check_searxng()

    assert first["status"] == "down"
    assert client.get.call_count == 1, "a failed probe must not be retried per poll"
    assert again["status"] == "down"
