import logging
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta

from evbot.app.execution import ExecutionService
from evbot.app.scanner import Scanner, SpreadLock, spread_locks
from evbot.app.trade_scheduler import TradeScheduler
from evbot.domain.events import EarningsEvent
from evbot.domain.market_time import NEW_YORK
from evbot.domain.options import OptionContract
from evbot.domain.orders import OrderIntent, OrderStatus, OrderTicket
from evbot.domain.scans import ScanKind, ScanRecord
from evbot.domain.signals import Signal, Verdict
from evbot.domain.spreads import CalendarSpread
from evbot.domain.trades import Position
from evbot.ports.broker import Broker
from evbot.ports.clock import Clock
from evbot.ports.errors import PortError, TradingCalendarError
from evbot.ports.market_data import MarketDataProvider
from evbot.ports.trade_repository import TradeRepository
from evbot.ports.trading_calendar import TradingCalendar
from evbot.strategy.risk import RiskManager
from evbot.strategy.sizing import FixedRiskSizer

EXIT_WALK = timedelta(minutes=5)  # time given to one exit attempt's price walk
FINAL_WALK = timedelta(minutes=2)  # one natural-price attempt (a bad quote can hold it)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SessionSettings:
    exit_minutes_after_open: int
    scan_minutes_before_close: int
    entry_minutes_before_close: int
    entry_cutoff_minutes_before_close: int
    recheck_count: int
    recheck_gap_seconds: float
    max_exit_walks: int  # from this walk on, an exit prices at the natural of a good quote
    exit_natural_at: time  # New York: ...and from this time, whichever comes first
    exit_hard_stop: time  # New York: exits stop here; what is left needs a hand
    natural_retry_seconds: float  # natural-price walks of a position start this far apart
    max_exit_walks_per_session: int  # a position's exits stop for the day after this many


