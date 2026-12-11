import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from evbot.app.market_snapshot import MarketSnapshots
from evbot.domain.options import OptionContract, OptionQuote
from evbot.domain.orders import (
    MarketSnapshot,
    OrderIntent,
    OrderPricing,
    OrderStatus,
    OrderTicket,
    SpreadLeg,
)
from evbot.domain.signals import LegPrices
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.domain.trades import Fill, Position, SpreadCostEstimate
from evbot.ports.broker import Broker
from evbot.ports.clock import Clock
from evbot.ports.errors import BrokerError, PortError
from evbot.ports.market_data import MarketDataProvider
from evbot.ports.trade_repository import TradeRepository
from evbot.strategy.pricing import MIN_PRICE, ExitQuoteCheck, PricingPolicy

logger = logging.getLogger(__name__)

Quotes = Mapping[OptionContract, OptionQuote]


@dataclass(frozen=True, slots=True)
class _Outcome:
    ticket: OrderTicket | None
    market: MarketSnapshot | None  # both legs and the spot when the fill was seen
    close_debit: float | None = None  # a close that found no value left: what it costs now


@dataclass(frozen=True, slots=True)
class ExecutionService:
    """Works one order at a time: fresh quotes, a limit from the pricing policy, re-priced
    every step until filled, out of steps or past the deadline, then cancelled.

    The walk follows a schedule built once from its first quotes (mid to the cap for an open,
    mid to the natural for a close), because later quotes are noisy: re-centring on each new
    mid stalled orders. Later fetches are recorded and only cap the schedule: an order never
    pays more than the current natural, or asks less than the current natural credit. A mid
    that moves more than max_quote_drift_pct from the first one is logged. The walk only moves
    toward the market: an opening limit never drops below the one already sent and a closing
    limit never rises above it. Replacements get client ids <base>-r1, -r2..., and a restart finds
    the live order through the broker's replacement chain and carries on the walk.

    Every order is recorded as pending before it is sent. If a submit or replace fails (a
    lost reply, a refusal, an order that filled first), the broker is asked what happened and
    the walk goes on from there; a pending record nothing explains is left for the session's
    reconciliation. A partial fill ends the walk: the rest is cancelled, never re-priced.
    An order state with a fill is saved only after the positions it changes, so a crash in
    between leaves the order unsettled and reconciliation finds the position already shows it.

    For the records, a market snapshot (both legs and the spot) is taken right after every
    send and when a fill is seen. It is best effort and never costs the walk time: a pause
    runs from the send, so the snapshot is taken out of it, and none is taken that could run
    past a deadline. A legged exit's front buy-back takes none, so the back sale goes out at
    once; that sale's own send snapshot records both legs a moment later.

    A close checks every quote before pricing from it (ExitQuoteCheck): on a bad one it neither
    steps nor sends, keeps the live order at its limit and re-quotes after
    bad_quote_wait_seconds; a failed fetch is treated the same. The walk's schedule comes from
    its first good quote. Entries are never checked.

    A calendar whose mid is at or below the minimum price has no value left (both legs deep in
    the money): no credit can close it. The walk stops (cancelling any live order) and the
    calendar is closed as a debit by legging out at the natural, the same price a debit
    calendar order would get, unless that costs more than max_close_debit a spread. So is a
    natural-price close whose natural is a debit (front ask above back bid) on a good quote:
    the mid may still show a credit, but no credit order can fill. Both need a two-sided
    quote (a back bid and a front ask); a one-sided one is held like any bad quote.

    A close goes out as one calendar (mleg) order. If the broker refuses it, the calendar is
    closed leg by leg: first the short front is bought back (that removes the assignment
    risk), then the long back is sold, each with its own walk. A position whose front is
    bought back but whose back is not sold yet is "long back only"; closing it again only
    sells the back.
    """

    broker: Broker
    market_data: MarketDataProvider
    pricing: PricingPolicy
    repository: TradeRepository
    clock: Clock
    max_quote_drift_pct: float
    lookup_attempts: int
    lookup_gap_seconds: float
    snapshots: MarketSnapshots
    exit_quotes: ExitQuoteCheck
    bad_quote_wait_seconds: float
    max_close_debit: float

    def open(
        self,
        spread: CalendarSpread,
        quantity: int,
        client_order_id: str,
        deadline: datetime,
        exit_at: datetime,
        at_natural: bool = False,
        position_id: str | None = None,
        max_price: float | None = None,
        spread_cost: SpreadCostEstimate | None = None,
        signal_id: str = "",
    ) -> Position | None:
        """position_id defaults to client_order_id; a second order for the same entry (the
        natural-price attempt) passes the first one's id, so a restart still finds it.
        max_price is a ceiling on every limit sent: the price the risk check approved."""
        position_id = position_id or client_order_id
        already = [p for p in self.repository.open_positions() if p.position_id == position_id]
        if already:
            return already[0]
        outcome = self._work(
            spread,
            OrderIntent.OPEN,
            quantity,
            client_order_id,
            deadline,
            at_natural,
            ceiling=max_price,
            position_id=position_id,
        )
        filled = self._calendar_fill(outcome)
        if filled is None:
            return None
        position = Position(
            spread,
            filled,
            position_id=position_id,
            exit_at=exit_at,
            spread_cost=spread_cost,
            entry_signal_id=signal_id,
        )
        self.repository.save_position(position)
        self._record_fill(outcome)
        return position

    def close(
        self,
        position: Position,
        client_order_id: str,
        deadline: datetime,
        at_natural: bool,
    ) -> tuple[Position | None, Position | None]:
        """(the part closed, the part still open); either may be None.

        After a partial legged exit two parts can stay open; both are saved, and the one
        returned is the calendar part, because its short front still carries the risk.
        """
        if position.long_back_only:
            return self._sell_back(position, client_order_id, deadline, at_natural)
        quantity = position.entry.quantity
        outcome = self._work(
            position.spread,
            OrderIntent.CLOSE,
            quantity,
            client_order_id,
            deadline,
            at_natural,
            position_id=position.position_id,
        )
        if outcome.ticket is not None and outcome.ticket.status is OrderStatus.REJECTED:
            logger.warning(
                "%s: the calendar close was refused; closing leg by leg", client_order_id
            )
            return self._leg_out(position, client_order_id, deadline, at_natural)
        if outcome.close_debit is not None:
            return self._debit_close(position, client_order_id, deadline, outcome.close_debit)
        filled = self._calendar_fill(outcome)
        if filled is None:
            return None, position
        result = self._closed(position, filled)
        self._record_fill(outcome)
        return result

    # Legging out

    def _debit_close(
        self, position: Position, client_order_id: str, deadline: datetime, debit: float
    ) -> tuple[Position | None, Position | None]:
        if debit > self.max_close_debit:
            logger.error(
                "%s: exit_debit_close refused: closing costs %.2f a spread, above "
                "max_close_debit %.2f; check by hand",
                client_order_id,
                debit,
                self.max_close_debit,
            )
            return None, position
        logger.warning(
            "%s: exit_debit_close: the calendar has no value left; legging out at the natural "
            "for a %.2f debit",
            client_order_id,
            debit,
        )
        return self._leg_out(position, client_order_id, deadline, at_natural=True)

    def _leg_out(
        self,
        position: Position,
        client_order_id: str,
        deadline: datetime,
        at_natural: bool,
    ) -> tuple[Position | None, Position | None]:
        quantity = position.entry.quantity
        outcome = self._work(
            position.spread,
            OrderIntent.CLOSE,
            quantity,
            f"{client_order_id}-front",
            deadline,
            at_natural,
            SpreadLeg.FRONT,
            position_id=position.position_id,
            fill_snapshot=False,  # the back sale goes out right away
        )
        bought = self._leg_fill(outcome, position.spread.front.contract)
        if bought is None:
            logger.warning("%s: the front was not bought back", client_order_id)
            return None, position
        calendar_rest = None
        if bought.quantity < quantity:
            position, calendar_rest = position.split(bought.quantity)
            self.repository.save_position(calendar_rest)
        back_only = position.close_front(bought)
        self.repository.save_position(back_only)
        self._record_fill(outcome)
        logger.info(
            "%s: front bought back at %.2f; selling the back", client_order_id, bought.net_price
        )
        closed, back_rest = self._sell_back(back_only, client_order_id, deadline, at_natural)
        return closed, calendar_rest or back_rest

    def _sell_back(
        self,
        position: Position,
        client_order_id: str,
        deadline: datetime,
        at_natural: bool,
    ) -> tuple[Position | None, Position | None]:
        bought = position.front_closed
        assert bought is not None
        quantity = position.entry.quantity
        outcome = self._work(
            position.spread,
            OrderIntent.CLOSE,
            quantity,
            f"{client_order_id}-back",
            deadline,
            at_natural,
            SpreadLeg.BACK,
            position_id=position.position_id,
        )
        sold = self._leg_fill(outcome, position.spread.back.contract)
        if sold is None:
            logger.warning("%s: the back was not sold; long back only", client_order_id)
            return None, position
        # The exit is the whole calendar's: back sale minus front buy-back, both legs' markets.
        exit_fill = Fill(
            sold.net_price - bought.net_price,
            sold.quantity,
            sold.filled_at,
            front=sold.front or bought.front,
            back=sold.back,
            order_id=sold.order_id,
            spot=sold.spot,
            front_fill_price=bought.net_price,
            back_fill_price=sold.net_price,
        )
        result = self._closed(position, exit_fill)
        self._record_fill(outcome)
        return result

    # Fills found by reconciliation

    def adopt(self, ticket: OrderTicket, exit_at: datetime) -> Position | None:
        """Applies a calendar order's fill that no position shows yet, found after a lost reply
        or a crash: an open fill becomes a position (exiting at exit_at), a close fill closes or
        splits its position. Returns the position made or closed, or None when nothing applies
        (a position already shows the open, or the close's position is not open any more)."""
        fill = self._calendar_fill(_Outcome(ticket, None))
        if fill is None or ticket.leg is not None or self.shows(ticket):
            return None
        position_id = ticket.position_id
        open_now = self.repository.open_positions()
        if ticket.intent is OrderIntent.OPEN:
            if any(
                p.position_id == position_id or p.position_id.startswith(f"{position_id}:")
                for p in open_now
            ):
                return None
            position = Position(ticket.spread, fill, position_id=position_id, exit_at=exit_at)
            self.repository.save_position(position)
            return position
        held = [p for p in open_now if p.position_id == position_id and not p.long_back_only]
        if not held or fill.quantity > held[0].entry.quantity:
            return None
        closed, _ = self._closed(held[0], fill)
        return closed

    def shows(self, ticket: OrderTicket) -> bool:
        """True when a stored position, open or closed, already holds this order's fill."""
        return any(
            fill is not None and fill.order_id == ticket.order_id
            for position in self.repository.all_positions()
            for fill in (position.entry, position.exit, position.front_closed)
        )

    def _closed(
        self, position: Position, exit_fill: Fill
    ) -> tuple[Position | None, Position | None]:
        if exit_fill.quantity == position.entry.quantity:
            closed = position.close(exit_fill)
            self.repository.save_position(closed)
            return closed, None
        part, rest = position.split(exit_fill.quantity)
        closed = part.close(exit_fill)
        self.repository.save_position(closed)
        self.repository.save_position(rest)
        return closed, rest

    # Working one order

    def _work(
        self,
        spread: CalendarSpread,
        intent: OrderIntent,
        quantity: int,
        client_order_id: str,
        deadline: datetime,
        at_natural: bool,
        leg: SpreadLeg | None = None,
        ceiling: float | None = None,
        position_id: str = "",
        fill_snapshot: bool = True,
    ) -> _Outcome:
        ticket = self.broker.find_order(client_order_id, spread)
        if ticket is not None:
            ticket = replace(ticket, position_id=position_id)
        if ticket is not None and ticket.is_done:
            # This order already ran (e.g. before a restart); never send it twice.
            return _Outcome(ticket, None)
        replacements = 0
        first_attempt = 0
        if ticket is not None:
            # A restart mid-walk: carry on from the live order, never send a new one.
            replacements = _replacement_number(ticket.client_order_id, client_order_id)
            first_attempt = replacements + 1
            logger.info(
                "%s: resuming the working order %s at %.2f",
                client_order_id,
                ticket.client_order_id,
                ticket.limit_price,
            )
        contracts = _traded(spread, leg)
        replaced: OrderTicket | None = None  # the order the live one replaced
        schedule: dict[int, float] = {}  # step -> limit, from the first quotes of this walk
        first_mid: float | None = None
        attempts: list[int | None] = (
            [None] if at_natural else list(range(first_attempt, self.pricing.steps))
        )
        checking = intent is OrderIntent.CLOSE
        close_debit: float | None = None
        previous_mid: float | None = None
        held_on_bad = False  # one WARNING per walk; the holds after it log at INFO
        index = 0
        while index < len(attempts):
            attempt = attempts[index]
            if self.clock.now() >= deadline:
                logger.info("%s: deadline %s reached", client_order_id, deadline)
                break
            problem: str | None = None
            try:
                quotes = self.market_data.get_leg_quotes(contracts)
            except PortError as error:
                if not checking:
                    logger.warning(
                        "%s: no leg quotes (%s); skipping a step", client_order_id, error
                    )
                    self._pause(deadline, since=self.clock.now())
                    index += 1
                    continue
                problem = str(error)
            else:
                fetched_at = self.clock.now()
                natural = self._price(spread, intent, leg, None, quotes)
                mid = _mid(spread, leg, quotes)
                debit = _close_debit(spread, quotes) if checking and leg is None else None
                if debit is not None and mid <= MIN_PRICE:
                    # No value left, so no credit to ask for: the caller closes it as a debit.
                    close_debit = debit
                    break
                if checking:
                    sold, bought = _by_side(spread, intent, leg, quotes)
                    problem = self.exit_quotes.problem(natural, mid, previous_mid, sold, bought)
                    previous_mid = mid
            if problem is not None:
                ticket = self._hold(client_order_id, ticket, problem, deadline, held_on_bad)
                held_on_bad = True
                if ticket is not None and (
                    ticket.is_done or ticket.status is OrderStatus.PARTIALLY_FILLED
                ):
                    break  # filled, partly filled or ended during the hold: never re-price it
                continue
            if attempt is None and debit is not None and debit > 0:
                # The natural stage of a good quote: a natural that is a debit can never fill
                # as a credit, whatever the mid shows, so the caller closes it as a debit.
                close_debit = debit
                break
            index += 1
            paying = _pays(spread, intent, leg)
            if attempt is None:
                scheduled = natural
            else:
                if not schedule:
                    first_mid = mid
                    schedule = {
                        step: self._price(spread, intent, leg, step, quotes)
                        for step in attempts
                        if step is not None
                    }
                else:
                    self._log_drift(client_order_id, first_mid, mid)
                scheduled = schedule[attempt]
            # Never pay more than the market's natural now, nor ask less than its natural credit.
            capped = min(scheduled, natural) if paying else max(scheduled, natural)
            if ceiling is not None and paying and capped > ceiling:
                # Never more than was approved, even if it may not fill now.
                logger.warning(
                    "%s: the market now asks %.2f, above the approved %.2f; sending %.2f",
                    client_order_id,
                    capped,
                    ceiling,
                    ceiling,
                )
                capped = ceiling
            price = capped
            if ticket is not None and attempt is not None:
                previous = ticket.limit_price
                price = max(previous, capped) if paying else min(previous, capped)
            pricing = OrderPricing(
                attempt,
                price,
                scheduled,
                price != capped,
                fetched_at,
                _prices_of(quotes, spread.front.contract),
                _prices_of(quotes, spread.back.contract),
            )
            sent_at = self.clock.now()
            if ticket is not None and price == ticket.limit_price:
                logger.info(
                    "%s: holding at %.2f (step %.2f, natural now %.2f)",
                    client_order_id,
                    price,
                    scheduled,
                    natural,
                )
            else:
                if ticket is None:
                    sent_id = client_order_id
                else:
                    replacements += 1
                    sent_id = f"{client_order_id}-r{replacements}"
                    replaced = ticket
                pending = OrderTicket(
                    f"pending:{sent_id}",
                    sent_id,
                    spread,
                    intent,
                    quantity,
                    price,
                    OrderStatus.PENDING,
                    self.clock.now(),
                    leg=leg,
                    priced_from=pricing,
                    position_id=position_id,
                )
                self.repository.save_order(pending)  # first, so a lost reply is never lost
                try:
                    if ticket is None:
                        ticket = self.broker.submit(
                            spread, intent, quantity, price, client_order_id, leg=leg
                        )
                    else:
                        ticket = self.broker.replace(ticket, price, sent_id)
                except BrokerError as error:
                    ticket = self._recover(pending, client_order_id, spread, deadline, error)
                sent_at = self.clock.now()
                # Taken out of the pause that follows: the next step is timed from sent_at. Not
                # for an order already done (a recovered fill): its fill snapshot comes next.
                if not ticket.is_done:
                    market = self.snapshots.take(spread, deadline)
                    pricing = replace(
                        pricing,
                        front=pricing.front or market.front,
                        back=pricing.back or market.back,
                        spot=market.spot,
                        spot_at=market.spot_at,
                    )
            ticket = replace(ticket, priced_from=pricing, position_id=position_id)
            self._record(ticket)
            if ticket.status is OrderStatus.REJECTED:
                earlier = self._earlier_fill(replaced)
                if earlier is not None:
                    return self._filled(earlier, spread, deadline, fill_snapshot)
                logger.warning("%s: rejected at %.2f", client_order_id, price)
                return _Outcome(ticket, None)
            if not ticket.is_done and ticket.status is not OrderStatus.PARTIALLY_FILLED:
                self._pause(deadline, since=sent_at)
                ticket = self._check(ticket)
            if ticket.status is OrderStatus.FILLED:
                return self._filled(ticket, spread, deadline, fill_snapshot)
            if ticket.status is OrderStatus.REJECTED:
                earlier = self._earlier_fill(replaced)
                if earlier is not None:
                    return self._filled(earlier, spread, deadline, fill_snapshot)
            if ticket.is_done:
                # Refused after it was accepted, or cancelled outside the bot: never re-price.
                logger.warning("%s: order ended as %s", client_order_id, ticket.status.value)
                if ticket.filled_quantity:
                    return self._filled(ticket, spread, deadline, fill_snapshot)
                return _Outcome(ticket, None)
            if ticket.status is OrderStatus.PARTIALLY_FILLED:
                # Never re-price a partly filled order: a replacement may not carry its fills.
                logger.info(
                    "%s: %d of %d filled; cancelling the rest",
                    client_order_id,
                    ticket.filled_quantity,
                    ticket.quantity,
                )
                break
        if ticket is not None and not ticket.is_done:
            self.broker.cancel(ticket.order_id)
            ticket = self._check(ticket)
            logger.info(
                "%s: cancelled the working order (%s)", client_order_id, ticket.status.value
            )
        if ticket is not None and ticket.filled_quantity:
            return self._filled(ticket, spread, deadline, fill_snapshot)
        return _Outcome(ticket, None, close_debit)

    def _filled(
        self, ticket: OrderTicket, spread: CalendarSpread, deadline: datetime, snapshot: bool
    ) -> _Outcome:
        """The walk's end with a fill: the market right after it, kept on the order and its
        fills (none when the caller sends another order at once)."""
        market = self.snapshots.take(spread, deadline) if snapshot else None
        return _Outcome(replace(ticket, fill_market=market), market)

    def _price(
        self,
        spread: CalendarSpread,
        intent: OrderIntent,
        leg: SpreadLeg | None,
        attempt: int | None,
        quotes: Quotes,
    ) -> float:
        """This attempt's limit from these quotes alone; attempt None is the natural price."""
        if leg is None:
            front, back = quotes[spread.front.contract], quotes[spread.back.contract]
            if attempt is None:
                return self.pricing.natural(intent, front, back)
            return self.pricing.limit(intent, attempt, front, back)
        traded = _leg(spread, leg)
        side = traded.side if intent is OrderIntent.OPEN else traded.side.opposite
        quote = quotes[traded.contract]
        if attempt is None:
            return self.pricing.leg_natural(side, quote)
        return self.pricing.leg_limit(side, attempt, quote)

    def _hold(
        self,
        client_order_id: str,
        ticket: OrderTicket | None,
        problem: str,
        deadline: datetime,
        warned: bool,
    ) -> OrderTicket | None:
        """A bad quote: no step and no send; the live order (if any) keeps its limit while the
        quote is fetched again shortly. Returns the live order's state after the wait, since it
        may fill meanwhile."""
        holding = "nothing sent yet" if ticket is None else f"holding at {ticket.limit_price:.2f}"
        logger.log(
            logging.INFO if warned else logging.WARNING,
            "%s: bad quote (%s); %s, re-quoting in %gs",
            client_order_id,
            problem,
            holding,
            self.bad_quote_wait_seconds,
        )
        self._pause(deadline, since=self.clock.now(), seconds=self.bad_quote_wait_seconds)
        return None if ticket is None else self._check(ticket)

    def _log_drift(self, client_order_id: str, first_mid: float | None, mid: float) -> None:
        """Logs only: the data says whether the walk should react to a moving market."""
        if not first_mid:
            return
        moved = (mid - first_mid) / abs(first_mid)
        if abs(moved) > self.max_quote_drift_pct:
            logger.warning(
                "%s: mid moved %.1f%% from the first quotes (%.2f to %.2f)",
                client_order_id,
                abs(moved) * 100,
                first_mid,
                mid,
            )

    def _earlier_fill(self, replaced: OrderTicket | None) -> OrderTicket | None:
        """A replacement is refused when the order it replaces filled first, either at once or
        a moment later. Then that fill is the outcome, not a refusal (which would start a
        leg-out of a position that is already closed)."""
        if replaced is None:
            return None
        earlier = self._check(replaced)
        if not earlier.filled_quantity:
            return None
        logger.info(
            "%s filled before its replacement landed; using that fill", earlier.client_order_id
        )
        return earlier

    def _recover(
        self,
        pending: OrderTicket,
        base_id: str,
        spread: CalendarSpread,
        deadline: datetime,
        error: BrokerError,
    ) -> OrderTicket:
        """After a failed submit or replace, the broker's own record says what happened. A
        replace that never took leaves the order found (live or filled) in charge, and its
        pending record is marked not_sent. Nothing found: the error stands, and the pending
        record is left for the session's reconciliation."""
        logger.warning("%s: %s; looking the order up", pending.client_order_id, error)
        found = self._look_up(base_id, spread, deadline)
        if found is None:
            logger.error(
                "%s: not found at the broker; left pending for reconciliation",
                pending.client_order_id,
            )
            raise error
        if found.client_order_id != pending.client_order_id:
            self.repository.save_order(replace(pending, status=OrderStatus.NOT_SENT))
        return found

    def _look_up(
        self, base_id: str, spread: CalendarSpread, deadline: datetime
    ) -> OrderTicket | None:
        """The order by its base id (following replacements), retried a few times; never
        waiting past the deadline."""
        gap = timedelta(seconds=self.lookup_gap_seconds)
        for attempt in range(self.lookup_attempts):
            if attempt:
                if self.clock.now() + gap > deadline:
                    break
                self.clock.wait(self.lookup_gap_seconds)
            try:
                found = self.broker.find_order(base_id, spread)
            except PortError as error:
                logger.warning("%s: lookup failed (%s)", base_id, error)
                continue
            if found is not None:
                return found
        return None

    def _check(self, ticket: OrderTicket) -> OrderTicket:
        """The order's state now, saved only when it changed. The broker's re-read can differ
        in details such as submitted_at's microseconds, which are not a change."""
        current = replace(
            self.broker.order(ticket),
            priced_from=ticket.priced_from,
            position_id=ticket.position_id,
        )
        if _state(current) != _state(ticket):
            self._record(current)
        return current

    def _record(self, ticket: OrderTicket) -> None:
        """Saves an order state, except one with a fill: that waits for _record_fill, after the
        positions it changes are saved."""
        if not ticket.filled_quantity:
            self.repository.save_order(ticket)

    def _record_fill(self, outcome: _Outcome) -> None:
        if outcome.ticket is not None and outcome.ticket.filled_quantity:
            self.repository.save_order(outcome.ticket)

    def _pause(self, deadline: datetime, since: datetime, seconds: float | None = None) -> None:
        """Until one step (or seconds) after since, or the deadline: time spent since then, on a
        snapshot for instance, comes out of the pause, not on top of it."""
        step = self.pricing.step_seconds if seconds is None else seconds
        until = min(since + timedelta(seconds=step), deadline)
        remaining = (until - self.clock.now()).total_seconds()
        if remaining > 0:
            self.clock.wait(remaining)

    # Fills

    def _calendar_fill(self, outcome: _Outcome) -> Fill | None:
        ticket = outcome.ticket
        if ticket is None or ticket.filled_quantity == 0 or ticket.fill_price is None:
            return None
        market = outcome.market
        return Fill(
            ticket.fill_price,
            ticket.filled_quantity,
            ticket.broker_filled_at or self.clock.now(),
            front=market.front if market else None,
            back=market.back if market else None,
            order_id=ticket.order_id,
            spot=market.spot if market else None,
            front_fill_price=ticket.front_fill_price,
            back_fill_price=ticket.back_fill_price,
        )

    def _leg_fill(self, outcome: _Outcome, contract: OptionContract) -> Fill | None:
        """One leg's fill (priced per contract of that leg), with both legs' market."""
        ticket = outcome.ticket
        if ticket is None or ticket.filled_quantity == 0 or ticket.fill_price is None:
            return None
        market = outcome.market
        is_front = contract == ticket.spread.front.contract
        return Fill(
            ticket.fill_price,
            ticket.filled_quantity,
            ticket.broker_filled_at or self.clock.now(),
            front=market.front if market else None,
            back=market.back if market else None,
            order_id=ticket.order_id,
            spot=market.spot if market else None,
            front_fill_price=ticket.fill_price if is_front else None,
            back_fill_price=None if is_front else ticket.fill_price,
        )


