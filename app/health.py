"""§17.855 (audit B7) — /health probe logic, extracted from app/main.py.

The endpoint stays registered in main.py (``@app.get("/health")``); this module
holds the ~450-line probe body (``build_health_response``) plus the two advisory
helpers (``_check_reranker_state`` / ``_model_role_warnings``). main.py is the app
wiring, not a giant health function. Behavior-preserving move (§17.855); main.py
re-exports these three names so existing ``from app.main import ...`` imports and
tests keep working.
"""
import asyncio
import logging
import time
from datetime import datetime, timezone

from sqlalchemy import text

from app.config import SWITCHABLE_ROLE_FIELDS, settings
from app.utils.exc_text import describe_exc  # §17.2084
from app.version import engine_identity  # §17.3060

logger = logging.getLogger("scaffold")


def _check_reranker_state(state) -> dict:
    """Sprint X.1: surface lifespan prewarm outcome to /health.

    Status:
      - "up"       — prewarm completed (state.reranker_prewarmed_at set)
      - "down"     — prewarm errored (state.reranker_prewarm_error set)
      - "skipped"  — SCAFFOLD_PREWARM_RERANKER=false at boot
      - "unknown"  — neither flag present (build pre-X.1, or app.state
                     not yet wired). Treated as non-fatal.

    §17.187: also includes ``model`` + ``score_range`` so an operator can
    see (a) which reranker is loaded and (b) what range its scores arrive
    on — every family is scored raw-logit → sigmoid (§17.1124); an
    "unknown family" label flags a MODEL_RERANKER this engine has not
    measured for per-pair cost and golden-set quality.

    Pulled out of health() to keep it directly unit-testable. ``state``
    is the FastAPI app's state object (or any object with the same
    attribute names).
    """
    # §17.187 — score-range surface, populated regardless of prewarm outcome
    # (an operator inspecting a "down" reranker still benefits from knowing
    # which model would have been loaded).
    from app.rerankers import get_score_range_info, reranker_load_failed
    model_name = getattr(settings, "model_reranker", None)
    score_range, _ = get_score_range_info(model_name)
    base = {"model": model_name, "score_range": score_range}

    # §17.812 (audit C4) — the LIVE loader state trumps the prewarm stamp. Prewarm
    # catches no exception when the load merely returns None, so it stamps
    # reranker_prewarmed_at and this would report "up" while the reranker is
    # actually dead and every query silently degraded to RRF-only. If the loader
    # has hard-failed, report down+degraded so /health.warnings fires.
    if reranker_load_failed():
        return {
            **base, "status": "down", "prewarmed": False, "degraded": True,
            "error": "CrossEncoder load failed — RAG on RRF-only fallback (auto-retries)",
        }

    if state is None:
        return {**base, "status": "unknown", "prewarmed": False}
    prewarmed_at = getattr(state, "reranker_prewarmed_at", None)
    elapsed = getattr(state, "reranker_prewarm_elapsed_s", None)
    error = getattr(state, "reranker_prewarm_error", None)
    skipped = getattr(state, "reranker_prewarm_skipped", False)
    if error:
        return {**base, "status": "down", "prewarmed": False, "error": error}
    if skipped:
        return {**base, "status": "skipped", "prewarmed": False}
    if prewarmed_at:
        return {
            **base,
            "status": "up", "prewarmed": True,
            "prewarmed_at": prewarmed_at, "elapsed_s": elapsed,
        }
    return {**base, "status": "unknown", "prewarmed": False}




def _model_role_warnings(pulled: set[str]) -> list[str]:
    """§17.819 (plan 6.2) — models unconfigured/unreachable advisory.

    The settings singleton IS the live effective config (env pins applied at
    boot, DB overrides replayed by load_overrides_into_settings and mutated
    in-place by set_override), so comparing it against the daemon's
    pulled-tag list (already fetched by _check_ollama — no extra call)
    catches a fresh install whose role tags aren't pulled before the first
    job fails on them. Advisory only; points at the connect-models wizard.
    """
    # §17.854 (audit B6) — normalize the ``:latest`` tag both ways, exactly like
    # validate_models does. Without this, MODEL_GENERAL=qwen2.5 with the daemon
    # listing ``qwen2.5:latest`` passed validate_models but /health still warned
    # "tags not pulled" and pointed the operator at the setup wizard — a lying
    # health signal.
    def _pulled(tag: str) -> bool:
        return (
            tag in pulled
            or f"{tag}:latest" in pulled
            or tag.removesuffix(":latest") in pulled
        )
    missing = sorted(
        f"{role}={getattr(settings, role)}"
        for role in SWITCHABLE_ROLE_FIELDS
        if not _pulled(getattr(settings, role))
    )
    out = [
        "model roles reference tags not pulled on the Ollama daemon: "
        + ", ".join(missing)
        + " — pull them (ollama pull <tag>) or open the connect-models "
        "wizard at /ui/#/setup"
    ] if missing else []
    # §17.1623 — the engine pulls cloud tags itself; when the daemon refused,
    # say what it said (read-only: the last attempt's record, no pull here).
    from app.modules.cloud_role_tags import dead_tags, last_failures, roles_naming
    for tag, err in sorted(last_failures().items()):
        if any(m.endswith(f"={tag}") for m in missing):
            out.append(f"the engine's pull of cloud tag {tag} was refused by Ollama: {err}")
    # §17.1624 — a LISTED cloud tag Ollama refuses (retired models stay listed);
    # the record is the reaper's last probe, never a call from this view.
    for tag, err in sorted(dead_tags().items()):
        if _pulled(tag):
            out.append(f"cloud tag {tag} is listed but Ollama refuses it ({err}) — "
                       f"re-point {', '.join(roles_naming(tag))}")
    return out




