import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.ports.earnings_calendar import EarningsCalendar
from evbot.ports.errors import EarningsCalendarError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FallbackEarningsCalendar:
    """The first source that answers for a day, in order (EarningsAPI, then Finnhub). Logs
    which one served and its timing counts, so the share of unknown timings shows every day.
    Raises EarningsCalendarError only when every source failed (or none is configured)."""

    sources: Sequence[tuple[str, EarningsCalendar]]

    def events_on(self, day: date) -> tuple[EarningsEvent, ...]:
        failures = []
        for name, source in self.sources:
            try:
                events = source.events_on(day)
            except EarningsCalendarError as error:
                logger.warning("earnings for %s: %s failed: %s", day, name, error)
                failures.append(f"{name}: {error}")
                continue
            counts = Counter(event.timing for event in events)
            logger.info(
                "earnings for %s from %s: %d reports (BMO %d, AMC %d, UNKNOWN %d)",
                day,
                name,
                len(events),
                counts[ReportTiming.BMO],
                counts[ReportTiming.AMC],
                counts[ReportTiming.UNKNOWN],
            )
            return events
        raise EarningsCalendarError(
            f"no earnings calendar for {day}: " + ("; ".join(failures) or "no source configured")
        )
