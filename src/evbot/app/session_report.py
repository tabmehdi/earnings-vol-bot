from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from evbot.app.scanner import spread_locks
from evbot.domain.market_time import NEW_YORK
from evbot.domain.orders import OrderStatus, OrderTicket
from evbot.ports.trade_repository import TradeRepository


@dataclass(frozen=True, slots=True)
class SessionCounts:
    scans: int
    candidates: int  # RECOMMENDED in the day's latest scheduled scan
    orders_sent: int  # every broker submit and replace (none since simulated fills)
    fills: int  # entries and exits filled that day


def count_day(repository: TradeRepository, day: date) -> SessionCounts:
    """The day so far, from what was saved, so a restarted session reports the whole day."""
    scans = repository.scans_on(day)
    orders: Sequence[OrderTicket] = repository.orders_on(day)
    fills = [
        fill
        for position in repository.all_positions()
        for fill in (position.entry, position.exit)
        if fill is not None and fill.filled_at.astimezone(NEW_YORK).date() == day
    ]
    return SessionCounts(
        len(scans),
        len(spread_locks(scans)),
        sum(o.status is OrderStatus.PENDING for o in orders),
        len(fills),
    )
