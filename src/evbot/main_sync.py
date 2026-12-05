"""Copies the local records to the Postgres replica (ADR 0008).

Runs on its own timer, never inside a session, so the database can never stop or slow trading.
A failure logs a WARNING and exits 1; the next run picks up where this one stopped.
"""

import argparse
import logging
import os
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

import psycopg
from dotenv import load_dotenv

from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.adapters.postgres_replica import PostgresReplica
from evbot.config import load_config
from evbot.ports.errors import RepositoryError

logger = logging.getLogger("evbot")
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"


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
    try:
        with connect(url) as connection:
            replica = PostgresReplica(connection)
            replica.apply_migrations(MIGRATIONS)
            return sync(local, replica, date.fromisoformat(config.sync.since))
    except (psycopg.Error, RepositoryError) as error:
        logger.warning("sync failed, the next run retries: %s", error)
        return 1


def connect(url: str) -> psycopg.Connection[Any]:
    # No prepared statements: Supabase's pooler in transaction mode cannot keep them.
    return psycopg.connect(url, autocommit=True, prepare_threshold=None, connect_timeout=10)


def sync(local: JsonlTradeRepository, replica: PostgresReplica, since: date) -> int:
    """Copies every local file whose checksum the database does not have yet, in dependency
    order, and stops at the first that fails so no row lands before the rows it points to."""
    synced = replica.synced_files()
    copied = unchanged = 0
    for file in local.record_files(since):
        if synced.get(file.name) == file.sha256:
            unchanged += 1
            continue
        try:
            replica.save(file)
        except RepositoryError as error:
            logger.warning("sync stopped at %s, the next run retries: %s", file.name, error)
            return 1
        copied += 1
    logger.info("synced %d files, %d unchanged", copied, unchanged)
    return 0


if __name__ == "__main__":
    sys.exit(main())
