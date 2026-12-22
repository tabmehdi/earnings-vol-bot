"""Composition root for the live bot: wires concrete adapters into the app services."""

import argparse
import logging
import os
import re
import signal
import sys
import threading
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import FrameType

import requests
from dotenv import load_dotenv

from evbot.adapters.alpaca_market_data import AlpacaMarketData, occ_symbol
from evbot.adapters.alpaca_option_trades import AlpacaOptionTradeHistory
from evbot.adapters.alpaca_trading_calendar import AlpacaTradingCalendar
from evbot.adapters.alphavantage_calendar import AlphaVantageCalendar, FileRules
from evbot.adapters.fred_risk_free_rate import FredRiskFreeRate
from evbot.adapters.http_client import JsonGetter, RequestsJsonHttpClient, TextGetter
from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.adapters.market_clock import MarketClock
from evbot.adapters.parquet_snapshot_store import ParquetSnapshotStore
from evbot.adapters.postgres_replica import PostgresReplica
from evbot.adapters.rate_limiter import TokenBucket
from evbot.adapters.replica_sync import MIGRATIONS, ReplicaWorker, connect
from evbot.app.paper_account import PaperAccount
from evbot.app.quote_audit import (
    AuditReport,
    ContractAudit,
    QuoteAudit,
    SignalAudit,
    summarize,
)
from evbot.app.scanner import MARKET_DATA, QUOTE_FRESHNESS, Scanner, ScanUniverse
from evbot.app.session_report import count_day
from evbot.app.trade_scheduler import TradeScheduler
from evbot.app.trading_bot import NoTradingCalendarError, SessionSettings, TradingBot
from evbot.config import MarketDataConfig, StrategyConfig, load_config
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.market_time import NEW_YORK
from evbot.domain.scans import ScanKind, ScanRecord
from evbot.domain.sessions import SessionRecord
from evbot.domain.signals import FilterResult, ReasonCode, Signal, Verdict
from evbot.domain.snapshots import DataFeeds
from evbot.ports.earnings_calendar import EarningsCalendar
from evbot.ports.errors import MarketClosedError, TradingCalendarError
from evbot.scan_lock import ScanLock
from evbot.strategy.evaluator import SignalEvaluator
from evbot.strategy.fill_model import FillModel, QuoteCheck
from evbot.strategy.filters import (
    AvgVolumeFilter,
    IvRvFilter,
    LiquidityFilter,
    SpreadAvailableFilter,
    TermSlopeFilter,
)
from evbot.strategy.implied_vol import ImpliedVolSolver
from evbot.strategy.metrics import MetricsCalculator
from evbot.strategy.rates import ConstantRate
from evbot.strategy.risk import RiskManager
from evbot.strategy.selection import SpreadSelector
from evbot.strategy.sizing import FixedRiskSizer
from evbot.strategy.verdict import DefaultVerdictPolicy
from evbot.strategy.volatility import YangZhangEstimator

REPORT_TIMINGS = (ReportTiming.BMO, ReportTiming.AMC, ReportTiming.UNKNOWN)
TICKERS_WARNING = (
    "WARNING: these tickers are scanned as if they reported next session, "
    "so verdicts aren't meaningful for names without an upcoming report."
)

logger = logging.getLogger("evbot")


def build_evaluator(config: StrategyConfig) -> SignalEvaluator:
    filters = config.filters
    return SignalEvaluator(
        metrics=MetricsCalculator(
            solver=ImpliedVolSolver(),
            rates=ConstantRate(config.pricing.risk_free_rate),
            volatility=YangZhangEstimator(
                config.metrics.rv_window, config.metrics.trading_days_per_year
            ),
            iv_days=config.metrics.iv_days,
            volume_window=config.metrics.volume_window,
            slope_horizon_days=filters.term_slope_horizon_days,
            max_iv_input_spread_pct=config.metrics.max_iv_input_spread_pct,
        ),
        selector=SpreadSelector(
            config.structure.back_target_days, config.structure.back_min_gap_days
        ),
        filters=(
            AvgVolumeFilter(filters.min_avg_volume_30d),
            IvRvFilter(filters.min_iv30_rv30),
            TermSlopeFilter(filters.max_term_slope),
            SpreadAvailableFilter(),
        ),
        liquidity=LiquidityFilter(),
        policy=DefaultVerdictPolicy(),
    )


