"""record_files: every local record file, parsed, with its checksum, for the database sync."""

import hashlib
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.domain.audit import CalendarPrint
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.marks import LegMark, MarkPurpose
from evbot.domain.orders import OrderIntent, OrderStatus, OrderTicket
from evbot.domain.records import DayMarks, DayPrints, EarningsList, OrderLog, SessionLog
from evbot.domain.scans import ScanKind
from evbot.domain.sessions import SessionRecord
from evbot.domain.signals import LegPrices
from evbot.ports.errors import RepositoryError
from tests.adapters.test_jsonl_trade_repository import record, without_thresholds
from tests.adapters.test_jsonl_trades import POSITION, SPREAD, split

SINCE = date(2026, 11, 16)
DAY = date(2026, 11, 19)
BEFORE = date(2026, 11, 13)
SCHEDULED_AT = datetime(2026, 11, 19, 20, 25, 5, tzinfo=UTC)  # 15:25:05 New York
RECHECK_AT = datetime(2026, 11, 19, 20, 45, tzinfo=UTC)  # 15:45:00 New York
EVENT = EarningsEvent("AAPL", date(2026, 11, 20), ReportTiming.BMO)
TICKET = OrderTicket(
    "o-1", "AAPL-2026-11-20-open", SPREAD, OrderIntent.OPEN, 3, 2.05, OrderStatus.WORKING,
    RECHECK_AT,
)  # fmt: skip
PRINT = CalendarPrint(SPREAD, RECHECK_AT, 3, 1.05, 3.10)
SESSION = SessionRecord(
    DAY, SCHEDULED_AT, SCHEDULED_AT + timedelta(hours=1), "finished", 100000.0, 3, 1, 2, 1, 0
)


def repository(tmp_path: Path) -> JsonlTradeRepository:
    return JsonlTradeRepository(tmp_path / "signals", tmp_path / "trades")


def save_a_day(repo: JsonlTradeRepository) -> None:
    # Saved out of dependency order, to show record_files puts them in order.
    repo.save_session(SESSION)
    repo.save_calendar_prints(DAY, ("AAPL",), (PRINT,))
    repo.save_position(POSITION)
    repo.save_order(TICKET)
    repo.save_scan(record(ScanKind.RECHECK, RECHECK_AT))
    repo.save_scan(record(ScanKind.SCHEDULED, SCHEDULED_AT))
    repo.save_earnings(DAY, (EVENT,))


