import logging
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from evbot.app.execution import ExecutionService
from evbot.app.market_snapshot import MarketSnapshots
from evbot.app.scanner import SPREAD_LOCKED, Scanner
from evbot.app.session_report import count_day
from evbot.app.trade_scheduler import TradeScheduler
from evbot.app.trading_bot import SessionSettings, TradingBot
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.options import OptionContract, OptionQuote, OptionRight
from evbot.domain.orders import OrderIntent, OrderStatus, OrderTicket, SpreadLeg
from evbot.domain.scans import ScanKind, ScanRecord
from evbot.domain.snapshots import ChainSnapshot, DataFeeds
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.domain.trades import Fill, Position
from evbot.ports.errors import BrokerError
from evbot.strategy.pricing import ExitQuoteCheck, MidWalkPolicy
from evbot.strategy.risk import RiskManager
from evbot.strategy.sizing import FixedRiskSizer
from tests.fakes.broker import FakeBroker
from tests.fakes.ports import (
    AdvancingClock,
    FakeEarningsCalendar,
    FakeMarketData,
    FakeTradingCalendar,
    InMemorySnapshotStore,
    InMemoryTradeRepository,
)
from tests.fixtures.market import (
    BACKWARDATED,
    CONTANGO,
    SAME_DAY,
    build_chain,
    build_history,
)
from tests.strategy.test_evaluator import CALM, LIQUID_VOLUME, evaluator

NY = ZoneInfo("America/New_York")
WED, THU, FRI = date(2026, 11, 18), date(2026, 11, 19), date(2026, 11, 20)
THANKSGIVING = date(2026, 11, 26)
FEEDS = DataFeeds(options="indicative", spot="iex", history="sip")
HISTORY = build_history(CALM, LIQUID_VOLUME)
THU_MORNING = datetime.combine(THU, time(9), NY)
AAPL = EarningsEvent("AAPL", FRI, ReportTiming.BMO)  # entered Thursday, exited Friday 9:45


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
    scan_minutes_before_close=35,
    entry_minutes_before_close=15,
    entry_cutoff_minutes_before_close=5,
    recheck_count=2,
    recheck_gap_seconds=60,
    max_exit_walks=3,
    exit_natural_at=time(10, 0),
    exit_hard_stop=time(11, 0),
    natural_retry_seconds=180,
    max_exit_walks_per_session=30,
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


@dataclass
class Harness:
    bot: TradingBot
    broker: FakeBroker
    repository: InMemoryTradeRepository
    clock: AdvancingClock


def harness(
    start: datetime = THU_MORNING,
    events: tuple[EarningsEvent, ...] = (AAPL,),
    market: Any = None,
    settings: SessionSettings = SETTINGS,
    risk: RiskManager = RISK,
    repository: InMemoryTradeRepository | None = None,
    **broker_options: Any,
) -> Harness:
    clock = AdvancingClock(start)
    calendar = FakeTradingCalendar(SESSIONS)
    market = market or FakeMarketData({"AAPL": SNAPSHOT}, {"AAPL": HISTORY})
    repository = repository if repository is not None else InMemoryTradeRepository()
    broker = FakeBroker(clock, **broker_options)
    for position in repository.open_positions():  # the broker holds what the records say
        if not position.long_back_only:
            broker.held[position.spread.front.contract] -= position.entry.quantity
        broker.held[position.spread.back.contract] += position.entry.quantity
    scheduler = TradeScheduler(calendar, 15, 15)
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
    pricing = MidWalkPolicy(steps=5, step_seconds=20, entry_cap_fraction=0.5)
    execution = ExecutionService(
        broker,
        market,
        pricing,
        repository,
        clock,
        0.05,
        5,
        2.5,
        MarketSnapshots(FakeMarketData({"AAPL": SNAPSHOT}, {"AAPL": HISTORY}), clock, 6.0),
        ExitQuoteCheck(bad_quote_ratio=0.10, quote_jump=0.30),
        5.0,
        0.50,
    )
    bot = TradingBot(
        clock,
        calendar,
        scanner,
        execution,
        broker,
        market,
        repository,
        scheduler,
        SIZER,
        risk,
        settings,
    )
    return Harness(bot, broker, repository, clock)


def held_position(front_expiry: date = FRI, exit_at: datetime | None = None) -> Position:
    front = OptionContract("AAPL", front_expiry, 100.0, OptionRight.CALL)
    back = OptionContract("AAPL", date(2026, 12, 18), 100.0, OptionRight.CALL)
    spread = CalendarSpread(Leg(front, Side.SELL), Leg(back, Side.BUY))
    return Position(
        spread,
        Fill(2.00, 1, at(WED, 15, 45)),
        position_id="AAPL-2026-11-19-open",
        exit_at=exit_at or at(THU, 9, 45),
    )


def opens(h: Harness) -> list[OrderTicket]:
    return [t for t in h.broker.submitted if t.intent is OrderIntent.OPEN]


def closes(h: Harness) -> list[OrderTicket]:
    return [t for t in h.broker.submitted if t.intent is OrderIntent.CLOSE]


# A trading day


def test_a_session_scans_rechecks_and_opens_the_recommended_calendar() -> None:
    h = harness()

    h.bot.run_session()

    (position,) = h.repository.open_positions()
    assert position.symbol == "AAPL"
    assert position.exit_at == at(FRI, 9, 45)
    assert [s.kind for s in h.repository.scans] == [
        ScanKind.SCHEDULED,
        ScanKind.RECHECK,
        ScanKind.RECHECK,
    ]


