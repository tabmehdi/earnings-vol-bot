from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from evbot.domain.events import EarningsEvent
from evbot.domain.spreads import CalendarSpread


class Verdict(Enum):
    RECOMMENDED = "recommended"
    CONSIDER = "consider"
    AVOID = "avoid"


@dataclass(frozen=True, slots=True)
class SignalMetrics:
    avg_volume_30d: float
    iv30_rv30: float
    term_slope: float


class ReasonCode(Enum):
    """Why a signal has no spread, no metrics or no data (docs/data-inventory.md, section 4)."""

    NO_FRONT_EXPIRY = "no_front_expiry"
    NO_MONTHLY_BACK = "no_monthly_back"
    MONTHLY_NOT_LISTED = "monthly_not_listed"
    NO_COMMON_STRIKE = "no_common_strike"
    LOCKED_CONTRACT_UNQUOTED = "locked_contract_unquoted"
    REPORT_TIMING_UNKNOWN = "report_timing_unknown"
    NO_CONTRACTS_NEAR_SPOT = "no_contracts_near_spot"
    NO_CONTRACTS_LISTED = "no_contracts_listed"
    NO_FRESH_QUOTES = "no_fresh_quotes"
    MARKET_DATA_ERROR = "market_data_error"
    UNRELIABLE_QUOTES = "unreliable_quotes"
    METRICS_ERROR = "metrics_error"


@dataclass(frozen=True, slots=True)
class FilterResult:
    """value/threshold are None for checks that are not numeric, e.g. unknown report timing.
    code says why a check failed; numbers carry the data a check measured (by name); detail is
    optional text for a person."""

    name: str
    passed: bool
    value: float | None
    threshold: float | None
    detail: str = ""
    code: ReasonCode | None = None
    numbers: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True, slots=True)
class LegPrices:
    bid: float
    ask: float
    mid: float
    iv: float | None
    quoted_at: datetime | None


@dataclass(frozen=True, slots=True)
class SignalPrices:
    """Market prices at decision time; legs are None when no spread was built."""

    spot: float
    spot_at: datetime | None
    front: LegPrices | None
    back: LegPrices | None
    debit_mid: float | None


@dataclass(frozen=True, slots=True)
class Signal:
    event: EarningsEvent
    as_of: datetime
    metrics: SignalMetrics | None
    filters: tuple[FilterResult, ...]
    verdict: Verdict
    spread: CalendarSpread | None
    prices: SignalPrices | None = None
    signal_id: str = ""  # given when the scan records it; empty in records written before ids
    chain_as_of: datetime | None = None  # the option chain it was decided on (its Parquet key)

    def __post_init__(self) -> None:
        names = [f.name for f in self.filters]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate filter names in {names}")
        if self.verdict is not Verdict.AVOID and self.metrics is None:
            raise ValueError(f"a {self.verdict.value} signal needs metrics")
        if self.verdict is Verdict.RECOMMENDED and self.spread is None:
            raise ValueError("a recommended signal needs a spread")
        if self.spread is not None and self.spread.underlying != self.event.symbol:
            raise ValueError(f"spread on {self.spread.underlying} for {self.event.symbol} event")

    def failed(self) -> tuple[FilterResult, ...]:
        return tuple(f for f in self.filters if not f.passed)
