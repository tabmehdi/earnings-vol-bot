import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.domain.options import OptionContract, OptionRight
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

OPENED = datetime(2026, 11, 19, 20, 45, tzinfo=UTC)
CLOSED = datetime(2026, 11, 20, 14, 45, tzinfo=UTC)
SPREAD = CalendarSpread(
    Leg(OptionContract("AAPL", date(2026, 11, 20), 100.0, OptionRight.CALL), Side.SELL),
    Leg(OptionContract("AAPL", date(2026, 12, 18), 100.0, OptionRight.CALL), Side.BUY),
)
FILL = Fill(
    2.05,
    3,
    OPENED,
    front=LegPrices(1.00, 1.10, 1.05, None, OPENED),
    back=LegPrices(3.00, 3.20, 3.10, None, OPENED - timedelta(seconds=2)),
)
POSITION = Position(SPREAD, FILL, position_id="AAPL-2026-11-20", exit_at=CLOSED)


def repository(tmp_path: Path) -> JsonlTradeRepository:
    return JsonlTradeRepository(tmp_path / "signals", tmp_path / "trades")


def test_an_open_position_round_trips(tmp_path: Path) -> None:
    repo = repository(tmp_path)

    repo.save_position(POSITION)

    assert repo.open_positions() == (POSITION,)


