from datetime import date

import pytest

from evbot.domain.options import OptionContract, OptionQuote, OptionRight
from evbot.domain.orders import OrderIntent
from evbot.domain.spreads import Side
from evbot.strategy.pricing import ExitQuoteCheck, MidWalkPolicy

POLICY = MidWalkPolicy(steps=5, step_seconds=20, entry_cap_fraction=0.5)


def quote(expiry: date, bid: float, ask: float) -> OptionQuote:
    contract = OptionContract("AAPL", expiry, 100.0, OptionRight.CALL)
    return OptionQuote(contract, bid, ask, None, open_interest=500, volume=0)


# Front 1.00/1.20 (mid 1.10), back 3.00/3.40 (mid 3.20).
FRONT = quote(date(2026, 11, 20), 1.00, 1.20)
BACK = quote(date(2026, 12, 18), 3.00, 3.40)


def limits(intent: OrderIntent) -> list[float]:
    return [POLICY.limit(intent, attempt, FRONT, BACK) for attempt in range(POLICY.steps)]


def test_opening_starts_at_the_mid_debit() -> None:
    # back mid 3.20 - front mid 1.10 = 2.10
    assert POLICY.limit(OrderIntent.OPEN, 0, FRONT, BACK) == pytest.approx(2.10)


def test_opening_walks_up_to_the_cap_in_equal_steps() -> None:
    # Natural debit = back ask 3.40 - front bid 1.00 = 2.40; half-width = 2.40 - 2.10 = 0.30
    # Cap = 2.10 + 0.5 * 0.30 = 2.25; steps of 0.15 / 4 = 0.0375, floored to cents.
    assert limits(OrderIntent.OPEN) == pytest.approx([2.10, 2.13, 2.17, 2.21, 2.25])


def test_opening_never_pays_more_than_the_cap() -> None:
    assert max(limits(OrderIntent.OPEN)) <= 2.25 + 1e-9


def test_closing_starts_at_the_mid_credit() -> None:
    assert POLICY.limit(OrderIntent.CLOSE, 0, FRONT, BACK) == pytest.approx(2.10)


def test_closing_ends_at_the_natural_credit() -> None:
    # Natural credit = back bid 3.00 - front ask 1.20 = 1.80
    assert limits(OrderIntent.CLOSE) == pytest.approx([2.10, 2.03, 1.95, 1.88, 1.80])


def test_closing_at_natural_jumps_straight_to_it() -> None:
    assert POLICY.natural(OrderIntent.CLOSE, FRONT, BACK) == pytest.approx(1.80)


def test_a_credit_is_never_below_one_cent() -> None:
    inverted = quote(date(2026, 12, 18), 0.80, 1.40)

    assert POLICY.natural(OrderIntent.CLOSE, FRONT, inverted) == 0.01


def test_attempts_outside_the_walk_are_an_error() -> None:
    with pytest.raises(ValueError):
        POLICY.limit(OrderIntent.OPEN, 5, FRONT, BACK)


@pytest.mark.parametrize("steps", [0, 1])
def test_needs_at_least_two_steps(steps: int) -> None:
    with pytest.raises(ValueError):
        MidWalkPolicy(steps=steps, step_seconds=20, entry_cap_fraction=0.5)


# One leg at a time (a legged exit)


def test_buying_a_leg_walks_from_the_mid_up_to_the_ask() -> None:
    # Front 1.00/1.20: mid 1.10 to ask 1.20 in steps of 0.025, floored to cents.
    prices = [POLICY.leg_limit(Side.BUY, attempt, FRONT) for attempt in range(POLICY.steps)]

    assert prices == pytest.approx([1.10, 1.12, 1.15, 1.17, 1.20])


def test_selling_a_leg_walks_from_the_mid_down_to_the_bid() -> None:
    # Back 3.00/3.40: mid 3.20 to bid 3.00 in steps of 0.05.
    prices = [POLICY.leg_limit(Side.SELL, attempt, BACK) for attempt in range(POLICY.steps)]

    assert prices == pytest.approx([3.20, 3.15, 3.10, 3.05, 3.00])


def test_a_leg_at_natural_buys_at_the_ask_and_sells_at_the_bid() -> None:
    assert POLICY.leg_natural(Side.BUY, FRONT) == pytest.approx(1.20)
    assert POLICY.leg_natural(Side.SELL, BACK) == pytest.approx(3.00)


def test_a_leg_sale_is_never_below_one_cent() -> None:
    worthless = quote(date(2026, 12, 18), 0.00, 0.02)

    assert POLICY.leg_natural(Side.SELL, worthless) == pytest.approx(0.01)
    assert POLICY.leg_limit(Side.SELL, POLICY.steps - 1, worthless) == pytest.approx(0.01)


