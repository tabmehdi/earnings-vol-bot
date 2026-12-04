from dataclasses import replace
from datetime import date

import pytest

from evbot.config import DEFAULT_CONFIG_PATH, load_config
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.options import OptionChain, OptionContract, OptionRight
from evbot.domain.prices import PriceHistory
from evbot.domain.signals import FilterResult, ReasonCode, Signal, Verdict
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.strategy.evaluator import MarketContext, SignalEvaluator
from evbot.strategy.filters import (
    AVG_VOLUME,
    IV_RV,
    LIQUIDITY,
    REPORT_TIMING,
    SPREAD_AVAILABLE,
    TERM_SLOPE,
    AvgVolumeFilter,
    IvRvFilter,
    LiquidityFilter,
    SpreadAvailableFilter,
    TermSlopeFilter,
)
from evbot.strategy.implied_vol import ImpliedVolSolver
from evbot.strategy.metrics import MetricsCalculator
from evbot.strategy.rates import ConstantRate
from evbot.strategy.selection import SpreadSelector
from evbot.strategy.verdict import DefaultVerdictPolicy
from evbot.strategy.volatility import YangZhangEstimator
from tests.fixtures.market import (
    AS_OF,
    BACK,
    BACKWARDATED,
    CONTANGO,
    EVENT,
    FRONT,
    MONTHLIES,
    QUOTED_AT,
    RIGHTS,
    SPOT,
    SPOT_AT,
    WIDE,
    build_chain,
    build_history,
    quote_at_iv,
)

# Daily log moves of 4% give Yang-Zhang RV = 0.2425, so IV30/RV30 is about 0.498 / 0.2425 = 2.05.
CALM = 0.04
# Daily log moves of 12% give RV = 0.727, so IV30/RV30 is about 0.498 / 0.727 = 0.69.
WILD = 0.12
LIQUID_VOLUME = 2_000_000
THIN_VOLUME = 1_000_000


def evaluator() -> SignalEvaluator:
    config = load_config(DEFAULT_CONFIG_PATH)
    filters = config.filters
    return SignalEvaluator(
        metrics=MetricsCalculator(
            solver=ImpliedVolSolver(),
            rates=ConstantRate(config.pricing.risk_free_rate),
            volatility=YangZhangEstimator(
                config.metrics.rv_window, config.metrics.trading_days_per_year
            ),
            iv_days=config.metrics.iv_days,
            volume_window=config.metrics.volume_window,
            slope_horizon_days=filters.term_slope_horizon_days,
            max_iv_input_spread_pct=config.metrics.max_iv_input_spread_pct,
        ),
        selector=SpreadSelector(
            config.structure.back_target_days, config.structure.back_min_gap_days
        ),
        filters=(
            AvgVolumeFilter(filters.min_avg_volume_30d),
            IvRvFilter(filters.min_iv30_rv30),
            TermSlopeFilter(filters.max_term_slope),
            SpreadAvailableFilter(),
        ),
        liquidity=LiquidityFilter(),
        policy=DefaultVerdictPolicy(),
    )


def evaluate(chain: OptionChain, history: PriceHistory) -> Signal:
    return evaluator().evaluate(MarketContext(EVENT, chain, history, MONTHLIES))


def chain_recommended() -> Signal:
    return evaluate(build_chain(BACKWARDATED), build_history(CALM, LIQUID_VOLUME))


def passed_by_name(signal: Signal) -> dict[str, bool]:
    return {result.name: result.passed for result in signal.filters}


def test_chain_recommended_passes_every_filter() -> None:
    signal = chain_recommended()

    assert signal.verdict is Verdict.RECOMMENDED
    assert all(passed_by_name(signal).values())
    assert signal.spread is not None
    assert signal.spread.front.contract.expiry == FRONT
    assert signal.spread.back.contract.expiry == BACK


def test_chain_consider_fails_only_volume() -> None:
    signal = evaluate(build_chain(BACKWARDATED), build_history(CALM, THIN_VOLUME))

    assert signal.verdict is Verdict.CONSIDER
    assert [result.name for result in signal.failed()] == [AVG_VOLUME]


def test_chain_consider_fails_only_iv_rv() -> None:
    signal = evaluate(build_chain(BACKWARDATED), build_history(WILD, LIQUID_VOLUME))

    assert signal.verdict is Verdict.CONSIDER
    assert [result.name for result in signal.failed()] == [IV_RV]


