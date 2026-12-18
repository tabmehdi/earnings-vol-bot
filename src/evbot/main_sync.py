"""Copies the local records to the Postgres replica (ADR 0008).

The session copies its own writes within seconds; this job, on a 15-minute timer and at the end
of the day, catches anything else. It takes the machine-wide sync lock and does nothing if the
session's copy holds it. A failure logs a WARNING and exits 1; the next run picks up where this
one stopped.
"""

import argparse
import logging
import os
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

import psycopg
from dotenv import load_dotenv

from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.adapters.postgres_replica import PostgresReplica
from evbot.adapters.replica_sync import MIGRATIONS, connect, sync
from evbot.config import load_config
from evbot.ports.errors import RepositoryError
from evbot.scan_lock import ScanLock

__all__ = ["MIGRATIONS", "connect", "main", "sync"]  # the tests and conftest use these names
logger = logging.getLogger("evbot")


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(prog="evbot.main_sync", description=__doc__).parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_dotenv(".env")
    url = os.environ.get("DATABASE_URL")
    if not url:
        logger.error("set DATABASE_URL in the environment or .env")
        return 2
    config = load_config()
    local = JsonlTradeRepository(Path(config.storage.signals_dir), Path(config.storage.trades_dir))
    # The session's background copy takes the same lock: two syncs never run at once.
    lock = ScanLock(Path(config.storage.locks_dir) / "sync.lock")
    if not lock.acquire():
        logger.info("another sync is running (lock %s); nothing to do", lock.path)
        return 0
    try:
        with connect(url) as connection:
            replica = PostgresReplica(connection)
            replica.apply_migrations(MIGRATIONS)
            return sync(local, replica, date.fromisoformat(config.sync.since))
    except (psycopg.Error, RepositoryError) as error:
        logger.warning("sync failed, the next run retries: %s", error)
        return 1
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
