"""scripts/backup.sh, run for real with fake pg_dump and gcloud (no database, no bucket)."""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "backup.sh"
DATABASE_URL = "postgresql://evbot@db.invalid:5432/postgres"
CALENDAR = "earnings_calendar/2026-11-19.csv"
CHAIN = "chains/date=2026-11-19/AAPL_202611192030.parquet"
RECORD = '{"order_id": "o-1"}\n'

FAKE_PG_DUMP = """#!/usr/bin/env bash
if [[ "$1" == "--version" ]]; then
  echo "pg_dump (PostgreSQL) ${FAKE_PG_VERSION:-17.2} (Ubuntu 17.2-1.pgdg24.04+1)"
  exit 0
fi
echo "$@" >> "$FAKE_CALLS/pg_dump"
[[ -z "${FAKE_PG_FAIL:-}" ]] || { echo "fake pg_dump: failed" >&2; exit 1; }
for arg in "$@"; do
  case "$arg" in -f=*|--file=*) out="${arg#*=}" ;; esac
done
[[ -n "${out:-}" ]] || { echo "fake pg_dump: no --file" >&2; exit 2; }
echo "dump" > "$out"
"""

# gs://<bucket>/<path> maps to $FAKE_BUCKETS/<bucket>/<path>.
FAKE_GCLOUD = """#!/usr/bin/env bash
echo "$@" >> "$FAKE_CALLS/gcloud"
command="$2"
[[ "${FAKE_GCLOUD_FAIL_FOR:-none}" != "${!#}" ]] || { echo "fake gcloud: failed" >&2; exit 1; }
[[ "${FAKE_GCLOUD_FAIL:-}" != "$command" ]] || { echo "fake gcloud: $command failed" >&2; exit 1; }
source="${@: -2:1}"
last="${!#}"
target="$FAKE_BUCKETS/${last#gs://}"
case "$command" in
  cp) mkdir -p "$(dirname "$target")" && cp "$source" "$target" ;;
  rsync) mkdir -p "$target" && cp -r "$source/." "$target" ;;
  *) exit 2 ;;
esac
"""


def find_bash() -> str | None:
    if os.name == "nt":  # System32's bash.exe is WSL; use Git Bash
        git = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
        return str(git) if git.exists() else None
    return shutil.which("bash")


