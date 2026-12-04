import logging
from datetime import timedelta

import pytest

from evbot.app.market_snapshot import MarketSnapshots
from evbot.domain.options import OptionQuote
from tests.app.test_execution import BACK, FRONT, QUOTES, SPREAD, START
from tests.fakes.ports import AdvancingClock, FakeMarketData

FAR = START + timedelta(minutes=10)


def snapshots(market: FakeMarketData) -> MarketSnapshots:
    return MarketSnapshots(market, AdvancingClock(START), budget_seconds=6.0)


def test_a_snapshot_has_both_legs_and_the_spot() -> None:
    taken = snapshots(FakeMarketData({}, {}, leg_quotes=dict(QUOTES), spot=101.0)).take(SPREAD, FAR)

    assert taken.front is not None and (taken.front.bid, taken.front.ask) == (1.00, 1.20)
    assert taken.back is not None and taken.back.mid == pytest.approx(3.20)
    assert (taken.spot, taken.fetched_at) == (101.0, START)


def test_an_expired_front_still_gives_the_back() -> None:
    only_back: dict = {BACK: QUOTES[BACK]}
    taken = snapshots(FakeMarketData({}, {}, leg_quotes=only_back)).take(SPREAD, FAR)

    assert taken.front is None and taken.back is not None


def test_failures_become_none_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        taken = snapshots(FakeMarketData({}, {}, spot_fails=True)).take(SPREAD, FAR)

    assert (taken.front, taken.back, taken.spot) == (None, None, None)
    assert "snapshot" in caplog.text


def test_no_call_is_made_when_the_budget_would_pass_the_deadline() -> None:
    market = FakeMarketData({}, {}, leg_quotes=dict(QUOTES))

    taken = snapshots(market).take(SPREAD, START + timedelta(seconds=5))

    assert (taken.front, taken.back, taken.spot) == (None, None, None)


def test_quotes_are_kept_as_leg_prices() -> None:
    quote: OptionQuote = QUOTES[FRONT]
    taken = snapshots(FakeMarketData({}, {}, leg_quotes=dict(QUOTES))).take(SPREAD, FAR)

    assert taken.front is not None and taken.front.quoted_at == quote.quoted_at
