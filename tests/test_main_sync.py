"""The sync job: local records to the Postgres replica (ADR 0008)."""

import json
import logging
import threading
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from evbot import main_sync
from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.adapters.postgres_replica import SIGNAL_NAMESPACE, PostgresReplica
from evbot.adapters.replica_sync import ReplicaWorker
from evbot.domain.audit import CalendarPrint
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.marks import LegMark, MarkPurpose
from evbot.domain.options import OptionContract, OptionRight
from evbot.domain.orders import (
    MarketSnapshot,
    OrderIntent,
    OrderPricing,
    OrderStatus,
    OrderTicket,
)
from evbot.domain.records import RecordFile
from evbot.domain.scans import ScanKind, ScanRecord
from evbot.domain.sessions import SessionRecord
from evbot.domain.signals import (
    FilterResult,
    LegPrices,
    ReasonCode,
    Signal,
    SignalMetrics,
    SignalPrices,
    Verdict,
)
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.domain.trades import Fill, Position, SpreadCostEstimate
from evbot.ports.errors import RepositoryError
from evbot.scan_lock import ScanLock
from tests.conftest import needs_postgres

NEW_YORK = ZoneInfo("America/New_York")
SINCE = date(2026, 11, 16)
DAY = date(2026, 11, 19)
OLD_DAY = date(2026, 11, 18)
OLD_SCAN_AT = datetime(2026, 11, 18, 15, 25, tzinfo=NEW_YORK)
SCHEDULED_AT = datetime(2026, 11, 19, 15, 25, 5, tzinfo=NEW_YORK)
RECHECK_AT = datetime(2026, 11, 19, 15, 45, tzinfo=NEW_YORK)
SENT_AT = datetime(2026, 11, 19, 15, 46, tzinfo=NEW_YORK)
FILLED_AT = SENT_AT + timedelta(seconds=40)
EXIT_AT = datetime(2026, 11, 20, 9, 46, tzinfo=NEW_YORK)

AAPL = EarningsEvent("AAPL", date(2026, 11, 20), ReportTiming.BMO)
BAK = EarningsEvent("BAK", date(2026, 11, 20), ReportTiming.UNKNOWN)
SPREAD = CalendarSpread(
    Leg(OptionContract("AAPL", date(2026, 11, 20), 100.0, OptionRight.CALL), Side.SELL),
    Leg(OptionContract("AAPL", date(2026, 12, 18), 100.0, OptionRight.CALL), Side.BUY),
)
FRONT = LegPrices(1.00, 1.10, 1.05, 0.90, SCHEDULED_AT)
BACK = LegPrices(3.00, 3.20, 3.10, 0.50, SCHEDULED_AT)

SCHEDULED_ID = "0d8e7c2a-5b1f-4c3e-9a7d-1e2f3a4b5c6d"
RECHECK_ID = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
BAK_ID = "2b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d6e"
POSITION_ID = "AAPL-2026-11-20-open"


def aapl_signal(signal_id: str, as_of: datetime, *notes: FilterResult) -> Signal:
    filters = (
        FilterResult("avg_volume", True, 2_000_000, None),
        FilterResult("iv_rv", True, 1.5, None),
        FilterResult("term_slope", False, -0.002, None, "slope -0.0020 above -0.00406"),
        FilterResult("spread_available", True, None, None),
        FilterResult(
            "liquidity",
            True,
            None,
            None,
            numbers=(("front_open_interest", 1200.0), ("back_open_interest", 900.0)),
        ),
        *notes,
    )
    return Signal(
        AAPL,
        as_of,
        SignalMetrics(2_000_000, 1.5, -0.002),
        filters,
        Verdict.AVOID,
        SPREAD,
        SignalPrices(100.0, as_of, FRONT, BACK, 2.05),
        signal_id,
        as_of - timedelta(seconds=30),
    )