@dataclass(frozen=True, slots=True)
class TradingBot:
    """One trading day: exits at open + 15, the scan at close - 35, entries at close - 15.

    Every time comes from that day's calendar, so early closes move the whole day earlier.
    Running it again on the same day (after a crash and a restart) resumes without
    duplicating a scan, an order or a position.
    """

    clock: Clock
    calendar: TradingCalendar
    scanner: Scanner
    execution: ExecutionService
    broker: Broker
    market_data: MarketDataProvider
    repository: TradeRepository
    scheduler: TradeScheduler
    sizer: FixedRiskSizer
    risk: RiskManager
    settings: SessionSettings

    def run_session(self) -> None:
        today = self.clock.now().astimezone(NEW_YORK).date()
        try:
            opens, closes = self.calendar.open_time(today), self.calendar.close_time(today)
        except TradingCalendarError:
            logger.info("%s is not a trading session; nothing to do", today)
            return
        s = self.settings
        scan_at = closes - timedelta(minutes=s.scan_minutes_before_close)
        entry_at = closes - timedelta(minutes=s.entry_minutes_before_close)
        cutoff = closes - timedelta(minutes=s.entry_cutoff_minutes_before_close)

        self._reconcile(today)
        self._wait_until(opens + timedelta(minutes=s.exit_minutes_after_open))
        self._exit_due_positions(until=scan_at, cutoff=cutoff)
        self._wait_until(scan_at)
        if self.clock.now() >= cutoff:
            logger.warning("session reached the entry cutoff %s; no entries today", cutoff)
            return
        record = self._todays_scan(today)
        self._wait_until(entry_at)
        self._enter(record, cutoff)

    def equity(self) -> float | None:
        """The account's equity now, for the session record; None if the broker cannot say."""
        try:
            return self.broker.account_equity()
        except PortError as error:
            logger.warning("could not read equity: %s", error)
            return None

    # Exits

    def _exit_due_positions(self, until: datetime, cutoff: datetime) -> None:
        """Walk after walk until every due position is out. A stepping walk is followed at
        once by the next (never sooner than one walk step after it started, so a broker failing
        at once cannot spin); a natural-price walk by the next natural_retry_seconds after it
        started. A position gets at most max_exit_walks_per_session walks. At the hard stop
        the loop ends: the walk working then was cancelled at its deadline, and whatever is
        still open stays open, due again next session. Walks are counted per position for this
        session only; a restart counts again from one."""
        s = self.settings
        hard_stop = self._today_at(s.exit_hard_stop)
        walks: dict[str, int] = {}
        next_walk: dict[str, datetime] = {}  # when each position may start its next walk
        capped: set[str] = set()
        while True:
            due = []
            for position in self._due_positions():
                position_id = position.position_id
                if walks.get(position_id, 0) < s.max_exit_walks_per_session:
                    due.append(position)
                elif position_id not in capped:
                    capped.add(position_id)
                    logger.error(
                        "%s: still open after %d exit walks this session; no more exits "
                        "today, check by hand",
                        position_id,
                        s.max_exit_walks_per_session,
                    )
            if not due:
                return
            now = self.clock.now()
            if now >= hard_stop:
                for position in due:
                    logger.error(
                        "%s: still open at the hard stop %s; exits stop for today, check by hand",
                        position.position_id,
                        s.exit_hard_stop.strftime("%H:%M"),
                    )
                return
            for position in due:
                position_id = position.position_id
                started = self.clock.now()
                if started >= hard_stop or next_walk.get(position_id, started) > started:
                    continue
                walks[position_id] = walks.get(position_id, 0) + 1
                natural = self._exit(position, cutoff, walks[position_id])
                gap = s.natural_retry_seconds if natural else self.execution.pricing.step_seconds
                next_walk[position_id] = started + timedelta(seconds=gap)
            now = self.clock.now()
            # Only positions that may still walk: a capped one's next start, already past,
            # would make the loop spin.
            waiting = [
                next_walk.get(p.position_id, now)
                for p in self._due_positions()
                if walks.get(p.position_id, 0) < s.max_exit_walks_per_session
            ]
            wake = min([*waiting, hard_stop]) if waiting else now
            if wake >= until:
                return  # the next session tries again
            self._wait_until(wake)

    def _due_positions(self) -> list[Position]:
        now = self.clock.now()
        return [
            p
            for p in self.repository.open_positions()
            if not p.exit_failed and p.exit_at is not None and p.exit_at <= now
        ]

    def _exit(self, position: Position, cutoff: datetime, walk: int) -> bool:
        """One exit walk, the walk-th for this position today. It steps from the mid, and
        prices at the natural of a good quote from max_exit_walks or exit_natural_at. It never
        runs past the hard stop, nor past cutoff (close - 5 today): no exit order is sent, or
        walked, after it. Returns True for a natural-price walk."""
        now = self.clock.now()
        if now >= cutoff:
            logger.warning(
                "%s: past the order cutoff %s; no exit order this session",
                position.position_id,
                cutoff,
            )
            return False
        s = self.settings
        natural_at, hard_stop = self._today_at(s.exit_natural_at), self._today_at(s.exit_hard_stop)
        at_natural = walk >= s.max_exit_walks or now >= natural_at
        length = FINAL_WALK if at_natural else EXIT_WALK
        # A walk never runs past the next change of pricing mode, so the hard stop is on time.
        boundaries = [moment for moment in (natural_at, hard_stop) if moment > now]
        walk_deadline = min(now + length, cutoff, *boundaries)
        client_order_id = f"{position.position_id}-close-{now:%Y%m%dT%H%M%S}"
        try:
            closed, _ = self.execution.close(position, client_order_id, walk_deadline, at_natural)
        except PortError as error:
            logger.error("%s: exit attempt failed: %s", position.position_id, error)
            return at_natural
        if closed is not None and closed.exit is not None:
            logger.info(
                "%s: closed %d at %.2f",
                position.position_id,
                closed.entry.quantity,
                closed.exit.net_price,
            )
        return at_natural

    def _today_at(self, moment: time) -> datetime:
        today = self.clock.now().astimezone(NEW_YORK).date()
        return datetime.combine(today, moment, NEW_YORK)

    def _todays_scan(self, today: date) -> ScanRecord:
        done = [s for s in self.repository.scans_on(today) if s.kind is ScanKind.SCHEDULED]
        if done:
            logger.info("using today's scan from %s", done[-1].started_at)
            return done[-1]
        return self.scanner.run(self.scanner.find_reports(), ScanKind.SCHEDULED)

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
        for event in candidates:
            held_up = latest.get(event.symbol)
            if held_up is None:
                continue
            if self.clock.now() >= cutoff:
                logger.info("entry cutoff %s reached; not opening %s", cutoff, event.symbol)
                continue
            self._open(held_up, cutoff)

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
                logger.info("entry cutoff %s reached during re-checks; no orders", cutoff)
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

    def _open(self, signal: Signal, cutoff: datetime) -> None:
        spread, event = signal.spread, signal.event
        assert spread is not None
        symbol = event.symbol
        try:
            quotes = self.market_data.get_leg_quotes((spread.front.contract, spread.back.contract))
            equity = self.broker.account_equity()
            window = self.scheduler.window_for(event)
        except (PortError, ValueError) as error:
            logger.warning("%s: not opened: %s", symbol, error)
            return
        front, back = quotes[spread.front.contract], quotes[spread.back.contract]
        size = self.sizer.size(equity, back.mid - front.mid, spread.front.contract.multiplier)
        if size.contracts == 0:
            logger.info("%s: not opened: %s", symbol, size.reason)
            return
        decision = self.risk.approve(
            spread, front, back, size.contracts, self.repository.open_positions(), equity
        )
        if not decision.approved:
            logger.info("%s: not opened [%s]: %s", symbol, decision.code, decision.reason)
            return
        for warning in decision.warnings:
            logger.warning("%s: %s", symbol, warning)
        client_order_id = f"{symbol}-{event.report_date.isoformat()}-open"
        try:
            position = self.execution.open(
                spread,
                size.contracts,
                client_order_id,
                deadline=cutoff,
                exit_at=window.exit_at,
                spread_cost=decision.spread_cost,
                signal_id=signal.signal_id,
            )
            if position is None:
                position = self._open_at_natural(
                    spread, client_order_id, cutoff, window.exit_at, equity, signal.signal_id
                )
        except PortError as error:
            logger.error("%s: entry failed: %s", symbol, error)
            return
        if position is None:
            logger.info("%s: no fill before %s", symbol, cutoff)
        else:
            logger.info(
                "%s: opened %d at %.2f, exit at %s",
                symbol,
                position.entry.quantity,
                position.entry.net_price,
                position.exit_at,
            )

    def _open_at_natural(
        self,
        spread: CalendarSpread,
        entry_id: str,
        cutoff: datetime,
        exit_at: datetime,
        equity: float,
        signal_id: str,
    ) -> Position | None:
        """One last entry order at the current natural debit, after the walk did not fill.

        Paper fills seem to need the natural, and the spread-cost check already assumes
        natural fills both ways. The trade is sized again at the natural debit (so the risk per
        trade holds) and checked again at the current quotes. The order has its own client id,
        because the walk's id belongs to its cancelled order; the position keeps the entry id.
        """
        symbol = spread.underlying
        if self.clock.now() >= cutoff:
            logger.info("%s: entry cutoff %s reached; no attempt at the natural", symbol, cutoff)
            return None
        quotes = self.market_data.get_leg_quotes((spread.front.contract, spread.back.contract))
        front, back = quotes[spread.front.contract], quotes[spread.back.contract]
        natural = self.execution.pricing.natural(OrderIntent.OPEN, front, back)
        size = self.sizer.size(equity, natural, spread.front.contract.multiplier)
        if size.contracts == 0:
            logger.info("%s: no attempt at the natural %.2f: %s", symbol, natural, size.reason)
            return None
        decision = self.risk.approve(
            spread,
            front,
            back,
            size.contracts,
            self.repository.open_positions(),
            equity,
            debit=natural,
        )
        if not decision.approved:
            logger.info(
                "%s: no attempt at the natural %.2f [%s]: %s",
                symbol,
                natural,
                decision.code,
                decision.reason,
            )
            return None
        for warning in decision.warnings:
            logger.warning("%s: at the natural: %s", symbol, warning)
        logger.info(
            "%s: the walk did not fill; one attempt at the natural %.2f for %d",
            symbol,
            natural,
            size.contracts,
        )
        return self.execution.open(
            spread,
            size.contracts,
            f"{entry_id}-nat",
            deadline=cutoff,
            exit_at=exit_at,
            at_natural=True,
            position_id=entry_id,
            max_price=natural,  # the price the risk check approved, never more
            spread_cost=decision.spread_cost,
            signal_id=signal_id,
        )

    # Reconciliation

    def _reconcile(self, today: date) -> None:
        """Settle every order an earlier session left unfinished (that adopts the fills of our
        own orders), close what the broker no longer holds at all, then compare holdings."""
        self._settle_unfinished_orders(today)
        for position in self.repository.open_positions():
            if position.exit_failed:
                logger.error(
                    "%s: exit_failed position still open; close it by hand", position.position_id
                )
        try:
            held = self.broker.held_contracts()
        except PortError as error:
            logger.error("could not read broker holdings: %s", error)
            return
        self._close_what_the_broker_no_longer_holds(held)

        expected: defaultdict[OptionContract, int] = defaultdict(int)
        for position in self.repository.open_positions():
            if not position.long_back_only:
                expected[position.spread.front.contract] -= position.entry.quantity
            expected[position.spread.back.contract] += position.entry.quantity
        for contract in sorted(set(expected) | set(held), key=str):
            if expected.get(contract, 0) != held.get(contract, 0):
                logger.error(
                    "holdings mismatch for %s: positions say %d, broker holds %d",
                    contract,
                    expected.get(contract, 0),
                    held.get(contract, 0),
                )

    def _close_what_the_broker_no_longer_holds(self, held: Mapping[OptionContract, int]) -> None:
        """An open position none of whose contracts the broker holds was closed outside the bot
        (by hand in the broker's app, or by expiry): it is marked closed by hand, with no exit
        price, and never sent another order."""
        for position in self.repository.open_positions():
            legs = position.spread.back, position.spread.front
            contracts = [leg.contract for leg in legs[: 1 if position.long_back_only else 2]]
            if any(held.get(contract, 0) for contract in contracts):
                continue
            self.repository.save_position(position.close_by_hand(self.clock.now()))
            logger.error(
                "%s: no longer held at the broker; marked closed by hand with no exit price "
                "(check the fill by hand)",
                position.position_id,
            )

    def _settle_unfinished_orders(self, today: date) -> None:
        """Orders whose last saved state is not final, from every order log: one left
        unsettled (the broker was down, or its fill applied to nothing) is tried again each
        session. Pending ones are looked up (never sent: not_sent), working ones are
        cancelled, and a fill no position shows is adopted."""
        earlier = [day for day in self.repository.order_days() if day < today]
        latest: dict[str, OrderTicket] = {}
        for day in [*earlier, today]:
            for ticket in self.repository.orders_on(day):
                latest[ticket.client_order_id] = ticket
        queue = [ticket for ticket in latest.values() if not ticket.is_done]
        settled: set[str] = set()
        while queue:
            ticket = queue.pop(0)
            try:
                found = self._settle(ticket, settled)
            except PortError as error:
                logger.error("could not settle %s: %s", ticket.client_order_id, error)
                continue
            if found is not None and found.client_order_id not in latest:
                latest[found.client_order_id] = found
                queue.append(found)

    def _settle(self, ticket: OrderTicket, settled: set[str]) -> OrderTicket | None:
        """Returns a later order of the same walk to settle too, when the broker's record shows
        this one was replaced by an order no saved state mentions."""
        cid = ticket.client_order_id
        if ticket.status is OrderStatus.PENDING:
            current = self.broker.find_order(cid, ticket.spread)  # follows replacements
            if current is None:
                self.repository.save_order(replace(ticket, status=OrderStatus.NOT_SENT))
                logger.warning("%s never reached the broker; marked not_sent", cid)
                return None
        else:
            current = self.broker.order(ticket)
        current = replace(current, position_id=ticket.position_id)
        if current.client_order_id != cid:
            # Sent, then replaced by a later order of its walk: that one carries any fill.
            self.repository.save_order(replace(ticket, status=OrderStatus.CANCELLED))
            return current
        if current.order_id in settled:
            return None
        settled.add(current.order_id)
        if not current.is_done:
            self.broker.cancel(current.order_id)
            current = replace(self.broker.order(current), position_id=ticket.position_id)
            logger.warning(
                "cancelled %s (%s), left working by an earlier session", cid, current.order_id
            )
        # The positions first: the fill record is saved after them. A fill that applies to
        # nothing stays unsettled, so it surfaces again next session.
        if current.filled_quantity and not self._adopt(current):
            return None
        self.repository.save_order(replace(current, priced_from=ticket.priced_from))
        return None

    def _adopt(self, ticket: OrderTicket) -> bool:
        """False when the fill could not be applied: a position is blocked for a hand."""
        cid = ticket.client_order_id
        if self.execution.shows(ticket):
            logger.info("%s: its fill is already in the positions; nothing to adopt", cid)
            return True
        if ticket.leg is not None:
            # A legged exit's fill: which part is long back only is not known any more.
            self._needs_a_hand(
                ticket,
                f"leg order {cid} filled {ticket.filled_quantity} at the broker but no "
                "position shows it",
            )
            return True
        day = ticket.submitted_at.astimezone(NEW_YORK).date()
        exit_session = self.calendar.next_session(day)
        exit_at = self.calendar.open_time(exit_session) + timedelta(
            minutes=self.settings.exit_minutes_after_open
        )
        adopted = self.execution.adopt(ticket, exit_at)
        if adopted is None:
            # shows() was false, so this fill is in no position: a close for a position that
            # is not open, a fill larger than its position, or a record without a position id.
            self._needs_a_hand(
                ticket,
                f"fill could not be applied to any position; check by hand (client id {cid}, "
                f"order {ticket.order_id}, {ticket.intent.value} {ticket.filled_quantity} at "
                f"{ticket.fill_price})",
            )
            return False
        logger.warning(
            "%s: adopted a %s fill of %d at %.2f found at the broker",
            adopted.position_id,
            ticket.intent.value,
            ticket.filled_quantity,
            ticket.fill_price or 0.0,
        )
        return True

    def _needs_a_hand(self, ticket: OrderTicket, problem: str) -> None:
        """Marks the order's position exit_failed, if one is open: no more automatic exits,
        and its symbol stays held, so no new entry until it is resolved by hand."""
        position_id = ticket.position_id
        for position in self.repository.open_positions():
            if position_id and position.position_id == position_id:
                self.repository.save_position(position.mark_exit_failed())
        logger.error(
            "%s: %s; position marked exit_failed and no new %s entry until it is resolved",
            position_id or "(no position id)",
            problem,
            ticket.spread.underlying,
        )

    def _wait_until(self, moment: datetime) -> None:
        remaining = (moment - self.clock.now()).total_seconds()
        if remaining > 0:
            self.clock.wait(remaining)
