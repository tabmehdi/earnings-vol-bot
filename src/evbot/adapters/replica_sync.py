"""Copies local record files to the Postgres replica (ADR 0008): shared by the sync job and the
session's background sync."""

import logging
from collections.abc import Collection
from datetime import date
from pathlib import Path
from typing import Any

import psycopg

from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.adapters.postgres_replica import PostgresReplica
from evbot.ports.errors import RepositoryError

logger = logging.getLogger(__name__)
MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations"


def connect(url: str) -> psycopg.Connection[Any]:
    # No prepared statements: Supabase's pooler in transaction mode cannot keep them.
    return psycopg.connect(url, autocommit=True, prepare_threshold=None, connect_timeout=10)


def copy_files(
    local: JsonlTradeRepository,
    replica: PostgresReplica,
    since: date,
    names: Collection[str] | None = None,
) -> tuple[int, int]:
    """(copied, unchanged): every local file (or every named one) whose checksum the database
    does not have yet, in dependency order. Raises RepositoryError, naming the file, at the
    first that fails, so no row lands before the rows it points to."""
    synced = replica.synced_files()
    copied = unchanged = 0
    for file in local.record_files(since, names):
        if synced.get(file.name) == file.sha256:
            unchanged += 1
            continue
        replica.save(file)
        copied += 1
    return copied, unchanged


def sync(local: JsonlTradeRepository, replica: PostgresReplica, since: date) -> int:
    """Every file, as the sync job runs it: 0, or 1 after a WARNING (the next run retries)."""
    try:
        copied, unchanged = copy_files(local, replica, since)
    except RepositoryError as error:
        logger.warning("sync stopped, the next run retries: %s", error)
        return 1
    logger.info("synced %d files, %d unchanged", copied, unchanged)
    return 0
