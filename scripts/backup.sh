#!/usr/bin/env bash
# Weekday backup (Phase 6): mirrors of the option chains to gs://$EVBOT_BACKUP_BUCKET/chains/
# and of the daily earnings calendars to .../earnings_calendar/, and a pg_dump of the database
# replica to .../db/. Each runs even if another fails; every dump has its own name, so a repeated run never overwrites one.
# Run from the repository folder; evbot-backup.service sets it and loads DATABASE_URL and
# EVBOT_BACKUP_BUCKET from .env. It writes only data/backups/ locally, never touches the bot's
# records, and never deletes anything in the bucket. Any failure exits 1 with a WARNING.
set -Eeuo pipefail

PG_DUMP="${PG_DUMP:-/usr/lib/postgresql/17/bin/pg_dump}"
PYTHON="${PYTHON:-.venv/bin/python}"
BACKUPS=data/backups
step="checking the settings"

warn() {
  # Under systemd, "<4>" makes journald record the line at WARNING priority.
  if [[ -n "${JOURNAL_STREAM:-}" ]]; then echo "<4>WARNING: $*" >&2; else echo "WARNING: $*" >&2; fi
}
fail() {
  warn "backup failed while ${step}: $*"
  exit 1
}
trap 'warn "backup failed while ${step}"; exit 1' ERR

[[ -n "${EVBOT_BACKUP_BUCKET:-}" ]] || fail "EVBOT_BACKUP_BUCKET is not set"

# "|| return 1" on every command: bash ignores set -e in a function called with "||".
storage_folder() {
  "$PYTHON" -c 'import sys; from evbot.config import load_config
print(getattr(load_config().storage, sys.argv[1]), end="")' "$1"
}

mirror_chains() {
  local snapshots
  step="reading the snapshot folder from the config"
  snapshots="$(storage_folder snapshot_dir)" || return 1
  step="mirroring the chains"
  # No -d: files deleted locally stay in the bucket. Chain files never change, so only new
  # ones upload.
  gcloud storage rsync -r "${snapshots}/chains" "gs://${EVBOT_BACKUP_BUCKET}/chains/" || return 1
}

mirror_calendars() {
  local calendars
  step="reading the earnings calendar folder from the config"
  calendars="$(storage_folder earnings_calendar_dir)" || return 1
  step="mirroring the earnings calendars"
  if [[ ! -d "$calendars" ]]; then
    warn "no earnings calendars to back up: ${calendars} does not exist"
    return 0
  fi
  # -n: the day's file can still change after a backup (a later download), and the VM may not
  # overwrite in the bucket: without it, that one file would fail every later backup.
  gcloud storage rsync -r -n "$calendars" "gs://${EVBOT_BACKUP_BUCKET}/earnings_calendar/" || return 1
}

dump_database() {
  local version dump
  step="checking the database settings"
  [[ -n "${DATABASE_URL:-}" ]] || { warn "DATABASE_URL is not set"; return 1; }
  if [[ "$DATABASE_URL" == *:6543/* ]]; then
    warn "DATABASE_URL is Supabase's transaction pooler (port 6543); pg_dump needs a session: use the session pooler (port 5432)"
    return 1
  fi
  step="checking pg_dump"
  version="$("$PG_DUMP" --version)" || return 1
  # Supabase runs Postgres 17, and pg_dump refuses a server newer than itself.
  [[ "$version" =~ \(PostgreSQL\)\ 17\. ]] || { warn "need pg_dump 17, got: ${version}"; return 1; }
  step="dumping the database"
  mkdir -p "$BACKUPS" || return 1
  dump="${BACKUPS}/evbot_${stamp}.dump"
  # Only our schema (Supabase's own schemas do not restore into a plain Postgres), and no owners
  # or grants, so the dump restores into any fresh database.
  "$PG_DUMP" -Fc -n public --no-owner --no-privileges --file="$dump" --dbname="$DATABASE_URL" || return 1
  step="uploading the dump"
  # gcloud checks the upload's checksum and exits nonzero on a mismatch.
  gcloud storage cp "$dump" "gs://${EVBOT_BACKUP_BUCKET}/db/${stamp}.dump" || return 1
  rm -f -- "$dump"
}

stamp="$(TZ=America/New_York date +%F_%H%M%S)"
failed=0
# The chains and calendars first: they exist nowhere else, while the database is itself a replica.
mirror_chains || { warn "backup failed while ${step}"; failed=1; }
mirror_calendars || { warn "backup failed while ${step}"; failed=1; }
dump_database || { warn "backup failed while ${step}"; failed=1; }
(( failed == 0 )) || exit 1

echo "backup done: db/${stamp}.dump, chains/ and earnings_calendar/ in gs://${EVBOT_BACKUP_BUCKET}"
