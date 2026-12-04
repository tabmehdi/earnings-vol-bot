from collections.abc import Sequence
from dataclasses import dataclass

from evbot.domain.options import OptionQuote
from evbot.domain.spreads import CalendarSpread
from evbot.domain.trades import Position, SpreadCostEstimate

TOLERANCE = 1e-9  # quotes are cents; float noise must not flip a limit exactly on the edge

# Rejection codes, so logs and later analysis can group the reasons.
HELD = "held"
OPEN_POSITIONS = "open_positions"
NO_DEBIT = "no_debit"
MIN_DEBIT = "min_debit"
SPREAD_COST = "spread_cost"
COMMITTED = "committed"


@dataclass(frozen=True, slots=True)
class RiskDecision:
    """code names the check that rejected (empty when approved). warnings are limits that were
    breached but are not enforced: logged, not a rejection."""

    approved: bool
    reason: str = ""
    code: str = ""
    spread_cost: SpreadCostEstimate | None = None  # set once the quotes give a debit
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RiskManager:
    """enforce_spread_cost False (paper) still measures and reports the spread cost but does
    not reject on it: indicative quotes are much wider than the market (ADR 0007).
    enforce_min_debit False does the same for the minimum debit."""

    max_spread_cost_pct: float
    max_open_positions: int
    max_committed_pct: float
    enforce_spread_cost: bool
    min_debit: float
    enforce_min_debit: bool

    def approve(
        self,
        spread: CalendarSpread,
        front: OptionQuote,
        back: OptionQuote,
        contracts: int,
        open_positions: Sequence[Position],
        equity: float,
        debit: float | None = None,
    ) -> RiskDecision:
        """debit is what the order will pay per spread, the mid by default. It only sets the
        capital committed: the spread cost and the minimum debit are always measured against
        the mid, so a natural-price order is not judged more leniently for paying more."""
        if contracts < 1:
            raise ValueError(f"approve needs at least one contract, got {contracts}")
        still_open = [p for p in open_positions if p.is_open]
        if any(p.symbol == spread.underlying for p in still_open):
            return RiskDecision(False, f"{spread.underlying} is already held", HELD)
        if len(still_open) >= self.max_open_positions:
            return RiskDecision(False, f"{len(still_open)} open positions already", OPEN_POSITIONS)
        mid = back.mid - front.mid
        if mid <= 0:
            return RiskDecision(False, f"no debit to pay ({mid:.2f})", NO_DEBIT)
        cost = SpreadCostEstimate((front.ask - front.bid) + (back.ask - back.bid), mid)
        warnings: list[str] = []
        if mid < self.min_debit - TOLERANCE:
            below = f"mid debit {mid:.2f} is below the {self.min_debit:.2f} minimum"
            if self.enforce_min_debit:
                return RiskDecision(False, below, MIN_DEBIT, cost)
            warnings.append(f"{below} (not enforced)")
        # Half of each leg's bid-ask width, paid on the way in and again on the way out.
        if cost.share > self.max_spread_cost_pct + TOLERANCE:
            breach = (
                f"round-trip spread cost {cost.round_trip:.2f} is {cost.share:.1%} of the "
                f"{mid:.2f} debit, above {self.max_spread_cost_pct:.0%}"
            )
            if self.enforce_spread_cost:
                return RiskDecision(False, breach, SPREAD_COST, cost, tuple(warnings))
            warnings.append(f"{breach} (not enforced)")
        paid = mid if debit is None else debit
        multiplier = spread.front.contract.multiplier
        committed = sum(p.cost for p in still_open) + paid * contracts * multiplier
        limit = self.max_committed_pct * equity
        if committed > limit + TOLERANCE:
            return RiskDecision(
                False,
                f"{committed:,.0f} would be committed, above the {limit:,.0f} limit",
                COMMITTED,
                cost,
                tuple(warnings),
            )
        return RiskDecision(True, spread_cost=cost, warnings=tuple(warnings))
