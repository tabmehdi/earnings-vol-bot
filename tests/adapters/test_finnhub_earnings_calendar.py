from datetime import date
from typing import Any

import pytest
from requests import Response

from evbot.adapters.finnhub_earnings_calendar import FinnhubEarningsCalendar
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.ports.errors import EarningsCalendarError
from tests.fixtures.http import SeenRequest, json_client, response

URL = "https://finnhub.test/api/v1/calendar/earnings"
DAY = date(2026, 12, 18)
TOKEN = "test-token-456"


def calendar_returning(payload: Any, status: int = 200) -> FinnhubEarningsCalendar:
    def handler(request: SeenRequest) -> Response:
        assert request.url.params == {"from": "2026-12-18", "to": "2026-12-18"}
        assert request.headers["X-Finnhub-Token"] == TOKEN
        return response(status, payload)

    return FinnhubEarningsCalendar(json_client(handler, max_retries=0), URL, TOKEN)


def row(symbol: str, hour: str | None, day: str = "2026-12-18") -> dict[str, Any]:
    return {"symbol": symbol, "date": day, "hour": hour, "epsEstimate": 1.0, "quarter": 4}


@pytest.mark.parametrize(
    ("hour", "timing"),
    [
        ("bmo", ReportTiming.BMO),
        ("amc", ReportTiming.AMC),
        ("dmh", ReportTiming.UNKNOWN),
        ("", ReportTiming.UNKNOWN),
        (None, ReportTiming.UNKNOWN),
    ],
)
def test_maps_the_report_hour(hour: str | None, timing: ReportTiming) -> None:
    events = calendar_returning({"earningsCalendar": [row("FDX", hour)]}).events_on(DAY)

    assert events == (EarningsEvent("FDX", DAY, timing),)


def test_rows_of_another_day_and_repeated_symbols_are_left_out() -> None:
    payload = {
        "earningsCalendar": [
            row("FDX", "amc"),
            row("FDX", "bmo"),
            row("NKE", "amc", day="2026-12-19"),
        ]
    }

    assert calendar_returning(payload).events_on(DAY) == (
        EarningsEvent("FDX", DAY, ReportTiming.AMC),
    )


def test_a_day_without_reports_is_empty() -> None:
    assert calendar_returning({"earningsCalendar": []}).events_on(DAY) == ()


def test_a_refused_request_is_a_calendar_error() -> None:
    with pytest.raises(EarningsCalendarError, match="Finnhub: HTTP 429"):
        calendar_returning({"error": "limit"}, status=429).events_on(DAY)
