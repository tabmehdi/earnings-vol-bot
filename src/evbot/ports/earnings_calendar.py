from collections.abc import Sequence
from datetime import date
from typing import Protocol

from evbot.domain.events import EarningsEvent


class EarningsCalendar(Protocol):
    def events_on(self, days: Sequence[date]) -> tuple[EarningsEvent, ...]:
        """The reports of all these days, from one look at the calendar."""
        ...
