import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from evbot.app.execution import ExecutionService
from evbot.app.market_snapshot import MarketSnapshots
from evbot.domain.options import OptionContract, OptionQuote, OptionRight
from evbot.domain.orders import OrderIntent, OrderPricing, OrderStatus, OrderTicket, SpreadLeg
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.domain.trades import Fill, Position
from evbot.ports.errors import BrokerError, MarketDataError
from evbot.strategy.pricing import ExitQuoteCheck, MidWalkPolicy
from tests.fakes.broker import FakeBroker
from tests.fakes.ports import AdvancingClock, FakeMarketData, InMemoryTradeRepository

NEW_YORK = ZoneInfo("America/New_York")
START = datetime(2026, 11, 19, 15, 45, tzinfo=NEW_YORK)
EXIT_AT = datetime(2026, 11, 20, 9, 45, tzinfo=NEW_YORK)
FRONT = OptionContract("AAPL", date(2026, 11, 20), 100.0, OptionRight.CALL)
BACK = OptionContract("AAPL", date(2026, 12, 18), 100.0, OptionRight.CALL)
SPREAD = CalendarSpread(Leg(FRONT, Side.SELL), Leg(BACK, Side.BUY))
POLICY = MidWalkPolicy(steps=5, step_seconds=20, entry_cap_fraction=0.5)
DRIFT = 0.05  # warn when the mid moves more than 5% from attempt 0's
LOOKUPS, LOOKUP_GAP = 5, 2.5  # after a failed call: five lookups over about 10 s
EXIT_QUOTES = ExitQuoteCheck(bad_quote_ratio=0.10, quote_jump=0.30)
BAD_QUOTE_WAIT = 5.0  # seconds before a close re-quotes after a bad quote
MAX_CLOSE_DEBIT = 0.50  # the most a debit close (legging out) may cost per spread
# Front 1.00/1.20, back 3.00/3.40: open walk 2.10 2.13 2.17 2.21 2.25; close walk
# 2.10 2.03 1.95 1.88 1.80; natural credit 1.80.
QUOTES = {
    FRONT: OptionQuote(FRONT, 1.00, 1.20, None, 0, 0, quoted_at=START),
    BACK: OptionQuote(BACK, 3.00, 3.40, None, 0, 0, quoted_at=START),
}
CID = "AAPL-2026-11-20-open"


def snapshots_for(clock: AdvancingClock, market: object = None) -> MarketSnapshots:
    """Records' market snapshots, from their own fake so walk fetch counts stay put."""
    source = market or FakeMarketData({}, {}, leg_quotes=dict(QUOTES), spot=101.0)
    return MarketSnapshots(source, clock, budget_seconds=6.0)  # type: ignore[arg-type]


def service(
    **broker_options: object,
) -> tuple[ExecutionService, FakeBroker, InMemoryTradeRepository]:
    clock = AdvancingClock(START)
    broker = FakeBroker(clock, **broker_options)  # type: ignore[arg-type]
    repository = InMemoryTradeRepository()
    market = FakeMarketData({}, {}, leg_quotes=dict(QUOTES))
    return (
        ExecutionService(
            broker,
            market,
            POLICY,
            repository,
            clock,
            DRIFT,
            LOOKUPS,
            LOOKUP_GAP,
            snapshots_for(clock),
            EXIT_QUOTES,
            BAD_QUOTE_WAIT,
            MAX_CLOSE_DEBIT,
        ),
        broker,
        repository,
    )


def per_attempt(repository: InMemoryTradeRepository) -> list[OrderPricing]:
    """Each attempt's pricing once, in attempt order: the last record of each attempt (the sent
    row, which also holds the spot taken after the send)."""
    found: dict[object, OrderPricing] = {}
    for order in repository.orders:
        if order.priced_from is not None:
            found[order.priced_from.attempt, order.priced_from.fetched_at] = order.priced_from
    return list(found.values())


def open_trade(execution: ExecutionService, deadline_minutes: float = 10) -> Position | None:
    return execution.open(
        SPREAD, 3, CID, deadline=START + timedelta(minutes=deadline_minutes), exit_at=EXIT_AT
    )


# Opening


def test_fills_at_the_mid_on_the_first_check() -> None:
    execution, broker, repository = service(fill_on_check=1)

    position = open_trade(execution)

    assert position is not None
    assert (position.entry.net_price, position.entry.quantity) == (2.10, 3)
    assert position.position_id == CID
    assert position.exit_at == EXIT_AT
    assert repository.open_positions() == (position,)
    assert [o.status for o in repository.orders] == [
        OrderStatus.PENDING,  # written before the submit
        OrderStatus.WORKING,
        OrderStatus.FILLED,
    ]
    assert broker.replaced == []


def test_walks_the_price_up_until_it_fills() -> None:
    execution, broker, _ = service(fill_at_or_above=2.17)

    position = open_trade(execution)

    assert position is not None
    assert position.entry.net_price == 2.17
    assert [price for _, price in broker.replaced] == [2.13, 2.17]


def test_fill_records_both_legs_market_at_fill_time() -> None:
    execution, _, _ = service()

    position = open_trade(execution)

    assert position is not None and position.entry.front is not None
    assert (position.entry.front.bid, position.entry.front.ask) == (1.00, 1.20)
    assert position.entry.back is not None and position.entry.back.mid == pytest.approx(3.20)


def test_an_unfilled_order_is_cancelled_after_the_last_step() -> None:
    execution, broker, repository = service(fill_on_check=None)

    assert open_trade(execution) is None
    assert len(broker.replaced) == 4  # five prices in all
    assert broker.cancelled
    assert repository.orders[-1].status is OrderStatus.CANCELLED
    assert repository.open_positions() == ()


def test_a_partial_fill_becomes_a_smaller_position_and_the_rest_is_cancelled() -> None:
    execution, broker, _ = service(fill_on_check=1, partial_fill=2)

    position = open_trade(execution)

    assert position is not None and position.entry.quantity == 2
    assert broker.cancelled


