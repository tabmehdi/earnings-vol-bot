"""Builds the concrete adapters and wires them into the app services."""

import threading
from datetime import date
from pathlib import Path

import requests

from evbot.adapters.alpaca_market_data import AlpacaMarketData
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
    QuoteAudit,
)
from evbot.app.scanner import Scanner
from evbot.app.trade_scheduler import TradeScheduler
from evbot.app.trading_bot import SessionSettings, TradingBot
from evbot.config import MarketDataConfig, StrategyConfig
from evbot.domain.snapshots import DataFeeds
from evbot.ports.earnings_calendar import EarningsCalendar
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
