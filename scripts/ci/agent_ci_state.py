"""Durable CI inbox and operation ledger for a single tenant on a local volume."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS delivery (
    registration TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    candidate TEXT NOT NULL,
    event TEXT NOT NULL,
    received_at REAL NOT NULL,
    due REAL NOT NULL,
    lease_until REAL NOT NULL DEFAULT 0,
    fence TEXT,
    decision TEXT,
    decided_at REAL,
    PRIMARY KEY (registration, delivery_id)
);
CREATE INDEX IF NOT EXISTS delivery_pending ON delivery(due, lease_until)
    WHERE decision IS NULL;
CREATE INDEX IF NOT EXISTS delivery_candidate ON delivery(candidate, lease_until)
    WHERE decision IS NULL;
CREATE TABLE IF NOT EXISTS budget (
    lane TEXT NOT NULL,
    window TEXT NOT NULL,
    capacity INTEGER NOT NULL,
    PRIMARY KEY (lane, window)
);
CREATE TABLE IF NOT EXISTS operation (
    fence TEXT PRIMARY KEY,
    lane TEXT NOT NULL,
    work_key TEXT NOT NULL,
    budget_window TEXT NOT NULL,
    reserved INTEGER NOT NULL,
    reserved_at REAL NOT NULL,
    actual INTEGER,
    provider_id TEXT,
    settled_at REAL,
    state TEXT NOT NULL DEFAULT 'uncertain'
        CHECK (state IN ('uncertain', 'accepted', 'no_effect')),
    FOREIGN KEY (lane, budget_window) REFERENCES budget(lane, window)
);
CREATE UNIQUE INDEX IF NOT EXISTS operation_active ON operation(lane, work_key)
    WHERE state IN ('uncertain', 'accepted');
CREATE TABLE IF NOT EXISTS pause (lane TEXT PRIMARY KEY);
PRAGMA user_version = 1;
COMMIT;
"""


@dataclass(frozen=True)
class DeliveryClaim:
    registration: str
    delivery_id: str
    fence: str
    event: dict


@dataclass(frozen=True)
class Admission:
    status: str
    fence: str | None = None
    provider_id: str | None = None


