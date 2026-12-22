<h1 align="center">Earnings Volatility Bot</h1>

<p align="center">
  An options trading bot that targets the drop in implied volatility after earnings, using calendar spreads.<br>
  It runs unattended on a small cloud VM, on a simulated paper account.
</p>

<p align="center">
  <a href="https://github.com/tabmehdi/earnings-vol-bot/actions/workflows/ci.yml"><img src="https://github.com/tabmehdi/earnings-vol-bot/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.12-blue" alt="Python 3.12">
  <img src="https://img.shields.io/badge/mypy-strict-blue" alt="mypy strict">
  <img src="https://img.shields.io/badge/lint-ruff-261230" alt="ruff">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="MIT license"></a>
</p>

> Personal project. It never sends a real order: fills are simulated from live quotes, and nothing here is financial advice.

## What it does
Options tend to get expensive right before earnings, because the market prices in a big move. Once the report is out, that implied volatility usually drops quickly, and a long calendar spread (selling the near expiry and buying a later one) is one way to profit from the drop.

Every trading day the bot pulls the earnings calendar, scores each stock on volume, implied vs realized volatility and the shape of the term structure, and opens a calendar on the best candidates about 15 minutes before the close. It closes them 15 minutes into the next session, after the report. Fills are simulated at a price model based on the live bid-ask spread, plus commissions. Every decision is logged to local files, copied to Postgres within seconds and backed up every weekday.

```mermaid
flowchart LR
    A[Earnings calendar] --> B[Scan + filters]
    B --> C[Simulated fill<br/>entry before the close]
    C --> D[Exit next morning]
    D --> E[(JSONL records)]
    E --> F[(Postgres sync)]
    F --> G[Daily backup]
```

## Highlights
- About 720 unit tests, 19 more that run against a real Postgres in CI, and 7 integration tests against the live APIs.
- mypy in strict mode and ruff on every commit, plus 3 import-linter contracts that fail the build if a layer imports something it shouldn't.
- Running unattended on a Google Cloud e2-micro since November. One systemd timer runs the trading day (exits, scan, entries), and separate timers run a 15-minute safety sync to Postgres, the end-of-day quote audit and the weekday backup.
- Recovers from crashes mid-session. A fill is final once its position file is written (an atomic replace), and a restarted session never opens or closes the same position twice.
- Weekday backups to Cloud Storage: a `pg_dump` of the database and mirrors of the option-chain snapshots and the daily earnings calendars. The restore procedure is tested end to end on a migrated test database.
- The fakes used in unit tests run through the same contract tests as the real adapters, so they stay consistent with each other.

## Architecture
```mermaid
flowchart LR
    main["main_live / main_sync<br/>(wiring)"]
    subgraph edge["Adapters"]
        adapters["Alpaca, Alpha Vantage, FRED<br/>JSONL, Parquet, Postgres"]
    end
    subgraph core["Core, no I/O"]
        app["App services<br/>Scanner, TradingBot"]
        ports["Ports<br/>interfaces"]
        strategy["Strategy<br/>filters, sizing, fill model"]
        domain["Domain<br/>immutable objects"]
    end
    main --> adapters
    main --> app
    adapters -- implement --> ports
    app --> ports
    app --> strategy
    strategy --> domain
```
I used a ports and adapters architecture. The domain and strategy code is plain Python with no I/O, the app services only depend on interfaces, and everything that touches the network or the disk lives in `adapters/`. Even the current time comes in through a `Clock` interface. This means the backtester I'm building later can run the same `TradingBot` against historical quotes and a simulated clock, instead of a second copy of the strategy. The arrows show which part depends on which, and import-linter enforces that direction in CI.

