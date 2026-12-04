import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.domain.audit import CalendarPrint
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.scans import ScanKind, ScanRecord
from evbot.domain.sessions import SessionRecord
from evbot.domain.signals import FilterResult, Signal, SignalMetrics, Verdict
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.strategy.evaluator import MarketContext
from tests.fixtures.market import AS_OF, BACKWARDATED, EVENT, MONTHLIES, build_chain
from tests.strategy.test_evaluator import CALM, LIQUID_VOLUME, build_history, evaluator

# 20:25 UTC on Nov 9 is 15:25 in New York; 02:00 UTC on Nov 10 is still Nov 9 in New York.
STARTED = datetime(2026, 11, 9, 20, 25, tzinfo=UTC)
NY_DAY = date(2026, 11, 9)


def recommended_signal() -> Signal:
    context = MarketContext(
        EVENT, build_chain(BACKWARDATED), build_history(CALM, LIQUID_VOLUME), MONTHLIES
    )
    return evaluator().evaluate(context)


def failed_signal() -> Signal:
    event = EarningsEvent("BAK", date(2026, 11, 10), ReportTiming.UNKNOWN)
    reason = FilterResult("market_data", False, None, None, detail="no option contracts available")
    return Signal(event, AS_OF, None, (reason,), Verdict.AVOID, spread=None)


def record(kind: ScanKind = ScanKind.SCHEDULED, started: datetime = STARTED) -> ScanRecord:
    return ScanRecord(
        kind,
        started,
        started + timedelta(minutes=4),
        (recommended_signal(), failed_signal()),
        entry_deadline=started + timedelta(minutes=20),
    )


def test_round_trip_is_exact(tmp_path: Path) -> None:
    repository = JsonlTradeRepository(tmp_path)

    repository.save_scan(record())

    assert repository.scans_on(NY_DAY) == (record(),)


def test_signal_with_infinite_spread_and_no_metrics_round_trips(tmp_path: Path) -> None:
    metrics = SignalMetrics(2_000_000, 1.5, -0.01)
    wide = FilterResult("liquidity", True, None, None, detail="front_spread_pct=inf")
    signal = Signal(EVENT, AS_OF, metrics, (wide,), Verdict.AVOID, spread=None)
    scan = ScanRecord(ScanKind.PREVIEW, STARTED, STARTED, (signal,))
    repository = JsonlTradeRepository(tmp_path)

    repository.save_scan(scan)

    assert repository.scans_on(NY_DAY) == (scan,)


def test_files_are_grouped_by_new_york_day_and_named_by_kind(tmp_path: Path) -> None:
    late_evening = datetime(2026, 11, 10, 2, 0, tzinfo=UTC)
    repository = JsonlTradeRepository(tmp_path)

    repository.save_scan(record(ScanKind.TICKERS, late_evening))

    assert [p.name for p in (tmp_path / "date=2026-11-09").iterdir()] == ["tickers_210000.jsonl"]


def test_scans_on_returns_every_scan_of_the_day_in_time_order(tmp_path: Path) -> None:
    repository = JsonlTradeRepository(tmp_path)
    afternoon = record(ScanKind.SCHEDULED)
    morning = record(ScanKind.PREVIEW, STARTED - timedelta(hours=5))

    repository.save_scan(afternoon)
    repository.save_scan(morning)

    assert [scan.kind for scan in repository.scans_on(NY_DAY)] == [
        ScanKind.PREVIEW,
        ScanKind.SCHEDULED,
    ]


def test_a_day_without_scans_is_empty(tmp_path: Path) -> None:
    assert JsonlTradeRepository(tmp_path).scans_on(NY_DAY) == ()


def test_signal_lines_carry_flat_fields_for_tools(tmp_path: Path) -> None:
    repository = JsonlTradeRepository(tmp_path)

    repository.save_scan(record())

    path = next((tmp_path / "date=2026-11-09").iterdir())
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["type"] == "scan"
    signal_line = lines[1]
    assert signal_line["type"] == "signal"
    assert signal_line["symbol"] == "AAPL"
    assert signal_line["verdict"] == "recommended"
    assert signal_line["front_open_interest"] == 1000
    assert signal_line["back_days"] == 28
    assert signal_line["prices"]["debit_mid"] > 0
    assert signal_line["prices"]["front"]["quoted_at"].endswith("-05:00")


def test_rate_and_its_source_round_trip(tmp_path: Path) -> None:
    scan = ScanRecord(
        ScanKind.SCHEDULED, STARTED, STARTED, (), risk_free_rate=0.0384, rate_source="FRED DGS3MO"
    )
    repository = JsonlTradeRepository(tmp_path)

    repository.save_scan(scan)

    assert repository.scans_on(NY_DAY) == (scan,)


def test_files_written_before_the_rate_was_recorded_still_read(tmp_path: Path) -> None:
    folder = tmp_path / "date=2026-11-09"
    folder.mkdir()
    header = {
        "type": "scan",
        "kind": "scheduled",
        "started_at": STARTED.isoformat(),
        "finished_at": STARTED.isoformat(),
        "entry_deadline": None,
    }
    (folder / "scheduled_152500.jsonl").write_text(json.dumps(header) + "\n", encoding="utf-8")

    scan = JsonlTradeRepository(tmp_path).scans_on(NY_DAY)[0]

    assert (scan.risk_free_rate, scan.rate_source) == (None, None)


