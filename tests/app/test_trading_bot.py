import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from evbot.app.paper_account import PaperAccount
from evbot.app.scanner import SPREAD_LOCKED, Scanner
from evbot.app.session_report import count_day
from evbot.app.trade_scheduler import TradeScheduler
from evbot.app.trading_bot import NoTradingCalendarError, SessionSettings, TradingBot
from evbot.config import DEFAULT_CONFIG_PATH, load_config
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.marks import MarkPurpose
from evbot.domain.options import OptionContract, OptionQuote, OptionRight
from evbot.domain.orders import OrderIntent
from evbot.domain.scans import ScanKind, ScanRecord
from evbot.domain.snapshots import ChainSnapshot, DataFeeds
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.domain.trades import Fill, Position
from evbot.main_live import session_settings
from evbot.ports.errors import EarningsCalendarError, MarketDataError
from evbot.strategy.risk import RiskManager
from evbot.strategy.sizing import FixedRiskSizer
from tests.fakes.ports import (
    AdvancingClock,
    DownTradingCalendar,
    FakeEarningsCalendar,
    FakeMarketData,
    FakeTradingCalendar,
    InMemorySnapshotStore,
    InMemoryTradeRepository,
)
from tests.fixtures.market import BACKWARDATED, CONTANGO, build_chain, build_history
from tests.strategy.test_evaluator import CALM, LIQUID_VOLUME, evaluator
from tests.strategy.test_fill_model import CHECK, MODEL

NY = ZoneInfo("America/New_York")
WED, THU, FRI = date(2026, 11, 18), date(2026, 11, 19), date(2026, 11, 20)
THANKSGIVING = date(2026, 11, 26)
FEEDS = DataFeeds(options="indicative", spot="iex", history="sip")
HISTORY = build_history(CALM, LIQUID_VOLUME)
THU_MORNING = datetime.combine(THU, time(9), NY)
AAPL = EarningsEvent("AAPL", FRI, ReportTiming.BMO)  # entered Thursday, exited Friday 9:45
ENTRY_ID = "AAPL-2026-11-20-open"


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), NY)


def session(day: date, close_hour: int = 16) -> tuple[date, tuple[datetime, datetime]]:
    return day, (at(day, 9, 30), at(day, close_hour))


SESSIONS = dict(
    session(day)
    for day in (
        WED,
        THU,
        FRI,
        date(2026, 11, 23),
        date(2026, 11, 25),
        date(2026, 12, 18),
        date(2027, 1, 15),
        date(2027, 2, 19),
    )
)
SETTINGS = SessionSettings(
    exit_minutes_after_open=15,
    scan_minutes_before_close=25,
    slow_scan_minutes=5,
    entry_minutes_before_close=16,
    entry_cutoff_minutes_before_close=5,
    recheck_count=2,
    recheck_gap_seconds=60,
    quote_retry_seconds=60,
    earnings_retry_minutes=60,
    earnings_refresh_minutes_before_close=30,
    calendar_retry_seconds=60,
    calendar_log_minutes=10,
)
SIZER = FixedRiskSizer(max_risk_per_trade_pct=0.02, max_contracts=10)
RISK = RiskManager(
    max_spread_cost_pct=0.35,
    max_open_positions=5,
    max_committed_pct=0.20,
    enforce_spread_cost=True,
    min_debit=0.50,
    enforce_min_debit=True,
)
SNAPSHOT = ChainSnapshot(build_chain(BACKWARDATED), 0, FEEDS)
ENTRY_FRONT = OptionContract("AAPL", FRI, 100.0, OptionRight.CALL)
ENTRY_BACK = OptionContract("AAPL", date(2026, 12, 18), 100.0, OptionRight.CALL)


def quote(contract: OptionContract, bid: float, ask: float) -> OptionQuote:
    return OptionQuote(contract, bid, ask, None, open_interest=0, volume=0)


@dataclass
class ChangingMarketData:
    """Serves one chain to the scan, then another to every later look (the re-checks)."""

    first: ChainSnapshot
    later: ChainSnapshot
    inner: FakeMarketData = field(init=False)
    served: int = 0

    def __post_init__(self) -> None:
        self.inner = FakeMarketData({"AAPL": self.first}, {"AAPL": HISTORY})

    def screen(self, symbols: Any) -> dict[str, str]:
        return {}

    def get_chain(self, symbol: str) -> ChainSnapshot:
        self.served += 1
        return self.first if self.served == 1 else self.later

    def get_history(self, symbol: str, end: date, bars: int) -> Any:
        return self.inner.get_history(symbol, end, bars)

    def get_leg_quotes(self, contracts: Any) -> Any:
        return self.inner.get_leg_quotes(contracts)

    def get_quotes(self, contracts: Any) -> Any:
        return self.inner.get_quotes(contracts)

    def get_spot(self, symbol: str) -> Any:
        return self.inner.get_spot(symbol)


