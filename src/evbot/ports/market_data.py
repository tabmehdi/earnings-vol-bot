from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Protocol

from evbot.domain.options import OptionContract, OptionQuote
from evbot.domain.prices import PriceHistory
from evbot.domain.signals import ReasonCode
from evbot.domain.snapshots import ChainSnapshot


class MarketDataProvider(Protocol):
    def screen(self, symbols: Sequence[str]) -> Mapping[str, ReasonCode]:
        """Tickers with no option contracts to trade, each with its reason code, found in bulk
        before any per-ticker request. get_chain for the others may reuse what this found.
        """
        ...

    def get_chain(self, symbol: str) -> ChainSnapshot: ...

    def get_leg_quotes(
        self, contracts: Sequence[OptionContract]
    ) -> Mapping[OptionContract, OptionQuote]:
        """Fresh quotes for a few contracts, for pricing an order. Every contract is
        present, or MarketDataError is raised."""
        ...

    def get_quotes(
        self, contracts: Sequence[OptionContract]
    ) -> Mapping[OptionContract, OptionQuote]:
        """Latest quotes for many contracts, for the records; one with no usable quote is left
        out. Raises MarketDataError when the source fails."""
        ...

    def get_spot(self, symbol: str) -> tuple[float, datetime | None]:
        """The underlying's price now and its quote time. Raises MarketDataError."""
        ...

    def get_history(self, symbol: str, end: date, bars: int) -> PriceHistory:
        """The most recent bars (at most `bars`) of completed sessions up to and including end."""
        ...