class Store:
    """Store committed intake, fenced decisions and spend intents on one host."""

    def __init__(self, path: Path):
        self.path = path
        with self._connection() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.execute("PRAGMA journal_mode = WAL")
                db.executescript(SCHEMA)
            elif version != 1:
                raise ValueError("unsupported CI state version")

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA synchronous = FULL")
            yield db
        finally:
            db.close()

    @contextmanager
    def _write(self):
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()

    def ingest(self, registration: str, delivery_id: str, candidate: str, event: dict) -> bool:
        """Commit sanitized work before the receiver acknowledges the delivery."""
        encoded = json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if not all(0 < len(value) <= 256 for value in (registration, delivery_id, candidate)):
            raise ValueError("invalid delivery identity")
        if len(encoded.encode()) > 8192:
            raise ValueError("event projection exceeds the durable intake limit")
        with self._write() as db:
            previous = db.execute(
                "SELECT candidate, event FROM delivery WHERE registration = ? AND delivery_id = ?",
                (registration, delivery_id),
            ).fetchone()
            if previous is not None:
                if (previous["candidate"], previous["event"]) != (candidate, encoded):
                    raise ValueError("delivery identity reused with different evidence")
                return False
            received = time.time()
            db.execute(
                """INSERT INTO delivery(registration, delivery_id, candidate, event, received_at, due)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (registration, delivery_id, candidate, encoded, received, received),
            )
        return True

    def claim_delivery(self, *, lease_seconds: int = 60) -> DeliveryClaim | None:
        """Claim due observation work independently of provider redelivery."""
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 300:
            raise ValueError("invalid observation lease")
        with self._write() as db:
            now = time.time()
            row = db.execute(
                """SELECT registration, delivery_id, event FROM delivery AS d
                   WHERE d.decision IS NULL AND d.due <= ? AND d.lease_until <= ?
                     AND NOT EXISTS (
                         SELECT 1 FROM delivery AS active
                         WHERE active.candidate = d.candidate
                           AND active.decision IS NULL AND active.lease_until > ?
                     )
                   ORDER BY d.due, d.rowid LIMIT 1""",
                (now, now, now),
            ).fetchone()
            if row is None:
                return None
            fence = uuid.uuid4().hex
            db.execute(
                """UPDATE delivery SET fence = ?, lease_until = ?
                   WHERE registration = ? AND delivery_id = ?""",
                (fence, now + lease_seconds, row["registration"], row["delivery_id"]),
            )
            return DeliveryClaim(row["registration"], row["delivery_id"], fence, json.loads(row["event"]))

    def finish_delivery(self, claim: DeliveryClaim, *, decision: str | None, retry_seconds: int = 0) -> bool:
        """Record a terminal decision or defer it until a later reconciliation pass."""
        if decision is None:
            if type(retry_seconds) is not int or not 1 <= retry_seconds <= 86400:
                raise ValueError("deferred delivery requires a bounded retry delay")
        elif not decision or len(decision) > 96 or retry_seconds:
            raise ValueError("invalid terminal decision")
        with self._write() as db:
            now = time.time()
            changed = db.execute(
                """UPDATE delivery SET decision = ?, decided_at = ?, due = ?, fence = NULL, lease_until = 0
                   WHERE registration = ? AND delivery_id = ? AND fence = ?
                     AND lease_until > ? AND decision IS NULL""",
                (
                    decision, None if decision is None else now, now + retry_seconds,
                    claim.registration, claim.delivery_id, claim.fence, now,
                ),
            ).rowcount
        return changed == 1

    def set_paused(self, lane: str, paused: bool) -> None:
        """Pause new operations while allowing readback and usage settlement."""
        with self._write() as db:
            if paused:
                db.execute("INSERT OR IGNORE INTO pause(lane) VALUES (?)", (lane,))
            else:
                db.execute("DELETE FROM pause WHERE lane = ?", (lane,))

    def configure_budget(self, lane: str, window: str, capacity: int) -> None:
        if type(capacity) is not int or not 0 <= capacity <= 10**15:
            raise ValueError("invalid budget capacity")
        with self._write() as db:
            db.execute(
                """INSERT INTO budget(lane, window, capacity) VALUES (?, ?, ?)
                   ON CONFLICT(lane, window) DO UPDATE SET capacity = excluded.capacity""",
                (lane, window, capacity),
            )

    def reserve(self, lane: str, work_key: str, window: str, *, units: int, concurrent: int) -> Admission:
        """Commit both the allowance and an uncertain intent before calling any provider."""
        if type(units) is not int or not 0 < units <= 10**15 or type(concurrent) is not int or concurrent < 1:
            raise ValueError("invalid operation allowance")
        if not all(0 < len(value) <= 256 for value in (lane, work_key, window)):
            raise ValueError("invalid operation identity")
        with self._write() as db:
            previous = db.execute(
                """SELECT state, provider_id FROM operation
                   WHERE lane = ? AND work_key = ? AND state IN ('uncertain', 'accepted')""",
                (lane, work_key),
            ).fetchone()
            if previous is not None:
                return Admission(previous["state"], provider_id=previous["provider_id"])
            if db.execute("SELECT 1 FROM pause WHERE lane = ?", (lane,)).fetchone():
                return Admission("paused")
            budget = db.execute(
                """SELECT capacity, (
                       SELECT COALESCE(SUM(COALESCE(actual, reserved)), 0) FROM operation
                       WHERE lane = b.lane AND budget_window = b.window
                   ) AS used FROM budget AS b WHERE lane = ? AND window = ?""",
                (lane, window),
            ).fetchone()
            if budget is None or units > budget["capacity"] - budget["used"]:
                return Admission("over_budget")
            running = db.execute(
                """SELECT COUNT(*) FROM operation WHERE lane = ?
                   AND (state = 'uncertain' OR actual IS NULL)""",
                (lane,),
            ).fetchone()[0]
            if running >= concurrent:
                return Admission("at_capacity")
            fence = uuid.uuid4().hex
            db.execute(
                """INSERT INTO operation(fence, lane, work_key, budget_window, reserved, reserved_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (fence, lane, work_key, window, units, time.time()),
            )
            return Admission("reserved", fence=fence)

    def unsettled(self, lane: str, *, limit: int = 100, after: int = 0) -> list[dict]:
        """List intents and usage needing independent, read-only reconciliation."""
        if type(limit) is not int or not 1 <= limit <= 1000 or type(after) is not int or after < 0:
            raise ValueError("invalid recovery page")
        with self._connection() as db:
            return [
                dict(row) for row in db.execute(
                    """SELECT rowid AS cursor, fence, work_key, state, provider_id, reserved,
                              budget_window, reserved_at FROM operation
                       WHERE lane = ? AND rowid > ? AND (state = 'uncertain' OR actual IS NULL)
                       ORDER BY rowid LIMIT ?""",
                    (lane, after, limit),
                )
            ]

    def record_provider_id(self, fence: str, provider_id: str) -> bool:
        if not provider_id or len(provider_id) > 256:
            raise ValueError("invalid provider ID")
        with self._write() as db:
            changed = db.execute(
                """UPDATE operation SET provider_id = ? WHERE fence = ? AND state = 'uncertain'
                   AND (provider_id IS NULL OR provider_id = ?)""",
                (provider_id, fence, provider_id),
            ).rowcount
        return changed == 1

    def resolve(self, fence: str, *, state: str, provider_id: str | None = None, actual: int | None = None) -> bool:
        """Settle a fenced intent using trusted provider readback or definitive rejection."""
        if state not in {"accepted", "no_effect"}:
            raise ValueError("unresolved provider outcome must stay fenced")
        if actual is not None and (type(actual) is not int or not 0 <= actual <= 10**15):
            raise ValueError("invalid measured usage")
        if state == "accepted" and (not provider_id or len(provider_id) > 256):
            raise ValueError("accepted operation requires a stable provider ID")
        if state == "no_effect" and actual is None:
            raise ValueError("rejection must prove no effect and settle usage")
        if provider_id is not None and (not provider_id or len(provider_id) > 256):
            raise ValueError("invalid provider ID")
        with self._write() as db:
            changed = db.execute(
                """UPDATE operation SET state = ?, provider_id = ?, actual = ?, settled_at = ?
                   WHERE fence = ? AND (state = 'uncertain' OR (state = 'accepted' AND state = ?))
                     AND (provider_id IS NULL OR provider_id = ?) AND actual IS NULL""",
                (state, provider_id, actual, None if actual is None else time.time(), fence, state, provider_id),
            ).rowcount
        return changed == 1
