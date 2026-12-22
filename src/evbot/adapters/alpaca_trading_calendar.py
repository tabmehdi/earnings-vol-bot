from datetime import date, datetime, time, timedelta

from evbot.adapters.http_client import HttpRequestError, JsonGetter
from evbot.domain.market_time import NEW_YORK
from evbot.ports.errors import MarketClosedError, TradingCalendarError

FETCH_RADIUS_DAYS = 14  # longer than any US market closure, so a nearby session is always found


class AlpacaTradingCalendar:
    def __init__(self, http: JsonGetter, base_url: str, key_id: str, secret_key: str) -> None:
        self._http = http
        self._url = f"{base_url}/v2/calendar"
        self._headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret_key}
        self._sessions: dict[date, tuple[datetime, datetime]] = {}
        self._covered: set[date] = set()

    def previous_session(self, day: date) -> date:
        return self._nearest_session(day, step=-1)

    def next_session(self, day: date) -> date:
        return self._nearest_session(day, step=1)

    def sessions_between(self, start: date, end: date) -> tuple[date, ...]:
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        if not all(day in self._covered for day in days):
            self._load(start, end)
        return tuple(day for day in days if day in self._sessions)

    def open_time(self, day: date) -> datetime:
        return self._session(day)[0]

    def close_time(self, day: date) -> datetime:
        return self._session(day)[1]

    def _nearest_session(self, day: date, step: int) -> date:
        for offset in range(1, FETCH_RADIUS_DAYS + 1):
            candidate = day + timedelta(days=step * offset)
            self._load_around(candidate)
            if candidate in self._sessions:
                return candidate
        raise TradingCalendarError(f"no session within {FETCH_RADIUS_DAYS} days of {day}")

    def _session(self, day: date) -> tuple[datetime, datetime]:
        self._load_around(day)
        if day not in self._sessions:
            raise MarketClosedError(f"{day} is not a trading session")
        return self._sessions[day]

    def _load_around(self, day: date) -> None:
        if day in self._covered:
            return
        self._load(day - timedelta(days=FETCH_RADIUS_DAYS), day + timedelta(days=FETCH_RADIUS_DAYS))

    def _load(self, start: date, end: date) -> None:
        params = {"start": start.isoformat(), "end": end.isoformat()}
        try:
            rows = self._http.get(self._url, params=params, headers=self._headers)
            for row in rows:
                session = date.fromisoformat(row["date"])
                self._sessions[session] = (
                    self._in_new_york(session, row["open"]),
                    self._in_new_york(session, row["close"]),
                )
        except HttpRequestError as error:
            raise TradingCalendarError(str(error)) from error
        except (KeyError, TypeError, ValueError) as error:
            raise TradingCalendarError(f"unexpected Alpaca calendar format: {error}") from error
        if not rows and (end - start).days >= FETCH_RADIUS_DAYS:
            # No closure lasts this long: a bad answer, not a closed market.
            raise TradingCalendarError(f"Alpaca lists no session from {start} to {end}")
        self._covered.update(start + timedelta(days=i) for i in range((end - start).days + 1))

    @staticmethod
    def _in_new_york(session: date, clock_time: str) -> datetime:
        return datetime.combine(session, time.fromisoformat(clock_time), NEW_YORK)