def test_the_scan_and_the_orders_happen_at_their_times() -> None:
    h = harness()

    h.bot.run_session()

    assert h.repository.scans[0].started_at == at(THU, 15, 25)
    (order,) = opens(h)
    assert at(THU, 15, 45) <= order.submitted_at < at(THU, 15, 55)


def test_the_two_rechecks_are_about_a_minute_apart() -> None:
    h = harness()

    h.bot.run_session()

    first, second = (s.started_at for s in h.repository.scans[1:])
    assert second - first == timedelta(seconds=60)


def test_an_early_close_moves_every_time_earlier() -> None:
    sessions = {**SESSIONS, THU: (at(THU, 9, 30), at(THU, 13))}
    h = harness()
    h.bot = replace(h.bot, calendar=FakeTradingCalendar(sessions))

    h.bot.run_session()

    assert h.repository.scans[0].started_at == at(THU, 12, 25)
    assert opens(h)[0].submitted_at < at(THU, 12, 55)


def test_a_holiday_does_nothing() -> None:
    h = harness(start=at(THANKSGIVING, 9))

    h.bot.run_session()

    assert h.repository.scans == []
    assert h.broker.submitted == []


# Entry safety


def test_a_verdict_that_flips_in_a_recheck_is_not_traded(caplog: pytest.LogCaptureFixture) -> None:
    flipping = ChangingMarketData(SNAPSHOT, ChainSnapshot(build_chain(CONTANGO), 0, FEEDS))
    h = harness(market=flipping)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert opens(h) == []
    assert "AAPL" in caplog.text and "did not hold" in caplog.text


def test_a_symbol_already_held_is_not_opened_again() -> None:
    repository = InMemoryTradeRepository()
    repository.save_position(held_position(exit_at=at(FRI, 9, 45)))
    h = harness(repository=repository)

    h.bot.run_session()

    assert opens(h) == []


def test_a_restarted_session_does_not_open_twice() -> None:
    h = harness()
    h.bot.run_session()
    h.clock.moment = at(THU, 15, 50)  # e.g. systemd restarts the crashed session

    h.bot.run_session()

    assert len(opens(h)) == 1
    assert [s.kind for s in h.repository.scans].count(ScanKind.SCHEDULED) == 1


def test_no_order_after_the_cutoff(caplog: pytest.LogCaptureFixture) -> None:
    slow = replace(SETTINGS, recheck_gap_seconds=600)  # re-checks end at 15:55, the cutoff
    h = harness(settings=slow)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert opens(h) == []
    assert "cutoff" in caplog.text


def test_too_little_equity_for_one_contract_skips_with_a_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = harness(equity=1_000.0)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert opens(h) == []
    assert "budget" in caplog.text


def test_a_risk_rejection_skips_with_its_reason(caplog: pytest.LogCaptureFixture) -> None:
    strict = replace(RISK, max_spread_cost_pct=0.001)
    h = harness(risk=strict)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert opens(h) == []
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
    assert opens(h)[0].spread.strike == 100.0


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


def test_a_recheck_and_the_entry_use_the_fresh_prices_of_the_locked_contracts() -> None:
    # Between the scan and the re-checks the locked back leg gets 0.30 dearer.
    locked_back = OptionContract("AAPL", date(2026, 12, 18), 100.0, OptionRight.CALL)
    old = SNAPSHOT.chain.quote(locked_back)
    dearer = replace(old, bid=old.bid + 0.30, ask=old.ask + 0.30)
    repriced = ChainSnapshot(
        replace(
            SNAPSHOT.chain,
            quotes=tuple(dearer if q.contract == locked_back else q for q in SNAPSHOT.chain.quotes),
        ),
        0,
        FEEDS,
    )
    h = harness(market=RepricedMarketData(SNAPSHOT, repriced), fill_on_check=None)

    h.bot.run_session()

    scheduled, *rechecks = h.repository.scans
    first_debit = scheduled.signals[0].prices.debit_mid  # type: ignore[union-attr]
    for record in rechecks:
        prices = record.signals[0].prices
        assert prices is not None and prices.back is not None
        assert prices.back.mid == pytest.approx(dearer.mid)
        assert prices.debit_mid == pytest.approx(first_debit + 0.30)  # type: ignore[operator]
    entry = next(o for o in h.repository.orders if o.priced_from is not None)
    assert entry.priced_from is not None and entry.priced_from.back is not None
    assert entry.priced_from.back.mid == pytest.approx(dearer.mid)
    front_mid = repriced.chain.quote(entry.spread.front.contract).mid
    assert entry.limit_price == pytest.approx(dearer.mid - front_mid, abs=0.01)


def test_a_restart_after_the_scan_locks_the_contracts_from_the_saved_scan() -> None:
    repository = InMemoryTradeRepository()
    first = harness(start=at(THU, 15, 25), repository=repository)
    first.bot.scanner.run(first.bot.scanner.find_reports(), ScanKind.SCHEDULED)
    restarted = harness(
        start=at(THU, 15, 40),
        repository=repository,
        market=FakeMarketData({"AAPL": MOVED}, {"AAPL": HISTORY}),
    )

    restarted.bot.run_session()

    assert opens(restarted)[0].spread.strike == 100.0