def build_http(
    config: MarketDataConfig, session: requests.Session, requests_per_minute: int
) -> RequestsJsonHttpClient:
    """One client per external service, each on its own session, so nothing set for one
    service (cookies, connection state) is ever sent to another. Keys go per request."""
    return RequestsJsonHttpClient(
        session,
        config.timeout_seconds,
        config.max_retries,
        config.backoff_seconds,
        limiter=TokenBucket(requests_per_minute),
    )


def build_market_data(
    config: StrategyConfig, clock: MarketClock, http: JsonGetter, key_id: str, secret_key: str
) -> AlpacaMarketData:
    market = config.market_data
    return AlpacaMarketData(
        http,
        clock,
        market.data_base_url,
        market.trading_base_url,
        key_id,
        secret_key,
        feeds=DataFeeds(market.options_feed, market.spot_feed, market.history_feed),
        chain_max_days=market.chain_max_days,
        strike_range_pct=market.strike_range_pct,
        max_quote_age_seconds=market.max_quote_age_seconds,
    )


def build_earnings(
    config: StrategyConfig, clock: MarketClock, http: TextGetter, api_key: str | None
) -> AlphaVantageCalendar:
    earnings = config.earnings
    return AlphaVantageCalendar(
        http,
        clock,
        earnings.url,
        api_key,
        Path(config.storage.earnings_calendar_dir),
        FileRules(earnings.min_rows, earnings.max_bad_row_share),
        earnings.max_copy_age_days,
        earnings.reuse_minutes,
        earnings.max_fetch_seconds,
    )


def build_earnings_http(
    config: StrategyConfig, session: requests.Session
) -> RequestsJsonHttpClient:
    """Few retries: the free tier allows 25 calls a day."""
    market = config.market_data
    return RequestsJsonHttpClient(
        session, market.timeout_seconds, config.earnings.max_retries, market.backoff_seconds
    )


def build_scanner(
    config: StrategyConfig,
    clock: MarketClock,
    alpaca_http: JsonGetter,
    earnings: EarningsCalendar,
    key_id: str,
    secret_key: str,
    rates: FredRiskFreeRate | None = None,
    repository: JsonlTradeRepository | None = None,
) -> Scanner:
    market = config.market_data
    calendar = AlpacaTradingCalendar(alpaca_http, market.trading_base_url, key_id, secret_key)
    return Scanner(
        clock=clock,
        trading_calendar=calendar,
        earnings=earnings,
        market_data=build_market_data(config, clock, alpaca_http, key_id, secret_key),
        store=ParquetSnapshotStore(Path(config.storage.snapshot_dir)),
        repository=repository
        or JsonlTradeRepository(Path(config.storage.signals_dir), Path(config.storage.trades_dir)),
        evaluator=build_evaluator(config),
        scheduler=TradeScheduler(
            calendar,
            config.schedule.entry_minutes_before_close,
            config.schedule.exit_minutes_after_open,
        ),
        history_bars=max(config.metrics.rv_window + 1, config.metrics.volume_window),
        monthly_horizon_days=market.chain_max_days,
        fallback_rate=config.pricing.risk_free_rate,
        rates=rates,
    )


def build_rates(
    config: MarketDataConfig, session: requests.Session, api_key: str | None
) -> FredRiskFreeRate | None:
    """None without a key: the scan then uses [pricing].risk_free_rate and says so."""
    if not api_key:
        return None
    http = build_http(config, session, config.fred_requests_per_minute)
    return FredRiskFreeRate(http, config.fred_url, config.fred_series, api_key)


