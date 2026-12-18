from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import pytest

from evbot.adapters.jsonl_trade_repository import JsonlTradeRepository
from evbot.adapters.replica_sync import copy_files
from evbot.domain.records import RecordFile
from evbot.ports.errors import RepositoryError
from tests.adapters.test_jsonl_record_files import SINCE, save_a_day


@dataclass
class FakeReplica:
    """Remembers what it saved, like synced_files; fails on the names in failing."""

    synced: dict[str, str] = field(default_factory=dict)
    failing: frozenset[str] = frozenset()
    saved: list[str] = field(default_factory=list)

    def synced_files(self) -> dict[str, str]:
        return dict(self.synced)

    def save(self, file: RecordFile) -> None:
        if file.name in self.failing:
            raise RepositoryError(f"cannot sync {file.name}: connection lost")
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