def test_a_recheck_fails_cleanly_when_a_locked_contract_has_no_quote(
    caplog: pytest.LogCaptureFixture,
) -> None:
    locked_back = OptionContract("AAPL", date(2026, 12, 18), 100.0, OptionRight.CALL)
    chain = SNAPSHOT.chain
    gone = ChainSnapshot(
        replace(chain, quotes=tuple(q for q in chain.quotes if q.contract != locked_back)),
        0,
        FEEDS,
    )
    h = harness(market=ChangingMarketData(SNAPSHOT, gone))

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert opens(h) == []
    assert "locked contract AAPL 2026-12-18 100 call has no fresh quote" in caplog.text


def test_on_an_early_close_the_lock_comes_from_the_12_25_scan() -> None:
    sessions = {**SESSIONS, THU: (at(THU, 9, 30), at(THU, 13))}
    h = harness(market=ChangingMarketData(SNAPSHOT, MOVED))
    h.bot = replace(h.bot, calendar=FakeTradingCalendar(sessions))

    h.bot.run_session()

    scheduled, *rechecks = h.repository.scans
    assert scheduled.started_at == at(THU, 12, 25)
    lock = next(f for f in rechecks[0].signals[0].filters if f.name == SPREAD_LOCKED)
    assert lock.detail == "locked from the scheduled scan at 2026-11-19T12:25:00-05:00"
    assert opens(h)[0].spread.strike == 100.0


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

    assert opens(h) == []
    assert "AAPL: no saved scheduled scan" in caplog.text


# The minimum debit at the natural attempt


@dataclass
class CheapeningMarketData:
    """From the cheap_from-th leg-quote fetch on, the front trades 0.20 under the back."""

    inner: FakeMarketData
    cheap_from: int
    fetches: int = 0

    def screen(self, symbols: Any) -> dict[str, str]:
        return {}

    def get_chain(self, symbol: str) -> ChainSnapshot:
        return self.inner.get_chain(symbol)

    def get_history(self, symbol: str, end: date, bars: int) -> Any:
        return self.inner.get_history(symbol, end, bars)

    def get_leg_quotes(self, contracts: Any) -> Any:
        self.fetches += 1
        quotes = self.inner.get_leg_quotes(contracts)
        if self.fetches < self.cheap_from:
            return quotes
        front, back = contracts
        b = quotes[back]
        return {front: replace(quotes[front], bid=b.bid - 0.20, ask=b.ask - 0.20), back: b}