def build_replica_worker(
    config: StrategyConfig, database_url: str, file_lock: threading.Lock
) -> ReplicaWorker:
    """The session's background copy to Postgres: its own read-only view of the records,
    sharing the writers' file lock, and the machine-wide sync lock the sync job also takes."""

    def open_replica() -> PostgresReplica:
        connection = connect(database_url)
        try:
            replica = PostgresReplica(connection)
            replica.apply_migrations(MIGRATIONS)
        except Exception:
            connection.close()
            raise
        return replica

    storage, sync = config.storage, config.sync
    return ReplicaWorker(
        open_replica,
        JsonlTradeRepository(
            Path(storage.signals_dir), Path(storage.trades_dir), file_lock=file_lock
        ),
        date.fromisoformat(sync.since),
        ScanLock(Path(storage.locks_dir) / "sync.lock"),
        sync.flush_seconds,
        sync.retry_max_seconds,
    )


def build_trading_bot(config: StrategyConfig, clock: MarketClock, scanner: Scanner) -> TradingBot:
    execution, fills = config.execution, config.fills
    model = FillModel(
        fills.label,
        fills.tight_below,
        fills.wide_above,
        fills.alpha_tight,
        fills.alpha_medium,
        fills.alpha_wide,
        fills.package_discount,
        fills.commission_per_contract,
    )
    account = PaperAccount(
        scanner.market_data, scanner.repository, clock, model, fills.starting_equity
    )
    return TradingBot(
        clock,
        scanner.trading_calendar,
        scanner,
        account,
        scanner.market_data,
        scanner.repository,
        scanner.scheduler,
        FixedRiskSizer(execution.max_risk_per_trade_pct, execution.max_contracts),
        RiskManager(
            execution.max_spread_cost_pct,
            execution.max_open_positions,
            execution.max_committed_pct,
            config.risk.enforce_spread_cost,
            config.risk.min_debit,
            config.risk.enforce_min_debit,
        ),
        QuoteCheck(fills.bad_quote_ratio, config.market_data.max_quote_age_seconds),
        session_settings(config),
    )


def session_settings(config: StrategyConfig) -> SessionSettings:
    schedule = config.schedule
    return SessionSettings(
        exit_minutes_after_open=schedule.exit_minutes_after_open,
        scan_minutes_before_close=schedule.scan_minutes_before_close,
        slow_scan_minutes=schedule.slow_scan_minutes,
        entry_minutes_before_close=schedule.entry_minutes_before_close,
        entry_cutoff_minutes_before_close=schedule.entry_cutoff_minutes_before_close,
        recheck_count=schedule.recheck_count,
        recheck_gap_seconds=schedule.recheck_gap_seconds,
        quote_retry_seconds=config.fills.quote_retry_seconds,
        earnings_retry_minutes=config.earnings.retry_minutes,
        calendar_retry_seconds=config.schedule.calendar_retry_seconds,
        calendar_log_minutes=config.schedule.calendar_log_minutes,
        earnings_refresh_minutes_before_close=config.earnings.refresh_minutes_before_close,
    )


def build_quote_audit(
    config: StrategyConfig, session: requests.Session, key_id: str, secret_key: str
) -> QuoteAudit:
    """Reads saved scans and Alpaca's historical trades; nothing here can place an order."""
    market = config.market_data
    http = build_http(market, session, market.alpaca_requests_per_minute)
    return QuoteAudit(
        JsonlTradeRepository(Path(config.storage.signals_dir), Path(config.storage.trades_dir)),
        AlpacaOptionTradeHistory(http, market.data_base_url, key_id, secret_key),
    )


WINDOW = re.compile(r"^(\d{1,2}:\d{2})-(\d{1,2}:\d{2})$")


def parse_window(text: str) -> tuple[time, time]:
    """ "15:15-15:55" as two New York times; raises ValueError."""
    match = WINDOW.match(text.strip())
    if match is None:
        raise ValueError(f"window must look like 15:15-15:55, got {text!r}")
    start, end = (time.fromisoformat(part.zfill(5)) for part in match.groups())
    if end <= start:
        raise ValueError(f"window end {end} must be after its start {start}")
    return start, end


