from dataclasses import dataclass
from datetime import date

from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.options import OptionChain, OptionContract, OptionQuote
from evbot.domain.prices import PriceHistory
from evbot.domain.signals import (
    FilterResult,
    LegPrices,
    ReasonCode,
    Signal,
    SignalPrices,
    Verdict,
)
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.strategy.filters import (
    REPORT_TIMING,
    UNRELIABLE_QUOTES,
    Filter,
    LiquidityFilter,
    SignalCandidate,
)
from evbot.strategy.metrics import MetricsCalculator, UnreliableQuotesError
from evbot.strategy.selection import SpreadChoice, SpreadSelector
from evbot.strategy.verdict import VerdictPolicy


@dataclass(frozen=True, slots=True)
class MarketContext:
    event: EarningsEvent
    chain: OptionChain
    history: PriceHistory
    monthly_expiries: tuple[date, ...]
    # Set on a re-check: the contracts the scheduled scan picked, priced as they are instead
    # of re-selected from a fresh (noisy) spot.
    locked_spread: CalendarSpread | None = None

    def __post_init__(self) -> None:
        symbol = self.event.symbol
        if self.chain.underlying != symbol or self.history.symbol != symbol:
            raise ValueError(f"chain and history must both be for {symbol}")
        if self.locked_spread is not None and self.locked_spread.underlying != symbol:
            raise ValueError(f"locked spread on {self.locked_spread.underlying}, not {symbol}")


@dataclass(frozen=True, slots=True)
class SignalEvaluator:
    metrics: MetricsCalculator
    selector: SpreadSelector
    filters: tuple[Filter, ...]
    liquidity: LiquidityFilter
    policy: VerdictPolicy

    def evaluate(self, context: MarketContext) -> Signal:
        event, chain = context.event, context.chain
        if context.locked_spread is None:
            choice = self.selector.select(chain, event, context.monthly_expiries)
        else:
            choice = _locked(chain, context.locked_spread)
        spread = choice.spread
        prices = self._prices(chain, spread)
        recorded: tuple[FilterResult, ...] = (self.liquidity.describe(chain, spread),)
        if event.timing is ReportTiming.UNKNOWN:
            recorded += (
                FilterResult(
                    REPORT_TIMING,
                    False,
                    None,
                    None,
                    detail="report timing not supplied",
                    code=ReasonCode.REPORT_TIMING_UNKNOWN,
                ),
            )
        try:
            metrics = self.metrics.compute(chain, context.history, event)
        except ValueError as error:
            # Every decision is persisted, so bad inputs become an explained AVOID, not a gap.
            unreliable = isinstance(error, UnreliableQuotesError)
            reason = FilterResult(
                UNRELIABLE_QUOTES if unreliable else "metrics",
                False,
                None,
                None,
                detail=str(error),
                code=ReasonCode.UNRELIABLE_QUOTES if unreliable else ReasonCode.METRICS_ERROR,
            )
            return Signal(
                event, chain.as_of, None, (reason, *recorded), Verdict.AVOID, spread, prices
            )

        candidate = SignalCandidate(metrics, chain, spread, choice.note, choice.code)
        results = tuple(check.check(candidate) for check in self.filters)
        # Without a known timing we cannot tell which session to enter, whatever the metrics say.
        verdict = (
            Verdict.AVOID if event.timing is ReportTiming.UNKNOWN else self.policy.decide(results)
        )
        return Signal(event, chain.as_of, metrics, (*results, *recorded), verdict, spread, prices)

    def _prices(self, chain: OptionChain, spread: CalendarSpread | None) -> SignalPrices:
        """What the market showed at decision time, so trades can be evaluated later."""
        if spread is None:
            return SignalPrices(chain.spot, chain.spot_at, None, None, None)
        front = chain.quote(spread.front.contract)
        back = chain.quote(spread.back.contract)
        return SignalPrices(
            chain.spot,
            chain.spot_at,
            self._leg(chain, front),
            self._leg(chain, back),
            spread.net_debit(front, back),
        )

    def _leg(self, chain: OptionChain, quote: OptionQuote) -> LegPrices:
        iv = self.metrics.implied_vol(chain, quote)
        return LegPrices(quote.bid, quote.ask, quote.mid, iv, quote.quoted_at)


def _locked(chain: OptionChain, spread: CalendarSpread) -> SpreadChoice:
    """The locked contracts as the fresh chain quotes them, rebuilt into a new spread: only the
    contract identities come from the scheduled scan, every price comes from this chain (the
    signal's prices are read from it in _prices). A contract the chain does not quote means no
    spread, with the reason (the spread_available filter then makes the signal AVOID)."""
    quoted = {quote.contract: quote for quote in chain.quotes}
    front = quoted.get(spread.front.contract)
    back = quoted.get(spread.back.contract)
    if front is None or back is None:
        missing = spread.front.contract if front is None else spread.back.contract
        return SpreadChoice(
            None,
            f"locked contract {_named(missing)} has no fresh quote",
            ReasonCode.LOCKED_CONTRACT_UNQUOTED,
        )
    return SpreadChoice(
        CalendarSpread(Leg(front.contract, Side.SELL), Leg(back.contract, Side.BUY))
    )


def _named(contract: OptionContract) -> str:
    return (
        f"{contract.underlying} {contract.expiry.isoformat()} {contract.strike:g} "
        f"{contract.right.value}"
    )
