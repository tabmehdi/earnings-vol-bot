"""The Phase 6 schema: checked against the code here, applied to a real Postgres in CI."""

import os
import re
from enum import Enum
from pathlib import Path

import pytest

from evbot.domain.events import ReportTiming
from evbot.domain.marks import MarkPurpose
from evbot.domain.options import OptionRight
from evbot.domain.orders import OrderIntent, OrderStatus, SpreadLeg
from evbot.domain.scans import ScanKind
from evbot.domain.signals import ReasonCode, Verdict

MIGRATIONS = sorted((Path(__file__).parents[1] / "migrations").glob("*.sql"))
SQL = "\n".join(path.read_text(encoding="utf-8") for path in MIGRATIONS)

# Every Postgres enum mirrors one in the code, value for value.
CODE_ENUMS: dict[str, type[Enum]] = {
    "reason_code": ReasonCode,
    "verdict": Verdict,
    "scan_kind": ScanKind,
    "report_timing": ReportTiming,
    "order_status": OrderStatus,
    "order_intent": OrderIntent,
    "spread_leg": SpreadLeg,
    "option_right": OptionRight,
    "mark_purpose": MarkPurpose,
}


def sql_enums() -> dict[str, list[str]]:
    found = re.findall(r"create type (\w+) as enum \(([^)]*)\)", SQL)
    return {name: re.findall(r"'([^']+)'", values) for name, values in found}


def sql_tables() -> dict[str, str]:
    """Table name to its column list, for every CREATE TABLE."""
    found = re.findall(r"create table if not exists (\w+) \((.*?)\n\);", SQL, flags=re.S)
    return dict(found)


# Static checks (no database)


@pytest.mark.parametrize("name", sorted(CODE_ENUMS))
def test_each_postgres_enum_has_exactly_the_codes_values(name: str) -> None:
    assert sql_enums()[name] == [member.value for member in CODE_ENUMS[name]]


def test_every_table_has_a_primary_key() -> None:
    tables = sql_tables()
    assert tables
    assert [name for name, body in tables.items() if "primary key" not in body] == []


def test_every_table_has_row_level_security_and_no_policy() -> None:
    secured = set(re.findall(r"alter table (\w+) enable row level security;", SQL))
    assert secured == set(sql_tables())
    assert "create policy" not in SQL.lower()


# Applied to a real Postgres (the CI job sets TEST_DATABASE_URL to its service container).
# Its own name, so a shell holding the replica's DATABASE_URL never runs this against it.

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.mark.postgres
@pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set (the CI postgres job sets it)"
)
def test_the_migrations_apply_twice_and_take_one_row_per_table() -> None:
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as connection:
        connection.execute(SQL)
        connection.execute(SQL)  # idempotent: a second run changes nothing and does not fail

        versions = connection.execute("select version from schema_migrations order by 1")
        assert versions.fetchall() == [(path.name[:3],) for path in MIGRATIONS]
        rls = dict(
            connection.execute(
                "select relname, relrowsecurity from pg_class "
                "where relnamespace = 'public'::regnamespace and relkind = 'r'"
            ).fetchall()
        )
        assert rls and all(rls.values())

        with connection.transaction(force_rollback=True):  # nothing persists: safe to re-run
            insert_one_row_per_table(connection)
            unsettled = connection.execute(
                "select count(*) from positions where status <> 'closed'"
            ).fetchone()
            assert unsettled == (1,)


def insert_one_row_per_table(connection: object) -> None:
    execute = connection.execute  # type: ignore[attr-defined]
    event_id = execute(
        "insert into earnings_events (symbol, report_date, timing) "
        "values ('AAPL', '2026-11-20', 'bmo') returning id"
    ).fetchone()[0]
    execute(
        "insert into earnings_seen (event_id, seen_on, timing) values (%s, '2026-11-19', 'bmo')",
        (event_id,),
    )
    scan_id = execute(
        "insert into scans (kind, started_at, trade_date, finished_at) "
        "values ('scheduled', '2026-11-19 15:25-05', '2026-11-19', '2026-11-19 15:26-05') "
        "returning id"
    ).fetchone()[0]
    execute(
        "insert into signals (signal_id, scan_id, event_id, as_of, verdict, reason_codes) "
        "values ('6f9b2a4e-1d3c-4b7a-9e8f-0a1b2c3d4e5f', %s, %s, '2026-11-19 15:25-05', "
        "'avoid', '{no_fresh_quotes}')",
        (scan_id, event_id),
    )
    execute(
        "insert into orders (client_order_id, base_client_order_id, symbol, intent, quantity, "
        "front_expiry, back_expiry, strike, option_right) values ('AAPL-2026-11-20-open', "
        "'AAPL-2026-11-20-open', 'AAPL', 'open', 1, '2026-11-20', '2026-12-18', 100, 'call')"
    )
    execute(
        "insert into order_states (client_order_id, seq, status, limit_price, submitted_at) "
        "values ('AAPL-2026-11-20-open', 0, 'pending', 2.10, '2026-11-19 15:45-05')"
    )
    execute(
        "insert into positions (position_id, entry_signal_id, status, symbol, front_expiry, "
        "back_expiry, strike, option_right, quantity, entry_price, entry_filled_at) values "
        "('AAPL-2026-11-20-open', '6f9b2a4e-1d3c-4b7a-9e8f-0a1b2c3d4e5f', 'open', 'AAPL', "
        "'2026-11-20', '2026-12-18', 100, 'call', 1, 2.10, '2026-11-19 15:46-05')"
    )
    execute(
        "insert into calendar_prints (trade_date, symbol, front_expiry, back_expiry, strike, "
        "option_right, traded_at, ordinal, size, front_price, back_price) values ('2026-11-19', "
        "'AAPL', '2026-11-20', '2026-12-18', 100, 'call', '2026-11-19 15:48:46-05', 0, 3, "
        "4.45, 5.95)"
    )
    execute(
        "insert into sessions (started_at, trade_date, finished_at, status, equity, scans, "
        "candidates, orders_sent, fills, errors) values ('2026-11-19 09:00-05', '2026-11-19', "
        "'2026-11-19 16:00-05', 'finished', 100000.00, 3, 1, 6, 1, 0)"
    )
    execute(
        "insert into leg_marks (taken_at, purpose, trade_date, symbol, front_expiry, back_expiry, "
        "strike, option_right) values ('2026-11-20 09:46-05', 'exit_mark', '2026-11-20', 'AAPL', "
        "'2026-11-20', '2026-12-18', 100, 'call')"
    )
    execute("insert into synced_files (name, sha256) values ('trades/sessions.jsonl', 'ab12')")