BAK_SIGNAL = Signal(
    BAK,
    SCHEDULED_AT,
    None,
    (
        FilterResult(
            "market_data",
            False,
            None,
            None,
            "BAK: no fresh option quotes (3 stale dropped)",
            ReasonCode.NO_FRESH_QUOTES,
            (("stale_quotes_dropped", 3.0),),
        ),
    ),
    Verdict.AVOID,
    None,
    signal_id=BAK_ID,
)
LOCK = FilterResult(
    "spread_locked",
    True,
    None,
    None,
    f"locked from the scheduled scan at {SCHEDULED_AT.isoformat()}",
)
SCHEDULED = ScanRecord(
    ScanKind.SCHEDULED,
    SCHEDULED_AT,
    SCHEDULED_AT + timedelta(minutes=4),
    (aapl_signal(SCHEDULED_ID, SCHEDULED_AT), BAK_SIGNAL),
    SCHEDULED_AT + timedelta(minutes=20),
    0.045,
    "FRED DGS3MO",
)
RECHECK = ScanRecord(
    ScanKind.RECHECK, RECHECK_AT, RECHECK_AT, (aapl_signal(RECHECK_ID, RECHECK_AT, LOCK),)
)

PRICED = OrderPricing(0, 2.05, 2.05, False, SENT_AT, FRONT, BACK, 100.0, SENT_AT)
FIRST = OrderTicket(
    f"pending:{POSITION_ID}", POSITION_ID, SPREAD, OrderIntent.OPEN, 2, 2.05,
    OrderStatus.PENDING, SENT_AT, priced_from=PRICED, position_id=POSITION_ID,
)  # fmt: skip
REPLACED = replace(
    FIRST,
    order_id=f"pending:{POSITION_ID}-r1",
    client_order_id=f"{POSITION_ID}-r1",
    limit_price=2.10,
    submitted_at=SENT_AT + timedelta(seconds=20),
)
ENTRY_STATES = (
    FIRST,
    replace(FIRST, order_id="o-1", status=OrderStatus.WORKING),
    replace(FIRST, order_id="o-1", status=OrderStatus.CANCELLED),
    REPLACED,
    replace(REPLACED, order_id="o-2", status=OrderStatus.WORKING),
    replace(
        REPLACED,
        order_id="o-2",
        status=OrderStatus.FILLED,
        filled_quantity=2,
        fill_price=2.10,
        broker_filled_at=FILLED_AT,
        fill_market=MarketSnapshot(FRONT, BACK, 100.2, None, FILLED_AT),
        front_fill_price=1.00,
        back_fill_price=3.10,
    ),
)
ENTRY = Fill(2.10, 2, FILLED_AT, FRONT, BACK, "o-2", 100.2, 1.00, 3.10)
POSITION = Position(
    SPREAD,
    ENTRY,
    position_id=POSITION_ID,
    exit_at=EXIT_AT,
    spread_cost=SpreadCostEstimate(0.30, 2.05),
    entry_signal_id=RECHECK_ID,
)
EXIT = Fill(2.60, 2, EXIT_AT, FRONT, BACK, "o-3", 101.0, 0.20, 2.80)
PRINT = CalendarPrint(SPREAD, FILLED_AT, 1, 1.00, 3.10)
REFUSED = LegMark(
    EXIT_AT, MarkPurpose.EXIT_REJECTED, SPREAD, FRONT, None, 101.0, "no bid on the back",
    position_id=POSITION_ID,
)  # fmt: skip
SESSION = SessionRecord(
    DAY, SENT_AT.replace(hour=9, minute=0), SENT_AT.replace(hour=16, minute=0), "finished",
    100_000.0, 3, 1, 6, 1, 0,
)  # fmt: skip

# Written before signal ids, reason codes and numbers: thresholds per row, OI in the text.
OLD_SIGNAL = {
    "type": "signal",
    "symbol": "MSFT",
    "report_date": "2026-11-20",
    "timing": "amc",
    "as_of": OLD_SCAN_AT.isoformat(),
    "verdict": "consider",
    "avg_volume_30d": 1_000_000,
    "iv30_rv30": 1.4,
    "term_slope": -0.005,
    "front_spread_pct": 0.02,
    "front_open_interest": 1000,
    "back_spread_pct": 0.03,
    "back_open_interest": 800,
    "back_days": 28,
    "debit_mid": 1.2,
    "failed": ["avg_volume"],
    "filters": [
        {
            "name": "avg_volume",
            "passed": False,
            "value": 1_000_000,
            "threshold": 1_500_000,
            "detail": "volume 1000000 below 1500000",
        },
        {
            "name": "liquidity",
            "passed": True,
            "value": None,
            "threshold": None,
            "detail": "front_spread_pct=0.0200 front_open_interest=1000 "
            "back_spread_pct=0.0300 back_open_interest=800",
        },
    ],
    "spread": None,
}
OLD_POSITION_ID = "AAPL-2026-11-13-open"


