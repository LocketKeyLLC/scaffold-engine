# app/modules/paper_lab_schedule.py
"""§17.2041 — the paper lab's recurring runs: what the scheduler starts, in the order the lab's design reads.

Live (§17.2000, main's tree): 10 of the lab's 28 delivered modules were imported by nothing. The six ingesters never
ran, so the point-in-time store the daily signal batch reads stayed empty; the weekly re-evaluation never ran, so a
losing strategy was never paused; nothing recorded the day-start equity the batch needs (every run aborted "No
day-start equity recorded"); an approved proposal waited for a manual POST; and no snapshot ever wrote the P&L and
metrics rows the dashboard draws. The lab's own answers (job 2772acae): a daily batch before the US open; Form 4
weighted heaviest, then 13F and Congress, with FINRA, news and Reddit as context; approve every order; a losing
backtest pauses the strategy and asks.

Runs (registered by `paper_wire_engine_entry_module.install`, on the engine's one APScheduler):

  - `run_daily_ingestion` (weekdays 11:00 UTC, before the 13:00 batch): Form 4 for the allow-list's companies,
    Congress members' periodic transaction reports (§17.2970), FINRA daily short volume, news for a rotating slice of the allow-list, Reddit.
  - `run_scheduled_daily_batch` (the existing 13:00 job): records the day-start equity from the paper account, then
    proposes unless the strategy is paused.
  - `run_eod_snapshot` (weekdays 21:30 UTC, after the close): per-position P&L with the account's own cash and
    equity, then the performance metrics row.
  - `run_weekly` (Saturdays 12:00 UTC): 13F holdings (filed quarterly), FINRA's weekly ATS totals (§17.2044) and
    the strategy re-evaluation.

Every part needing a secret the operator has not stored is reported ``unavailable`` with the secret's name and the
run goes on: one source never stops the others, and nothing here raises to the scheduler."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

import httpx
from sqlalchemy import text

from app.database import async_session
from app.modules.decision_pause import WITHDRAWN_KEEP, WITHDRAWN_KEY
from app.modules.job_state import TERMINAL_JOB_STATUSES, sql_status_list, transition
from app.modules.operator_ask import answer_handler, answer_of, decision, open_decision_job
from app.modules.paper_13f_holdings_ingestion import ingest_13f_holdings, issuer_tickers
from app.modules.paper_alpaca_paper_client import (
    ALPACA_API_KEY_SECRET_NAME,
    ALPACA_SECRET_KEY_SECRET_NAME,
    AlpacaPaperClient,
    AlpacaSecretsMissingError,
)
from app.modules.paper_congressional_trade_ingestion import SENATE_CONSENT_NAME, ingest_congress_ptrs
from app.modules.paper_daily_signal_proposal_batch import run_daily_batch
from app.modules.paper_day_start_equity_recording import record_day_start_equity
from app.modules.paper_edgar_form_4_ingestion import SEC_USER_AGENT_SECRET, ingest_form_4_filings
from app.modules.paper_finra_data_ingestion import ingest_finra_ats_weekly, ingest_finra_files
from app.modules.paper_news_ingestion import ingest_news_batch
from app.modules.paper_p_l_calculator import calculate_pnl
from app.modules.paper_performance_metrics_calculator import get_performance_metrics
from app.modules.paper_reddit_ingestion import RedditSecretsMissingError, ingest_reddit_posts
from app.modules.paper_risk_control_module import ALLOW_LIST
from app.modules.paper_weekly_strategy_re_evaluation import (
    BACKTEST_FAILED,
    LOSING,
    NO_METRICS,
    POSITIVE,
    SECRETS_MISSING,
    re_evaluate_strategy,
)
from app.modules.runner_secrets import stored_names, values_for

logger = logging.getLogger("scaffold")

SCHEDULE_MODULE = "app.modules.paper_lab_schedule"

#: the scheduler's job ids and times (UTC), next to the existing `paper_daily_batch` at 13:00
DAILY_INGEST_JOB_ID = "paper_daily_ingest"
DAILY_INGEST_TRIGGER = {"trigger": "cron", "day_of_week": "mon-fri", "hour": 11, "minute": 0}
EOD_SNAPSHOT_JOB_ID = "paper_eod_snapshot"
EOD_SNAPSHOT_TRIGGER = {"trigger": "cron", "day_of_week": "mon-fri", "hour": 21, "minute": 30}
WEEKLY_JOB_ID = "paper_weekly"
WEEKLY_TRIGGER = {"trigger": "cron", "day_of_week": "sat", "hour": 12, "minute": 0}

#: SEC's ticker -> CIK list (the Form 4 ingester takes a CIK); fetched with the SEC user agent
SEC_COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_USER_AGENT_TEMPLATE = "PaperTradingScaffold Research {email}"
#: 13F filers watched (the brief: "watch other AI/people"); a filer's CIK, zero-padded as EDGAR's submissions URL wants
THIRTEEN_F_FILERS: dict[str, str] = {"Berkshire Hathaway": "0001067983"}
#: bounded per run: SEC asks for <= 10 requests/s and the ingesters sleep 0.5 s per request
FORM4_FILINGS_PER_COMPANY = 5
#: news searches per run, rotating through the allow-list (SearXNG's engines rate-limit a burst)
NEWS_TICKERS_PER_DAY = 10
NEWS_RESULTS_PER_TICKER = 10

#: the strategy-pause question (a code-opened decision; the options are the code's)
RESUME, KEEP_PAUSED = "Resume trading", "Keep paused"
STRATEGY_DECISION_KEY = "paper_strategy"
STRATEGY_HANDLER = f"{SCHEDULE_MODULE}:handle_strategy_answer"
#: §17.2080 — the lab waits on the Alpaca keys: no backtest can run, so there is no strategy question to ask. Held in
#: `system_flags` (durable, like the engine's other one-row flags), set by the weekly run and cleared by the first
#: weekly run whose backtest gets past the keys.
STRATEGY_BLOCKED_FLAG = "paper_strategy_blocked_on_keys"
#: §17.2107 — where the engine writes down that it withdrew a strategy question asked on a backtest that never ran
STRATEGY_WITHDRAWN_MARK = "strategy_question_withdrawn"
ALPACA_KEYS = [ALPACA_API_KEY_SECRET_NAME, ALPACA_SECRET_KEY_SECRET_NAME]

OK, UNAVAILABLE, FAILED = "ok", "unavailable", "failed"


def _status(state: str, detail: Any) -> dict[str, Any]:
    return {"status": state, "detail": detail}


async def _guarded(name: str, run: Callable[[], Awaitable[Any]]) -> dict[str, Any]:
    """Run one part; a missing secret is ``unavailable``, any other failure ``failed``. Never raises."""
    try:
        out = _status(OK, await run())
    except (RedditSecretsMissingError, AlpacaSecretsMissingError) as exc:
        out = _status(UNAVAILABLE, str(exc))
    except Exception as exc:  # noqa: BLE001 - one source never stops the others
        logger.warning('event="paper_lab_part_failed" part=%s error=%r', name, exc)
        out = _status(FAILED, repr(exc))
    logger.info('event="paper_lab_part" part=%s status=%s', name, out["status"])
    return out


def _previous_weekday(day: date) -> date:
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def news_tickers(day: date, tickers: Optional[list[str]] = None) -> list[str]:
    """The allow-list slice searched on ``day``: NEWS_TICKERS_PER_DAY names, moving on each day, every name in turn."""
    names = sorted(tickers if tickers is not None else ALLOW_LIST)
    if len(names) <= NEWS_TICKERS_PER_DAY:
        return names
    start = (day.toordinal() * NEWS_TICKERS_PER_DAY) % len(names)
    return [names[(start + i) % len(names)] for i in range(NEWS_TICKERS_PER_DAY)]


async def _sec_contact_email() -> Optional[str]:
    async with async_session() as db:
        return (await values_for(db, [SEC_USER_AGENT_SECRET])).get(SEC_USER_AGENT_SECRET) or None


def _sec_unavailable() -> dict[str, Any]:
    return _status(UNAVAILABLE, f"the operator secret {SEC_USER_AGENT_SECRET} is not stored yet "
                                "(SEC asks every request to name a contact)")


async def _company_ciks(client: Any, headers: dict[str, str], tickers: list[str]) -> dict[str, int]:
    """``{ticker: cik}`` for the allow-list names SEC lists (an ETF trust may not file Form 4 at all)."""
    response = await client.get(SEC_COMPANY_TICKERS_URL, headers=headers)
    response.raise_for_status()
    by_ticker = {str(row.get("ticker", "")).upper(): int(row["cik_str"])
                 for row in (response.json() or {}).values() if isinstance(row, dict) and row.get("cik_str")}
    out: dict[str, int] = {}
    for ticker in tickers:
        cik = by_ticker.get(ticker.upper()) or by_ticker.get(ticker.upper().replace(".", "-"))
        if cik:
            out[ticker] = cik
    return out


async def _company_titles(client: Any, headers: dict[str, str], tickers: list[str]) -> dict[str, str]:
    """§17.2675 — ``{ticker: SEC company title}`` for the allow-list names SEC lists (13F holdings name issuers)."""
    response = await client.get(SEC_COMPANY_TICKERS_URL, headers=headers)
    response.raise_for_status()
    by_ticker = {str(row.get("ticker", "")).upper(): str(row.get("title") or "")
                 for row in (response.json() or {}).values() if isinstance(row, dict)}
    wanted = {t.upper() for t in tickers} | {t.upper().replace(".", "-") for t in tickers}
    return {t: title for t, title in by_ticker.items() if t in wanted and title}


async def _ingest_form_4(client: Any, email: str) -> dict[str, Any]:
    headers = {"User-Agent": SEC_USER_AGENT_TEMPLATE.format(email=email)}
    ciks = await _company_ciks(client, headers, sorted(ALLOW_LIST))
    written: dict[str, int] = {}
    errors: dict[str, str] = {}
    for ticker, cik in ciks.items():
        try:
            async with async_session() as db:
                written[ticker] = await ingest_form_4_filings(
                    db, cik, client=client, contact_email=email, max_filings=FORM4_FILINGS_PER_COMPANY)
                await db.commit()
        except Exception as exc:  # noqa: BLE001 - one company never stops the rest
            errors[ticker] = repr(exc)
    return {"companies": len(ciks), "written": sum(written.values()), "errors": errors}


async def _ingest_congress(client: Any, email: Optional[str], now: datetime) -> dict[str, Any]:
    """§17.2970 — Congress PTRs. Issuer names map to allow-list tickers through SEC's titles when the SEC contact
    is stored (a reported ticker needs no name); the Senate is read only once the operator stored their consent."""
    names: dict[str, str] = {}
    if email:
        headers = {"User-Agent": SEC_USER_AGENT_TEMPLATE.format(email=email)}
        try:
            names = issuer_tickers(await _company_titles(client, headers, sorted(ALLOW_LIST)))
        except Exception as exc:  # noqa: BLE001 - a reported ticker still resolves without the name map
            logger.warning('event="paper_congress_names_unavailable" error=%r', exc)
    async with async_session() as db:
        agreed = SENATE_CONSENT_NAME in await stored_names(db, [SENATE_CONSENT_NAME])
        return await ingest_congress_ptrs(client, db, now=now, names=names, senate_agreed=agreed)


async def run_daily_ingestion(*, now: Optional[datetime] = None) -> dict[str, Any]:
    """Fill the point-in-time store before the daily batch reads it. Returns one status per source."""
    now = now or datetime.now(timezone.utc)
    report: dict[str, Any] = {}
    email = await _sec_contact_email()
    async with httpx.AsyncClient(timeout=30.0) as client:
        report["form_4"] = (await _guarded("form_4", lambda: _ingest_form_4(client, email))
                            if email else _sec_unavailable())

        # §17.2970 -- the chambers' periodic transaction reports (was §17.2675's not_implemented): the House
        # Clerk's index + e-filed PTR text, the Senate's eFD once the operator consents; skips counted with reasons
        report["congress"] = await _guarded("congress", lambda: _ingest_congress(client, email, now))

        report["finra"] = await _guarded("finra", lambda: ingest_finra_files(
            source="short_interest", release_dates=[_previous_weekday(now.date())], http_get=client.get,
            symbols=ALLOW_LIST))   # §17.2706 -- the allow-list, as the weekly ATS totals

    async def _news() -> dict[str, int]:
        got = await ingest_news_batch(news_tickers(now.date()), max_results=NEWS_RESULTS_PER_TICKER)
        return {ticker: len(items) for ticker, items in got.items()}
    report["news"] = await _guarded("news", _news)
    report["reddit"] = await _guarded("reddit", ingest_reddit_posts)
    logger.info('event="paper_daily_ingestion" %s',
                " ".join(f"{k}={v['status']}" for k, v in report.items()))
    return report


async def _record_day_start(now: datetime) -> dict[str, Any]:
    client = AlpacaPaperClient()
    try:
        account = await client.get_account()
    finally:
        await client.close()
    async with async_session() as db:
        row_id = await record_day_start_equity(
            db=db, equity=account.equity, cash=account.cash, account_value=account.equity, as_of_ts=now)
    return {"pnl_id": row_id, "equity": str(account.equity)}


async def _is_trading_day(day: date) -> Optional[bool]:
    """§17.2679 — whether the US market trades on ``day`` (Alpaca's calendar); None when the calendar cannot be read
    (the keys not stored, the API down) -- the weekday rule then stands."""
    client = AlpacaPaperClient()
    try:
        days = await client.get_calendar(start=day, end=day)
    except Exception as exc:  # noqa: BLE001 - an unreadable calendar is not a holiday
        logger.info('event="paper_calendar_unavailable" day=%s error=%s', day, type(exc).__name__)
        return None
    finally:
        await client.close()
    return any(str(d.get("date")) == day.isoformat() for d in days)


async def run_scheduled_daily_batch(*, now: Optional[datetime] = None) -> dict[str, Any]:
    """The 13:00 run: the day-start equity first (the batch reads it), then the batch -- unless the strategy is paused.

    §17.2679 -- only on a trading day: the job ran every day, so each Saturday and Sunday wrote a "day-start" pnl row
    with Friday's equity (two 0.0 returns a week in the Sharpe ratio, ~x0.85) and proposed on a closed market; a US
    holiday did the same. A weekend is skipped without asking; a holiday by Alpaca's calendar."""
    now = now or datetime.now(timezone.utc)
    if now.weekday() >= 5:
        return {"skipped": "not a trading day (weekend)", "proposals": 0}
    if await _is_trading_day(now.date()) is False:
        logger.info('event="paper_daily_batch_skipped" day=%s reason=market_holiday', now.date())
        return {"skipped": "not a trading day (market holiday)", "proposals": 0}
    equity = await _guarded("day_start_equity", lambda: _record_day_start(now))
    paused = await strategy_pause()
    if paused:
        logger.info('event="paper_daily_batch_paused" job=%s', paused.get("job_id"))
        return {"day_start_equity": equity, "paused": True, "reason": paused["reason"], "proposals": 0}
    batch = await run_daily_batch(timestamp=now)
    return {"day_start_equity": equity, "paused": False, **batch}


async def _snapshot() -> dict[str, Any]:
    client = AlpacaPaperClient()
    try:
        account = await client.get_account()
    finally:
        await client.close()
    positions = await calculate_pnl(account_cash=account.cash, account_equity=account.equity)
    metrics = await get_performance_metrics()
    return {"positions": len(positions), "account_value": str(account.equity),
            "return_after_costs": str(metrics.get("return_after_costs"))}


async def run_eod_snapshot() -> dict[str, Any]:
    """After the close: the account's P&L row, then the metrics row the dashboard draws."""
    return await _guarded("eod_snapshot", _snapshot)


# ── the strategy pause: a losing backtest pauses and asks ─────────────────────────────────────────────────────────

async def _latest_strategy_question(db: Any) -> Optional[str]:
    """The newest strategy question the operator was asked. §17.2107: one the engine withdrew (asked on a backtest
    that never ran) is not one -- the answer before it stands, as if it had never been asked."""
    row = (await db.execute(text(
        "SELECT id FROM jobs WHERE metadata->>'on_answer' = :h "  # noqa: S608 — STRATEGY_WITHDRAWN_MARK constant
        f"AND metadata->'{STRATEGY_WITHDRAWN_MARK}' IS NULL ORDER BY created_at DESC LIMIT 1"),
        {"h": STRATEGY_HANDLER})).first()
    return str(row[0]) if row else None


async def _blocked_on_keys(db: Any) -> Optional[dict[str, Any]]:
    """§17.2080 — ``{"missing", "since", "reason"}`` while the weekly run found the Alpaca keys not stored."""
    row = (await db.execute(text("SELECT value FROM system_flags WHERE key = :k"),
                            {"k": STRATEGY_BLOCKED_FLAG})).first()
    if not row:
        return None
    value = row[0]
    return json.loads(value) if isinstance(value, str) else dict(value or {})


async def _block_on_keys(db: Any, verdict: dict[str, Any]) -> dict[str, Any]:
    """Record that the lab waits on the keys: once (a WARNING the first time, like the fill stream's
    ``paper_fill_tracker_unavailable``); a later run with the same keys missing writes and logs nothing new."""
    missing = [str(n) for n in verdict.get("missing_secrets") or []]
    held = await _blocked_on_keys(db)
    if held is not None and held.get("missing") == missing:
        logger.debug('event="paper_strategy_still_blocked" missing=%s', ",".join(missing))
        return held
    value = {"missing": missing, "since": (held or {}).get("since") or datetime.now(timezone.utc).isoformat(),
             "reason": f"the Alpaca keys {', '.join(missing)} are not stored (Machines page -> Secrets); no "
                       "backtest can run and trading stays paused until they are"}
    await db.execute(text(
        "INSERT INTO system_flags (key, value, updated_at) VALUES (:k, CAST(:v AS jsonb), now()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()"),
        {"k": STRATEGY_BLOCKED_FLAG, "v": json.dumps(value)})
    await db.commit()
    if held is None:
        logger.warning('event="paper_strategy_blocked" missing=%s: the weekly backtest cannot run until the Alpaca '
                       'keys are stored; trading stays paused and no strategy question is asked',
                       ",".join(missing))
    else:
        logger.info('event="paper_strategy_blocked" missing=%s (was %s)', ",".join(missing),
                    ",".join(held.get("missing") or []))
    return value


async def _unblock(db: Any) -> None:
    gone = (await db.execute(text("DELETE FROM system_flags WHERE key = :k RETURNING key"),
                             {"k": STRATEGY_BLOCKED_FLAG})).first()
    await db.commit()
    if gone:
        logger.info('event="paper_strategy_unblocked": the weekly backtest got past the Alpaca keys')


async def strategy_pause(db: Optional[Any] = None) -> Optional[dict[str, Any]]:
    """``{"job_id", "reason"}`` while the strategy is paused, else None. Paused = the lab waits on the Alpaca keys
    (§17.2080), or the latest strategy question is still open, or the operator answered it "Keep paused"; answered
    "Resume trading" (or never asked) = trading."""
    if db is None:
        async with async_session() as own:
            return await strategy_pause(own)
    job_id = await _latest_strategy_question(db)
    blocked = await _blocked_on_keys(db)
    if blocked is not None:
        return {"job_id": job_id, "reason": blocked.get("reason") or "the Alpaca keys are not stored",
                "blocked_on": blocked.get("missing") or []}
    if job_id is None:
        return None
    answer = await answer_of(db, job_id, STRATEGY_DECISION_KEY)
    if answer is None:
        return {"job_id": job_id, "reason": "the weekly re-evaluation's question is waiting for the operator"}
    if answer.get("choice") == KEEP_PAUSED:
        return {"job_id": job_id, "reason": "the operator chose to keep the strategy paused"}
    return None


def _cause(verdict: dict[str, Any]) -> str:
    """The verdict's cause (§17.2080); a verdict from before it is read from its fields, never guessed losing."""
    if verdict.get("cause"):
        return str(verdict["cause"])
    if not verdict.get("paused"):
        return POSITIVE
    return LOSING if verdict.get("total_return") is not None else NO_METRICS


def _window(verdict: dict[str, Any]) -> str:
    def _day(value: Any) -> str:
        return value.date().isoformat() if isinstance(value, datetime) else str(value or "?")[:10]
    return f"{_day(verdict.get('start_date'))}..{_day(verdict.get('end_date'))}"


def _figure(verdict: dict[str, Any]) -> str:
    return f"{float(verdict['total_return']):+.1%}"


def _question(cause: str, verdict: dict[str, Any]) -> tuple[str, list[str]]:
    """The question and its options, worded from the cause: only a backtest that ran judges the strategy."""
    if cause == LOSING:
        if verdict.get("total_return") is None:
            said = "The weekly backtest loses money"
        else:
            verb = "loses money" if float(verdict["total_return"]) < 0 else "makes no money"
            said = f"The weekly backtest {verb}: it returned {_figure(verdict)} over {_window(verdict)}"
        return f"{said}. Resume trading or keep the strategy paused?", [RESUME, KEEP_PAUSED]
    if cause == POSITIVE:
        figure = (f" (it returned {_figure(verdict)} over {_window(verdict)})"
                  if verdict.get("total_return") is not None else "")
        return f"The weekly backtest is positive again{figure}: resume trading?", [RESUME, KEEP_PAUSED]
    if cause == NO_METRICS and verdict.get("not_run_reason"):
        # §17.2165 -- no bars or no trades: say so, never a figure
        said = f"The weekly backtest was not judged ({verdict['not_run_reason']})"
        until = "a backtest trades"
    elif cause == NO_METRICS:
        said = "The weekly backtest ran but its result has no return figure"
        until = "it does"
    else:  # BACKTEST_FAILED, or a cause this code does not know: never worded as a judgement
        error = verdict.get("error") or "an unknown error"
        said = f"The weekly backtest could not run ({error})"
        until = "the backtest runs"
    return (f"{said}, so the strategy was not judged. Keep trading paused until {until}, or resume trading "
            "without a backtest?", [KEEP_PAUSED, RESUME])


async def _ask(db: Any, verdict: dict[str, Any], cause: str) -> str:
    question, options = _question(cause, verdict)
    detail = (f"{verdict.get('reason', '')}\n\nBacktest window: {verdict.get('start_date')} to "
              f"{verdict.get('end_date')}. While this question is open the daily batch proposes nothing.")
    return await open_decision_job(
        db, title="Paper lab: weekly strategy re-evaluation",
        decisions=[decision(STRATEGY_DECISION_KEY, question, detail, options=options,
                            payload={"total_return": verdict.get("total_return"),
                                     "decision": verdict.get("decision"), "cause": cause,
                                     "error": verdict.get("error"),
                                     "not_run_reason": verdict.get("not_run_reason")})],
        owner="operator", on_answer=STRATEGY_HANDLER)


# ── §17.2107 a question asked on a backtest that never ran is withdrawn, not left for the operator ────────────────

#: the causes under which no backtest produced a figure (§17.2080); LOSING is here only when it carries no figure
_NO_FIGURE_CAUSES = frozenset({BACKTEST_FAILED, NO_METRICS, SECRETS_MISSING, LOSING})


def premise_never_ran(question: str, payload: dict[str, Any]) -> bool:
    """§17.2107 — True when a strategy question's own payload shows its backtest never produced a figure, so it
    judged nothing: no figure and no cause (asked by code older than §17.2080, which worded every paused verdict
    "loses money"), or no figure under a no-figure cause yet worded "loses money". A real figure, or an honest
    no-figure question (§17.2080's "could not run" / "no return figure"), is a question about a fact: kept."""
    if payload.get("total_return") is not None:
        return False
    cause = payload.get("cause")
    if not cause:
        return True
    return str(cause) in _NO_FIGURE_CAUSES and "loses money" in (question or "")


def _jsonish(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def withdraw_false_premise_questions(db: Any, superseded_by: str) -> list[str]:
    """§17.2107 — withdraw every OPEN strategy question whose backtest never ran (`premise_never_ran`).

    Live (server job d5c2fe09, 2026-11-28 12:00 UTC, before §17.2080 deployed): "The weekly backtest loses money:
    resume trading or keep the strategy paused?" asked when the Alpaca keys were not stored and no backtest ran.
    §17.2080 stops new ones, but on its code a weekly run with the keys still missing records the block and returns
    the old question as `open` -- it stayed open forever, and while open "the daily batch proposes nothing" for a
    reason that was never true. The engine closes it, not the operator, and invents no answer: the question node is
    `skipped` (`answer_of` -> choice None, never "Keep paused"), the job `cancelled` with the reason in its
    `error_summary`, the frame cleared into `metadata.decisions_withdrawn` (a late decide is refused with it) and
    `metadata.strategy_question_withdrawn` (`_latest_strategy_question` then skips it). Idempotent: a withdrawn
    question is no longer open. One INFO line per job. Returns the withdrawn job ids; commits each."""
    rows = (await db.execute(text(
        "SELECT j.id, n.title, n.tool_config, j.metadata->'awaiting_decision' AS asked, "  # noqa: S608 — WITHDRAWN_KEY + sql_status_list
        f"       j.metadata->'{WITHDRAWN_KEY}' AS gone "
        "FROM jobs j JOIN dag_nodes n ON n.job_id = j.id AND n.node_key = :k "
        f"WHERE j.metadata->>'on_answer' = :h AND j.status NOT IN ({sql_status_list(TERMINAL_JOB_STATUSES)}) "
        "AND n.status NOT IN ('done', 'skipped') ORDER BY j.created_at"),
        {"k": STRATEGY_DECISION_KEY, "h": STRATEGY_HANDLER})).mappings().all()
    withdrawn: list[str] = []
    for r in rows:
        cfg = _jsonish(r["tool_config"]) or {}
        question = str(r["title"] or "")
        if not premise_never_ran(question, dict(cfg.get("payload") or {})):
            continue
        job_id = str(r["id"])
        now = datetime.now(timezone.utc).isoformat()
        reason = (f"asked before §17.2080 on a backtest that never ran (no return figure), so it judged nothing; "
                  f"superseded by {superseded_by}")
        moved = (await db.execute(text(
            "UPDATE dag_nodes SET status = 'skipped', output_text = :o, status_reason = :o "     # §17.2208
            "WHERE job_id = :j AND node_key = :k AND status NOT IN ('done', 'skipped') RETURNING id"),
            {"o": f"Withdrawn by the engine (§17.2107): {reason}", "j": job_id, "k": STRATEGY_DECISION_KEY})).first()
        prior = await transition(db, job_id, to="cancelled", set_columns={"error_summary": f"Withdrawn: {reason}",
                                                                           "superseded_by": str(superseded_by)},
                                 reason="strategy_question_withdrawn:premise_never_ran") if moved else None
        if prior is None:                   # answered or closed meanwhile: it is the operator's, untouched
            await db.rollback()
            continue
        asked = _jsonish(r["asked"]) or {}
        gone = _jsonish(r["gone"]) or []
        rec = {"node_key": STRATEGY_DECISION_KEY, "frame_id": str(asked.get("frame_id") or ""),
               "title": question, "asked_at": asked.get("asked_at"), "why": "premise_never_ran", "at": now,
               "reason": reason}
        kept = [g for g in (gone if isinstance(gone, list) else []) if isinstance(g, dict)][-(WITHDRAWN_KEEP - 1):]
        await db.execute(text(
            "UPDATE jobs SET metadata = (COALESCE(metadata, '{}'::jsonb) - 'awaiting_decision') "
            "|| CAST(:patch AS jsonb) WHERE id = :j"),
            {"j": job_id, "patch": json.dumps({WITHDRAWN_KEY: [*kept, rec], STRATEGY_WITHDRAWN_MARK: {
                "reason": reason, "superseded_by": superseded_by, "at": now, "was": prior}})})
        await db.commit()
        withdrawn.append(job_id)
        logger.info('event="paper_strategy_question_withdrawn" job=%s was=%s: %s', job_id, prior, reason)
    return withdrawn


async def withdraw_false_premise_questions_on_startup() -> list[str]:
    """§17.2107 — at boot (where a question opened by older code meets the code that reads it): when the Alpaca keys
    are still not stored, the lab's current state is the block on them -- recorded first (trading stays paused, now
    for the true reason), then every open question asked on a backtest that never ran is withdrawn. With the keys
    stored the current state is not known until a backtest runs: the question stays (paused) and the next weekly
    run settles it on its real verdict (`settle_strategy`). Names only -- no secret value is read; fail-soft."""
    try:
        async with async_session() as db:
            stored = await stored_names(db, ALPACA_KEYS)
            missing = [k for k in ALPACA_KEYS if k not in stored]
            if not missing:
                return []
            pending = (await db.execute(text(
                "SELECT 1 FROM jobs WHERE metadata->>'on_answer' = :h "  # noqa: S608 — sql_status_list allow-list
                f"AND status NOT IN ({sql_status_list(TERMINAL_JOB_STATUSES)}) LIMIT 1"),
                {"h": STRATEGY_HANDLER})).first()
            if pending is None:
                return []
            await _block_on_keys(db, {"missing_secrets": missing})
            return await withdraw_false_premise_questions(
                db, f"the lab's state at boot: blocked on the Alpaca keys {', '.join(missing)} not stored "
                    "(no backtest can run; trading stays paused until they are)")
    except Exception as exc:                                  # noqa: BLE001 — boot never stops on it
        logger.error('event="paper_strategy_withdraw_startup_failed" err=%r', exc)
        return []


def _superseded_by(verdict: dict[str, Any], cause: str) -> str:
    if cause == SECRETS_MISSING:
        names = ", ".join(str(n) for n in verdict.get("missing_secrets") or []) or "the Alpaca keys"
        return (f"the weekly run of {datetime.now(timezone.utc).date().isoformat()}: blocked on {names} not stored "
                "(no backtest can run; trading stays paused until they are)")
    return f"the weekly backtest over {_window(verdict)} (cause: {cause})"


async def settle_strategy(verdict: dict[str, Any], db: Optional[Any] = None) -> dict[str, Any]:
    """Act on a weekly verdict. A losing backtest while trading pauses and asks, with the figure; a backtest that
    could not run (or returned no figure) while trading pauses and asks about THAT, never as a judgement; a winning
    one while the operator kept it paused asks whether to resume. One question at a time: an open one is never asked
    again. §17.2080: missing Alpaca keys ask nothing -- the lab is blocked on them (recorded once, trading paused)
    until a weekly run gets past them; the operator's last answer then stands as it was."""
    if db is None:
        async with async_session() as own:
            return await settle_strategy(verdict, own)
    cause = _cause(verdict)
    blocked = await _block_on_keys(db, verdict) if cause == SECRETS_MISSING else None
    # §17.2107 — an open question asked on a backtest that never ran is withdrawn first; this verdict decides afresh
    await withdraw_false_premise_questions(db, _superseded_by(verdict, cause))
    job_id = await _latest_strategy_question(db)
    if blocked is not None:
        return {"asked": None, "blocked": blocked.get("missing") or [],
                **({"open": job_id} if job_id and await answer_of(db, job_id, STRATEGY_DECISION_KEY) is None
                   else {})}
    await _unblock(db)
    answer = await answer_of(db, job_id, STRATEGY_DECISION_KEY) if job_id else {"choice": RESUME}
    if answer is None:
        return {"asked": None, "open": job_id}
    paused = answer.get("choice") == KEEP_PAUSED
    if cause != POSITIVE and not paused:
        return {"asked": await _ask(db, verdict, cause)}
    if cause == POSITIVE and paused:
        return {"asked": await _ask(db, verdict, cause)}
    return {"asked": None}


@answer_handler
async def handle_strategy_answer(job_id: str, node_key: str, answer: dict[str, Any],
                                 payload: dict[str, Any]) -> None:
    """The answer is the state (`strategy_pause` reads it); this records that it came."""
    logger.info('event="paper_strategy_answered" job=%s choice=%s', job_id, answer.get("choice"))


async def run_weekly(*, now: Optional[datetime] = None) -> dict[str, Any]:
    """Saturdays: the quarter's 13F holdings, FINRA's weekly ATS totals, then the strategy re-evaluation and what it
    decides."""
    now = now or datetime.now(timezone.utc)
    report: dict[str, Any] = {}
    # §17.2044 — FINRA's public Query API (no key); the weeks published in the lookback window, each stored once
    async with httpx.AsyncClient(timeout=30.0) as client:
        report["finra_ats"] = await _guarded("finra_ats", lambda: ingest_finra_ats_weekly(
            symbols=sorted(ALLOW_LIST), until=now.date(), http_post=client.post))
    email = await _sec_contact_email()
    if email:
        async def _thirteen_f() -> dict[str, int]:
            out: dict[str, int] = {}
            async with httpx.AsyncClient(timeout=30.0) as client:
                headers = {"User-Agent": SEC_USER_AGENT_TEMPLATE.format(email=email)}
                names = issuer_tickers(await _company_titles(client, headers, sorted(ALLOW_LIST)))
                for name, cik in THIRTEEN_F_FILERS.items():
                    async with async_session() as db:
                        out[name] = await ingest_13f_holdings(cik, db=db, client=client, tickers=names)
            return out
        report["13f"] = await _guarded("13f", _thirteen_f)
    else:
        report["13f"] = _sec_unavailable()

    async def _re_evaluate() -> dict[str, Any]:
        verdict = await re_evaluate_strategy()
        return {"decision": verdict.get("decision"), "cause": verdict.get("cause"), "reason": verdict.get("reason"),
                **await settle_strategy(verdict)}
    report["re_evaluation"] = await _guarded("re_evaluation", _re_evaluate)
    if report["re_evaluation"]["status"] == OK and report["re_evaluation"]["detail"].get("blocked"):
        # §17.2080 — like every other part needing a secret not stored: unavailable, naming it
        report["re_evaluation"] = _status(UNAVAILABLE, report["re_evaluation"]["detail"])
    return report


__all__ = [
    "run_daily_ingestion",
    "run_eod_snapshot",
    "run_scheduled_daily_batch",
    "run_weekly",
    "settle_strategy",
    "strategy_pause",
    "withdraw_false_premise_questions",
    "withdraw_false_premise_questions_on_startup",
]