## Design choices
- **Local files are the source of truth, and Postgres is a replica.** The bot never reads the database, so a Supabase outage has no effect on trading. A background thread in the session copies each file it writes within seconds, in one transaction together with its checksum; a sync job every 15 minutes catches anything missed, and both pick up whatever a failed copy left behind.
- **Fills are simulated, from live quotes.** I'm testing the strategy, not order execution, so the bot no longer sends orders. Each leg fills at its mid plus or minus a share (alpha) of its half-spread: 0.55 for tight quotes, 0.65 for medium, 0.75 for wide ones. A calendar gets a 0.8 package discount on that cost, and every leg pays 0.65 per contract in commission. The table is versioned, and every position records which version priced it, so results can be recomputed later at any alpha from the stored quotes. The earlier Alpaca paper fills stay in the records under their own tag.
- **Quotes are checked before they price a fill.** A stale quote, no bid on the leg being sold, no ask on the leg being bought, or a close whose natural price is under 10% of its mid (a real paper exit once saw 0.01 against a mid of 0.67) is fetched again a minute later. An entry that never gets a good quote is skipped. An exit keeps retrying until 5 minutes before the close. If the short leg expires that day, it is valued at its intrinsic price and the long leg is sold at its last good quote.
- **A calendar with no value left closes for a debit.** When both legs end up deep in the money, the model price of the close can be negative, and the position is closed anyway rather than held for a credit that will never come.
- **A calendar outage never stops the session.** The earnings calendar comes from Alpha Vantage as one file, downloaded at 9:00 and again at 15:30. The service sends some errors as normal answers, so a file only counts if its header, its rows and its size are right. Each day's file is kept: after a failed download the newest one up to 4 days old is used, and they will show how accurate the predicted dates were. A report with no timing is never traded. With no calendar at all, the day has no scan, but the exits still run. I changed this after the old source started blocking the VM and the session crashed into a restart loop.
- **The 15:35 scan locks the contracts.** It picks the exact strikes and expiries, and the re-checks right before entry reuse them, so quote noise between two scans can't change the contracts after the decision is made.

## Current status
Paper fills are not real fills, so the Alpaca paper period mainly validated the plumbing (scan, orders, exits, records, recovery). From mid-December the session fills at a spread-based price model instead, to measure the strategy itself.

- 15 entry attempts since Nov 16, 5 filled, and the bot opened and closed all 5 on its own.
- On those 5 trades: +$508 at mid prices, but -$3,830 at Alpaca's paper fills. That gap is execution cost, which is why the fill model charges part of the spread on every leg.

The backtester (Phase 9) will decide whether this ever moves beyond paper trading.

| Phase | | |
|---|---|---|
| 0–5 | Domain, strategy, adapters, scanner, paper trading | done |
| 6 | Postgres replica, sync job, daily backup | done |
| 6.5 | Simulated fills from live quotes, replacing Alpaca paper orders | done |
| 7 | Telegram notifications | next |
| 8 | Dashboard (read-only access to the database) | planned |
| 9 | Backtester and cost model, the go/no-go | planned |

## Tech stack
| Area | Tools |
|---|---|
| Language | Python 3.12, uv |
| Quality | pytest, mypy (strict), ruff, import-linter, GitHub Actions |
| Market data | Alpaca (option quotes, price history, trading calendar), Alpha Vantage earnings calendar, FRED rates |
| Storage | JSONL, Parquet (pyarrow), Postgres 17 on Supabase (psycopg 3) |
| Ops | Google Cloud e2-micro VM, systemd timers, Cloud Storage |

## Quick start
```bash
uv sync
cp .env.example .env        # ALPACA_API_KEY, ALPACA_SECRET_KEY, ALPHAVANTAGE_API_KEY
uv run pytest -m "not integration"
uv run python -m evbot.main_live preview --limit 10   # scans real earnings tickers, never trades
```

## Project layout
```
src/evbot/
  domain/     immutable domain objects
  strategy/   metrics, filters, verdict, selection, sizing, fill model
  ports/      interfaces to the outside world
  app/        Scanner, TradingBot, PaperAccount
  adapters/   Alpaca, Alpha Vantage, FRED, JSONL, Parquet, Postgres
migrations/   Postgres schema
scripts/      VM installer, daily backup
```

The strategy idea comes from a public earnings-calendar strategy. MIT license.
