import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from evbot.app.paper_account import PaperAccount, leg_prices
from evbot.app.scanner import Scanner, ScanUniverse, SpreadLock, spread_locks
from evbot.app.trade_scheduler import TradeScheduler
from evbot.domain.events import EarningsEvent
from evbot.domain.market_time import NEW_YORK
from evbot.domain.marks import LegMark, MarkPurpose
from evbot.domain.options import OptionContract, OptionQuote
from evbot.domain.orders import OrderIntent
from evbot.domain.scans import ScanKind, ScanRecord
from evbot.domain.signals import LegPrices, Signal, Verdict
from evbot.domain.trades import ALPACA_PAPER, Position
from evbot.ports.clock import Clock
from evbot.ports.errors import MarketClosedError, PortError, TradingCalendarError
from evbot.ports.market_data import MarketDataProvider
from evbot.ports.trade_repository import TradeRepository
from evbot.ports.trading_calendar import TradingCalendar
from evbot.strategy.fill_model import QuoteCheck, traded_side
from evbot.strategy.risk import RiskManager
from evbot.strategy.sizing import FixedRiskSizer

logger = logging.getLogger(__name__)

LastGood = dict[OptionContract, OptionQuote]  # each leg's last quote fit to trade on, today


@dataclass(frozen=True, slots=True)
class SessionSettings:
    exit_minutes_after_open: int
    scan_minutes_before_close: int
    slow_scan_minutes: float  # a scan longer than this logs a WARNING
    entry_minutes_before_close: int
    entry_cutoff_minutes_before_close: int
    recheck_count: int
    recheck_gap_seconds: float
    quote_retry_seconds: float  # a quote that cannot price a fill is fetched again this often
    earnings_retry_minutes: float  # a failed earnings calendar is fetched again this often
    earnings_refresh_minutes_before_close: int  # the calendar is fetched once more then
    calendar_retry_seconds: float  # an unreadable trading calendar is asked again this often
    calendar_log_minutes: float  # and logged again this often


class NoTradingCalendarError(Exception):
    """The trading calendar stayed unreadable until the New York day ended."""


