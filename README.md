<h1 align="center">Earnings Volatility Bot</h1>

<p align="center">
  An options trading bot that targets the drop in implied volatility after earnings, using calendar spreads.<br>
  It runs unattended on a small cloud VM, on a paper account.
</p>

<p align="center">
  <a href="https://github.com/tabmehdi/earnings-vol-bot/actions/workflows/ci.yml"><img src="https://github.com/tabmehdi/earnings-vol-bot/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.12-blue" alt="Python 3.12">
  <img src="https://img.shields.io/badge/mypy-strict-blue" alt="mypy strict">
  <img src="https://img.shields.io/badge/lint-ruff-261230" alt="ruff">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="MIT license"></a>
</p>

> Personal project. It only trades on a paper account, and nothing here is financial advice.

## What it does
Options tend to get expensive right before earnings, because the market prices in a big move. Once the report is out, that implied volatility usually drops quickly, and a long calendar spread (selling the near expiry and buying a later one) is one way to profit from the drop.

Every trading day the bot pulls the earnings calendar, scores each stock on volume, implied vs realized volatility and the shape of the term structure, and opens a calendar on the best candidates about 15 minutes before the close. It closes them the next morning, after the report. Every decision is logged to local files, copied to Postgres in the evening and backed up once a week.

```mermaid
flowchart LR
    A[Earnings calendar] --> B[Scan + filters]
    B --> C[Limit-order walk<br/>entry before the close]
    C --> D[Exit next morning]
    D --> E[(JSONL records)]
    E --> F[(Postgres sync)]
    F --> G[Weekly backup]
```

## Highlights
- About 800 unit tests, 16 more that run against a real Postgres in CI, and 8 integration tests against the live APIs.
- mypy in strict mode and ruff on every commit, plus 3 import-linter contracts that fail the build if a layer imports something it shouldn't.
- Running unattended on a Google Cloud e2-micro since November. One systemd timer runs the trading day (exits, scan, entries), and separate timers run the Postgres sync and the weekly backup.
- Recovers from crashes mid-session. Every order is saved before it is sent, and on restart the bot reconciles with the broker so the same order is never sent twice.
- Weekly backups to Cloud Storage: a `pg_dump` of the database and a mirror of the option-chain snapshots. The restore procedure is tested end to end on a migrated test database.
- The fakes used in unit tests run through the same contract tests as the real adapters, so they stay consistent with each other.

## Architecture
```mermaid
flowchart LR
    main["main_live / main_sync<br/>(wiring)"]
    subgraph edge["Adapters"]
        adapters["Alpaca, Nasdaq, FRED<br/>JSONL, Parquet, Postgres"]
    end
    subgraph core["Core, no I/O"]
        app["App services<br/>Scanner, TradingBot"]
        ports["Ports<br/>interfaces"]
        strategy["Strategy<br/>filters, sizing, pricing"]
        domain["Domain<br/>immutable objects"]
    end
    main --> adapters
    main --> app
    adapters -- implement --> ports
    app --> ports
    app --> strategy
    strategy --> domain
```
I used a ports and adapters architecture. The domain and strategy code is plain Python with no I/O, the app services only depend on interfaces, and everything that touches the network or the disk lives in `adapters/`. Even the current time comes in through a `Clock` interface. This means the backtester I'm building later can run the same `TradingBot` against simulated data, a simulated broker and a simulated clock, instead of a second copy of the strategy. The arrows show which part depends on which, and import-linter enforces that direction in CI.

## Design choices
- **Local files are the source of truth, and Postgres is a replica.** The bot never reads the database, so a Supabase outage has no effect on trading. A separate job syncs each file in one transaction together with its checksum, and the next run catches up if one fails.
- **A partly filled order is never re-priced.** The walk stops and the remainder is cancelled, because replacing a partly filled order can end up buying more contracts than intended.
- **Exits validate the quote first.** If the natural price is under 10% of the mid, the mid jumps more than 30% during the walk, or the leg being sold has no bid, the bot waits a few seconds and re-quotes. I added this after a paper exit walked down to a bogus 0.01 quote while the mid was around 0.67.
- **A calendar with no value left is closed as a debit.** When both legs end up deep in the money, closing costs money instead of paying it, and a credit order can never fill. When the mid drops to zero or below, or the natural price is a debit once the walk reaches it, the bot buys back the front at its ask and sells the back at its bid, up to a configured maximum debit. I added this after a paper position kept asking for a 0.01 credit that could never fill.
- **Exits have a real hard stop.** At 11:00 the bot cancels its working exit order and stops trying. Retries at the natural price are spaced 3 minutes apart, with at most 30 walks per position as a safety net. Anything still open is logged for me to check by hand and picked up again the next session.
- **Orders are recorded as pending before they are sent.** Every status change after that is appended, and at startup the session reconciles open orders and positions with the broker before doing anything else.
- **The 15:25 scan locks the contracts.** It picks the exact strikes and expiries, and the re-checks right before entry reuse them, so quote noise between two scans can't change the contracts after the decision is made.

## Current status
Paper fills are not real fills, so at this stage the results mainly validate the plumbing (scan, orders, exits, records, recovery). They don't show whether the strategy is profitable.

- 15 entry attempts since Nov 16, 5 filled, and the bot opened and closed all 5 on its own.
- On those 5 trades: +$508 at mid prices, but -$3,830 at Alpaca's paper fills. That gap is execution cost, and measuring it properly is the job of the Phase 9 cost model.

The backtester (Phase 9) will decide whether this ever moves beyond paper trading.

| Phase | | |
|---|---|---|
| 0–5 | Domain, strategy, adapters, scanner, paper trading | done |
| 6 | Postgres replica, sync job, weekly backup | done |
| 7 | Telegram notifications | next |
| 8 | Dashboard (read-only access to the database) | planned |
| 9 | Backtester and cost model, the go/no-go | planned |

## Tech stack
| Area | Tools |
|---|---|
| Language | Python 3.12, uv |
| Quality | pytest, mypy (strict), ruff, import-linter, GitHub Actions |
| Market data and broker | Alpaca (options data, paper trading), Nasdaq earnings calendar, FRED rates |
| Storage | JSONL, Parquet (pyarrow), Postgres 17 on Supabase (psycopg 3) |
| Ops | Google Cloud e2-micro VM, systemd timers, Cloud Storage |

## Quick start
```bash
uv sync
cp .env.example .env        # ALPACA_API_KEY, ALPACA_SECRET_KEY, ALPACA_PAPER=true
uv run pytest -m "not integration"
uv run python -m evbot.main_live preview --limit 10   # scans real earnings tickers, never trades
```

## Project layout
```
src/evbot/
  domain/     immutable domain objects
  strategy/   metrics, filters, verdict, selection, sizing, pricing
  ports/      interfaces to the outside world
  app/        Scanner, ExecutionService, TradingBot
  adapters/   Alpaca, Nasdaq, FRED, JSONL, Parquet, Postgres
migrations/   Postgres schema
scripts/      VM installer, weekly backup
```

The strategy idea comes from a public earnings-calendar strategy. MIT license.