def test_chain_avoid_has_a_flat_term_structure() -> None:
    signal = evaluate(build_chain(CONTANGO), build_history(CALM, LIQUID_VOLUME))

    assert signal.verdict is Verdict.AVOID
    assert [result.name for result in signal.failed()] == [TERM_SLOPE]


def liquidity_result(signal: Signal) -> FilterResult:
    return next(result for result in signal.filters if result.name == LIQUIDITY)


def test_wide_spreads_do_not_change_the_verdict_and_are_recorded() -> None:
    signal = evaluate(
        build_chain(BACKWARDATED, half_spread=WIDE), build_history(CALM, LIQUID_VOLUME)
    )

    assert signal.verdict is Verdict.RECOMMENDED
    # half spread 15% of mid: (1.15 - 0.85) / 1.00 = 0.30
    assert dict(liquidity_result(signal).numbers)["front_spread_pct"] == pytest.approx(0.30)


def test_low_open_interest_does_not_change_the_verdict_and_is_recorded() -> None:
    signal = evaluate(
        build_chain(BACKWARDATED, open_interest=100), build_history(CALM, LIQUID_VOLUME)
    )

    assert signal.verdict is Verdict.RECOMMENDED
    assert dict(liquidity_result(signal).numbers)["back_open_interest"] == 100


def test_no_strike_listed_in_both_expiries_is_avoid() -> None:
    # Metrics work (each expiry has its own ATM), but front and back share no strike.
    front = (quote_at_iv(FRONT, 100.0, right, 0.90) for right in RIGHTS)
    later = (quote_at_iv(BACK, 105.0, right, 0.50) for right in RIGHTS)
    chain = OptionChain("AAPL", SPOT, AS_OF, (*front, *later))

    signal = evaluate(chain, build_history(CALM, LIQUID_VOLUME))

    assert signal.verdict is Verdict.AVOID
    assert signal.metrics is not None
    assert signal.spread is None
    assert [result.name for result in signal.failed()] == [SPREAD_AVAILABLE]
    assert liquidity_result(signal).detail == "no calendar spread"


def test_short_history_gives_avoid_explaining_why() -> None:
    long_history = build_history(CALM, LIQUID_VOLUME)
    short_history = PriceHistory("AAPL", long_history.bars[-5:])

    signal = evaluate(build_chain(BACKWARDATED), short_history)

    assert signal.verdict is Verdict.AVOID
    assert signal.metrics is None
    assert [result.name for result in signal.failed()] == ["metrics"]
    assert "bars" in signal.failed()[0].detail


def test_liquidity_is_recorded_even_when_metrics_cannot_be_computed() -> None:
    short_history = PriceHistory("AAPL", build_history(CALM, LIQUID_VOLUME).bars[-5:])

    signal = evaluate(build_chain(BACKWARDATED), short_history)

    assert dict(liquidity_result(signal).numbers)["front_open_interest"] == 1000


def test_empty_chain_gives_avoid_instead_of_raising() -> None:
    chain = OptionChain("AAPL", 100.0, AS_OF, ())

    signal = evaluate(chain, build_history(CALM, LIQUID_VOLUME))

    assert signal.verdict is Verdict.AVOID
    assert signal.metrics is None


def test_unknown_timing_is_avoid_but_still_records_metrics_and_liquidity() -> None:
    event = EarningsEvent("AAPL", EVENT.report_date, ReportTiming.UNKNOWN)
    context = MarketContext(
        event, build_chain(BACKWARDATED), build_history(CALM, LIQUID_VOLUME), MONTHLIES
    )

    signal = evaluator().evaluate(context)

    assert signal.verdict is Verdict.AVOID
    assert [result.name for result in signal.failed()] == [REPORT_TIMING]
    assert signal.metrics is not None
    assert "front_open_interest" in dict(liquidity_result(signal).numbers)


def test_unusable_front_quotes_give_avoid_naming_the_spread() -> None:
    # half spread 30% of mid: spread_pct = 60%, above the 50% limit for IV inputs
    signal = evaluate(
        build_chain(BACKWARDATED, half_spread=0.30), build_history(CALM, LIQUID_VOLUME)
    )

    assert signal.verdict is Verdict.AVOID
    assert signal.metrics is None
    assert [result.name for result in signal.failed()] == ["unreliable_quotes"]
    assert "60.0%" in signal.failed()[0].detail
    assert "front_open_interest" in dict(liquidity_result(signal).numbers)