def format_audit(report: AuditReport) -> str:
    lines = [
        f"Quote audit {report.day}: trades {report.start.astimezone(NEW_YORK):%H:%M} to "
        f"{report.end.astimezone(NEW_YORK):%H:%M} New York, {len(report.signals)} calendars",
    ]
    if not report.signals:
        lines.append("No RECOMMENDED signal with a spread that day (or none for --symbols).")
    for audited in report.signals:
        for contract in (audited.front, audited.back):
            lines += ["", *_contract_lines(contract)]
        lines += ["", *_calendar_lines(audited)]
    lines += ["", *_width_table(report.signals)]
    return "\n".join(lines)


def _contract_lines(audited: ContractAudit) -> list[str]:
    lines = [f"=== {audited.name}  {occ_symbol(audited.contract)}"]
    for recorded in audited.recorded:
        q = recorded.prices
        width = q.ask - q.bid
        share = f" ({width / q.mid:.1%})" if q.mid else ""
        lines.append(
            f"  recorded {recorded.scan:<19} ({recorded.verdict.value:<11}) bid {q.bid:.2f} "
            f"ask {q.ask:.2f} mid {q.mid:.3f} width {width:.2f}{share}"
        )
    if audited.trades is None:
        return [*lines, f"  trades unavailable: {audited.error}"]
    if not audited.trades:
        return [*lines, "  no trades in the window"]
    for trade in audited.trades:
        moment = trade.traded_at.astimezone(NEW_YORK)
        lines.append(f"  trade {moment:%H:%M:%S}  {trade.price:.2f} x{trade.size}")
    summary = summarize(audited.trades)
    lines.append(
        f"  summary: {summary.count} trades, {summary.contracts} contracts, "
        f"min {summary.low:.2f} max {summary.high:.2f} median {summary.median:.2f}"
    )
    for recorded in audited.recorded:
        lines.append(
            f"    vs {recorded.scan:<19} median - mid {summary.median - recorded.prices.mid:+.3f}; "
            f"inside bid/ask {summary.inside(recorded.prices)}, "
            f"outside {summary.outside(recorded.prices)}"
        )
    return lines


def _calendar_lines(audited: SignalAudit) -> list[str]:
    recorded = ", ".join(f"{scan} {debit:.2f}" for scan, debit in audited.recorded_debits)
    lines = [f"--- {audited.symbol} calendar: recorded debit_mid {recorded or '-'}"]
    if not audited.prints:
        return [*lines, "  no calendar prints (front and back in the same second and size)"]
    for printed in audited.prints:
        versus = ", ".join(
            f"recorded {debit:.2f} ({printed.debit - debit:+.2f})"
            for _, debit in audited.recorded_debits
        )
        lines.append(
            f"  calendar print {printed.traded_at.astimezone(NEW_YORK):%H:%M:%S} x{printed.size}: "
            f"debit {printed.debit:.2f} (front {printed.front_price:.2f}, "
            f"back {printed.back_price:.2f}); {versus or 'nothing recorded'}"
        )
    return lines


def _width_table(signals: Sequence[SignalAudit]) -> list[str]:
    lines = [
        f"{'CONTRACT':<12}{'OCC SYMBOL':<22}{'RECORDED WIDTH':>16}{'TRADE RANGE':>20}{'TRADES':>8}"
    ]
    for audited in signals:
        for contract in (audited.front, audited.back):
            widths = [r.prices.ask - r.prices.bid for r in contract.recorded]
            recorded = (
                "-"
                if not widths
                else f"{min(widths):.2f}"
                if min(widths) == max(widths)
                else f"{min(widths):.2f}-{max(widths):.2f}"
            )
            if not contract.trades:
                observed, count = ("n/a" if contract.trades is None else "-"), 0
            else:
                s = summarize(contract.trades)
                observed, count = f"{s.high - s.low:.2f} ({s.low:.2f}-{s.high:.2f})", s.count
            lines.append(
                f"{contract.name:<12}{occ_symbol(contract.contract):<22}"
                f"{recorded:>16}{observed:>20}{count:>8}"
            )
    return lines


def parse_tickers(text: str) -> tuple[str, ...]:
    return tuple(ticker.strip().upper() for ticker in text.split(",") if ticker.strip())


