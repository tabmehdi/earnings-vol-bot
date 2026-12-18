from datetime import date
from typing import Any

import pytest
from requests import Response

from evbot.adapters.earningsapi_calendar import EarningsApiCalendar
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.ports.errors import EarningsCalendarError
from tests.fixtures.http import SeenRequest, json_client, response

URL = "https://earningsapi.test/v2/calendar/earnings"
DAY = date(2026, 12, 18)
KEY = "test-key-123"


def calendar_returning(payload: Any, status: int = 200) -> EarningsApiCalendar:
    def handler(request: SeenRequest) -> Response:
        assert request.url.params == {"date": "2026-12-18", "apikey": KEY}
        return response(status, payload)

    return EarningsApiCalendar(json_client(handler, max_retries=0), URL, KEY)


def row(symbol: str) -> dict[str, Any]:
    return {"symbol": symbol, "name": symbol, "epsEstimate": 1.2, "eps": None}


def test_each_group_gives_its_timing() -> None:
    payload = {
        "date": "2026-12-18",
        "pre": [row("AAMI")],
        "after": [row("ACCO")],
        "notSupplied": [row("ABEV")],
    }

    events = calendar_returning(payload).events_on(DAY)

    assert events == (
        EarningsEvent("AAMI", DAY, ReportTiming.BMO),
        EarningsEvent("ACCO", DAY, ReportTiming.AMC),
        EarningsEvent("ABEV", DAY, ReportTiming.UNKNOWN),
    )


def test_a_symbol_listed_twice_keeps_its_first_timing() -> None:
    payload = {"date": "2026-12-18", "pre": [row("FDX")], "notSupplied": [row("FDX")]}

    assert calendar_returning(payload).events_on(DAY) == (
        EarningsEvent("FDX", DAY, ReportTiming.BMO),
    )


def test_a_day_without_reports_is_empty() -> None:
    payload = {"date": "2026-12-19", "pre": [], "after": None, "notSupplied": []}

    assert calendar_returning(payload).events_on(DAY) == ()


def test_a_refused_request_is_a_calendar_error_without_the_key() -> None:
    with pytest.raises(EarningsCalendarError) as error:
        calendar_returning({"error": "Invalid API key"}, status=401).events_on(DAY)

    assert "401" in str(error.value) and KEY not in str(error.value)
    assert error.value.__cause__ is None and error.value.__suppress_context__


def test_an_unexpected_answer_is_a_calendar_error() -> None:
    with pytest.raises(EarningsCalendarError, match="unexpected EarningsAPI format"):
        calendar_returning({"pre": [{"name": "no symbol"}]}).events_on(DAY)