def write_records(root: Path) -> JsonlTradeRepository:
    """One trading day plus a day of records in the older formats."""
    local = JsonlTradeRepository(root / "signals", root / "trades")
    local.save_earnings(OLD_DAY, (replace(AAPL, timing=ReportTiming.AMC),))
    local.save_earnings(DAY, (AAPL, BAK))
    local.save_scan(SCHEDULED)
    local.save_scan(RECHECK)
    for state in ENTRY_STATES:
        local.save_order(state)
    local.save_position(POSITION)
    local.save_calendar_prints(DAY, ("AAPL",), (PRINT, PRINT, replace(PRINT, size=2)))
    local.save_marks((REFUSED, replace(REFUSED, taken_at=EXIT_AT + timedelta(minutes=1))))
    local.save_session(SESSION)

    old_scan = root / "signals" / "date=2026-11-18" / "preview_152500.jsonl"
    header = {
        "type": "scan",
        "kind": "preview",
        "started_at": OLD_SCAN_AT.isoformat(),
        "finished_at": OLD_SCAN_AT.isoformat(),
        "entry_deadline": None,
    }
    old_scan.parent.mkdir(parents=True)
    old_scan.write_text(f"{json.dumps(header)}\n{json.dumps(OLD_SIGNAL)}\n", encoding="utf-8")

    old_order = replace(ENTRY_STATES[-1], client_order_id=OLD_POSITION_ID, submitted_at=OLD_SCAN_AT)
    local.save_order(old_order)
    strip(root / "trades" / "orders" / "date=2026-11-18.jsonl", "priced_from", "position_id",
          "fill_market", "front_fill_price", "back_fill_price", "broker_filled_at")  # fmt: skip
    old_position = replace(POSITION, position_id=OLD_POSITION_ID, entry_signal_id="").close(EXIT)
    local.save_position(old_position)
    strip(root / "trades" / "positions" / f"{OLD_POSITION_ID}.json",
          "front_closed", "spread_cost", "entry_signal_id", "fill_source")  # fmt: skip
    return local


def strip(path: Path, *keys: str) -> None:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for row in rows:
        for key in keys:
            row.pop(key)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def rows(connection: Any, query: str, *params: object) -> list[tuple[Any, ...]]:
    return list(connection.execute(query, params).fetchall())


TABLES = (
    "earnings_events", "earnings_seen", "scans", "signals", "orders", "order_states",
    "positions", "calendar_prints", "leg_marks", "sessions",
)  # fmt: skip


def snapshot(connection: Any) -> dict[str, list[str]]:
    return {
        table: sorted(map(repr, rows(connection, f"select * from {table}"))) for table in TABLES
    }


# Against a real Postgres


@pytest.mark.postgres
@needs_postgres
def test_a_full_backfill_lands_every_record(connection: Any, tmp_path: Path) -> None:
    local = write_records(tmp_path)

    assert main_sync.sync(local, PostgresReplica(connection), SINCE) == 0

    counts = {table: rows(connection, f"select count(*) from {table}")[0][0] for table in TABLES}
    assert counts == {
        "earnings_events": 3,  # AAPL, BAK and the old scan's MSFT
        "earnings_seen": 3,
        "scans": 3,
        "signals": 4,
        "orders": 3,
        "order_states": 7,
        "positions": 2,
        "calendar_prints": 3,
        "leg_marks": 2,
        "sessions": 1,
    }
    assert len(rows(connection, "select * from synced_files")) == 12
    # The latest list's timing wins over the earlier list's.
    assert rows(connection, "select timing::text from earnings_events where symbol = 'AAPL'") == [
        ("bmo",)
    ]