def format_universe(universe: ScanUniverse) -> str:
    return "\n".join(
        [
            f"{universe.today} (today): {_timing_counts(universe.today_events)}",
            f"{universe.next_session} (next session): "
            f"{_timing_counts(universe.next_session_events)}",
            f"Selected: {len(universe.selected)} (AMC today + BMO and UNKNOWN next session)",
        ]
    )


def _timing_counts(events: Sequence[EarningsEvent]) -> str:
    counts = Counter(event.timing for event in events)
    return ", ".join(f"{timing.name} {counts[timing]}" for timing in REPORT_TIMINGS)


def format_report(scan: ScanRecord) -> str:
    if not scan.signals:
        return "No earnings reports selected."
    header = (
        f"{'SYMBOL':<8}{'TIMING':<9}{'VERDICT':<13}{'AVG VOL':>13}{'IV/RV':>8}"
        f"{'SLOPE':>11}{'STALE':>7}  NOTE"
    )
    return "\n".join([header, *map(_row, scan.signals)])


def _row(signal: Signal) -> str:
    symbol, timing = signal.event.symbol, signal.event.timing.value
    metrics = signal.metrics
    volume = f"{metrics.avg_volume_30d:,.0f}" if metrics else "-"
    ratio = f"{metrics.iv30_rv30:.2f}" if metrics else "-"
    slope = f"{metrics.term_slope:.5f}" if metrics else "-"
    freshness = next((r for r in signal.filters if r.name == QUOTE_FRESHNESS), None)
    dropped = dict(freshness.numbers).get("stale_quotes_dropped") if freshness else None
    stale = "-" if dropped is None else f"{dropped:.0f}"
    note = ", ".join(_reason_text(r, metrics is None) for r in signal.failed())
    return (
        f"{symbol:<8}{timing:<9}{signal.verdict.value:<13}{volume:>13}{ratio:>8}"
        f"{slope:>11}{stale:>7}  {note}"
    )


# Display only: the records keep the codes.
REASON_TEXT = {
    ReasonCode.NO_FRONT_EXPIRY: "no expiry holds the report",
    ReasonCode.NO_MONTHLY_BACK: "no standard monthly far enough after the front",
    ReasonCode.MONTHLY_NOT_LISTED: "the monthly back is not in the chain",
    ReasonCode.NO_COMMON_STRIKE: "no strike in both expiries",
    ReasonCode.LOCKED_CONTRACT_UNQUOTED: "a locked contract has no fresh quote",
    ReasonCode.REPORT_TIMING_UNKNOWN: "report timing not supplied",
    ReasonCode.NO_CONTRACTS_NEAR_SPOT: "no contracts within strike range",
    ReasonCode.NO_CONTRACTS_LISTED: "no option contracts available",
    ReasonCode.NO_FRESH_QUOTES: "no fresh option quotes",
    ReasonCode.MARKET_DATA_ERROR: "market data error",
    ReasonCode.UNRELIABLE_QUOTES: "front quotes too wide for IV",
    ReasonCode.METRICS_ERROR: "metrics could not be computed",
}


def _reason_text(result: FilterResult, without_metrics: bool) -> str:
    """A failed check for the table: its detail when there is one (it is more precise),
    else its code as short text, else its name."""
    if without_metrics and result.detail:
        return result.detail
    if result.code is not None:
        return REASON_TEXT[result.code]
    return result.detail if without_metrics else result.name


def format_summary(scan: ScanRecord, alpaca_requests: int, earnings_requests: int) -> str:
    verdicts = Counter(signal.verdict for signal in scan.signals)
    failures = sum(any(r.name == MARKET_DATA for r in signal.failed()) for signal in scan.signals)
    seconds = (scan.finished_at - scan.started_at).total_seconds()
    on_time = {True: "yes", False: "NO", None: "n/a"}[scan.finished_before_entry]
    return (
        f"{scan.kind.value} scan of {scan.started_at:%Y-%m-%d %H:%M %Z} done in {seconds:.1f}s: "
        f"{len(scan.signals)} signals ({verdicts[Verdict.RECOMMENDED]} recommended, "
        f"{verdicts[Verdict.CONSIDER]} consider, {verdicts[Verdict.AVOID]} avoid, "
        f"of which {failures} data failures); "
        f"{alpaca_requests + earnings_requests} requests (alpaca {alpaca_requests}, "
        f"earnings {earnings_requests}); finished before entry: {on_time}"
        f"{_rate_text(scan)}"
    )


