import logging
import os
import threading
import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import requests

from evbot.adapters.alphavantage_calendar import AlphaVantageCalendar, FileRules
from evbot.adapters.http_client import RequestsJsonHttpClient
from evbot.config import load_config
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.ports.errors import EarningsCalendarError
from tests.fakes.ports import AdvancingClock
from tests.fixtures.http import FakeTransport, SeenRequest, response, session_on

NY = ZoneInfo("America/New_York")
MON, TUE = date(2026, 12, 21), date(2026, 12, 22)
NINE = datetime(2026, 12, 21, 9, tzinfo=NY)
KEY = "SECRETKEY123"
URL = "https://av.test/query"
HEADER = "symbol,name,reportDate,fiscalDateEnding,estimate,currency,timeOfTheDay\r\n"
FILLER = [f"F{i},FILLER {i},2027-02-04,2026-12-31,,USD," for i in range(1_100)]
REPORTS = [
    "PAYX,PAYCHEX INCORPORATED,2026-12-22,2026-11-30,1.29,USD,pre-market",
    "KBH,KB HOME,2026-12-22,2026-11-30,1.19,USD,post-market",
    'AIV,"APARTMENT, INC",2026-12-21,2026-09-30,,USD,',
    "ODD,ODD CO,2026-12-21,2026-09-30,,USD,during-market",
    "PAYX,PAYCHEX AGAIN,2026-12-22,2026-11-30,1.29,USD,",  # listed twice: the first one counts
]
EVENTS = (
    EarningsEvent("AIV", MON, ReportTiming.UNKNOWN),
    EarningsEvent("ODD", MON, ReportTiming.UNKNOWN),
    EarningsEvent("PAYX", TUE, ReportTiming.BMO),
    EarningsEvent("KBH", TUE, ReportTiming.AMC),
)
# As the service answered a bad request on 2026-12-21, with HTTP 200.
LETTERS = HEADER + "I,n,f,o,r,m,a\r\n"


def file_of(*rows: str) -> str:
    return HEADER + "".join(f"{row}\r\n" for row in rows)


GOOD = file_of(*REPORTS, *FILLER)


class Service:
    """Alpha Vantage, answering with text and a status that a test can change."""

    def __init__(
        self,
        folder: Path,
        text: str = GOOD,
        status: int = 200,
        server: str | None = None,  # a real server's address, in place of the fake transport
        max_fetch_seconds: float = 5.0,
    ) -> None:
        self.text, self.status = text, status
        self.clock = AdvancingClock(NINE)
        self.folder = folder
        self.transport = FakeTransport(self._answer)
        session = requests.Session() if server else session_on(self.transport)
        config = load_config().earnings
        self.client = RequestsJsonHttpClient(
            session, 5.0, config.max_retries, 1.0, sleep=lambda _: None
        )
        self.calendar = AlphaVantageCalendar(
            self.client,
            self.clock,
            server or URL,
            KEY,
            folder,
            FileRules(config.min_rows, config.max_bad_row_share),
            config.max_copy_age_days,
            config.reuse_minutes,
            max_fetch_seconds,
        )

    def _answer(self, request: SeenRequest) -> requests.Response:
        assert request.url.params == {
            "function": "EARNINGS_CALENDAR",
            "horizon": "3month",
            "apikey": KEY,
        }
        return response(self.status, content=self.text.encode())

    @property
    def calls(self) -> int:
        return len(self.transport.seen)

    def keep_copy(self, day: date, text: str = GOOD) -> Path:
        self.folder.mkdir(exist_ok=True)
        path = self.folder / f"{day.isoformat()}.csv"
        path.write_bytes(text.encode())
        return path


@pytest.fixture
def service(tmp_path: Path) -> Service:
    return Service(tmp_path / "earnings_calendar")


def test_one_download_gives_every_day_its_reports_and_timings(service: Service) -> None:
    assert service.calendar.events_on((MON, TUE)) == EVENTS
    assert service.calls == 1


