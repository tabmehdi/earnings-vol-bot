"""Copies local record files to the Postgres replica (ADR 0008): shared by the sync job and the
session's background sync."""

import logging
import threading
import time
from collections.abc import Callable, Collection
from datetime import date
from pathlib import Path
from typing import Any, Protocol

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


class SyncLock(Protocol):
    """The lock every sync of the machine takes (the session's and the sync job's)."""

    def acquire(self) -> bool: ...

    def release(self) -> None: ...


class ReplicaWorker:
    """Copies the files the session writes to Postgres from a background thread, so trading
    never waits on the database.

    notify(name) marks a file; once no write has come for flush_seconds the thread copies the
    marked files over one connection (open_replica gives it, migrations applied). The first
    copy, and the next one after any failure, copies every file not synced yet, so nothing
    written while the database was away is left behind. A failure logs a WARNING and is
    retried after a delay doubling up to retry_max_seconds; nothing it raises ever reaches the
    session. stop() makes one last copy and waits for it at most its timeout: the sync job's
    timer copies whatever is left.
    """

    def __init__(
        self,
        open_replica: Callable[[], PostgresReplica],
        local: JsonlTradeRepository,
        since: date,
        sync_lock: SyncLock,
        flush_seconds: float,
        retry_max_seconds: float,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._open_replica = open_replica
        self._local = local
        self._since = since
        self._sync_lock = sync_lock
        self._flush_seconds = flush_seconds
        self._retry_max_seconds = retry_max_seconds
        self._monotonic = monotonic
        self._replica: PostgresReplica | None = None
        self._dirty: set[str] = set()
        self._full = True  # the first copy takes every file the database lacks
        self._mutex = threading.Lock()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="replica-sync", daemon=True)

    def start(self) -> None:
        self._wake.set()  # the startup copy
        self._thread.start()

    def notify(self, name: str) -> None:
        with self._mutex:
            self._dirty.add(name)
            self._wake.set()

    def stop(self, timeout: float) -> None:
        self._stopping.set()
        self._wake.set()
        self._thread.join(timeout)
        if self._thread.is_alive():
            logger.warning("the last copy to the database did not end in %.0f s", timeout)

    def flush(self) -> bool:
        """One copy now; False when it failed or another sync held the lock."""
        with self._mutex:
            names = None if self._full else set(self._dirty)
            self._full = False
            self._dirty.clear()
        if not self._sync_lock.acquire():
            logger.info("another sync is running; copying later")
            self._restore(names, full=names is None)
            return False
        started = self._monotonic()
        try:
            copied, unchanged = self._copy(names)
        except Exception as error:  # never let the thread die: the session must go on
            logger.warning("copy to the database failed, retrying: %s", error)
            self._close()
            self._restore(names, full=True)
            return False
        finally:
            self._sync_lock.release()
        elapsed = self._monotonic() - started
        if names is None:
            logger.info(
                "synced %d files in %.1f s (full: %d unchanged)", copied, elapsed, unchanged
            )
        else:
            logger.info("synced %d files in %.1f s", copied, elapsed)
        return True

    def _copy(self, names: set[str] | None) -> tuple[int, int]:
        """A connection the database dropped while idle (hours between the exits and the scan)
        is reopened once at once, without a warning; any other failure is raised."""
        reused = self._replica is not None
        if self._replica is None:
            self._replica = self._open_replica()
        try:
            return copy_files(self._local, self._replica, self._since, names)
        except Exception as error:
            if not (reused and _dropped(error)):
                raise
        self._close()
        self._replica = self._open_replica()
        logger.info("reconnected to Postgres")
        return copy_files(self._local, self._replica, self._since, names)

    def _run(self) -> None:
        delay = 0.0
        while True:
            self._wake.wait()
            if not self._stopping.is_set():
                self._wait_for_quiet()
            if self._pending() and not self.flush():
                if self._stopping.is_set():
                    break
                delay = min(max(2 * delay, self._flush_seconds), self._retry_max_seconds)
                self._stopping.wait(delay)
                self._wake.set()
                continue
            delay = 0.0
            if self._stopping.is_set():
                break
            with self._mutex:
                if not self._dirty and not self._full:
                    self._wake.clear()
        self._close()

    def _wait_for_quiet(self) -> None:
        while not self._stopping.is_set():
            self._wake.clear()
            if not self._wake.wait(self._flush_seconds):
                return

    def _pending(self) -> bool:
        with self._mutex:
            return self._full or bool(self._dirty)

    def _restore(self, names: set[str] | None, full: bool) -> None:
        with self._mutex:
            self._dirty |= names or set()
            self._full = self._full or full

    def _close(self) -> None:
        if self._replica is not None:
            try:
                self._replica.close()
            except Exception as error:
                logger.warning("could not close the database connection: %s", error)
            self._replica = None


def _dropped(error: BaseException) -> bool:
    """A lost connection, raised by psycopg or wrapped by the replica (RepositoryError)."""
    lost = (psycopg.OperationalError, psycopg.InterfaceError)
    return isinstance(error, lost) or isinstance(error.__cause__, lost)
