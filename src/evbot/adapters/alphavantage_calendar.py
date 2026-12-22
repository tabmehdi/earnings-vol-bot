import csv
import io
import logging
import os
import queue
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import requests

from evbot.adapters.http_client import HttpRequestError, TextGetter
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.market_time import NEW_YORK
from evbot.ports.clock import Clock
from evbot.ports.errors import EarningsCalendarError

logger = logging.getLogger(__name__)

HEADER = [
    "symbol",
    "name",
    "reportDate",
    "fiscalDateEnding",
    "estimate",
    "currency",
    "timeOfTheDay",
]
# A blank or any other value is UNKNOWN, which is never traded.
TIMING_BY_TEXT = {"pre-market": ReportTiming.BMO, "post-market": ReportTiming.AMC}


@dataclass(frozen=True, slots=True)
class CalendarFile:
    events: tuple[EarningsEvent, ...]
    skipped: int  # malformed rows


@dataclass(frozen=True, slots=True)
class FileRules:
    """What a download must pass: the service answers its errors with HTTP 200, some even as
    a CSV with the right header and one row of single letters."""

    min_rows: int
    max_bad_row_share: float

    def parse(self, text: str) -> CalendarFile:
        """Raises ValueError saying why the file is refused."""
        try:
            header, *rows = csv.reader(io.StringIO(text, newline=""))
        except csv.Error as error:
            raise ValueError(f"not a CSV: {error}") from error
        except ValueError:
            raise ValueError("empty answer") from None
        if header != HEADER:
            raise ValueError("wrong header")
        if not text.endswith("\n"):
            raise ValueError("the last line is incomplete")
        events = tuple(event for row in rows if (event := _event(row)) is not None)
        bad = len(rows) - len(events)
        if len(events) < self.min_rows:
            raise ValueError(f"{len(events)} valid rows of {len(rows)}, under {self.min_rows}")
        if bad > self.max_bad_row_share * len(rows):
            raise ValueError(f"{bad} malformed rows of {len(rows)}")
        return CalendarFile(events, bad)


def _event(row: Sequence[str]) -> EarningsEvent | None:
    if len(row) != len(HEADER) or not row[0].strip():
        return None
    try:
        day = date.fromisoformat(row[2])
    except ValueError:
        return None
    return EarningsEvent(row[0].strip(), day, TIMING_BY_TEXT.get(row[6], ReportTiming.UNKNOWN))


class AlphaVantageCalendar:
    """Alpha Vantage's earnings calendar: one CSV download covers every date of the next three
    months. The day's last good file is kept as <folder>/<date>.csv, to measure later how
    accurate the predicted dates were. When a download fails, the newest copy of at most
    max_copy_age_days stands in for it."""

    def __init__(
        self,
        http: TextGetter,
        clock: Clock,
        url: str,
        api_key: str | None,
        folder: Path,
        rules: FileRules,
        max_copy_age_days: int,
        reuse_minutes: float,
        max_fetch_seconds: float,
    ) -> None:
        """http must be the calendar's own: an abandoned download may still be using it while
        the session goes on."""
        self._http = http
        self._clock = clock
        self._url = url
        self._api_key = api_key
        self._folder = folder
        self._rules = rules
        self._max_copy_age_days = max_copy_age_days
        self._reuse_seconds = reuse_minutes * 60
        self._max_fetch_seconds = max_fetch_seconds

    def events_on(self, days: Sequence[date]) -> tuple[EarningsEvent, ...]:
        found, source = self._calendar()
        if found.skipped:
            logger.warning("earnings calendar: %d malformed rows skipped", found.skipped)
        listed: dict[date, dict[str, EarningsEvent]] = {day: {} for day in days}
        for event in found.events:
            if event.report_date in listed:
                listed[event.report_date].setdefault(event.symbol, event)
        logger.info(
            "earnings calendar from %s: %d rows; %s",
            source,
            len(found.events),
            "; ".join(
                f"{day}: {len(events)} reports, "
                f"{sum(e.timing is ReportTiming.UNKNOWN for e in events.values())} UNKNOWN"
                for day, events in listed.items()
            ),
        )
        return tuple(event for events in listed.values() for event in events.values())

    def _calendar(self) -> tuple[CalendarFile, str]:
        now = self._clock.now()
        today = now.astimezone(NEW_YORK).date()
        path = self._path(today)
        # A restarted session or a preview spends no call of the daily limit on a fresh file.
        if path.exists() and 0 <= now.timestamp() - path.stat().st_mtime < self._reuse_seconds:
            recent = self._copy(path)
            if recent is not None:
                return recent, "today's recent download"
        try:
            text, found = self._download()
        except (HttpRequestError, ValueError) as error:
            return self._newest_copy(today, str(error))
        self._save(path, text)
        return found, "Alpha Vantage"

    def _download(self) -> tuple[str, CalendarFile]:
        if not self._api_key:
            raise ValueError("no ALPHAVANTAGE_API_KEY")
        text = self._fetch(self._api_key)
        try:
            return text, self._rules.parse(text)
        except ValueError as error:
            # The service can repeat the key in its messages: never let it reach a log.
            shown = " ".join(text.replace(self._api_key, "***").split())[:200]
            raise ValueError(f"{error}: {shown!r}") from None

    def _fetch(self, api_key: str) -> str:
        """The answer, or an error once max_fetch_seconds have passed, retry included. The
        HTTP timeout only limits each read, so a server sending a few bytes at a time could
        hold up the exits for hours. The thread only hands over its answer: when that comes
        too late, nobody reads it, and nothing is saved."""
        answers: queue.SimpleQueue[str | Exception] = queue.SimpleQueue()
        params = {"function": "EARNINGS_CALENDAR", "horizon": "3month", "apikey": api_key}

        def download() -> None:
            try:
                answers.put(self._http.get_text(self._url, params=params))
            except Exception as error:  # raised again below, in the session's thread
                answers.put(error)

        threading.Thread(target=download, name="earnings-download", daemon=True).start()
        try:
            answer = answers.get(timeout=self._max_fetch_seconds)
        except queue.Empty:
            raise ValueError(f"no complete answer in {self._max_fetch_seconds:g} s") from None
        if isinstance(answer, requests.RequestException):
            # Only its type: the message can hold the full URL, key included.
            raise ValueError(type(answer).__name__) from None
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _newest_copy(self, today: date, problem: str) -> tuple[CalendarFile, str]:
        for age in range(self._max_copy_age_days + 1):
            path = self._path(today - timedelta(days=age))
            found = self._copy(path) if path.exists() else None
            if found is not None:
                logger.warning(
                    "earnings calendar download failed (%s); using the copy of %s",
                    problem,
                    path.stem,
                )
                return found, f"the copy of {path.stem}"
        raise EarningsCalendarError(
            f"Alpha Vantage: {problem}; no copy of the last {self._max_copy_age_days} days"
        )

    def _path(self, day: date) -> Path:
        return self._folder / f"{day.isoformat()}.csv"

    def _copy(self, path: Path) -> CalendarFile | None:
        try:
            return self._rules.parse(path.read_bytes().decode("utf-8"))
        except (OSError, ValueError) as error:
            logger.warning("earnings calendar copy %s is unusable: %s", path, error)
            return None

    def _save(self, path: Path, text: str) -> None:
        temporary = path.with_suffix(".tmp")
        try:
            self._folder.mkdir(parents=True, exist_ok=True)
            temporary.write_bytes(text.encode("utf-8"))
            os.replace(temporary, path)
        except OSError as error:  # the download itself is good: the day goes on
            logger.warning("could not keep the earnings calendar copy %s: %r", path, error)
