"""Writes the local records into the Phase 6 Postgres schema, following ADR 0008's mapping."""

import logging
import re
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

import psycopg

from evbot.app.scanner import SPREAD_LOCKED
from evbot.domain.events import EarningsEvent
from evbot.domain.market_time import NEW_YORK
from evbot.domain.orders import OrderTicket
from evbot.domain.records import (
    DayMarks,
    DayPrints,
    EarningsList,
    OrderLog,
    RecordContent,
    RecordFile,
    SessionLog,
)
from evbot.domain.scans import ScanRecord
from evbot.domain.signals import Signal
from evbot.domain.spreads import CalendarSpread
from evbot.domain.trades import Fill, Position
from evbot.ports.errors import RepositoryError
from evbot.strategy.filters import AVG_VOLUME, IV_RV, SPREAD_AVAILABLE, TERM_SLOPE

logger = logging.getLogger(__name__)

# Signals written before they had ids get uuid5(SIGNAL_NAMESPACE, "kind|started_at|symbol").
SIGNAL_NAMESPACE = uuid.UUID("782abe9d-5e30-45d9-bf6d-6a0fb0866c87")
UNSENT = ("pending:", "rejected:")  # order ids made up locally, not the broker's
REPLACED = re.compile(r"(.+)-r(\d+)")
LOCKED_AT = re.compile(r"locked from the scheduled scan at (\S+)$")


def _upsert(table: str, key: str, columns: str, *, update: bool = True, **values: str) -> str:
    """An insert of named parameters, one per column ("name" or "name::type"); values give a
    column its own SQL. On a key conflict it updates every other column, or does nothing."""
    placeholders: dict[str, str] = {}
    for column in columns.split():
        name, _, cast = column.partition("::")
        placeholders[name] = f"%({name})s::{cast}" if cast else f"%({name})s"
    placeholders.update(values)
    keys = {name.strip() for name in key.split(",")}
    changes = ", ".join(f"{name} = excluded.{name}" for name in placeholders if name not in keys)
    action = f"update set {changes}" if update and changes else "nothing"
    return (
        f"insert into {table} ({', '.join(placeholders)}) "
        f"values ({', '.join(placeholders.values())}) on conflict ({key}) do {action}"
    )


FILL = "price filled_at order_id front_bid front_ask back_bid back_ask spot front_fill_price back_fill_price commission"  # noqa: E501
SPREAD = "front_expiry back_expiry strike option_right::option_right"

