from dataclasses import dataclass
from datetime import datetime

from evbot.domain.spreads import CalendarSpread


@dataclass(frozen=True, slots=True)
class CalendarPrint:
    """A front and a back trade in the same second with the same size: most likely one
    multi-leg calendar order, so back minus front is the debit it traded at."""

    spread: CalendarSpread
    traded_at: datetime
    size: int
    front_price: float
    back_price: float

    @property
    def debit(self) -> float:
        return self.back_price - self.front_price
