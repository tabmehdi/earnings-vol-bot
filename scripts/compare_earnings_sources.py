"""One-off: compares EarningsAPI and Finnhub with the Nasdaq lists the bot saved, per day.

Run from the repository on the VM (it reads data/signals/earnings/ and the keys in .env):
    .venv/bin/python scripts/compare_earnings_sources.py 2026-12-08 2026-12-09 2026-12-10

For each day: how many reports each source lists, how many it shares with Nasdaq, what only
one side has, and how the BMO/AMC/UNKNOWN timing of the shared symbols agrees. Two calls per
day (one per source).
"""

import json
import os
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

from evbot.adapters.earningsapi_calendar import EarningsApiCalendar
from evbot.adapters.finnhub_earnings_calendar import FinnhubEarningsCalendar
from evbot.config import load_config
from evbot.main_live import build_http
from evbot.ports.earnings_calendar import EarningsCalendar
from evbot.ports.errors import EarningsCalendarError

Timings = dict[str, str]  # symbol -> "bmo", "amc" or "unknown"


@dataclass(frozen=True, slots=True)
class Comparison:
    listed: int
    common: int
    only_reference: tuple[str, ...]
    only_other: tuple[str, ...]
    timing_agrees: int
    timing_pairs: Counter[tuple[str, str]]  # (reference timing, other timing) on common symbols


def compare(reference: Timings, other: Timings) -> Comparison:
    common = reference.keys() & other.keys()
    pairs = Counter((reference[s], other[s]) for s in common)
    return Comparison(
        len(other),
        len(common),
        tuple(sorted(reference.keys() - other.keys())),
        tuple(sorted(other.keys() - reference.keys())),
        sum(count for (a, b), count in pairs.items() if a == b),
        pairs,
    )


def nasdaq_reports(earnings_dir: Path, day: date) -> Timings:
    """The day's reports from the lists saved up to four days before (a BMO report is in the
    previous session's list); a later list's timing wins."""
    found: Timings = {}
    for back in range(4, -1, -1):
        path = earnings_dir / f"seen={(day - timedelta(days=back)).isoformat()}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row["report_date"] == day.isoformat():
                found[row["symbol"]] = row["timing"]
    return found


def report(day: date, name: str, reference: Timings, other: Timings) -> str:
    c = compare(reference, other)
    pairs = ", ".join(f"{a}->{b} {n}" for (a, b), n in sorted(c.timing_pairs.items()) if a != b)
    return (
        f"{day} {name}: {c.listed} listed, Nasdaq {len(reference)}, common {c.common}; "
        f"only Nasdaq {len(c.only_reference)} {list(c.only_reference[:8])}; "
        f"only {name} {len(c.only_other)} {list(c.only_other[:8])}; "
        f"timing agrees {c.timing_agrees}/{c.common}; differs: {pairs or 'none'}"
    )


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    days = [date.fromisoformat(text) for text in argv]
    load_dotenv(".env")
    config = load_config()
    market, earnings = config.market_data, config.earnings
    sources: list[tuple[str, EarningsCalendar]] = []
    with requests.Session() as session:
        http = build_http(market, session, earnings.requests_per_minute)
        if key := os.environ.get("EARNINGSAPI_KEY"):
            sources.append(
                ("EarningsAPI", EarningsApiCalendar(http, earnings.earningsapi_url, key))
            )
        if key := os.environ.get("FINNHUB_API_KEY"):
            sources.append(("Finnhub", FinnhubEarningsCalendar(http, earnings.finnhub_url, key)))
        if not sources:
            print("set EARNINGSAPI_KEY or FINNHUB_API_KEY in .env")
            return 2
        earnings_dir = Path(config.storage.signals_dir) / "earnings"
        for day in days:
            reference = nasdaq_reports(earnings_dir, day)
            for name, source in sources:
                try:
                    events = source.events_on(day)
                except EarningsCalendarError as error:
                    print(f"{day} {name}: failed: {error}")
                    continue
                other = {e.symbol: e.timing.value for e in events}
                print(report(day, name, reference, other))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
