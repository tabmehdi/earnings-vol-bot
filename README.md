# Earnings Volatility Bot

[![CI](https://github.com/tabmehdi/earnings-vol-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/tabmehdi/earnings-vol-bot/actions/workflows/ci.yml)

Event-driven options trading bot that sells earnings IV crush with long calendar spreads, filtering on term-structure slope, IV/RV and volume. Built with ports and adapters so the live bot (Alpaca) and the planned backtester run the same strategy code. The strategy is inspired by a public earnings-calendar strategy.

> Paper trading only. Educational project, not investment advice.

## How it works
1. **Scan** (15:25 ET): fetch upcoming earnings (Nasdaq), each ticker's option chain and price history.
2. **Evaluate**: compute 30-day average volume, IV30/RV30 (Yang-Zhang) and term-structure slope; verdict Recommended / Consider / Avoid.
3. **Trade** (15:45 ET): for Recommended signals, size with fixed-risk sizing (`max_risk_per_trade_pct` of equity per trade, at most `max_contracts`) under exposure caps, and open an ATM call calendar (front = first expiry holding the report, back = the standard monthly about 30 days later).
4. **Exit** (09:45 ET next session): close every due calendar.
5. **Record**: every signal, chain, order and fill is stored for analysis and backtesting.

## Execution
- **Limit-order walk**: each order starts at the mid and steps toward the natural price (the one that crosses both legs' spreads), re-priced every 20 s and cancelled if unfilled.
- **Entry cap**: an entry's walk stops at the mid plus half the way to the natural. If it does not fill, one last attempt goes at the natural, sized and risk-checked again, never above the price that check approved.
- **Exits**: a bad quote (a natural far below the mid, a jumping mid, no bid on the leg sold) is never priced from; the walk holds and re-quotes. A failed walk is retried at once; from the 3rd walk or 10:00 an exit goes at the natural of a good quote, and from 11:00 at the natural whatever the quote, logged for a check by hand. A refused calendar close is closed leg by leg.
- **Crash-safe**: every order is recorded before it is sent, and each session starts by reconciling unfinished orders and holdings with the broker, so a restart never sends an order twice.

## Deployment
- Google Cloud e2-micro VM, always on.
- One systemd timer starts the session at 09:00 ET on weekdays; the session runs the exits (09:45), the scan (15:25) and the entries (15:45), all moved earlier on early-close days.
- Records are local files: JSONL for signals, orders, positions and sessions; Parquet for option chains and price history.
- A second timer (16:30 ET) copies the JSONL records to a Postgres replica. The bot never reads the database, so an outage never stops trading; the next run catches up.

## Backups and restore
Every Saturday at 10:00 ET, `scripts/backup.sh` sends two things to a Cloud Storage bucket:
- `db/<date>.dump`: a `pg_dump -Fc` of the database's `public` schema, kept for 28 days by a bucket lifecycle rule.
- `chains/`: a mirror of the option-chain Parquet files. Only new files upload, and nothing in the bucket is ever deleted.

Any failed step exits 1 with a WARNING in journald, and the local dump is deleted only after its upload succeeds.

To restore the database into a fresh Postgres (17 or newer):
```bash
gcloud storage cp gs://<bucket>/db/<date>.dump evbot.dump
# A fresh database already has the public schema: leave that entry out of the restore list.
pg_restore -l evbot.dump | grep -v ' SCHEMA - public ' > restore.list
pg_restore --no-owner --no-privileges -L restore.list -d "<new database url>" evbot.dump
```
To restore the chains: `gcloud storage rsync -r gs://<bucket>/chains/ data/snapshots/chains`.

## Project layout
```
src/evbot/
  domain/     immutable domain objects
  strategy/   metrics, filters, verdict, selection, sizing, pricing
  ports/      interfaces to the outside world
  app/        Scanner, ExecutionService, TradingBot
  adapters/   Nasdaq, Alpaca, FRED, JSONL and Parquet storage, Postgres replica
  backtest/   planned (Phase 9): simulated data, broker and clock + Backtester
```
The code follows a ports-and-adapters architecture. The domain and strategy layers are pure Python with no I/O, the application services depend only on interfaces in `ports/`, and concrete integrations live at the edge. The backtester will wire the same `TradingBot` to simulated adapters, so a backtest exercises the code that trades; import-linter enforces the layer boundaries in CI.

## Getting started
```bash
uv sync
cp .env.example .env        # ALPACA_API_KEY, ALPACA_SECRET_KEY, ALPACA_PAPER=true
uv run pytest -m "not integration"
```

## Status
Paper trading live on a GCP VM since November 2026.

| Phase | | |
|---|---|---|
| 0–4 | Skeleton, domain, strategy, read-only adapters, scanner and recorder | done |
| 5 | Paper execution | done |
| 6 | Supabase (Postgres) replica, sync job and weekly backup | done |
| 7 | Telegram notifications | next |
| 8 | Dashboard (read-only database access plus a commands table) | planned |
| 9 | Backtester and cost model (go/no-go) | planned |