@dataclass
class ScriptedQuotes:
    """Leg quotes that change at set times: each set holds from its time on; before the first,
    the chain's quotes. Every fetch is noted."""

    clock: AdvancingClock
    script: list[tuple[datetime, dict[OptionContract, OptionQuote]]]
    inner: FakeMarketData = field(
        default_factory=lambda: FakeMarketData({"AAPL": SNAPSHOT}, {"AAPL": HISTORY})
    )
    fetched: list[datetime] = field(default_factory=list)
    failing_until: datetime | None = None  # leg quotes fail before this time
    marked: list[datetime] = field(default_factory=list)  # when marks were fetched
    spots: list[datetime] = field(default_factory=list)  # when the spot was fetched

    def screen(self, symbols: Any) -> dict[str, str]:
        return {}

    def get_chain(self, symbol: str) -> ChainSnapshot:
        return self.inner.get_chain(symbol)

    def get_history(self, symbol: str, end: date, bars: int) -> Any:
        return self.inner.get_history(symbol, end, bars)

    def get_spot(self, symbol: str) -> Any:
        self.spots.append(self.clock.now())
        return self.inner.get_spot(symbol)

    def get_quotes(self, contracts: Any) -> Any:
        self.marked.append(self.clock.now())
        return self.inner.get_quotes(contracts)

    def get_leg_quotes(self, contracts: Any) -> Any:
        now = self.clock.now()
        self.fetched.append(now)
        if self.failing_until is not None and now < self.failing_until:
            raise MarketDataError("leg quotes: HTTP 503")
        current: dict[OptionContract, OptionQuote] = {}
        for moment, quotes in self.script:
            if moment <= now:
                current = quotes
        found = self.inner.get_leg_quotes([c for c in contracts if c not in current])
        return {c: current.get(c) or found[c] for c in contracts}


@dataclass
class Harness:
    bot: TradingBot
    repository: InMemoryTradeRepository
    clock: AdvancingClock


def harness(
    start: datetime = THU_MORNING,
    events: tuple[EarningsEvent, ...] = (AAPL,),
    market: Any = None,
    settings: SessionSettings = SETTINGS,
    risk: RiskManager = RISK,
    repository: InMemoryTradeRepository | None = None,
    equity: float = 100_000.0,
    clock: AdvancingClock | None = None,
    calendar: FakeTradingCalendar | None = None,
) -> Harness:
    clock = clock or AdvancingClock(start)
    calendar = calendar or FakeTradingCalendar(SESSIONS)
    market = market or FakeMarketData({"AAPL": SNAPSHOT}, {"AAPL": HISTORY})
    repository = repository if repository is not None else InMemoryTradeRepository()
    scheduler = TradeScheduler(calendar, 16, 15)
    scanner = Scanner(
        clock=clock,
        trading_calendar=calendar,
        earnings=FakeEarningsCalendar(events),
        market_data=market,
        store=InMemorySnapshotStore(),
        repository=repository,
        evaluator=evaluator(),
        scheduler=scheduler,
        history_bars=31,
        monthly_horizon_days=75,
        fallback_rate=0.045,
    )
    account = PaperAccount(market, repository, clock, MODEL, equity)
    bot = TradingBot(
        clock,
        calendar,
        scanner,
        account,
        market,
        repository,
        scheduler,
        SIZER,
        risk,
        CHECK,
        settings,
    )
    return Harness(bot, repository, clock)


def held_position(front_expiry: date = FRI, exit_at: datetime | None = None) -> Position:
    """One simulated calendar bought Wednesday at 2.00, due out Thursday at 9:45."""
    front = OptionContract("AAPL", front_expiry, 100.0, OptionRight.CALL)
    back = OptionContract("AAPL", date(2026, 12, 18), 100.0, OptionRight.CALL)
    spread = CalendarSpread(Leg(front, Side.SELL), Leg(back, Side.BUY))
    return Position(
        spread,
        Fill(2.00, 1, at(WED, 15, 45), commission=1.30),
        position_id="AAPL-2026-11-19-open",
        exit_at=exit_at or at(THU, 9, 45),
        fill_source=MODEL.fill_source,
    )


def entries(h: Harness) -> list[Position]:
    return [p for p in h.repository.all_positions() if p.entry.filled_at.date() == THU]


# A trading day


def test_a_session_scans_rechecks_and_opens_the_recommended_calendar() -> None:
    h = harness()

    h.bot.run_session()

    (position,) = h.repository.open_positions()
    assert position.symbol == "AAPL" and position.position_id == ENTRY_ID
    assert position.exit_at == at(FRI, 9, 45)
    assert position.fill_source == "sim-prior-2026-12"
    assert [s.kind for s in h.repository.scans] == [
        ScanKind.SCHEDULED,
        ScanKind.RECHECK,
        ScanKind.RECHECK,
    ]


def test_the_scan_and_the_entry_happen_at_their_times() -> None:
    h = harness()

    h.bot.run_session()

    assert h.repository.scans[0].started_at == at(THU, 15, 35)
    (position,) = entries(h)
    assert at(THU, 15, 45) <= position.entry.filled_at < at(THU, 15, 55)


def test_the_two_rechecks_are_about_a_minute_apart() -> None:
    h = harness()

    h.bot.run_session()

    first, second = (s.started_at for s in h.repository.scans[1:])
    assert second - first == timedelta(seconds=60)


def test_an_early_close_moves_every_configured_time_earlier() -> None:
    # A 13:00 close, as on 2026-12-24, with the times of config/strategy.toml.
    sessions = {**SESSIONS, THU: (at(THU, 9, 30), at(THU, 13))}
    h = harness(settings=session_settings(load_config(DEFAULT_CONFIG_PATH)))
    earnings = FlakyEarnings(h.clock)
    with_earnings(h, earnings)
    h.bot = replace(h.bot, calendar=FakeTradingCalendar(sessions))

    h.bot.run_session()

    assert earnings.asked[-1] == at(THU, 12, 30)
    assert [(s.kind, s.started_at) for s in h.repository.scans] == [
        (ScanKind.SCHEDULED, at(THU, 12, 35)),
        (ScanKind.RECHECK, at(THU, 12, 44)),
        (ScanKind.RECHECK, at(THU, 12, 45)),
    ]
    assert entries(h)[0].entry.filled_at == at(THU, 12, 45)


def test_a_holiday_does_nothing() -> None:
    h = harness(start=at(THANKSGIVING, 9))

    h.bot.run_session()

    assert h.repository.scans == [] and h.repository.positions == {}
    assert h.clock.waited == []  # read once, and believed


