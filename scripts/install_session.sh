#!/usr/bin/env bash
# Sets up the daily simulated trading session on the Ubuntu VM: uv, dependencies, a swap file and
# a systemd timer at [schedule].session_start New York time on weekdays. The session itself
# skips market holidays and reads each day's open and close (early closes included).
# It also removes the scan-only timer an older install may have left: the session runs the scan.
# With DATABASE_URL in .env, it adds the Postgres sync every 15 minutes (9:30 to 16:30) and,
# at [sync].eod_start, the day's quote audit then a sync;
# with EVBOT_BACKUP_BUCKET too, pg_dump 17 and a weekday 17:00 timer for scripts/backup.sh.
# Run from the cloned repository as a user with sudo rights:
#   bash scripts/install_session.sh
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="$(id -un)"
SERVICE=evbot-session
OLD_SCAN=evbot-scan

cd "$REPO_DIR"
if [[ ! -f .env ]]; then
  echo "Missing $REPO_DIR/.env with the Alpaca keys." >&2
  exit 1
fi
chmod 600 .env

echo "== uv"
if ! command -v uv >/dev/null 2>&1 && [[ ! -x "$HOME/.local/bin/uv" ]]; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
UV="$(command -v uv || echo "$HOME/.local/bin/uv")"
"$UV" --version

echo "== dependencies"
"$UV" sync --locked --no-dev

echo "== swap"
if [[ -z "$(swapon --show --noheadings)" ]]; then
  sudo fallocate -l 2G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=2048
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
else
  swapon --show
fi

echo "== retire the scan-only timer (the session runs the scan now)"
if systemctl list-unit-files "${OLD_SCAN}.timer" --no-legend | grep -q "${OLD_SCAN}"; then
  sudo systemctl disable --now "${OLD_SCAN}.timer"
  sudo rm -f "/etc/systemd/system/${OLD_SCAN}.timer" "/etc/systemd/system/${OLD_SCAN}.service"
fi

echo "== timer"
SESSION_START="$("$REPO_DIR/.venv/bin/python" -c \
  'from evbot.config import load_config; print(load_config().schedule.session_start)')"
if [[ ! "$SESSION_START" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]]; then
  echo "[schedule].session_start must be HH:MM, got '$SESSION_START'" >&2
  exit 1
fi
ON_CALENDAR="Mon..Fri *-*-* ${SESSION_START}:00 America/New_York"
systemd-analyze calendar "$ON_CALENDAR"

sudo tee "/etc/systemd/system/${SERVICE}.service" >/dev/null <<EOF
[Unit]
Description=evbot trading session (paper): exits, scan and entries
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${REPO_DIR}
ExecStart=${REPO_DIR}/.venv/bin/python -m evbot.main_live session
# A crash restarts the session, which reconciles with the broker and resumes the day.
Restart=on-failure
RestartSec=60
# Exit code 2: a configuration problem, or no trading calendar all day. Do not restart (it would
# be a new day): the unit stays failed until the timer's next start.
RestartPreventExitStatus=2
TimeoutStopSec=120
EOF

sudo tee "/etc/systemd/system/${SERVICE}.timer" >/dev/null <<EOF
[Unit]
Description=Start the evbot session at ${SESSION_START} New York time on weekdays

[Timer]
OnCalendar=${ON_CALENDAR}
AccuracySec=1s
# Missed while the VM was off: start on boot. The session picks up wherever the day is.
Persistent=true
Unit=${SERVICE}.service

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now "${SERVICE}.timer"
systemctl list-timers "${SERVICE}.timer" --no-pager
echo "Installed. Logs: ${REPO_DIR}/data/logs/session_<date>.log and journalctl -u ${SERVICE}.service"

echo "== database sync timers"
SYNC=evbot-sync
EOD=evbot-eod
if grep -q '^DATABASE_URL=' .env; then
  EOD_START="$("$REPO_DIR/.venv/bin/python" -c \
    'from evbot.config import load_config; print(load_config().sync.eod_start)')"
  if [[ ! "$EOD_START" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]]; then
    echo "[sync].eod_start must be HH:MM, got '$EOD_START'" >&2
    exit 1
  fi
  # The session copies its own writes within seconds; this grid catches anything else
  # (a database outage, the quote audit, a preview): every 15 minutes, 9:30 to 16:30.
  SYNC_CALENDARS=(
    "Mon..Fri *-*-* 09:30,45:00 America/New_York"
    "Mon..Fri *-*-* 10..15:00/15:00 America/New_York"
    "Mon..Fri *-*-* 16:00,15,30:00 America/New_York"
  )
  EOD_CALENDAR="Mon..Fri *-*-* ${EOD_START}:00 America/New_York"
  for calendar in "${SYNC_CALENDARS[@]}" "$EOD_CALENDAR"; do
    systemd-analyze calendar "$calendar" >/dev/null
  done

  sudo tee "/etc/systemd/system/${SYNC}.service" >/dev/null <<UNIT
