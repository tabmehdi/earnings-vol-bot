import json
import logging
import signal as os_signal
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from evbot import commands, main_live, reports, wiring
from evbot.app.quote_audit import (
    AuditReport,
    ContractAudit,
    RecordedQuote,
    SignalAudit,
)
from evbot.app.scanner import ScanUniverse
from evbot.app.trading_bot import NoTradingCalendarError
from evbot.config import StrategyConfig, load_config
from evbot.domain.audit import CalendarPrint
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.options import OptionContract, OptionRight, OptionTrade
from evbot.domain.scans import ScanKind, ScanRecord
from evbot.domain.signals import (
    FilterResult,
    LegPrices,
    ReasonCode,
    Signal,
    SignalMetrics,
    Verdict,
)
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.ports.errors import MarketClosedError, TradingCalendarError
from evbot.scan_lock import ScanLock
from tests.fakes.ports import FixedClock
from tests.fixtures.market import AS_OF, FRONT

NEW_YORK = ZoneInfo("America/New_York")
EVENT = EarningsEvent("AAPL", FRONT, ReportTiming.BMO)
TODAY, NEXT = date(2026, 11, 19), date(2026, 11, 20)
STARTED = datetime(2026, 11, 19, 15, 25, tzinfo=NEW_YORK)
SPREAD = CalendarSpread(
    Leg(OptionContract("AAPL", date(2026, 11, 20), 100.0, OptionRight.CALL), Side.SELL),
    Leg(OptionContract("AAPL", date(2026, 12, 18), 100.0, OptionRight.CALL), Side.BUY),
)


def signal(
    verdict: Verdict = Verdict.CONSIDER, *filters: FilterResult, metrics: bool = True
) -> Signal:
    values = SignalMetrics(avg_volume_30d=2_000_000, iv30_rv30=1.5, term_slope=-0.006)
    spread = SPREAD if verdict is Verdict.RECOMMENDED else None
    return Signal(EVENT, AS_OF, values if metrics else None, filters, verdict, spread)


def record(*signals: Signal, kind: ScanKind = ScanKind.SCHEDULED) -> ScanRecord:
    return ScanRecord(
        kind,
        STARTED,
        STARTED + timedelta(minutes=4),
        signals,
        STARTED + timedelta(minutes=20),
        risk_free_rate=0.0384,
        rate_source="FRED DGS3MO",
    )


FRESHNESS = FilterResult(
    "quote_freshness", True, None, None, numbers=(("stale_quotes_dropped", 4.0),)
)
DATA_FAILURE = FilterResult("market_data", False, None, None, "AAPL: HTTP 403")


# Output formats


def test_report_shows_metrics_verdict_stale_count_and_failed_filters() -> None:
    failed = FilterResult("avg_volume", False, 1.0, 2.0)

    text = reports.format_report(record(signal(Verdict.AVOID, failed, FRESHNESS)))

    row = next(row for row in text.splitlines() if row.startswith("AAPL"))
    for expected in ("bmo", "avoid", "2,000,000", "1.50", "-0.00600", "4", "avg_volume"):
        assert expected in row


def test_report_shows_why_metrics_were_unavailable() -> None:
    reason = FilterResult("metrics", False, None, None, detail="need 31 bars, have 5")

    text = reports.format_report(record(signal(Verdict.AVOID, reason, metrics=False)))

    assert "need 31 bars" in text


def test_report_shows_a_data_failure() -> None:
    text = reports.format_report(record(signal(Verdict.AVOID, DATA_FAILURE, metrics=False)))

    assert "AAPL: HTTP 403" in text


def test_report_says_when_nothing_was_selected() -> None:
    assert "No earnings" in reports.format_report(record())


