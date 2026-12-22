from evbot.domain.signals import ReasonCode


class PortError(Exception):
    """Base for failures of an external system behind a port."""


class EarningsCalendarError(PortError):
    pass


class MarketDataError(PortError):
    """code says why, for the record; numbers carry what was measured (e.g. stale quotes)."""

    def __init__(
        self,
        message: str,
        code: ReasonCode = ReasonCode.MARKET_DATA_ERROR,
        numbers: tuple[tuple[str, float], ...] = (),
    ) -> None:
        super().__init__(message)
        self.code = code
        self.numbers = numbers


class TradingCalendarError(PortError):
    """The calendar could not be read: this says nothing about whether the market is open."""


class MarketClosedError(PortError):
    """The calendar was read, and the day is not a trading session."""


class SnapshotError(PortError):
    pass


class RepositoryError(PortError):
    pass


class RiskFreeRateError(PortError):
    pass
