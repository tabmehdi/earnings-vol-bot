import logging
from dataclasses import dataclass
from datetime import date

import pytest

from evbot.app.earnings_sources import FallbackEarningsCalendar
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.ports.errors import EarningsCalendarError

DAY = date(2026, 12, 18)
FDX = EarningsEvent("FDX", DAY, ReportTiming.AMC)
NKE = EarningsEvent("NKE", DAY, ReportTiming.UNKNOWN)


@dataclass
class Source:
    events: tuple[EarningsEvent, ...] = ()
    fails: bool = False
    asked: int = 0

    def events_on(self, day: date) -> tuple[EarningsEvent, ...]:
        self.asked += 1
        if self.fails:
            raise EarningsCalendarError("HTTP 503 from https://source.test")
        return self.events


def test_the_first_source_that_answers_is_used_and_the_next_is_not_asked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    primary, fallback = Source((FDX, NKE)), Source()
    calendar = FallbackEarningsCalendar((("EarningsAPI", primary), ("Finnhub", fallback)))

    with caplog.at_level(logging.INFO):
        events = calendar.events_on(DAY)

    assert events == (FDX, NKE) and fallback.asked == 0
    logged = "earnings for 2026-12-18 from EarningsAPI: 2 reports (BMO 0, AMC 1, UNKNOWN 1)"
    assert logged in caplog.text


def test_a_failing_source_falls_back_to_the_next() -> None:
    primary, fallback = Source(fails=True), Source((FDX,))
    calendar = FallbackEarningsCalendar((("EarningsAPI", primary), ("Finnhub", fallback)))

    assert calendar.events_on(DAY) == (FDX,)
    assert primary.asked == fallback.asked == 1


def test_every_source_failing_is_one_error_naming_them_all() -> None:
    sources = (("EarningsAPI", Source(fails=True)), ("Finnhub", Source(fails=True)))

    with pytest.raises(EarningsCalendarError, match=r"EarningsAPI: HTTP 503.*Finnhub: HTTP 503"):
        FallbackEarningsCalendar(sources).events_on(DAY)


def test_no_source_configured_is_an_error() -> None:
    with pytest.raises(EarningsCalendarError, match="no source configured"):
        FallbackEarningsCalendar(()).events_on(DAY)