def test_universe_counts_reports_per_day_and_timing() -> None:
    universe = ScanUniverse(
        TODAY,
        NEXT,
        (
            EarningsEvent("A", TODAY, ReportTiming.AMC),
            EarningsEvent("B", TODAY, ReportTiming.AMC),
            EarningsEvent("C", TODAY, ReportTiming.BMO),
        ),
        (
            EarningsEvent("D", NEXT, ReportTiming.BMO),
            EarningsEvent("E", NEXT, ReportTiming.UNKNOWN),
        ),
    )

    lines = reports.format_universe(universe).splitlines()

    assert "2026-11-19" in lines[0] and "BMO 1, AMC 2, UNKNOWN 0" in lines[0]
    assert "2026-11-20" in lines[1] and "BMO 1, AMC 0, UNKNOWN 1" in lines[1]
    assert "Selected: 4" in lines[2]


def test_summary_counts_verdicts_requests_and_timing() -> None:
    scan = record(
        signal(Verdict.RECOMMENDED),
        signal(Verdict.CONSIDER),
        signal(Verdict.AVOID, DATA_FAILURE, metrics=False),
    )

    text = reports.format_summary(scan, alpaca_requests=700, earnings_requests=2)

    assert "\n" not in text
    for expected in (
        "scheduled",
        "3 signals",
        "1 recommended",
        "1 consider",
        "1 avoid",
        "1 data failures",
        "702 requests",
        "240.0s",
        "before entry: yes",
        "rate 3.84% (FRED DGS3MO)",
    ):
        assert expected in text


def test_parse_tickers_cleans_the_list() -> None:
    assert commands.parse_tickers(" aapl, MSFT,,nvda ") == ("AAPL", "MSFT", "NVDA")


# Commands, with the scanner stubbed out


class StubScanner:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.kinds: list[ScanKind] = []

    def find_reports(self) -> ScanUniverse:
        return ScanUniverse(TODAY, NEXT, (), ())

    def universe_for(self, tickers: tuple[str, ...]) -> ScanUniverse:
        return ScanUniverse(TODAY, NEXT, (), ())

    def run(self, universe: ScanUniverse, kind: ScanKind, limit: int | None = None) -> ScanRecord:
        if self.fail:
            raise RuntimeError("boom")
        self.kinds.append(kind)
        return record(signal(Verdict.RECOMMENDED), kind=kind)


def config_in(tmp_path: Path) -> StrategyConfig:
    config = load_config()
    storage = replace(
        config.storage,
        snapshot_dir=str(tmp_path / "snapshots"),
        signals_dir=str(tmp_path / "signals"),
        logs_dir=str(tmp_path / "logs"),
        locks_dir=str(tmp_path / "locks"),
        trades_dir=str(tmp_path / "trades"),
        earnings_calendar_dir=str(tmp_path / "earnings_calendar"),
    )
    return replace(config, storage=storage)