def test_as_of_comes_from_the_chain() -> None:
    assert chain_recommended().as_of == AS_OF


def test_context_rejects_a_chain_for_another_symbol() -> None:
    msft = EarningsEvent("MSFT", date(2026, 11, 19), ReportTiming.AMC)

    with pytest.raises(ValueError):
        MarketContext(
            msft, build_chain(BACKWARDATED), build_history(CALM, LIQUID_VOLUME), MONTHLIES
        )


def test_context_rejects_history_for_another_symbol() -> None:
    other = PriceHistory("MSFT", build_history(CALM, LIQUID_VOLUME).bars)

    with pytest.raises(ValueError):
        MarketContext(EVENT, build_chain(BACKWARDATED), other, MONTHLIES)


# Prices recorded for later evaluation


def test_signal_records_spot_and_both_legs_prices() -> None:
    signal = chain_recommended()

    prices = signal.prices
    assert prices is not None and prices.front is not None and prices.back is not None
    assert prices.spot == SPOT
    assert prices.spot_at == SPOT_AT
    front_quote = build_chain(BACKWARDATED).quote(signal.spread.front.contract)  # type: ignore[union-attr]
    assert (prices.front.bid, prices.front.ask) == (front_quote.bid, front_quote.ask)
    assert prices.front.mid == pytest.approx(front_quote.mid)
    assert prices.front.quoted_at == QUOTED_AT
    # The fixture prices the front ATM call at 0.90 IV and the December monthly at 0.50.
    assert prices.front.iv == pytest.approx(0.90, abs=1e-6)
    assert prices.back.iv == pytest.approx(0.50, abs=1e-6)
    assert prices.debit_mid == pytest.approx(prices.back.mid - prices.front.mid)


def test_prices_are_recorded_even_when_metrics_fail() -> None:
    short_history = PriceHistory("AAPL", build_history(CALM, LIQUID_VOLUME).bars[-5:])

    signal = evaluate(build_chain(BACKWARDATED), short_history)

    assert signal.metrics is None
    assert signal.prices is not None and signal.prices.debit_mid is not None


def test_without_a_spread_only_spot_is_recorded() -> None:
    front = (quote_at_iv(FRONT, 100.0, right, 0.90) for right in RIGHTS)
    later = (quote_at_iv(BACK, 105.0, right, 0.50) for right in RIGHTS)
    chain = OptionChain("AAPL", SPOT, AS_OF, (*front, *later))

    prices = evaluate(chain, build_history(CALM, LIQUID_VOLUME)).prices

    assert prices is not None
    assert (prices.front, prices.back, prices.debit_mid) == (None, None, None)
    assert prices.spot == SPOT


# Contracts locked at the scheduled scan (re-checks price them, never re-select)


def call(expiry: date, strike: float) -> OptionContract:
    return OptionContract("AAPL", expiry, strike, OptionRight.CALL)


LOCKED_100 = CalendarSpread(Leg(call(FRONT, 100.0), Side.SELL), Leg(call(BACK, 100.0), Side.BUY))


def evaluate_locked(chain: OptionChain, locked: CalendarSpread) -> Signal:
    context = MarketContext(
        EVENT, chain, build_history(CALM, LIQUID_VOLUME), MONTHLIES, locked_spread=locked
    )
    return evaluator().evaluate(context)


def test_a_locked_spread_is_priced_even_when_the_spot_moved_to_another_strike() -> None:
    # Spot 104: a fresh selection would take the 105 strike.
    moved = replace(build_chain(BACKWARDATED), spot=104.0)
    assert chain_recommended().spread == LOCKED_100
    assert evaluator().selector.select(moved, EVENT, MONTHLIES).spread != LOCKED_100

    signal = evaluate_locked(moved, LOCKED_100)

    assert signal.spread == LOCKED_100
    assert signal.verdict is Verdict.RECOMMENDED
    assert signal.prices is not None and signal.prices.front is not None
    assert signal.prices.front.mid == pytest.approx(moved.quote(LOCKED_100.front.contract).mid)