# §17.985 — total wall-clock budget for the SearXNG probe. The orchestrator's
# container healthcheck is `curl -f /health` with a 10s timeout, so the probe
# must stay well inside it: /health was ~76ms before this check existed and a
# hung searxng took it to 8.03s. Also gathered with the other probes (not
# awaited after them), so this is overlap, not addition.
_SEARXNG_PROBE_BUDGET_S = 5.0

# §17.991 — how long a probe result is reused. /health is polled roughly every
# 15s here (container healthcheck + the SPA), and §17.985 pointed the probe at
# the SAME engine backbone research uses. A FAILED search is not cached by
# SearXNG, so every poll became five real upstream engine requests — ~28,800 a
# day, around the clock, even with the engine completely idle. That is load the
# engines answer with 403/429, and it is why `brave` reported "too many
# requests" and `startpage` sat on an hour-long CAPTCHA suspension.
#
# A degraded-engine signal does not need 15-second resolution. One real probe
# per 5 minutes cuts the probe's own contribution by ~95%; the age of the
# reading is reported so nobody mistakes a cached value for a live one.
#
# §17.2178 — and it still searched: `q=healthcheck` across the backbone every 300 s was 98% of all search traffic,
# and kept brave/mojeek/stackoverflow rate-limited. The probe now asks SearXNG's own `/healthz` (no upstream engine
# is touched) and reads the engines' state from what REAL research searches recorded
# (`research_extractors.engine_health_snapshot`). Being free, it can be fresher: 60 s.
_SEARXNG_PROBE_TTL_S = 60.0
_searxng_probe_cache: dict = {"at": 0.0, "result": None}


async def _searxng_loaded_engines(budget_s: float) -> set[str] | None:
    """§17.3480 — the engine names SearXNG loaded, from its ``/config``; ``None`` when it cannot say in ``budget_s``."""
    if budget_s <= 0:
        return None
    try:
        from app.utils.http_clients import get_searxng_client
        resp = await asyncio.wait_for(get_searxng_client().get("/config", timeout=budget_s), timeout=budget_s)
        if resp.status_code != 200:
            return None
        engines = resp.json().get("engines")
        if not isinstance(engines, list):
            return None
        return {str(e["name"]) for e in engines if isinstance(e, dict) and e.get("name")}
    except Exception as e:  # noqa: BLE001 — advisory; the probe reports what it knows
        logger.info("searxng_config_unreadable: %s", type(e).__name__)
        return None


async def _check_searxng() -> dict:
    """§17.983 — SearXNG was the one dependency /health never watched.

    Found by the §17.982 end-to-end run: every engine suspended, every query
    returning HTTP 200 with zero results, and the container reporting `healthy`
    because its own healthcheck only proves the process is listening. The
    engine's entire research capability had been silently inert — §17.976's 19
    guided steps with no sources, planning research at `results_found=0`, and a
    DAG built with no research at all — with no signal anywhere.

    Liveness is not the useful question for a metasearch proxy; whether its
    ENGINES answer is. `degraded` rather than `down` because the process is up
    and a suspension usually clears on its own, and because §17.171 already
    established that a sidecar's state must not flip the top-level status.

    §17.985 — the probe asked for the DEFAULT engine set (no `engines` param),
    which is the flood-prone, CAPTCHA'd set §17.984 had just stopped using. So
    it reported on engines no caller queries any more. Measured live, same
    query, same minute: default set 0 results, `_engines_for_category("general")`
    10 — /health said `degraded` + "research will return nothing until this
    clears" while planning research was returning `results_found=30`. Since some
    engine in that rotation is nearly always suspended, that also pinned the
    check at `degraded` more or less permanently — on the one signal the triage
    path says to read first. It now probes the set research ACTUALLY queries.

    The hint is softened to match what a suspended primary set really means:
    `search_searxng` / `_search_queries` both retry on the wider
    SEARXNG_FALLBACK_ENGINES net (a superset), so a degraded backbone is
    "research is running on the fallback", not "research is dead".
    """
    import time as _t

    # §17.991 — serve a recent reading rather than re-querying live engines on
    # every poll. The probe must not be a meaningful share of the load it exists
    # to watch.
    _now = _t.monotonic()
    _cached = _searxng_probe_cache.get("result")
    if _cached is not None and (_now - _searxng_probe_cache["at"]) < _SEARXNG_PROBE_TTL_S:
        return {**_cached, "cached_age_s": int(_now - _searxng_probe_cache["at"])}

    out: dict = {"status": "unknown", "latency_ms": 0}
    t0 = _t.monotonic()
    try:
        from app.utils.http_clients import get_searxng_client
        from app.modules.research_extractors import engine_health_snapshot
        # §17.985 — bounded by an OUTER wait_for, not just httpx's timeout:
        # httpx applies `timeout=` PER PHASE (connect/read/write/pool), so a
        # slow connect followed by a slow read can exceed it. Measured with
        # searxng paused, the old 8.0 per-phase timeout put /health at 8.03s
        # against the container healthcheck's 10s budget (it was ~76ms before
        # the probe existed). One total bound, comfortably inside that.
        # §17.2178 — `/healthz`: SearXNG answering, with NO upstream engine asked.
        resp = await asyncio.wait_for(
            get_searxng_client().get("/healthz", timeout=_SEARXNG_PROBE_BUDGET_S),
            timeout=_SEARXNG_PROBE_BUDGET_S,
        )
        out["latency_ms"] = int((_t.monotonic() - t0) * 1000)
        if resp.status_code != 200:
            out["status"] = "down"
            out["http_status"] = resp.status_code
            _searxng_probe_cache.update(at=_now, result=out)
            return out
        # §17.2178 — the engines' state as REAL research searches found it (the set research actually queries,
        # §17.985): engines cooling down after repeated failures, and the last search's unresponsive list.
        # §17.3480 — the engines SearXNG actually LOADED (its own /config; no upstream engine is asked). One it
        # never loaded is silently dropped from research's explicit engine list, so only this can name it.
        loaded = await _searxng_loaded_engines(_SEARXNG_PROBE_BUDGET_S - (_t.monotonic() - t0))
        snap = engine_health_snapshot("general", loaded=loaded)
        last = snap["last_search"] or {}
        out["engines"] = snap["backbone"]
        out["cooling_engines"] = snap["cooling"]
        out["missing_engines"] = snap["missing"]
        out["suspended_engines"] = (last.get("suspended") or [])[:6]
        out["engines_observed_age_s"] = last.get("age_s")
        # §17.2221 — SearXNG itself refused/failed the last real search (every
        # search path now records this through research_extractors.searxng_search).
        if last.get("error"):
            out["last_search_error"] = last["error"]
        out["status"] = "degraded" if snap["degraded"] else "up"
        if last.get("error"):
            out["hint"] = (f"the last search got no answer from SearXNG ({last['error']}) — "
                           "research, planning and assist searches return nothing until it clears")
        elif out["status"] == "degraded":
            out["hint"] = ("the primary search engines are suspended or "
                           "CAPTCHA'd — research is falling back to the wider "
                           "engine net and may return less, or nothing")
        if snap["missing"]:
            out["missing_hint"] = (f"SearXNG has not loaded {', '.join(snap['missing'])} — research asks for them and "
                                   "gets nothing (inactive in its settings.yml, or its setup failed: docker logs searxng)")
    except asyncio.TimeoutError:
        out["latency_ms"] = int((_t.monotonic() - t0) * 1000)
        out["status"] = "down"
        out["error"] = f"timeout after {_SEARXNG_PROBE_BUDGET_S}s"
    except Exception as e:
        out["latency_ms"] = int((_t.monotonic() - t0) * 1000)
        out["status"] = "down"
        # §17.985 — several httpx errors carry an empty str(), which rendered
        # as a bare "ReadTimeout: " with a dangling colon in the operator's face.
        out["error"] = (f"{type(e).__name__}: {e}".rstrip(": ") or type(e).__name__)[:160]
    _searxng_probe_cache.update(at=_now, result=out)
    return out


