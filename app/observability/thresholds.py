"""Sprint X.26 — push-side X.20 rollup evaluation.

Periodic job (registered by the scheduler) that:

  1. Refreshes the `metrics.py` system-snapshot gauges from the same DB
     queries X.20 already exposes — single source of truth, no drift.
  2. Evaluates three conservative thresholds and emits alerts via
     `app/observability/alerts.emit` when any trip:

        * unresolved errors in the eval window
        * total LLM cost in the eval window
        * any model's p95 latency in the eval window

Thresholds are configurable via env (`alert_*_threshold` settings); the
defaults are the "Conservative" tier. Each alert carries a stable
`dedup_key` so a sustained breach doesn't fan out — the next alert for
the same key fires after `alert_cooldown_seconds` elapses.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

from app.config import settings
from app.database import async_session
from app.utils.savepoint import savepoint
from app.modules import observability_rollups
from app.observability import alerts as _alerts
from app.observability import metrics as _metrics

logger = logging.getLogger("scaffold.thresholds")


# ── Embedding-cache pressure: prior-tick snapshot ───────────────────
#
# §17.132 — the embedding cache's hit / miss / eviction counters are
# monotonic over the process lifetime, so a single read tells us
# nothing about *recent* pressure. This dict holds the previous tick's
# values; each tick subtracts to get the interval rate. Reset on
# orchestrator restart (the cache itself resets too, so the dance is
# consistent). The first tick after restart writes the baseline + emits
# nothing.
_prev_embedding_snapshot: dict[str, int] = {}


def _reset_embedding_snapshot() -> None:
    """Test seam: clear the baseline so the next tick re-establishes it."""
    _prev_embedding_snapshot.clear()


async def refresh_gauges(db) -> int | None:
    """Read snapshot counts and push them to Prometheus gauges.

    Cheap: each query is indexed and bounded by status. Fails open — a
    single bad query logs and the others still update.
    """
    # Jobs by status. Cardinality bounded by JOB_STATUSES (~12 values).
    try:
        async with savepoint(db):  # §17.1132 — a failure here rolls back ONLY this optional work
            rows = await db.execute(text(
                "SELECT status, COUNT(*) AS c FROM jobs GROUP BY status"
            ))
            records = rows.mappings().all()
            # Reset previously-seen statuses to 0 so a status that just emptied
            # out doesn't keep its last value forever.
            from app.utils.best_effort import best_effort
            with best_effort("jobs_by_status_clear_failed", log=logger):   # §17.3290 — a gauge only
                _metrics.jobs_by_status.clear()
            for r in records:
                _metrics.jobs_by_status.labels(status=r["status"] or "unknown").set(int(r["c"] or 0))
    except Exception as exc:
        logger.debug("refresh_jobs_by_status_failed: err=%s", exc)

    try:
        async with savepoint(db):  # §17.1132 — a failure here rolls back ONLY this optional work
            row = await db.execute(text(
                "SELECT COUNT(*) FROM research_sessions WHERE status = 'running'"
            ))
            _metrics.research_sessions_running.set(int(row.scalar() or 0))
    except Exception as exc:
        logger.debug("refresh_research_sessions_running_failed: err=%s", exc)

    # §17.611 (audit #23) — return this count so tick() can hand it to
    # evaluate_thresholds instead of re-running the byte-identical query.
    unresolved_count: int | None = None
    try:
        row = await db.execute(
            text(
                "SELECT COUNT(*) FROM error_logs "
                "WHERE resolved = FALSE "
                "  AND created_at >= NOW() - make_interval(mins => :w)"
            ),
            {"w": settings.alert_eval_window_minutes},
        )
        unresolved_count = int(row.scalar() or 0)
        _metrics.unresolved_errors_window.set(unresolved_count)
    except Exception as exc:
        logger.debug("refresh_unresolved_errors_failed: err=%s", exc)
    return unresolved_count


async def evaluate_thresholds(db, *, unresolved_count: int | None = None) -> dict[str, Any]:
    """Evaluate thresholds, fire alerts where breached, return a summary
    dict for tests + structured logging. Never raises.

    §17.611 (audit #23) — ``unresolved_count`` lets ``tick()`` pass the value
    already computed by ``refresh_gauges`` so the identical count query isn't
    run twice per tick. When None (standalone call), it is queried here.
    """
    window = settings.alert_eval_window_minutes
    summary: dict[str, Any] = {"window_minutes": window, "fired": []}

    # 1. Unresolved errors
    if unresolved_count is not None:
        unresolved = unresolved_count
    else:
        try:
            row = await db.execute(
                text(
                    "SELECT COUNT(*) FROM error_logs "
                    "WHERE resolved = FALSE "
                    "  AND created_at >= NOW() - make_interval(mins => :w)"
                ),
                {"w": window},
            )
            unresolved = int(row.scalar() or 0)
        except Exception as exc:
            logger.debug("threshold_unresolved_query_failed: err=%s", exc)
            unresolved = 0
    summary["unresolved_errors"] = unresolved
    if unresolved >= settings.alert_unresolved_errors_threshold > 0:
        result = await _alerts.emit(
            kind="oncall.errors_unresolved",
            severity="warning",
            message=(
                f"{unresolved} unresolved error_logs row(s) in last {window}m "
                f"(threshold {settings.alert_unresolved_errors_threshold})"
            ),
            payload={"unresolved_count": unresolved, "window_minutes": window},
            dedup_key=f"oncall.errors_unresolved:{window}",
            db=db,
        )
        summary["fired"].append(("oncall.errors_unresolved", result))

    # 2. LLM rollup — cost + p95 latency
    try:
        rollup = await observability_rollups.llm_rollup(
            window_minutes=window, db=db,
        )
    except Exception as exc:
        logger.debug("threshold_llm_rollup_failed: err=%s", exc)
        rollup = {"total_cost_usd": 0.0, "by_model": []}

    cost_usd = float(rollup.get("total_cost_usd") or 0.0)
    # §17.1139 (ledger L-7) — provider rejections per (provider, model).
    rejections: list[dict] = []
    try:
        rejections = await provider_rejections(db, window_minutes=window)
    except Exception as exc:
        logger.debug("threshold_provider_rejections_failed: err=%s", exc)
    summary["provider_rejections"] = rejections
    thr = settings.alert_provider_rejections_threshold
    for r in rejections:
        if thr <= 0 or r["count"] < thr:
            continue
        result = await _alerts.emit(
            kind="provider.rejections",
            severity="warning",
            message=(
                f"{r['provider']}/{r['model']}: {r['count']} call(s) refused in last {window}m "
                f"({r['klass']}) — e.g. {r['sample'][:160]}"
            ),
            payload={**r, "window_minutes": window},
            dedup_key=f"provider.rejections:{r['provider']}:{r['model']}:{window}",
            db=db,
        )
        summary["fired"].append((f"provider.rejections:{r['provider']}:{r['model']}", result))
    summary["total_cost_usd"] = cost_usd
    if cost_usd > settings.alert_cost_window_usd_threshold > 0:
        result = await _alerts.emit(
            kind="cost.window_exceeded",
            severity="warning",
            message=(
                f"LLM cost ${cost_usd:.2f} in last {window}m exceeded "
                f"threshold ${settings.alert_cost_window_usd_threshold:.2f}"
            ),
            payload={
                "total_cost_usd": cost_usd, "window_minutes": window,
                "by_model_top": rollup.get("by_model", [])[:5],
            },
            dedup_key=f"cost.window_exceeded:{window}",
            db=db,
        )
        summary["fired"].append(("cost.window_exceeded", result))

    # 3. p95 latency — emit one alert per (provider, model) breach so
    #    operators can pinpoint which model is slow without parsing
    #    payload arrays. dedup_key carries the (provider, model) tuple
    #    so a sustained breach doesn't spam.
    p95_breaches = []
    threshold_ms = settings.alert_p95_latency_ms_threshold
    if threshold_ms > 0:
        for entry in rollup.get("by_model", []):
            p95 = int(entry.get("latency_ms_p95") or 0)
            if p95 > threshold_ms:
                provider = entry.get("provider") or "unknown"
                model = entry.get("model") or "unknown"
                p95_breaches.append({"provider": provider, "model": model, "p95_ms": p95})
                result = await _alerts.emit(
                    kind="latency.p95_exceeded",
                    severity="warning",
                    message=(
                        f"{provider}/{model} p95 latency {p95}ms exceeded "
                        f"threshold {threshold_ms}ms in last {window}m"
                    ),
                    payload={
                        "provider": provider, "model": model,
                        "p95_ms": p95, "threshold_ms": threshold_ms,
                        "window_minutes": window,
                    },
                    dedup_key=f"latency.p95_exceeded:{provider}:{model}:{window}",
                    db=db,
                )
                summary["fired"].append((f"latency.p95_exceeded:{provider}:{model}", result))
    summary["p95_breaches"] = p95_breaches

    # 4. Embedding-cache pressure. Fires only when BOTH:
    #    (a) interval evictions ≥ alert_embedding_evictions_threshold
    #    (b) interval hit-rate < alert_embedding_hit_rate_floor
    # so cold-start (low hit rate, zero evictions) and steady-state
    # (high hit rate, occasional evictions) both stay silent.
    cache_summary = await _check_embedding_cache_pressure(
        db=db, summary=summary, window_min=window,
    )
    if cache_summary is not None:
        summary["embedding_cache"] = cache_summary

    # 5. §17.2198 — backup age.
    backup = await _check_backup_age(db=db, summary=summary)
    if backup is not None:
        summary["backup"] = backup

    # 6. §17.2247 — free space on the engine's filesystems, and Docker volume sizes.
    disk = await _check_disk_free(db=db, summary=summary)
    if disk is not None:
        summary["disk"] = disk
    volumes = await _check_volume_sizes(db=db, summary=summary)
    if volumes is not None:
        summary["volumes"] = volumes

    # 7. §17.2249 — the nightly evals ran, and passed.
    nightly = await _check_nightly_evals(db=db, summary=summary)
    if nightly is not None:
        summary["nightly_evals"] = nightly

    return summary


_GB = 1024 ** 3   # disk: GiB, as `df -h` prints
_VOL_GB = 1000 ** 3   # volumes: GB, as `docker system df` prints


async def _read_flag(db, key: str) -> dict | None:
    """One ``system_flags`` JSON object, or None when absent / unreadable / not an object. Never raises."""
    try:
        async with savepoint(db):  # §17.1132 — a failure here rolls back ONLY this optional read
            raw = (await db.execute(text("SELECT value FROM system_flags WHERE key = :k"), {"k": key})).scalar()
    except Exception as exc:
        logger.debug("threshold_flag_query_failed: key=%s err=%s", key, exc)
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, dict) else None


def _parse_at(raw: dict) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(raw.get("at") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def measure_disk(paths: list[str], *, statvfs=None) -> list[dict]:
    """§17.2247 — free/total bytes of the filesystem under each path, one row per FILESYSTEM (paths on the same
    device are one row, named by the first). A path that cannot be measured is skipped (logged)."""
    import os

    statvfs = statvfs or os.statvfs
    seen: set = set()
    out: list[dict] = []
    for path in paths:
        try:
            st = statvfs(path)
        except OSError as exc:
            logger.debug("threshold_disk_statvfs_failed: path=%s err=%s", path, exc)
            continue
        dev = (getattr(st, "f_fsid", None), st.f_blocks, st.f_frsize)
        if dev in seen:
            continue
        seen.add(dev)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        if total <= 0:
            continue
        out.append({"path": path, "free_bytes": free, "total_bytes": total,
                    "free_gb": round(free / _GB, 1), "free_pct": round(100.0 * free / total, 1)})
    return out


async def _check_disk_free(*, db, summary: dict[str, Any], statvfs=None) -> dict | None:
    """``disk.free_low`` per filesystem below ``alert_disk_free_min_gb`` or ``alert_disk_free_min_pct``."""
    min_gb, min_pct = settings.alert_disk_free_min_gb, settings.alert_disk_free_min_pct
    if min_gb <= 0 and min_pct <= 0:
        return None
    rows = measure_disk(list(settings.alert_disk_paths or []), statvfs=statvfs)
    low = []
    for r in rows:
        reasons = []
        if min_gb > 0 and r["free_gb"] < min_gb:
            reasons.append(f"{r['free_gb']} GB free < {min_gb:g} GB")
        if min_pct > 0 and r["free_pct"] < min_pct:
            reasons.append(f"{r['free_pct']}% free < {min_pct:g}%")
        if not reasons:
            continue
        low.append(r["path"])
        result = await _alerts.emit(
            kind="disk.free_low", severity="critical" if r["free_pct"] < 5 else "warning",
            message=(f"The filesystem under {r['path']} has {r['free_gb']} GB free of "
                     f"{round(r['total_bytes'] / _GB, 1)} GB ({'; '.join(reasons)}). Docker volumes, images and the "
                     "build cache share it: `make doctor` (Docker disk), `docker system df -v`, `make prune-images`."),
            payload={**r, "min_gb": min_gb, "min_pct": min_pct},
            dedup_key=f"disk.free_low:{r['path']}", db=db,
        )
        summary["fired"].append((f"disk.free_low:{r['path']}", result))
    return {"filesystems": rows, "low": low}


async def _check_volume_sizes(*, db, summary: dict[str, Any], now: datetime | None = None) -> dict | None:
    """``disk.volume_large`` per Docker volume above its limit, from ``system_flags.volume_usage`` (written on the
    host by scripts/record_volume_usage.sh: ``{"at", "volumes": {name: bytes}}``). No record → nothing to judge,
    reported as unmeasured, never an alert (the recorder is not installed; `make doctor` says so)."""
    default = settings.alert_volume_max_gb
    by_name = dict(settings.alert_volume_max_gb_by_name or {})
    if default <= 0 and not any(v > 0 for v in by_name.values()):
        return None
    raw = await _read_flag(db, "volume_usage")
    if raw is None or not isinstance(raw.get("volumes"), dict):
        return {"measured_at": None, "large": []}
    at = _parse_at(raw)
    now = now or datetime.now(timezone.utc)
    out = {"measured_at": at.isoformat() if at else None,
           "age_hours": round((now - at).total_seconds() / 3600, 1) if at else None, "large": []}
    for name, size in sorted(raw["volumes"].items()):
        try:
            size_gb = float(size) / _VOL_GB
        except (TypeError, ValueError):
            continue
        limit = float(by_name.get(name, default))
        if limit <= 0 or size_gb <= limit:
            continue
        out["large"].append(name)
        result = await _alerts.emit(
            kind="disk.volume_large", severity="warning",
            message=(f"Docker volume {name} is {size_gb:.1f} GB (limit {limit:g} GB, measured "
                     f"{at:%Y-%m-%d %H:%M} UTC). " if at else
                     f"Docker volume {name} is {size_gb:.1f} GB (limit {limit:g} GB). ")
                    + "Prune what it keeps (Phoenix: scripts/phoenix_retention.py) or raise "
                      "ALERT_VOLUME_MAX_GB_BY_NAME for it.",
            payload={"volume": name, "size_gb": round(size_gb, 2), "limit_gb": limit,
                     "measured_at": out["measured_at"]},
            dedup_key=f"disk.volume_large:{name}", db=db,
        )
        summary["fired"].append((f"disk.volume_large:{name}", result))
    return out


# §17.2277 — a cooldown no dedup key outlives: the alert fires once per distinct key.
_ONCE_PER_KEY_S = 400 * 86400


async def _check_nightly_evals(*, db, summary: dict[str, Any], now: datetime | None = None) -> dict | None:
    """``evals.nightly_failed`` when the newest nightly eval run (``system_flags.last_nightly_evals``, written by
    scripts/nightly_evals.sh) failed a step; ``evals.nightly_stale`` when it is older than
    ``alert_nightly_evals_max_age_hours``. No record: silent (the timer is not installed). The failed alert fires once
    per run (its key names the run; §17.2277); the stale alert repeats on the normal cooldown until a run lands."""
    raw = await _read_flag(db, "last_nightly_evals")
    if raw is None:
        return {"last_at": None}
    at = _parse_at(raw)
    now = now or datetime.now(timezone.utc)
    failed = [str(f) for f in (raw.get("failed") or [])]
    out = {"last_at": at.isoformat() if at else None,
           "age_hours": round((now - at).total_seconds() / 3600, 1) if at else None,
           "ok": bool(raw.get("ok")) and not failed, "failed": failed}
    if not out["ok"]:
        result = await _alerts.emit(
            kind="evals.nightly_failed", severity="warning",
            message=(f"The nightly evals of {at:%Y-%m-%d %H:%M} UTC failed: {', '.join(failed) or 'unknown step'}. "
                     if at else f"The last nightly evals failed: {', '.join(failed) or 'unknown step'}. ")
                    + f"Logs: {raw.get('log_dir') or '~/.cache/scaffold-nightly'}.",
            payload=out, dedup_key=f"evals.nightly_failed:{out['last_at']}", db=db,
            # §17.2277 — ONE alert per failed run: the key names the run, so the cooldown never expires. With the
            # default 1 h cooldown this re-fired every hour until the next run (4× by 15:00 on 2026-12-07).
            cooldown_seconds=_ONCE_PER_KEY_S,
        )
        summary["fired"].append(("evals.nightly_failed", result))
    max_h = settings.alert_nightly_evals_max_age_hours
    if max_h > 0 and (at is None or (now - at).total_seconds() / 3600 > max_h):
        result = await _alerts.emit(
            kind="evals.nightly_stale", severity="warning",
            message=(f"The nightly evals last ran {out['age_hours']} h ago (limit {max_h} h). Check the timer: "
                     "systemctl --user status scaffold-nightly-evals.timer"),
            payload={**out, "max_age_hours": max_h}, dedup_key="evals.nightly_stale", db=db,
        )
        summary["fired"].append(("evals.nightly_stale", result))
    return out


async def _check_backup_age(*, db, summary: dict[str, Any], now: datetime | None = None) -> dict | None:
    """``backup.stale`` when the newest backup is older than ``alert_backup_max_age_hours`` or none was recorded.

    The record is ``system_flags.last_backup``, written by scripts/backup.sh after a complete backup (the engine
    cannot see .backups). Live 2026-12-05: the newest full backup was 99 days old and nothing said so. A read
    that fails, or a value that is not a backup record, is UNKNOWN and stays silent — only "no row" and "too
    old" fire."""
    max_h = settings.alert_backup_max_age_hours
    if max_h <= 0:
        return None
    try:
        async with savepoint(db):  # §17.1132 — a failure here rolls back ONLY this optional read
            raw = (await db.execute(text("SELECT value FROM system_flags WHERE key = 'last_backup'"))).scalar()
    except Exception as exc:
        logger.debug("threshold_backup_query_failed: err=%s", exc)
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if raw is not None and not isinstance(raw, dict):
        return None
    now = now or datetime.now(timezone.utc)
    at = None
    if raw:
        try:
            at = datetime.fromisoformat(str(raw.get("at") or "").replace("Z", "+00:00"))
        except ValueError:
            return None
    age_h = None if at is None else (now - at).total_seconds() / 3600
    out = {"last_at": at.isoformat() if at else None, "age_hours": None if age_h is None else round(age_h, 1),
           "copied_to": (raw or {}).get("copied_to") or None}
    if age_h is not None and age_h <= max_h:
        return out
    if at is None:
        message = ("No backup has been recorded — run `make backup`, and schedule it with "
                   "scripts/install_backup_timer.sh")
    else:
        message = (f"The newest backup is {(now - at).total_seconds() / 86400:.1f} days old "
                   f"({at:%Y-%m-%d %H:%M} UTC); the limit is {max_h} h. Check the scaffold-backup timer "
                   f"(systemctl --user status scaffold-backup).")
    result = await _alerts.emit(
        kind="backup.stale", severity="warning", message=message,
        payload={**out, "max_age_hours": max_h}, dedup_key="backup.stale", db=db,
    )
    summary["fired"].append(("backup.stale", result))
    return out


async def _check_embedding_cache_pressure(
    *, db, summary: dict[str, Any], window_min: int,
) -> dict[str, Any] | None:
    """Compute interval cache deltas + maybe emit the pressure alert.

    Returns a small audit dict that the caller folds into the tick
    summary, or None when the check is disabled by configuration. Never
    raises — cache stats are best-effort and must never break the tick.
    """
    evict_threshold = settings.alert_embedding_evictions_threshold
    hit_floor = settings.alert_embedding_hit_rate_floor
    if evict_threshold <= 0:
        # Operator disabled the alert. Don't even compute deltas — also
        # do NOT update the snapshot so re-enabling later doesn't carry
        # a stale baseline forward.
        return {"disabled": True}

    try:
        from app.utils.embedding_cache import get_cache
        stats = get_cache().stats
    except Exception as exc:
        logger.debug("threshold_embedding_stats_failed: err=%s", exc)
        return None

    cur = {
        "hits": int(stats.get("hits") or 0),
        "misses": int(stats.get("misses") or 0),
        "evictions": int(stats.get("evictions") or 0),
    }

    if not _prev_embedding_snapshot:
        # First tick of this process. Establish baseline + skip emit.
        _prev_embedding_snapshot.update(cur)
        return {"baseline_established": True, **cur}

    d_hits = max(0, cur["hits"] - _prev_embedding_snapshot.get("hits", 0))
    d_misses = max(0, cur["misses"] - _prev_embedding_snapshot.get("misses", 0))
    d_evictions = max(0, cur["evictions"] - _prev_embedding_snapshot.get("evictions", 0))
    d_total = d_hits + d_misses
    interval_hit_rate = (d_hits / d_total) if d_total > 0 else None

    audit = {
        "delta_hits": d_hits,
        "delta_misses": d_misses,
        "delta_evictions": d_evictions,
        "interval_hit_rate": (
            round(interval_hit_rate, 4) if interval_hit_rate is not None else None
        ),
        "memory_size": int(stats.get("memory_size") or 0),
        "fired": False,
    }

    pressure = (
        d_evictions >= evict_threshold
        and interval_hit_rate is not None
        and interval_hit_rate < hit_floor
    )
    if pressure:
        result = await _alerts.emit(
            kind="cache.embedding_pressure",
            severity="warning",
            message=(
                f"embedding cache: {d_evictions} evictions / interval, "
                f"hit_rate={interval_hit_rate:.2%} below floor "
                f"{hit_floor:.0%} — consider raising "
                f"embedding_cache_memory_size (currently "
                f"{settings.embedding_cache_memory_size})"
            ),
            payload={
                "delta_hits": d_hits, "delta_misses": d_misses,
                "delta_evictions": d_evictions,
                "interval_hit_rate": round(interval_hit_rate, 4),
                "evictions_threshold": evict_threshold,
                "hit_rate_floor": hit_floor,
                "memory_size_current": int(stats.get("memory_size") or 0),
                "memory_size_setting": settings.embedding_cache_memory_size,
                "window_minutes": window_min,
            },
            dedup_key="cache.embedding_pressure",
            db=db,
        )
        audit["fired"] = True
        summary["fired"].append(("cache.embedding_pressure", result))

    # Always update snapshot after eval so the next tick has the latest
    # baseline regardless of whether the alert fired.
    _prev_embedding_snapshot.update(cur)
    return audit


async def tick() -> None:
    """One scheduler tick: refresh gauges + evaluate thresholds. Wrapped
    in a single short-lived async session so the periodic job is
    self-contained.

    Skips silently when ``alert_eval_enabled`` is False so operators can
    register a no-op tick (and revert to pull-only X.20) without removing
    the scheduler entry.
    """
    if not settings.alert_eval_enabled:
        return
    try:
        async with async_session() as db:
            unresolved = await refresh_gauges(db)
            summary = await evaluate_thresholds(db, unresolved_count=unresolved)
            # §17.2278 — summary["fired"] lists every emit ATTEMPT, including ones the cooldown held back (nothing
            # stored or sent). Counted raw, the log read "fired" every 5 min while no alert was written.
            results = [r for _, r in summary.get("fired") or [] if isinstance(r, dict)]
            stored = [k for k, r in summary.get("fired") or [] if isinstance(r, dict) and r.get("emitted")]
            held = sum(1 for r in results if r.get("suppressed"))
            if stored:
                logger.info(
                    'event="threshold_eval_fired" count=%d held=%d kinds=%s window_m=%d',
                    len(stored), held, ",".join(stored), summary["window_minutes"],
                )
            else:
                # INFO (not DEBUG) so the operator has a positive heartbeat
                # at the configured log_level. The APScheduler executor log
                # already proves dispatch happened; this proves the body ran
                # to completion. unresolved/cost surfaced so a clean tick
                # still answers "what did it see?" at a glance.
                logger.info(
                    'event="threshold_eval_clean" window_m=%d held=%d '
                    'unresolved=%d cost_usd=%.4f p95_breaches=%d',
                    summary["window_minutes"], held,
                    int(summary.get("unresolved_errors") or 0),
                    float(summary.get("total_cost_usd") or 0.0),
                    len(summary.get("p95_breaches") or []),
                )
    except Exception as exc:
        # Don't let scheduler tick errors crash the scheduler thread.
        logger.error('event="threshold_tick_failed" err=%s', exc)

# §17.1139 — what the provider said, in five words. Order matters: the first
# match wins, and "auth" must beat "http" so a past-due 403 reads as billing.
_REJECTION_CLASSES: tuple[tuple[str, str], ...] = (
    ("auth", r"past due|payment|unauthori[sz]ed|forbidden|HTTP 40[13]\b|invalid api key|api key"),
    ("quota", r"HTTP 429\b|rate limit|too many requests|quota|usage (?:cap|limit)"),
    ("not_found", r"HTTP 404\b|model .* not found|no such model|pull model"),
    ("outage", r"HTTP 5\d\d\b|bad gateway|service unavailable|overloaded"),
    ("timeout", r"^Timeout|timed? ?out|ReadTimeout"),
    ("unreachable", r"connect|connection refused|name resolution|unreachable|reset by peer"),
)


def classify_provider_error(error: str | None) -> str | None:
    """Return the rejection class for a failed call's error text, or None when
    the failure is not the provider refusing (an empty draw, a validation
    miss, the router's own "no attempt")."""
    if not error:
        return None
    import re as _re
    for klass, pat in _REJECTION_CLASSES:
        if _re.search(pat, error, _re.I):
            return klass
    return None


async def provider_rejections(db, *, window_minutes: int) -> list[dict]:
    """Failed calls in the window whose error says the provider refused,
    grouped by (provider, model): ``[{provider, model, count, klass, sample}]``,
    largest first. Rows without an error text (pre-§17.1139) are not counted."""
    rows = await db.execute(
        text(
            "SELECT provider, model, error, COUNT(*) AS n "
            "FROM llm_call_logs "
            "WHERE success = FALSE AND error IS NOT NULL "
            "  AND created_at >= NOW() - (:w * INTERVAL '1 minute') "
            "GROUP BY provider, model, error"
        ),
        {"w": window_minutes},
    )
    agg: dict[tuple[str, str], dict] = {}
    for r in rows.mappings().all():
        klass = classify_provider_error(r["error"])
        if not klass:
            continue
        key = (r["provider"] or "unknown", r["model"] or "unknown")
        cur = agg.setdefault(key, {"provider": key[0], "model": key[1], "count": 0, "klass": klass, "sample": r["error"] or ""})
        cur["count"] += int(r["n"] or 0)
        if int(r["n"] or 0) > cur.get("_top", 0):
            cur["_top"] = int(r["n"] or 0); cur["klass"] = klass; cur["sample"] = r["error"] or ""
    out = [{k: v for k, v in d.items() if k != "_top"} for d in agg.values()]
    return sorted(out, key=lambda d: -d["count"])
