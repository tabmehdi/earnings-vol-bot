from datetime import date

from evbot.adapters.http_client import HttpRequestError, JsonGetter
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.ports.errors import EarningsCalendarError

# The response groups the day's reports by timing, one array per key.
TIMING_BY_GROUP = {
    "pre": ReportTiming.BMO,
    "after": ReportTiming.AMC,
    "notSupplied": ReportTiming.UNKNOWN,
}


class EarningsApiCalendar:
    """api.earningsapi.com's daily earnings calendar. The key goes in the query (the only way
    it takes one); errors name the URL without it."""

    def __init__(self, http: JsonGetter, url: str, api_key: str) -> None:
        self._http = http
        self._url = url
        self._api_key = api_key

    def events_on(self, day: date) -> tuple[EarningsEvent, ...]:
        try:
            payload = self._http.get(
                self._url, params={"date": day.isoformat(), "apikey": self._api_key}
            )
            events: dict[str, EarningsEvent] = {}
            for group, timing in TIMING_BY_GROUP.items():
                for row in payload.get(group) or []:
                    symbol = row["symbol"]
                    events.setdefault(symbol, EarningsEvent(symbol, day, timing))
            return tuple(events.values())
        except HttpRequestError as error:
            # from None: the HTTP library's own error names the full URL, key included.
            raise EarningsCalendarError(f"EarningsAPI: {error}") from None
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise EarningsCalendarError(f"unexpected EarningsAPI format: {error!r}") from error
