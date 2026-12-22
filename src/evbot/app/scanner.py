import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from uuid import uuid4

from evbot.app.trade_scheduler import TradeScheduler
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.scans import ScanKind, ScanRecord
from evbot.domain.signals import FilterResult, ReasonCode, Signal, Verdict
from evbot.domain.spreads import CalendarSpread
from evbot.ports.clock import Clock
from evbot.ports.earnings_calendar import EarningsCalendar
from evbot.ports.errors import MarketClosedError, MarketDataError, PortError, TradingCalendarError
from evbot.ports.market_data import MarketDataProvider
from evbot.ports.risk_free_rate import RiskFreeRateProvider
from evbot.ports.snapshot_store import SnapshotStore
from evbot.ports.trade_repository import TradeRepository
from evbot.ports.trading_calendar import TradingCalendar
from evbot.strategy.evaluator import MarketContext, SignalEvaluator
from evbot.strategy.expiries import monthly_expiries
from evbot.strategy.rates import ConstantRate

MARKET_DATA = "market_data"
QUOTE_FRESHNESS = "quote_freshness"
SPREAD_LOCKED = "spread_locked"


@dataclass(frozen=True, slots=True)
class SpreadLock:
    """The contracts a scheduled scan picked for a symbol, and when that scan ran."""

    spread: CalendarSpread
    scanned_at: datetime


def spread_locks(scans: Iterable[ScanRecord]) -> dict[str, SpreadLock]:
    """The spread each symbol is locked to for its re-checks: the RECOMMENDED signals of the
    latest scheduled scan. Scans are ordered by start time here, whatever order they come in,
    and each scheduled scan replaces what earlier ones said, so a symbol that a later scan no
    longer has RECOMMENDED (or no longer has at all) loses its lock."""
    scheduled = sorted(
        (scan for scan in scans if scan.kind is ScanKind.SCHEDULED),
        key=lambda scan: scan.started_at,
    )
    locks: dict[str, SpreadLock] = {}
    for scan in scheduled:
        locks = {
            signal.event.symbol: SpreadLock(signal.spread, scan.started_at)
            for signal in scan.signals
            if signal.verdict is Verdict.RECOMMENDED and signal.spread is not None
        }
    return locks


logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ScanUniverse:
    today: date
    next_session: date
    today_events: tuple[EarningsEvent, ...]
    next_session_events: tuple[EarningsEvent, ...]

    @property
    def selected(self) -> tuple[EarningsEvent, ...]:
        """What an afternoon scan trades: AMC reports today, BMO reports next session.

        UNKNOWN reports from the next session are kept so they are recorded as an explained AVOID.
        """
        amc_today = (e for e in self.today_events if e.timing is ReportTiming.AMC)
        next_morning = (e for e in self.next_session_events if e.timing is not ReportTiming.AMC)
        return (*amc_today, *next_morning)