#: §17.2096 — how long a sim-sidecar reading is reused. /health is polled about
#: every 10 s on the laptop engine (the SPA's 15 s chrome poll per open tab plus
#: the 30 s container healthcheck): measured 2026-12-01, 60 probes of EACH sidecar
#: per 10 min — ~8,600 a day apiece, ~23,000 httpx lines a day — for three
#: services nothing had used that day. A sidecar's state never flips the
#: top-level status (§17.171), so nothing restarts on it; 30 s, one container
#: healthcheck interval, is the resolution an operator reading the dashboard
#: needs. A sidecar going down or coming back shows within 30 s, and a reused
#: reading carries its age (`cached_age_s`, as §17.991's SearXNG probe does) so
#: it is never mistaken for a live one. Up and down are cached alike: a down
#: sidecar costs a connect error, or the 5 s timeout, per probe — the probe that
#: most needs not repeating every 10 s.
_SIDECAR_PROBE_TTL_S = 30.0
_sidecar_probe_cache: dict[str, tuple[float, dict]] = {}
#: §17.2096 — the probe in flight per sidecar, so polls that arrive while it runs
#: await that one probe instead of each starting their own (no stampede when the
#: reading expires under two tabs + the healthcheck). The same shape as §17.2014's
#: `assist_supervised._refreshing`: one task per key, dropped when it finishes.
_sidecar_probe_inflight: dict[str, asyncio.Task] = {}


def clear_sidecar_probe_cache() -> None:
    """§17.2096 — forget every cached sidecar reading (tests)."""
    _sidecar_probe_cache.clear()
    _sidecar_probe_inflight.clear()


async def _probe_sidecar(label: str) -> dict:
    """One live GET /health against a sim sidecar via the shared httpx pool.
    5 s read timeout so a wedged sidecar can't stall /health past its own SLO."""
    t0 = time.monotonic()
    try:
        from app.utils.http_clients import (
            get_ngspice_client, get_verilator_client, get_symbiyosys_client,
        )
        getters = {
            "ngspice": get_ngspice_client,
            "verilator": get_verilator_client,
            "symbiyosys": get_symbiyosys_client,
        }
        client = getters[label]()
        # Relative "/health" — base_url is the sidecar's URL per
        # app/utils/http_clients.py:_build_<name>().
        resp = await client.get("/health", timeout=5.0)
        resp.raise_for_status()
        return {"status": "up", "latency_ms": round((time.monotonic() - t0) * 1000)}
    except Exception:
        return {"status": "down", "latency_ms": round((time.monotonic() - t0) * 1000)}


async def _check_sidecar_cached(label: str) -> dict:
    """§17.2096 — a sim sidecar's reading, probed at most once per `_SIDECAR_PROBE_TTL_S`;
    concurrent callers on a miss share one probe."""
    now = time.monotonic()
    hit = _sidecar_probe_cache.get(label)
    if hit is not None and now - hit[0] < _SIDECAR_PROBE_TTL_S:
        return {**hit[1], "cached_age_s": int(now - hit[0])}
    loop = asyncio.get_running_loop()
    task = _sidecar_probe_inflight.get(label)
    if task is None or task.done() or task.get_loop() is not loop:
        async def _run() -> dict:
            try:
                out = await _probe_sidecar(label)
                _sidecar_probe_cache[label] = (time.monotonic(), out)
                return out
            finally:
                if _sidecar_probe_inflight.get(label) is asyncio.current_task():
                    _sidecar_probe_inflight.pop(label, None)
        task = loop.create_task(_run())
        _sidecar_probe_inflight[label] = task
    # shield: one poll's cancellation (a client that hung up) must not cancel the
    # probe the other waiting polls share.
    return dict(await asyncio.shield(task))


