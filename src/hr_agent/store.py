"""SQLite stand-in for the HR system: balances, leave requests, results and usage."""

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS employees (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, annual_days INTEGER NOT NULL CHECK (annual_days >= 0)
);
CREATE TABLE IF NOT EXISTS leave_requests (
  id INTEGER PRIMARY KEY,
  request_id TEXT NOT NULL UNIQUE,
  employee_id TEXT NOT NULL REFERENCES employees(id),
  start TEXT NOT NULL, end TEXT NOT NULL, days INTEGER NOT NULL CHECK (days > 0),
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
  decided_by TEXT, decided_at REAL
);
CREATE TABLE IF NOT EXISTS results (
  request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, body TEXT, started REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
  request_id TEXT NOT NULL, model TEXT NOT NULL, input_tokens INTEGER NOT NULL,
  output_tokens INTEGER NOT NULL, seconds REAL NOT NULL, outcome TEXT NOT NULL
);
"""
STALE_SECONDS = 180  # Longer than the slowest request: 5 model calls of 30 seconds.


class LeaveError(ValueError):
    """The leave request breaks a rule. The message is safe to show."""


class Conflict(RuntimeError):
    """The request clashes with one already stored."""


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        """A connection holding the write lock, so read-then-write steps are atomic."""
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            if db.in_transaction:
                db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def add_employee(self, employee_id: str, name: str, annual_days: int) -> None:
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO employees VALUES (?, ?, ?)",
                       (employee_id, name, annual_days))

    def employee_exists(self, employee_id: str) -> bool:
        with self._db() as db:
            query = "SELECT 1 FROM employees WHERE id=?"
            return db.execute(query, (employee_id,)).fetchone() is not None

    def begin(self, request_id: str, fingerprint: str) -> dict | None:
        """Reserve a request ID. Returns the saved result when this is a retry."""
        now = time.time()
        with self._db() as db:
            row = db.execute("SELECT * FROM results WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                db.execute("INSERT INTO results VALUES (?, ?, NULL, ?)",
                           (request_id, fingerprint, now))
                return None
            if row["fingerprint"] != fingerprint:
                raise Conflict("request_id was already used for a different request")
            if row["body"] is not None:
                return json.loads(row["body"])
            if now - row["started"] < STALE_SECONDS:
                raise Conflict("this request is still being processed")
            db.execute("UPDATE results SET started=? WHERE request_id=?", (now, request_id))
            return None

    def complete(self, request_id: str, body: dict) -> None:
        with self._db() as db:
            db.execute("UPDATE results SET body=? WHERE request_id=?",
                       (json.dumps(body), request_id))

    def release(self, request_id: str) -> None:
        """Forget a failed attempt so the caller can retry with the same ID."""
        with self._db() as db:
            db.execute("DELETE FROM results WHERE request_id=? AND body IS NULL", (request_id,))

    def balance(self, employee_id: str, year: int) -> dict:
        with self._db() as db:
            return self._balance(db, employee_id, year)

    @staticmethod
    def _balance(db: sqlite3.Connection, employee_id: str, year: int) -> dict:
        total = db.execute(
            "SELECT annual_days FROM employees WHERE id=?", (employee_id,)).fetchone()[0]
        held = dict(db.execute(
            "SELECT status, SUM(days) FROM leave_requests"
            " WHERE employee_id=? AND substr(start, 1, 4)=? GROUP BY status",
            (employee_id, f"{year:04}")).fetchall())
        approved, pending = held.get("approved", 0), held.get("pending", 0)
        return {"total": total, "approved": approved, "pending": pending,
                "available": total - approved - pending}

    def draft_leave(
        self, request_id: str, employee_id: str, start: str, end: str, today: date
    ) -> dict:
        """Save a pending request. Nothing is approved here."""
        first, last = _dates(start, end)
        if first < today:
            raise LeaveError("Leave cannot start in the past.")
        if last < first:
            raise LeaveError("The end date is before the start date.")
        if first.year != last.year:
            raise LeaveError("Leave must start and end in the same year.")
        days = working_days(first, last)
        if days == 0:
            raise LeaveError("Those dates contain no working days.")
        with self._db() as db:
            query = "SELECT * FROM leave_requests WHERE request_id=?"
            existing = db.execute(query, (request_id,)).fetchone()
            if existing:
                return _leave(existing)
            available = self._balance(db, employee_id, first.year)["available"]
            if days > available:
                raise LeaveError(f"That needs {days} days but only {available} are available.")
            clash = db.execute(
                "SELECT 1 FROM leave_requests WHERE employee_id=? AND status != 'rejected'"
                " AND start <= ? AND end >= ?",
                (employee_id, last.isoformat(), first.isoformat())).fetchone()
            if clash:
                raise LeaveError("Those dates overlap an existing leave request.")
            db.execute(
                "INSERT INTO leave_requests (request_id, employee_id, start, end, days)"
                " VALUES (?, ?, ?, ?, ?)",
                (request_id, employee_id, first.isoformat(), last.isoformat(), days))
            return _leave(db.execute(query, (request_id,)).fetchone())

    def decide(self, leave_id: int, *, approve: bool, manager: str) -> dict:
        """Record a human decision, once."""
        with self._db() as db:
            query = "SELECT * FROM leave_requests WHERE id=?"
            row = db.execute(query, (leave_id,)).fetchone()
            if row is None:
                raise KeyError(leave_id)
            if row["employee_id"] == manager:
                raise Conflict("employees cannot decide their own leave")
            if row["status"] != "pending":
                raise Conflict(f"already {row['status']}")
            db.execute(
                "UPDATE leave_requests SET status=?, decided_by=?, decided_at=? WHERE id=?",
                ("approved" if approve else "rejected", manager, time.time(), leave_id))
            return _leave(db.execute(query, (leave_id,)).fetchone())

    def record_usage(
        self, request_id: str, model: str, usage: tuple[int, int], seconds: float, outcome: str
    ) -> None:
        with self._db() as db:
            db.execute("INSERT INTO usage VALUES (?, ?, ?, ?, ?, ?)",
                       (request_id, model, *usage, seconds, outcome))

    def usage(self) -> list[dict]:
        with self._db() as db:
            return [dict(row) for row in db.execute(
                "SELECT model, outcome, COUNT(*) AS requests, SUM(input_tokens) AS input_tokens,"
                " SUM(output_tokens) AS output_tokens, ROUND(AVG(seconds), 3) AS mean_seconds"
                " FROM usage GROUP BY model, outcome ORDER BY model, outcome")]


def working_days(first: date, last: date) -> int:
    """Monday to Friday. Public holidays are not modelled."""
    span = (last - first).days + 1
    return sum((first + timedelta(days=n)).weekday() < 5 for n in range(span))


def _dates(start: str, end: str) -> tuple[date, date]:
    try:
        return date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError):
        raise LeaveError("Dates must look like 2027-03-15.") from None


def _leave(row: sqlite3.Row) -> dict:
    return {key: row[key] for key in ("id", "start", "end", "days", "status")}
