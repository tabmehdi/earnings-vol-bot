import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path

import psycopg
import pytest

from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.adapters.replica_sync import ReplicaWorker, copy_files
from evbot.domain.records import RecordFile
from evbot.ports.errors import RepositoryError
from tests.adapters.test_jsonl_record_files import SESSION, SINCE, save_a_day


@dataclass
class FakeReplica:
    """Remembers what it saved, like synced_files; fails on the names in failing."""

    synced: dict[str, str] = field(default_factory=dict)
    failing: frozenset[str] = frozenset()
    saved: list[str] = field(default_factory=list)
    drops: int = 0  # the next saves that find the connection gone

    def synced_files(self) -> dict[str, str]:
        return dict(self.synced)

    def save(self, file: RecordFile) -> None:
        if file.name in self.failing:
            raise RepositoryError(f"cannot sync {file.name}: connection lost")
        if self.drops:
            self.drops -= 1
            lost = psycopg.OperationalError("server closed the connection unexpectedly")
            raise RepositoryError(f"cannot sync {file.name}: {lost}") from lost
        self.synced[file.name] = file.sha256
        self.saved.append(file.name)


def local(tmp_path: Path) -> JsonlTradeRepository:
    repo = JsonlTradeRepository(tmp_path / "signals", tmp_path / "trades")
    save_a_day(repo)
    return repo


def test_only_files_the_database_lacks_are_copied(tmp_path: Path) -> None:
    repo, replica = local(tmp_path), FakeReplica()
    first = copy_files(repo, replica, SINCE)  # type: ignore[arg-type]

    again = copy_files(repo, replica, SINCE)  # type: ignore[arg-type]

    assert first == (7, 0) and again == (0, 7)


def test_named_files_alone_are_copied(tmp_path: Path) -> None:
    repo, replica = local(tmp_path), FakeReplica()

    copied = copy_files(repo, replica, SINCE, {"trades/sessions.jsonl"})  # type: ignore[arg-type]

    assert copied == (1, 0) and replica.saved == ["trades/sessions.jsonl"]


def test_the_first_failure_stops_the_copy_and_names_its_file(tmp_path: Path) -> None:
    repo = local(tmp_path)
    replica = FakeReplica(failing=frozenset({"trades/positions/AAPL-2026-11-20.json"}))

    with pytest.raises(RepositoryError, match=r"AAPL-2026-11-20\.json"):
        copy_files(repo, replica, date(2026, 11, 16))  # type: ignore[arg-type]

    assert "trades/sessions.jsonl" not in replica.saved  # it comes after the position


# The session's background copy


@dataclass
class FakeLock:
    held_elsewhere: bool = False
    taken: int = 0
    released: int = 0

    def acquire(self) -> bool:
        if self.held_elsewhere:
            return False
        self.taken += 1
        return True

    def release(self) -> None:
        self.released += 1


@dataclass
class Opener:
    """Hands out the replica; fails while failures last; counts copies (synced_files calls)."""

    replica: FakeReplica = field(default_factory=FakeReplica)
    failures: int = 0
    opened: int = 0

    def __call__(self) -> FakeReplica:
        if self.failures:
            self.failures -= 1
            raise RepositoryError("connection refused")
        self.opened += 1
        return self.replica


def closable(replica: FakeReplica) -> FakeReplica:
    replica.close = lambda: None  # type: ignore[attr-defined]
    return replica


def worker(
    repo: JsonlTradeRepository, opener: Opener, lock: FakeLock | None = None
) -> ReplicaWorker:
    closable(opener.replica)
    return ReplicaWorker(
        opener,  # type: ignore[arg-type]
        repo,
        SINCE,
        lock or FakeLock(),
        flush_seconds=0.01,
        retry_max_seconds=0.05,
    )


