from dataclasses import dataclass
from datetime import date

from evbot.domain.audit import CalendarPrint
from evbot.domain.events import EarningsEvent
from evbot.domain.marks import LegMark
from evbot.domain.orders import OrderTicket
from evbot.domain.scans import ScanRecord
from evbot.domain.sessions import SessionRecord
from evbot.domain.trades import Position


@dataclass(frozen=True, slots=True)
class EarningsList:
    """Every report the earnings calendar gave on seen_on."""

    seen_on: date
    events: tuple[EarningsEvent, ...]


@dataclass(frozen=True, slots=True)
class OrderLog:
    """Every saved state of the orders submitted on day, in saving order."""

    day: date
    tickets: tuple[OrderTicket, ...]


@dataclass(frozen=True, slots=True)
class DayPrints:
    """Every calendar print the audits of day found."""

    day: date
    prints: tuple[CalendarPrint, ...]


@dataclass(frozen=True, slots=True)
class DayMarks:
    """Every leg mark taken on day (New York), in saving order."""

    day: date
    marks: tuple[LegMark, ...]


@dataclass(frozen=True, slots=True)
class SessionLog:
    records: tuple[SessionRecord, ...]


RecordContent = EarningsList | ScanRecord | OrderLog | Position | DayPrints | DayMarks | SessionLog


@dataclass(frozen=True, slots=True)
class RecordFile:
    """One stored file, parsed: the unit the database sync copies and confirms."""

    name: str  # its path under the data folders, e.g. "trades/orders/date=2026-11-19.jsonl"
    sha256: str  # of the bytes the content was parsed from
    content: RecordContent
