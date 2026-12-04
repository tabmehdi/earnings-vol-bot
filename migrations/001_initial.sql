-- 001: the Phase 6 schema (ADR 0008).
--
-- The local JSONL files stay the source of truth; this database is a replica that an
-- idempotent sync job fills. Every table has a natural key to upsert on, and the columns
-- added in later record formats are nullable, so records since 2026-11-16 backfill as they are.
-- Safe to run again: types, tables and indexes are created only when missing.
-- Row level security is on everywhere with no policies: Supabase's API roles see nothing,
-- and the bot connects as the tables' owner over a direct Postgres connection.

begin;

create table if not exists schema_migrations (
    version text primary key,
    applied_at timestamptz not null default now()
);

-- Enums mirror the code's (tests/test_migration.py checks them value for value).
do $$ begin
    create type reason_code as enum ('no_front_expiry', 'no_monthly_back', 'monthly_not_listed', 'no_common_strike', 'locked_contract_unquoted', 'report_timing_unknown', 'no_contracts_near_spot', 'no_contracts_listed', 'no_fresh_quotes', 'market_data_error', 'unreliable_quotes', 'metrics_error');
exception when duplicate_object then null; end $$;
do $$ begin
    create type verdict as enum ('recommended', 'consider', 'avoid');
exception when duplicate_object then null; end $$;
do $$ begin
    create type scan_kind as enum ('scheduled', 'preview', 'tickers', 'recheck');
exception when duplicate_object then null; end $$;
do $$ begin
    create type report_timing as enum ('bmo', 'amc', 'unknown');
exception when duplicate_object then null; end $$;
do $$ begin
    create type order_status as enum ('pending', 'not_sent', 'working', 'partially_filled', 'filled', 'cancelled', 'rejected');
exception when duplicate_object then null; end $$;
do $$ begin
    create type order_intent as enum ('open', 'close');
exception when duplicate_object then null; end $$;
do $$ begin
    create type spread_leg as enum ('front', 'back');
exception when duplicate_object then null; end $$;
do $$ begin
    create type option_right as enum ('call', 'put');
exception when duplicate_object then null; end $$;
do $$ begin
    create type position_status as enum ('open', 'closing', 'closed', 'exit_failed');
exception when duplicate_object then null; end $$;
do $$ begin
    create type session_status as enum ('finished', 'failed', 'config_error', 'already_running');
exception when duplicate_object then null; end $$;

-- Earnings: one row per report, and the days each was on the Nasdaq list (Phase 7 needs the
-- exact daily universe, selected or not, to avoid selection bias).
create table if not exists earnings_events (
    id bigint generated always as identity primary key,
    symbol text not null,
    report_date date not null,
    timing report_timing not null,  -- the latest timing listed
    unique (symbol, report_date)
);

create table if not exists earnings_seen (
    event_id bigint not null references earnings_events (id),
    seen_on date not null,
    timing report_timing not null,  -- as listed that day
    primary key (event_id, seen_on)
);

create table if not exists scans (
    id bigint generated always as identity primary key,
    kind scan_kind not null,
    started_at timestamptz not null,
    trade_date date not null,  -- the New York date of started_at
    finished_at timestamptz not null,
    entry_deadline timestamptz,
    risk_free_rate real,
    rate_source text,  -- 'config' or 'FRED DGS3MO'; null before rates were recorded
    unique (kind, started_at)
);
create index if not exists scans_by_day on scans (trade_date, kind, started_at);

create table if not exists signals (
    signal_id uuid primary key,  -- old lines: uuid5 of kind|started_at|symbol (ADR 0008)
    scan_id bigint not null references scans (id),
    event_id bigint not null references earnings_events (id),
    as_of timestamptz not null,
    chain_as_of timestamptz,  -- the Parquet chain's key; null for data failures and old lines
    verdict verdict not null,
    avg_volume_30d real,
    iv30_rv30 real,
    term_slope real,
    volume_ok boolean,  -- the verdict filters; null when not checked (no metrics)
    iv_rv_ok boolean,
    slope_ok boolean,
    spread_ok boolean,
    reason_codes reason_code[] not null default '{}',
    reason_detail text,  -- optional text of the failed checks
    spot real,
    spot_at timestamptz,
    front_expiry date,
    back_expiry date,
    strike real,
    option_right option_right,
    front_bid real,
    front_ask real,
    front_iv real,
    front_quoted_at timestamptz,
    back_bid real,
    back_ask real,
    back_iv real,
    back_quoted_at timestamptz,
    front_oi integer,
    back_oi integer,
    stale_quotes_dropped integer,
    locked_from_scan_id bigint references scans (id)  -- re-checks: the scan that set the spread
);
create index if not exists signals_by_scan on signals (scan_id);
create index if not exists signals_by_event on signals (event_id);