@pytest.mark.postgres
@needs_postgres
def test_signals_keep_their_verdict_filters_codes_and_counts(
    connection: Any, tmp_path: Path
) -> None:
    main_sync.sync(write_records(tmp_path), PostgresReplica(connection), SINCE)

    scheduled = rows(
        connection,
        "select volume_ok, iv_rv_ok, slope_ok, spread_ok, reason_codes::text[], reason_detail, "
        "front_oi, back_oi, front_bid, back_ask, strike, option_right::text, chain_as_of "
        "from signals where signal_id = %s",
        SCHEDULED_ID,
    )
    assert scheduled == [
        (True, True, False, True, [], "slope -0.0020 above -0.00406", 1200, 900, 1.0, 3.2,
         100.0, "call", SCHEDULED_AT - timedelta(seconds=30)),
    ]  # fmt: skip
    bak = rows(
        connection,
        "select reason_codes::text[], stale_quotes_dropped, volume_ok from signals "
        "where signal_id = %s",
        BAK_ID,
    )
    assert bak == [(["no_fresh_quotes"], 3, None)]


@pytest.mark.postgres
@needs_postgres
def test_a_recheck_points_to_the_scheduled_scan_that_locked_its_spread(
    connection: Any, tmp_path: Path
) -> None:
    main_sync.sync(write_records(tmp_path), PostgresReplica(connection), SINCE)

    locked = rows(
        connection,
        "select scans.kind::text, scans.started_at from signals "
        "join scans on scans.id = signals.locked_from_scan_id where signal_id = %s",
        RECHECK_ID,
    )
    assert locked == [("scheduled", SCHEDULED_AT)]


@pytest.mark.postgres
@needs_postgres
def test_an_old_signal_line_gets_a_stable_id_and_its_text_counts(
    connection: Any, tmp_path: Path
) -> None:
    main_sync.sync(write_records(tmp_path), PostgresReplica(connection), SINCE)

    expected = uuid.uuid5(SIGNAL_NAMESPACE, f"preview|{OLD_SCAN_AT.isoformat()}|MSFT")
    old = rows(
        connection,
        "select signal_id, front_oi, back_oi, reason_codes::text[], reason_detail, volume_ok "
        "from signals join earnings_events on earnings_events.id = event_id "
        "where symbol = 'MSFT'",
    )
    assert old == [(expected, 1000, 800, [], "volume 1000000 below 1500000", False)]


@pytest.mark.postgres
@needs_postgres
def test_order_states_keep_their_walk_order_and_replace_chain(
    connection: Any, tmp_path: Path
) -> None:
    main_sync.sync(write_records(tmp_path), PostgresReplica(connection), SINCE)

    replaced = rows(
        connection,
        "select base_client_order_id, replace_number, position_id from orders "
        "where client_order_id = %s",
        f"{POSITION_ID}-r1",
    )
    assert replaced == [(POSITION_ID, 1, POSITION_ID)]
    states = rows(
        connection,
        "select seq, broker_order_id, status::text, priced_attempt, fill_spot, back_fill_price "
        "from order_states where client_order_id = %s order by seq",
        f"{POSITION_ID}-r1",
    )
    assert states == [
        (0, None, "pending", 0, None, None),
        (1, "o-2", "working", 0, None, None),
        (2, "o-2", "filled", 0, pytest.approx(100.2), pytest.approx(3.10)),
    ]
    old = rows(
        connection,
        "select position_id, priced_attempt, priced_fetched_at from orders "
        "join order_states using (client_order_id) where client_order_id = %s",
        OLD_POSITION_ID,
    )
    assert old == [("", None, None)]


@pytest.mark.postgres
@needs_postgres
def test_positions_take_their_status_signal_and_fills(connection: Any, tmp_path: Path) -> None:
    main_sync.sync(write_records(tmp_path), PostgresReplica(connection), SINCE)

    positions = rows(
        connection,
        "select position_id, status::text, entry_signal_id::text, quantity, entry_order_id, "
        "exit_order_id, spread_cost_round_trip from positions order by position_id",
    )
    assert positions == [
        (OLD_POSITION_ID, "closed", None, 2, "o-2", "o-3", None),
        (POSITION_ID, "open", RECHECK_ID, 2, "o-2", None, pytest.approx(0.30)),
    ]


