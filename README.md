# Earnings Volatility Bot

**An event-driven options bot that sells the implied-volatility crush around earnings with long calendar spreads, running unattended on a cloud VM (paper trading).**

[![CI](https://github.com/tabmehdi/earnings-vol-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/tabmehdi/earnings-vol-bot/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![mypy strict](https://img.shields.io/badge/mypy-strict-blue)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

> Paper trading only. Educational project, not financial advice.

## What it does
Every afternoon the bot scans the companies reporting earnings next session and scores each one on volume, implied versus realized volatility (IV30/RV30) and the slope of the volatility term structure. For the best candidates it opens an at-the-money call calendar shortly before the close and closes it the morning after the report, when the front month's implied volatility has collapsed. Every decision, order and fill is recorded locally, copied to Postgres every evening and backed up to Cloud Storage every week.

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
- **About 800 unit tests**, plus 16 tests against a real Postgres (a CI service container) and 8 integration tests against the live APIs.
- **`mypy --strict` and ruff** on every commit; **3 import-linter contracts** enforce the layer boundaries in CI.
- **Runs unattended** on a Google Cloud e2-micro VM: one systemd timer runs the whole trading day (exits, scan, entries); separate timers run the Postgres sync and the weekly backup.
- **Crash-safe:** every order is written to disk before it is sent; a restarted session reconciles with the broker and never sends an order twice.
- **Backups:** a weekly `pg_dump` and an incremental mirror of the option-chain snapshots go to Cloud Storage. The restore procedure is tested end to end on a migrated test database.
- **Contract tests** run the same assertions against each fake and its real adapter, so the fakes used in unit tests stay honest.

## Architecture
```mermaid
flowchart TB
    M["Composition roots<br/>main_live · main_sync"] --> AD["Adapters<br/>Alpaca · Nasdaq · FRED · JSONL · Parquet · Postgres"]
    AD --> AP["App services<br/>Scanner · ExecutionService · TradingBot"]
    AP --> P["Ports<br/>interfaces only"]
    P --> S["Strategy<br/>metrics · filters · verdict · sizing · pricing"]
    S --> D["Domain<br/>immutable dataclasses"]
```
Ports and adapters: the domain and strategy layers are pure Python with no I/O, the app services depend only on interfaces in `ports/`, and the only code that talks to the outside world lives in `adapters/`. Time comes from a `Clock` port, so the planned backtester can run the exact same `TradingBot` against simulated data, a simulated broker and a simulated clock. Each arrow points to the layer below; import-linter fails the build if a lower layer imports a higher one.

## Engineering decisions
- **Local files are the source of truth; Postgres is a replica.** The bot writes JSONL on the VM and never reads the database. A separate job copies each file in one transaction with its checksum, so a database outage can never stop or slow a trade, and the next run catches up.
- **A partly filled order is never re-priced.** A partial fill ends the limit-order walk and the rest is cancelled. Replacing it could fill more contracts than intended.
- **A bad-quote guard on exits.** A natural price under 10% of the mid, a mid that jumps more than 30% within a walk, or no bid on the leg being sold makes the exit hold and re-quote instead of stepping toward a price that is not real. This came from a real paper exit that walked to a bogus quote of 0.01 against a mid of about 0.67.
- **Crash-safe reconcile.** Each order is recorded as pending before it is sent and every state change is appended. On start, the session matches unfinished orders and holdings with the broker before doing anything else.
- **Contracts are locked at the scan.** The 15:25 scan picks the strikes and expiries; the re-checks just before entry reuse them, so quote noise between scans cannot swap the contracts the decision was made on.

## Status & results
Paper trading has run unattended on the VM since November 2026. Paper fills are not real fills, so this stage tests the plumbing (scan, orders, exits, records, recovery), not whether the strategy makes money.

- 15 entry attempts since Nov 16, 5 filled; all 5 opened and closed by the bot unattended.
- On those 5 trades: +$508 at mid prices vs -$3,830 at Alpaca's paper fills. The gap is execution cost, which is exactly what the Phase 9 cost model measures.
- Exit pricing was rebuilt after a December 2026 paper exit filled at 0.15 against a mid of about 0.67.

Whether the strategy goes live is decided by the backtester (Phase 9), with a cost model of realistic spreads and fills as the go/no-go.

| Phase | | |
|---|---|---|
| 0–5 | Domain, strategy, adapters, scanner, paper execution | done |
| 6 | Postgres replica, sync job, weekly backup | done |
| 7 | Telegram notifications | next |
| 8 | Dashboard (read-only database access) | planned |
| 9 | Backtester and cost model: the go/no-go | planned |

## Tech stack
| Area | Tools |
|---|---|
| Language | Python 3.12, uv |
| Quality | pytest, mypy (strict), ruff, import-linter, GitHub Actions |
| Market data and broker | Alpaca (options data, paper trading), Nasdaq earnings calendar, FRED rates |
| Storage | JSONL, Parquet (pyarrow), Postgres 17 on Supabase (psycopg 3) |
| Operations | Google Cloud e2-micro VM, systemd timers, Cloud Storage backups |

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

The strategy is inspired by a public earnings-calendar strategy. MIT licensed.