EVENT_INSERT = _upsert(
    "earnings_events", "symbol, report_date", "symbol report_date timing::report_timing",
    update=False,
)  # fmt: skip
EVENT_IDS = (
    "select symbol, report_date, id from earnings_events "
    "join unnest(%s::text[], %s::date[]) as wanted (symbol, report_date) "
    "using (symbol, report_date)"
)
SEEN_UPSERT = _upsert(
    "earnings_seen", "event_id, seen_on", "event_id seen_on timing::report_timing"
)
LATEST_TIMING = (
    "update earnings_events set timing = latest.timing from ("
    "select distinct on (event_id) event_id, timing from earnings_seen "
    "where event_id = any(%s::bigint[]) order by event_id, seen_on desc) as latest "
    "where earnings_events.id = latest.event_id and earnings_events.timing <> latest.timing"
)
SCAN_UPSERT = (
    _upsert(
        "scans", "kind, started_at",
        "kind::scan_kind started_at trade_date finished_at entry_deadline risk_free_rate "
        "rate_source",
    )
    + " returning id"
)  # fmt: skip
SIGNAL_UPSERT = _upsert(
    "signals", "signal_id",
    "signal_id::uuid scan_id event_id as_of chain_as_of verdict::verdict avg_volume_30d "
    "iv30_rv30 term_slope volume_ok iv_rv_ok slope_ok spread_ok reason_codes::reason_code[] "
    f"reason_detail spot spot_at {SPREAD} front_bid front_ask front_iv front_quoted_at back_bid "
    "back_ask back_iv back_quoted_at front_oi back_oi stale_quotes_dropped",
    locked_from_scan_id=(
        "(select id from scans where kind = 'scheduled' and started_at = %(locked_at)s)"
    ),
)  # fmt: skip
ORDER_INSERT = _upsert(
    "orders", "client_order_id",
    "client_order_id base_client_order_id replace_number position_id symbol "
    f"intent::order_intent leg::spread_leg quantity {SPREAD}",
    update=False,
)  # fmt: skip
STATE_UPSERT = _upsert(
    "order_states", "client_order_id, seq",
    "client_order_id seq broker_order_id status::order_status limit_price submitted_at "
    "filled_quantity fill_price broker_filled_at front_fill_price back_fill_price "
    "priced_attempt priced_scheduled priced_held priced_fetched_at priced_front_bid "
    "priced_front_ask priced_front_quoted_at priced_back_bid priced_back_ask "
    "priced_back_quoted_at priced_spot priced_spot_at fill_front_bid fill_front_ask "
    "fill_back_bid fill_back_ask fill_spot fill_fetched_at",
)  # fmt: skip
POSITION_UPSERT = _upsert(
    "positions", "position_id",
    "position_id parent_position_id entry_signal_id::uuid status::position_status symbol "
    f"{SPREAD} quantity "
    + " ".join(f"{leg}_{name}" for leg in ("entry", "exit") for name in FILL.split())
    + " front_closed_price front_closed_filled_at front_closed_order_id exit_at "
    "spread_cost_round_trip spread_cost_mid fill_source",
)  # fmt: skip
PRINT_INSERT = _upsert(
    "calendar_prints", "trade_date, symbol, front_expiry, back_expiry, strike, traded_at, ordinal",
    f"trade_date symbol {SPREAD} traded_at ordinal size front_price back_price",
)  # fmt: skip
MARK_INSERT = _upsert(
    "leg_marks", "taken_at, purpose, symbol, front_expiry, back_expiry, strike, option_right",
    f"taken_at purpose::mark_purpose trade_date symbol {SPREAD} front_bid front_ask "
    "front_quoted_at back_bid back_ask back_quoted_at spot reason signal_id::uuid position_id",
    update=False,
)  # fmt: skip
SESSION_UPSERT = _upsert(
    "sessions", "started_at",
    "started_at trade_date finished_at status::session_status equity scans candidates "
    "orders_sent fills errors",
)  # fmt: skip
SYNCED_UPSERT = _upsert("synced_files", "name", "name sha256", synced_at="now()")


