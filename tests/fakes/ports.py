from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from evbot.domain.audit import CalendarPrint
from evbot.domain.events import EarningsEvent
from evbot.domain.marks import LegMark
from evbot.domain.options import OptionContract, OptionQuote
from evbot.domain.prices import PriceHistory
from evbot.domain.scans import ScanRecord
from evbot.domain.sessions import SessionRecord
from evbot.domain.signals import ReasonCode
from evbot.domain.snapshots import ChainSnapshot, DataFeeds
from evbot.domain.trades import Position
from evbot.ports.errors import (
    MarketClosedError,
    MarketDataError,
    RiskFreeRateError,
    SnapshotError,
    TradingCalendarError,
)

NEW_YORK = ZoneInfo("America/New_York")


@dataclass(frozen=True, slots=True)
class FixedClock:
    moment: datetime

    def now(self) -> datetime:
        return self.moment

    def wait(self, seconds: float) -> None:
        pass


@dataclass(slots=True)
class AdvancingClock:
    """Time moves only when the code under test waits, so waits are instant and exact."""

    moment: datetime
    waited: list[float] = field(default_factory=list)

    def now(self) -> datetime:
        return self.moment

    def wait(self, seconds: float) -> None:
        self.waited.append(seconds)
        self.moment += timedelta(seconds=seconds)


@dataclass(frozen=True, slots=True)
class FakeEarningsCalendar:
    events: tuple[EarningsEvent, ...]

    def events_on(self, days: Sequence[date]) -> tuple[EarningsEvent, ...]:
        return tuple(event for event in self.events if event.report_date in days)


@dataclass(frozen=True, slots=True)
class FakeMarketData:
    chains: dict[str, ChainSnapshot]
    histories: dict[str, PriceHistory]
    skips: dict[str, ReasonCode] = field(default_factory=dict)
    screen_fails: bool = False
    asked: list[str] = field(default_factory=list)
    leg_quotes: dict[OptionContract, OptionQuote] = field(default_factory=dict)
    spot: float = 101.0
    spot_fails: bool = False

    def get_spot(self, symbol: str) -> tuple[float, datetime | None]:
        if self.spot_fails:
            raise MarketDataError(f"{symbol}: no spot")
        return self.spot, None

    def get_leg_quotes(
        self, contracts: Sequence[OptionContract]
    ) -> dict[OptionContract, OptionQuote]:
        found = {q.contract: q for s in self.chains.values() for q in s.chain.quotes}
        found.update(self.leg_quotes)
        missing = [c for c in contracts if c not in found]
        if missing:
            raise MarketDataError(f"no quote for {missing[0]}")
        return {c: found[c] for c in contracts}

    def get_quotes(self, contracts: Sequence[OptionContract]) -> dict[OptionContract, OptionQuote]:
        found = {q.contract: q for s in self.chains.values() for q in s.chain.quotes}
        found.update(self.leg_quotes)
        return {c: found[c] for c in contracts if c in found}

    def screen(self, symbols: Sequence[str]) -> dict[str, ReasonCode]:
        if self.screen_fails:
            raise MarketDataError("contract screening is down")
        return {s: reason for s, reason in self.skips.items() if s in symbols}

    def get_chain(self, symbol: str) -> ChainSnapshot:
        self.asked.append(symbol)
        if symbol not in self.chains:
            raise MarketDataError(f"no chain for {symbol}")
        return self.chains[symbol]

    def get_history(self, symbol: str, end: date, bars: int) -> PriceHistory:
        if symbol not in self.histories:
            raise MarketDataError(f"no history for {symbol}")
        history = self.histories[symbol]
        kept = tuple(bar for bar in history.bars if bar.day <= end)[-bars:]
        return PriceHistory(symbol, kept)


@dataclass(frozen=True, slots=True)
class FakeTradingCalendar:
    sessions: dict[date, tuple[datetime, datetime]]

    def previous_session(self, day: date) -> date:
        earlier = [session for session in self.sessions if session < day]
        if not earlier:
            raise TradingCalendarError(f"no session before {day}")
        return max(earlier)

    def next_session(self, day: date) -> date:
        later = [session for session in self.sessions if session > day]
        if not later:
            raise TradingCalendarError(f"no session after {day}")
        return min(later)

    def sessions_between(self, start: date, end: date) -> tuple[date, ...]:
        return tuple(sorted(day for day in self.sessions if start <= day <= end))

    def open_time(self, day: date) -> datetime:
        return self._session(day)[0]

    def close_time(self, day: date) -> datetime:
        return self._session(day)[1]

    def _session(self, day: date) -> tuple[datetime, datetime]:
        if day not in self.sessions:
            raise MarketClosedError(f"{day} is not a session")
        return self.sessions[day]