def test_a_natural_attempt_below_the_minimum_debit_is_not_sent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Fetch 1 sizes the trade, 2-6 walk it; at fetch 7 (the natural's re-check) the mid
    # debit is 0.20.
    market = CheapeningMarketData(FakeMarketData({"AAPL": SNAPSHOT}, {"AAPL": HISTORY}), 7)
    h = harness(market=market, fill_on_check=None)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert [t.client_order_id for t in opens(h)] == [BASE_ID]
    assert "below the 0.50 minimum" in caplog.text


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


# The final entry attempt at the natural price

BASE_ID = "AAPL-2026-11-20-open"
POLICY = MidWalkPolicy(5, 20, 0.5)


def entry_prices() -> tuple[float, float]:
    """(mid debit, natural debit) of the calendar the session picks for AAPL."""
    probe = harness(fill_on_check=None)
    probe.bot.run_session()
    spread = opens(probe)[0].spread
    front = SNAPSHOT.chain.quote(spread.front.contract)
    back = SNAPSHOT.chain.quote(spread.back.contract)
    return back.mid - front.mid, POLICY.natural(OrderIntent.OPEN, front, back)


@dataclass
class WideningMarketData:
    """Leg quotes widen by a dollar on each side from the widen_from-th leg-quote fetch on."""

    inner: FakeMarketData
    widen_from: int
    fetches: int = 0

    def screen(self, symbols: Any) -> dict[str, str]:
        return {}

    def get_chain(self, symbol: str) -> ChainSnapshot:
        return self.inner.get_chain(symbol)

    def get_history(self, symbol: str, end: date, bars: int) -> Any:
        return self.inner.get_history(symbol, end, bars)

    def get_leg_quotes(self, contracts: Any) -> Any:
        self.fetches += 1
        quotes = self.inner.get_leg_quotes(contracts)
        if self.fetches < self.widen_from:
            return quotes
        return {c: replace(q, bid=max(q.bid - 1, 0), ask=q.ask + 1) for c, q in quotes.items()}


def test_an_unfilled_walk_ends_with_one_attempt_at_the_natural() -> None:
    _, natural = entry_prices()
    h = harness(fill_on_check=None)

    h.bot.run_session()

    assert [t.client_order_id for t in opens(h)] == [BASE_ID, f"{BASE_ID}-nat"]
    assert opens(h)[1].limit_price == natural


def test_a_fill_at_the_natural_is_saved_under_the_entry_id() -> None:
    _, natural = entry_prices()
    h = harness(fill_at_or_above=natural)  # the walk's cap stays below the natural

    h.bot.run_session()

    (position,) = h.repository.open_positions()
    assert position.position_id == BASE_ID
    assert position.entry.net_price == natural


def test_a_restart_after_a_natural_fill_does_not_open_again() -> None:
    _, natural = entry_prices()
    h = harness(fill_at_or_above=natural)
    h.bot.run_session()
    h.clock.moment = at(THU, 15, 50)

    h.bot.run_session()

    assert len(opens(h)) == 2  # the walk's order and the natural one, never more
    assert len(h.repository.open_positions()) == 1


def test_a_natural_that_breaches_the_spread_cost_cap_is_not_sent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Fetch 1 sizes the trade and fetches 2-6 walk it; from fetch 7 (the natural's re-check)
    # each leg is two dollars wide.
    market = WideningMarketData(FakeMarketData({"AAPL": SNAPSHOT}, {"AAPL": HISTORY}), 7)
    h = harness(market=market, fill_on_check=None)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert [t.client_order_id for t in opens(h)] == [BASE_ID]
    assert "round-trip spread cost" in caplog.text


def test_the_natural_order_is_sent_at_the_price_the_risk_check_approved() -> None:
    # Fetch 7 is the re-check that approves the natural; from fetch 8 (the order's own) each
    # leg is a dollar wider on each side, so the natural there is higher.
    _, approved = entry_prices()
    market = WideningMarketData(FakeMarketData({"AAPL": SNAPSHOT}, {"AAPL": HISTORY}), 8)
    h = harness(market=market, fill_on_check=None)

    h.bot.run_session()

    assert [t.client_order_id for t in opens(h)] == [BASE_ID, f"{BASE_ID}-nat"]
    assert opens(h)[1].limit_price == approved


def test_a_natural_that_sizes_to_zero_contracts_is_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Equity between the two: 2% of it buys one contract at the mid, none at the natural.
    mid, natural = entry_prices()
    equity = (mid + natural) / 2 * 100 / 0.02
    h = harness(fill_on_check=None, equity=equity)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert [t.client_order_id for t in opens(h)] == [BASE_ID]
    assert "natural" in caplog.text and "budget" in caplog.text


def test_no_natural_attempt_after_the_cutoff(caplog: pytest.LogCaptureFixture) -> None:
    # Entry at close - 15, re-checks until close - 14, cutoff at close - 13: the walk runs
    # into the cutoff and nothing is left for the natural attempt.
    settings = replace(SETTINGS, entry_cutoff_minutes_before_close=13)
    h = harness(settings=settings, fill_on_check=None)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert [t.client_order_id for t in opens(h)] == [BASE_ID]
    assert "cutoff" in caplog.text


# Exits


def due_position_harness(front_expiry: date = FRI, **broker_options: Any) -> Harness:
    repository = InMemoryTradeRepository()
    repository.save_position(held_position(front_expiry))
    return harness(events=(), repository=repository, **broker_options)


def test_a_due_position_is_closed_at_open_plus_15() -> None:
    h = due_position_harness()

    h.bot.run_session()

    assert h.repository.open_positions() == ()
    (order,) = closes(h)
    assert order.submitted_at == at(THU, 9, 45)


def test_a_failed_exit_walk_is_followed_at_once_by_the_next() -> None:
    h = due_position_harness(fill_on_check=None)

    h.bot.run_session()

    starts = [t.submitted_at for t in closes(h)]
    # The 9:45 walk takes five 20 s steps; the next one starts as it ends, not 15 min later.
    assert starts[:2] == [at(THU, 9, 45), at(THU, 9, 45) + timedelta(seconds=100)]
    assert len({t.client_order_id for t in closes(h)}) == len(starts)
    (still_open,) = h.repository.open_positions()
    assert not still_open.exit_failed  # its front leg expires Friday: more chances


def natural_close(position: Position) -> float:
    front = SNAPSHOT.chain.quote(position.spread.front.contract)
    back = SNAPSHOT.chain.quote(position.spread.back.contract)
    return MidWalkPolicy(5, 20, 0.5).natural(OrderIntent.CLOSE, front, back)


def test_the_third_exit_walk_prices_at_the_natural() -> None:
    h = due_position_harness(fill_on_check=None)

    h.bot.run_session()

    first, second, third = closes(h)[:3]
    natural = natural_close(held_position())
    assert first.limit_price > natural and second.limit_price > natural  # walks from the mid
    assert third.limit_price == natural


def test_from_ten_every_exit_walk_prices_at_the_natural() -> None:
    h = due_position_harness(fill_on_check=None)
    h.bot = replace(h.bot, settings=replace(SETTINGS, max_exit_walks=99))

    h.bot.run_session()

    natural = natural_close(held_position())
    before = [t for t in closes(h) if t.submitted_at < at(THU, 10)]
    after = [t for t in closes(h) if t.submitted_at >= at(THU, 10)]
    assert before and all(t.limit_price > natural for t in before)
    assert after and all(t.limit_price == natural for t in after)


# Dec 4 DOCU-like (synthetic): natural 1.61 - 1.60 = 0.01 at a mid of 0.67.
def docu_like_market() -> FakeMarketData:
    spread = held_position().spread
    front, back = spread.front.contract, spread.back.contract
    return FakeMarketData(
        {"AAPL": SNAPSHOT},
        {"AAPL": HISTORY},
        leg_quotes={
            front: OptionQuote(front, 1.00, 1.60, None, 0, 0),
            back: OptionQuote(back, 1.61, 2.33, None, 0, 0),
        },
    )


def test_the_exit_loop_stops_at_the_hard_stop_and_leaves_the_position_open(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = due_position_harness(fill_on_check=None)

    h.bot.run_session()  # the default cap of 30 walks lasts past 11:00

    assert closes(h) and all(t.submitted_at < at(THU, 11) for t in closes(h))
    assert all(order.is_done for order in h.broker.orders.values())  # the last one cancelled
    (still_open,) = h.repository.open_positions()
    assert not still_open.exit_failed  # due again next session
    (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "hard stop" in error.getMessage() and "check by hand" in error.getMessage()


def test_a_capped_position_does_not_spin_the_loop_while_another_keeps_walking() -> None:
    # The first position's third walk steps from 9:48:20 to 9:50 and caps it, with its next
    # start due at 9:48:40, already past. The second, due at 9:47, walks at the natural from
    # 9:50 and waits 180 s for its next walk: the loop must wait for that, not spin on the
    # capped position's past start time.
    repository = InMemoryTradeRepository()
    repository.save_position(held_position())
    late = replace(held_position(exit_at=at(THU, 9, 47)), position_id="AAPL-2026-11-19-late")
    repository.save_position(late)
    h = harness(events=(), repository=repository, fill_on_check=None)
    settings = replace(
        SETTINGS, max_exit_walks=99, exit_natural_at=time(9, 50), max_exit_walks_per_session=3
    )
    h.bot = replace(h.bot, settings=settings)

    h.bot.run_session()

    late_walks = {t.client_order_id for t in closes(h) if "late" in t.client_order_id}
    assert len({cid.split("-r")[0] for cid in late_walks}) == 3


def test_bad_quotes_until_the_hard_stop_send_nothing_and_stop_there(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repository = InMemoryTradeRepository()
    repository.save_position(held_position())
    h = harness(events=(), repository=repository, market=docu_like_market(), fill_on_check=None)

    h.bot.run_session()

    assert closes(h) == []  # no natural sent "whatever the quote" after 11:00 any more
    assert "hard stop" in caplog.text and "check by hand" in caplog.text


def test_exits_stop_for_the_session_after_the_walk_cap(caplog: pytest.LogCaptureFixture) -> None:
    h = due_position_harness(fill_on_check=None)
    h.bot = replace(h.bot, settings=replace(SETTINGS, max_exit_walks_per_session=3))

    h.bot.run_session()

    walks = {t.client_order_id.split("-r")[0] for t in closes(h)}
    assert len(walks) == 3
    assert all(t.submitted_at < at(THU, 10) for t in closes(h))  # long before the hard stop
    assert len(h.repository.open_positions()) == 1
    (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "3 exit walks" in error.getMessage() and "check by hand" in error.getMessage()


@dataclass
class DownBroker(FakeBroker):
    """Every call fails at once, as when the broker is unreachable; exit attempts are timed."""

    attempts: list[datetime] = field(default_factory=list)

    def find_order(self, *args: Any) -> Any:
        self.attempts.append(self.clock.now())  # the first call of every exit attempt
        raise BrokerError("broker down")

    def account_equity(self, *args: Any) -> Any:
        raise BrokerError("broker down")

    def submit(self, *args: Any, **kwargs: Any) -> Any:
        raise BrokerError("broker down")

    def order(self, *args: Any) -> Any:
        raise BrokerError("broker down")

    def replace(self, *args: Any) -> Any:
        raise BrokerError("broker down")

    def cancel(self, *args: Any) -> Any:
        raise BrokerError("broker down")

    def held_contracts(self, *args: Any) -> Any:
        raise BrokerError("broker down")


def test_exit_attempts_on_a_broker_that_fails_at_once_are_a_walk_step_apart() -> None:
    h = due_position_harness()
    down = DownBroker(h.clock)
    h.bot = replace(h.bot, broker=down, execution=replace(h.bot.execution, broker=down))

    h.bot.run_session()

    assert len(down.attempts) > 1
    step = timedelta(seconds=h.bot.execution.pricing.step_seconds)
    assert all(b - a >= step for a, b in pairwise(down.attempts))


def test_an_exit_that_fills_on_a_later_walk_closes_the_position() -> None:
    # The market only takes orders from 10:10: the walk working then fills, with no 15 min wait.
    h = due_position_harness(fill_from=at(THU, 10, 10))

    h.bot.run_session()

    assert h.repository.open_positions() == ()
    # Natural walks start 180 s apart: the first one after 10:10 fills.
    assert at(THU, 10, 10) <= closes(h)[-1].submitted_at < at(THU, 10, 13)


def test_natural_walks_start_natural_retry_seconds_apart() -> None:
    h = due_position_harness(fill_on_check=None)

    h.bot.run_session()

    starts = sorted({t.submitted_at for t in closes(h) if "-r" not in t.client_order_id})
    gaps = [b - a for a, b in pairwise(starts)]
    assert gaps[0] == timedelta(seconds=100)  # walk 1 steps 5 x 20 s, walk 2 starts at once
    assert all(gap >= timedelta(seconds=180) for gap in gaps[2:])  # from walk 3 on
    assert len(starts) <= 30 and starts[-1] < at(THU, 11)


def test_a_refused_calendar_exit_is_closed_leg_by_leg() -> None:
    h = due_position_harness(reject_calendar_closes=True)

    h.bot.run_session()

    assert [t.leg for t in closes(h)] == [None, SpreadLeg.FRONT, SpreadLeg.BACK]
    assert h.repository.open_positions() == ()


def test_a_long_back_only_position_keeps_retrying_the_back_until_the_hard_stop() -> None:
    h = due_position_harness(
        front_expiry=SAME_DAY,
        reject_calendar_closes=True,
        unfilled_legs=frozenset({SpreadLeg.BACK}),
    )

    h.bot.run_session()

    (back_only,) = h.repository.open_positions()
    assert back_only.long_back_only
    assert not back_only.exit_failed  # no short leg left: no assignment risk
    back_sales = [t for t in closes(h) if t.leg is SpreadLeg.BACK]
    assert len({t.client_order_id for t in back_sales}) > 1  # retried in later windows
    assert all(t.leg is not SpreadLeg.FRONT for t in closes(h)[2:])  # front bought once


def test_a_long_back_only_position_sells_the_back_in_the_next_session() -> None:
    repository = InMemoryTradeRepository()
    repository.save_position(held_position().close_front(Fill(1.00, 1, at(THU, 9, 45))))
    h = harness(events=(), repository=repository)

    h.bot.run_session()

    assert [t.leg for t in closes(h)] == [SpreadLeg.BACK]
    assert h.repository.open_positions() == ()


# Reconciliation


def test_a_working_order_left_by_a_crash_is_cancelled(caplog: pytest.LogCaptureFixture) -> None:
    repository = InMemoryTradeRepository()
    h = harness(events=(), repository=repository, fill_on_check=None)
    orphan = h.broker.submit(
        held_position().spread, OrderIntent.OPEN, 1, 2.0, "AAPL-2026-11-19-open"
    )
    repository.save_order(orphan)

    with caplog.at_level(logging.INFO):
        h.bot.run_session()

    assert h.broker.orders[orphan.order_id].status is OrderStatus.CANCELLED
    assert "AAPL-2026-11-19-open" in caplog.text


def test_a_long_back_only_position_expects_only_its_back_leg(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repository = InMemoryTradeRepository()
    back_only = held_position().close_front(Fill(1.00, 1, at(THU, 9, 45)))
    repository.save_position(back_only)
    h = harness(events=(), repository=repository, unfilled_legs=frozenset({SpreadLeg.BACK}))
    h.broker.held[back_only.spread.back.contract] = 1

    h.bot.run_session()

    assert "mismatch" not in caplog.text


def test_a_position_closed_by_hand_at_the_broker_is_marked_closed_and_left_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = due_position_harness()
    h.broker.held.clear()  # closed by hand in the broker's own app: nothing held any more

    h.bot.run_session()

    assert closes(h) == []  # never tried again
    assert h.repository.open_positions() == ()
    (position,) = h.repository.positions.values()
    assert position.exit is None and position.closed_by_hand_at == at(THU, 9)
    assert "closed by hand" in caplog.text and "mismatch" not in caplog.text


def test_holdings_that_do_not_match_positions_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    h = harness(events=())
    stray = OptionContract("TSLA", FRI, 300.0, OptionRight.CALL)
    h.broker.held[stray] = 2

    h.bot.run_session()

    assert "TSLA" in caplog.text and "mismatch" in caplog.text


# Partial exits and the order cutoff


def test_a_partly_filled_exit_is_retried_until_the_whole_position_is_closed() -> None:
    repository = InMemoryTradeRepository()
    repository.save_position(replace(held_position(), entry=Fill(2.00, 3, at(WED, 15, 45))))
    h = harness(events=(), repository=repository, partial_fill=1)

    h.bot.run_session()

    assert h.repository.open_positions() == ()
    assert sorted(h.repository.positions) == [
        "AAPL-2026-11-19-open",
        "AAPL-2026-11-19-open:2-1",
        "AAPL-2026-11-19-open:3-1",
    ]
    assert len(closes(h)) == 3  # one walk each, 1 contract each


def test_no_exit_order_is_sent_after_close_minus_5_on_an_early_close() -> None:
    sessions = {**SESSIONS, THU: (at(THU, 9, 30), at(THU, 13))}
    repository = InMemoryTradeRepository()
    repository.save_position(held_position())
    h = harness(start=at(THU, 12, 56), events=(), repository=repository)
    h.bot = replace(h.bot, calendar=FakeTradingCalendar(sessions))

    h.bot.run_session()

    assert closes(h) == []
    assert len(h.repository.open_positions()) == 1


# Reconciliation of orders an earlier session lost track of


def lost_order(
    h: Harness,
    intent: OrderIntent,
    position_id: str,
    client_order_id: str,
    recorded_at: datetime,
    leg: SpreadLeg | None = None,
    reaches_broker: bool = True,
    quantity: int = 1,
) -> None:
    """A pending record whose reply was lost; the broker has the order, filled, or never got it."""
    spread = held_position().spread
    if reaches_broker:
        sent = h.broker.submit(spread, intent, quantity, 2.0, client_order_id, leg=leg)
        h.broker.order(sent)  # fills on its first check
    h.repository.save_order(
        OrderTicket(
            f"pending:{client_order_id}",
            client_order_id,
            spread,
            intent,
            quantity,
            2.0,
            OrderStatus.PENDING,
            recorded_at,
            leg=leg,
            position_id=position_id,
        )
    )


def latest_status(h: Harness, client_order_id: str) -> OrderStatus:
    return [o for o in h.repository.orders if o.client_order_id == client_order_id][-1].status


def test_a_filled_open_from_the_last_day_with_an_order_log_is_adopted() -> None:
    # The last order log is from Friday the 13th, several sessions back, not yesterday.
    h = harness(events=())
    entry_id = "AAPL-2026-11-16-open"
    lost_order(h, OrderIntent.OPEN, entry_id, entry_id, datetime(2026, 11, 13, 15, 45, tzinfo=NY))

    h.bot.run_session()

    adopted = h.repository.positions[entry_id]
    assert (adopted.entry.quantity, adopted.entry.net_price) == (1, 2.0)
    assert latest_status(h, entry_id) is OrderStatus.FILLED


def test_a_pending_order_the_broker_never_got_is_marked_not_sent() -> None:
    h = harness(events=())
    entry_id = "AAPL-2026-11-19-open"
    lost_order(h, OrderIntent.OPEN, entry_id, entry_id, at(WED, 15, 45), reaches_broker=False)

    h.bot.run_session()

    assert latest_status(h, entry_id) is OrderStatus.NOT_SENT
    assert h.repository.positions == {}


def test_a_filled_close_found_at_reconcile_closes_its_position() -> None:
    position = held_position(exit_at=at(FRI, 9, 45))  # not due today
    h = harness(events=())
    h.repository.save_position(position)
    close_id = f"{position.position_id}-close-20261118T0945"
    lost_order(h, OrderIntent.CLOSE, position.position_id, close_id, at(WED, 9, 45))

    h.bot.run_session()

    closed = h.repository.positions[position.position_id]
    assert closed.exit is not None and closed.exit.net_price == 2.0
    assert h.repository.open_positions() == ()


def test_a_filled_open_already_shown_by_a_position_is_not_adopted_twice() -> None:
    position = held_position(exit_at=at(FRI, 9, 45))
    h = harness(events=())
    h.repository.save_position(position)
    lost_order(h, OrderIntent.OPEN, position.position_id, position.position_id, at(WED, 15, 45))

    h.bot.run_session()

    assert list(h.repository.positions) == [position.position_id]
    assert h.repository.positions[position.position_id].entry == position.entry


def test_a_leg_fill_found_at_reconcile_needs_a_hand_and_blocks_the_symbol(
    caplog: pytest.LogCaptureFixture,
) -> None:
    position = held_position(exit_at=at(FRI, 9, 45))
    h = harness()  # AAPL is RECOMMENDED again today
    h.repository.save_position(position)
    leg_id = f"{position.position_id}-close-20261118T0945-front"
    lost_order(h, OrderIntent.CLOSE, position.position_id, leg_id, at(WED, 9, 45), SpreadLeg.FRONT)

    with caplog.at_level(logging.ERROR):
        h.bot.run_session()

    (blocked,) = h.repository.open_positions()
    assert blocked.exit_failed
    assert "leg order" in caplog.text and leg_id in caplog.text
    assert opens(h) == []  # no new entry on AAPL while it is unresolved


# A crash between saving a position and saving its order's fill


class ProcessKilled(Exception):
    pass


@dataclass
class KilledAfterPositionSave(InMemoryTradeRepository):
    """Dies the first time it is asked to save an order state with a fill: the position was
    written just before, the order's fill record never is."""

    armed: bool = True

    def save_order(self, ticket: OrderTicket) -> None:
        if self.armed and ticket.filled_quantity:
            self.armed = False
            raise ProcessKilled
        super().save_order(ticket)


def test_a_crash_after_an_entry_is_saved_is_not_adopted_twice() -> None:
    repository = KilledAfterPositionSave()
    h = harness(repository=repository)
    with pytest.raises(ProcessKilled):
        h.bot.run_session()
    (position,) = repository.open_positions()  # written before the order's fill record
    assert latest_status(h, BASE_ID) is OrderStatus.WORKING
    h.clock.moment = at(THU, 15, 50)  # systemd restarts the session

    h.bot.run_session()

    assert list(repository.positions.values()) == [position]
    assert latest_status(h, BASE_ID) is OrderStatus.FILLED  # settled by reconcile
    assert len(opens(h)) == 1


def test_a_crash_after_a_partial_exit_is_saved_does_not_close_the_rest_twice() -> None:
    repository = KilledAfterPositionSave()
    repository.save_position(replace(held_position(), entry=Fill(2.00, 3, at(WED, 15, 45))))
    h = harness(events=(), repository=repository, partial_fill=1)
    with pytest.raises(ProcessKilled):
        h.bot.run_session()  # the 9:45 round closes 1 of 3, then the process dies
    h.clock.moment = at(THU, 9, 50)

    h.bot.run_session()

    closed = list(repository.positions.values())
    assert repository.open_positions() == ()
    assert sum(p.entry.quantity for p in closed) == 3
    exit_orders = [p.exit.order_id for p in closed if p.exit is not None]
    assert len(exit_orders) == len(set(exit_orders)) == 3  # each close order applied once


def test_reconcile_follows_a_pending_order_to_its_filled_replacement_and_adopts_it_once() -> None:
    h = harness(events=())
    entry_id = "AAPL-2026-11-19-open"
    spread = held_position().spread
    base = h.broker.submit(spread, OrderIntent.OPEN, 1, 2.0, entry_id)
    replacement = h.broker.replace(base, 2.05, f"{entry_id}-r1")
    h.broker.order(replacement)  # the replacement fills
    h.repository.save_order(
        OrderTicket(
            f"pending:{entry_id}",
            entry_id,
            spread,
            OrderIntent.OPEN,
            1,
            2.0,
            OrderStatus.PENDING,
            at(WED, 15, 45),
            position_id=entry_id,
        )
    )

    h.bot.run_session()
    h.clock.moment = at(THU, 15, 50)
    h.bot.run_session()  # a second reconcile finds nothing left to adopt

    (adopted,) = h.repository.positions.values()
    assert (adopted.position_id, adopted.entry.net_price) == (entry_id, 2.05)
    assert latest_status(h, entry_id) is OrderStatus.CANCELLED  # replaced
    assert latest_status(h, f"{entry_id}-r1") is OrderStatus.FILLED


# Reconcile follow-ups: every order day, fills that apply to nothing, the exit cutoff


def test_a_pending_order_two_order_days_back_is_still_settled() -> None:
    # Tuesday's order was left pending; Wednesday's session could not settle it (broker down)
    # but placed orders of its own, so Wednesday has a log too. Thursday still settles it.
    h = harness(events=())
    entry_id = "AAPL-2026-11-18-open"
    lost_order(h, OrderIntent.OPEN, entry_id, entry_id, datetime(2026, 11, 17, 15, 45, tzinfo=NY))
    h.repository.save_order(
        OrderTicket(
            "o-wed",
            "MSFT-2026-11-19-open",
            held_position().spread,
            OrderIntent.OPEN,
            1,
            2.0,
            OrderStatus.CANCELLED,
            at(WED, 15, 45),
        )
    )

    h.bot.run_session()

    assert h.repository.positions[entry_id].entry.quantity == 1
    assert latest_status(h, entry_id) is OrderStatus.FILLED


def test_a_close_fill_without_a_position_id_needs_a_hand_and_stays_unsettled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    position = held_position(exit_at=at(FRI, 9, 45))
    h = harness(events=())
    h.repository.save_position(position)
    close_id = f"{position.position_id}-close-20261118T0945"
    lost_order(h, OrderIntent.CLOSE, "", close_id, at(WED, 9, 45))  # a record from before ids

    with caplog.at_level(logging.ERROR):
        h.bot.run_session()

    assert "fill could not be applied to any position; check by hand" in caplog.text
    assert close_id in caplog.text
    assert latest_status(h, close_id) is OrderStatus.PENDING  # surfaces again next session
    assert h.repository.open_positions() == (position,)  # no position matches an empty id


def test_a_fill_larger_than_its_position_needs_a_hand(caplog: pytest.LogCaptureFixture) -> None:
    position = held_position(exit_at=at(FRI, 9, 45))  # 1 contract
    h = harness(events=())
    h.repository.save_position(position)
    close_id = f"{position.position_id}-close-20261118T0945"
    lost_order(h, OrderIntent.CLOSE, position.position_id, close_id, at(WED, 9, 45), quantity=2)

    with caplog.at_level(logging.ERROR):
        h.bot.run_session()

    (blocked,) = h.repository.open_positions()
    assert blocked.exit_failed
    assert "check by hand" in caplog.text and position.position_id in caplog.text
    assert latest_status(h, close_id) is OrderStatus.PENDING


def test_an_exit_walk_started_before_the_cutoff_stops_at_close_minus_5() -> None:
    # 60-second steps from 15:53: 15:53, 15:54, then 15:55 is the cutoff. Without the cap the
    # 5-minute walk would go on re-pricing at 15:55, 15:56 and 15:57.
    repository = InMemoryTradeRepository()
    repository.save_position(held_position())
    h = harness(start=at(THU, 15, 53), events=(), repository=repository, fill_on_check=None)
    slow = replace(h.bot.execution, pricing=MidWalkPolicy(5, 60, 0.5))
    stepping = replace(  # no natural or hard stop before the close: a walk that steps
        SETTINGS, max_exit_walks=99, exit_natural_at=time(16), exit_hard_stop=time(16)
    )
    h.bot = replace(h.bot, execution=slow, settings=stepping)

    h.bot.run_session()

    sends = [o.submitted_at for o in h.repository.orders if o.status is OrderStatus.PENDING]
    assert sends == [at(THU, 15, 53), at(THU, 15, 54)]
    assert all(moment < at(THU, 15, 55) for moment in sends)


# The data a trade keeps: its signal, and the day's counts


def test_a_position_records_the_re_check_signal_that_led_to_it() -> None:
    h = harness()

    h.bot.run_session()

    (position,) = h.repository.open_positions()
    last_recheck = h.repository.scans[-1]
    assert last_recheck.kind is ScanKind.RECHECK
    assert position.entry_signal_id == last_recheck.signals[0].signal_id != ""


def test_a_natural_entry_records_its_signal_too() -> None:
    _, natural = entry_prices()
    h = harness(fill_at_or_above=natural)

    h.bot.run_session()

    (position,) = h.repository.open_positions()
    assert position.entry_signal_id == h.repository.scans[-1].signals[0].signal_id


def test_the_day_is_counted_from_what_was_saved() -> None:
    h = harness(fill_on_check=None)  # the walk and the natural attempt, never filled

    h.bot.run_session()

    counts = count_day(h.repository, THU)
    assert (counts.scans, counts.candidates) == (3, 1)  # scheduled + 2 re-checks; AAPL
    assert counts.orders_sent == 6  # 5 walk sends + 1 natural
    assert counts.fills == 0


def test_a_filled_entry_counts_one_send_and_one_fill() -> None:
    h = harness()

    h.bot.run_session()

    counts = count_day(h.repository, THU)
    assert (counts.orders_sent, counts.fills) == (1, 1)
