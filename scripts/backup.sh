#!/usr/bin/env bash
# Weekly backup (Phase 6): a pg_dump of the database replica to gs://$EVBOT_BACKUP_BUCKET/db/
# and a mirror of the option chains to gs://$EVBOT_BACKUP_BUCKET/chains/.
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

[[ -n "${DATABASE_URL:-}" ]] || fail "DATABASE_URL is not set"
[[ -n "${EVBOT_BACKUP_BUCKET:-}" ]] || fail "EVBOT_BACKUP_BUCKET is not set"
if [[ "$DATABASE_URL" == *:6543/* ]]; then
  fail "DATABASE_URL is Supabase's transaction pooler (port 6543); pg_dump needs a session: use the session pooler (port 5432)"
fi

step="checking pg_dump"
version="$("$PG_DUMP" --version)"
# Supabase runs Postgres 17, and pg_dump refuses a server newer than itself.
[[ "$version" =~ \(PostgreSQL\)\ 17\. ]] || fail "need pg_dump 17, got: ${version}"

step="reading the snapshot folder from the config"
snapshots="$("$PYTHON" -c \
  'from evbot.config import load_config; print(load_config().storage.snapshot_dir, end="")')"
day="$(TZ=America/New_York date +%F)"

step="dumping the database"
mkdir -p "$BACKUPS"
dump="${BACKUPS}/evbot_${day}.dump"
# Only our schema (Supabase's own schemas do not restore into a plain Postgres), and no owners
# or grants, so the dump restores into any fresh database.
"$PG_DUMP" -Fc -n public --no-owner --no-privileges --file="$dump" --dbname="$DATABASE_URL"

step="uploading the dump"
# gcloud checks the upload's checksum and exits nonzero on a mismatch.
gcloud storage cp "$dump" "gs://${EVBOT_BACKUP_BUCKET}/db/${day}.dump"
rm -f -- "$dump"

step="mirroring the chains"
# No -d: files deleted locally stay in the bucket. Chain files never change, so only new
# ones upload.
gcloud storage rsync -r "${snapshots}/chains" "gs://${EVBOT_BACKUP_BUCKET}/chains/"

echo "backup done: db/${day}.dump and chains/ in gs://${EVBOT_BACKUP_BUCKET}"