def test_files_come_in_the_order_their_rows_depend_on(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    save_a_day(repo)

    names = [file.name for file in repo.record_files(SINCE)]

    # "recheck_154500" sorts before "scheduled_152505" by name: scans go by their time.
    assert names == [
        "signals/earnings/seen=2026-11-19.jsonl",
        "signals/date=2026-11-19/scheduled_152505.jsonl",
        "signals/date=2026-11-19/recheck_154500.jsonl",
        "trades/orders/date=2026-11-19.jsonl",
        "trades/positions/AAPL-2026-11-20.json",
        "signals/calendar_prints/date=2026-11-19.jsonl",
        "trades/sessions.jsonl",
    ]


def test_each_file_carries_the_checksum_of_its_bytes(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    save_a_day(repo)

    for file in repo.record_files(SINCE):
        assert file.sha256 == hashlib.sha256((tmp_path / file.name).read_bytes()).hexdigest()


def test_each_file_is_parsed_into_domain_objects(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    save_a_day(repo)

    contents = [file.content for file in repo.record_files(SINCE)]

    assert contents == [
        EarningsList(DAY, (EVENT,)),
        without_thresholds(record(ScanKind.SCHEDULED, SCHEDULED_AT)),
        without_thresholds(record(ScanKind.RECHECK, RECHECK_AT)),
        OrderLog(DAY, (TICKET,)),
        POSITION,
        DayPrints(DAY, (PRINT,)),
        SessionLog((SESSION,)),
    ]


def test_dated_files_and_session_lines_before_since_are_left_out(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    earlier = datetime(2026, 11, 13, 20, 25, tzinfo=UTC)
    repo.save_earnings(BEFORE, (EVENT,))
    repo.save_scan(record(ScanKind.SCHEDULED, earlier))
    repo.save_order(replace(TICKET, submitted_at=earlier))
    repo.save_calendar_prints(BEFORE, ("AAPL",), (replace(PRINT, traded_at=earlier),))
    repo.save_session(replace(SESSION, day=BEFORE, started_at=earlier, finished_at=earlier))
    repo.save_session(SESSION)
    repo.save_position(POSITION)  # positions have no day: always synced

    files = list(repo.record_files(SINCE))

    assert [file.name for file in files] == [
        "trades/positions/AAPL-2026-11-20.json",
        "trades/sessions.jsonl",
    ]
    assert files[1].content == SessionLog((SESSION,))


def test_a_scan_before_since_comes_when_a_position_points_to_one_of_its_signals(
    tmp_path: Path,
) -> None:
    repo = repository(tmp_path)
    signal_id = "5c4b3a29-1807-4f6e-8d5c-4b3a29180706"
    scheduled = record(ScanKind.SCHEDULED, datetime(2026, 11, 13, 20, 25, tzinfo=UTC))
    recheck = record(ScanKind.RECHECK, datetime(2026, 11, 13, 20, 45, tzinfo=UTC))
    held = replace(recheck.signals[0], signal_id=signal_id)
    repo.save_scan(scheduled)  # no position points to its signals: left out
    repo.save_scan(replace(recheck, signals=(held, *recheck.signals[1:])))
    repo.save_position(replace(POSITION, entry_signal_id=signal_id))

    names = [file.name for file in repo.record_files(SINCE)]

    assert names == [
        "signals/date=2026-11-13/recheck_154500.jsonl",
        "trades/positions/AAPL-2026-11-20.json",
    ]


def test_a_split_position_keeps_its_id_in_the_content(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    closing, _ = split(POSITION)
    repo.save_position(closing)

    (file,) = repo.record_files(SINCE)

    assert file.name == "trades/positions/AAPL-2026-11-20_3-1.json"
    assert file.content == closing  # id "AAPL-2026-11-20:3-1", the ':' the file name can't hold


def test_no_local_records_means_no_files(tmp_path: Path) -> None:
    assert list(repository(tmp_path).record_files(SINCE)) == []


def test_an_unreadable_file_names_itself(tmp_path: Path) -> None:
    folder = tmp_path / "trades" / "orders"
    folder.mkdir(parents=True)
    (folder / "date=2026-11-19.jsonl").write_text('{"order_id": "o-1"\n', encoding="utf-8")

    with pytest.raises(RepositoryError, match=r"trades/orders/date=2026-11-19\.jsonl"):
        list(repository(tmp_path).record_files(SINCE))


def test_marks_are_logged_by_new_york_day_and_come_after_the_prints(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    late = datetime(2026, 11, 20, 0, 30, tzinfo=UTC)  # 19:30 on the 19th in New York
    exit_mark = LegMark(
        datetime(2026, 11, 20, 14, 46, tzinfo=UTC),
        MarkPurpose.EXIT_MARK,
        SPREAD,
        LegPrices(1.00, 1.10, 1.05, None, None),
        None,
        signal_id="sig-1",
    )
    refused = LegMark(late, MarkPurpose.EXIT_REJECTED, SPREAD, None, None, 101.0, "no quotes")

    repo.save_marks((refused, exit_mark))
    repo.save_calendar_prints(DAY, ("AAPL",), (PRINT,))

    files = list(repo.record_files(SINCE))
    assert [file.name for file in files] == [
        "signals/calendar_prints/date=2026-11-19.jsonl",
        "trades/marks/date=2026-11-19.jsonl",
        "trades/marks/date=2026-11-20.jsonl",
    ]
    assert [file.content for file in files[1:]] == [
        DayMarks(date(2026, 11, 19), (refused,)),
        DayMarks(date(2026, 11, 20), (exit_mark,)),
    ]


# Every write is reported, so the session's background sync knows what to copy


def test_every_write_reports_the_sync_name_of_its_file(tmp_path: Path) -> None:
    written: list[str] = []
    repo = JsonlTradeRepository(tmp_path / "signals", tmp_path / "trades", on_write=written.append)

    save_a_day(repo)
    repo.save_marks((LegMark(SCHEDULED_AT, MarkPurpose.ENTRY_MARK, SPREAD, None, None),))

    assert written == [
        "trades/sessions.jsonl",
        "signals/calendar_prints/date=2026-11-19.jsonl",
        "trades/positions/AAPL-2026-11-20.json",
        "trades/orders/date=2026-11-19.jsonl",
        "signals/date=2026-11-19/recheck_154500.jsonl",
        "signals/date=2026-11-19/scheduled_152505.jsonl",
        "signals/earnings/seen=2026-11-19.jsonl",
        "trades/marks/date=2026-11-19.jsonl",
    ]
    assert {file.name for file in repo.record_files(SINCE)} == set(written)


def test_a_write_that_fails_reports_nothing(tmp_path: Path) -> None:
    written: list[str] = []
    trades = tmp_path / "trades"
    trades.mkdir()
    (trades / "sessions.jsonl").mkdir()  # a folder where the file should be: the write fails
    repo = JsonlTradeRepository(tmp_path / "signals", trades, on_write=written.append)

    with pytest.raises(RepositoryError):
        repo.save_session(SESSION)

    assert written == []


def test_only_the_named_files_are_read_still_in_dependency_order(tmp_path: Path) -> None:
    repo = repository(tmp_path)
    save_a_day(repo)
    broken = tmp_path / "trades" / "marks" / "date=2026-11-19.jsonl"
    broken.parent.mkdir(parents=True)
    broken.write_text("not json", encoding="utf-8")  # never read: not named
    names = {
        "trades/positions/AAPL-2026-11-20.json",
        "signals/date=2026-11-19/scheduled_152505.jsonl",
    }

    files = list(repo.record_files(SINCE, names))

    assert [file.name for file in files] == [
        "signals/date=2026-11-19/scheduled_152505.jsonl",
        "trades/positions/AAPL-2026-11-20.json",
    ]