@dataclass(frozen=True, slots=True)
class Scanner:
    """Evaluates the scan's earnings reports, saves chains and the scan record. Never trades."""

    clock: Clock
    trading_calendar: TradingCalendar
    earnings: EarningsCalendar
    market_data: MarketDataProvider
    store: SnapshotStore
    repository: TradeRepository
    evaluator: SignalEvaluator
    scheduler: TradeScheduler
    history_bars: int
    monthly_horizon_days: int
    fallback_rate: float
    rates: RiskFreeRateProvider | None = None

    def find_reports(self) -> ScanUniverse:
        """Today's and next session's reports, from the earnings calendar."""
        today = self.clock.now().date()
        next_session = self.trading_calendar.next_session(today)
        events = self.earnings.events_on((today, next_session))
        return ScanUniverse(
            today,
            next_session,
            tuple(e for e in events if e.report_date == today),
            tuple(e for e in events if e.report_date == next_session),
        )

    def universe_for(self, tickers: Sequence[str]) -> ScanUniverse:
        """Scans chosen tickers as if they report before the open next session."""
        today = self.clock.now().date()
        next_session = self.trading_calendar.next_session(today)
        events = tuple(EarningsEvent(t, next_session, ReportTiming.BMO) for t in tickers)
        return ScanUniverse(today, next_session, (), events)

    def recheck(
        self, events: Sequence[EarningsEvent], locks: Mapping[str, SpreadLock]
    ) -> ScanRecord:
        """The same scan, again, on just these reports, but on the contracts the scheduled scan
        locked for each (a fresh spot would pick another strike); recorded as a recheck."""
        unlocked = [e.symbol for e in events if e.symbol not in locks]
        if unlocked:
            raise ValueError(f"no locked spread for {', '.join(unlocked)}")
        today = self.clock.now().date()
        amc_today = tuple(e for e in events if e.timing is ReportTiming.AMC)
        next_morning = tuple(e for e in events if e.timing is not ReportTiming.AMC)
        universe = ScanUniverse(
            today, self.trading_calendar.next_session(today), amc_today, next_morning
        )
        return self.run(universe, ScanKind.RECHECK, locks=locks)

    def run(
        self,
        universe: ScanUniverse,
        kind: ScanKind,
        limit: int | None = None,
        locks: Mapping[str, SpreadLock] | None = None,
    ) -> ScanRecord:
        started = self.clock.now()
        rate, source = self._risk_free_rate(universe.today)
        evaluator = replace(
            self.evaluator, metrics=replace(self.evaluator.metrics, rates=ConstantRate(rate))
        )
        last_completed = self.trading_calendar.previous_session(universe.today)
        horizon = universe.today + timedelta(days=self.monthly_horizon_days)
        monthlies = self._monthlies(universe.today, horizon)
        events = universe.selected[:limit]
        skips = self._screen(events)
        signals = tuple(
            self._data_failure(event, skips[event.symbol])
            if event.symbol in skips
            else self._signal(
                event, last_completed, evaluator, monthlies, (locks or {}).get(event.symbol)
            )
            for event in events
        )
        record = ScanRecord(
            kind,
            started,
            self.clock.now(),
            signals,
            self._entry_deadline(events),
            risk_free_rate=rate,
            rate_source=source,
        )
        if kind is ScanKind.SCHEDULED:
            # The day's universe as the scheduled scan used it, every report, selected or not.
            self.repository.save_earnings(
                universe.today, (*universe.today_events, *universe.next_session_events)
            )
        self.repository.save_scan(record)
        return record

    def _risk_free_rate(self, day: date) -> tuple[float, str]:
        """One rate for the whole scan; never fails, so a rate outage cannot stop a scan."""
        if self.rates is None:
            logger.warning(
                "no risk-free rate source configured; using the config rate %.4f",
                self.fallback_rate,
            )
            return self.fallback_rate, "config"
        try:
            return self.rates.rate_on(day), self.rates.name
        except PortError as error:
            logger.warning("%s; using the config rate %.4f", error, self.fallback_rate)
            return self.fallback_rate, "config"

    def _monthlies(self, today: date, horizon: date) -> tuple[date, ...]:
        """One calendar lookup covering every third Friday up to the horizon's month."""
        next_month = (horizon.replace(day=28) + timedelta(days=4)).replace(day=1)
        sessions = set(self.trading_calendar.sessions_between(today, next_month))
        return monthly_expiries(today, horizon, sessions.__contains__)

    def _screen(self, events: Sequence[EarningsEvent]) -> Mapping[str, ReasonCode]:
        """Tickers with no contracts are skipped up front; on failure, scan them all."""
        try:
            return self.market_data.screen([event.symbol for event in events])
        except PortError as error:
            logger.warning("%s; scanning every ticker instead", error)
            return {}

    def _data_failure(
        self,
        event: EarningsEvent,
        code: ReasonCode,
        detail: str = "",
        numbers: tuple[tuple[str, float], ...] = (),
    ) -> Signal:
        logger.warning("%s: %s", event.symbol, detail or code.value)
        reason = FilterResult(
            MARKET_DATA, False, None, None, detail=detail, code=code, numbers=numbers
        )
        return Signal(
            event,
            self.clock.now(),
            None,
            (reason,),
            Verdict.AVOID,
            spread=None,
            signal_id=str(uuid4()),
        )

    def _signal(
        self,
        event: EarningsEvent,
        last_completed: date,
        evaluator: SignalEvaluator,
        monthlies: tuple[date, ...],
        lock: SpreadLock | None = None,
    ) -> Signal:
        symbol = event.symbol
        try:
            snapshot = self.market_data.get_chain(symbol)
            history = self.market_data.get_history(symbol, last_completed, self.history_bars)
            self.store.save_chain(snapshot)
            self.store.save_history(history, snapshot.chain.as_of, snapshot.feeds)
        except MarketDataError as error:
            return self._data_failure(event, error.code, str(error), error.numbers)
        except PortError as error:
            return self._data_failure(event, ReasonCode.MARKET_DATA_ERROR, str(error))
        locked = None if lock is None else lock.spread
        context = MarketContext(event, snapshot.chain, history, monthlies, locked)
        signal = evaluator.evaluate(context)
        notes: tuple[FilterResult, ...] = (
            FilterResult(
                QUOTE_FRESHNESS,
                True,
                None,
                None,
                numbers=(("stale_quotes_dropped", float(snapshot.stale_quotes_dropped)),),
            ),
        )
        if lock is not None:
            detail = f"locked from the scheduled scan at {lock.scanned_at.isoformat()}"
            notes += (FilterResult(SPREAD_LOCKED, True, None, None, detail=detail),)
        return replace(
            signal,
            filters=(*signal.filters, *notes),
            signal_id=str(uuid4()),
            chain_as_of=snapshot.chain.as_of,
        )

    def _entry_deadline(self, events: Sequence[EarningsEvent]) -> datetime | None:
        entries = []
        for event in events:
            try:
                entries.append(self.scheduler.window_for(event).entry_at)
            except (MarketClosedError, ValueError):
                continue  # unknown timing or no session: nothing to enter, so no deadline
            except TradingCalendarError as error:  # only a note on the record: keep the scan
                logger.warning("no entry deadline recorded: trading calendar: %s", error)
                return None
        return min(entries, default=None)
