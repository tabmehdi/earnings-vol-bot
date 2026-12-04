from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from evbot.app.scanner import spread_locks
from evbot.domain.orders import OrderStatus, OrderTicket
from evbot.ports.trade_repository import TradeRepository


@dataclass(frozen=True, slots=True)
class SessionCounts:
    scans: int
    candidates: int  # RECOMMENDED in the day's latest scheduled scan
    orders_sent: int  # every submit and replace (each writes one pending record)
    fills: int  # orders with a fill


def count_day(repository: TradeRepository, day: date) -> SessionCounts:
    """The day so far, from what was saved, so a restarted session reports the whole day."""
    scans = repository.scans_on(day)
    orders: Sequence[OrderTicket] = repository.orders_on(day)
    return SessionCounts(
        len(scans),
        len(spread_locks(scans)),
        sum(o.status is OrderStatus.PENDING for o in orders),
        len({o.client_order_id for o in orders if o.filled_quantity}),
    )
