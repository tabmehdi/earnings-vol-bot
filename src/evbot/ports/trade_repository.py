from collections.abc import Sequence
from datetime import date
from typing import Protocol

from evbot.domain.audit import CalendarPrint
from evbot.domain.events import EarningsEvent
from evbot.domain.orders import OrderTicket
from evbot.domain.scans import ScanRecord
from evbot.domain.sessions import SessionRecord
from evbot.domain.trades import Position


class TradeRepository(Protocol):
    def save_scan(self, scan: ScanRecord) -> None: ...

    def scans_on(self, day: date) -> tuple[ScanRecord, ...]:
        """Scans that started on day in New York time, oldest first."""
        ...

    def save_earnings(self, seen_on: date, events: Sequence[EarningsEvent]) -> None:
        """Every report the earnings calendar gave on seen_on; replaces that day's list."""
        ...

    def save_calendar_prints(
        self, day: date, symbols: Sequence[str], prints: Sequence[CalendarPrint]
    ) -> None:
        """The calendar prints an audit of symbols on day found: replaces those symbols'
        prints of that day (even with none), keeps the other symbols'."""
        ...

    def save_session(self, record: SessionRecord) -> None:
        """Appends one session run."""
        ...

    def save_order(self, ticket: OrderTicket) -> None:
        """Appends this state of the order; every change is kept."""
        ...

    def orders_on(self, day: date) -> tuple[OrderTicket, ...]:
        """Order states saved for orders submitted on day (New York), in saving order."""
        ...

    def order_days(self) -> tuple[date, ...]:
        """Every day with saved order states, oldest first."""
        ...

    def save_position(self, position: Position) -> None:
        """Stores the position's current state, replacing any earlier one with its id."""
        ...

    def all_positions(self) -> tuple[Position, ...]:
        """Every stored position, open or closed."""
        ...

    def open_positions(self) -> tuple[Position, ...]:
        """Positions with no exit fill yet, including those marked exit_failed."""
        ...
