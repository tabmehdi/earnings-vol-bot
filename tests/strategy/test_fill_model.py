from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from evbot.domain.options import OptionContract, OptionQuote, OptionRight
from evbot.domain.orders import OrderIntent
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.strategy.fill_model import FillModel, QuoteCheck, intrinsic, traded_side

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 4, 9, 45, tzinfo=NY)
FRONT_DAY, BACK_DAY = date(2026, 12, 4), date(2027, 1, 15)
MODEL = FillModel(
    label="prior-2026-12",
    tight_below=0.05,
    wide_above=0.15,
    alpha_tight=0.55,
    alpha_medium=0.65,
    alpha_wide=0.75,
    package_discount=0.8,
    commission_per_contract=0.65,
)
CHECK = QuoteCheck(bad_quote_ratio=0.10, max_quote_age_seconds=300)


def quote(expiry: date, bid: float, ask: float, quoted_at: datetime | None = None) -> OptionQuote:
    contract = OptionContract("AAPL", expiry, 100.0, OptionRight.CALL)
    return OptionQuote(contract, bid, ask, None, open_interest=0, volume=0, quoted_at=quoted_at)


SPREAD = CalendarSpread(
    Leg(OptionContract("AAPL", FRONT_DAY, 100.0, OptionRight.CALL), Side.SELL),
    Leg(OptionContract("AAPL", BACK_DAY, 100.0, OptionRight.CALL), Side.BUY),
)


# alpha by liquidity group


def test_a_spread_under_5_percent_of_the_mid_is_tight() -> None:
    # 9.80/10.20: width 0.40 on a mid of 10.00 = 4%
    assert MODEL.alpha(quote(FRONT_DAY, 9.80, 10.20)) == 0.55


def test_exactly_5_percent_is_medium() -> None:
    # 9.75/10.25: 0.50 / 10.00 = 5%
    assert MODEL.alpha(quote(FRONT_DAY, 9.75, 10.25)) == 0.65


def test_exactly_15_percent_is_still_medium() -> None:
    # 9.25/10.75: 1.50 / 10.00 = 15%
    assert MODEL.alpha(quote(FRONT_DAY, 9.25, 10.75)) == 0.65


def test_over_15_percent_is_wide() -> None:
    # 0.90/1.10: 0.20 / 1.00 = 20%
    assert MODEL.alpha(quote(FRONT_DAY, 0.90, 1.10)) == 0.75


def test_a_worthless_quote_is_wide() -> None:
    # 0.00/0.05: 0.05 / 0.025 = 200%
    assert MODEL.alpha(quote(FRONT_DAY, 0.00, 0.05)) == 0.75


# One leg


def test_a_buy_pays_alpha_of_the_half_spread_over_the_mid() -> None:
    # 0.90/1.10 is wide: 1.00 + 0.75 * 0.10 = 1.075, rounded up to 1.08
    assert MODEL.leg_price(quote(FRONT_DAY, 0.90, 1.10), Side.BUY) == 1.08


def test_a_sell_gets_alpha_of_the_half_spread_under_the_mid() -> None:
    # 1.00 - 0.075 = 0.925, rounded down to 0.92
    assert MODEL.leg_price(quote(FRONT_DAY, 0.90, 1.10), Side.SELL) == 0.92


# The calendar

# Front 1.00/1.20: width 0.20 on a mid of 1.10 = 18.2%, wide (0.75), half-spread 0.10.
# Back 3.00/3.20: width 0.20 on a mid of 3.10 = 6.5%, medium (0.65), half-spread 0.10.
FRONT = quote(FRONT_DAY, 1.00, 1.20)
BACK = quote(BACK_DAY, 3.00, 3.20)


def test_an_open_sells_the_front_and_buys_the_back_with_the_package_discount() -> None:
    # Front sold: 1.10 - 0.8 * 0.75 * 0.10 = 1.04. Back bought: 3.10 + 0.8 * 0.65 * 0.10 = 3.152,
    # rounded up to 3.16. Debit 3.16 - 1.04 = 2.12 (mid debit 2.00, natural 2.20).
    price = MODEL.calendar(SPREAD, OrderIntent.OPEN, FRONT, BACK)

    assert (price.front, price.back, price.net) == (1.04, 3.16, 2.12)


def test_a_close_buys_the_front_and_sells_the_back() -> None:
    # Front bought: 1.10 + 0.06 = 1.16. Back sold: 3.10 - 0.052 = 3.048, down to 3.04.
    # Credit 3.04 - 1.16 = 1.88.
    price = MODEL.calendar(SPREAD, OrderIntent.CLOSE, FRONT, BACK)

    assert (price.front, price.back, price.net) == (1.16, 3.04, 1.88)


def test_a_calendar_with_no_value_left_closes_for_a_debit() -> None:
    # Deep in the money: front 15.00/15.40 (2.6%, tight), back 15.10/15.50 (2.6%, tight).
    # Front bought: 15.20 + 0.8 * 0.55 * 0.20 = 15.288, up to 15.29.
    # Back sold: 15.30 - 0.088 = 15.212, down to 15.21. Net 15.21 - 15.29 = -0.08.
    price = MODEL.calendar(
        SPREAD, OrderIntent.CLOSE, quote(FRONT_DAY, 15.00, 15.40), quote(BACK_DAY, 15.10, 15.50)
    )

    assert price.net == -0.08