BASH = find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository folder with one option chain and one record, and the fake programs."""
    root = tmp_path / "repo"
    chain = root / "data" / "snapshots" / "chains" / "date=2026-11-19" / "AAPL_202611192030.parquet"
    chain.parent.mkdir(parents=True)
    chain.write_bytes(b"parquet")
    history = root / "data" / "snapshots" / "history" / "date=2026-11-19" / "AAPL.parquet"
    history.parent.mkdir(parents=True)
    history.write_bytes(b"history")
    calendar = root / "data" / "earnings_calendar" / "2026-11-19.csv"
    calendar.parent.mkdir(parents=True)
    calendar.write_bytes(b"symbol\n")
    record = root / "data" / "trades" / "orders" / "date=2026-11-19.jsonl"
    record.parent.mkdir(parents=True)
    record.write_text(RECORD, encoding="utf-8")
    fakes = tmp_path / "bin"
    fakes.mkdir()
    for name, body in (("pg_dump", FAKE_PG_DUMP), ("gcloud", FAKE_GCLOUD)):
        (fakes / name).write_bytes(body.encode("utf-8"))
        (fakes / name).chmod(0o755)
    (tmp_path / "calls").mkdir()
    (tmp_path / "buckets").mkdir()
    return root


def run(repo: Path, **settings: str) -> subprocess.CompletedProcess[str]:
    removed = ("DATABASE_URL", "EVBOT_BACKUP_BUCKET", "EVBOT_CONFIG", "JOURNAL_STREAM")
    env = {key: value for key, value in os.environ.items() if key not in removed}
    fakes = repo.parent / "bin"
    env.update(
        PATH=f"{fakes}{os.pathsep}{env['PATH']}",
        PG_DUMP=str(fakes / "pg_dump"),
        PYTHON=sys.executable,
        FAKE_CALLS=str(repo.parent / "calls"),
        FAKE_BUCKETS=str(repo.parent / "buckets"),
        DATABASE_URL=DATABASE_URL,
        EVBOT_BACKUP_BUCKET="evbot-backups",
    )
    env.update(settings)
    env = {key: value for key, value in env.items() if value}  # "" removes a setting
    assert BASH is not None
    return subprocess.run(
        [BASH, str(SCRIPT)], cwd=repo, env=env, capture_output=True, text=True, timeout=60
    )


def calls(repo: Path, program: str) -> list[str]:
    path = repo.parent / "calls" / program
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def bucket(repo: Path) -> list[str]:
    root = repo.parent / "buckets" / "evbot-backups"
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def test_the_dump_and_the_chains_land_in_the_bucket_and_the_local_dump_goes(repo: Path) -> None:
    result = run(repo)

    assert result.returncode == 0, result.stderr
    (dump,) = [name for name in bucket(repo) if name.startswith("db/")]
    assert dump.endswith(".dump")
    assert "chains/date=2026-11-19/AAPL_202611192030.parquet" in bucket(repo)
    assert not any(name.startswith("chains/history") for name in bucket(repo))
    assert not list((repo / "data" / "backups").glob("*"))


def test_the_dump_holds_only_our_schema_and_restores_anywhere(repo: Path) -> None:
    run(repo)

    (dump_call,) = calls(repo, "pg_dump")
    assert dump_call.split()[:4] == ["-Fc", "-n", "public", "--no-owner"]
    assert "--no-privileges" in dump_call.split()


def test_the_chains_are_mirrored_without_ever_deleting_in_the_bucket(repo: Path) -> None:
    run(repo)

    mirror, calendars = [c for c in calls(repo, "gcloud") if c.startswith("storage rsync")]
    assert calendars == (
        "storage rsync -r -n data/earnings_calendar gs://evbot-backups/earnings_calendar/"
    )
    assert mirror.split()[2] == "-r"
    assert "-d" not in mirror.split() and "--delete-unmatched-destination-objects" not in mirror
    assert mirror.endswith("data/snapshots/chains gs://evbot-backups/chains/")


def test_the_bots_records_are_left_alone(repo: Path) -> None:
    run(repo)

    orders = repo / "data" / "trades" / "orders" / "date=2026-11-19.jsonl"
    assert orders.read_text(encoding="utf-8") == RECORD


def test_a_pg_dump_older_than_the_server_stops_before_dumping(repo: Path) -> None:
    result = run(repo, FAKE_PG_VERSION="16.4")

    assert result.returncode == 1
    assert "WARNING" in result.stderr and "pg_dump 17" in result.stderr
    assert calls(repo, "pg_dump") == []
    assert bucket(repo) == [CHAIN, CALENDAR]


def test_a_failed_upload_keeps_the_local_dump(repo: Path) -> None:
    result = run(repo, FAKE_GCLOUD_FAIL="cp")

    assert result.returncode == 1
    assert "WARNING" in result.stderr and "uploading the dump" in result.stderr
    assert len(list((repo / "data" / "backups").glob("*.dump"))) == 1
    assert bucket(repo) == [CHAIN, CALENDAR]


def test_a_failed_dump_uploads_no_dump_and_still_copies_the_chains(repo: Path) -> None:
    result = run(repo, FAKE_PG_FAIL="1")

    assert result.returncode == 1
    assert "WARNING" in result.stderr and "dumping the database" in result.stderr
    assert bucket(repo) == [CHAIN, CALENDAR]


def test_a_second_run_on_the_same_date_keeps_the_first_dump(repo: Path) -> None:
    assert run(repo).returncode == 0
    (first,) = [name for name in bucket(repo) if name.startswith("db/")]
    kept = repo.parent / "buckets" / "evbot-backups" / first
    kept.write_text("the first dump", encoding="utf-8")
    time.sleep(1.1)  # dumps are named to the second
    late = repo / "data" / "snapshots" / "chains" / "date=2026-11-19" / "LATE.parquet"
    late.write_bytes(b"parquet")

    result = run(repo)

    assert result.returncode == 0, result.stderr
    assert kept.read_text(encoding="utf-8") == "the first dump"
    assert len([name for name in bucket(repo) if name.startswith("db/")]) == 2
    assert "chains/date=2026-11-19/LATE.parquet" in bucket(repo)


def test_a_failed_mirror_fails_the_backup(repo: Path) -> None:
    result = run(repo, FAKE_GCLOUD_FAIL="rsync")

    assert result.returncode == 1
    assert "WARNING" in result.stderr and "mirroring the chains" in result.stderr
    assert any(name.startswith("db/") for name in bucket(repo))  # the dump is still made


@pytest.mark.parametrize("folder", ["chains", "earnings_calendar"])
def test_one_failed_mirror_does_not_stop_the_other_steps(repo: Path, folder: str) -> None:
    result = run(repo, FAKE_GCLOUD_FAIL_FOR=f"gs://evbot-backups/{folder}/")

    assert result.returncode == 1 and "WARNING" in result.stderr
    kept = {name.split("/")[0] for name in bucket(repo)}
    assert kept == {"chains", "earnings_calendar", "db"} - {folder}


def test_a_missing_calendar_folder_only_warns(repo: Path) -> None:
    shutil.rmtree(repo / "data" / "earnings_calendar")

    result = run(repo)

    assert result.returncode == 0, result.stderr
    assert "WARNING: no earnings calendars to back up" in result.stderr
    assert CHAIN in bucket(repo) and any(name.startswith("db/") for name in bucket(repo))


def test_a_missing_bucket_stops_before_anything_runs(repo: Path) -> None:
    result = run(repo, EVBOT_BACKUP_BUCKET="")

    assert result.returncode == 1
    assert "EVBOT_BACKUP_BUCKET" in result.stderr
    assert calls(repo, "pg_dump") == [] and calls(repo, "gcloud") == []


def test_the_transaction_pooler_is_refused_because_pg_dump_needs_a_session(repo: Path) -> None:
    result = run(repo, DATABASE_URL="postgresql://evbot@pooler.invalid:6543/postgres")

    assert result.returncode == 1
    assert "5432" in result.stderr
    assert calls(repo, "pg_dump") == []


def test_under_systemd_the_failure_is_logged_at_warning_priority(repo: Path) -> None:
    result = run(repo, FAKE_GCLOUD_FAIL="cp", JOURNAL_STREAM="8:12345")

    assert result.stderr.splitlines()[-1].startswith("<4>")