[Unit]
Description=evbot sync: local records to the Postgres replica
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
WorkingDirectory=${REPO_DIR}
ExecStart=${REPO_DIR}/.venv/bin/python -m evbot.main_sync
# A failure (database down) is retried by the next run; nothing restarts it sooner.
TimeoutStartSec=10min
UNIT

  sudo tee "/etc/systemd/system/${SYNC}.timer" >/dev/null <<UNIT
[Unit]
Description=Sync the evbot records to Postgres every 15 minutes, 9:30 to 16:30 New York, weekdays

[Timer]
OnCalendar=${SYNC_CALENDARS[0]}
OnCalendar=${SYNC_CALENDARS[1]}
OnCalendar=${SYNC_CALENDARS[2]}
Persistent=true
Unit=${SYNC}.service

[Install]
WantedBy=timers.target
UNIT

  sudo tee "/etc/systemd/system/${EOD}.service" >/dev/null <<UNIT
[Unit]
Description=evbot end of day: the quote audit, then the sync
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
WorkingDirectory=${REPO_DIR}
# The audit first, so its calendar prints sync at once; '-': a failed audit never stops the
# sync. ${EOD_START}: the latest audit window ends at close - 5 and Alpaca's trades are 15
# minutes late, so the day's trades are complete.
ExecStart=-${REPO_DIR}/.venv/bin/python -m evbot.main_live quote-audit --daily
ExecStart=${REPO_DIR}/.venv/bin/python -m evbot.main_sync
TimeoutStartSec=30min
UNIT

  sudo tee "/etc/systemd/system/${EOD}.timer" >/dev/null <<UNIT
[Unit]
Description=evbot end of day at ${EOD_START} New York time on weekdays

[Timer]
OnCalendar=${EOD_CALENDAR}
# Missed while the VM was off: run on boot.
Persistent=true
Unit=${EOD}.service

[Install]
WantedBy=timers.target
UNIT

  sudo systemctl daemon-reload
  sudo systemctl enable --now "${SYNC}.timer" "${EOD}.timer"
  systemctl list-timers "${SYNC}.timer" "${EOD}.timer" --no-pager
  echo "Sync logs: journalctl -u ${SYNC}.service -u ${EOD}.service"
else
  echo "No DATABASE_URL in .env: the database sync timers are not installed."
fi

echo "== backup timer"
BACKUP=evbot-backup
if grep -q '^DATABASE_URL=' .env && grep -q '^EVBOT_BACKUP_BUCKET=' .env; then
  # Supabase runs Postgres 17: pg_dump 17 comes from the PostgreSQL (PGDG) apt repository.
  if ! dpkg -s postgresql-client-17 >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y postgresql-common
    sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y
    sudo apt-get install -y postgresql-client-17
  fi
  /usr/lib/postgresql/17/bin/pg_dump --version
  if ! command -v gcloud >/dev/null 2>&1; then
    echo "gcloud is missing: the backup uploads with gcloud storage" >&2
    exit 1
  fi

  sudo tee "/etc/systemd/system/${BACKUP}.service" >/dev/null <<UNIT
[Unit]
Description=evbot backup: option chains and database dump to Cloud Storage
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
WorkingDirectory=${REPO_DIR}
# DATABASE_URL and EVBOT_BACKUP_BUCKET, as plain KEY=value lines.
EnvironmentFile=${REPO_DIR}/.env
ExecStart=/usr/bin/env bash ${REPO_DIR}/scripts/backup.sh
TimeoutStartSec=2h
UNIT

  sudo tee "/etc/systemd/system/${BACKUP}.timer" >/dev/null <<UNIT
[Unit]
Description=Back up the evbot database and option chains at 17:00 New York time on weekdays

[Timer]
OnCalendar=Mon..Fri *-*-* 17:00:00 America/New_York
# Missed while the VM was off: run on boot.
Persistent=true
Unit=${BACKUP}.service

[Install]
WantedBy=timers.target
UNIT

  sudo systemctl daemon-reload
  sudo systemctl enable --now "${BACKUP}.timer"
  systemctl list-timers "${BACKUP}.timer" --no-pager
  echo "Backup logs: journalctl -u ${BACKUP}.service"
else
  echo "DATABASE_URL or EVBOT_BACKUP_BUCKET missing in .env: the backup timer is not installed."
fi