class PostgresReplica:
    """The Postgres copy of the local records. Each file goes in one transaction together with
    its checksum in synced_files, so a file counts as synced exactly when its rows landed."""

    def __init__(self, connection: psycopg.Connection[Any]) -> None:
        self._connection = connection

    def apply_migrations(self, folder: Path) -> None:
        """Runs the migrations the database lacks, in order. A database that ran a migration
        this code does not know is refused: newer code wrote it, and this code would write
        rows that schema may not take."""
        known = {path.name.split("_", 1)[0]: path for path in sorted(folder.glob("*.sql"))}
        try:
            applied = self._applied_versions()
            unknown = sorted(applied - known.keys())
            if unknown:
                raise RepositoryError(
                    f"the database has migration {', '.join(unknown)}, which this code does "
                    "not know: update the code before syncing"
                )
            for version in sorted(known.keys() - applied):
                self._connection.execute(known[version].read_text(encoding="utf-8"))
                logger.info("applied migration %s", known[version].name)
        except psycopg.Error as error:
            raise RepositoryError(f"cannot apply the migrations: {error}") from error

    def synced_files(self) -> dict[str, str]:
        """The name and checksum of every file synced so far."""
        try:
            rows = self._connection.execute("select name, sha256 from synced_files").fetchall()
        except psycopg.Error as error:
            raise RepositoryError(f"cannot read synced_files: {error}") from error
        return {name: sha256 for name, sha256 in rows}

    def close(self) -> None:
        self._connection.close()

    def save(self, file: RecordFile) -> None:
        try:
            with self._connection.transaction():
                self._write(file.content)
                self._connection.execute(SYNCED_UPSERT, {"name": file.name, "sha256": file.sha256})
        except psycopg.Error as error:
            raise RepositoryError(f"cannot sync {file.name}: {error}") from error

    def _applied_versions(self) -> set[str]:
        (table,) = self._one("select to_regclass('schema_migrations')::text")
        if table is None:
            return set()
        rows = self._connection.execute("select version from schema_migrations").fetchall()
        return {version for (version,) in rows}

    def _write(self, content: RecordContent) -> None:
        if isinstance(content, EarningsList):
            self._earnings(content)
        elif isinstance(content, ScanRecord):
            self._scan(content)
        elif isinstance(content, OrderLog):
            self._orders(content)
        elif isinstance(content, Position):
            self._position(content)
        elif isinstance(content, DayPrints):
            self._prints(content)
        elif isinstance(content, DayMarks):
            self._marks(content)
        else:
            self._sessions(content)

    def _earnings(self, earnings: EarningsList) -> None:
        ids = self._event_ids(earnings.events)
        self._many(
            SEEN_UPSERT,
            [
                {
                    "event_id": ids[(event.symbol, event.report_date)],
                    "seen_on": earnings.seen_on,
                    "timing": event.timing.value,
                }
                for event in earnings.events
            ],
        )
        # The latest list a report was on gives its timing, whatever order files sync in.
        self._connection.execute(LATEST_TIMING, (list(ids.values()),))

    def _scan(self, scan: ScanRecord) -> None:
        (scan_id,) = self._one(
            SCAN_UPSERT,
            {
                "kind": scan.kind.value,
                "started_at": scan.started_at,
                "trade_date": scan.started_at.astimezone(NEW_YORK).date(),
                "finished_at": scan.finished_at,
                "entry_deadline": scan.entry_deadline,
                "risk_free_rate": scan.risk_free_rate,
                "rate_source": scan.rate_source,
            },
        )
        ids = self._event_ids(signal.event for signal in scan.signals)
        self._many(SIGNAL_UPSERT, [_signal_row(scan, scan_id, ids, s) for s in scan.signals])

    def _orders(self, log: OrderLog) -> None:
        # An order's states all land in the file of its submitted_at day, so counting within
        # the file gives the same seq as counting across every log.
        orders: dict[str, dict[str, object]] = {}
        states: list[dict[str, object]] = []
        seen: Counter[str] = Counter()
        for ticket in log.tickets:
            orders.setdefault(ticket.client_order_id, _order_row(ticket))
            states.append(_state_row(ticket, seen[ticket.client_order_id]))
            seen[ticket.client_order_id] += 1
        self._many(ORDER_INSERT, list(orders.values()))
        self._many(STATE_UPSERT, states)

    def _position(self, position: Position) -> None:
        signal_id = position.entry_signal_id
        if signal_id and self._missing_signal(signal_id):
            raise RepositoryError(
                f"position {position.position_id} points to signal {signal_id}, which is not "
                "in the database; fix the position file or sync that signal's scan by hand"
            )
        self._connection.execute(POSITION_UPSERT, _position_row(position))

    def _prints(self, day_prints: DayPrints) -> None:
        # The local file holds the whole day, so the day is replaced whole.
        self._connection.execute(
            "delete from calendar_prints where trade_date = %s", (day_prints.day,)
        )
        ordinals: Counter[tuple[object, ...]] = Counter()
        rows: list[dict[str, object]] = []
        for printed in day_prints.prints:
            spread = printed.spread
            key = (spread.underlying, *_spread_columns(spread).values(), printed.traded_at)
            rows.append(
                {
                    "trade_date": day_prints.day,
                    "symbol": spread.underlying,
                    **_spread_columns(spread),
                    "traded_at": printed.traded_at,
                    "ordinal": ordinals[key],
                    "size": printed.size,
                    "front_price": printed.front_price,
                    "back_price": printed.back_price,
                }
            )
            ordinals[key] += 1
        self._many(PRINT_INSERT, rows)

    def _marks(self, day_marks: DayMarks) -> None:
        # Marks never change once taken: a file synced again only adds its new lines.
        self._many(
            MARK_INSERT,
            [
                {
                    "taken_at": mark.taken_at,
                    "purpose": mark.purpose.value,
                    "trade_date": day_marks.day,
                    "symbol": mark.spread.underlying,
                    **_spread_columns(mark.spread),
                    **_fields("front", mark.front, "bid ask quoted_at"),
                    **_fields("back", mark.back, "bid ask quoted_at"),
                    "spot": mark.spot,
                    "reason": mark.reason or None,
                    "signal_id": mark.signal_id or None,
                    "position_id": mark.position_id or None,
                }
                for mark in day_marks.marks
            ],
        )

    def _sessions(self, log: SessionLog) -> None:
        self._many(
            SESSION_UPSERT,
            [
                {
                    "started_at": record.started_at,
                    "trade_date": record.day,
                    **_fields("", record, "finished_at status equity scans candidates"),
                    **_fields("", record, "orders_sent fills errors"),
                }
                for record in log.records
            ],
        )

    def _event_ids(self, events: Iterable[EarningsEvent]) -> dict[tuple[str, date], int]:
        timings = {(event.symbol, event.report_date): event.timing.value for event in events}
        if not timings:
            return {}
        self._many(
            EVENT_INSERT,
            [{"symbol": s, "report_date": d, "timing": t} for (s, d), t in timings.items()],
        )
        rows = self._connection.execute(
            EVENT_IDS, ([s for s, _ in timings], [d for _, d in timings])
        ).fetchall()
        return {(symbol, day): event_id for symbol, day, event_id in rows}

    def _missing_signal(self, signal_id: str) -> bool:
        found = self._connection.execute(
            "select 1 from signals where signal_id = %s::uuid", (signal_id,)
        ).fetchone()
        return found is None

    def _many(self, query: str, rows: list[dict[str, object]]) -> None:
        if rows:
            with self._connection.cursor() as cursor:
                cursor.executemany(query, rows)

    def _one(self, query: str, params: Mapping[str, object] | None = None) -> tuple[Any, ...]:
        row = self._connection.execute(query, params).fetchone()
        if row is None:
            raise RepositoryError(f"no row returned by {query}")
        return tuple(row)