# An unreadable trading calendar is not a closed market


def outage(
    back_at: datetime | None, events: tuple[EarningsEvent, ...] = (), start: datetime = THU_MORNING
) -> Harness:
    """Thursday with a position due out at 9:45 and no trading calendar before back_at."""
    clock = AdvancingClock(start)
    repository = InMemoryTradeRepository()
    repository.save_position(held_position())
    return harness(
        events=events,
        market=ScriptedQuotes(clock, [(THU_MORNING, GOOD)]),
        repository=repository,
        clock=clock,
        calendar=DownTradingCalendar(SESSIONS, clock, back_at),
    )


@pytest.mark.parametrize(
    ("back_at", "exit_at"),
    [(at(THU, 9, 30), at(THU, 9, 45)), (at(THU, 10, 30), at(THU, 10, 30))],
)
def test_the_session_resumes_when_the_trading_calendar_is_back(
    back_at: datetime, exit_at: datetime
) -> None:
    h = outage(back_at)

    h.bot.run_session()

    exit_fill = closed(h).exit
    assert exit_fill is not None and exit_fill.filled_at == exit_at
    assert len(h.repository.scans) == 1  # and the rest of the day follows


def test_a_calendar_outage_is_logged_in_full_once_then_every_10_minutes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = outage(at(THU, 9, 35))

    with caplog.at_level(logging.INFO, logger="evbot.app.trading_bot"):
        h.bot.run_session()

    lines = [r for r in caplog.records if "trading calendar" in r.getMessage()]
    assert [r.levelname for r in lines] == ["ERROR"] * 4 + ["INFO"]  # 9:00, 9:10, 9:20, 9:30
    assert ["HTTP 503" in r.getMessage() for r in lines] == [True] + [False] * 4
    assert "not a trading session" not in caplog.text


def test_no_entry_when_the_trading_calendar_is_back_after_the_cutoff() -> None:
    h = outage(at(THU, 15, 56), events=(AAPL,))

    h.bot.run_session()

    assert h.repository.scans == [] and entries(h) == []


@pytest.mark.parametrize("back_at", [None, at(FRI, 0)])
def test_a_calendar_down_all_day_fails_the_session_and_never_uses_the_next_day(
    back_at: datetime | None,
) -> None:
    h = outage(back_at)

    with pytest.raises(NoTradingCalendarError):
        h.bot.run_session()

    assert h.clock.now() == at(FRI, 0) and set(h.clock.waited) == {60}
    assert len(h.repository.open_positions()) == 1


def test_an_entry_is_retried_when_the_trading_calendar_cannot_be_read() -> None:
    h = harness()
    scheduler = TradeScheduler(DownTradingCalendar(SESSIONS, h.clock, at(THU, 15, 47)), 16, 15)
    scanner = replace(h.bot.scanner, scheduler=scheduler)

    replace(h.bot, scheduler=scheduler, scanner=scanner).run_session()

    (position,) = entries(h)
    assert position.entry.filled_at == at(THU, 15, 47)