def test_a_rejected_order_opens_nothing() -> None:
    execution, broker, repository = service(reject=True)

    assert open_trade(execution) is None
    assert broker.replaced == []
    assert repository.orders[-1].status is OrderStatus.REJECTED


def test_no_order_is_sent_or_repriced_after_the_deadline() -> None:
    # Deadline 30 s in: prices at 0 s and 20 s, then the next step would be at 40 s.
    execution, broker, _ = service(fill_on_check=None)

    assert open_trade(execution, deadline_minutes=0.5) is None
    assert len(broker.submitted) == 1
    assert len(broker.replaced) == 1
    assert broker.cancelled


def test_a_restart_resumes_the_order_instead_of_sending_another() -> None:
    execution, broker, _ = service(fill_on_check=1)
    first = open_trade(execution)

    again = open_trade(execution)

    assert len(broker.submitted) == 1
    assert again == first


def test_missing_quotes_skip_an_attempt_without_crashing() -> None:
    execution, broker, _ = service()
    execution.market_data.leg_quotes.clear()  # type: ignore[attr-defined]

    assert open_trade(execution) is None
    assert broker.submitted == []


# Closing

OPENED = Position(SPREAD, Fill(2.10, 3, START), position_id=CID, exit_at=EXIT_AT)


def close_trade(
    execution: ExecutionService, at_natural: bool = False
) -> tuple[Position | None, Position | None]:
    return execution.close(
        OPENED, f"{CID}-close-1", deadline=START + timedelta(minutes=10), at_natural=at_natural
    )


def test_closes_at_the_mid_credit() -> None:
    execution, broker, repository = service()

    closed, remaining = close_trade(execution)

    assert remaining is None
    assert closed is not None and closed.exit is not None
    assert closed.exit.net_price == 2.10
    assert broker.submitted[0].intent is OrderIntent.CLOSE
    assert repository.open_positions() == ()


def test_closing_walks_the_credit_down() -> None:
    execution, broker, _ = service(fill_at_or_above=1.95)

    closed, _ = close_trade(execution)

    assert closed is not None and closed.exit is not None
    assert closed.exit.net_price == 1.95
    assert [price for _, price in broker.replaced] == [2.03, 1.95]


def test_at_natural_sends_one_order_at_the_natural_credit() -> None:
    execution, broker, _ = service()

    closed, _ = close_trade(execution, at_natural=True)

    assert closed is not None and closed.exit is not None
    assert closed.exit.net_price == 1.80
    assert broker.replaced == []


def test_a_partial_close_splits_the_position() -> None:
    execution, _, repository = service(partial_fill=1)

    closed, remaining = close_trade(execution)

    assert closed is not None and closed.entry.quantity == 1 and not closed.is_open
    assert remaining is not None and remaining.entry.quantity == 2 and remaining.is_open
    assert repository.open_positions() == (remaining,)


def test_an_unfilled_close_leaves_the_position_open() -> None:
    execution, _, _ = service(fill_on_check=None)

    closed, remaining = close_trade(execution)

    assert closed is None
    assert remaining == OPENED


# Closing leg by leg, when the broker refuses the mleg close
# Front 1.00/1.20 is bought back at its mid 1.10; back 3.00/3.40 is sold at its mid 3.20.


def legs_sent(broker: FakeBroker) -> list[SpreadLeg | None]:
    return [ticket.leg for ticket in broker.submitted]


def holding_the_calendar(broker: FakeBroker) -> None:
    broker.held[FRONT], broker.held[BACK] = -3, 3


def test_a_rejected_mleg_close_buys_back_the_front_then_sells_the_back() -> None:
    execution, broker, repository = service(reject_calendar_closes=True)
    holding_the_calendar(broker)

    closed, remaining = close_trade(execution)

    assert legs_sent(broker) == [None, SpreadLeg.FRONT, SpreadLeg.BACK]
    assert [t.client_order_id for t in broker.submitted[1:]] == [
        f"{CID}-close-1-front",
        f"{CID}-close-1-back",
    ]
    assert remaining is None
    assert closed is not None and closed.exit is not None and closed.front_closed is not None
    assert closed.front_closed.net_price == 1.10
    assert closed.exit.net_price == pytest.approx(3.20 - 1.10)
    assert repository.open_positions() == ()
    assert broker.held_contracts() == {}


def test_a_close_refused_after_it_was_accepted_also_legs_out() -> None:
    execution, broker, _ = service(reject_calendar_closes=True, reject_late=True)

    closed, remaining = close_trade(execution)

    assert legs_sent(broker) == [None, SpreadLeg.FRONT, SpreadLeg.BACK]
    assert broker.replaced == []  # a refused order is never re-priced
    assert remaining is None and closed is not None and not closed.is_open


def test_a_legged_exit_records_both_legs_market_at_their_fills() -> None:
    execution, _, _ = service(reject_calendar_closes=True)

    closed, _ = close_trade(execution)

    assert closed is not None and closed.exit is not None
    assert closed.exit.front is not None and closed.exit.front.ask == 1.20
    assert closed.exit.back is not None and closed.exit.back.bid == 3.00


def test_when_the_back_does_not_sell_the_position_is_long_back_only() -> None:
    execution, broker, repository = service(
        reject_calendar_closes=True, unfilled_legs=frozenset({SpreadLeg.BACK})
    )
    holding_the_calendar(broker)

    closed, remaining = close_trade(execution)

    assert closed is None
    assert remaining is not None and remaining.long_back_only
    assert repository.open_positions() == (remaining,)
    assert broker.held_contracts() == {BACK: 3}  # the short front is covered
    assert broker.cancelled  # the back order's walk ran out


def test_a_long_back_only_position_only_sells_the_back() -> None:
    execution, broker, repository = service()
    back_only = OPENED.close_front(Fill(1.10, 3, START))

    closed, remaining = execution.close(
        back_only, f"{CID}-close-2", START + timedelta(minutes=10), at_natural=False
    )

    assert legs_sent(broker) == [SpreadLeg.BACK]
    assert remaining is None
    assert closed is not None and closed.exit is not None
    assert closed.exit.net_price == pytest.approx(3.20 - 1.10)
    assert repository.open_positions() == ()