@pytest.mark.postgres
@needs_postgres
def test_a_simulated_position_keeps_its_fill_source_and_commissions(
    connection: Any, tmp_path: Path
) -> None:
    local = write_records(tmp_path)
    simulated = replace(
        POSITION,
        position_id="AAPL-2026-11-20-sim",
        entry=replace(ENTRY, order_id="", commission=2.60),
        entry_signal_id="",
        fill_source="sim-prior-2026-12",
    )
    local.save_position(simulated.close(replace(EXIT, order_id="", commission=2.60)))
    main_sync.sync(local, PostgresReplica(connection), SINCE)

    found = rows(
        connection,
        "select position_id, fill_source, entry_commission, exit_commission from positions "
        "order by position_id",
    )
    assert found == [
        (OLD_POSITION_ID, "alpaca_paper", 0.0, 0.0),  # saved before fill sources
        (POSITION_ID, "alpaca_paper", 0.0, None),
        ("AAPL-2026-11-20-sim", "sim-prior-2026-12", pytest.approx(2.60), pytest.approx(2.60)),
    ]


@pytest.mark.postgres
@needs_postgres
def test_prints_sharing_every_key_column_are_numbered_in_file_order(
    connection: Any, tmp_path: Path
) -> None:
    main_sync.sync(write_records(tmp_path), PostgresReplica(connection), SINCE)

    prints = rows(connection, "select size, ordinal from calendar_prints order by ordinal, size")
    assert prints == [(1, 0), (1, 1), (2, 2)]


@pytest.mark.postgres
@needs_postgres
def test_a_day_audited_again_with_fewer_prints_drops_the_old_rows(
    connection: Any, tmp_path: Path
) -> None:
    local = write_records(tmp_path)  # 3 AAPL prints on DAY
    replica = PostgresReplica(connection)
    main_sync.sync(local, replica, SINCE)

    local.save_calendar_prints(DAY, ("AAPL",), (replace(PRINT, size=5),))
    assert main_sync.sync(local, replica, SINCE) == 0

    assert rows(connection, "select size, ordinal from calendar_prints") == [(5, 0)]


