"""PostgresReplica: the mapping rules of ADR 0008, and how it applies migrations."""

import logging
import shutil
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from evbot.adapters.postgres_replica import (
    PostgresReplica,
    locked_scan_time,
    position_status,
    replace_chain,
    signal_count,
)
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.signals import FilterResult, Signal, Verdict
from evbot.domain.trades import Fill
from evbot.main_sync import MIGRATIONS, connect
from evbot.ports.errors import RepositoryError
from tests.adapters.test_jsonl_trades import CLOSED, FRONT_BOUGHT, POSITION
from tests.conftest import TEST_DATABASE_URL, needs_postgres

SCANNED_AT = datetime(2026, 11, 19, 15, 25, 5, tzinfo=ZoneInfo("America/New_York"))


def signal_with(*filters: FilterResult) -> Signal:
    event = EarningsEvent("AAPL", date(2026, 11, 20), ReportTiming.BMO)
    return Signal(event, SCANNED_AT, None, filters, Verdict.AVOID, None)


# Position status, in the ADR's order: exit, then exit_failed, then front_closed.


def test_an_exited_position_is_closed_even_if_it_was_marked_failed() -> None:
    closed = replace(POSITION, exit_failed=True).close(Fill(2.40, 3, CLOSED))

    assert position_status(closed) == "closed"


def test_a_position_still_open_after_its_last_exit_attempt_is_exit_failed() -> None:
    back_only = replace(POSITION, front_closed=FRONT_BOUGHT)

    assert position_status(replace(back_only, exit_failed=True)) == "exit_failed"


def test_a_position_with_its_front_bought_back_is_closing() -> None:
    assert position_status(replace(POSITION, front_closed=FRONT_BOUGHT)) == "closing"


def test_a_position_closed_by_hand_is_closed() -> None:
    assert position_status(replace(POSITION, closed_by_hand_at=CLOSED)) == "closed"


def test_a_position_with_no_exit_is_open() -> None:
    assert position_status(POSITION) == "open"


# Order ids: the -rN suffix of a replaced order.


def test_a_replaced_order_id_splits_into_its_walk_and_replace_number() -> None:
    assert replace_chain("AAPL-2026-11-20-open-r12") == ("AAPL-2026-11-20-open", 12)


def test_a_first_order_id_is_its_own_walk() -> None:
    assert replace_chain("AAPL-2026-11-20-close-20261120T094500") == (
        "AAPL-2026-11-20-close-20261120T094500",
        0,
    )


# Counts the old signal lines kept as text.


def test_a_count_comes_from_a_filters_numbers() -> None:
    liquidity = FilterResult(
        "liquidity", True, None, None, numbers=(("front_open_interest", 1200.0),)
    )

    assert signal_count(signal_with(liquidity), "front_open_interest") == 1200


def test_a_count_in_an_old_detail_text_is_parsed() -> None:
    detail = "front_spread_pct=0.0200 front_open_interest=1000 back_open_interest=800"
    liquidity = FilterResult("liquidity", True, None, None, detail=detail)

    assert signal_count(signal_with(liquidity), "back_open_interest") == 800


def test_a_count_no_filter_holds_is_none() -> None:
    assert signal_count(signal_with(), "stale_quotes_dropped") is None


def test_a_recheck_names_the_time_of_the_scan_that_locked_its_spread() -> None:
    detail = f"locked from the scheduled scan at {SCANNED_AT.isoformat()}"
    lock = FilterResult("spread_locked", True, None, None, detail)

    assert locked_scan_time(signal_with(lock)) == SCANNED_AT


def test_a_signal_with_no_lock_has_no_lock_time() -> None:
    assert locked_scan_time(signal_with()) is None


# Against a real Postgres


@pytest.mark.postgres
@needs_postgres
def test_connections_never_prepare_statements_so_the_transaction_pooler_works() -> None:
    with connect(TEST_DATABASE_URL) as connection:
        assert connection.prepare_threshold is None


@pytest.mark.postgres
@needs_postgres
def test_a_database_with_a_migration_newer_than_the_code_is_refused(connection: Any) -> None:
    connection.execute("insert into schema_migrations (version) values ('999')")

    with pytest.raises(RepositoryError, match="999"):
        PostgresReplica(connection).apply_migrations(MIGRATIONS)


@pytest.mark.postgres
@needs_postgres
def test_each_pending_migration_is_applied_and_logged(
    connection: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for path in MIGRATIONS.glob("*.sql"):
        shutil.copy(path, tmp_path)
    (tmp_path / "998_probe.sql").write_text("create table probe (id int);", encoding="utf-8")
    caplog.set_level(logging.INFO)

    PostgresReplica(connection).apply_migrations(tmp_path)

    assert connection.execute("select to_regclass('probe')::text").fetchone() == ("probe",)
    assert [r.getMessage() for r in caplog.records] == ["applied migration 998_probe.sql"]


@pytest.mark.postgres
@needs_postgres
def test_migration_003_gives_alpaca_rows_synced_before_it_no_commission(connection: Any) -> None:
    # Rows as an earlier sync left them: no commission columns filled.
    columns = "position_id, status, symbol, front_expiry, back_expiry, strike, option_right, "
    columns += "quantity, entry_price, entry_filled_at, exit_price, exit_filled_at"
    for position_id, exit_price in (("filled", 2.40), ("by-hand", None)):
        connection.execute(
            f"insert into positions ({columns}) values (%s, 'closed', 'AAPL', '2026-11-20', "
            "'2026-12-18', 100, 'call', 1, 2.10, '2026-11-19 15:46-05', %s, "
            "'2026-11-20 09:46-05')",
            (position_id, exit_price),
        )
    sql = (MIGRATIONS / "003_fill_source.sql").read_text(encoding="utf-8")
    backfill = sql[sql.index("update positions") : sql.index(";", sql.index("update positions"))]

    connection.execute(backfill)
    connection.execute(backfill)  # safe to run twice, as every migration is

    found = connection.execute(
        "select position_id, entry_commission, exit_commission from positions order by 1"
    ).fetchall()
    assert found == [("by-hand", 0.0, None), ("filled", 0.0, 0.0)]
