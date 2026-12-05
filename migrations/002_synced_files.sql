-- 002: what the sync job has copied (ADR 0008).
--
-- One row per local record file, with the checksum of the bytes it synced, written in the same
-- transaction as that file's rows: a file is confirmed synced exactly when its rows are. The
-- local pruning (a later step) prunes only files whose current checksum matches.

begin;

create table if not exists synced_files (
    name text primary key,  -- its path under the data folders, e.g. trades/orders/date=2026-11-19.jsonl
    sha256 text not null,
    synced_at timestamptz not null default now()
);

alter table synced_files enable row level security;

insert into schema_migrations (version) values ('002') on conflict do nothing;

commit;