def run_main(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scanner: StubScanner,
    *arguments: str,
) -> None:
    monkeypatch.setattr(main_live, "load_dotenv", lambda: False)
    monkeypatch.setenv("ALPACA_API_KEY", "key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "secret")
    monkeypatch.setenv("ALPHAVANTAGE_API_KEY", "earnings-key")
    monkeypatch.setattr(main_live, "load_config", lambda: config_in(tmp_path))
    monkeypatch.setattr(main_live, "build_scanner", lambda *_: scanner)
    monkeypatch.setattr(commands, "build_scanner", lambda *_: scanner)
    main_live.main(list(arguments))


def test_preview_is_recorded_as_a_preview(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    scanner = StubScanner()

    run_main(monkeypatch, tmp_path, scanner, "preview")

    assert scanner.kinds == [ScanKind.PREVIEW]
    assert not any(line.startswith("WARNING") for line in capsys.readouterr().out.splitlines())


def test_tickers_run_warns_first_and_is_recorded_as_tickers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    scanner = StubScanner()

    run_main(monkeypatch, tmp_path, scanner, "preview", "--tickers", "AAPL,MSFT")

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("WARNING")
    assert "as if they reported next session" in lines[0]
    assert scanner.kinds == [ScanKind.TICKERS]


def test_tickers_option_with_no_symbols_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        run_main(monkeypatch, tmp_path, StubScanner(), "preview", "--tickers", " , ")

    assert "--tickers" in capsys.readouterr().err


def test_refuses_to_start_without_keys(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(main_live, "load_dotenv", lambda: False)
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)

    with pytest.raises(SystemExit):
        main_live.main(["preview"])

    assert "ALPACA_API_KEY" in capsys.readouterr().err


def test_a_subcommand_is_required() -> None:
    with pytest.raises(SystemExit):
        main_live.main([])


# The trading session


class StubBot:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.runs = 0

    def run_session(self) -> None:
        self.runs += 1
        if self.fail:
            raise RuntimeError("session boom")

    def equity(self) -> float | None:
        return 100_000.0


def run_session_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bot: StubBot) -> None:
    def build(*_: object) -> StubBot:
        return bot

    monkeypatch.setattr(main_live, "build_trading_bot", build)
    run_main(monkeypatch, tmp_path, StubScanner(), "session")


def session_log(tmp_path: Path) -> str:
    (log,) = (tmp_path / "logs").glob("session_*.log")
    return log.read_text(encoding="utf-8")


def test_session_runs_the_bot_and_logs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bot = StubBot()

    run_session_command(monkeypatch, tmp_path, bot)

    assert bot.runs == 1
    assert "session started" in session_log(tmp_path)
    assert not list((tmp_path / "locks").glob("*.lock"))


def test_the_session_log_never_shows_the_earnings_key_even_in_a_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class LoggingBot(StubBot):
        def run_session(self) -> None:
            try:
                raise ValueError("bad url https://av.test/query?apikey=earnings-key")
            except ValueError:
                logging.getLogger("evbot.app.trading_bot").exception("calendar failed")

    run_session_command(monkeypatch, tmp_path, LoggingBot())

    log = session_log(tmp_path)
    assert "Traceback" in log and "apikey=***" in log
    assert "earnings-key" not in log + capsys.readouterr().out


def test_a_crashed_session_exits_1_so_systemd_restarts_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        run_session_command(monkeypatch, tmp_path, StubBot(fail=True))

    assert exit_info.value.code == 1
    assert "session boom" in session_log(tmp_path)


def test_a_day_with_no_trading_calendar_exits_2_so_systemd_shows_it_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class NoCalendarBot(StubBot):
        def run_session(self) -> None:
            raise NoTradingCalendarError("no trading calendar all day")

    with pytest.raises(SystemExit) as exit_info:
        run_session_command(monkeypatch, tmp_path, NoCalendarBot())

    assert exit_info.value.code == 2  # 1 would restart it just after midnight
    assert "no trading calendar all day" in session_log(tmp_path)
    (line,) = session_lines(tmp_path)
    assert line["status"] == "failed"


def test_a_second_session_the_same_day_exits_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    held = ScanLock(tmp_path / "locks" / f"session_{main_live.MarketClock().now():%Y-%m-%d}.lock")
    held.acquire()
    bot = StubBot()

    run_session_command(monkeypatch, tmp_path, bot)

    assert bot.runs == 0
    assert "another session is running" in session_log(tmp_path)


# quote-audit: recorded quotes against printed trades (reads only)


def test_a_window_is_two_new_york_times() -> None:
    assert commands.parse_window("15:15-15:55") == (time(15, 15), time(15, 55))


@pytest.mark.parametrize("text", ["15:15", "15:55-15:15", "3pm-4pm", "15:15-"])
def test_a_bad_window_is_refused(text: str) -> None:
    with pytest.raises(ValueError):
        commands.parse_window(text)


def audited_report() -> AuditReport:
    front = OptionContract("BBY", date(2026, 11, 27), 97.0, OptionRight.CALL)
    back = OptionContract("BBY", date(2026, 12, 18), 97.0, OptionRight.CALL)
    spread = CalendarSpread(Leg(front, Side.SELL), Leg(back, Side.BUY))
    at = datetime(2026, 11, 23, 15, 48, 46, tzinfo=NEW_YORK)
    quote = LegPrices(5.06, 7.24, 6.15, None, at)
    back_audit = ContractAudit(
        "BBY back",
        back,
        (RecordedQuote("scheduled 15:25:05", Verdict.RECOMMENDED, quote),),
        (OptionTrade(back, at, 5.95, 3), OptionTrade(back, at, 5.85, 1)),
    )
    front_audit = ContractAudit("BBY front", front, (), None, "HTTP 403 from Alpaca")
    signal_audit = SignalAudit(
        "BBY",
        spread,
        front_audit,
        back_audit,
        (("scheduled 15:25:05", 1.80),),
        (CalendarPrint(spread, at, 3, 4.45, 5.95),),
    )
    start = datetime(2026, 11, 23, 15, 15, tzinfo=NEW_YORK)
    return AuditReport(date(2026, 11, 23), start, start + timedelta(minutes=40), (signal_audit,))


def test_the_audit_report_shows_quotes_trades_prints_and_the_width_table() -> None:
    text = reports.format_audit(audited_report())

    assert "BBY back" in text and "BBY261218C00097000" in text
    assert "bid 5.06 ask 7.24 mid 6.150 width 2.18" in text
    assert "15:48:46  5.95 x3" in text
    assert "2 trades, 4 contracts, min 5.85 max 5.95 median 5.90" in text
    assert "median - mid -0.250" in text and "inside bid/ask 2, outside 0" in text
    assert "trades unavailable: HTTP 403 from Alpaca" in text
    assert "calendar print 15:48:46 x3: debit 1.50" in text and "recorded 1.80" in text
    table = text.split("WIDTH")[-1]
    assert "BBY back" in table and "2.18" in table and "0.10" in table


def test_quote_audit_prints_the_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    asked: list[tuple[object, ...]] = []

    class StubAudit:
        def audit(self, *arguments: object, **options: object) -> AuditReport:
            asked.append((*arguments, options))
            return audited_report()

    monkeypatch.setattr(commands, "load_dotenv", lambda *_: False)
    monkeypatch.setenv("ALPACA_API_KEY", "key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "secret")
    monkeypatch.setattr(commands, "load_config", lambda: config_in(tmp_path))
    monkeypatch.setattr(commands, "build_quote_audit", lambda *_: StubAudit())

    main_live.main(["quote-audit", "--date", "2026-11-23", "--symbols", "bby,dks"])

    assert "BBY back" in capsys.readouterr().out
    (call,) = asked
    day, start, end, options = call
    assert day == date(2026, 11, 23)
    assert (start, end) == (
        datetime(2026, 11, 23, 15, 15, tzinfo=NEW_YORK),
        datetime(2026, 11, 23, 15, 55, tzinfo=NEW_YORK),
    )
    assert options == {"symbols": ("BBY", "DKS")}


# One sessions line per run, whatever happens


def session_lines(tmp_path: Path) -> list[dict[str, object]]:
    path = tmp_path / "trades" / "sessions.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_a_finished_session_writes_its_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_session_command(monkeypatch, tmp_path, StubBot())

    (line,) = session_lines(tmp_path)
    assert line["status"] == "finished"
    assert line["equity"] == 100_000.0
    assert (line["scans"], line["candidates"], line["orders_sent"], line["fills"]) == (0, 0, 0, 0)
    assert line["errors"] == 0


def test_a_crashed_session_still_writes_its_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(SystemExit):
        run_session_command(monkeypatch, tmp_path, StubBot(fail=True))

    (line,) = session_lines(tmp_path)
    assert line["status"] == "failed"
    assert line["errors"] == 1  # the logged traceback


def test_a_session_that_finds_another_running_writes_its_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    held = ScanLock(tmp_path / "locks" / f"session_{main_live.MarketClock().now():%Y-%m-%d}.lock")
    held.acquire()

    run_session_command(monkeypatch, tmp_path, StubBot())

    (line,) = session_lines(tmp_path)
    assert line["status"] == "already_running"


# The wiring


def test_the_bot_trades_the_paper_account_with_the_configured_fill_model() -> None:
    config = load_config()
    scanner = SimpleNamespace(
        market_data=None, repository=None, trading_calendar=None, scheduler=None
    )

    bot = wiring.build_trading_bot(config, FixedClock(STARTED), scanner)  # type: ignore[arg-type]

    assert bot.account.model.fill_source == "sim-prior-2026-12"
    assert bot.account.starting_equity == 100_000
    assert bot.quote_check.max_quote_age_seconds == config.market_data.max_quote_age_seconds
    assert bot.settings.quote_retry_seconds == 60


# A session stopped by systemd


class TerminatedBot(StubBot):
    def run_session(self) -> None:
        os_signal.raise_signal(os_signal.SIGTERM)  # systemctl stop, a reboot


def test_a_stopped_session_writes_its_line_and_releases_the_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    before = os_signal.getsignal(os_signal.SIGTERM)

    with pytest.raises(SystemExit) as exit_info:
        run_session_command(monkeypatch, tmp_path, TerminatedBot())

    assert exit_info.value.code == 143
    (line,) = session_lines(tmp_path)
    assert line["status"] == "failed"
    assert not list((tmp_path / "locks").glob("*.lock"))
    assert os_signal.getsignal(os_signal.SIGTERM) == before  # the handler is put back


def test_the_preview_shows_a_reason_code_as_short_text() -> None:
    screened = FilterResult(
        "market_data", False, None, None, code=ReasonCode.NO_CONTRACTS_NEAR_SPOT
    )

    text = reports.format_report(record(signal(Verdict.AVOID, screened, metrics=False)))

    assert "no contracts within strike range" in text


# The daily quote audit (run before the evening sync)


class StubCalendar:
    closed = False

    def __init__(self, *_: object) -> None:
        pass

    def open_time(self, day: date) -> datetime:
        if self.closed:
            raise MarketClosedError(f"{day} is not a session")
        return datetime.combine(day, time(9, 30), NEW_YORK)

    def close_time(self, day: date) -> datetime:
        return datetime.combine(day, time(16), NEW_YORK)

    def previous_session(self, day: date) -> date:
        return day - timedelta(days=3)  # Monday's previous session: Friday


def run_daily_audit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, calendar: type[StubCalendar]
) -> list[tuple[object, ...]]:
    asked: list[tuple[object, ...]] = []

    class StubAudit:
        def audit(self, day: date, start: datetime, end: datetime, **options: object) -> Any:
            asked.append((day, start, end, options))
            return AuditReport(day, start, end, ())

    monkeypatch.setattr(commands, "load_dotenv", lambda *_: False)
    monkeypatch.setenv("ALPACA_API_KEY", "key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "secret")
    monkeypatch.setattr(commands, "load_config", lambda: config_in(tmp_path))
    monkeypatch.setattr(commands, "AlpacaTradingCalendar", calendar)
    monkeypatch.setattr(commands, "build_quote_audit", lambda *_: StubAudit())
    main_live.main(["quote-audit", "--daily", "--date", "2026-11-23"])
    return asked


def test_the_daily_audit_runs_the_exit_and_entry_windows_on_every_spread(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monday, friday = date(2026, 11, 23), date(2026, 11, 20)

    exits, entries = run_daily_audit(monkeypatch, tmp_path, StubCalendar)

    def ny(hour: int, minute: int) -> datetime:
        return datetime.combine(monday, time(hour, minute), NEW_YORK)

    assert exits == (monday, ny(9, 40), ny(10, 0), {"scan_day": friday, "all_spreads": True})
    assert entries == (monday, ny(15, 15), ny(15, 55), {"all_spreads": True})
    out = capsys.readouterr().out
    assert "quote audit 2026-11-23 exits 09:40-10:00: 0 calendars" in out
    assert "quote audit 2026-11-23 entries 15:15-15:55: 0 calendars" in out


def test_the_daily_audit_does_nothing_on_a_day_without_a_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    class Holiday(StubCalendar):
        closed = True

    assert run_daily_audit(monkeypatch, tmp_path, Holiday) == []
    assert "2026-11-23 is not a trading session" in capsys.readouterr().out


def test_the_daily_audit_fails_when_the_trading_calendar_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    class Down(StubCalendar):
        def open_time(self, day: date) -> datetime:
            raise TradingCalendarError("HTTP 503")

    with pytest.raises(SystemExit) as exit_info:
        run_daily_audit(monkeypatch, tmp_path, Down)

    assert "could not be read: HTTP 503" in str(exit_info.value.code)  # text: exit status 1
    assert "nothing to audit" not in capsys.readouterr().out


# The earnings calendar


def test_the_calendar_shares_no_http_objects_with_alpaca_or_fred(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # An abandoned calendar download may still be using its own while the exits run.
    built: list[Any] = []

    def build(*arguments: Any) -> StubScanner:
        built.extend(arguments)
        return StubScanner()

    monkeypatch.setattr(main_live, "build_trading_bot", lambda *_: StubBot())
    monkeypatch.setenv("FRED_API_KEY", "fred-key")
    monkeypatch.setattr(main_live, "load_dotenv", lambda: False)
    monkeypatch.setenv("ALPACA_API_KEY", "key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "secret")
    monkeypatch.setattr(main_live, "load_config", lambda: config_in(tmp_path))
    monkeypatch.setattr(main_live, "build_scanner", build)

    main_live.main(["session"])

    _, _, alpaca_http, earnings, _, _, rates, _ = built
    clients = [alpaca_http, earnings._http, rates._http]
    assert len({id(c) for c in clients}) == len({id(c._session) for c in clients}) == 3


def test_a_preview_without_an_earnings_key_stops_with_a_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY", raising=False)
    monkeypatch.setattr(main_live, "load_dotenv", lambda: False)
    monkeypatch.setenv("ALPACA_API_KEY", "key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "secret")

    with pytest.raises(SystemExit) as exit_info:
        main_live.main(["preview"])

    assert exit_info.value.code == 2
    assert "ALPHAVANTAGE_API_KEY" in capsys.readouterr().err


def test_a_session_without_an_earnings_key_says_so_and_still_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY", raising=False)
    bot = StubBot()
    monkeypatch.setattr(main_live, "build_trading_bot", lambda *_: bot)
    monkeypatch.setattr(main_live, "load_dotenv", lambda: False)
    monkeypatch.setenv("ALPACA_API_KEY", "key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "secret")
    monkeypatch.setattr(main_live, "load_config", lambda: config_in(tmp_path))
    monkeypatch.setattr(main_live, "build_scanner", lambda *_: StubScanner())

    main_live.main(["session"])

    assert bot.runs == 1
    assert "no earnings calendar key (ALPHAVANTAGE_API_KEY)" in session_log(tmp_path)


# The session's background copy to the database


class StubWorker:
    def __init__(self) -> None:
        self.events: list[str] = []

    def start(self) -> None:
        self.events.append("start")

    def notify(self, name: str) -> None:
        self.events.append(f"notify {name}")

    def stop(self, timeout: float) -> None:
        self.events.append("stop")


def test_with_a_database_the_session_copies_its_writes_and_stops_the_copy_last(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = StubWorker()
    built: list[str] = []

    def build(config: object, url: str, file_lock: object) -> StubWorker:
        built.append(url)
        return stub

    monkeypatch.setattr(main_live, "build_replica_worker", build)
    monkeypatch.setenv("DATABASE_URL", "postgresql://db.test/evbot")

    run_session_command(monkeypatch, tmp_path, StubBot())

    assert built == ["postgresql://db.test/evbot"]
    assert stub.events == ["start", "notify trades/sessions.jsonl", "stop"]


def test_without_a_database_the_session_has_no_background_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def build(*_: object) -> StubWorker:
        raise AssertionError("no worker without DATABASE_URL")

    monkeypatch.setattr(main_live, "build_replica_worker", build)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    run_session_command(monkeypatch, tmp_path, StubBot())

    assert session_lines(tmp_path)[0]["status"] == "finished"
