"""SQLite data layer for the voice front-desk agent.

This module is intentionally plain and synchronous. SQLite reads/writes are
local and fast, so we open a short-lived connection per operation. The agent
(which is async) can call these helpers directly.

Tables
------
users
    phone       TEXT  PRIMARY KEY   -- the unique ID for a caller
    name        TEXT
    created_at  TEXT

appointments
    id          INTEGER PRIMARY KEY AUTOINCREMENT
    phone       TEXT  NOT NULL      -- links to users.phone
    name        TEXT
    date        TEXT  NOT NULL      -- "YYYY-MM-DD"
    time        TEXT  NOT NULL      -- "HH:MM" (24h)
    reason      TEXT                -- why they're coming in (intent)
    status      TEXT  DEFAULT 'booked'   -- 'booked' | 'cancelled'
    created_at  TEXT

A *partial* unique index on (date, time) WHERE status='booked' guarantees that
two active appointments can never share the same slot -> no double booking.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from pathlib import Path

# Where the database file lives. Overridable via env var (handy for tests).
DB_PATH = os.environ.get(
    "VOICE_AGENT_DB",
    str(Path(__file__).resolve().parent.parent / "appointments.db"),
)

# Fixed clinic hours (24h). fetch_slots returns these minus what's booked.
CLINIC_HOURS: list[str] = ["09:00", "10:00", "11:00", "14:00", "15:00", "16:00"]


class DoubleBookingError(Exception):
    """Raised when a slot is already taken by another active appointment."""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    """Create tables and indexes if they don't already exist. Safe to re-run."""
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                phone       TEXT PRIMARY KEY,
                name        TEXT,
                created_at  TEXT
            );

            CREATE TABLE IF NOT EXISTS appointments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                phone       TEXT NOT NULL,
                name        TEXT,
                date        TEXT NOT NULL,
                time        TEXT NOT NULL,
                reason      TEXT,
                status      TEXT NOT NULL DEFAULT 'booked',
                created_at  TEXT
            );

            -- The double-booking guard: only ONE active (booked) appointment
            -- may exist for any given date+time.
            CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_active_slot
                ON appointments(date, time)
                WHERE status = 'booked';
            """
        )


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ----------------------------------------------------------------------------
# Users
# ----------------------------------------------------------------------------
def upsert_user(phone: str, name: str | None = None) -> dict:
    """Create the user if new, or update their name if provided. Returns the row."""
    with _connect() as conn:
        existing = conn.execute(
            "SELECT phone, name FROM users WHERE phone = ?", (phone,)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO users (phone, name, created_at) VALUES (?, ?, ?)",
                (phone, name, _now()),
            )
        elif name and name != existing["name"]:
            conn.execute("UPDATE users SET name = ? WHERE phone = ?", (name, phone))
        row = conn.execute(
            "SELECT phone, name, created_at FROM users WHERE phone = ?", (phone,)
        ).fetchone()
        return dict(row)


# ----------------------------------------------------------------------------
# Slots
# ----------------------------------------------------------------------------
def get_available_slots(date: str) -> list[str]:
    """Return the clinic hours for `date` that are not already booked."""
    with _connect() as conn:
        taken = {
            r["time"]
            for r in conn.execute(
                "SELECT time FROM appointments WHERE date = ? AND status = 'booked'",
                (date,),
            ).fetchall()
        }
    return [t for t in CLINIC_HOURS if t not in taken]


# ----------------------------------------------------------------------------
# Appointments
# ----------------------------------------------------------------------------
def book_appointment(
    phone: str, name: str | None, date: str, time: str, reason: str | None = None
) -> dict:
    """Insert a booked appointment. Raises DoubleBookingError if slot is taken."""
    upsert_user(phone, name)
    try:
        with _connect() as conn:
            cur = conn.execute(
                """INSERT INTO appointments
                   (phone, name, date, time, reason, status, created_at)
                   VALUES (?, ?, ?, ?, ?, 'booked', ?)""",
                (phone, name, date, time, reason, _now()),
            )
            new_id = cur.lastrowid
            row = conn.execute(
                "SELECT * FROM appointments WHERE id = ?", (new_id,)
            ).fetchone()
            return dict(row)
    except sqlite3.IntegrityError as e:
        raise DoubleBookingError(f"The {time} slot on {date} is already booked.") from e


def get_appointments(phone: str, include_cancelled: bool = False) -> list[dict]:
    """Return a user's appointments, soonest first."""
    query = "SELECT * FROM appointments WHERE phone = ?"
    if not include_cancelled:
        query += " AND status = 'booked'"
    query += " ORDER BY date, time"
    with _connect() as conn:
        return [dict(r) for r in conn.execute(query, (phone,)).fetchall()]


def find_appointment(phone: str, date: str, time: str) -> dict | None:
    """Find a user's active appointment matching date+time, or None."""
    with _connect() as conn:
        row = conn.execute(
            """SELECT * FROM appointments
               WHERE phone = ? AND date = ? AND time = ? AND status = 'booked'""",
            (phone, date, time),
        ).fetchone()
        return dict(row) if row else None


def cancel_appointment(appointment_id: int, phone: str) -> bool:
    """Cancel an appointment owned by `phone`. Returns True if one was cancelled."""
    with _connect() as conn:
        cur = conn.execute(
            """UPDATE appointments SET status = 'cancelled'
               WHERE id = ? AND phone = ? AND status = 'booked'""",
            (appointment_id, phone),
        )
        return cur.rowcount > 0


def modify_appointment(
    appointment_id: int, phone: str, new_date: str, new_time: str
) -> dict:
    """Move an appointment to a new slot. Raises DoubleBookingError if taken."""
    try:
        with _connect() as conn:
            cur = conn.execute(
                """UPDATE appointments SET date = ?, time = ?
                   WHERE id = ? AND phone = ? AND status = 'booked'""",
                (new_date, new_time, appointment_id, phone),
            )
            if cur.rowcount == 0:
                raise ValueError("No matching active appointment to modify.")
            row = conn.execute(
                "SELECT * FROM appointments WHERE id = ?", (appointment_id,)
            ).fetchone()
            return dict(row)
    except sqlite3.IntegrityError as e:
        raise DoubleBookingError(
            f"The {new_time} slot on {new_date} is already booked."
        ) from e


if __name__ == "__main__":
    # Quick manual smoke test: `uv run python src/db.py`
    init_db()
    print("DB initialized at", DB_PATH)
    print("Slots for 2026-06-22:", get_available_slots("2026-06-22"))