def _rate_text(scan: ScanRecord) -> str:
    if scan.risk_free_rate is None:
        return ""
    return f"; rate {scan.risk_free_rate:.2%} ({scan.rate_source})"


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="evbot.main_live")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "session",
        help="the trading day on the simulated paper account: exits, scan and entries; logs to "
        "the logs folder",
    )
    preview_command = commands.add_parser(
        "preview", help="run this scan's earnings tickers and print the table; never trades"
    )
    preview_command.add_argument("--limit", type=int, help="only evaluate the first N tickers")
    preview_command.add_argument(
        "--tickers", help="comma-separated symbols to scan as if they report next session"
    )
    audit_command = commands.add_parser(
        "quote-audit",
        help="compare the quotes a day's scans recorded with the trades printed; reads only",
    )
    audit_command.add_argument("--date", type=date.fromisoformat, help="default today")
    audit_command.add_argument("--symbols", help="comma-separated; any verdict")
    audit_command.add_argument("--window", default="15:15-15:55", help="New York, HH:MM-HH:MM")
    audit_command.add_argument(
        "--daily",
        action="store_true",
        help="the day's two windows on every scanned spread: the entries (close - 45 to "
        "close - 5, today's scans) and the exits (open + 10 to open + 30, the previous "
        "session's scans); prints a summary",
    )
    args = parser.parse_args(argv)
    if args.command == "quote-audit":
        day = args.date or MarketClock().now().astimezone(NEW_YORK).date()
        if args.daily:
            _run_daily_audit(parser, day)
            return
        try:
            window = parse_window(args.window)
        except ValueError as error:
            parser.error(str(error))
        symbols = parse_tickers(args.symbols) if args.symbols else None
        _run_quote_audit(parser, day, window, symbols)
        return
    tickers = None
    if args.command == "preview" and args.tickers is not None:
        tickers = parse_tickers(args.tickers)
        if not tickers:
            parser.error("--tickers needs at least one symbol")

    load_dotenv()
    key_id = os.environ.get("ALPACA_API_KEY")
    secret_key = os.environ.get("ALPACA_SECRET_KEY")
    fred_key = os.environ.get("FRED_API_KEY")
    if not key_id or not secret_key:
        parser.error("set ALPACA_API_KEY and ALPACA_SECRET_KEY in the environment or .env")
    earnings_key = os.environ.get("ALPHAVANTAGE_API_KEY")
    if args.command == "preview" and not tickers and not earnings_key:
        parser.error("set ALPHAVANTAGE_API_KEY (or scan --tickers)")

    config = load_config()
    if args.command == "session":
        database_url = os.environ.get("DATABASE_URL")
        _run_session(config, key_id, secret_key, fred_key, earnings_key, database_url)
    else:
        _run_preview(config, key_id, secret_key, fred_key, earnings_key, tickers, args.limit)


# The daily audit's windows, around the entries and around the exits.
ENTRY_WINDOW = (timedelta(minutes=45), timedelta(minutes=5))  # before the close
EXIT_WINDOW = (timedelta(minutes=10), timedelta(minutes=30))  # after the open


def _run_daily_audit(parser: argparse.ArgumentParser, day: date) -> None:
    key_id, secret_key = _alpaca_keys(parser)
    config = load_config()
    market = config.market_data
    with requests.Session() as session:
        http = build_http(market, session, market.alpaca_requests_per_minute)
        calendar = AlpacaTradingCalendar(http, market.trading_base_url, key_id, secret_key)
        try:
            opens, closes = calendar.open_time(day), calendar.close_time(day)
            scan_day = calendar.previous_session(day)
        except MarketClosedError:
            print(f"{day} is not a trading session; nothing to audit")
            return
        except TradingCalendarError as error:
            raise SystemExit(
                f"quote audit {day} failed: the trading calendar could not be read: {error}"
            ) from None
        auditor = build_quote_audit(config, session, key_id, secret_key)
        exits = auditor.audit(
            day,
            opens + EXIT_WINDOW[0],
            opens + EXIT_WINDOW[1],
            scan_day=scan_day,
            all_spreads=True,
        )
        entries = auditor.audit(
            day, closes - ENTRY_WINDOW[0], closes - ENTRY_WINDOW[1], all_spreads=True
        )
    print(format_audit_summary("exits", exits))
    print(format_audit_summary("entries", entries))