def test_selling_the_back_needs_no_quote_for_the_expired_front() -> None:
    execution, _, _ = service()
    del execution.market_data.leg_quotes[FRONT]  # type: ignore[attr-defined]
    back_only = OPENED.close_front(Fill(1.10, 3, START))

    closed, _ = execution.close(
        back_only, f"{CID}-close-2", START + timedelta(minutes=10), at_natural=False
    )

    assert closed is not None and not closed.is_open


def test_when_the_front_is_not_bought_back_the_back_is_left_alone() -> None:
    execution, broker, _ = service(
        reject_calendar_closes=True, unfilled_legs=frozenset({SpreadLeg.FRONT})
    )

    closed, remaining = close_trade(execution)

    assert legs_sent(broker) == [None, SpreadLeg.FRONT]
    assert closed is None
    assert remaining == OPENED


def test_a_partly_bought_back_front_splits_off_the_rest_as_a_calendar() -> None:
    execution, _, repository = service(reject_calendar_closes=True, partial_fill=1)

    closed, remaining = close_trade(execution)

    assert closed is not None and closed.entry.quantity == 1 and not closed.is_open
    assert remaining is not None and remaining.entry.quantity == 2
    assert not remaining.long_back_only
    assert repository.open_positions() == (remaining,)


def test_legs_at_natural_buy_at_the_ask_and_sell_at_the_bid() -> None:
    execution, broker, _ = service(reject_calendar_closes=True)

    closed, _ = close_trade(execution, at_natural=True)

    assert [t.limit_price for t in broker.submitted[1:]] == [1.20, 3.00]
    assert closed is not None and closed.exit is not None
    assert closed.exit.net_price == pytest.approx(3.00 - 1.20)


# A walk that only moves one way, deterministic replacements and crash recovery


@dataclass
class QuoteSequence:
    """Serves one set of leg quotes per fetch, repeating the last one (None: the fetch fails);
    a fetch number in crash_on raises Crash, like the process dying mid-walk."""

    sets: list[dict[OptionContract, OptionQuote] | None]
    crash_on: int | None = None
    fetches: int = 0

    def get_leg_quotes(self, contracts: Any) -> dict[OptionContract, OptionQuote]:
        self.fetches += 1
        if self.fetches == self.crash_on:
            raise Crash
        found = self.sets[min(self.fetches, len(self.sets)) - 1]
        if found is None:
            raise MarketDataError("no quote")
        return {c: found[c] for c in contracts}

    def get_chain(self, symbol: str) -> Any:
        raise NotImplementedError

    def get_history(self, symbol: str, end: date, bars: int) -> Any:
        raise NotImplementedError

    def screen(self, symbols: Any) -> dict[str, str]:
        return {}


class Crash(Exception):
    pass


def back_at(bid: float, ask: float) -> dict[OptionContract, OptionQuote]:
    return {**QUOTES, BACK: OptionQuote(BACK, bid, ask, None, 0, 0, quoted_at=START)}


def sequenced(
    market: QuoteSequence, **broker_options: object
) -> tuple[ExecutionService, FakeBroker, InMemoryTradeRepository]:
    clock = AdvancingClock(START)
    broker = FakeBroker(clock, **broker_options)  # type: ignore[arg-type]
    repository = InMemoryTradeRepository()
    return (
        ExecutionService(
            broker,
            market,
            POLICY,
            repository,
            clock,
            DRIFT,
            LOOKUPS,
            LOOKUP_GAP,
            snapshots_for(clock),
            EXIT_QUOTES,
            BAD_QUOTE_WAIT,
            MAX_CLOSE_DEBIT,
        ),
        broker,
        repository,
    )


def test_an_opening_walk_never_lowers_its_limit_when_the_quotes_dip() -> None:
    # Attempt 2's back dips to 2.70/3.10: its own walk would ask 1.87, below the 2.13 sent.
    normal, dip = dict(QUOTES), back_at(2.70, 3.10)
    execution, broker, repository = sequenced(
        QuoteSequence([normal, normal, dip, normal, normal]), fill_on_check=None
    )

    open_trade(execution)

    assert [price for _, price in broker.replaced] == [2.13, 2.21, 2.25]
    walked = [o.priced_from for o in repository.orders if o.priced_from is not None]
    limits = [p.limit for p in walked]
    assert limits == sorted(limits)
    held = [p for p in walked if p.held]
    assert [(p.attempt, p.limit) for p in held] == [(2, 2.13)]


def test_a_closing_walk_never_raises_its_limit_when_the_quotes_jump() -> None:
    # Attempt 2's back jumps to 3.30/3.70: its own walk would ask 2.25, above the 2.03 sent.
    normal, jump = dict(QUOTES), back_at(3.30, 3.70)
    execution, broker, _ = sequenced(
        QuoteSequence([normal, normal, jump, normal, normal]), fill_on_check=None
    )

    close_trade(execution)

    assert [price for _, price in broker.replaced] == [2.03, 1.88, 1.80]


# Bad quotes on an exit: hold, never step toward a bogus natural.
# Synthetic quotes named after the trades they mimic (not the recorded ones).


def legs(
    front: tuple[float, float], back: tuple[float, float]
) -> dict[OptionContract, OptionQuote]:
    return {
        FRONT: OptionQuote(FRONT, *front, None, 0, 0, quoted_at=START),
        BACK: OptionQuote(BACK, *back, None, 0, 0, quoted_at=START),
    }