# Signal ids and the chain pointer


def test_a_signal_keeps_its_id_and_chain_time(tmp_path: Path) -> None:
    repo = JsonlTradeRepository(tmp_path)
    signal = replace(recommended_signal(), signal_id="sig-1", chain_as_of=AS_OF)
    scan = replace(record(), signals=(signal,))

    repo.save_scan(scan)

    (loaded,) = repo.scans_on(NY_DAY)[0].signals
    assert (loaded.signal_id, loaded.chain_as_of) == ("sig-1", AS_OF)


def test_a_signal_saved_before_ids_still_loads(tmp_path: Path) -> None:
    repo = JsonlTradeRepository(tmp_path)
    repo.save_scan(record())
    (path,) = (tmp_path / "date=2026-11-09").glob("*.jsonl")
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for line in lines[1:]:
        line.pop("signal_id", None)
        line.pop("chain_as_of", None)
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")

    signal = repo.scans_on(NY_DAY)[0].signals[0]

    assert (signal.signal_id, signal.chain_as_of) == ("", None)


# The full earnings list, calendar prints and session lines


def test_the_earnings_list_is_one_file_per_day_and_a_rewrite_replaces_it(tmp_path: Path) -> None:
    repo = JsonlTradeRepository(tmp_path)
    aapl = EarningsEvent("AAPL", date(2026, 11, 10), ReportTiming.BMO)
    msft = EarningsEvent("MSFT", date(2026, 11, 9), ReportTiming.AMC)
    repo.save_earnings(NY_DAY, (aapl,))

    repo.save_earnings(NY_DAY, (aapl, msft))

    path = tmp_path / "earnings" / "seen=2026-11-09.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows == [
        {"report_date": "2026-11-10", "symbol": "AAPL", "timing": "bmo"},
        {"report_date": "2026-11-09", "symbol": "MSFT", "timing": "amc"},
    ]


def test_calendar_prints_are_saved_per_audited_day(tmp_path: Path) -> None:
    repo = JsonlTradeRepository(tmp_path)
    spread = recommended_signal().spread
    assert spread is not None
    printed = CalendarPrint(spread, STARTED, 3, 4.45, 5.95)

    repo.save_calendar_prints(NY_DAY, (spread.underlying,), (printed,))

    path = tmp_path / "calendar_prints" / "date=2026-11-09.jsonl"
    (row,) = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert row["symbol"] == spread.underlying
    assert (row["front_expiry"], row["back_expiry"], row["strike"]) == (
        spread.front.contract.expiry.isoformat(),
        spread.back.contract.expiry.isoformat(),
        spread.strike,
    )
    assert (row["size"], row["front_price"], row["back_price"]) == (3, 4.45, 5.95)
    assert row["debit"] == pytest.approx(1.50)


def test_session_lines_are_appended(tmp_path: Path) -> None:
    repo = JsonlTradeRepository(tmp_path, tmp_path / "trades")
    first = SessionRecord(NY_DAY, STARTED, STARTED, "finished", 100000.0, 3, 1, 6, 0, 0)

    repo.save_session(first)
    repo.save_session(replace(first, status="failed", errors=2, equity=None))

    lines = (tmp_path / "trades" / "sessions.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines]
    assert [row["status"] for row in rows] == ["finished", "failed"]
    assert rows[0] == {
        "date": "2026-11-09",
        "started_at": STARTED.isoformat(),
        "finished_at": STARTED.isoformat(),
        "status": "finished",
        "equity": 100000.0,
        "scans": 3,
        "candidates": 1,
        "orders_sent": 6,
        "fills": 0,
        "errors": 0,
    }


def test_auditing_some_symbols_again_keeps_the_other_symbols_prints(tmp_path: Path) -> None:
    repo = JsonlTradeRepository(tmp_path)
    aapl = recommended_signal().spread
    assert aapl is not None
    msft = CalendarSpread(
        Leg(replace(aapl.front.contract, underlying="MSFT"), Side.SELL),
        Leg(replace(aapl.back.contract, underlying="MSFT"), Side.BUY),
    )
    repo.save_calendar_prints(
        NY_DAY,
        ("AAPL", "MSFT"),
        (CalendarPrint(aapl, STARTED, 3, 4.45, 5.95), CalendarPrint(msft, STARTED, 1, 2.0, 3.0)),
    )

    # quote-audit --symbols AAPL: AAPL's prints are replaced, MSFT's stay.
    repo.save_calendar_prints(NY_DAY, ("AAPL",), (CalendarPrint(aapl, STARTED, 2, 4.40, 5.90),))

    path = tmp_path / "calendar_prints" / "date=2026-11-09.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert sorted((row["symbol"], row["size"]) for row in rows) == [("AAPL", 2), ("MSFT", 1)]
