import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from time import monotonic, sleep
from typing import Literal
from uuid import uuid4

from tenant_ledger.auth import Principal
from tenant_ledger.models import Currency, Movement

DATABASE_TIMEOUT = 5
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS entries (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    external_ref TEXT NOT NULL,
    client_ref TEXT NOT NULL,
    to_client_ref TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('deposit', 'withdrawal', 'fee', 'transfer')),
    currency TEXT NOT NULL CHECK (currency IN ('USD', 'EUR', 'GBP', 'JPY')),
    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
    effective_on TEXT NOT NULL,
    actor TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    reversal_of TEXT,
    PRIMARY KEY (tenant, id),
    UNIQUE (tenant, external_ref),
    UNIQUE (tenant, reversal_of),
    FOREIGN KEY (tenant, reversal_of) REFERENCES entries (tenant, id),
    CHECK ((kind = 'transfer' AND to_client_ref IS NOT NULL AND to_client_ref != client_ref)
        OR (kind != 'transfer' AND to_client_ref IS NULL))
) STRICT;

CREATE INDEX IF NOT EXISTS entries_by_client_date ON entries (tenant, client_ref, effective_on);
CREATE INDEX IF NOT EXISTS entries_by_destination_date
    ON entries (tenant, to_client_ref, effective_on) WHERE to_client_ref IS NOT NULL;

CREATE TRIGGER IF NOT EXISTS entries_no_update BEFORE UPDATE ON entries
BEGIN
    SELECT RAISE(ABORT, 'Ledger entries are immutable');
END;

CREATE TRIGGER IF NOT EXISTS entries_no_delete BEFORE DELETE ON entries
BEGIN
    SELECT RAISE(ABORT, 'Ledger entries are immutable');
END;
COMMIT;
"""


def is_busy(exc: sqlite3.OperationalError) -> bool:
    # The primary result code is the low byte of SQLite's extended result code.
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


@dataclass(frozen=True)
class WriteResult:
    status: Literal["created", "duplicate", "conflict"]
    entry_id: str | None = None


@dataclass
class Totals:
    inflows: int = 0
    outflows: int = 0
    fees: int = 0

    @property
    def net(self) -> int:
        return self.inflows - self.outflows - self.fees


class LedgerStore:
    def __init__(self, path: Path):
        self.path = path

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=DATABASE_TIMEOUT, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA recursive_triggers = ON")
        return db

    def initialize(self) -> None:
        with closing(self.connect()) as db:
            # Switching journal mode on a new file can return BUSY immediately
            # if another worker is also opening it, bypassing SQLite's timeout.
            deadline = monotonic() + DATABASE_TIMEOUT
            while True:
                try:
                    mode = db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                    break
                except sqlite3.OperationalError as exc:
                    if not is_busy(exc) or monotonic() >= deadline:
                        raise
                    sleep(0.05)
            if mode != "wal":
                raise RuntimeError("Could not enable WAL for the ledger database")
            db.executescript(SCHEMA)

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def get_entry(self, db: sqlite3.Connection, tenant: str, entry_id: str) -> sqlite3.Row | None:
        return db.execute(
            """
            SELECT original.*, reversal.id AS reversed_by
            FROM entries AS original
            LEFT JOIN entries AS reversal
                ON reversal.tenant = original.tenant AND reversal.reversal_of = original.id
            WHERE original.tenant = ? AND original.id = ?
            """,
            (tenant, entry_id),
        ).fetchone()

    def totals(
        self, tenant: str, client_ref: str, start: date, end: date
    ) -> dict[Currency, Totals]:
        # Both legs are read in one snapshot. Python integers keep long histories exact.
        with closing(self.connect()) as db:
            rows = db.execute(
                """
                SELECT currency, amount_minor, reversal_of,
                    CASE kind WHEN 'deposit' THEN 'inflows' WHEN 'fee' THEN 'fees'
                        ELSE 'outflows' END AS category
                FROM entries
                WHERE tenant = :tenant AND client_ref = :client
                    AND effective_on BETWEEN :start AND :end
                UNION ALL
                SELECT currency, amount_minor, reversal_of, 'inflows' AS category
                FROM entries
                WHERE tenant = :tenant AND to_client_ref = :client
                    AND effective_on BETWEEN :start AND :end
                """,
                {
                    "tenant": tenant,
                    "client": client_ref,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                },
            )
            totals: dict[Currency, Totals] = defaultdict(Totals)
            for row in rows:
                amount = row["amount_minor"] if row["reversal_of"] is None else -row["amount_minor"]
                current = totals[row["currency"]]
                match row["category"]:
                    case "inflows":
                        current.inflows += amount
                    case "outflows":
                        current.outflows += amount
                    case "fees":
                        current.fees += amount
        return dict(totals)

    def write(
        self, db: sqlite3.Connection, principal: Principal, movement: Movement
    ) -> WriteResult:
        fields = asdict(movement)
        entry_id = uuid4().hex
        inserted = db.execute(
            """
            INSERT INTO entries (
                tenant, id, external_ref, client_ref, to_client_ref, kind, currency,
                amount_minor, effective_on, actor, recorded_at, reversal_of
            ) VALUES (
                :tenant, :id, :external_ref, :client_ref, :to_client_ref, :kind, :currency,
                :amount_minor, :effective_on, :actor, :recorded_at, :reversal_of
            ) ON CONFLICT DO NOTHING
            """,
            fields
            | {
                "tenant": principal.tenant,
                "id": entry_id,
                "actor": principal.actor,
                "recorded_at": datetime.now(UTC).isoformat(timespec="microseconds"),
            },
        )
        if inserted.rowcount == 1:
            return WriteResult("created", entry_id)

        existing = db.execute(
            "SELECT * FROM entries WHERE tenant = ? AND external_ref = ?",
            (principal.tenant, movement.external_ref),
        ).fetchone()
        if existing is not None and all(existing[key] == value for key, value in fields.items()):
            return WriteResult("duplicate", existing["id"])
        return WriteResult("conflict")