# Dec 4 DOCU-like: mid 1.97 - 1.30 = 0.67 both times; the bad one's natural is 1.61 - 1.60 =
# 0.01, the good one's 1.80 - 1.40 = 0.40. The good walk: 0.67 0.61 0.54 0.47 0.40.
DEC04_DOCU_LIKE_BAD = legs((1.00, 1.60), (1.61, 2.33))
DEC04_DOCU_LIKE_GOOD = legs((1.20, 1.40), (1.80, 2.14))
# Dec 2 BOX-like: width 0.50 + 0.63 = 1.13, mid 1.935 - 1.25 = 0.685, natural 1.62 - 1.50 =
# 0.12 (17.5% of the mid). The walk: 0.69 0.55 0.41 0.27 0.12.
DEC02_BOX_LIKE = legs((1.00, 1.50), (1.62, 2.25))


def sent_limits(broker: FakeBroker) -> list[float]:
    return [t.limit_price for t in broker.submitted] + [price for _, price in broker.replaced]


def test_dec04_docu_like_exit_never_steps_toward_the_bogus_natural() -> None:
    bad, good = DEC04_DOCU_LIKE_BAD, DEC04_DOCU_LIKE_GOOD
    execution, broker, _ = sequenced(
        QuoteSequence([bad, good, good, bad, good, good, good]), fill_on_check=None
    )

    close_trade(execution)

    # The bad quotes are skipped, not stepped on: the walk is the good quotes' walk, in full.
    assert sent_limits(broker) == [0.67, 0.61, 0.54, 0.47, 0.40]
    assert execution.clock.waited.count(BAD_QUOTE_WAIT) == 2  # type: ignore[attr-defined]


def test_a_partial_fill_seen_during_a_hold_is_kept_and_the_rest_cancelled() -> None:
    # The 0.67 order is checked once after its step (no fill); the poll during the hold on the
    # bad quote is its second check, where 2 of 3 fill. A replace now could drop those fills.
    good, bad = DEC04_DOCU_LIKE_GOOD, DEC04_DOCU_LIKE_BAD
    execution, broker, _ = sequenced(
        QuoteSequence([good, bad, good]), fill_on_check=2, partial_fill=2
    )

    closed, remaining = close_trade(execution)

    assert broker.replaced == []
    assert broker.cancelled
    assert closed is not None and closed.exit is not None
    assert (closed.entry.quantity, closed.exit.net_price) == (2, 0.67)
    assert remaining is not None and remaining.entry.quantity == 1


def test_an_exit_on_bad_quotes_only_sends_nothing() -> None:
    execution, broker, _ = sequenced(QuoteSequence([DEC04_DOCU_LIKE_BAD]), fill_on_check=None)

    closed, remaining = close_trade(execution)

    assert broker.submitted == []
    assert (closed, remaining) == (None, OPENED)


def test_dec02_box_like_wide_quote_walks_as_usual() -> None:
    execution, broker, _ = sequenced(QuoteSequence([DEC02_BOX_LIKE]), fill_on_check=None)

    close_trade(execution)

    assert sent_limits(broker) == [0.69, 0.55, 0.41, 0.27, 0.12]


def test_a_natural_exit_waits_for_a_good_quote() -> None:
    execution, broker, _ = sequenced(
        QuoteSequence([DEC04_DOCU_LIKE_BAD, DEC04_DOCU_LIKE_GOOD]), fill_on_check=None
    )

    close_trade(execution, at_natural=True)

    assert sent_limits(broker) == [0.40]


# A calendar with no value left: both legs deep in the money (Dec 9 CHWY-like, synthetic).
# Front 6.00/6.30 (mid 6.15), back 6.00/6.20 (mid 6.10): calendar mid -0.05; buying the front
# at its ask and selling the back at its bid closes it for 6.00 - 6.30 = -0.30, a debit.
DEC09_CHWY_LIKE = legs((6.00, 6.30), (6.00, 6.20))
# Back 5.90/6.20 (mid 6.05): calendar mid -0.10, natural 5.90 - 6.30 = -0.40.
DEC09_CHWY_LIKE_LOWER_BACK = legs((6.00, 6.30), (5.90, 6.20))
# Front 6.00/7.00 (mid 6.50): mid -0.40, and closing costs 7.00 - 6.00 = 1.00, above the cap.
DEC09_CHWY_LIKE_TOO_DEAR = legs((6.00, 7.00), (6.00, 6.20))
# Back 6.00/6.40 (mid 6.20): mid +0.05, still a credit at the mid, but the natural is
# 6.00 - 6.30 = -0.30, a debit: the walk can never fill, so the natural stage legs out.
DEC09_CHWY_LIKE_MID_CREDIT = legs((6.00, 6.30), (6.00, 6.40))
# One-sided: the back has no bid. Mid 0.125 - 0.15 = -0.025, but this is a quote to wait out.
NO_BID_ON_THE_BACK = legs((0.10, 0.20), (0.00, 0.25))


def test_dec09_chwy_like_calendar_with_no_value_left_legs_out_at_the_natural_debit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    execution, broker, repository = sequenced(QuoteSequence([DEC09_CHWY_LIKE]))
    holding_the_calendar(broker)

    with caplog.at_level(logging.WARNING):
        closed, remaining = close_trade(execution)

    assert legs_sent(broker) == [SpreadLeg.FRONT, SpreadLeg.BACK]  # no calendar order at all
    assert [t.limit_price for t in broker.submitted] == [6.30, 6.00]
    assert remaining is None
    assert closed is not None and closed.exit is not None and closed.front_closed is not None
    assert closed.front_closed.net_price == 6.30
    assert closed.exit.net_price == pytest.approx(-0.30)
    assert repository.open_positions() == ()
    assert broker.held_contracts() == {}
    assert "exit_debit_close" in caplog.text


def test_a_lower_back_bid_closes_for_its_own_natural_debit() -> None:
    execution, broker, _ = sequenced(QuoteSequence([DEC09_CHWY_LIKE_LOWER_BACK]))

    closed, _ = close_trade(execution)

    assert [t.limit_price for t in broker.submitted] == [6.30, 5.90]
    assert closed is not None and closed.exit is not None
    assert closed.exit.net_price == pytest.approx(-0.40)