def test_commission_is_per_contract_of_both_legs() -> None:
    # 3 spreads = 3 front + 3 back contracts at 0.65
    assert MODEL.commission(3) == 3.90


def test_commission_for_one_leg_alone() -> None:
    # The back sold alone while the front settles at expiry: 3 x 0.65
    assert MODEL.commission(3, legs=1) == 1.95


def test_the_fill_source_carries_the_label() -> None:
    assert MODEL.fill_source == "sim-prior-2026-12"


# The quote check


def test_good_quotes_have_no_problem() -> None:
    assert CHECK.problem(SPREAD, OrderIntent.CLOSE, FRONT, BACK, NOW) is None


def test_a_worthless_front_is_a_normal_market_for_an_exit() -> None:
    # The exit buys the front at its ask, so a 0.00 bid does not matter.
    assert CHECK.problem(SPREAD, OrderIntent.CLOSE, quote(FRONT_DAY, 0, 0.05), BACK, NOW) is None


def test_an_entry_needs_a_bid_on_the_front_it_sells() -> None:
    problem = CHECK.problem(SPREAD, OrderIntent.OPEN, quote(FRONT_DAY, 0, 0.05), BACK, NOW)

    assert problem == "no bid on 2026-12-04 100 call, which is sold"


def test_an_exit_needs_a_bid_on_the_back_it_sells() -> None:
    problem = CHECK.problem(SPREAD, OrderIntent.CLOSE, FRONT, quote(BACK_DAY, 0, 3.20), NOW)

    assert problem == "no bid on 2027-01-15 100 call, which is sold"


def test_an_exit_needs_an_ask_on_the_front_it_buys() -> None:
    problem = CHECK.problem(SPREAD, OrderIntent.CLOSE, quote(FRONT_DAY, 0, 0), BACK, NOW)

    assert problem == "no ask on 2026-12-04 100 call, which is bought"


def test_a_stale_quote_is_not_used() -> None:
    old = quote(BACK_DAY, 3.00, 3.20, quoted_at=NOW - timedelta(seconds=301))

    problem = CHECK.problem(SPREAD, OrderIntent.CLOSE, FRONT, old, NOW)

    assert problem == "the quote on 2027-01-15 100 call is 301s old"


def test_a_quote_just_inside_the_age_limit_is_used() -> None:
    fresh = quote(BACK_DAY, 3.00, 3.20, quoted_at=NOW - timedelta(seconds=300))

    assert CHECK.problem(SPREAD, OrderIntent.CLOSE, FRONT, fresh, NOW) is None


def test_a_docu_like_close_is_not_believed() -> None:
    # Dec 4: mid 1.97 - 1.30 = 0.67; natural 1.61 - 1.60 = 0.01, under 10% of 0.67 = 0.067.
    problem = CHECK.problem(
        SPREAD, OrderIntent.CLOSE, quote(FRONT_DAY, 1.00, 1.60), quote(BACK_DAY, 1.61, 2.33), NOW
    )

    assert problem == "natural 0.01 is under 10% of the mid 0.67"


def test_a_natural_debit_is_a_calendar_without_value_not_a_bad_quote() -> None:
    # Front 15.00/15.40, back 15.10/15.50: natural 15.10 - 15.40 = -0.30, mid 0.10.
    front, back = quote(FRONT_DAY, 15.00, 15.40), quote(BACK_DAY, 15.10, 15.50)

    assert CHECK.problem(SPREAD, OrderIntent.CLOSE, front, back, NOW) is None


def test_the_ratio_rule_does_not_apply_to_entries() -> None:
    # The DOCU-like quotes at entry: the spread-cost check logs how wide they are.
    problem = CHECK.problem(
        SPREAD, OrderIntent.OPEN, quote(FRONT_DAY, 1.00, 1.60), quote(BACK_DAY, 1.61, 2.33), NOW
    )

    assert problem is None


# Helpers


@pytest.mark.parametrize(
    ("intent", "front_side", "back_side"),
    [(OrderIntent.OPEN, Side.SELL, Side.BUY), (OrderIntent.CLOSE, Side.BUY, Side.SELL)],
)
def test_each_leg_trades_its_side(intent: OrderIntent, front_side: Side, back_side: Side) -> None:
    assert traded_side(SPREAD.front, intent) is front_side
    assert traded_side(SPREAD.back, intent) is back_side


def test_a_call_is_worth_spot_minus_strike_at_expiry() -> None:
    assert intrinsic(SPREAD.front.contract, 104.256) == 4.26  # 104.256 - 100


def test_an_out_of_the_money_option_is_worth_nothing_at_expiry() -> None:
    assert intrinsic(SPREAD.front.contract, 97.0) == 0.0


def test_a_put_is_worth_strike_minus_spot_at_expiry() -> None:
    put = OptionContract("AAPL", FRONT_DAY, 100.0, OptionRight.PUT)

    assert intrinsic(put, 97.5) == 2.5
