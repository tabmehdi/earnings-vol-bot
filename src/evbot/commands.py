"""The command line, and the commands that never trade: preview and quote-audit."""

import argparse
import os
import re
from datetime import date, datetime, time, timedelta

import requests
from dotenv import load_dotenv

from evbot.adapters.alpaca_trading_calendar import AlpacaTradingCalendar
from evbot.adapters.market_clock import MarketClock
from evbot.config import StrategyConfig, load_config
from evbot.domain.market_time import NEW_YORK
from evbot.domain.scans import ScanKind
from evbot.ports.errors import MarketClosedError, TradingCalendarError
from evbot.reports import (
    format_audit,
    format_audit_summary,
    format_report,
    format_summary,
    format_universe,
)
from evbot.wiring import (
    build_earnings,
    build_earnings_http,
    build_http,
    build_quote_audit,
    build_rates,
    build_scanner,
)

TICKERS_WARNING = (
    "WARNING: these tickers are scanned as if they reported next session, "
    "so verdicts aren't meaningful for names without an upcoming report."
)


WINDOW = re.compile(r"^(\d{1,2}:\d{2})-(\d{1,2}:\d{2})$")


def build_parser() -> argparse.ArgumentParser:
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
    return parser


def parse_window(text: str) -> tuple[time, time]:
    """ "15:15-15:55" as two New York times; raises ValueError."""
    match = WINDOW.match(text.strip())
    if match is None:
        raise ValueError(f"window must look like 15:15-15:55, got {text!r}")
    start, end = (time.fromisoformat(part.zfill(5)) for part in match.groups())
    if end <= start:
        raise ValueError(f"window end {end} must be after its start {start}")
    return start, end


def parse_tickers(text: str) -> tuple[str, ...]:
    return tuple(ticker.strip().upper() for ticker in text.split(",") if ticker.strip())


# The daily audit's windows, around the entries and around the exits.
ENTRY_WINDOW = (timedelta(minutes=45), timedelta(minutes=5))  # before the close


EXIT_WINDOW = (timedelta(minutes=10), timedelta(minutes=30))  # after the open


def run_daily_audit(parser: argparse.ArgumentParser, day: date) -> None:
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


def _alpaca_keys(parser: argparse.ArgumentParser) -> tuple[str, str]:
    load_dotenv(".env")  # explicit: the default search fails for code read from stdin
    key_id = os.environ.get("ALPACA_API_KEY")
    secret_key = os.environ.get("ALPACA_SECRET_KEY")
    if not key_id or not secret_key:
        parser.error("set ALPACA_API_KEY and ALPACA_SECRET_KEY in the environment or .env")
    return key_id, secret_key


def run_quote_audit(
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


def run_preview(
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
