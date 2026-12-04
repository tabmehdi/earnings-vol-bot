from dataclasses import dataclass
from datetime import date, datetime


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """One run of the trading session. The counts are the whole day so far (a restarted run
    reports the day, not just itself); errors are this run's ERROR log records.

    status: finished, failed, config_error or already_running.
    """

    day: date
    started_at: datetime
    finished_at: datetime
    status: str
    equity: float | None
    scans: int
    candidates: int
    orders_sent: int
    fills: int
    errors: int