def _replacement_number(live_client_order_id: str, base: str) -> int:
    """0 for the order submitted under base, N for its replacement base-rN."""
    if live_client_order_id == base:
        return 0
    match = re.fullmatch(re.escape(base) + r"-r(\d+)", live_client_order_id)
    if match is None:
        raise ValueError(f"{live_client_order_id} is not an order of {base}")
    return int(match[1])


def _close_debit(spread: CalendarSpread, quotes: Quotes) -> float | None:
    """What legging out at the natural costs a spread (front at its ask, back at its bid;
    negative is a credit), or None for a one-sided quote, which is held, not closed on."""
    front, back = quotes[spread.front.contract], quotes[spread.back.contract]
    if front.ask <= 0 or back.bid <= 0:
        return None
    return round(front.ask - back.bid, 2)


def _pays(spread: CalendarSpread, intent: OrderIntent, leg: SpreadLeg | None) -> bool:
    """True when the order buys (its limit is a ceiling), False when it sells (a floor)."""
    if leg is None:
        return intent is OrderIntent.OPEN
    side = _leg(spread, leg).side
    return (side if intent is OrderIntent.OPEN else side.opposite) is Side.BUY


def _by_side(
    spread: CalendarSpread, intent: OrderIntent, leg: SpreadLeg | None, quotes: Quotes
) -> tuple[list[OptionQuote], list[OptionQuote]]:
    """The quotes of the legs this order sells, and of those it buys."""
    sold: list[OptionQuote] = []
    bought: list[OptionQuote] = []
    for traded in (spread.front, spread.back) if leg is None else (_leg(spread, leg),):
        side = traded.side if intent is OrderIntent.OPEN else traded.side.opposite
        (bought if side is Side.BUY else sold).append(quotes[traded.contract])
    return sold, bought


