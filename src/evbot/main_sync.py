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

import psycopg
from dotenv import load_dotenv

from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.adapters.postgres_replica import PostgresReplica
from evbot.adapters.replica_sync import MIGRATIONS, connect, sync
from evbot.config import load_config
from evbot.ports.errors import RepositoryError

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
    try:
        with connect(url) as connection:
            replica = PostgresReplica(connection)
            replica.apply_migrations(MIGRATIONS)
            return sync(local, replica, date.fromisoformat(config.sync.since))
    except (psycopg.Error, RepositoryError) as error:
        logger.warning("sync failed, the next run retries: %s", error)
        return 1


if __name__ == "__main__":
    sys.exit(main())