# §17.2603 — the Milvus probe runs on its OWN one-thread executor, and a new probe is not launched while one is
# still running. It used to run on the default executor under wait_for(5 s): a timeout abandons the thread but
# cannot stop it, so with Milvus hung every /health poll parked one more thread in the pool asyncio.to_thread
# shares (the scrypt login verify, …) until it was exhausted.
_MILVUS_PROBE_EXECUTOR = None
_milvus_probe_inflight: dict = {"future": None}


def _milvus_executor():
    global _MILVUS_PROBE_EXECUTOR
    if _MILVUS_PROBE_EXECUTOR is None:
        from concurrent.futures import ThreadPoolExecutor
        _MILVUS_PROBE_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="health-milvus")
    return _MILVUS_PROBE_EXECUTOR


def milvus_probe_busy() -> bool:
    """§17.2603 — a previous Milvus probe's thread has not returned yet (Milvus hung)."""
    fut = _milvus_probe_inflight["future"]
    return fut is not None and not fut.done()


# §17.2603 — the LIVE dependency probes (Postgres, Ollama, Milvus) are shared for ``health_cache_ttl_s`` and each
# computed once (single flight) however many callers poll at the same moment. /health is unauthenticated, so
# without this every poll fanned out to all three. Only those probes are cached, each under its own name: the
# rest of the response (the engine's own rollups — OOM blocks, calibration, warnings) is assembled fresh on every
# call, so a cached answer can never stand in for state the engine changed in between. (A whole-response cache
# did exactly that: two calls 0 s apart with different OOM rows returned the first call's blocks.)
_probe_cache: dict[str, dict] = {}


def clear_health_cache() -> None:
    _probe_cache.clear()


async def probe_cached(name: str, probe) -> dict:
    """§17.2603 — ``await probe()`` behind a per-name TTL cache with single flight."""
    ttl = float(settings.health_cache_ttl_s)
    slot = _probe_cache.setdefault(name, {"at": 0.0, "result": None, "inflight": None})
    if ttl > 0 and slot["result"] is not None and time.monotonic() - slot["at"] < ttl:
        return slot["result"]
    task = slot["inflight"]
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = asyncio.ensure_future(probe())
        slot["inflight"] = task

        def _store(t, _task=task, _slot=slot):
            if _slot["inflight"] is _task:
                _slot["inflight"] = None
            if not t.cancelled() and t.exception() is None:
                _slot.update(at=time.monotonic(), result=t.result())
        task.add_done_callback(_store)
    return await asyncio.shield(task)


def overall_status(pg, ollama, milvus) -> str:
    """§17.2940 — the one top-level verdict, shared by the keyed (full) and the key-less (liveness) body so the
    two can never disagree: healthy = pg+ollama+milvus up; degraded = only Milvus down; else unhealthy. A probe
    that came back as an exception (gather's return_exceptions) counts as down."""
    def _up(r) -> bool:
        return isinstance(r, dict) and r.get("status") == "up"
    if _up(pg) and _up(ollama) and _up(milvus):
        return "healthy"
    if _up(pg) and _up(ollama):
        return "degraded"
    return "unhealthy"


def liveness_body(status: str) -> dict:
    """§17.2940 — what a caller without a valid X-API-Key gets from /health: the verdict and the auth posture, no
    dependency detail (model names, pool URLs, cache sizes, alert destinations and error text are operator data).
    Same keys as the full body so every reader of ``status`` / ``checks`` keeps working; ``detail`` says which."""
    return {
        "status": status,
        "warnings": [],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": {},
        "auth_enabled": not settings.scaffold_auth_disabled,
        "detail": "liveness",
    }