def position_status(position: Position) -> str:
    """ADR 0008's order: an exit fill, then exit_failed, then a front bought back."""
    if position.exit is not None:
        return "closed"
    if position.exit_failed:
        return "exit_failed"
    if position.front_closed is not None:
        return "closing"
    return "open"


def replace_chain(client_order_id: str) -> tuple[str, int]:
    """The walk an order belongs to and its replace number, from the -rN suffix."""
    match = REPLACED.fullmatch(client_order_id)
    return (match.group(1), int(match.group(2))) if match else (client_order_id, 0)


def signal_count(signal: Signal, key: str) -> int | None:
    """A count a filter recorded: in its numbers or, in old lines, as "key=123" in its text."""
    for result in signal.filters:
        value = dict(result.numbers).get(key)
        if value is not None:
            return int(value)
    for result in signal.filters:
        match = re.search(rf"\b{key}=(\d+)", result.detail)
        if match:
            return int(match.group(1))
    return None


def locked_scan_time(signal: Signal) -> datetime | None:
    """When the scheduled scan that set a re-check's contracts ran."""
    for result in signal.filters:
        match = LOCKED_AT.search(result.detail) if result.name == SPREAD_LOCKED else None
        if match:
            return datetime.fromisoformat(match.group(1))
    return None


def old_signal_id(scan: ScanRecord, signal: Signal) -> uuid.UUID:
    text = f"{scan.kind.value}|{scan.started_at.isoformat()}|{signal.event.symbol}"
    return uuid.uuid5(SIGNAL_NAMESPACE, text)


def _fields(prefix: str, source: object | None, names: str) -> dict[str, object]:
    """Columns named prefix_name (or name) from source's attributes; all null with no source."""
    return {
        f"{prefix}_{name}" if prefix else name: None if source is None else getattr(source, name)
        for name in names.split()
    }


def _spread_columns(spread: CalendarSpread | None) -> dict[str, object]:
    if spread is None:
        return dict.fromkeys(("front_expiry", "back_expiry", "strike", "option_right"))
    return {
        "front_expiry": spread.front.contract.expiry,
        "back_expiry": spread.back.contract.expiry,
        "strike": spread.strike,
        "option_right": spread.front.contract.right.value,
    }