def _mid(spread: CalendarSpread, leg: SpreadLeg | None, quotes: Quotes) -> float:
    if leg is None:
        return quotes[spread.back.contract].mid - quotes[spread.front.contract].mid
    return quotes[_leg(spread, leg).contract].mid


def _state(ticket: OrderTicket) -> tuple[object, ...]:
    return (
        ticket.order_id,
        ticket.status,
        ticket.filled_quantity,
        ticket.fill_price,
        ticket.limit_price,
    )


def _prices_of(quotes: Quotes, contract: OptionContract) -> LegPrices | None:
    quote = quotes.get(contract)
    return None if quote is None else _leg_prices(quote)


def _traded(spread: CalendarSpread, leg: SpreadLeg | None) -> tuple[OptionContract, ...]:
    """The contracts an order trades: both for a calendar, only its own for a leg (an
    expired front has no quote any more, and a back sale does not need one)."""
    if leg is None:
        return (spread.front.contract, spread.back.contract)
    return (_leg(spread, leg).contract,)


def _leg(spread: CalendarSpread, leg: SpreadLeg) -> Leg:
    return spread.front if leg is SpreadLeg.FRONT else spread.back


def _leg_prices(quote: OptionQuote) -> LegPrices:
    return LegPrices(quote.bid, quote.ask, quote.mid, None, quote.quoted_at)