def test_leg_attempts_outside_the_walk_are_an_error() -> None:
    with pytest.raises(ValueError):
        POLICY.leg_limit(Side.BUY, POLICY.steps, FRONT)


# Exit quotes: is a close's quote fit to price from?

CHECK = ExitQuoteCheck(bad_quote_ratio=0.10, quote_jump=0.30)
FRONT_DAY, BACK_DAY = date(2026, 12, 4), date(2027, 1, 15)


def test_dec04_docu_like_quote_is_bad() -> None:
    # Synthetic, from the Dec 4 DOCU exit: front 1.00/1.60, back 1.61/2.33.
    # mid = 1.97 - 1.30 = 0.67; natural = 1.61 - 1.60 = 0.01, under 10% of 0.67 (0.067).
    front, back = quote(FRONT_DAY, 1.00, 1.60), quote(BACK_DAY, 1.61, 2.33)

    problem = CHECK.problem(
        natural=0.01, mid=0.67, previous_mid=None, sold=(back,), bought=(front,)
    )

    assert problem is not None and "natural" in problem


def test_dec02_box_like_wide_quote_is_good() -> None:
    # Synthetic, from the Dec 2 BOX exit: front 1.00/1.50, back 1.62/2.25: width 0.50 + 0.63 =
    # 1.13; mid = 1.935 - 1.25 = 0.685; natural = 1.62 - 1.50 = 0.12, 17.5% of the mid.
    front, back = quote(FRONT_DAY, 1.00, 1.50), quote(BACK_DAY, 1.62, 2.25)

    assert (
        CHECK.problem(natural=0.12, mid=0.685, previous_mid=None, sold=(back,), bought=(front,))
        is None
    )


def test_a_worthless_short_front_does_not_block_an_exit() -> None:
    # Front 0.00/0.05, back 1.00/1.20: mid = 1.10 - 0.025 = 1.075, natural = 1.00 - 0.05 = 0.95.
    front, back = quote(FRONT_DAY, 0.00, 0.05), quote(BACK_DAY, 1.00, 1.20)

    assert (
        CHECK.problem(natural=0.95, mid=1.075, previous_mid=None, sold=(back,), bought=(front,))
        is None
    )


def test_no_bid_on_the_leg_sold_is_bad() -> None:
    front, back = quote(FRONT_DAY, 0.10, 0.20), quote(BACK_DAY, 0.00, 1.20)

    problem = CHECK.problem(
        natural=0.01, mid=0.45, previous_mid=None, sold=(back,), bought=(front,)
    )

    assert problem is not None and "bid" in problem


def test_no_ask_on_the_leg_bought_is_bad() -> None:
    front = quote(FRONT_DAY, 0.00, 0.00)

    problem = CHECK.problem(natural=0.01, mid=0.0, previous_mid=None, sold=(), bought=(front,))

    assert problem is not None and "ask" in problem


def test_a_calendar_worth_nothing_at_the_mid_is_not_a_bad_quote() -> None:
    # Dec 9 CHWY-like: both legs deep in the money, front 6.00/6.30, back 6.00/6.20: mid =
    # 6.10 - 6.15 = -0.05. A real market, closed as a debit by legging out, not held on.
    front, back = quote(FRONT_DAY, 6.00, 6.30), quote(BACK_DAY, 6.00, 6.20)

    assert (
        CHECK.problem(natural=0.01, mid=-0.05, previous_mid=None, sold=(back,), bought=(front,))
        is None
    )


def test_a_mid_that_jumps_more_than_30_percent_from_the_previous_quote_is_bad() -> None:
    front, back = quote(FRONT_DAY, 1.00, 1.20), quote(BACK_DAY, 2.40, 2.60)
    # mid = 2.50 - 1.10 = 1.40, natural = 2.40 - 1.20 = 1.20; previous mid 1.00: +40%.

    problem = CHECK.problem(
        natural=1.20, mid=1.40, previous_mid=1.00, sold=(back,), bought=(front,)
    )

    assert problem is not None and "jump" in problem


def test_a_mid_that_moves_less_than_30_percent_is_good() -> None:
    front, back = quote(FRONT_DAY, 1.00, 1.20), quote(BACK_DAY, 2.30, 2.50)
    # mid = 2.40 - 1.10 = 1.30, natural = 2.30 - 1.20 = 1.10; previous mid 1.05: +23.8%.

    assert (
        CHECK.problem(natural=1.10, mid=1.30, previous_mid=1.05, sold=(back,), bought=(front,))
        is None
    )