def format_audit_summary(name: str, report: AuditReport) -> str:
    contracts = [c for audited in report.signals for c in (audited.front, audited.back)]
    traded = sum(bool(c.trades) for c in contracts)
    failed = sum(c.trades is None for c in contracts)
    prints = sum(len(audited.prints) for audited in report.signals)
    return (
        f"quote audit {report.day} {name} {report.start.astimezone(NEW_YORK):%H:%M}-"
        f"{report.end.astimezone(NEW_YORK):%H:%M}: {len(report.signals)} calendars, "
        f"{traded} of {len(contracts)} contracts traded ({failed} unreadable), "
        f"{prints} calendar prints saved"
    )


def _alpaca_keys(parser: argparse.ArgumentParser) -> tuple[str, str]:
    load_dotenv(".env")  # explicit: the default search fails for code read from stdin
    key_id = os.environ.get("ALPACA_API_KEY")
    secret_key = os.environ.get("ALPACA_SECRET_KEY")
    if not key_id or not secret_key:
        parser.error("set ALPACA_API_KEY and ALPACA_SECRET_KEY in the environment or .env")
    return key_id, secret_key


def _run_quote_audit(
    parser: argparse.ArgumentParser,
    day: date,
    window: tuple[time, time],
    symbols: tuple[str, ...] | None,
) -> None:
    key_id, secret_key = _alpaca_keys(parser)
    start, end = (datetime.combine(day, moment, NEW_YORK) for moment in window)
    config = load_config()
    with requests.Session() as session:
        auditor = build_quote_audit(config, session, key_id, secret_key)
        report = auditor.audit(day, start, end, symbols=symbols)
    print(format_audit(report))


def _run_preview(
    config: StrategyConfig,
    key_id: str,
    secret_key: str,
    fred_key: str | None,
    earnings_key: str | None,
    tickers: tuple[str, ...] | None,
    limit: int | None,
) -> None:
    if tickers:
        print(TICKERS_WARNING, flush=True)
    market = config.market_data
    clock = MarketClock()
    with (
        requests.Session() as alpaca_session,
        requests.Session() as earnings_session,
        requests.Session() as fred_session,
    ):
        alpaca_http = build_http(market, alpaca_session, market.alpaca_requests_per_minute)
        earnings_http = build_earnings_http(config, earnings_session)
        earnings = build_earnings(config, clock, earnings_http, earnings_key)
        rates = build_rates(market, fred_session, fred_key)
        scanner = build_scanner(config, clock, alpaca_http, earnings, key_id, secret_key, rates)
        universe = scanner.universe_for(tickers) if tickers else scanner.find_reports()
        print(format_universe(universe), flush=True)
        kind = ScanKind.TICKERS if tickers else ScanKind.PREVIEW
        scan = scanner.run(universe, kind, limit)
    print(format_report(scan))
    print(format_summary(scan, alpaca_http.request_count, earnings_http.request_count))


