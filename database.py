"""SQLite storage for cafe customers.

All timestamps are Indian Standard Time in ISO format (YYYY-MM-DDTHH:MM:SS),
so they sort correctly as plain text and "today" means today in India, wherever
the server runs.
"""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# Keep the database next to this file, whatever folder the app is started from.
DB_PATH = Path(__file__).with_name("cafe_retention.db")


@contextmanager
def get_connection():
    """Open a connection, commit on success (roll back on error), then close."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # lets us turn rows into dicts
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def now_ist():
    """The current time in India, without the "+05:30" suffix."""
    return datetime.now(IST).replace(tzinfo=None)


def today_ist():
    return now_ist().date()


def _now():
    return now_ist().isoformat(timespec="seconds")


def init_db():
    """Create the tables, and add any columns an older database is missing."""
    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS customers (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                cafe_slug       TEXT NOT NULL,
                name            TEXT NOT NULL,
                whatsapp_number TEXT NOT NULL,
                birthday        TEXT,               -- YYYY-MM-DD
                last_visit      TEXT NOT NULL,
                opted_in        INTEGER DEFAULT 1,
                created_at      TEXT NOT NULL,
                email           TEXT,
                gender          TEXT,
                UNIQUE (cafe_slug, whatsapp_number)
            )
            """
        )
        # Databases created before email and gender existed need the columns
        # added. ALTER TABLE keeps every existing row (the new values are NULL).
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(customers)")}
        for column in ("email", "gender"):
            if column not in columns:
                conn.execute(f"ALTER TABLE customers ADD COLUMN {column} TEXT")
        # Which reminders went out, so the daily script doesn't repeat them.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reminder_log (
                customer_id INTEGER NOT NULL,
                kind        TEXT NOT NULL,      -- birthday, winback or holiday
                mode        TEXT NOT NULL,      -- mocked or sent
                sent_at     TEXT NOT NULL
            )
            """
        )


def add_or_update_customer(
    cafe_slug, name, whatsapp_number, birthday=None, email=None, gender=None
):
    """Record a visit. Returns "new" or "returning".

    For a returning customer, any empty value keeps the stored one.
    Their opted_in choice is never changed here (see set_opted_in).
    """
    now = _now()
    # Store blank form fields as NULL.
    birthday, email, gender = birthday or None, email or None, gender or None

    with get_connection() as conn:
        # Try to insert first; the UNIQUE constraint skips existing customers.
        cursor = conn.execute(
            """
            INSERT INTO customers
                (cafe_slug, name, whatsapp_number, birthday, email, gender,
                 last_visit, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (cafe_slug, whatsapp_number) DO NOTHING
            """,
            (cafe_slug, name, whatsapp_number, birthday, email, gender, now, now),
        )
        if cursor.rowcount == 1:
            return "new"

        conn.execute(
            """
            UPDATE customers
            SET last_visit = ?,
                name       = COALESCE(NULLIF(?, ''), name),
                birthday   = COALESCE(?, birthday),
                email      = COALESCE(?, email),
                gender     = COALESCE(?, gender)
            WHERE cafe_slug = ? AND whatsapp_number = ?
            """,
            (now, name, birthday, email, gender, cafe_slug, whatsapp_number),
        )
        return "returning"


def set_opted_in(cafe_slug, whatsapp_number, opted_in):
    """Subscribe or unsubscribe one customer of one cafe."""
    with get_connection() as conn:
        conn.execute(
            "UPDATE customers SET opted_in = ? WHERE cafe_slug = ? AND whatsapp_number = ?",
            (int(opted_in), cafe_slug, whatsapp_number),
        )


def _find_opted_in(cafe_slug, condition=None, value=None):
    """Run a query over opted-in customers, optionally for a single cafe."""
    # `condition` is always a fixed string from this file, never user input.
    query = "SELECT * FROM customers WHERE opted_in = 1"
    params = []
    if condition is not None:
        query += f" AND {condition}"
        params.append(value)
    if cafe_slug is not None:
        query += " AND cafe_slug = ?"
        params.append(cafe_slug)

    with get_connection() as conn:
        return [dict(row) for row in conn.execute(query, params)]


def get_birthdays_today(cafe_slug=None):
    """Opted-in customers whose birthday month and day match today."""
    today = today_ist().strftime("%m-%d")
    # Characters 6-10 of YYYY-MM-DD are MM-DD.
    return _find_opted_in(cafe_slug, "substr(birthday, 6, 5) = ?", today)


def get_inactive_customers(days=14, cafe_slug=None):
    """Opted-in customers whose last visit is more than `days` days ago."""
    cutoff = (now_ist() - timedelta(days=days)).isoformat(timespec="seconds")
    return _find_opted_in(cafe_slug, "last_visit < ?", cutoff)


def get_all_opted_in_customers(cafe_slug=None):
    """Every opted-in customer."""
    return _find_opted_in(cafe_slug)


def was_reminder_sent(customer_id, kind, mode, since):
    """True if this reminder was logged at or after `since` (an ISO date/time).

    Mock and real sends are tracked separately, so trial runs in mock mode
    never block a real message later.
    """
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM reminder_log
            WHERE customer_id = ? AND kind = ? AND mode = ? AND sent_at >= ?
            """,
            (customer_id, kind, mode, since),
        ).fetchone()
    return row is not None


def log_reminder(customer_id, kind, mode):
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO reminder_log (customer_id, kind, mode, sent_at) VALUES (?, ?, ?, ?)",
            (customer_id, kind, mode, _now()),
        )