async def build_health_response(app, migration_state, *, detail: bool) -> dict:
    """Build the /health response dict. ``detail`` (§17.2940) is True only for a caller holding a valid key
    (``auth.caller_holds_a_key``); otherwise only the three gating probes run and ``liveness_body`` is returned. ``app`` supplies ``app.state``
    (reranker prewarm); ``migration_state`` is main.py's startup-migration
    result (None when clean). Extracted from the old inline endpoint.

    §17.855 — engine / async_session / get_milvus_client are resolved from
    ``app.main`` at call time (not module-imported here) so the existing
    ``patch("app.main.engine")`` / ``async_session`` / ``get_milvus_client``
    test seams keep working after the move, and so the runtime import can't
    create a cycle (app.main imports THIS module at load)."""
    from app import main as _main
    engine = _main.engine
    async_session = _main.async_session
    get_milvus_client = _main.get_milvus_client
    """Concurrent dependency health check — the liveness body needs no key, the detail does (§17.2940)."""

    async def _check_pg():
        t0 = time.monotonic()
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return {"status": "up", "latency_ms": round((time.monotonic() - t0) * 1000)}
        except Exception:
            return {"status": "down", "latency_ms": round((time.monotonic() - t0) * 1000)}

    async def _check_ollama():
        t0 = time.monotonic()
        try:
            from app.utils.http_clients import get_ollama_client
            client = get_ollama_client()
            resp = await client.get(f"{settings.ollama_base_url}/api/tags", timeout=5.0)
            resp.raise_for_status()
            models = [m["name"] for m in resp.json().get("models", [])]
            out = {"status": "up", "latency_ms": round((time.monotonic() - t0) * 1000), "models_loaded": models}
        except Exception:
            out = {"status": "down", "latency_ms": round((time.monotonic() - t0) * 1000), "models_loaded": []}
        # §17.1727 — the extra Ollama servers the engine spreads its calls over (OLLAMA_POOL_URLS).
        from app.modules import ollama_pool
        if ollama_pool.enabled():
            try:
                out["pool"] = await ollama_pool.status()
            except Exception as exc:
                out["pool"] = {"members": [], "up": 0, "total": len(ollama_pool.pool_urls()), "error": describe_exc(exc)[:120]}
        return out

    async def _check_milvus():
        t0 = time.monotonic()
        try:
            def _sync():
                client = get_milvus_client()
                if client is None:
                    return 0, 0
                colls = client.list_collections()  # pyright: ignore[reportOperatorIssue] — sync MilvusClient (run in an executor); pyright infers the async twin
                entry_count = 0
                if "toon_v2" in colls:  # pyright: ignore[reportOperatorIssue]
                    stats = client.get_collection_stats("toon_v2")
                    entry_count = int(stats.get("row_count", 0))
                return len(colls), entry_count
            if milvus_probe_busy():
                # §17.2603 — the last probe's thread is still stuck in Milvus: do not park another one
                raise TimeoutError("previous milvus probe still running")
            # §17.2940 — "busy" is read from the THREAD's own future, not the asyncio wrapper: the wrapper is
            # completed through its loop, so a loop that closed first left it pending forever and every later
            # probe reported Milvus down (seen as an order-dependent test flake).
            cf = _milvus_executor().submit(_sync)
            _milvus_probe_inflight["future"] = cf
            coll_count, entries = await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(cf)), timeout=5.0)
            return {
                "status": "up",
                "latency_ms": round((time.monotonic() - t0) * 1000),
                "collection_count": coll_count,
                "entry_count": entries,
            }
        except Exception:
            return {
                "status": "down",
                "latency_ms": round((time.monotonic() - t0) * 1000),
                "collection_count": 0,
                "entry_count": 0,
            }

    async def _check_redis():
        cache_stats: dict = {}
        verifier_cache_stats: dict = {}
        rag_cache_stats: dict = {}
        fetch_cache_stats: dict = {}
        try:
            from app.utils.embedding_cache import get_cache
            from app.utils.fetch_cache import get_fetch_cache
            from app.utils.llm_response_cache import get_verifier_cache
            from app.utils.rag_result_cache import get_rag_result_cache
            cache = get_cache()
            cache_stats = cache.stats
            verifier_cache_stats = get_verifier_cache().stats()
            rag_cache_stats = get_rag_result_cache().stats()
            fetch_cache_stats = get_fetch_cache().stats()
            redis_conn = await cache._get_redis()
            await asyncio.wait_for(redis_conn.ping(), timeout=2.0)
            key_count = await asyncio.wait_for(redis_conn.dbsize(), timeout=2.0)
            return ({"status": "up", "keys": key_count},
                    cache_stats, verifier_cache_stats,
                    rag_cache_stats, fetch_cache_stats)
        except Exception:
            return ({"status": "down", "keys": 0},
                    cache_stats, verifier_cache_stats,
                    rag_cache_stats, fetch_cache_stats)

    # §17.171 — sim sidecars. Optional surfaces (ngspice/verilator/symbiyosys);
    # absent or wedged sidecars do NOT degrade overall /health status — they
    # don't block legacy/scaffold workflows — but the operator gets
    # per-sidecar visibility in the checks dict. §17.2096 — a single
    # GET /health (5 s timeout, shared httpx pool) per sidecar per 30 s, reused
    # by every poll in between (`_check_sidecar_cached`, module level).
    async def _check_sidecar(label: str):
        return await _check_sidecar_cached(label)

    async def _check_ngspice():
        return await _check_sidecar("ngspice")

    async def _check_verilator():
        return await _check_sidecar("verilator")

    async def _check_symbiyosys():
        return await _check_sidecar("symbiyosys")

    # Each _check_* wraps its body in try/except Exception and returns a
    # dict on failure, so gather() cannot surface Exception objects from
    # these tasks; ``return_exceptions=True`` is left in only as
    # belt-and-suspenders for BaseException-derived cases (which we'd
    # actually want to propagate, not absorb).
    async def _check_calibration():
        """§17.194 — surface quarterly-calibration cron outcomes on /health.

        Pre-§17.194 calibration state was visible only via the
        ``system_alerts`` table (or via grepping journald for
        ``calibration.*`` events). The audit (AUDIT.md 3.6) flagged this
        as an observability gap — operators reading /health for "is
        anything broken" couldn't see that the quarterly drift-check
        hadn't run in 6 months.

        Status mapping:
          * ``ok``           — most recent ``calibration.*`` alert is
                                ``calibration.ok``
          * ``failed``       — most recent is ``calibration.failed``
          * ``missed``       — most recent is ``calibration.no_fire``
                                (watchdog detected a missed quarterly slot)
          * ``in_progress``  — most recent is ``calibration.started`` with
                                no follow-up yet
          * ``unknown``      — no calibration alerts on record, or DB probe
                                failed. Fail-safe: never crashes /health.
        """
        try:
            async with async_session() as db:
                # §17.611 (audit #40) — cap the query, not just the connect
                # handshake (connect_args timeout only covers connect). A locked
                # system_alerts table would otherwise block unauthenticated
                # /health indefinitely; the except below returns the fail-safe.
                row = await asyncio.wait_for(db.execute(
                    text(
                        "SELECT kind, created_at FROM system_alerts "
                        "WHERE kind LIKE 'calibration.%' "
                        "ORDER BY created_at DESC LIMIT 1"
                    ),
                ), timeout=2.0)
                rec = row.first()
            if rec is None:
                return {"status": "unknown", "last_check_at": None, "last_kind": None}
            kind = rec[0] or ""
            created = rec[1]
            kind_to_status = {
                "calibration.ok": "ok",
                "calibration.failed": "failed",
                "calibration.no_fire": "missed",
                "calibration.started": "in_progress",
            }
            status = kind_to_status.get(kind, "unknown")
            return {
                "status": status,
                "last_check_at": created.isoformat() if created else None,
                "last_kind": kind,
            }
        except Exception as exc:
            # Fail-safe: never break /health on calibration-probe issues.
            logger.debug("health_calibration_probe_failed: %s", exc)
            return {"status": "unknown", "last_check_at": None, "last_kind": None}

    async def _check_oom_alerts():
        """§17.386 — surface §17.161 OOM-kill alerts on /health.

        The §17.161 host-side oom_watcher writes one
        ``system_alerts`` row per Docker OOM event with
        kind='container.oom_killed' and payload.container_name. This
        block rolls them up into a per-container count + most-recent
        timestamp over the configured window so operators see "the
        signal" on /health without grepping system_alerts directly.

        Closes the §17.161 follow-up "oom-history surfacing on /health"
        explicitly logged as deferred at that commit. Mirrors §17.194's
        calibration block in shape (status dict in checks{}) and its
        fail-safe posture (every DB error → empty rollup, never
        crashes /health).

        Window of 0 disables the block (returns {"disabled": True})
        for operators who want the alerts persisted to system_alerts
        but not surfaced on the public /health.
        """
        window_h = settings.oom_alerts_health_window_hours
        if window_h == 0:
            return {"disabled": True, "window_hours": 0}
        try:
            async with async_session() as db:
                # §17.611 (audit #40) — per-query timeout (see _check_calibration).
                rows = await asyncio.wait_for(db.execute(
                    text(
                        "SELECT payload->>'container_name' AS container, "  # noqa: S608 — int()-cast setting
                        "COUNT(*) AS count, MAX(created_at) AS most_recent "
                        "FROM system_alerts "
                        "WHERE kind = 'container.oom_killed' "
                        f"  AND created_at >= NOW() - INTERVAL '{int(window_h)} hours' "
                        "GROUP BY container "
                        "ORDER BY count DESC"
                    ),
                ), timeout=2.0)
                records = rows.mappings().all()
            by_container: dict[str, int] = {}
            most_recent: datetime | None = None
            for r in records:
                name = r["container"] or "<unknown>"
                by_container[name] = int(r["count"] or 0)
                mr = r["most_recent"]
                if mr is not None and (most_recent is None or mr > most_recent):
                    most_recent = mr
            return {
                "window_hours": window_h,
                "total": sum(by_container.values()),
                "most_recent_at": most_recent.isoformat() if most_recent else None,
                "by_container": by_container,
            }
        except Exception as exc:
            logger.debug("health_oom_alerts_probe_failed: %s", exc)
            return {
                "window_hours": window_h,
                "total": 0,
                "most_recent_at": None,
                "by_container": {},
            }

    async def _check_provider_rejections():
        """§17.1139 (ledger L-7) — surface `provider.rejections` alerts on
        /health. The June past-due 403s and the September gemma4 rejections
        were invisible here: /health lists loaded models but never invokes
        one, so a provider refusing every call looked healthy. Same fail-safe
        posture as the OOM blocks: every error → empty rollup."""
        window_m = int(settings.alert_eval_window_minutes) * 2
        try:
            async with async_session() as db:
                rows = await asyncio.wait_for(db.execute(
                    text(
                        "SELECT payload->>'provider' AS provider, payload->>'model' AS model, "  # noqa: S608 — int()-cast setting
                        "payload->>'klass' AS klass, MAX(created_at) AS most_recent, "
                        "MAX((payload->>'count')::int) AS count "
                        "FROM system_alerts "
                        "WHERE kind = 'provider.rejections' "
                        f"  AND created_at >= NOW() - INTERVAL '{window_m} minutes' "
                        "GROUP BY 1, 2, 3 ORDER BY count DESC"
                    ),
                ), timeout=2.0)
                records = rows.mappings().all()
            items = [{"provider": r["provider"], "model": r["model"], "klass": r["klass"],
                      "count": int(r["count"] or 0),
                      "most_recent_at": r["most_recent"].isoformat() if r["most_recent"] else None}
                     for r in records]
            return {"window_minutes": window_m, "total": sum(i["count"] for i in items), "models": items}
        except Exception as exc:
            logger.debug("health_provider_rejections_probe_failed: %s", exc)
            return {"window_minutes": window_m, "total": 0, "models": []}

    async def _check_host_oom_alerts():
        """§17.387 — surface §17.387 host-scope OOM alerts on /health.

        The §17.387 host-side host_oom_watcher writes one
        ``system_alerts`` row per kernel host-OOM event (the kind that
        isn't tied to a docker container — global memory pressure on
        the host) with kind='host.oom_killed' and payload.comm. This
        block rolls them up into a per-comm count + most-recent
        timestamp over the configured window.

        Parallel to ``_check_oom_alerts`` (§17.386) — same shape, same
        fail-safe posture, same window setting. The two alert kinds are
        kept distinct because they correspond to different operator
        actions: container OOM → raise this container's mem_limit;
        host OOM → lower compose mem_limits or buy more RAM.
        """
        window_h = settings.oom_alerts_health_window_hours
        if window_h == 0:
            return {"disabled": True, "window_hours": 0}
        try:
            async with async_session() as db:
                # §17.611 (audit #40) — per-query timeout (see _check_calibration).
                rows = await asyncio.wait_for(db.execute(
                    text(
                        "SELECT payload->>'comm' AS comm, "  # noqa: S608 — int()-cast setting
                        "COUNT(*) AS count, MAX(created_at) AS most_recent "
                        "FROM system_alerts "
                        "WHERE kind = 'host.oom_killed' "
                        f"  AND created_at >= NOW() - INTERVAL '{int(window_h)} hours' "
                        "GROUP BY comm "
                        "ORDER BY count DESC"
                    ),
                ), timeout=2.0)
                records = rows.mappings().all()
            by_comm: dict[str, int] = {}
            most_recent: datetime | None = None
            for r in records:
                comm = r["comm"] or "<unknown>"
                by_comm[comm] = int(r["count"] or 0)
                mr = r["most_recent"]
                if mr is not None and (most_recent is None or mr > most_recent):
                    most_recent = mr
            return {
                "window_hours": window_h,
                "total": sum(by_comm.values()),
                "most_recent_at": most_recent.isoformat() if most_recent else None,
                "by_comm": by_comm,
            }
        except Exception as exc:
            logger.debug("health_host_oom_alerts_probe_failed: %s", exc)
            return {
                "window_hours": window_h,
                "total": 0,
                "most_recent_at": None,
                "by_comm": {},
            }

    def _alert_destinations_safe():
        try:
            from app.observability.alerts import alert_destinations
            return alert_destinations()
        except Exception as exc:
            return {"reaches_someone": None, "error": str(exc)[:120]}

    def _gate_health_safe():
        try:
            from app.modules.assist_gates import gate_health
            return gate_health()
        except Exception as exc:
            return {"status": "unknown", "error": str(exc)[:120]}

    if not detail:
        # §17.2940 — key-less: the three gating probes only (cached + single-flight, §17.2603), nothing else.
        pg, ollama, milvus = await asyncio.gather(
            probe_cached("postgresql", _check_pg), probe_cached("ollama", _check_ollama),
            probe_cached("milvus", _check_milvus), return_exceptions=True,
        )
        return liveness_body(overall_status(pg, ollama, milvus))

    (pg, ollama, milvus, redis_pair, ngspice, verilator, symbiyosys, calibration,
     oom_alerts, host_oom_alerts, searxng, provider_rejections) = await asyncio.gather(
        probe_cached("postgresql", _check_pg), probe_cached("ollama", _check_ollama),     # §17.2603
        probe_cached("milvus", _check_milvus), _check_redis(),
        _check_ngspice(), _check_verilator(), _check_symbiyosys(),
        _check_calibration(), _check_oom_alerts(), _check_host_oom_alerts(),
        # §17.985 — was `await _check_searxng()` AFTER this gather, so its
        # latency ADDED to the endpoint instead of overlapping. Gathered here,
        # a slow searxng costs /health nothing the other probes weren't
        # already spending.
        _check_searxng(),
        _check_provider_rejections(),  # §17.1139
        return_exceptions=True,
    )
    # §17.171 — defensive unpack. If _check_redis raises a BaseException
    # (CancelledError / KeyboardInterrupt), gather() returns the exception
    # object in place of the tuple — the pre-§17.171 code would then crash
    # on tuple-unpack and 500 the /health endpoint, defeating its purpose.
    if isinstance(redis_pair, BaseException):
        logger.warning("health_redis_check_raised_base_exception: %s", describe_exc(redis_pair))
        redis_info = {"status": "down", "keys": 0}
        cache_stats = verifier_cache_stats = rag_cache_stats = fetch_cache_stats = {}
    else:
        redis_info, cache_stats, verifier_cache_stats, rag_cache_stats, fetch_cache_stats = redis_pair
    # The three sidecars likewise return dicts; if gather absorbed a
    # BaseException, surface as 'down' rather than crashing the endpoint.
    for _name, _val in [("ngspice", ngspice), ("verilator", verilator), ("symbiyosys", symbiyosys)]:
        if isinstance(_val, BaseException):
            logger.warning("health_sidecar_check_raised: name=%s err=%s", _name, describe_exc(_val))
    if isinstance(ngspice, BaseException):
        ngspice = {"status": "down", "latency_ms": 0}
    if isinstance(verilator, BaseException):
        verilator = {"status": "down", "latency_ms": 0}
    if isinstance(symbiyosys, BaseException):
        symbiyosys = {"status": "down", "latency_ms": 0}
    # §17.194 — calibration probe; same fail-safe pattern as the sidecars.
    if isinstance(calibration, BaseException):
        logger.warning("health_calibration_check_raised: %s", describe_exc(calibration))
        calibration = {"status": "unknown", "last_check_at": None, "last_kind": None}
    # §17.1139 — provider-rejections probe; same fail-safe pattern.
    if isinstance(provider_rejections, BaseException):
        logger.warning("health_provider_rejections_check_raised: %s", describe_exc(provider_rejections))
        provider_rejections = {"window_minutes": 0, "total": 0, "models": []}
    # §17.386 — oom_alerts probe; same fail-safe pattern.
    if isinstance(oom_alerts, BaseException):
        logger.warning("health_oom_alerts_check_raised: %s", describe_exc(oom_alerts))
        oom_alerts = {
            "window_hours": settings.oom_alerts_health_window_hours,
            "total": 0,
            "most_recent_at": None,
            "by_container": {},
        }
    # §17.387 — host_oom_alerts probe; same fail-safe pattern.
    if isinstance(host_oom_alerts, BaseException):
        logger.warning("health_host_oom_alerts_check_raised: %s", describe_exc(host_oom_alerts))
        host_oom_alerts = {
            "window_hours": settings.oom_alerts_health_window_hours,
            "total": 0,
            "most_recent_at": None,
            "by_comm": {},
        }
    # §17.603 — pg/ollama/milvus were dereferenced (['status']) below WITHOUT
    # the BaseException guard redis/sidecars/probes get above. A per-task
    # BaseException from gather (e.g. a CancelledError) would TypeError-500 the
    # unauthenticated /health — the exact failure those guards were added to
    # prevent. Normalize the same way before building the checks dict.
    if isinstance(pg, BaseException):
        logger.warning("health_pg_check_raised: %s", describe_exc(pg))
        pg = {"status": "down", "latency_ms": 0}
    if isinstance(ollama, BaseException):
        logger.warning("health_ollama_check_raised: %s", describe_exc(ollama))
        ollama = {"status": "down", "latency_ms": 0}
    if isinstance(milvus, BaseException):
        logger.warning("health_milvus_check_raised: %s", describe_exc(milvus))
        milvus = {"status": "down", "latency_ms": 0}
    # §17.985 — same fail-safe guard the other gathered probes get above; a
    # BaseException in place of the dict would TypeError-500 the
    # unauthenticated /health when it is dereferenced downstream (§17.603).
    if isinstance(searxng, BaseException):
        logger.warning("health_searxng_check_raised: %s", describe_exc(searxng))
        searxng = {"status": "down", "latency_ms": 0}
    reranker = _check_reranker_state(getattr(app, "state", None))
    checks = {
        "postgresql": pg, "ollama": ollama, "milvus": milvus,
        "redis": redis_info, "embedding_cache": cache_stats,
        "verifier_cache": verifier_cache_stats,
        "rag_result_cache": rag_cache_stats,
        "fetch_cache": fetch_cache_stats,
        "reranker": reranker,
        # §17.983 — research's search backend. Like the §17.171 sidecars this
        # is surfaced for visibility and does NOT flip the top-level status: a
        # suspended engine set is degraded research, not a dead engine.
        "searxng": searxng,
        # §17.171 — sim sidecars surfaced for operator visibility. Their
        # state does NOT affect the top-level `status` field below: a wedged
        # sidecar leaves /health "healthy" so legacy/scaffold workflows
        # keep working, but the per-sidecar 'down' is visible to anyone
        # who reads the checks dict (make doctor, dashboards, OWUI).
        "ngspice": ngspice,
        "verilator": verilator,
        "symbiyosys": symbiyosys,
        # §17.194 — quarterly calibration cron state. Read-only; advisory.
        # Does NOT affect top-level `status` (a missed calibration window
        # is an operational concern, not a service-degradation signal).
        "calibration": calibration,
        # §17.386 — OOM-event rollup over `oom_alerts_health_window_hours`.
        # Source: §17.161 host-side oom_watcher → system_alerts rows.
        # Read-only; advisory. Does NOT affect top-level `status` — an
        # OOM is post-hoc evidence of a mem_limit miss, not a current
        # service-degradation signal (the container has already been
        # restarted by docker by the time /health reads this).
        "oom_alerts": oom_alerts,
        "provider_rejections": provider_rejections,  # §17.1139
        # §17.387 — host-scope OOM-event rollup, parallel to oom_alerts.
        # Source: §17.387 host-side host_oom_watcher → system_alerts rows
        # with kind='host.oom_killed'. Same fail-safe posture; same
        # no-degradation policy. Distinct block because the operator
        # action differs (host OOM = host-wide pressure, container OOM
        # = per-container mem_limit miss).
        "host_oom_alerts": host_oom_alerts,
        # §17.1085 — the assist fail-safes: registered gates, runs, and any
        # that CRASHED since start (a crashed gate used to vanish inside a
        # fail-soft handler). Degraded when any crashed; does not affect the
        # top-level status — the service is up, one of its guards is not.
        "assist_gates": _gate_health_safe(),
        # §17.2246 — where an alert goes (push vs stored), and whether anyone is told.
        "alerts": _alert_destinations_safe(),
    }
    ollama_up = ollama["status"] == "up"
    status = overall_status(pg, ollama, milvus)

    # §17.446 (Phase B / B5) — advisory warnings. These do NOT change `status`
    # (the gate stays pg+ollama+milvus), but surface conditions an operator
    # reading only the top-level field would otherwise miss: a wedged cache,
    # a down sidecar, or recent OOM kills.
    warnings: list[str] = []
    if migration_state is not None:
        # §17.812 (audit M3) — a startup migration failed; the schema may be
        # partial and paths touching later tables will 500.
        warnings.append(
            f"startup migration FAILED — schema may be partial: "
            f"{migration_state.get('detail')}"
        )
    if redis_info.get("status") != "up":
        warnings.append("redis is down — caching and session memory are degraded")
    if reranker.get("status") not in ("up", "skipped"):
        warnings.append(f"reranker is {reranker.get('status')} — RAG falls back to RRF-only ranking")
    for _name in ("ngspice", "verilator", "symbiyosys"):
        if checks.get(_name, {}).get("status") not in ("up", None):
            warnings.append(f"{_name} sidecar is {checks[_name].get('status')} — EDA jobs will fail")
    if (oom_alerts.get("total") or 0) > 0:
        warnings.append(
            f"{oom_alerts['total']} container OOM event(s) in the last "
            f"{oom_alerts.get('window_hours')}h — check mem_limits"
        )
    for _pr in (provider_rejections.get("models") or [])[:3]:
        warnings.append(
            f"{_pr.get('provider')}/{_pr.get('model')} refused {_pr.get('count')} call(s) "
            f"({_pr.get('klass')}) in the last {provider_rejections.get('window_minutes')}m — "
            "check the provider account / quota; /health cannot invoke a model to tell"
        )
    if (host_oom_alerts.get("total") or 0) > 0:
        warnings.append(
            f"{host_oom_alerts['total']} host OOM event(s) in the last "
            f"{host_oom_alerts.get('window_hours')}h — host-wide memory pressure"
        )
    for _m in ((ollama.get("pool") or {}).get("members") or []) if isinstance(ollama, dict) else []:
        if _m.get("status") != "up":
            warnings.append(f"ollama pool member {_m.get('url')} is down — its calls go to the other servers")
    if ollama_up:
        warnings.extend(_model_role_warnings(set(ollama.get("models_loaded") or [])))
    if isinstance(searxng, dict) and searxng.get("missing_hint"):
        warnings.append(searxng["missing_hint"])
    if checks["alerts"].get("reaches_someone") is False:
        from app.observability.alerts import NO_DESTINATION_WARNING
        warnings.append(NO_DESTINATION_WARNING)

    return {
        "status": status,
        "warnings": warnings,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
        # §17.96 — surface the auth posture so operators (and `make doctor`)
        # can spot a SCAFFOLD_AUTH_DISABLED=true deployment without having
        # to grep boot logs. True means the X-API-Key gate is in force;
        # False means it's bypassed (the explicit opt-out flag is set in
        # the env or .env). This field is intentionally exposed on the
        # unauthenticated /health endpoint — it carries no secret, and the
        # whole point of the surfacing is to catch misconfiguration that
        # an attacker could already detect by trying any non-/health URL.
        "auth_enabled": not settings.scaffold_auth_disabled,
        "detail": "full",  # §17.2940 — a keyed caller
        # §17.3060 — which build this is (deploy_smoke.sh compares the commit to the deployed HEAD); keyed detail only
        "engine": engine_identity(),
    }
