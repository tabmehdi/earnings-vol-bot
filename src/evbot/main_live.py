"""The live bot's entry point: starts the command asked for, and runs the trading session."""

import logging
import os
import signal
import sys
import threading
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from types import FrameType

import requests
from dotenv import load_dotenv

from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.adapters.market_clock import MarketClock
from evbot.app.session_report import count_day
from evbot.app.trading_bot import NoTradingCalendarError
from evbot.commands import (
    build_parser,
    parse_tickers,
    parse_window,
    run_daily_audit,
    run_preview,
    run_quote_audit,
)
from evbot.config import StrategyConfig, load_config
from evbot.domain.market_time import NEW_YORK
from evbot.domain.sessions import SessionRecord
from evbot.scan_lock import ScanLock
from evbot.wiring import (
    build_earnings,
    build_earnings_http,
    build_http,
    build_rates,
    build_replica_worker,
    build_scanner,
    build_trading_bot,
)

logger = logging.getLogger("evbot")


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "quote-audit":
        day = args.date or MarketClock().now().astimezone(NEW_YORK).date()
        if args.daily:
            run_daily_audit(parser, day)
            return
        try:
            window = parse_window(args.window)
        except ValueError as error:
            parser.error(str(error))
        symbols = parse_tickers(args.symbols) if args.symbols else None
        run_quote_audit(parser, day, window, symbols)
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
        run_preview(config, key_id, secret_key, fred_key, earnings_key, tickers, args.limit)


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
