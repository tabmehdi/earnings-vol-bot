import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONFIG_ENV_VAR = "EVBOT_CONFIG"
# Only valid when running from a source checkout; installed copies must set EVBOT_CONFIG.
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "strategy.toml"


@dataclass(frozen=True, slots=True)
class FilterConfig:
    min_avg_volume_30d: int
    min_iv30_rv30: float
    max_term_slope: float
    term_slope_horizon_days: int


@dataclass(frozen=True, slots=True)
class StructureConfig:
    back_target_days: int
    back_min_gap_days: int


@dataclass(frozen=True, slots=True)
class ScheduleConfig:
    entry_minutes_before_close: int
    exit_minutes_after_open: int
    scan_start: str
    session_start: str
    scan_minutes_before_close: int
    entry_cutoff_minutes_before_close: int
    recheck_count: int
    recheck_gap_seconds: float
    max_exit_walks: int
    exit_natural_at: str
    exit_hard_stop: str
    natural_retry_seconds: float
    max_exit_walks_per_session: int


@dataclass(frozen=True, slots=True)
class PricingConfig:
    risk_free_rate: float


@dataclass(frozen=True, slots=True)
class MetricsConfig:
    iv_days: int
    rv_window: int
    volume_window: int
    trading_days_per_year: int
    max_iv_input_spread_pct: float


@dataclass(frozen=True, slots=True)
class MarketDataConfig:
    data_base_url: str
    trading_base_url: str
    earnings_url: str
    options_feed: str
    spot_feed: str
    history_feed: str
    chain_max_days: int
    strike_range_pct: float
    max_quote_age_seconds: int
    max_retries: int
    backoff_seconds: float
    timeout_seconds: float
    alpaca_requests_per_minute: int
    nasdaq_requests_per_minute: int
    fred_url: str
    fred_series: str
    snapshot_timeout_seconds: float
    snapshot_requests_per_minute: int
    fred_requests_per_minute: int


@dataclass(frozen=True, slots=True)
class StorageConfig:
    snapshot_dir: str
    signals_dir: str
    logs_dir: str
    locks_dir: str
    trades_dir: str


@dataclass(frozen=True, slots=True)
class ExecutionConfig:
    max_risk_per_trade_pct: float
    max_contracts: int
    max_spread_cost_pct: float
    max_open_positions: int
    max_committed_pct: float
    walk_steps: int
    walk_step_seconds: float
    entry_cap_fraction: float
    max_quote_drift_pct: float
    order_lookup_attempts: int
    order_lookup_gap_seconds: float
    bad_quote_ratio: float
    quote_jump: float
    bad_quote_wait_seconds: float
    max_close_debit: float


@dataclass(frozen=True, slots=True)
class RiskConfig:
    enforce_spread_cost: bool
    min_debit: float
    enforce_min_debit: bool


@dataclass(frozen=True, slots=True)
class FillsConfig:
    label: str
    tight_below: float
    wide_above: float
    alpha_tight: float
    alpha_medium: float
    alpha_wide: float
    package_discount: float
    commission_per_contract: float
    starting_equity: float
    bad_quote_ratio: float
    quote_retry_seconds: float


@dataclass(frozen=True, slots=True)
class SyncConfig:
    since: str  # ISO date: the first day of records copied to the database
    start: str  # HH:MM New York: when the installer's timer runs the sync on weekdays


@dataclass(frozen=True, slots=True)
class StrategyConfig:
    filters: FilterConfig
    structure: StructureConfig
    schedule: ScheduleConfig
    pricing: PricingConfig
    metrics: MetricsConfig
    market_data: MarketDataConfig
    storage: StorageConfig
    execution: ExecutionConfig
    risk: RiskConfig
    fills: FillsConfig
    sync: SyncConfig


def config_path() -> Path:
    override = os.environ.get(CONFIG_ENV_VAR)
    return Path(override) if override else DEFAULT_CONFIG_PATH


def load_config(path: Path | None = None) -> StrategyConfig:
    with (path or config_path()).open("rb") as f:
        raw: dict[str, Any] = tomllib.load(f)
    # Unknown or missing keys raise TypeError here, so a typo in the TOML fails loudly.
    return StrategyConfig(
        filters=FilterConfig(**raw["filters"]),
        structure=StructureConfig(**raw["structure"]),
        schedule=ScheduleConfig(**raw["schedule"]),
        pricing=PricingConfig(**raw["pricing"]),
        metrics=MetricsConfig(**raw["metrics"]),
        market_data=MarketDataConfig(**raw["market_data"]),
        storage=StorageConfig(**raw["storage"]),
        execution=ExecutionConfig(**raw["execution"]),
        risk=RiskConfig(**raw["risk"]),
        fills=FillsConfig(**raw["fills"]),
        sync=SyncConfig(**raw["sync"]),
    )
