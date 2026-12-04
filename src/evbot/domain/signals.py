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


@dataclass(frozen=True, slots=True)
class FilterResult:
    """value/threshold are None for checks that are not numeric, e.g. unknown report timing."""

    name: str
    passed: bool
    value: float | None
    threshold: float | None
    detail: str = ""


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