def test_saving_again_replaces_the_position(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    repo.save_position(POSITION)

    repo.save_position(POSITION.close(Fill(2.40, 3, CLOSED)))

    assert repo.open_positions() == ()


def test_an_exit_failed_position_is_still_open(tmp_path: Path) -> None:
    repo = repository(tmp_path)

    repo.save_position(POSITION.mark_exit_failed())

    (found,) = repo.open_positions()
    assert found.exit_failed


def test_a_position_closed_by_hand_round_trips_and_is_not_open(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    by_hand = POSITION.close_by_hand(CLOSED)

    repo.save_position(by_hand)

    assert repo.all_positions() == (by_hand,)
    assert repo.open_positions() == ()


def test_a_split_position_id_is_stored_under_a_safe_file_name(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    closing, staying = POSITION.split(1)

    repo.save_position(closing.close(Fill(2.40, 1, CLOSED)))
    repo.save_position(staying)

    assert repo.open_positions() == (staying,)
    assert not any(":" in p.name for p in (tmp_path / "trades" / "positions").iterdir())


def test_orders_are_logged_by_new_york_day_in_order(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    working = OrderTicket(
        "o-1",
        "AAPL-2026-11-20-open",
        SPREAD,
        OrderIntent.OPEN,
        3,
        2.05,
        OrderStatus.WORKING,
        OPENED,
    )
    filled = replace(working, status=OrderStatus.FILLED, filled_quantity=3, fill_price=2.05)

    repo.save_order(working)
    repo.save_order(filled)

    assert repo.orders_on(date(2026, 11, 19)) == (working, filled)


def test_no_positions_or_orders_yet(tmp_path: Path) -> None:
    repo = repository(tmp_path)

    assert repo.open_positions() == ()
    assert repo.orders_on(date(2026, 11, 19)) == ()


# Legged exits

FRONT_BOUGHT = Fill(1.12, 3, CLOSED, front=LegPrices(1.05, 1.15, 1.10, None, CLOSED))


def test_a_long_back_only_position_round_trips(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    back_only = POSITION.close_front(FRONT_BOUGHT)

    repo.save_position(back_only)

    assert repo.open_positions() == (back_only,)
    assert repo.open_positions()[0].long_back_only


def test_a_leg_order_round_trips_with_its_leg(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    front_order = OrderTicket(
        "o-2",
        "AAPL-2026-11-20-close-front",
        SPREAD,
        OrderIntent.CLOSE,
        3,
        1.10,
        OrderStatus.WORKING,
        CLOSED,
        leg=SpreadLeg.FRONT,
    )

    repo.save_order(front_order)

    assert repo.orders_on(date(2026, 11, 20)) == (front_order,)


def test_positions_and_orders_saved_before_legged_exits_still_load(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    repo.save_position(POSITION)
    (saved,) = (tmp_path / "trades" / "positions").iterdir()
    fields = json.loads(saved.read_text(encoding="utf-8"))
    del fields["front_closed"]
    saved.write_text(json.dumps(fields), encoding="utf-8")

    assert repo.open_positions() == (POSITION,)


def test_an_order_keeps_the_quotes_its_limit_came_from_and_the_fill_time(
    tmp_path: Path,
) -> None:
    repo = repository(tmp_path)
    pricing = OrderPricing(
        attempt=2,
        limit=2.13,
        scheduled=2.17,
        held=True,
        fetched_at=OPENED,
        front=LegPrices(1.00, 1.20, 1.10, None, OPENED - timedelta(seconds=1)),
        back=LegPrices(2.70, 3.10, 2.90, None, OPENED - timedelta(seconds=1)),
    )
    filled = OrderTicket(
        "o-3",
        "AAPL-2026-11-20-open-r1",
        SPREAD,
        OrderIntent.OPEN,
        3,
        2.13,
        OrderStatus.FILLED,
        OPENED,
        3,
        2.12,
        priced_from=pricing,
        broker_filled_at=OPENED + timedelta(seconds=4),
    )

    repo.save_order(filled)

    assert repo.orders_on(date(2026, 11, 19)) == (filled,)


def test_the_natural_attempt_is_written_as_natural(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    natural = OrderTicket(
        "o-4",
        "AAPL-2026-11-20-open-nat",
        SPREAD,
        OrderIntent.OPEN,
        3,
        2.40,
        OrderStatus.WORKING,
        OPENED,
        priced_from=OrderPricing(None, 2.40, 2.40, False, OPENED, None, None),
    )

    repo.save_order(natural)

    (log,) = (tmp_path / "trades" / "orders").iterdir()
    assert json.loads(log.read_text(encoding="utf-8"))["priced_from"]["attempt"] == "natural"
    assert repo.orders_on(date(2026, 11, 19)) == (natural,)


def test_a_position_keeps_its_spread_cost_estimate(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    estimated = replace(POSITION, spread_cost=SpreadCostEstimate(1.80, 2.00))

    repo.save_position(estimated)

    assert repo.open_positions() == (estimated,)


def test_a_pending_order_keeps_its_position_id(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    pending = OrderTicket(
        "pending:AAPL-2026-11-20-open",
        "AAPL-2026-11-20-open",
        SPREAD,
        OrderIntent.OPEN,
        3,
        2.05,
        OrderStatus.PENDING,
        OPENED,
        position_id="AAPL-2026-11-20-open",
    )

    repo.save_order(pending)
    repo.save_order(replace(pending, status=OrderStatus.NOT_SENT))

    assert repo.orders_on(date(2026, 11, 19)) == (
        pending,
        replace(pending, status=OrderStatus.NOT_SENT),
    )


def test_order_days_are_the_days_with_an_order_log(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    ticket = OrderTicket(
        "o-1", "c-1", SPREAD, OrderIntent.OPEN, 1, 2.0, OrderStatus.WORKING, OPENED
    )
    repo.save_order(ticket)
    repo.save_order(replace(ticket, submitted_at=OPENED + timedelta(days=6)))

    assert repo.order_days() == (date(2026, 11, 19), date(2026, 11, 25))
    assert repository(tmp_path / "empty").order_days() == ()


def test_a_fill_keeps_its_order_id_and_closed_positions_are_listed(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    opened = replace(POSITION, entry=replace(FILL, order_id="o-7"))
    closed = opened.close(Fill(2.40, 3, CLOSED, order_id="o-9"))

    repo.save_position(closed)

    assert repo.all_positions() == (closed,)
    assert repo.open_positions() == ()


# What a fill and an order keep of the market


SNAP = MarketSnapshot(
    LegPrices(1.00, 1.10, 1.05, None, OPENED),
    LegPrices(3.00, 3.20, 3.10, None, OPENED),
    101.5,
    OPENED,
    OPENED,
)


def test_a_fill_order_row_keeps_its_market_and_leg_prices(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    pricing = OrderPricing(0, 2.05, 2.05, False, OPENED, None, None, spot=101.4, spot_at=OPENED)
    filled = OrderTicket(
        "o-1",
        "AAPL-2026-11-20-open",
        SPREAD,
        OrderIntent.OPEN,
        3,
        2.05,
        OrderStatus.FILLED,
        OPENED,
        3,
        2.05,
        priced_from=pricing,
        fill_market=SNAP,
        front_fill_price=1.04,
        back_fill_price=3.09,
    )

    repo.save_order(filled)

    assert repo.orders_on(date(2026, 11, 19)) == (filled,)


def test_a_position_keeps_its_signal_and_fill_market(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    entry = replace(FILL, spot=101.5, front_fill_price=1.04, back_fill_price=3.09)
    position = replace(POSITION, entry=entry, entry_signal_id="sig-1")

    repo.save_position(position)

    assert repo.open_positions() == (position,)


def test_order_rows_and_positions_saved_before_these_fields_still_load(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    repo.save_position(POSITION)
    (saved,) = (tmp_path / "trades" / "positions").iterdir()
    fields = json.loads(saved.read_text(encoding="utf-8"))
    fields.pop("entry_signal_id")
    for key in ("spot", "front_fill_price", "back_fill_price"):
        fields["entry"].pop(key)
    saved.write_text(json.dumps(fields), encoding="utf-8")

    (loaded,) = repo.open_positions()

    assert loaded.entry_signal_id == "" and loaded.entry.spot is None


def test_an_order_row_saved_before_fills_kept_their_market_still_loads(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    working = OrderTicket(
        "o-1", "c-1", SPREAD, OrderIntent.OPEN, 1, 2.0, OrderStatus.WORKING, OPENED
    )
    repo.save_order(working)
    (log,) = (tmp_path / "trades" / "orders").iterdir()
    row = json.loads(log.read_text(encoding="utf-8"))
    for key in ("fill_market", "front_fill_price", "back_fill_price"):
        row.pop(key)
    log.write_text(json.dumps(row) + "\n", encoding="utf-8")

    assert repo.orders_on(date(2026, 11, 19)) == (working,)


def test_a_simulated_position_keeps_its_fill_source_and_commissions(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    position = replace(
        POSITION, entry=replace(FILL, commission=3.90), fill_source="sim-prior-2026-12"
    ).close(Fill(2.40, 3, CLOSED, commission=3.90))

    repo.save_position(position)

    assert repo.all_positions() == (position,)


def test_a_position_saved_before_simulated_fills_is_alpaca_paper(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    repo.save_position(POSITION)
    (saved,) = (tmp_path / "trades" / "positions").iterdir()
    fields = json.loads(saved.read_text(encoding="utf-8"))
    fields.pop("fill_source")
    fields["entry"].pop("commission")
    saved.write_text(json.dumps(fields), encoding="utf-8")

    (loaded,) = repo.open_positions()

    assert loaded.fill_source == "alpaca_paper" and loaded.entry.commission == 0.0