def test_a_debit_close_above_the_cap_sends_nothing_and_needs_a_hand(
    caplog: pytest.LogCaptureFixture,
) -> None:
    execution, broker, _ = sequenced(QuoteSequence([DEC09_CHWY_LIKE_TOO_DEAR]))

    closed, remaining = close_trade(execution)

    assert broker.submitted == []
    assert (closed, remaining) == (None, OPENED)
    (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "check by hand" in error.getMessage() and "1.00" in error.getMessage()


def test_a_natural_debit_at_the_natural_stage_legs_out() -> None:
    execution, broker, _ = sequenced(QuoteSequence([DEC09_CHWY_LIKE_MID_CREDIT]))

    closed, _ = close_trade(execution, at_natural=True)

    assert legs_sent(broker) == [SpreadLeg.FRONT, SpreadLeg.BACK]
    assert [t.limit_price for t in broker.submitted] == [6.30, 6.00]
    assert closed is not None and closed.exit is not None
    assert closed.exit.net_price == pytest.approx(-0.30)


def test_before_the_natural_stage_a_positive_mid_still_walks_for_a_credit() -> None:
    execution, broker, _ = sequenced(
        QuoteSequence([DEC09_CHWY_LIKE_MID_CREDIT]), fill_on_check=None
    )

    close_trade(execution)

    assert set(legs_sent(broker)) == {None}  # calendar orders only: 0.05 down to 0.01


def test_a_one_sided_quote_is_held_not_closed_as_a_debit() -> None:
    execution, broker, _ = sequenced(QuoteSequence([NO_BID_ON_THE_BACK]), fill_on_check=None)

    closed, remaining = close_trade(execution)

    assert broker.submitted == []
    assert (closed, remaining) == (None, OPENED)


def test_value_gone_during_a_walk_cancels_the_live_order_and_legs_out() -> None:
    execution, broker, _ = sequenced(
        # The calendar only fills at 0.10 or less, so its 0.67 order works until cancelled.
        QuoteSequence([DEC04_DOCU_LIKE_GOOD, DEC09_CHWY_LIKE]),
        fill_at_or_above=0.10,
    )

    closed, _ = close_trade(execution)

    assert legs_sent(broker) == [None, SpreadLeg.FRONT, SpreadLeg.BACK]
    assert broker.cancelled  # the 0.67 calendar order, before the legs go out
    assert broker.replaced == []
    assert closed is not None and closed.exit is not None
    assert closed.exit.net_price == pytest.approx(-0.30)


def test_a_failed_quote_fetch_on_an_exit_holds_instead_of_using_up_a_step() -> None:
    good = DEC04_DOCU_LIKE_GOOD
    execution, broker, _ = sequenced(
        QuoteSequence([good, None, good, good, good, good]), fill_on_check=None
    )

    close_trade(execution)

    assert sent_limits(broker) == [0.67, 0.61, 0.54, 0.47, 0.40]


def test_entries_are_not_quote_checked() -> None:
    # The DOCU-like quote opens at its mid 0.67 on the first fetch: entries are unchanged.
    execution, broker, _ = sequenced(QuoteSequence([DEC04_DOCU_LIKE_BAD]), fill_on_check=1)

    open_trade(execution)

    assert sent_limits(broker) == [0.67]


def test_replacements_get_numbered_client_order_ids() -> None:
    execution, broker, _ = service(fill_on_check=None)

    open_trade(execution)

    assert broker.replace_ids == [f"{CID}-r1", f"{CID}-r2", f"{CID}-r3", f"{CID}-r4"]


def test_a_restart_after_a_crash_mid_walk_resumes_the_live_order() -> None:
    clock = AdvancingClock(START)
    broker = FakeBroker(clock, fill_on_check=None)
    repository = InMemoryTradeRepository()
    crashing = QuoteSequence([dict(QUOTES)], crash_on=4)  # after the submit, -r1 and -r2
    with pytest.raises(Crash):
        ExecutionService(
            broker,
            crashing,
            POLICY,
            repository,
            clock,
            DRIFT,
            LOOKUPS,
            LOOKUP_GAP,
            snapshots_for(clock),
            EXIT_QUOTES,
            BAD_QUOTE_WAIT,
            MAX_CLOSE_DEBIT,
        ).open(SPREAD, 3, CID, START + timedelta(minutes=10), EXIT_AT)
    restarted = ExecutionService(
        broker,
        FakeMarketData({}, {}, leg_quotes=dict(QUOTES)),
        POLICY,
        repository,
        clock,
        DRIFT,
        LOOKUPS,
        LOOKUP_GAP,
        snapshots_for(clock),
        EXIT_QUOTES,
        BAD_QUOTE_WAIT,
        MAX_CLOSE_DEBIT,
    )

    restarted.open(SPREAD, 3, CID, START + timedelta(minutes=10), EXIT_AT)

    assert len(broker.submitted) == 1  # never a second order
    assert broker.replace_ids == [f"{CID}-r1", f"{CID}-r2", f"{CID}-r3", f"{CID}-r4"]
    assert [price for _, price in broker.replaced][2:] == [2.21, 2.25]


def test_a_replacement_rejected_because_the_old_order_filled_counts_as_that_fill() -> None:
    execution, broker, repository = service(fill_on_check=None, fills_during_replace=True)

    closed, remaining = close_trade(execution)

    assert remaining is None
    assert closed is not None and closed.exit is not None
    assert closed.exit.net_price == 2.10  # the first order's limit, which filled
    assert legs_sent(broker) == [None]  # no leg-out
    assert repository.open_positions() == ()


def test_a_replacement_refused_on_a_later_check_because_the_old_order_filled_counts_too() -> None:
    execution, broker, _ = service(
        fill_on_check=None, fills_during_replace=True, race_seen_late=True
    )

    closed, remaining = close_trade(execution)

    assert remaining is None
    assert closed is not None and closed.exit is not None and closed.exit.net_price == 2.10
    assert legs_sent(broker) == [None]  # no leg-out


# What each order record says about its price


def test_each_attempt_records_the_quotes_its_limit_came_from() -> None:
    execution, _, repository = service(fill_on_check=None)

    open_trade(execution)

    # One record per attempt; later status records (the cancel) repeat the last attempt's.
    attempts = per_attempt(repository)
    assert [p.attempt for p in attempts] == [0, 1, 2, 3, 4]
    assert repository.orders[-1].status is OrderStatus.CANCELLED
    assert repository.orders[-1].priced_from == attempts[-1]
    assert [p.limit for p in attempts] == [2.10, 2.13, 2.17, 2.21, 2.25]
    first = attempts[0]
    assert first.front is not None and (first.front.bid, first.front.ask) == (1.00, 1.20)
    assert first.back is not None and first.back.mid == pytest.approx(3.20)
    assert first.back.quoted_at == START
    assert first.fetched_at == START
    assert attempts[1].fetched_at == START + timedelta(seconds=20)


def test_a_leg_order_records_only_its_own_leg() -> None:
    execution, _, repository = service(reject_calendar_closes=True)

    close_trade(execution)

    front_order = next(o for o in repository.orders if o.leg is SpreadLeg.FRONT)
    assert front_order.priced_from is not None
    assert front_order.priced_from.front is not None and front_order.priced_from.back is None


def test_the_natural_price_attempt_has_no_attempt_number() -> None:
    execution, _, repository = service()

    close_trade(execution, at_natural=True)

    assert repository.orders[0].priced_from is not None
    assert repository.orders[0].priced_from.attempt is None


def test_a_fill_takes_the_brokers_fill_time() -> None:
    reported = START + timedelta(seconds=3)
    execution, _, _ = service(reported_fill_time=reported)

    position = open_trade(execution)

    assert position is not None and position.entry.filled_at == reported


def test_an_order_is_recorded_once_until_its_state_changes() -> None:
    # Alpaca's re-read differs only by microseconds in submitted_at: not a new record.
    execution, _, repository = service(fill_on_check=2, shift_submitted_at_on_read=True)

    open_trade(execution)

    assert [o.status for o in repository.orders] == [
        OrderStatus.PENDING,  # written before the submit
        OrderStatus.WORKING,  # submit
        OrderStatus.PENDING,  # written before the replace
        OrderStatus.WORKING,  # -r1, a new order
        OrderStatus.FILLED,
    ]


# The schedule is fixed from attempt 0's quotes; later quotes only cap it at the natural


def test_a_dipping_mid_still_walks_up_to_the_first_quotes_cap() -> None:
    # The back's mid dips to 3.10 twice, but its 2.60/3.60 market keeps the natural at 2.60,
    # above every scheduled limit: the walk follows attempt 0's 2.10 ... 2.25 schedule.
    normal, dip = dict(QUOTES), back_at(2.60, 3.60)
    execution, broker, repository = sequenced(
        QuoteSequence([normal, dip, normal, dip, dip]), fill_on_check=None
    )

    open_trade(execution)

    assert [price for _, price in broker.replaced] == [2.13, 2.17, 2.21, 2.25]
    attempts = per_attempt(repository)
    assert [p.scheduled for p in attempts] == [2.10, 2.13, 2.17, 2.21, 2.25]
    assert not any(p.held for p in attempts)


def test_an_opening_limit_never_goes_above_the_current_natural() -> None:
    # Attempt 2's back offers at 3.15: the natural debit is 3.15 - 1.00 = 2.15, below the
    # scheduled 2.17, so 2.15 is sent instead.
    normal, tight = dict(QUOTES), back_at(3.00, 3.15)
    execution, broker, repository = sequenced(
        QuoteSequence([normal, normal, tight, normal, normal]), fill_on_check=None
    )

    open_trade(execution)

    assert [price for _, price in broker.replaced] == [2.13, 2.15, 2.21, 2.25]
    # One pricing per attempt; its pending and sent records carry the same one.
    third = per_attempt(repository)[2]
    assert third is not None and (third.scheduled, third.limit) == (2.17, 2.15)


def test_a_mid_that_moves_more_than_the_drift_limit_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Back 2.40/3.60: mid debit 3.00 - 1.10 = 1.90, 9.5% below attempt 0's 2.10.
    normal, moved = dict(QUOTES), back_at(2.40, 3.60)
    execution, _, _ = sequenced(QuoteSequence([normal, moved]), fill_on_check=None)

    with caplog.at_level(logging.WARNING):
        open_trade(execution)

    assert "moved" in caplog.text and "9.5%" in caplog.text


def test_a_small_move_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    # Back 3.00/3.20: mid debit 3.10 - 1.10 = 2.00, 4.8% below 2.10.
    normal, small = dict(QUOTES), back_at(3.00, 3.20)
    execution, _, _ = sequenced(QuoteSequence([normal, small]), fill_on_check=None)

    with caplog.at_level(logging.WARNING):
        open_trade(execution)

    assert "moved" not in caplog.text


def test_opening_at_natural_sends_one_order_at_the_natural_debit() -> None:
    execution, broker, repository = service()

    position = execution.open(
        SPREAD,
        3,
        f"{CID}-nat",
        START + timedelta(minutes=10),
        EXIT_AT,
        at_natural=True,
        position_id=CID,
    )

    assert [t.limit_price for t in broker.submitted] == [2.40]  # back ask 3.40 - front bid 1.00
    assert broker.replaced == []
    assert position is not None and position.position_id == CID
    assert repository.orders[0].priced_from is not None
    assert repository.orders[0].priced_from.attempt is None


def test_a_natural_open_after_a_restart_finds_the_position_by_its_id() -> None:
    execution, broker, _ = service()
    first = execution.open(
        SPREAD, 3, f"{CID}-nat", START + timedelta(minutes=10), EXIT_AT, True, CID
    )

    again = execution.open(
        SPREAD, 3, f"{CID}-nat", START + timedelta(minutes=10), EXIT_AT, True, CID
    )

    assert again == first
    assert len(broker.submitted) == 1


def test_a_natural_open_never_sends_more_than_the_approved_price(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Approved at a natural of 8.95; by the order's own fetch the natural is 10.65 - 1.00 = 9.65.
    moved = back_at(10.00, 10.65)
    execution, broker, repository = sequenced(QuoteSequence([moved]))

    with caplog.at_level(logging.WARNING):
        execution.open(
            SPREAD,
            1,
            f"{CID}-nat",
            START + timedelta(minutes=10),
            EXIT_AT,
            at_natural=True,
            position_id=CID,
            max_price=8.95,
        )

    assert [t.limit_price for t in broker.submitted] == [8.95]
    pricing = repository.orders[0].priced_from
    assert pricing is not None and (pricing.scheduled, pricing.limit) == (9.65, 8.95)
    assert "9.65" in caplog.text and "8.95" in caplog.text


def test_a_natural_below_the_approved_price_is_sent_as_it_is() -> None:
    execution, broker, _ = service()  # natural 3.40 - 1.00 = 2.40

    execution.open(
        SPREAD, 1, f"{CID}-nat", START + timedelta(minutes=10), EXIT_AT, True, CID, max_price=2.50
    )

    assert [t.limit_price for t in broker.submitted] == [2.40]


# Never lose track of an order: a pending record first, and a lookup after a failed call


def statuses(repository: InMemoryTradeRepository) -> list[tuple[str, OrderStatus]]:
    return [(o.client_order_id, o.status) for o in repository.orders]


def test_an_order_is_recorded_as_pending_before_it_is_sent() -> None:
    execution, _, repository = service()

    open_trade(execution)

    first, second = repository.orders[:2]
    assert (first.status, first.order_id, first.client_order_id) == (
        OrderStatus.PENDING,
        f"pending:{CID}",
        CID,
    )
    assert (first.position_id, first.limit_price, first.quantity) == (CID, 2.10, 3)
    assert second.status is OrderStatus.WORKING and second.position_id == CID


def test_a_lost_submit_reply_is_found_by_lookup_and_the_walk_goes_on() -> None:
    execution, broker, _ = service(lost_submit_reply=True)

    position = open_trade(execution)

    assert len(broker.submitted) == 1  # looked up, never sent twice
    assert position is not None and position.entry.net_price == 2.10


def test_a_replace_refused_because_the_order_filled_takes_that_fill() -> None:
    execution, _, repository = service(fill_on_check=None, replace_fills_old=True)

    position = open_trade(execution)

    assert position is not None and position.entry.net_price == 2.10
    assert (f"{CID}-r1", OrderStatus.NOT_SENT) in statuses(repository)


def test_a_refused_replace_with_the_old_order_live_goes_on_with_the_old_order() -> None:
    # Step 1's replace (-r1 at 2.13) is refused; step 2 replaces the old order as -r2 at 2.17.
    execution, broker, repository = service(fill_at_or_above=2.17, refused_replaces=1)

    position = open_trade(execution)

    assert (f"{CID}-r1", OrderStatus.NOT_SENT) in statuses(repository)
    assert broker.replace_ids == [f"{CID}-r2"]
    assert position is not None and position.entry.net_price == 2.17


def test_an_order_that_never_reaches_the_broker_is_looked_up_then_raised() -> None:
    execution, broker, repository = service(submit_never_lands=True)

    with pytest.raises(BrokerError):
        open_trade(execution)

    assert broker.lookups == 1 + 5  # the restart check, then five lookups
    assert execution.clock.waited == [2.5, 2.5, 2.5, 2.5]  # type: ignore[attr-defined]
    assert repository.orders[-1].status is OrderStatus.PENDING  # left for reconciliation


def test_lookups_stop_at_the_deadline() -> None:
    # Deadline 6 s away: lookups at 0, 2.5 and 5 s; the next would come after the deadline.
    execution, broker, _ = service(submit_never_lands=True)

    with pytest.raises(BrokerError):
        open_trade(execution, deadline_minutes=0.1)

    assert broker.lookups == 1 + 3
    assert execution.clock.now() <= START + timedelta(seconds=6)


# A partial fill ends the walk: the fill is kept, the rest cancelled, never re-priced


def test_a_partly_filled_entry_stops_walking_and_keeps_the_fill() -> None:
    execution, broker, _ = service(fill_on_check=1, partial_fill=1)

    position = open_trade(execution)

    assert position is not None and position.entry.quantity == 1
    assert broker.replaced == []
    assert broker.cancelled


def test_a_partly_filled_exit_leaves_the_rest_open_for_the_next_round() -> None:
    execution, broker, repository = service(fill_on_check=1, partial_fill=1)

    closed, remaining = close_trade(execution)

    assert closed is not None and closed.entry.quantity == 1 and not closed.is_open
    assert remaining is not None and remaining.entry.quantity == 2
    assert remaining.exit_at == EXIT_AT and not remaining.exit_failed
    assert repository.open_positions() == (remaining,)
    assert broker.replaced == []


# Market data on every send and every fill, never at the walk's expense


@dataclass
class SlowSnapshots:
    """Every call takes 2 s of the clock, as a broker near its timeout would."""

    inner: FakeMarketData
    clock: AdvancingClock

    def get_leg_quotes(self, contracts: Any) -> Any:
        self.clock.wait(2.0)
        return self.inner.get_leg_quotes(contracts)

    def get_spot(self, symbol: str) -> Any:
        self.clock.wait(2.0)
        return self.inner.get_spot(symbol)


def with_snapshots(
    source: Any, **broker_options: object
) -> tuple[ExecutionService, FakeBroker, InMemoryTradeRepository, AdvancingClock]:
    clock = AdvancingClock(START)
    broker = FakeBroker(clock, **broker_options)  # type: ignore[arg-type]
    repository = InMemoryTradeRepository()
    market = FakeMarketData({}, {}, leg_quotes=dict(QUOTES))
    snapshots = MarketSnapshots(source(clock) if callable(source) else source, clock, 6.0)
    execution = ExecutionService(
        broker,
        market,
        POLICY,
        repository,
        clock,
        DRIFT,
        LOOKUPS,
        LOOKUP_GAP,
        snapshots,
        EXIT_QUOTES,
        BAD_QUOTE_WAIT,
        MAX_CLOSE_DEBIT,
    )
    return execution, broker, repository, clock


def sends(repository: InMemoryTradeRepository) -> list[OrderTicket]:
    return [o for o in repository.orders if o.status is OrderStatus.WORKING and o.priced_from]


def test_every_send_records_the_spot_with_both_legs() -> None:
    execution, _, repository = service(fill_on_check=None)

    open_trade(execution)

    assert len(sends(repository)) == 5
    for sent in sends(repository):
        assert sent.priced_from is not None and sent.priced_from.spot == 101.0
        assert sent.priced_from.front is not None and sent.priced_from.back is not None


def test_a_fill_records_both_legs_the_spot_and_the_brokers_leg_prices() -> None:
    execution, _, repository = service(leg_fill_prices=(1.05, 3.15))

    position = open_trade(execution)

    filled = [o for o in repository.orders if o.status is OrderStatus.FILLED][-1]
    assert filled.fill_market is not None and filled.fill_market.spot == 101.0
    assert filled.fill_market.front is not None and filled.fill_market.front.bid == 1.00
    assert filled.fill_market.back is not None and filled.fill_market.back.ask == 3.40
    assert (filled.front_fill_price, filled.back_fill_price) == (1.05, 3.15)
    assert position is not None and position.entry.spot == 101.0
    assert (position.entry.front_fill_price, position.entry.back_fill_price) == (1.05, 3.15)


def test_a_slow_snapshot_never_delays_the_next_send() -> None:
    # Each snapshot call takes 2 s; the pause runs from the send, so steps stay 20 s apart.
    execution, _, repository, _ = with_snapshots(
        lambda clock: SlowSnapshots(FakeMarketData({}, {}, leg_quotes=dict(QUOTES)), clock),
        fill_on_check=None,
    )

    open_trade(execution)

    pending = [o.submitted_at for o in repository.orders if o.status is OrderStatus.PENDING]
    assert pending == [START + timedelta(seconds=20 * step) for step in range(5)]


def test_a_failing_snapshot_leaves_the_order_flow_unchanged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken = FakeMarketData({}, {}, spot_fails=True)  # no leg quotes and no spot
    execution, broker, repository, _ = with_snapshots(broken, fill_at_or_above=2.17)

    with caplog.at_level(logging.WARNING):
        position = open_trade(execution)

    assert [price for _, price in broker.replaced] == [2.13, 2.17]  # as without snapshots
    assert position is not None and position.entry.net_price == 2.17
    assert position.entry.spot is None and position.entry.front is None
    filled = [o for o in repository.orders if o.status is OrderStatus.FILLED][-1]
    assert filled.fill_market is not None and filled.fill_market.spot is None
    assert "snapshot" in caplog.text


def test_a_snapshot_is_skipped_when_it_could_pass_the_deadline() -> None:
    # Deadline 30 s away: the send at 20 s leaves 10 s, more than the 6 s budget; a deadline
    # 25 s away leaves 5 s after the second send, so that snapshot is skipped.
    execution, _, repository = service(fill_on_check=None)

    open_trade(execution, deadline_minutes=25 / 60)

    spots = [o.priced_from.spot for o in sends(repository) if o.priced_from]
    assert spots == [101.0, None]


def test_a_legged_exit_skips_the_front_fill_snapshot_the_back_sale_records_both() -> None:
    # The back sale goes out right after the front fills: no snapshot may delay it. Its own
    # send snapshot, a moment later, records both legs and the spot.
    execution, broker, repository = service(reject_calendar_closes=True)
    holding_the_calendar(broker)

    closed, _ = close_trade(execution)

    front_fill = [o for o in repository.orders if o.leg is SpreadLeg.FRONT and o.filled_quantity]
    assert front_fill[-1].fill_market is None
    back_sent = next(o for o in sends(repository) if o.leg is SpreadLeg.BACK)
    assert back_sent.priced_from is not None
    assert back_sent.priced_from.front is not None and back_sent.priced_from.spot == 101.0
    assert closed is not None and closed.exit is not None and closed.exit.spot == 101.0


def test_an_adopted_fill_keeps_the_brokers_leg_prices_and_no_market() -> None:
    execution, _, _ = service()
    found = OrderTicket(
        "o9",
        f"{CID}-x",
        SPREAD,
        OrderIntent.OPEN,
        3,
        2.10,
        OrderStatus.FILLED,
        START,
        3,
        2.10,
        front_fill_price=1.05,
        back_fill_price=3.15,
        position_id="adopted",
    )

    position = execution.adopt(found, EXIT_AT)

    assert position is not None
    assert (position.entry.front_fill_price, position.entry.back_fill_price) == (1.05, 3.15)
    assert position.entry.spot is None and position.entry.front is None


def test_a_position_keeps_the_signal_it_was_opened_for() -> None:
    execution, _, _ = service()

    position = execution.open(
        SPREAD, 3, CID, START + timedelta(minutes=10), EXIT_AT, signal_id="sig-1"
    )

    assert position is not None and position.entry_signal_id == "sig-1"


@dataclass
class CountingSnapshots:
    inner: FakeMarketData
    spots: int = 0

    def get_leg_quotes(self, contracts: Any) -> Any:
        return self.inner.get_leg_quotes(contracts)

    def get_spot(self, symbol: str) -> Any:
        self.spots += 1
        return self.inner.get_spot(symbol)


def test_no_send_snapshot_when_the_recovered_order_had_already_filled() -> None:
    # The replace at step 1 fails because the order filled: the lookup finds it filled, so
    # the only snapshots are the first send's and the fill's.
    counting = CountingSnapshots(FakeMarketData({}, {}, leg_quotes=dict(QUOTES)))
    execution, _, _, _ = with_snapshots(counting, fill_on_check=None, replace_fills_old=True)

    position = open_trade(execution)

    assert position is not None and position.entry.net_price == 2.10
    assert counting.spots == 2
