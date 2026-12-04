import pytest

from evbot.ports.errors import MarketDataError
from tests.fixtures.alpaca_server import AlpacaServer


def test_spot_is_the_iex_quote_mid() -> None:
    price, quoted_at = AlpacaServer().adapter().get_spot("AAPL")  # bid 99.90, ask 100.10

    assert price == pytest.approx(100.0)
    assert quoted_at is not None


def test_a_spot_lookup_that_fails_is_a_market_data_error() -> None:
    with pytest.raises(MarketDataError):
        AlpacaServer(status=500).adapter().get_spot("AAPL")
