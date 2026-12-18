from datetime import date

from evbot.adapters.http_client import HttpRequestError, JsonGetter
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.ports.errors import EarningsCalendarError

# "dmh" (during market hours) and the empty hour of small names are not a known timing.
TIMING_BY_HOUR = {"bmo": ReportTiming.BMO, "amc": ReportTiming.AMC}


class FinnhubEarningsCalendar:
    """finnhub.io's earnings calendar, one day at a time. The token goes in a header, so it
    stays out of every URL."""

    def __init__(self, http: JsonGetter, url: str, token: str) -> None:
        self._http = http
        self._url = url
        self._headers = {"X-Finnhub-Token": token}

    def events_on(self, day: date) -> tuple[EarningsEvent, ...]:
        try:
            payload = self._http.get(
                self._url,
                params={"from": day.isoformat(), "to": day.isoformat()},
                headers=self._headers,
            )
            events: dict[str, EarningsEvent] = {}
            for row in payload.get("earningsCalendar") or []:
                if row.get("date") != day.isoformat():
                    continue
                timing = TIMING_BY_HOUR.get(row.get("hour") or "", ReportTiming.UNKNOWN)
                events.setdefault(row["symbol"], EarningsEvent(row["symbol"], day, timing))
            return tuple(events.values())
        except HttpRequestError as error:
            raise EarningsCalendarError(f"Finnhub: {error}") from error
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise EarningsCalendarError(f"unexpected Finnhub format: {error!r}") from error