def test_each_download_logs_the_unknown_timings_of_each_day(
    service: Service, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        service.calendar.events_on((MON, TUE))

    (record,) = caplog.records
    assert record.getMessage() == (
        "earnings calendar from Alpha Vantage: 1105 rows; "
        "2026-12-21: 2 reports, 2 UNKNOWN; 2026-12-22: 2 reports, 0 UNKNOWN"
    )


def test_the_good_file_is_kept_as_downloaded_and_the_refresh_replaces_it(service: Service) -> None:
    service.calendar.events_on((MON,))
    kept = service.folder / "2026-12-21.csv"
    assert kept.read_bytes() == GOOD.encode()

    service.clock.moment = NINE.replace(hour=15, minute=30)
    os.utime(kept, (NINE.timestamp(), NINE.timestamp()))
    service.text = file_of(*FILLER)
    assert service.calendar.events_on((MON,)) == ()

    assert kept.read_bytes() == service.text.encode()
    assert [p.name for p in service.folder.iterdir()] == ["2026-12-21.csv"]


def test_a_file_downloaded_minutes_ago_is_not_downloaded_again(service: Service) -> None:
    kept = service.keep_copy(MON)
    minutes_ago = (NINE - timedelta(minutes=9)).timestamp()
    os.utime(kept, (minutes_ago, minutes_ago))

    assert service.calendar.events_on((MON, TUE)) == EVENTS
    assert service.calls == 0

    service.clock.wait(60)
    service.calendar.events_on((MON, TUE))
    assert service.calls == 1


@pytest.mark.parametrize(
    ("text", "why"),
    [
        (LETTERS, "0 valid rows of 1"),
        ('{"Information": "rate limit of 25 requests per day"}', "wrong header"),
        ("", "empty answer"),
        (GOOD[: GOOD.rindex(",2026-12-31")], "last line is incomplete"),
        (file_of(*FILLER[:999]), "999 valid rows of 999"),
        (file_of(*FILLER, *["X,Y"] * 12), "12 malformed rows of 1112"),
    ],
    ids=["letters", "json", "empty", "truncated", "too few rows", "too many bad rows"],
)
def test_an_error_with_http_200_is_never_an_empty_calendar(
    service: Service, text: str, why: str
) -> None:
    service.text = text

    with pytest.raises(EarningsCalendarError, match=why):
        service.calendar.events_on((MON, TUE))

    assert not service.folder.exists()  # and it is not kept as a good file


def test_a_few_malformed_rows_are_skipped_with_one_warning(
    service: Service, caplog: pytest.LogCaptureFixture
) -> None:
    bad = ["X,Y", ",NO SYMBOL,2026-12-22,2026-11-30,,USD,", "BAD,BAD CO,soon,2026-11-30,,USD,"]
    service.text = file_of(*REPORTS, *bad, *FILLER)

    with caplog.at_level(logging.WARNING):
        assert service.calendar.events_on((MON, TUE)) == EVENTS

    assert [r.getMessage() for r in caplog.records] == [
        "earnings calendar: 3 malformed rows skipped"
    ]


@pytest.mark.parametrize("age_days", [0, 1, 4])
def test_a_failed_download_uses_a_recent_copy_with_a_warning(
    service: Service, caplog: pytest.LogCaptureFixture, age_days: int
) -> None:
    copied = MON - timedelta(days=age_days)
    old = (NINE - timedelta(days=age_days, hours=1)).timestamp()
    os.utime(service.keep_copy(copied), (old, old))
    service.status = 503

    with caplog.at_level(logging.WARNING):
        assert service.calendar.events_on((MON, TUE)) == EVENTS

    assert f"using the copy of {copied}" in caplog.text and "HTTP 503" in caplog.text


def test_a_failed_download_with_only_an_old_copy_is_an_error(service: Service) -> None:
    service.keep_copy(MON - timedelta(days=5))
    service.status = 503

    with pytest.raises(EarningsCalendarError, match="no copy of the last 4 days"):
        service.calendar.events_on((MON, TUE))

    assert service.calls == 2  # one retry, no more: 25 calls a day


def test_a_stray_file_in_the_folder_is_ignored(service: Service) -> None:
    os.utime(service.keep_copy(MON), (0, 0))
    (service.folder / "2026-12-21_old.csv").write_text("by hand", encoding="utf-8")
    service.status = 503

    assert service.calendar.events_on((MON, TUE)) == EVENTS


def test_a_damaged_copy_is_passed_over_for_the_one_before(service: Service) -> None:
    service.keep_copy(MON - timedelta(days=1), GOOD[:500])
    service.keep_copy(MON - timedelta(days=2))
    service.status = 503

    assert service.calendar.events_on((MON, TUE)) == EVENTS


@pytest.mark.parametrize("status", [200, 401, 503])
def test_the_key_never_reaches_a_log_or_an_error(
    service: Service, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    service.text, service.status = f"We have detected your API key as {KEY}.", status

    with caplog.at_level(logging.DEBUG), pytest.raises(EarningsCalendarError) as error:
        service.calendar.events_on((MON,))
    service.keep_copy(MON)
    os.utime(service.folder / "2026-12-21.csv", (0, 0))
    service.calendar.events_on((MON,))

    ours = "".join(r.getMessage() for r in caplog.records if r.name.startswith("evbot"))
    assert KEY not in str(error.value) and KEY not in ours


def test_a_copy_that_cannot_be_kept_does_not_lose_the_download(
    service: Service, caplog: pytest.LogCaptureFixture
) -> None:
    service.folder.write_text("a file where the folder should be", encoding="utf-8")

    assert service.calendar.events_on((MON, TUE)) == EVENTS
    assert "could not keep the earnings calendar copy" in caplog.text


# Against a real local server: only real sockets show a slow or broken answer

CAP = 0.5
LATE = file_of(*FILLER)  # a good file, but not the one kept as a copy


class TroubledServer(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        trouble = self.path.partition("?")[0].strip("/")
        head = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n" % len(LATE)
        try:
            if trouble == "slow-headers":
                self._drip(head)
            elif trouble == "slow-body":
                self.wfile.write(head + b"\r\n")
                self._drip(LATE.encode())
            elif trouble == "late":
                time.sleep(2 * CAP)
                self.wfile.write(head + b"\r\n" + LATE.encode())
            elif trouble == "corrupt-gzip":
                gzip = b"Content-Encoding: gzip\r\nContent-Length: 9\r\n\r\n"
                self.wfile.write(b"HTTP/1.1 200 OK\r\n" + gzip + b"not gzip!")
            elif trouble == "redirects":
                there = f"Location: /redirects?apikey={KEY}\r\nContent-Length: 0\r\n"
                # Announced, or requests may reuse the closed connection for the next redirect.
                close = b"Connection: close\r\n\r\n"
                self.wfile.write(b"HTTP/1.1 302 Found\r\n" + there.encode() + close)
        except OSError:
            pass  # the client gave up

    def _drip(self, content: bytes) -> None:
        for byte in content[:50]:  # ten seconds: far past the cap
            self.wfile.write(bytes([byte]))
            time.sleep(0.2)


@pytest.fixture
def server() -> Iterator[str]:
    running = ThreadingHTTPServer(("127.0.0.1", 0), TroubledServer)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{running.server_port}"
    running.shutdown()
    running.server_close()


def with_yesterdays_copy(folder: Path, address: str) -> Service:
    service = Service(folder, server=address, max_fetch_seconds=CAP)
    service.keep_copy(MON - timedelta(days=1))
    return service


@pytest.mark.parametrize("trouble", ["slow-body", "slow-headers"])
def test_a_server_sending_byte_by_byte_costs_at_most_the_cap(
    tmp_path: Path, server: str, caplog: pytest.LogCaptureFixture, trouble: str
) -> None:
    service = with_yesterdays_copy(tmp_path, f"{server}/{trouble}")
    started = time.monotonic()

    assert service.calendar.events_on((MON, TUE)) == EVENTS

    assert time.monotonic() - started < CAP + 1
    assert "no complete answer in 0.5 s" in caplog.text


def test_without_a_copy_a_slow_server_is_a_calendar_error(tmp_path: Path, server: str) -> None:
    service = Service(tmp_path, server=f"{server}/slow-body", max_fetch_seconds=CAP)

    with pytest.raises(EarningsCalendarError, match="no complete answer"):
        service.calendar.events_on((MON,))


def test_an_answer_that_comes_after_the_cap_changes_no_file(
    tmp_path: Path, server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = with_yesterdays_copy(tmp_path, f"{server}/late")
    os.utime(service.keep_copy(MON), (0, 0))  # today's, from the morning
    late: list[str] = []
    get_text = service.client.get_text
    monkeypatch.setattr(service.client, "get_text", lambda *a, **k: late.append(get_text(*a, **k)))
    others = set(threading.enumerate())
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}

    assert service.calendar.events_on((MON, TUE)) == EVENTS
    for thread in set(threading.enumerate()) - others:
        if thread.name == "earnings-download":
            thread.join(5)

    assert late == [LATE]  # the good file did arrive, too late
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize(
    ("trouble", "error"),
    [("corrupt-gzip", "ContentDecodingError"), ("redirects", "TooManyRedirects")],
)
def test_any_requests_error_uses_the_copy_and_never_shows_the_url(
    tmp_path: Path, server: str, caplog: pytest.LogCaptureFixture, trouble: str, error: str
) -> None:
    service = with_yesterdays_copy(tmp_path, f"{server}/{trouble}")

    assert service.calendar.events_on((MON, TUE)) == EVENTS

    ours = "".join(r.getMessage() for r in caplog.records if r.name.startswith("evbot"))
    assert f"download failed ({error}); using the copy" in ours
    assert KEY not in ours and "apikey" not in ours