def test_no_session_runs_while_an_alpaca_paper_position_is_open(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repository = InMemoryTradeRepository()
    repository.save_position(replace(held_position(), fill_source="alpaca_paper"))
    h = harness(repository=repository)

    with caplog.at_level(logging.ERROR):
        h.bot.run_session()

    assert h.repository.scans == []
    assert h.repository.open_positions()[0].exit is None
    assert "Alpaca paper positions still open (AAPL-2026-11-19-open)" in caplog.text


# The entry fill


def test_an_entry_fills_at_once_at_the_fill_models_price() -> None:
    h = harness()

    h.bot.run_session()

    (position,) = entries(h)
    front = SNAPSHOT.chain.quote(position.spread.front.contract)
    back = SNAPSHOT.chain.quote(position.spread.back.contract)
    price = MODEL.calendar(position.spread, OrderIntent.OPEN, front, back)
    entry = position.entry
    assert (entry.net_price, entry.front_fill_price, entry.back_fill_price) == (
        price.net,
        price.front,
        price.back,
    )
    assert entry.net_price > back.mid - front.mid  # it pays part of the spread
    assert entry.commission == MODEL.commission(entry.quantity)
    assert entry.back is not None and entry.back.mid == pytest.approx(back.mid)


def test_sizing_uses_the_model_debit_not_the_mid() -> None:
    # Equity between the two: 2% of it buys one contract at the mid, none at the model price.
    probe = harness()
    probe.bot.run_session()
    (opened,) = entries(probe)
    front = SNAPSHOT.chain.quote(opened.spread.front.contract)
    back = SNAPSHOT.chain.quote(opened.spread.back.contract)
    mid, paid = back.mid - front.mid, opened.entry.net_price
    h = harness(equity=(mid + paid) / 2 * 100 / 0.02)

    h.bot.run_session()

    assert entries(h) == []


def test_a_bad_entry_quote_is_fetched_again_and_the_entry_fills_on_a_good_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = AdvancingClock(THU_MORNING)
    no_bid = {ENTRY_FRONT: quote(ENTRY_FRONT, 0, 1.0)}  # the front the entry sells
    market = ScriptedQuotes(clock, [(at(THU, 15, 30), no_bid), (at(THU, 15, 48), {})])
    h = harness(market=market, clock=clock)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    (position,) = entries(h)
    assert at(THU, 15, 48) <= position.entry.filled_at < at(THU, 15, 49)
    assert "AAPL: not opened yet: no bid on 2026-11-20 100 call, which is sold" in caplog.text


def test_an_entry_quote_still_bad_at_the_cutoff_is_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = AdvancingClock(THU_MORNING)
    market = ScriptedQuotes(clock, [(at(THU, 15, 30), {ENTRY_FRONT: quote(ENTRY_FRONT, 0, 1.0)})])
    h = harness(market=market, clock=clock)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert entries(h) == []
    assert all(moment < at(THU, 15, 55) for moment in market.fetched)
    assert "1 entry(s) not done by" in caplog.text


# Entry safety


def test_a_verdict_that_flips_in_a_recheck_is_not_traded(caplog: pytest.LogCaptureFixture) -> None:
    flipping = ChangingMarketData(SNAPSHOT, ChainSnapshot(build_chain(CONTANGO), 0, FEEDS))
    h = harness(market=flipping)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert entries(h) == []
    assert "AAPL" in caplog.text and "did not hold" in caplog.text


def test_a_symbol_already_held_is_not_opened_again() -> None:
    repository = InMemoryTradeRepository()
    repository.save_position(held_position(exit_at=at(FRI, 9, 45)))
    h = harness(repository=repository)

    h.bot.run_session()

    assert entries(h) == []


def test_a_restarted_session_does_not_open_twice() -> None:
    h = harness()
    h.bot.run_session()
    h.clock.moment = at(THU, 15, 50)  # e.g. systemd restarts the crashed session

    h.bot.run_session()

    assert len(entries(h)) == 1
    assert [s.kind for s in h.repository.scans].count(ScanKind.SCHEDULED) == 1


def test_no_entry_after_the_cutoff(caplog: pytest.LogCaptureFixture) -> None:
    slow = replace(SETTINGS, recheck_gap_seconds=660)  # the second is due at 15:55, the cutoff
    h = harness(settings=slow)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert entries(h) == []
    assert "cutoff" in caplog.text


@dataclass
class SlowScan(ChangingMarketData):
    """The first chain, so the scheduled scan, takes this many minutes to arrive."""

    clock: AdvancingClock = field(kw_only=True)
    minutes: float = field(kw_only=True)

    def get_chain(self, symbol: str) -> ChainSnapshot:
        if self.served == 0:
            self.clock.wait(self.minutes * 60)
        return super().get_chain(symbol)


def slow_scan_harness(minutes: float) -> Harness:
    clock = AdvancingClock(THU_MORNING)
    return harness(market=SlowScan(SNAPSHOT, SNAPSHOT, clock=clock, minutes=minutes), clock=clock)


SCAN_TO_ENTRY = SETTINGS.scan_minutes_before_close - SETTINGS.entry_minutes_before_close


def test_a_scan_that_overruns_the_first_recheck_delays_the_entry_and_keeps_both_rechecks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = slow_scan_harness(SCAN_TO_ENTRY + 2)

    with caplog.at_level(logging.WARNING):
        h.bot.run_session()

    scheduled, first, second = h.repository.scans
    assert first.started_at == scheduled.finished_at  # at once: its time has passed
    assert second.started_at == first.started_at + timedelta(seconds=60)
    (position,) = entries(h)
    assert second.started_at <= position.entry.filled_at < at(THU, 15, 55)
    assert f"the scan took {SCAN_TO_ENTRY + 2}.0 minutes" in caplog.text


def test_a_scan_that_ends_after_the_cutoff_enters_nothing_and_the_session_finishes() -> None:
    h = slow_scan_harness(SETTINGS.scan_minutes_before_close)

    h.bot.run_session()  # returns: no exception

    assert [s.kind for s in h.repository.scans] == [ScanKind.SCHEDULED]
    assert entries(h) == []


def test_a_scan_of_five_minutes_logs_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    h = slow_scan_harness(5)

    with caplog.at_level(logging.WARNING):
        h.bot.run_session()

    assert "the scan took" not in caplog.text


def test_an_entry_quote_that_arrives_after_the_cutoff_is_not_filled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class HangingQuotes(ScriptedQuotes):
        def get_leg_quotes(self, contracts: Any) -> Any:
            self.clock.wait(600)
            return super().get_leg_quotes(contracts)

    fresh = {
        ENTRY_FRONT: quote(ENTRY_FRONT, 1.00, 1.20),
        ENTRY_BACK: quote(ENTRY_BACK, 3.00, 3.20),
    }
    clock = AdvancingClock(THU_MORNING)
    h = harness(market=HangingQuotes(clock, [(THU_MORNING, fresh)]), clock=clock)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert entries(h) == []
    assert "AAPL: not opened: its quotes came after the entry cutoff" in caplog.text


def test_too_little_equity_for_one_contract_skips_with_a_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = harness(equity=1_000.0)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert entries(h) == []
    assert "budget" in caplog.text


def test_a_risk_rejection_skips_with_its_reason(caplog: pytest.LogCaptureFixture) -> None:
    strict = replace(RISK, max_spread_cost_pct=0.001)
    h = harness(risk=strict)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert entries(h) == []
    assert "round-trip spread cost" in caplog.text


def test_a_log_only_spread_cost_is_logged_and_the_calendar_still_opens(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_only = replace(RISK, max_spread_cost_pct=0.001, enforce_spread_cost=False)
    h = harness(risk=log_only)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    (position,) = h.repository.open_positions()
    assert "round-trip spread cost" in caplog.text and "not enforced" in caplog.text
    assert position.spread_cost is not None and position.spread_cost.share > 0.001


def test_an_opened_position_records_the_estimated_spread_cost() -> None:
    h = harness()

    h.bot.run_session()

    (position,) = h.repository.open_positions()
    spread = position.spread
    front = SNAPSHOT.chain.quote(spread.front.contract)
    back = SNAPSHOT.chain.quote(spread.back.contract)
    assert position.spread_cost is not None
    assert position.spread_cost.round_trip == pytest.approx(
        (front.ask - front.bid) + (back.ask - back.bid)
    )
    assert position.spread_cost.mid_debit == pytest.approx(back.mid - front.mid)


def test_every_risk_warning_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    log_only = replace(
        RISK,
        max_spread_cost_pct=0.001,
        enforce_spread_cost=False,
        min_debit=1_000.0,
        enforce_min_debit=False,
    )
    h = harness(risk=log_only)

    with caplog.at_level(logging.WARNING):
        h.bot.run_session()

    assert "round-trip spread cost" in caplog.text and "minimum (not enforced)" in caplog.text


def test_a_position_records_the_re_check_signal_that_led_to_it() -> None:
    h = harness()

    h.bot.run_session()

    (position,) = h.repository.open_positions()
    last_recheck = h.repository.scans[-1]
    assert last_recheck.kind is ScanKind.RECHECK
    assert position.entry_signal_id == last_recheck.signals[0].signal_id != ""


# Re-checks on the contracts the scheduled scan picked

MOVED = ChainSnapshot(replace(SNAPSHOT.chain, spot=104.0), 0, FEEDS)  # 105 is now nearest


def strikes(signals: Any) -> set[float]:
    return {s.spread.strike for s in signals if s.spread is not None}


def test_a_recheck_keeps_the_scheduled_strike_when_the_spot_moves() -> None:
    h = harness(market=ChangingMarketData(SNAPSHOT, MOVED))

    h.bot.run_session()

    scheduled, *rechecks = h.repository.scans
    assert strikes(scheduled.signals) == {100.0}
    assert [strikes(r.signals) for r in rechecks] == [{100.0}, {100.0}]
    detail = f"locked from the scheduled scan at {scheduled.started_at.isoformat()}"
    assert all(
        any(f.name == SPREAD_LOCKED and f.detail == detail for f in s.filters)
        for r in rechecks
        for s in r.signals
    )
    assert entries(h)[0].spread.strike == 100.0


@dataclass
class RepricedMarketData:
    """The scan sees first; every later look (re-checks, then the entry's leg quotes) sees
    later, where the prices have moved."""

    first: ChainSnapshot
    later: ChainSnapshot
    served: int = 0

    def screen(self, symbols: Any) -> dict[str, str]:
        return {}

    def get_chain(self, symbol: str) -> ChainSnapshot:
        self.served += 1
        return self.first if self.served == 1 else self.later

    def get_history(self, symbol: str, end: date, bars: int) -> Any:
        return HISTORY

    def get_leg_quotes(self, contracts: Any) -> Any:
        return {c: self.later.chain.quote(c) for c in contracts}

    def get_quotes(self, contracts: Any) -> Any:
        return self.get_leg_quotes(contracts)

    def get_spot(self, symbol: str) -> Any:
        return 101.0, None


def test_a_recheck_and_the_entry_use_the_fresh_prices_of_the_locked_contracts() -> None:
    # Between the scan and the re-checks the locked back leg gets 0.30 dearer.
    old = SNAPSHOT.chain.quote(ENTRY_BACK)
    dearer = replace(old, bid=old.bid + 0.30, ask=old.ask + 0.30)
    repriced = ChainSnapshot(
        replace(
            SNAPSHOT.chain,
            quotes=tuple(dearer if q.contract == ENTRY_BACK else q for q in SNAPSHOT.chain.quotes),
        ),
        0,
        FEEDS,
    )
    h = harness(market=RepricedMarketData(SNAPSHOT, repriced))

    h.bot.run_session()

    scheduled, *rechecks = h.repository.scans
    first_debit = scheduled.signals[0].prices.debit_mid  # type: ignore[union-attr]
    for record in rechecks:
        prices = record.signals[0].prices
        assert prices is not None and prices.back is not None
        assert prices.back.mid == pytest.approx(dearer.mid)
        assert prices.debit_mid == pytest.approx(first_debit + 0.30)  # type: ignore[operator]
    (position,) = entries(h)
    assert position.entry.back is not None
    assert position.entry.back.mid == pytest.approx(dearer.mid)


def test_a_restart_after_the_scan_locks_the_contracts_from_the_saved_scan() -> None:
    repository = InMemoryTradeRepository()
    first = harness(start=at(THU, 15, 35), repository=repository)
    first.bot.scanner.run(first.bot.scanner.find_reports(), ScanKind.SCHEDULED)
    restarted = harness(
        start=at(THU, 15, 40),
        repository=repository,
        market=FakeMarketData({"AAPL": MOVED}, {"AAPL": HISTORY}),
    )

    restarted.bot.run_session()

    assert entries(restarted)[0].spread.strike == 100.0


def test_a_recheck_fails_cleanly_when_a_locked_contract_has_no_quote(
    caplog: pytest.LogCaptureFixture,
) -> None:
    chain = SNAPSHOT.chain
    gone = ChainSnapshot(
        replace(chain, quotes=tuple(q for q in chain.quotes if q.contract != ENTRY_BACK)),
        0,
        FEEDS,
    )
    h = harness(market=ChangingMarketData(SNAPSHOT, gone))

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert entries(h) == []
    assert "locked contract AAPL 2026-12-18 100 call has no fresh quote" in caplog.text


def test_on_an_early_close_the_lock_comes_from_the_12_35_scan() -> None:
    sessions = {**SESSIONS, THU: (at(THU, 9, 30), at(THU, 13))}
    h = harness(market=ChangingMarketData(SNAPSHOT, MOVED))
    h.bot = replace(h.bot, calendar=FakeTradingCalendar(sessions))

    h.bot.run_session()

    scheduled, *rechecks = h.repository.scans
    assert scheduled.started_at == at(THU, 12, 35)
    lock = next(f for f in rechecks[0].signals[0].filters if f.name == SPREAD_LOCKED)
    assert lock.detail == "locked from the scheduled scan at 2026-11-19T12:35:00-05:00"
    assert entries(h)[0].spread.strike == 100.0


@dataclass
class ForgetfulRepository(InMemoryTradeRepository):
    """Loses scans, as if the scheduled scan could not be saved."""

    def save_scan(self, scan: ScanRecord) -> None:
        pass


def test_no_saved_scheduled_scan_for_a_symbol_skips_its_entry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = harness(repository=ForgetfulRepository())

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert entries(h) == []
    assert "AAPL: no saved scheduled scan" in caplog.text


# Exits

HELD_FRONT = held_position().spread.front.contract
HELD_BACK = held_position().spread.back.contract
# Front 1.00/1.20, back 3.00/3.20: the close fills at 1.88 (see test_fill_model).
GOOD = {HELD_FRONT: quote(HELD_FRONT, 1.00, 1.20), HELD_BACK: quote(HELD_BACK, 3.00, 3.20)}
# Dec 4 DOCU-like: natural 0.01 at a mid of 0.67.
DOCU = {HELD_FRONT: quote(HELD_FRONT, 1.00, 1.60), HELD_BACK: quote(HELD_BACK, 1.61, 2.33)}


def exit_harness(
    script: list[tuple[datetime, dict[OptionContract, OptionQuote]]],
    position: Position | None = None,
) -> tuple[Harness, ScriptedQuotes]:
    clock = AdvancingClock(THU_MORNING)
    market = ScriptedQuotes(clock, script)
    repository = InMemoryTradeRepository()
    repository.save_position(position or held_position())
    return harness(events=(), market=market, repository=repository, clock=clock), market


def closed(h: Harness) -> Position:
    (position,) = h.repository.all_positions()
    assert position.exit is not None
    return position


def test_a_due_position_is_closed_at_open_plus_15_at_the_models_credit() -> None:
    h, _ = exit_harness([(THU_MORNING, GOOD)])

    h.bot.run_session()

    exit_fill = closed(h).exit
    assert exit_fill is not None
    assert exit_fill.filled_at == at(THU, 9, 45)
    assert (exit_fill.net_price, exit_fill.commission) == (1.88, 1.30)


def test_a_calendar_with_no_value_left_is_closed_for_a_debit() -> None:
    deep = {HELD_FRONT: quote(HELD_FRONT, 15.00, 15.40), HELD_BACK: quote(HELD_BACK, 15.10, 15.50)}
    h, _ = exit_harness([(THU_MORNING, deep)])

    h.bot.run_session()

    exit_fill = closed(h).exit
    assert exit_fill is not None and exit_fill.net_price == -0.08  # see test_fill_model


def test_a_docu_like_quote_is_fetched_again_a_minute_later(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h, market = exit_harness([(THU_MORNING, DOCU), (at(THU, 9, 46), GOOD)])

    with caplog.at_level(logging.WARNING):
        h.bot.run_session()

    exit_fill = closed(h).exit
    assert exit_fill is not None
    assert (exit_fill.filled_at, exit_fill.net_price) == (at(THU, 9, 46), 1.88)
    assert market.fetched[:2] == [at(THU, 9, 45), at(THU, 9, 46)]
    assert "not closed yet: natural 0.01 is under 10% of the mid 0.67" in caplog.text


def rejected(h: Harness) -> list[Any]:
    return [m for m in h.repository.marks if m.purpose is MarkPurpose.EXIT_REJECTED]


def test_a_refused_exit_quote_is_saved_with_both_legs_the_spot_and_the_reason() -> None:
    h, _ = exit_harness([(THU_MORNING, DOCU), (at(THU, 9, 46), GOOD)])

    h.bot.run_session()

    (mark,) = rejected(h)
    assert mark.taken_at == at(THU, 9, 45)
    assert mark.reason == "natural 0.01 is under 10% of the mid 0.67"
    assert (mark.front.bid, mark.front.ask, mark.back.bid, mark.back.ask) == (
        1.00,
        1.60,
        1.61,
        2.33,
    )
    assert mark.front.mid == pytest.approx(1.30) and mark.spot == 101.0
    assert mark.position_id == "AAPL-2026-11-19-open"


def test_a_failed_exit_quote_fetch_is_saved_with_no_legs() -> None:
    h, market = exit_harness([(THU_MORNING, GOOD)])
    market.failing_until = at(THU, 9, 46)

    h.bot.run_session()

    (mark,) = rejected(h)
    assert (mark.front, mark.back, mark.spot) == (None, None, None)
    assert mark.reason == "no quotes: leg quotes: HTTP 503"
    assert at(THU, 9, 45) not in market.spots  # no spot asked while the quotes were failing
    assert closed(h).exit is not None  # closed on the next minute's quote


def test_exit_retries_pause_for_the_scan_and_the_entries_then_resume() -> None:
    h, market = exit_harness([(THU_MORNING, DOCU), (at(THU, 15, 50), GOOD)])

    h.bot.run_session()

    exit_fill = closed(h).exit
    assert exit_fill is not None and at(THU, 15, 50) <= exit_fill.filled_at < at(THU, 15, 55)
    assert not [m for m in market.fetched if at(THU, 15, 30) <= m < at(THU, 15, 44)]


def test_on_the_fronts_expiry_day_the_front_settles_at_intrinsic_at_close_minus_5(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The front expires today and never has an ask; the back is quoted 3.00/3.20 all day.
    position = held_position(front_expiry=THU)
    front, back = position.spread.front.contract, position.spread.back.contract
    no_ask = {front: quote(front, 0, 0), back: quote(back, 3.00, 3.20)}
    h, _ = exit_harness([(THU_MORNING, no_ask)], position)

    with caplog.at_level(logging.WARNING):
        h.bot.run_session()

    exit_fill = closed(h).exit
    # Spot 101: front 1.00. Back alone: 3.10 - 0.65 * 0.10 = 3.035, down to 3.03. Net 2.03.
    assert exit_fill is not None
    assert (exit_fill.front_fill_price, exit_fill.back_fill_price) == (1.00, 3.03)
    assert exit_fill.net_price == 2.03
    assert at(THU, 15, 54) <= exit_fill.filled_at <= at(THU, 15, 55)
    assert "closed at the front's expiry" in caplog.text


def test_with_no_good_quote_all_day_a_position_stays_open_with_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h, _ = exit_harness([(THU_MORNING, DOCU)])  # the front expires Friday

    with caplog.at_level(logging.ERROR):
        h.bot.run_session()

    assert h.repository.open_positions() != ()
    assert "no quote fit to close it today; still open" in caplog.text


def test_on_expiry_day_with_no_good_back_quote_all_day_it_stays_open_with_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    position = held_position(front_expiry=THU)
    front, back = position.spread.front.contract, position.spread.back.contract
    no_bid = {front: quote(front, 1.00, 1.20), back: quote(back, 0, 3.20)}
    h, _ = exit_harness([(THU_MORNING, no_bid)], position)

    with caplog.at_level(logging.ERROR):
        h.bot.run_session()

    assert h.repository.open_positions() != ()
    assert "the back had no good quote all day" in caplog.text


def test_a_restarted_session_does_not_close_twice() -> None:
    h, _ = exit_harness([(THU_MORNING, GOOD)])
    h.bot.run_session()
    exit_fill = closed(h).exit
    h.clock.moment = at(THU, 10)

    h.bot.run_session()

    assert closed(h).exit == exit_fill


def test_no_exit_after_close_minus_5_on_an_early_close() -> None:
    sessions = {**SESSIONS, THU: (at(THU, 9, 30), at(THU, 13))}
    h, market = exit_harness([(THU_MORNING, GOOD)])
    h.clock.moment = at(THU, 12, 56)
    h.bot = replace(h.bot, calendar=FakeTradingCalendar(sessions))

    h.bot.run_session()

    assert market.fetched == []
    assert len(h.repository.open_positions()) == 1


# The day's counts


def test_a_filled_entry_counts_one_fill_and_no_order() -> None:
    h = harness()

    h.bot.run_session()

    counts = count_day(h.repository, THU)
    assert (counts.scans, counts.candidates) == (3, 1)  # scheduled + 2 re-checks; AAPL
    assert counts.fills == 1


# Started mid-day (the switch-over day)


def test_a_session_started_at_noon_goes_straight_to_the_scan_and_the_entries() -> None:
    # An Alpaca paper position that closed this morning does not block the session.
    clock = AdvancingClock(at(THU, 12))
    market = ScriptedQuotes(clock, [])
    repository = InMemoryTradeRepository()
    closed_this_morning = replace(held_position(), fill_source="alpaca_paper").close(
        Fill(2.40, 1, at(THU, 9, 50))
    )
    repository.save_position(closed_this_morning)
    h = harness(market=market, repository=repository, clock=clock)

    h.bot.run_session()

    assert h.repository.scans[0].started_at == at(THU, 15, 35)
    assert market.fetched and min(market.fetched) >= at(THU, 15, 45)  # no exit work before
    (position,) = h.repository.open_positions()
    assert position.fill_source == "sim-prior-2026-12"
    assert at(THU, 15, 45) <= position.entry.filled_at < at(THU, 15, 55)


# Marks of every scanned spread, for Phase 9


def marks_of(h: Harness, purpose: MarkPurpose) -> list[Any]:
    return [m for m in h.repository.marks if m.purpose is purpose]


def test_after_the_entries_every_scanned_spread_is_marked() -> None:
    h = harness()

    h.bot.run_session()

    (scheduled, *_) = h.repository.scans
    (signal,) = [s for s in scheduled.signals if s.spread is not None]
    (mark,) = marks_of(h, MarkPurpose.ENTRY_MARK)
    (position,) = entries(h)
    assert mark.signal_id == signal.signal_id and mark.spread == signal.spread
    assert mark.taken_at >= position.entry.filled_at  # never ahead of a fill
    assert mark.front is not None and mark.back is not None


def test_after_the_exits_the_previous_sessions_spreads_are_marked() -> None:
    clock = AdvancingClock(THU_MORNING)
    market = ScriptedQuotes(clock, [])
    h = harness(market=market, clock=clock)
    h.bot.run_session()  # Thursday: scan, entry
    thursday_scan = h.repository.scans[0]
    friday_quotes = {
        ENTRY_FRONT: quote(ENTRY_FRONT, 1.00, 1.20),
        ENTRY_BACK: quote(ENTRY_BACK, 3.00, 3.20),
    }
    market.script.append((at(FRI, 9), friday_quotes))
    clock.moment = at(FRI, 9)

    h.bot.run_session()  # Friday: the exit, then the marks

    (mark,) = marks_of(h, MarkPurpose.EXIT_MARK)
    exit_fill = h.repository.positions[ENTRY_ID].exit
    assert exit_fill is not None and exit_fill.filled_at <= mark.taken_at < at(FRI, 9, 46)
    assert mark.signal_id == thursday_scan.signals[0].signal_id


def test_marks_that_cannot_be_fetched_never_stop_the_session(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class NoBatchQuotes(ChangingMarketData):
        def get_quotes(self, contracts: Any) -> Any:
            raise MarketDataError("leg quotes: HTTP 503")

    h = harness(market=NoBatchQuotes(SNAPSHOT, SNAPSHOT))

    with caplog.at_level(logging.WARNING):
        h.bot.run_session()

    assert len(entries(h)) == 1 and h.repository.marks == []
    assert "entry_mark marks not taken: leg quotes: HTTP 503" in caplog.text


def test_a_session_started_after_the_scan_time_takes_no_exit_marks() -> None:
    h = harness(start=at(THU, 15, 40))

    h.bot.run_session()

    assert marks_of(h, MarkPurpose.EXIT_MARK) == []


# The earnings calendar: fetched at the start, refreshed at close - 30, never fatal


@dataclass
class FlakyEarnings:
    """AAPL's report, served from a scripted moment; fails while failing(now) is true."""

    clock: AdvancingClock
    events: tuple[EarningsEvent, ...] = (AAPL,)
    failing: Any = None  # a callable of the time, or None
    later: tuple[EarningsEvent, ...] | None = None  # served from later_from on
    later_from: datetime | None = None
    asked: list[datetime] = field(default_factory=list)

    def events_on(self, days: Sequence[date]) -> tuple[EarningsEvent, ...]:
        now = self.clock.now()
        self.asked.append(now)
        if self.failing is not None and self.failing(now):
            raise EarningsCalendarError("Alpha Vantage: ReadTimeout calling https://av.test")
        late = self.later is not None and self.later_from is not None and now >= self.later_from
        events = self.later if late and self.later is not None else self.events
        return tuple(e for e in events if e.report_date in days)


def with_earnings(h: Harness, earnings: FlakyEarnings) -> Harness:
    h.bot = replace(h.bot, scanner=replace(h.bot.scanner, earnings=earnings))
    return h


def test_the_calendar_is_fetched_at_the_start_and_at_close_minus_30_only() -> None:
    h = harness()
    earnings = FlakyEarnings(h.clock)
    with_earnings(h, earnings)

    h.bot.run_session()

    assert earnings.asked == [THU_MORNING, at(THU, 15, 30)]
    assert len(entries(h)) == 1


def test_the_scan_uses_the_refreshed_list_and_saves_it() -> None:
    # At 15:30 AAPL is gone from the calendar (a moved report): no candidate, and the saved
    # list is that one.
    h = harness()
    with_earnings(h, FlakyEarnings(h.clock, later=(), later_from=at(THU, 15, 30)))

    h.bot.run_session()

    assert h.repository.scans[0].signals == ()
    assert h.repository.earnings == [(THU, ())]


def test_a_failed_refresh_keeps_the_mornings_list() -> None:
    h = harness()
    with_earnings(h, FlakyEarnings(h.clock, failing=lambda now: now >= at(THU, 15, 30)))

    h.bot.run_session()

    assert len(entries(h)) == 1
    assert h.repository.earnings == [(THU, (AAPL,))]


def test_a_failed_morning_fetch_is_retried_every_hour(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = harness()
    earnings = FlakyEarnings(h.clock, failing=lambda now: now < at(THU, 10))
    with_earnings(h, earnings)

    with caplog.at_level(logging.WARNING):
        h.bot.run_session()

    # 9:00 fails; after the 9:45 exits, 10:45 works; then the 15:30 refresh.
    assert sorted(set(earnings.asked)) == [THU_MORNING, at(THU, 10, 45), at(THU, 15, 30)]
    assert len(entries(h)) == 1
    assert "calendar at the session start failed: Alpha Vantage: ReadTimeout" in caplog.text


def test_no_calendar_all_day_means_no_scan_but_the_exits_still_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = AdvancingClock(THU_MORNING)
    repository = InMemoryTradeRepository()
    repository.save_position(held_position())
    market = ScriptedQuotes(clock, [(THU_MORNING, GOOD)])
    h = harness(market=market, repository=repository, clock=clock)
    earnings = FlakyEarnings(clock, failing=lambda now: True)
    with_earnings(h, earnings)

    with caplog.at_level(logging.ERROR):
        h.bot.run_session()  # returns: no exception, so systemd has nothing to restart

    assert h.repository.scans == [] and h.repository.earnings == []
    assert closed(h).exit is not None
    assert "no earnings calendar today: no scan and no entries" in caplog.text
    # The start, hourly retries, the refresh, the scan; at most 2 calls each, and 25 a day.
    assert len(earnings.asked) == 8 and SETTINGS.earnings_retry_minutes == 60


def test_an_unexpected_calendar_error_never_stops_the_exits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenEarnings(FlakyEarnings):
        def events_on(self, days: Sequence[date]) -> tuple[EarningsEvent, ...]:
            raise ValueError("Invalid isoformat string: '2026-12-21_old'")

    h, _ = exit_harness([(THU_MORNING, GOOD)])
    with_earnings(h, BrokenEarnings(h.clock))

    with caplog.at_level(logging.ERROR):
        h.bot.run_session()  # returns: no exception

    exit_fill = closed(h).exit
    assert exit_fill is not None and exit_fill.filled_at == at(THU, 9, 45)
    assert h.repository.scans == [] and entries(h) == []
    first = caplog.records[0]
    assert first.levelno == logging.ERROR and first.exc_info is not None
    assert "earnings calendar at the session start failed unexpectedly" in first.getMessage()


def test_a_session_restarted_after_the_scan_asks_no_calendar() -> None:
    h = harness()
    h.bot.run_session()
    earnings = FlakyEarnings(h.clock)
    with_earnings(h, earnings)
    h.clock.moment = at(THU, 15, 50)

    h.bot.run_session()

    assert earnings.asked == []