@dataclass(frozen=True, slots=True)
class TradingBot:
    """One trading day on the paper account (ADR 0009): exits at open + 15, the scan at
    close - 25, two re-checks from close - 16, then the entries at close - 15. Every fill is
    instant, at the fill model's price, from quotes the quote check accepts. A scan still
    running at close - 16 delays the re-checks and the entries, never past the cutoff.

    A quote that cannot price a fill is fetched again every quote_retry_seconds: an entry
    until the entry cutoff (close - 5), then it is skipped; an exit until close - 30 (the
    calendar refresh), and again after the entries until close - 5. On the front's expiry day
    a position still open then is closed with the front at its intrinsic value and the back at
    its last good quote of the day; otherwise it stays open (ERROR) and the next session tries
    again.

    The earnings calendar is fetched at the session start and again at close - 30 (it may
    have changed); the scan uses the later list if that fetch worked, else the earlier one. A
    failed fetch is retried every earnings_retry_minutes, and once more at the scan. With no
    calendar at all, the day has no scan and no entries (ERROR) and the exits go on: a
    calendar outage never stops the session.

    Every time comes from that day's trading calendar, so early closes move the whole day
    earlier. Only a calendar that was read can say the market is closed; an unreadable one is
    asked again until the New York day ends, then NoTradingCalendarError.
    Running it again on the same day (after a crash and a restart) resumes without
    duplicating a scan or a position.
    """

    clock: Clock
    calendar: TradingCalendar
    scanner: Scanner
    account: PaperAccount
    market_data: MarketDataProvider
    repository: TradeRepository
    scheduler: TradeScheduler
    sizer: FixedRiskSizer
    risk: RiskManager
    quote_check: QuoteCheck
    settings: SessionSettings

    def run_session(self) -> None:
        today = self.clock.now().astimezone(NEW_YORK).date()
        try:
            opens, closes = self._session_hours(today)
        except MarketClosedError:
            logger.info("%s is not a trading session; nothing to do", today)
            return
        alpaca = [p.position_id for p in self.repository.open_positions()
                  if p.fill_source == ALPACA_PAPER]  # fmt: skip
        if alpaca:
            logger.error(
                "Alpaca paper positions still open (%s): the simulated session does not run "
                "until they are closed",
                ", ".join(alpaca),
            )
            return
        s = self.settings
        scan_at = closes - timedelta(minutes=s.scan_minutes_before_close)
        entry_at = closes - timedelta(minutes=s.entry_minutes_before_close)
        cutoff = closes - timedelta(minutes=s.entry_cutoff_minutes_before_close)
        refresh_at = closes - timedelta(minutes=s.earnings_refresh_minutes_before_close)

        # A session restarted after the scan reuses it, and needs no calendar.
        record = self._saved_scan(today)
        reports = None if record else self._reports("at the session start")
        last_good: LastGood = {}
        self._wait_until(opens + timedelta(minutes=s.exit_minutes_after_open))
        if self.clock.now() < scan_at:
            # One round of exits first, so the marks never delay a fill; then the retries.
            first_round = self.clock.now()
            left = [p for p in self._due_positions() if not self._close(p, last_good)]
            self._mark(self._previous_scan(today), MarkPurpose.EXIT_MARK)
            if left:
                self._wait_until(first_round + timedelta(seconds=s.quote_retry_seconds))
                self._exit_due_positions(refresh_at, last_good)
        if record is None:
            reports = self._retry_reports(reports, refresh_at)
            self._wait_until(refresh_at)
            reports = self._reports("at the refresh") or reports
        self._wait_until(scan_at)
        if self.clock.now() < cutoff:
            if record is None:
                reports = reports or self._reports("at the scan")
                if reports is None:
                    logger.error("no earnings calendar today: no scan and no entries")
                else:
                    record = self.scanner.run(reports, ScanKind.SCHEDULED)
                    self._warn_if_slow(record)
            if record is not None:
                self._wait_until(entry_at)
                self._enter(record, cutoff)
                self._mark(record, MarkPurpose.ENTRY_MARK)
        else:
            logger.warning("session reached the entry cutoff %s; no entries today", cutoff)
        left = self._exit_due_positions(cutoff, last_good)
        self._close_at_the_cutoff(left, last_good, today)

    def equity(self) -> float | None:
        """The paper account's equity now, for the session record; None if it cannot be read."""
        try:
            return self.account.equity()
        except PortError as error:
            logger.warning("could not read equity: %s", error)
            return None

    def _session_hours(self, today: date) -> tuple[datetime, datetime]:
        """Today's open and close. An unreadable calendar is asked again until it answers or
        the New York day ends: the session never goes on with yesterday's date."""
        s = self.settings
        next_log: datetime | None = None  # None: no failure so far
        while True:
            try:
                hours = self.calendar.open_time(today), self.calendar.close_time(today)
            except TradingCalendarError as error:
                now = self.clock.now()
                if next_log is None:
                    logger.error(
                        "the trading calendar could not be read, trying again every %g seconds: %s",
                        s.calendar_retry_seconds,
                        error,
                    )
                elif now >= next_log:
                    logger.error("the trading calendar still cannot be read")
                if next_log is None or now >= next_log:
                    next_log = now + timedelta(minutes=s.calendar_log_minutes)
                self.clock.wait(s.calendar_retry_seconds)
                hours = None
            if self.clock.now().astimezone(NEW_YORK).date() != today:
                raise NoTradingCalendarError(f"the trading calendar was not read on {today}")
            if hours is not None:
                if next_log is not None:
                    logger.info("the trading calendar is back; the session goes on")
                return hours

    # Exits

    def _exit_due_positions(self, until: datetime, last_good: LastGood) -> list[Position]:
        """Closes every due position it can before until; returns those still open."""
        return self._in_rounds(
            self._due_positions(), until, lambda p: self._close(p, last_good), "exit"
        )

    def _due_positions(self) -> list[Position]:
        now = self.clock.now()
        return [p for p in self.repository.open_positions() if p.exit_at and p.exit_at <= now]

    def _close(self, position: Position, last_good: LastGood) -> bool:
        """True when closed; False to try again with a later quote. A refused quote is saved
        as an exit_rejected mark."""
        spread = position.spread
        try:
            quotes = self.market_data.get_leg_quotes((spread.front.contract, spread.back.contract))
        except PortError as error:
            self._refused(position, None, None, f"no quotes: {error}")
            return False
        front, back = quotes[spread.front.contract], quotes[spread.back.contract]
        now = self.clock.now()
        for leg, quote in ((spread.front, front), (spread.back, back)):
            side = traded_side(leg, OrderIntent.CLOSE)
            if self.quote_check.leg_problem(quote, side, now) is None:
                last_good[quote.contract] = quote
        problem = self.quote_check.problem(spread, OrderIntent.CLOSE, front, back, now)
        if problem is not None:
            self._refused(position, front, back, problem)
            return False
        closed = self.account.close(position, front, back)
        assert closed.exit is not None
        logger.info(
            "%s: closed %d at %.2f",
            closed.position_id,
            closed.entry.quantity,
            closed.exit.net_price,
        )
        return True

    def _refused(
        self,
        position: Position,
        front: OptionQuote | None,
        back: OptionQuote | None,
        reason: str,
    ) -> None:
        logger.warning("%s: not closed yet: %s", position.position_id, reason)
        # No quotes came back: the source is likely down, and a spot fetch would only wait too.
        spot = None if front is None else self.account.spot(position.symbol)
        mark = LegMark(
            self.clock.now(),
            MarkPurpose.EXIT_REJECTED,
            position.spread,
            None if front is None else leg_prices(front),
            None if back is None else leg_prices(back),
            spot,
            reason,
            position_id=position.position_id,
        )
        self.repository.save_marks((mark,))

    def _close_at_the_cutoff(
        self, positions: list[Position], last_good: LastGood, today: date
    ) -> None:
        for position in positions:
            spread = position.spread
            back = last_good.get(spread.back.contract)
            if spread.front.contract.expiry != today:
                logger.error(
                    "%s: no quote fit to close it today; still open, the next session tries again",
                    position.position_id,
                )
                continue
            try:
                spot = self.market_data.get_spot(position.symbol)[0]
            except PortError as error:
                logger.error(
                    "%s: the front expires today and no spot to value it: %s; still open",
                    position.position_id,
                    error,
                )
                continue
            if back is None:
                logger.error(
                    "%s: the front expires today and the back had no good quote all day; "
                    "still open",
                    position.position_id,
                )
                continue
            closed = self.account.close_at_expiry(position, back, spot)
            assert closed.exit is not None
            logger.warning(
                "%s: closed at the front's expiry: front at its intrinsic %.2f (spot %.2f), "
                "back at %.2f from its quote of %s; net %.2f",
                position.position_id,
                closed.exit.front_fill_price,
                spot,
                closed.exit.back_fill_price,
                back.quoted_at,
                closed.exit.net_price,
            )

    # Marks

    def _previous_scan(self, today: date) -> ScanRecord | None:
        """The previous session's scheduled scan: its spreads are the ones exiting today."""
        try:
            previous = self.calendar.previous_session(today)
        except TradingCalendarError as error:
            logger.warning("previous session unknown: trading calendar: %s", error)
            return None
        done = [s for s in self.repository.scans_on(previous) if s.kind is ScanKind.SCHEDULED]
        return done[-1] if done else None

    def _mark(self, scan: ScanRecord | None, purpose: MarkPurpose) -> None:
        """Both legs of every spread the scan built, traded or not, whatever its verdict, for
        Phase 9. Best effort: a failure is logged and the session goes on.
        shortcut: a session restarted after this step takes its marks again (rows with a later
        taken_at); dedupe by (purpose, day, signal) if restarts become common."""
        if scan is None:
            logger.info("no scheduled scan to take the %s marks from", purpose.value)
            return
        spreads = [(s.spread, s.signal_id) for s in scan.signals if s.spread is not None]
        legs = [c for spread, _ in spreads for c in (spread.front.contract, spread.back.contract)]
        contracts = list(dict.fromkeys(legs))  # each contract once, in order
        if not contracts:
            return
        try:
            quotes = self.market_data.get_quotes(contracts)
        except PortError as error:
            logger.warning("%s marks not taken: %s", purpose.value, error)
            return
        now = self.clock.now()
        marks = [
            LegMark(
                now,
                purpose,
                spread,
                _prices_of(quotes, spread.front.contract),
                _prices_of(quotes, spread.back.contract),
                signal_id=signal_id,
            )
            for spread, signal_id in spreads
        ]
        self.repository.save_marks(marks)
        logger.info(
            "%d %s marks saved (%d of %d contracts quoted)",
            len(marks),
            purpose.value,
            len(quotes),
            len(contracts),
        )

    # Entries

    def _warn_if_slow(self, scan: ScanRecord) -> None:
        took = scan.finished_at - scan.started_at
        if took > timedelta(minutes=self.settings.slow_scan_minutes):
            logger.warning(
                "the scan took %.1f minutes (%d reports); past the entry time it delays the "
                "re-checks and the entries",
                took.total_seconds() / 60,
                len(scan.signals),
            )

    def _saved_scan(self, today: date) -> ScanRecord | None:
        done = [s for s in self.repository.scans_on(today) if s.kind is ScanKind.SCHEDULED]
        if not done:
            return None
        logger.info("using today's scan from %s", done[-1].started_at)
        return done[-1]

    def _reports(self, when: str) -> ScanUniverse | None:
        """Today's and next session's reports, or None (logged) when no calendar answers."""
        try:
            return self.scanner.find_reports()
        except PortError as error:
            logger.warning("earnings calendar %s failed: %s", when, error)
            return None
        except Exception:  # whatever breaks in the calendar, the exits must still run
            logger.exception("earnings calendar %s failed unexpectedly", when)
            return None

    def _retry_reports(self, reports: ScanUniverse | None, until: datetime) -> ScanUniverse | None:
        while reports is None:
            next_try = self.clock.now() + timedelta(minutes=self.settings.earnings_retry_minutes)
            if next_try >= until:
                break
            self._wait_until(next_try)
            reports = self._reports("retry")
        return reports

    def _enter(self, record: ScanRecord, cutoff: datetime) -> None:
        held = {p.symbol for p in self.repository.open_positions()}
        # From the saved scans, so a session restarted after the scan locks the same spreads.
        day = record.started_at.astimezone(NEW_YORK).date()
        locks = spread_locks(self.repository.scans_on(day))
        candidates: list[EarningsEvent] = []
        for signal in record.signals:
            if signal.verdict is not Verdict.RECOMMENDED or signal.spread is None:
                continue
            symbol = signal.event.symbol
            if symbol in held:
                logger.info("%s: already held; not opening another", symbol)
                continue
            if symbol not in locks:
                logger.warning("%s: no saved scheduled scan with its spread; not entering", symbol)
                continue
            candidates.append(signal.event)
        latest = self._recheck(candidates, locks, cutoff)
        held_up = [latest[event.symbol] for event in candidates if event.symbol in latest]
        self._in_rounds(held_up, cutoff, lambda s: self._open(s, cutoff), "entry")

    def _recheck(
        self,
        candidates: list[EarningsEvent],
        locks: Mapping[str, SpreadLock],
        cutoff: datetime,
    ) -> dict[str, Signal]:
        """All candidates together, on their locked contracts; a symbol stays only if every
        re-check still recommends it."""
        latest: dict[str, Signal] = {}
        remaining = list(candidates)
        for round_number in range(1, self.settings.recheck_count + 1):
            if not remaining:
                break
            if round_number > 1:
                self.clock.wait(self.settings.recheck_gap_seconds)
            if self.clock.now() >= cutoff:
                logger.info("entry cutoff %s reached during re-checks; no entries", cutoff)
                return {}
            record = self.scanner.recheck(remaining, locks)
            by_symbol = {s.event.symbol: s for s in record.signals}
            for event in list(remaining):
                signal = by_symbol.get(event.symbol)
                if signal is None or signal.verdict is not Verdict.RECOMMENDED or not signal.spread:
                    verdict = signal.verdict.value if signal else "missing"
                    why = "; ".join(
                        f"{r.name}: {r.detail}" if r.detail else r.name
                        for r in (signal.failed() if signal else ())
                    )
                    logger.info(
                        "%s: RECOMMENDED did not hold on re-check %d (%s%s)",
                        event.symbol,
                        round_number,
                        verdict,
                        f": {why}" if why else "",
                    )
                    remaining.remove(event)
                    latest.pop(event.symbol, None)
                else:
                    latest[event.symbol] = signal
        return latest

    def _open(self, signal: Signal, cutoff: datetime) -> bool:
        """True when done (opened, or skipped for a reason a later quote does not change);
        False to try again with a later quote."""
        spread, event = signal.spread, signal.event
        assert spread is not None
        symbol = event.symbol
        try:
            window = self.scheduler.window_for(event)
        except TradingCalendarError as error:
            logger.warning("%s: not opened yet: trading calendar: %s", symbol, error)
            return False
        except (MarketClosedError, ValueError) as error:
            logger.warning("%s: not opened: %s", symbol, error)
            return True
        quotes = self._quotes(symbol, spread.front.contract, spread.back.contract)
        if quotes is None:
            return False
        if self.clock.now() >= cutoff:  # a slow fetch can start before it and end after
            logger.warning("%s: not opened: its quotes came after the entry cutoff", symbol)
            return True
        front, back = quotes
        problem = self.quote_check.problem(spread, OrderIntent.OPEN, front, back, self.clock.now())
        if problem is not None:
            logger.info("%s: not opened yet: %s", symbol, problem)
            return False
        price = self.account.model.calendar(spread, OrderIntent.OPEN, front, back)
        equity = self.account.equity()
        size = self.sizer.size(equity, price.net, spread.front.contract.multiplier)
        if size.contracts == 0:
            logger.info("%s: not opened: %s", symbol, size.reason)
            return True
        decision = self.risk.approve(
            spread,
            front,
            back,
            size.contracts,
            self.repository.open_positions(),
            equity,
            debit=price.net,
        )
        if not decision.approved:
            logger.info("%s: not opened [%s]: %s", symbol, decision.code, decision.reason)
            return True
        for warning in decision.warnings:
            logger.warning("%s: %s", symbol, warning)
        position = self.account.open(
            spread,
            price,
            size.contracts,
            front,
            back,
            position_id=f"{symbol}-{event.report_date.isoformat()}-open",
            exit_at=window.exit_at,
            spread_cost=decision.spread_cost,
            signal_id=signal.signal_id,
        )
        logger.info(
            "%s: opened %d at %.2f (mid %.2f), exit at %s",
            symbol,
            position.entry.quantity,
            position.entry.net_price,
            back.mid - front.mid,
            position.exit_at,
        )
        return True

    # Shared

    def _quotes(
        self, name: str, front: OptionContract, back: OptionContract
    ) -> tuple[OptionQuote, OptionQuote] | None:
        try:
            quotes = self.market_data.get_leg_quotes((front, back))
        except PortError as error:
            logger.warning("%s: no quotes: %s", name, error)
            return None
        return quotes[front], quotes[back]

    def _in_rounds[T](
        self, items: list[T], until: datetime, attempt: Callable[[T], bool], what: str
    ) -> list[T]:
        """Tries each item; those not done are tried again every quote_retry_seconds while the
        next round starts before until. Returns the items still not done."""
        pending = list(items)
        while pending and self.clock.now() < until:
            pending = [item for item in pending if not attempt(item)]
            next_round = self.clock.now() + timedelta(seconds=self.settings.quote_retry_seconds)
            if not pending or next_round >= until:
                break
            self._wait_until(next_round)
        if pending:
            logger.info("%d %s(s) not done by %s", len(pending), what, until)
        return pending

    def _wait_until(self, moment: datetime) -> None:
        remaining = (moment - self.clock.now()).total_seconds()
        if remaining > 0:
            self.clock.wait(remaining)


def _prices_of(
    quotes: Mapping[OptionContract, OptionQuote], contract: OptionContract
) -> LegPrices | None:
    quote = quotes.get(contract)
    return None if quote is None else leg_prices(quote)
