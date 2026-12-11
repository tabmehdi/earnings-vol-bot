from dataclasses import replace
from datetime import date, datetime

import pytest

from evbot.domain.options import OptionContract, OptionRight
from evbot.domain.signals import LegPrices
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.domain.trades import Fill, Position, SpreadCostEstimate

SPREAD = CalendarSpread(
    Leg(OptionContract("AAPL", date(2026, 11, 20), 100.0, OptionRight.CALL), Side.SELL),
    Leg(OptionContract("AAPL", date(2026, 12, 18), 100.0, OptionRight.CALL), Side.BUY),
)
OPENED = datetime(2026, 11, 19, 15, 45)
CLOSED = datetime(2026, 11, 20, 9, 45)


def open_position(price: float = 2.00, quantity: int = 3) -> Position:
    return Position(SPREAD, Fill(price, quantity, OPENED))


def test_new_position_is_open() -> None:
    assert open_position().is_open


def test_cost_is_debit_times_quantity_times_multiplier() -> None:
    # 2.00 * 3 * 100 = 600
    assert open_position().cost == pytest.approx(600.0)


def test_pnl_on_a_winning_calendar() -> None:
    # bought at 2.00, sold at 2.50: (2.50 - 2.00) * 3 * 100 = 150
    closed = open_position().close(Fill(2.50, 3, CLOSED))

    assert closed.pnl() == pytest.approx(150.0)


def test_pnl_on_a_losing_calendar() -> None:
    # bought at 2.00, sold at 1.20: (1.20 - 2.00) * 3 * 100 = -240
    closed = open_position().close(Fill(1.20, 3, CLOSED))

    assert closed.pnl() == pytest.approx(-240.0)


def test_close_returns_a_new_position_and_keeps_the_original_open() -> None:
    position = open_position()

    closed = position.close(Fill(2.50, 3, CLOSED))

    assert position.is_open
    assert not closed.is_open


def test_pnl_raises_while_position_is_open() -> None:
    with pytest.raises(ValueError):
        open_position().pnl()


def test_close_rejects_a_different_quantity() -> None:
    with pytest.raises(ValueError):
        open_position(quantity=3).close(Fill(2.50, 2, CLOSED))


def test_close_rejects_closing_twice() -> None:
    closed = open_position().close(Fill(2.50, 3, CLOSED))

    with pytest.raises(ValueError):
        closed.close(Fill(2.60, 3, CLOSED))


def test_a_position_closed_by_hand_is_closed_with_no_exit_price() -> None:
    by_hand = replace(open_position(), closed_by_hand_at=CLOSED)

    assert not by_hand.is_open and by_hand.exit is None
    with pytest.raises(ValueError):
        by_hand.close(Fill(2.60, 3, CLOSED))


def test_exit_cannot_precede_entry() -> None:
    with pytest.raises(ValueError):
        open_position().close(Fill(2.50, 3, datetime(2026, 11, 19, 10, 0)))


def test_fill_rejects_non_positive_quantity() -> None:
    with pytest.raises(ValueError):
        Fill(2.00, 0, OPENED)


# Market prices at fill time, position identity and exit state

FRONT_AT_FILL = LegPrices(1.00, 1.10, 1.05, None, OPENED)
BACK_AT_FILL = LegPrices(3.00, 3.20, 3.10, None, OPENED)


def test_a_fill_keeps_both_legs_market_at_fill_time() -> None:
    fill = Fill(2.05, 3, OPENED, front=FRONT_AT_FILL, back=BACK_AT_FILL)

    assert fill.front == FRONT_AT_FILL
    assert fill.back == BACK_AT_FILL
    assert fill.back.mid - fill.front.mid == pytest.approx(2.05)


def test_a_position_marked_exit_failed_is_still_open() -> None:
    assert replace(open_position(), exit_failed=True).is_open


def test_symbol_is_the_spreads_underlying() -> None:
    assert open_position().symbol == "AAPL"


def test_the_front_buy_back_of_an_old_legged_exit_must_cover_the_whole_position() -> None:
    with pytest.raises(ValueError):
        replace(open_position(quantity=3), front_closed=Fill(0.90, 2, CLOSED))


def test_a_close_can_cost_a_debit() -> None:
    # A calendar with no value left closes for a -0.30 net: (-0.30 - 2.00) * 3 * 100
    closed = open_position().close(Fill(-0.30, 3, CLOSED))

    assert closed.pnl() == pytest.approx(-690.0)


def test_an_entry_price_cannot_be_negative() -> None:
    with pytest.raises(ValueError):
        Position(SPREAD, Fill(-0.10, 3, OPENED))


# The spread cost estimated at entry, to compare with realized slippage later


def test_a_spread_cost_estimate_is_a_share_of_the_mid_debit() -> None:
    estimate = SpreadCostEstimate(round_trip=0.30, mid_debit=2.00)

    assert estimate.share == pytest.approx(0.15)


def test_a_position_keeps_its_entry_spread_cost_estimate() -> None:
    estimate = SpreadCostEstimate(0.30, 2.00)
    position = Position(SPREAD, Fill(2.00, 3, OPENED), spread_cost=estimate)

    assert position.close(Fill(2.50, 3, CLOSED)).spread_cost == estimate