def eventually(condition: Callable[[], bool], seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


def test_the_first_copy_takes_every_file_the_database_lacks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    opener = Opener()
    copier = worker(local(tmp_path), opener)

    with caplog.at_level(logging.INFO):
        assert copier.flush()

    assert len(opener.replica.saved) == 7
    assert "synced 7 files in " in caplog.text and "(full: 0 unchanged)" in caplog.text


def test_after_the_first_copy_only_the_notified_files_are_copied(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo, opener = local(tmp_path), Opener()
    copier = worker(repo, opener)
    copier.flush()
    repo.save_session(replace(SESSION, errors=3))

    copier.notify("trades/sessions.jsonl")
    with caplog.at_level(logging.INFO):
        assert copier.flush()

    assert opener.replica.saved[-1] == "trades/sessions.jsonl" and len(opener.replica.saved) == 8
    assert "synced 1 files in " in caplog.text and "full" not in caplog.records[-1].getMessage()


def test_a_failed_copy_warns_and_the_next_one_copies_everything(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    opener = Opener(failures=1)
    copier = worker(local(tmp_path), opener)

    with caplog.at_level(logging.WARNING):
        assert not copier.flush()
    assert copier.flush()

    assert "copy to the database failed, retrying: connection refused" in caplog.text
    assert len(opener.replica.saved) == 7


def test_a_copy_waits_while_another_sync_holds_the_lock(tmp_path: Path) -> None:
    lock, opener = FakeLock(held_elsewhere=True), Opener()
    copier = worker(local(tmp_path), opener, lock)

    assert not copier.flush()
    lock.held_elsewhere = False
    assert copier.flush()

    assert opener.opened == 1 and len(opener.replica.saved) == 7


def test_the_thread_copies_a_burst_of_writes_at_once_and_stop_copies_the_rest(
    tmp_path: Path,
) -> None:
    file_lock = threading.Lock()
    copier_box: list[ReplicaWorker] = []
    repo = JsonlTradeRepository(
        tmp_path / "signals",
        tmp_path / "trades",
        on_write=lambda name: copier_box[0].notify(name),
        file_lock=file_lock,
    )
    # As in the session, the reader shares the writer's lock: it never sees half a file.
    reader = JsonlTradeRepository(tmp_path / "signals", tmp_path / "trades", file_lock=file_lock)
    opener, sync_lock = Opener(), FakeLock()
    copier = worker(reader, opener, sync_lock)
    copier_box.append(copier)
    copier.start()
    assert eventually(lambda: sync_lock.released == 1)  # the startup copy is over (nothing yet)

    save_a_day(repo)  # seven writes in a burst
    assert eventually(lambda: len(opener.replica.saved) == 7)
    repo.save_session(replace(SESSION, errors=1))
    copier.stop(timeout=3)

    assert opener.replica.saved.count("trades/sessions.jsonl") == 2


def test_a_database_that_never_answers_never_stops_the_session(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    opener = Opener(failures=10_000)
    copier = worker(local(tmp_path), opener)

    with caplog.at_level(logging.WARNING):
        copier.start()
        assert eventually(lambda: "copy to the database failed" in caplog.text)
        copier.stop(timeout=3)

    assert opener.replica.saved == []


# A connection the database dropped while idle


def synced_once(tmp_path: Path) -> tuple[JsonlTradeRepository, Opener, ReplicaWorker]:
    repo, opener = local(tmp_path), Opener()
    copier = worker(repo, opener)
    assert copier.flush()
    repo.save_session(replace(SESSION, errors=2))
    copier.notify("trades/sessions.jsonl")
    return repo, opener, copier


def test_a_dropped_idle_connection_is_reopened_at_once_without_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _, opener, copier = synced_once(tmp_path)
    opener.replica.drops = 1

    with caplog.at_level(logging.INFO):
        assert copier.flush()

    assert opener.opened == 2 and opener.replica.saved[-1] == "trades/sessions.jsonl"
    assert "reconnected to Postgres" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_reconnect_that_fails_too_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _, opener, copier = synced_once(tmp_path)
    opener.replica.drops = 2

    with caplog.at_level(logging.WARNING):
        assert not copier.flush()

    assert opener.opened == 2  # one reconnect, not more
    assert "copy to the database failed, retrying" in caplog.text


def test_any_other_failure_is_not_retried_at_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _, opener, copier = synced_once(tmp_path)
    opener.replica.failing = frozenset({"trades/sessions.jsonl"})

    with caplog.at_level(logging.INFO):
        assert not copier.flush()

    assert opener.opened == 1 and "reconnected" not in caplog.text


def test_a_first_connection_that_fails_is_not_retried_at_once(tmp_path: Path) -> None:
    opener = Opener(failures=1)

    assert not worker(local(tmp_path), opener).flush()

    assert opener.opened == 0 and opener.failures == 0
