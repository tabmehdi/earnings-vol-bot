-- 004: both legs' quotes at a moment (ADR 0009): every exit quote the quote check refused, and
-- every scanned spread after the entries and after the next session's exits, for Phase 9.
-- Mids are not stored (bid and ask give them); a leg with no quote has null prices.

begin;

do $$ begin
    create type mark_purpose as enum ('exit_rejected', 'entry_mark', 'exit_mark');
exception when duplicate_object then null; end $$;

create table if not exists leg_marks (
    taken_at timestamptz not null,
    purpose mark_purpose not null,
    trade_date date not null,  -- the New York date of taken_at
    symbol text not null,
    front_expiry date not null,
    back_expiry date not null,
    strike real not null,
    option_right option_right not null,
    front_bid real,
    front_ask real,
    front_quoted_at timestamptz,
    back_bid real,
    back_ask real,
    back_quoted_at timestamptz,
    spot real,
    reason text,
    signal_id uuid,  -- no FK: a mark is kept even if its scan is not in the database
    position_id text,
    primary key (taken_at, purpose, symbol, front_expiry, back_expiry, strike, option_right)
);
create index if not exists leg_marks_by_day on leg_marks (trade_date, purpose);

alter table leg_marks enable row level security;

insert into schema_migrations (version) values ('004') on conflict do nothing;

commit;
