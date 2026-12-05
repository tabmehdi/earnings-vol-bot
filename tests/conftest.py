import os
from collections.abc import Iterator
from typing import Any

import pytest

# The CI postgres job sets it to its service container. Its own name, so a shell holding the
# replica's DATABASE_URL never runs the tests against it.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")

needs_postgres = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set (the CI postgres job sets it)"
)


@pytest.fixture
def connection() -> Iterator[Any]:
    """A connection to the test database with every migration applied; whatever a test writes
    is rolled back (the replica's own transactions become savepoints)."""
    from evbot.adapters.postgres_replica import PostgresReplica
    from evbot.main_sync import MIGRATIONS, connect

    with connect(TEST_DATABASE_URL) as open_connection:
        PostgresReplica(open_connection).apply_migrations(MIGRATIONS)
        with open_connection.transaction(force_rollback=True):
            yield open_connection
