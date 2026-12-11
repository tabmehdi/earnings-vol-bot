from dataclasses import replace
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from evbot.app.paper_account import PaperAccount
from evbot.domain.options import OptionContract, OptionQuote, OptionRight
from evbot.domain.orders import OrderIntent
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.domain.trades import Fill, Position
from tests.fakes.ports import FakeMarketData, FixedClock, InMemoryTradeRepository
from tests.strategy.test_fill_model import MODEL

NY = ZoneInfo("America/New_York")
NOW = datetime.combine(date(2026, 11, 20), time(9, 45), NY)
FRONT_CONTRACT = OptionContract("AAPL", date(2026, 11, 20), 100.0, OptionRight.CALL)
BACK_CONTRACT = OptionContract("AAPL", date(2026, 12, 18), 100.0, OptionRight.CALL)
SPREAD = CalendarSpread(Leg(FRONT_CONTRACT, Side.SELL), Leg(BACK_CONTRACT, Side.BUY))
# Front 1.00/1.20 (wide, 0.75), back 3.00/3.20 (medium, 0.65); see test_fill_model.
FRONT = OptionQuote(FRONT_CONTRACT, 1.00, 1.20, None, 0, 0, quoted_at=NOW)
BACK = OptionQuote(BACK_CONTRACT, 3.00, 3.20, None, 0, 0, quoted_at=NOW)


def account(
    repository: InMemoryTradeRepository | None = None, spot_fails: bool = False
) -> PaperAccount:
    market = FakeMarketData({}, {}, spot=101.0, spot_fails=spot_fails)
    return PaperAccount(
        market, repository or InMemoryTradeRepository(), FixedClock(NOW), MODEL, 100_000.0
    )


def opened(paper: PaperAccount, quantity: int = 2) -> Position:
    price = MODEL.calendar(SPREAD, OrderIntent.OPEN, FRONT, BACK)
    return paper.open(SPREAD, price, quantity, FRONT, BACK, "AAPL-open", NOW, None, "sig-1")


def test_an_open_fills_at_the_models_price_with_its_quotes_and_commission() -> None:
    paper = account()

    position = opened(paper)

    # Open: front sold 1.04, back bought 3.16, debit 2.12; commission 2 legs x 2 x 0.65.
    entry = position.entry
    assert (entry.net_price, entry.front_fill_price, entry.back_fill_price) == (2.12, 1.04, 3.16)
    assert entry.commission == 2.60
    assert entry.spot == 101.0 and entry.filled_at == NOW
    assert entry.front is not None and (entry.front.bid, entry.front.ask) == (1.00, 1.20)
    assert position.fill_source == "sim-prior-2026-12"
    assert position.entry_signal_id == "sig-1"
    assert paper.repository.open_positions() == (position,)


def test_opening_the_same_position_again_returns_it_unchanged() -> None:
    paper = account()
    first = opened(paper)

    again = opened(paper, quantity=5)

    assert again == first and len(paper.repository.open_positions()) == 1


def test_a_close_fills_at_the_models_credit() -> None:
    paper = account()

    closed = paper.close(opened(paper), FRONT, BACK)

    # Close: front bought 1.16, back sold 3.04, credit 1.88.
    assert closed.exit is not None and closed.exit.net_price == 1.88
    assert closed.exit.commission == 2.60
    assert paper.repository.open_positions() == ()


def test_a_fill_without_a_spot_is_still_made() -> None:
    paper = account(spot_fails=True)

    assert opened(paper).entry.spot is None


def test_at_the_fronts_expiry_the_front_settles_at_intrinsic_and_the_back_is_sold_alone() -> None:
    paper = account()

    closed = paper.close_at_expiry(opened(paper), BACK, spot=101.0)

    # Front: 101 - 100 = 1.00. Back alone (no package discount): 3.10 - 0.65 * 0.10 = 3.035,
    # down to 3.03. Net 3.03 - 1.00 = 2.03.
    assert closed.exit is not None
    assert (closed.exit.front_fill_price, closed.exit.back_fill_price) == (1.00, 3.03)
    assert closed.exit.net_price == 2.03
    assert closed.exit.front is None and closed.exit.spot == 101.0
    assert closed.exit.commission == 1.30  # the back only: 2 contracts x 0.65


def test_equity_counts_closed_simulated_trades_net_of_commissions() -> None:
    repository = InMemoryTradeRepository()
    paper = account(repository)
    paper.close(opened(paper), FRONT, BACK)
    # (1.88 - 2.12) x 2 x 100 = -48, minus 2.60 in and 2.60 out.
    assert paper.equity() == pytest.approx(100_000 - 48 - 5.20)


def test_an_open_position_counts_at_cost_less_its_entry_commission() -> None:
    paper = account()
    opened(paper)

    assert paper.equity() == pytest.approx(100_000 - 2.60)


def test_alpaca_paper_positions_do_not_count() -> None:
    repository = InMemoryTradeRepository()
    alpaca = Position(SPREAD, Fill(2.00, 1, NOW), position_id="old").close(Fill(5.00, 1, NOW))
    repository.save_position(alpaca)
    repository.save_position(replace(alpaca, position_id="older"))

    assert account(repository).equity() == 100_000
