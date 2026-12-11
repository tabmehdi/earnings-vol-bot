"""Simulated fills (ADR 0009): what an entry or an exit pays, and whether a quote can price it."""

import math
from dataclasses import dataclass
from datetime import datetime

from evbot.domain.options import OptionContract, OptionQuote, OptionRight
from evbot.domain.orders import OrderIntent
from evbot.domain.spreads import CalendarSpread, Leg, Side
from evbot.domain.trades import SIMULATED

CENT_TOLERANCE = 1e-9  # so 2.1000000000000005 rounds as 2.10, not 2.11


@dataclass(frozen=True, slots=True)
class CalendarPrice:
    """net is per spread: a debit to open, a credit to close (negative: the close costs a
    debit). front and back are what each leg trades at, per contract."""

    net: float
    front: float
    back: float


@dataclass(frozen=True, slots=True)
class FillModel:
    """Each leg trades alpha of its half-spread away from its mid, alpha set by the leg's
    spread as a share of its mid; a calendar gets package_discount of that cost, because a
    spread order fills better than its legs would one by one. Prices are rounded to the cent
    against us. label versions every number here; fill_source tags the positions it priced."""

    label: str
    tight_below: float  # spread % of mid under this: alpha_tight
    wide_above: float  # over this: alpha_wide; in between (both ends included): alpha_medium
    alpha_tight: float
    alpha_medium: float
    alpha_wide: float
    package_discount: float
    commission_per_contract: float  # per contract of each leg, at entry and again at exit

    @property
    def fill_source(self) -> str:
        return f"{SIMULATED}{self.label}"

    def alpha(self, quote: OptionQuote) -> float:
        spread_pct = quote.spread_pct
        if spread_pct < self.tight_below:
            return self.alpha_tight
        if spread_pct <= self.wide_above:
            return self.alpha_medium
        return self.alpha_wide

    def leg_price(self, quote: OptionQuote, side: Side, discount: float = 1.0) -> float:
        cost = discount * self.alpha(quote) * (quote.ask - quote.bid) / 2
        if side is Side.BUY:
            return _ceil_cents(quote.mid + cost)
        return _floor_cents(quote.mid - cost)

    def calendar(
        self, spread: CalendarSpread, intent: OrderIntent, front: OptionQuote, back: OptionQuote
    ) -> CalendarPrice:
        d = self.package_discount
        front_price = self.leg_price(front, traded_side(spread.front, intent), d)
        back_price = self.leg_price(back, traded_side(spread.back, intent), d)
        return CalendarPrice(round(back_price - front_price, 2), front_price, back_price)

    def commission(self, quantity: int, legs: int = 2) -> float:
        """For one entry or one exit: both legs, unless one settles at expiry instead."""
        return round(legs * quantity * self.commission_per_contract, 2)


@dataclass(frozen=True, slots=True)
class QuoteCheck:
    """Whether a calendar's quotes can price a simulated fill. Only the sides the trade takes
    matter: a worthless short front quoted 0.00 x 0.05 is a normal market for an exit, which
    buys it at the ask. A close whose natural credit is under bad_quote_ratio of its mid is not
    believed (DOCU, Dec 4: 0.01 at a mid of 0.67); a natural at or below zero is a calendar that
    lost its value (deep in the money), priced like any other."""

    bad_quote_ratio: float
    max_quote_age_seconds: float

    def leg_problem(self, quote: OptionQuote, side: Side, now: datetime) -> str | None:
        name = _named(quote)
        if quote.quoted_at is not None:
            age = (now - quote.quoted_at).total_seconds()
            if age > self.max_quote_age_seconds:
                return f"the quote on {name} is {age:.0f}s old"
        if side is Side.SELL and quote.bid <= 0:
            return f"no bid on {name}, which is sold"
        if side is Side.BUY and quote.ask <= 0:
            return f"no ask on {name}, which is bought"
        return None

    def problem(
        self,
        spread: CalendarSpread,
        intent: OrderIntent,
        front: OptionQuote,
        back: OptionQuote,
        now: datetime,
    ) -> str | None:
        """Why these quotes cannot price the trade, or None when they can."""
        for leg, quote in ((spread.front, front), (spread.back, back)):
            problem = self.leg_problem(quote, traded_side(leg, intent), now)
            if problem is not None:
                return problem
        if intent is OrderIntent.CLOSE:
            natural, mid = back.bid - front.ask, back.mid - front.mid
            if 0 < natural < self.bad_quote_ratio * mid:
                ratio = self.bad_quote_ratio
                return f"natural {natural:.2f} is under {ratio:.0%} of the mid {mid:.2f}"
        return None


def traded_side(leg: Leg, intent: OrderIntent) -> Side:
    """The side a leg trades: as held in the calendar to open it, the opposite to close it."""
    return leg.side if intent is OrderIntent.OPEN else leg.side.opposite


def intrinsic(contract: OptionContract, spot: float) -> float:
    """An option's value at expiry, to the cent."""
    if contract.right is OptionRight.CALL:
        return round(max(spot - contract.strike, 0.0), 2)
    return round(max(contract.strike - spot, 0.0), 2)


def _named(quote: OptionQuote) -> str:
    contract = quote.contract
    return f"{contract.expiry.isoformat()} {contract.strike:g} {contract.right.value}"


def _floor_cents(price: float) -> float:
    return math.floor(price * 100 + CENT_TOLERANCE) / 100


def _ceil_cents(price: float) -> float:
    return math.ceil(price * 100 - CENT_TOLERANCE) / 100
