from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from evbot.domain.signals import LegPrices
from evbot.domain.spreads import CalendarSpread


class MarkPurpose(Enum):
    EXIT_REJECTED = "exit_rejected"  # an exit's quote the quote check refused; reason says why
    ENTRY_MARK = "entry_mark"  # every spread the day's scheduled scan built, after the entries
    EXIT_MARK = "exit_mark"  # every spread the previous session's scan built, after the exits


@dataclass(frozen=True, slots=True)
class LegMark:
    """Both legs of a calendar at one moment, for the records and Phase 9. A leg is None when
    it had no quote (a failed fetch leaves both None, with the error as reason)."""

    taken_at: datetime
    purpose: MarkPurpose
    spread: CalendarSpread
    front: LegPrices | None
    back: LegPrices | None
    spot: float | None = None
    reason: str = ""
    signal_id: str = ""  # the scheduled scan's signal (entry and exit marks)
    position_id: str = ""  # the position whose exit quote was refused

    def __post_init__(self) -> None:
        if self.taken_at.utcoffset() is None:
            raise ValueError("taken_at must be timezone-aware")
