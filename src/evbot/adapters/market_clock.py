import time
from datetime import datetime

from evbot.domain.market_time import NEW_YORK


class MarketClock:
    def now(self) -> datetime:
        return datetime.now(NEW_YORK)

    def wait(self, seconds: float) -> None:
        time.sleep(seconds)