-- Orders: what never changes, once; every saved state in order_states.
create table if not exists orders (
    client_order_id text primary key,
    base_client_order_id text not null,  -- without -rN: the walk the order belongs to
    replace_number smallint not null default 0,
    position_id text not null default '',  -- no FK: an unfilled entry has no position
    symbol text not null,
    intent order_intent not null,
    leg spread_leg,  -- null: the whole calendar
    quantity integer not null,
    front_expiry date not null,
    back_expiry date not null,
    strike real not null,
    option_right option_right not null
);
create index if not exists orders_by_position on orders (position_id);

-- The latest state of an order is the highest seq: the primary key serves that lookup.
create table if not exists order_states (
    client_order_id text not null references orders (client_order_id),
    seq integer not null,  -- the order the local log holds the states in
    broker_order_id text,  -- null for pending: and rejected: rows
    status order_status not null,
    limit_price real not null,
    submitted_at timestamptz not null,
    filled_quantity integer not null default 0,
    fill_price real,
    broker_filled_at timestamptz,
    front_fill_price real,
    back_fill_price real,
    -- priced_from: what the attempt's limit came from (attempt null + fetched_at set: natural)
    priced_attempt smallint,
    priced_scheduled real,
    priced_held boolean,
    priced_fetched_at timestamptz,
    priced_front_bid real,
    priced_front_ask real,
    priced_front_quoted_at timestamptz,
    priced_back_bid real,
    priced_back_ask real,
    priced_back_quoted_at timestamptz,
    priced_spot real,
    priced_spot_at timestamptz,
    -- fill_market: both legs and the spot when the fill was seen
    fill_front_bid real,
    fill_front_ask real,
    fill_back_bid real,
    fill_back_ask real,
    fill_spot real,
    fill_fetched_at timestamptz,
    primary key (client_order_id, seq)
);

-- A position's status: open, closing (front bought back, long back only), closed,
-- exit_failed (needs a hand). Fills may share an order id: a split copies the entry fill.
create table if not exists positions (
    position_id text primary key,
    parent_position_id text,  -- the position a partial exit split this part from
    entry_signal_id uuid references signals (signal_id),  -- null for older positions
    status position_status not null,
    symbol text not null,
    front_expiry date not null,
    back_expiry date not null,
    strike real not null,
    option_right option_right not null,
    quantity integer not null,
    entry_price real not null,
    entry_filled_at timestamptz not null,
    entry_order_id text,
    entry_front_bid real,
    entry_front_ask real,
    entry_back_bid real,
    entry_back_ask real,
    entry_spot real,
    entry_front_fill_price real,
    entry_back_fill_price real,
    exit_price real,  -- a legged exit: back sale minus front buy-back, may be negative
    exit_filled_at timestamptz,
    exit_order_id text,
    exit_front_bid real,
    exit_front_ask real,
    exit_back_bid real,
    exit_back_ask real,
    exit_spot real,
    exit_front_fill_price real,
    exit_back_fill_price real,
    front_closed_price real,
    front_closed_filled_at timestamptz,
    front_closed_order_id text,
    exit_at timestamptz,
    spread_cost_round_trip real,
    spread_cost_mid real,
    check ((status = 'closed') = (exit_filled_at is not null))
);
create index if not exists positions_unsettled on positions (status) where status <> 'closed';
create index if not exists positions_by_entry_order on positions (entry_order_id);
create index if not exists positions_by_exit_order on positions (exit_order_id);
create index if not exists positions_by_front_closed_order on positions (front_closed_order_id);

-- quote-audit's calendar prints; the sync replaces a (trade_date, symbol) set, as the file does.
create table if not exists calendar_prints (
    trade_date date not null,
    symbol text not null,
    front_expiry date not null,
    back_expiry date not null,
    strike real not null,
    option_right option_right not null,
    traded_at timestamptz not null,
    ordinal smallint not null,  -- 0, 1, ... for prints that share every other key column, in file order
    size integer not null,
    front_price real not null,
    back_price real not null,
    primary key (trade_date, symbol, front_expiry, back_expiry, strike, traded_at, ordinal)
);

create table if not exists sessions (
    started_at timestamptz primary key,
    trade_date date not null,
    finished_at timestamptz not null,
    status session_status not null,
    equity numeric(14, 2),
    scans integer not null,
    candidates integer not null,
    orders_sent integer not null,
    fills integer not null,
    errors integer not null
);

alter table schema_migrations enable row level security;
alter table earnings_events enable row level security;
alter table earnings_seen enable row level security;
alter table scans enable row level security;
alter table signals enable row level security;
alter table orders enable row level security;
alter table order_states enable row level security;
alter table positions enable row level security;
alter table calendar_prints enable row level security;
alter table sessions enable row level security;

insert into schema_migrations (version) values ('001') on conflict do nothing;

commit;