def _run_session(
    config: StrategyConfig,
    key_id: str,
    secret_key: str,
    fred_key: str | None,
    earnings_key: str | None,
    database_url: str | None = None,
) -> None:
    """Exit code 1 lets systemd restart a crash; 2 (configuration, or a trading calendar down
    all day) leaves the unit failed until the next timer start. Every run,
    whatever happens, appends one line to the sessions log: a stop by systemd (SIGTERM)
    becomes exit 143 through the same finally. With a database, every record written is
    copied to it within seconds by a background thread, which trading never waits on."""
    previous = signal.signal(signal.SIGTERM, _stop)
    clock = MarketClock()
    started = clock.now()
    today = started.date()
    log_path = Path(config.storage.logs_dir) / f"session_{today:%Y-%m-%d}.log"
    handlers = _log_to(log_path, earnings_key)
    errors = _ErrorCount()
    logger.addHandler(errors)
    lock = ScanLock(Path(config.storage.locks_dir) / f"session_{today:%Y-%m-%d}.lock")
    file_lock = threading.Lock()
    worker = build_replica_worker(config, database_url, file_lock) if database_url else None
    repository = JsonlTradeRepository(
        Path(config.storage.signals_dir),
        Path(config.storage.trades_dir),
        on_write=worker.notify if worker else None,
        file_lock=file_lock,
    )
    status, equity, syncing = "failed", None, False
    try:
        if not lock.acquire():
            status = "already_running"
            logger.info("another session is running (lock %s); exiting", lock.path)
            return
        logger.info("session started for %s", today)
        if worker is not None:
            worker.start()
            syncing = True
        if not earnings_key:
            logger.error("no earnings calendar key (ALPHAVANTAGE_API_KEY): no download today")
        market = config.market_data
        with (
            requests.Session() as alpaca_session,
            requests.Session() as earnings_session,
            requests.Session() as fred_session,
        ):
            alpaca_http = build_http(market, alpaca_session, market.alpaca_requests_per_minute)
            earnings_http = build_earnings_http(config, earnings_session)
            earnings = build_earnings(config, clock, earnings_http, earnings_key)
            rates = build_rates(market, fred_session, fred_key)
            scanner = build_scanner(
                config, clock, alpaca_http, earnings, key_id, secret_key, rates, repository
            )
            bot = build_trading_bot(config, clock, scanner)
            bot.run_session()
            equity = bot.equity()
        status = "finished"
        logger.info("session finished")
    except SystemExit:
        raise
    except NoTradingCalendarError as error:
        logger.error("session failed: %s", error)
        raise SystemExit(2) from None
    except Exception:
        logger.exception("session failed")
        raise SystemExit(1) from None
    finally:
        _record_session(repository, today, started, clock.now(), status, equity, errors.count)
        if worker is not None and syncing:
            worker.stop(config.sync.stop_timeout_seconds)  # the session line too
        lock.release()
        signal.signal(signal.SIGTERM, previous)
        logger.removeHandler(errors)
        for handler in handlers:
            logger.removeHandler(handler)
            handler.close()


def _stop(signum: int, frame: FrameType | None) -> None:
    sys.exit(128 + signum)  # 143 for SIGTERM, as a shell reports it


class _ErrorCount(logging.Handler):
    """Counts this run's ERROR log records, for the sessions line."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.count = 0

    def emit(self, record: logging.LogRecord) -> None:
        self.count += 1


def _record_session(
    repository: JsonlTradeRepository,
    day: date,
    started: datetime,
    finished: datetime,
    status: str,
    equity: float | None,
    errors: int,
) -> None:
    """Never raises: it runs in a finally, where an error would hide the run's own outcome."""
    try:
        counts = count_day(repository, day)
        repository.save_session(
            SessionRecord(
                day,
                started,
                finished,
                status,
                equity,
                counts.scans,
                counts.candidates,
                0,  # orders_sent: the session sends none since simulated fills (ADR 0009)
                counts.fills,
                errors,
            )
        )
    except Exception:
        logger.exception("could not record the session")


class _KeyHidingFormatter(logging.Formatter):
    """The earnings key travels in the URL, which an unexpected error's traceback can show."""

    def __init__(self, key: str | None) -> None:
        super().__init__("%(asctime)s %(levelname)s %(message)s")
        self._key = key

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        return text.replace(self._key, "***") if self._key else text


def _log_to(path: Path, earnings_key: str | None) -> list[logging.Handler]:
    path.parent.mkdir(parents=True, exist_ok=True)
    formatter = _KeyHidingFormatter(earnings_key)
    handlers: list[logging.Handler] = [
        logging.FileHandler(path, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ]
    for handler in handlers:
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return handlers


if __name__ == "__main__":
    main()