@dataclass(frozen=True)
class DownTradingCalendar(FakeTradingCalendar):
    """Cannot be read before back_at; never comes back when it is None."""

    clock: AdvancingClock
    back_at: datetime | None

    def previous_session(self, day: date) -> date:
        self._check()
        return super().previous_session(day)

    def next_session(self, day: date) -> date:
        self._check()
        return super().next_session(day)

    def sessions_between(self, start: date, end: date) -> tuple[date, ...]:
        self._check()
        return super().sessions_between(start, end)

    def _session(self, day: date) -> tuple[datetime, datetime]:
        self._check()
        return super()._session(day)

    def _check(self) -> None:
        if self.back_at is None or self.clock.now() < self.back_at:
            raise TradingCalendarError("calendar: HTTP 503")


@dataclass(slots=True)
class InMemorySnapshotStore:
    chains: dict[tuple[str, datetime], ChainSnapshot] = field(default_factory=dict)
    histories: dict[tuple[str, datetime], PriceHistory] = field(default_factory=dict)

    def save_chain(self, snapshot: ChainSnapshot) -> None:
        self.chains[(snapshot.chain.underlying, snapshot.chain.as_of)] = snapshot

    def load_chain(self, symbol: str, as_of: datetime) -> ChainSnapshot:
        if (symbol, as_of) not in self.chains:
            raise SnapshotError(f"no chain for {symbol} at {as_of}")
        return self.chains[(symbol, as_of)]

    def save_history(self, history: PriceHistory, as_of: datetime, feeds: DataFeeds) -> None:
        self.histories[(history.symbol, as_of)] = history

    def load_history(self, symbol: str, as_of: datetime) -> PriceHistory:
        if (symbol, as_of) not in self.histories:
            raise SnapshotError(f"no history for {symbol} at {as_of}")
        return self.histories[(symbol, as_of)]


@dataclass(slots=True)
class InMemoryTradeRepository:
    scans: list[ScanRecord] = field(default_factory=list)
    positions: dict[str, Position] = field(default_factory=dict)
    earnings: list[tuple[date, tuple[EarningsEvent, ...]]] = field(default_factory=list)
    calendar_prints: list[tuple[date, tuple[CalendarPrint, ...]]] = field(default_factory=list)
    sessions: list[SessionRecord] = field(default_factory=list)
    marks: list[LegMark] = field(default_factory=list)

    def save_marks(self, marks: Sequence[LegMark]) -> None:
        self.marks.extend(marks)

    def save_earnings(self, seen_on: date, events: Sequence[EarningsEvent]) -> None:
        self.earnings.append((seen_on, tuple(events)))

    def save_calendar_prints(
        self, day: date, symbols: Sequence[str], prints: Sequence[CalendarPrint]
    ) -> None:
        self.calendar_prints.append((day, tuple(prints)))

    def save_session(self, record: SessionRecord) -> None:
        self.sessions.append(record)

    def save_position(self, position: Position) -> None:
        self.positions[position.position_id] = position

    def all_positions(self) -> tuple[Position, ...]:
        return tuple(p for _, p in sorted(self.positions.items()))

    def open_positions(self) -> tuple[Position, ...]:
        return tuple(p for p in self.all_positions() if p.is_open)

    def save_scan(self, scan: ScanRecord) -> None:
        self.scans.append(scan)

    def scans_on(self, day: date) -> tuple[ScanRecord, ...]:
        found = (s for s in self.scans if s.started_at.astimezone(NEW_YORK).date() == day)
        return tuple(sorted(found, key=lambda scan: scan.started_at))


@dataclass(frozen=True, slots=True)
class FixedRiskFreeRate:
    rate: float
    name: str = "fixed"

    def rate_on(self, day: date) -> float:
        return self.rate


@dataclass(frozen=True, slots=True)
class FailingRiskFreeRate:
    name: str = "failing"

    def rate_on(self, day: date) -> float:
        raise RiskFreeRateError("rate source is down")