def test_a_locked_contract_without_a_fresh_quote_is_avoid_with_the_reason() -> None:
    chain = build_chain(BACKWARDATED)
    missing = LOCKED_100.back.contract
    without = replace(chain, quotes=tuple(q for q in chain.quotes if q.contract != missing))

    signal = evaluate_locked(without, LOCKED_100)

    assert signal.verdict is Verdict.AVOID and signal.spread is None
    (spread_check,) = [r for r in signal.filters if r.name == SPREAD_AVAILABLE]
    assert not spread_check.passed
    assert "locked contract AAPL 2026-12-18 100 call has no fresh quote" in spread_check.detail
    assert signal.metrics is not None  # the metrics still come from the fresh chain


def test_a_locked_spread_must_be_on_the_events_symbol() -> None:
    other = CalendarSpread(
        Leg(OptionContract("MSFT", FRONT, 100.0, OptionRight.CALL), Side.SELL),
        Leg(OptionContract("MSFT", BACK, 100.0, OptionRight.CALL), Side.BUY),
    )

    with pytest.raises(ValueError):
        evaluate_locked(build_chain(BACKWARDATED), other)


def test_a_locked_spread_takes_the_fresh_chains_prices() -> None:
    # The back leg is 0.30 dearer than when the spread was locked: the debit follows it.
    chain = build_chain(BACKWARDATED)
    old_back = chain.quote(LOCKED_100.back.contract)
    dearer = replace(old_back, bid=old_back.bid + 0.30, ask=old_back.ask + 0.30)
    repriced = replace(
        chain, quotes=tuple(dearer if q.contract == dearer.contract else q for q in chain.quotes)
    )

    signal = evaluate_locked(repriced, LOCKED_100)

    assert signal.spread == LOCKED_100
    assert signal.prices is not None and signal.prices.back is not None
    assert signal.prices.back.mid == pytest.approx(dearer.mid)
    front_mid = repriced.quote(LOCKED_100.front.contract).mid
    assert signal.prices.debit_mid == pytest.approx(dearer.mid - front_mid)


def test_a_missing_locked_front_is_named_in_the_reason() -> None:
    chain = build_chain(BACKWARDATED)
    missing = LOCKED_100.front.contract
    without = replace(chain, quotes=tuple(q for q in chain.quotes if q.contract != missing))

    signal = evaluate_locked(without, LOCKED_100)

    assert signal.verdict is Verdict.AVOID and signal.spread is None
    (spread_check,) = [r for r in signal.filters if r.name == SPREAD_AVAILABLE]
    assert "locked contract AAPL 2026-11-20 100 call has no fresh quote" in spread_check.detail


# Reason codes and numbers on the results


def result_named(signal: Signal, name: str) -> FilterResult:
    return next(r for r in signal.filters if r.name == name)


def test_liquidity_is_numbers_not_text() -> None:
    numbers = dict(liquidity_result(chain_recommended()).numbers)

    assert set(numbers) == {
        "front_spread_pct",
        "front_open_interest",
        "back_spread_pct",
        "back_open_interest",
    }
    assert numbers["front_open_interest"] == 1_000


def test_a_missing_locked_contract_has_its_code() -> None:
    chain = build_chain(BACKWARDATED)
    missing = LOCKED_100.back.contract
    without = replace(chain, quotes=tuple(q for q in chain.quotes if q.contract != missing))

    signal = evaluate_locked(without, LOCKED_100)

    assert result_named(signal, SPREAD_AVAILABLE).code is ReasonCode.LOCKED_CONTRACT_UNQUOTED


def test_unknown_timing_has_its_code() -> None:
    event = EarningsEvent("AAPL", EVENT.report_date, ReportTiming.UNKNOWN)
    context = MarketContext(
        event, build_chain(BACKWARDATED), build_history(CALM, LIQUID_VOLUME), MONTHLIES
    )

    signal = evaluator().evaluate(context)

    assert result_named(signal, REPORT_TIMING).code is ReasonCode.REPORT_TIMING_UNKNOWN


def test_metrics_that_cannot_be_computed_have_a_code() -> None:
    short = PriceHistory("AAPL", build_history(CALM, LIQUID_VOLUME).bars[:5])

    signal = evaluate(build_chain(BACKWARDATED), short)

    assert result_named(signal, "metrics").code is ReasonCode.METRICS_ERROR