def _signal_row(
    scan: ScanRecord, scan_id: int, event_ids: dict[tuple[str, date], int], signal: Signal
) -> dict[str, object]:
    passed = {result.name: result.passed for result in signal.filters}
    failed = [result for result in signal.filters if not result.passed]
    prices = signal.prices
    return {
        "signal_id": signal.signal_id or str(old_signal_id(scan, signal)),
        "scan_id": scan_id,
        "event_id": event_ids[(signal.event.symbol, signal.event.report_date)],
        "as_of": signal.as_of,
        "chain_as_of": signal.chain_as_of,
        "verdict": signal.verdict.value,
        **_fields("", signal.metrics, "avg_volume_30d iv30_rv30 term_slope"),
        "volume_ok": passed.get(AVG_VOLUME),
        "iv_rv_ok": passed.get(IV_RV),
        "slope_ok": passed.get(TERM_SLOPE),
        "spread_ok": passed.get(SPREAD_AVAILABLE),
        "reason_codes": [result.code.value for result in failed if result.code is not None],
        "reason_detail": "; ".join(result.detail for result in failed if result.detail) or None,
        **_fields("", prices, "spot spot_at"),
        **_spread_columns(signal.spread),
        **_fields("front", prices and prices.front, "bid ask iv quoted_at"),
        **_fields("back", prices and prices.back, "bid ask iv quoted_at"),
        "front_oi": signal_count(signal, "front_open_interest"),
        "back_oi": signal_count(signal, "back_open_interest"),
        "stale_quotes_dropped": signal_count(signal, "stale_quotes_dropped"),
        "locked_at": locked_scan_time(signal),
    }


def _order_row(ticket: OrderTicket) -> dict[str, object]:
    base, number = replace_chain(ticket.client_order_id)
    return {
        "client_order_id": ticket.client_order_id,
        "base_client_order_id": base,
        "replace_number": number,
        "position_id": ticket.position_id,
        "symbol": ticket.spread.underlying,
        "intent": ticket.intent.value,
        "leg": None if ticket.leg is None else ticket.leg.value,
        "quantity": ticket.quantity,
        **_spread_columns(ticket.spread),
    }


def _state_row(ticket: OrderTicket, seq: int) -> dict[str, object]:
    pricing, market = ticket.priced_from, ticket.fill_market
    return {
        "client_order_id": ticket.client_order_id,
        "seq": seq,
        "broker_order_id": None if ticket.order_id.startswith(UNSENT) else ticket.order_id,
        "status": ticket.status.value,
        **_fields("", ticket, "limit_price submitted_at filled_quantity fill_price"),
        **_fields("", ticket, "broker_filled_at front_fill_price back_fill_price"),
        **_fields("priced", pricing, "attempt scheduled held fetched_at spot spot_at"),
        **_fields("priced_front", pricing and pricing.front, "bid ask quoted_at"),
        **_fields("priced_back", pricing and pricing.back, "bid ask quoted_at"),
        **_fields("fill_front", market and market.front, "bid ask"),
        **_fields("fill_back", market and market.back, "bid ask"),
        **_fields("fill", market, "spot fetched_at"),
    }


def _fill_row(prefix: str, fill: Fill | None) -> dict[str, object]:
    return {
        f"{prefix}_price": None if fill is None else fill.net_price,
        f"{prefix}_order_id": None if fill is None else fill.order_id or None,
        **_fields(prefix, fill, "filled_at spot front_fill_price back_fill_price commission"),
        **_fields(f"{prefix}_front", fill and fill.front, "bid ask"),
        **_fields(f"{prefix}_back", fill and fill.back, "bid ask"),
    }


def _position_row(position: Position) -> dict[str, object]:
    front, cost = position.front_closed, position.spread_cost
    parent = position.position_id.rpartition(":")[0]
    return {
        "position_id": position.position_id,
        "parent_position_id": parent or None,
        "entry_signal_id": position.entry_signal_id or None,
        "status": position_status(position),
        "symbol": position.symbol,
        **_spread_columns(position.spread),
        "quantity": position.entry.quantity,
        **_fill_row("entry", position.entry),
        **_fill_row("exit", position.exit),
        "front_closed_price": None if front is None else front.net_price,
        "front_closed_filled_at": None if front is None else front.filled_at,
        "front_closed_order_id": None if front is None else front.order_id or None,
        "exit_at": position.exit_at,
        "spread_cost_round_trip": None if cost is None else cost.round_trip,
        "spread_cost_mid": None if cost is None else cost.mid_debit,
        "fill_source": position.fill_source,
    }
