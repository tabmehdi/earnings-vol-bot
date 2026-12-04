import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from evbot.domain.options import OptionContract, OptionQuote
from evbot.domain.orders import MarketSnapshot
from evbot.domain.signals import LegPrices
from evbot.domain.spreads import CalendarSpread
from evbot.ports.clock import Clock
from evbot.ports.errors import PortError
from evbot.ports.market_data import MarketDataProvider

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MarketSnapshots:
    """Both legs and the underlying, for the records only, best effort.

    market_data is meant to be a fast client (a short timeout, no retries, never waiting for
    the rate limit), so a snapshot costs at most budget_seconds; it is skipped when less than
    that is left before the caller's deadline. Any part that cannot be had is None, with a
    warning: a snapshot never fails an order.
    """

    market_data: MarketDataProvider
    clock: Clock
    budget_seconds: float

    def take(self, spread: CalendarSpread, deadline: datetime) -> MarketSnapshot:
        now = self.clock.now()
        if now + timedelta(seconds=self.budget_seconds) > deadline:
            logger.warning("%s: no market snapshot, too close to %s", spread.underlying, deadline)
            return MarketSnapshot(None, None, None, None, now)
        front, back = self._legs(spread)
        spot: float | None = None
        spot_at: datetime | None = None
        try:
            spot, spot_at = self.market_data.get_spot(spread.underlying)
        except PortError as error:
            logger.warning("%s: market snapshot without spot: %s", spread.underlying, error)
        return MarketSnapshot(front, back, spot, spot_at, now)

    def _legs(self, spread: CalendarSpread) -> tuple[LegPrices | None, LegPrices | None]:
        front, back = spread.front.contract, spread.back.contract
        try:
            quotes = self.market_data.get_leg_quotes((front, back))
            return _prices(quotes[front]), _prices(quotes[back])
        except PortError as error:
            logger.warning("%s: market snapshot without both legs: %s", spread.underlying, error)
        # An expired front has no quote any more; the back alone is still worth keeping.
        return None, self._one(back)

    def _one(self, contract: OptionContract) -> LegPrices | None:
        try:
            return _prices(self.market_data.get_leg_quotes((contract,))[contract])
        except PortError:
            return None


def _prices(quote: OptionQuote) -> LegPrices:
    return LegPrices(quote.bid, quote.ask, quote.mid, None, quote.quoted_at)
