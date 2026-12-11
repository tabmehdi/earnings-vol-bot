-- 003: simulated fills (ADR 0009).
--
-- fill_source says where a position's fills came from: 'alpaca_paper' for everything before
-- the simulation, 'sim-<fill model label>' for simulated fills, 'ibkr' later. The commissions
-- are each fill's, both legs; Alpaca paper charged none.

begin;

alter table positions add column if not exists fill_source text not null default 'alpaca_paper';
alter table positions add column if not exists entry_commission real;
alter table positions add column if not exists exit_commission real;
-- Alpaca paper rows synced before this migration: no commission, as the ones synced after.
-- An exit with no price (closed by hand) has no commission either.
update positions
set entry_commission = 0,
    exit_commission = case when exit_price is null then null else 0 end
where fill_source = 'alpaca_paper' and entry_commission is null;

insert into schema_migrations (version) values ('003') on conflict do nothing;

commit;
