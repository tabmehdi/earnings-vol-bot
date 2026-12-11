import logging
from dataclasses import dataclass
from datetime import datetime

from evbot.domain.options import OptionQuote
from evbot.domain.orders import OrderIntent
from evbot.domain.signals import LegPrices
from evbot.domain.spreads import CalendarSpread, Side
from evbot.domain.trades import SIMULATED, Fill, Position, SpreadCostEstimate
from evbot.ports.clock import Clock
from evbot.ports.errors import PortError
from evbot.ports.market_data import MarketDataProvider
from evbot.ports.trade_repository import TradeRepository
from evbot.strategy.fill_model import CalendarPrice, FillModel, intrinsic

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PaperAccount:
    """The simulated account (ADR 0009): an entry or an exit fills at once, at the fill model's
    price for the quotes it is given, and is final once its position is saved. Equity is the
    starting equity plus the net P&L of the closed simulated positions, minus the entry
    commission of the open ones (held at cost)."""

    market_data: MarketDataProvider
    repository: TradeRepository
    clock: Clock
    model: FillModel
    starting_equity: float

    def equity(self) -> float:
        total = self.starting_equity
        for position in self.repository.all_positions():
            if not position.fill_source.startswith(SIMULATED):
                continue
            total -= position.entry.commission
            if position.exit is not None:
                total += position.pnl() - position.exit.commission
        return total

    def open(
        self,
        spread: CalendarSpread,
        price: CalendarPrice,
        quantity: int,
        front: OptionQuote,
        back: OptionQuote,
        position_id: str,
        exit_at: datetime,
        spread_cost: SpreadCostEstimate | None,
        signal_id: str,
    ) -> Position:
        """price is the fill model's, for these quotes. An open position with this id is
        returned as it is: a restarted session never opens it twice."""
        for position in self.repository.open_positions():
            if position.position_id == position_id:
                return position
        position = Position(
            spread,
            self._fill(spread, price, quantity, front, back),
            position_id=position_id,
            exit_at=exit_at,
            spread_cost=spread_cost,
            entry_signal_id=signal_id,
            fill_source=self.model.fill_source,
        )
        self.repository.save_position(position)
        return position

    def close(self, position: Position, front: OptionQuote, back: OptionQuote) -> Position:
        price = self.model.calendar(position.spread, OrderIntent.CLOSE, front, back)
        fill = self._fill(position.spread, price, position.entry.quantity, front, back)
        closed = position.close(fill)
        self.repository.save_position(closed)
        return closed

    def close_at_expiry(self, position: Position, back: OptionQuote, spot: float) -> Position:
        """The front settles at its intrinsic value; the back is sold alone at the model's
        price for back, its last good quote."""
        spread = position.spread
        front_price = intrinsic(spread.front.contract, spot)
        back_price = self.model.leg_price(back, Side.SELL)
        quantity = position.entry.quantity
        fill = Fill(
            round(back_price - front_price, 2),
            quantity,
            self.clock.now(),
            back=leg_prices(back),
            spot=spot,
            front_fill_price=front_price,
            back_fill_price=back_price,
            commission=self.model.commission(quantity, legs=1),  # the front settles, untraded
        )
        closed = position.close(fill)
        self.repository.save_position(closed)
        return closed

    def _fill(
        self,
        spread: CalendarSpread,
        price: CalendarPrice,
        quantity: int,
        front: OptionQuote,
        back: OptionQuote,
    ) -> Fill:
        return Fill(
            price.net,
            quantity,
            self.clock.now(),
            front=leg_prices(front),
            back=leg_prices(back),
            spot=self.spot(spread.underlying),
            front_fill_price=price.front,
            back_fill_price=price.back,
            commission=self.model.commission(quantity),
        )

    def spot(self, symbol: str) -> float | None:
        """For the records only: a fill never waits for it; None when it cannot be read."""
        try:
            spot, _ = self.market_data.get_spot(symbol)
        except PortError as error:
            logger.warning("%s: no spot for the fill record: %s", symbol, error)
            return None
        return spot


def leg_prices(quote: OptionQuote) -> LegPrices:
    return LegPrices(quote.bid, quote.ask, quote.mid, quote.iv, quote.quoted_at)