@pytest.mark.postgres
@needs_postgres
def test_a_second_run_writes_nothing_and_a_forced_rerun_changes_nothing(
    connection: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    local = write_records(tmp_path)
    replica = PostgresReplica(connection)
    main_sync.sync(local, replica, SINCE)
    first = snapshot(connection)
    caplog.set_level(logging.INFO)

    assert main_sync.sync(local, replica, SINCE) == 0
    assert caplog.records[-1].getMessage() == "synced 0 files, 12 unchanged"

    connection.execute("delete from synced_files")  # every file is upserted again
    assert main_sync.sync(local, replica, SINCE) == 0
    assert snapshot(connection) == first


@pytest.mark.postgres
@needs_postgres
def test_a_position_closed_locally_updates_its_row(connection: Any, tmp_path: Path) -> None:
    local = write_records(tmp_path)
    replica = PostgresReplica(connection)
    main_sync.sync(local, replica, SINCE)

    local.save_position(POSITION.close(EXIT))
    assert main_sync.sync(local, replica, SINCE) == 0

    closed = rows(
        connection,
        "select status::text, exit_price, exit_filled_at, exit_back_fill_price from positions "
        "where position_id = %s",
        POSITION_ID,
    )
    assert closed == [("closed", pytest.approx(2.60), EXIT_AT, pytest.approx(2.80))]


@pytest.mark.postgres
@needs_postgres
def test_a_position_whose_signal_predates_since_syncs_with_its_signal(
    connection: Any, tmp_path: Path
) -> None:
    local = write_records(tmp_path)
    early_id = "3c2b1a09-8f7e-4d6c-9b5a-493827160f5e"
    early = datetime(2026, 11, 13, 15, 45, tzinfo=NEW_YORK)  # before SINCE (Nov 16)
    local.save_scan(ScanRecord(ScanKind.RECHECK, early, early, (aapl_signal(early_id, early),)))
    early_position = "AAPL-2026-11-14-open"
    local.save_position(replace(POSITION, position_id=early_position, entry_signal_id=early_id))

    assert main_sync.sync(local, PostgresReplica(connection), SINCE) == 0

    linked = rows(
        connection,
        "select entry_signal_id::text from positions where position_id = %s",
        early_position,
    )
    assert linked == [(early_id,)]
    assert rows(connection, "select count(*) from signals where signal_id = %s", early_id) == [(1,)]


@pytest.mark.postgres
@needs_postgres
def test_a_position_whose_signal_is_missing_stops_the_sync_naming_both(
    connection: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    local = write_records(tmp_path)
    missing = "9f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
    local.save_position(replace(POSITION, entry_signal_id=missing))

    assert main_sync.sync(local, PostgresReplica(connection), SINCE) == 1

    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert POSITION_ID in warning.getMessage()
    assert missing in warning.getMessage()
    # Files sync in name order: the older position before it landed, this one did not.
    assert rows(connection, "select position_id from positions") == [(OLD_POSITION_ID,)]


# The job itself (no database)


class ListedReplica:
    """Remembers what it was asked to save; fails on one file name."""

    def __init__(self, synced: dict[str, str], failing: str = "") -> None:
        self.synced = synced
        self.failing = failing
        self.saved: list[str] = []

    def synced_files(self) -> dict[str, str]:
        return self.synced

    def save(self, file: RecordFile) -> None:
        if file.name == self.failing:
            raise RepositoryError(f"cannot sync {file.name}: broken")
        self.saved.append(file.name)


def test_files_already_synced_with_the_same_checksum_are_skipped(tmp_path: Path) -> None:
    local = JsonlTradeRepository(tmp_path / "signals", tmp_path / "trades")
    local.save_session(SESSION)
    local.save_position(POSITION)
    position, session = local.record_files(SINCE)
    replica = ListedReplica({position.name: position.sha256, session.name: "changed"})

    assert main_sync.sync(local, replica, SINCE) == 0  # type: ignore[arg-type]

    assert replica.saved == [session.name]


def test_the_sync_stops_at_the_first_file_that_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    local = JsonlTradeRepository(tmp_path / "signals", tmp_path / "trades")
    local.save_earnings(DAY, (AAPL,))
    local.save_position(POSITION)
    local.save_session(SESSION)
    replica = ListedReplica({}, failing=f"trades/positions/{POSITION_ID}.json")

    assert main_sync.sync(local, replica, SINCE) == 1  # type: ignore[arg-type]

    assert replica.saved == ["signals/earnings/seen=2026-11-19.jsonl"]
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert f"trades/positions/{POSITION_ID}.json" in caplog.records[0].getMessage()


def test_no_database_url_is_a_configuration_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert main_sync.main([]) == 2


def test_an_unreachable_database_warns_and_fails_for_the_next_run_to_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://evbot@db.invalid/evbot")

    assert main_sync.main([]) == 1

    (warning,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warning.levelname == "WARNING"
    assert "next run retries" in warning.getMessage()


def test_a_sync_already_running_makes_the_timer_run_do_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://evbot@db.invalid/evbot")  # never reached
    held = ScanLock(tmp_path / "data" / "locks" / "sync.lock")
    assert held.acquire()

    with caplog.at_level(logging.INFO):
        assert main_sync.main([]) == 0

    assert "another sync is running" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    held.release()


@pytest.mark.postgres
@needs_postgres
def test_the_sessions_background_copy_lands_a_saved_position_in_postgres(
    connection: Any, tmp_path: Path
) -> None:
    class KeptOpen(PostgresReplica):
        def close(self) -> None:
            pass  # the fixture's connection, rolled back after the test

    copier_box: list[ReplicaWorker] = []
    file_lock = threading.Lock()
    write_records(tmp_path)  # the history, already on disk
    local = JsonlTradeRepository(
        tmp_path / "signals",
        tmp_path / "trades",
        on_write=lambda name: copier_box[0].notify(name),
        file_lock=file_lock,
    )
    copier = ReplicaWorker(
        lambda: KeptOpen(connection),
        JsonlTradeRepository(tmp_path / "signals", tmp_path / "trades", file_lock=file_lock),
        SINCE,
        ScanLock(tmp_path / "locks" / "sync.lock"),
        flush_seconds=0.01,
        retry_max_seconds=0.05,
    )
    copier_box.append(copier)
    copier.start()

    local.save_position(replace(POSITION, position_id="AAPL-bg", entry_signal_id=""))
    copier.stop(timeout=10)

    found = rows(connection, "select position_id from positions order by 1")
    assert ("AAPL-bg",) in found and (POSITION_ID,) in found  # the new one and the history
