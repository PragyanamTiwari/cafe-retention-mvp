"""SQLite storage for cafe customers.

All timestamps are Indian Standard Time in ISO format (YYYY-MM-DDTHH:MM:SS),
so they sort correctly as plain text and "today" means today in India, wherever
the server runs.
"""

import calendar
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

IST = ZoneInfo("Asia/Kolkata")

# Ratings at or above this are "positive". A cafe can change it to 3.
DEFAULT_MIN_GOOGLE_STARS = 4

# Set DB_PATH to store the database elsewhere, e.g. on a Render persistent disk:
# /var/data/cafe_retention.db. A relative path starts from this folder, so the
# default sits next to this file whatever folder the app is started from.
DB_PATH = Path(__file__).parent / (os.getenv("DB_PATH") or "cafe_retention.db")


@contextmanager
def get_connection():
    """Open a connection, commit on success (roll back on error), then close."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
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


# {name} is filled in below. token and phone are empty for reviews left through
# the cafe's permanent QR code: there is no bill, and the phone is optional.
REVIEWS_TABLE = """
    CREATE TABLE IF NOT EXISTS {name} (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        cafe_slug     TEXT NOT NULL,
        token         TEXT UNIQUE,
        customer_name TEXT,
        phone         TEXT,
        bill_id       TEXT,
        rating        INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
        review_text   TEXT NOT NULL,
        status        TEXT NOT NULL DEFAULT 'open'
                      CHECK (status IN ('open', 'resolved')),
        created_at    TEXT NOT NULL,
        -- Fixed when the review is saved, so changing the star setting
        -- later can't hide a complaint that still needs a reply.
        is_negative   INTEGER NOT NULL
    )
"""


def _allow_reviews_without_token(conn):
    """Let an older reviews table accept QR reviews (no token, maybe no phone).

    SQLite can't drop NOT NULL from a column, so the table is rebuilt and every
    row copied across. It is one transaction: it all happens or none of it does.
    """
    def is_old():
        columns = conn.execute("PRAGMA table_info(reviews)").fetchall()
        return any(c["name"] in ("token", "phone") and c["notnull"] for c in columns)

    if not is_old():
        return
    conn.execute("BEGIN IMMEDIATE")  # without this, each step would save on its own
    if not is_old():  # another server process did it while we waited
        return
    conn.execute(REVIEWS_TABLE.format(name="reviews_new"))
    names = ", ".join(row["name"] for row in conn.execute("PRAGMA table_info(reviews)"))
    conn.execute(f"INSERT INTO reviews_new ({names}) SELECT {names} FROM reviews")
    conn.execute("DROP TABLE reviews")
    conn.execute("ALTER TABLE reviews_new RENAME TO reviews")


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
        # Phase 2 tables. IF NOT EXISTS adds them to an existing database
        # without touching what is already there.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cafe_settings (
                cafe_slug        TEXT PRIMARY KEY,
                google_review_url TEXT,
                min_google_stars INTEGER DEFAULT 4,
                updated_at       TEXT
            )
            """
        )
        # One row per bill: the token is the customer's one-time review link.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS review_tokens (
                token         TEXT PRIMARY KEY,
                cafe_slug     TEXT NOT NULL,
                customer_name TEXT,
                phone         TEXT NOT NULL,       -- 91XXXXXXXXXX
                bill_id       TEXT,
                used          INTEGER NOT NULL DEFAULT 0,
                created_at    TEXT NOT NULL
            )
            """
        )
        conn.execute(REVIEWS_TABLE.format(name="reviews"))
        _allow_reviews_without_token(conn)


def add_or_update_customer(
    cafe_slug, name, whatsapp_number, birthday=None, email=None, gender=None,
    update_details=True, record_visit=True,
):
    """Add a customer or update an existing one. Returns "new" or "returning".

    For a returning customer:
      - record_visit sets last_visit to now.
      - update_details saves the new details (empty values keep the stored ones).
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

        if record_visit:
            conn.execute(
                "UPDATE customers SET last_visit = ? WHERE cafe_slug = ? AND whatsapp_number = ?",
                (now, cafe_slug, whatsapp_number),
            )
        if update_details:
            conn.execute(
                """
                UPDATE customers
                SET name     = COALESCE(NULLIF(?, ''), name),
                    birthday = COALESCE(?, birthday),
                    email    = COALESCE(?, email),
                    gender   = COALESCE(?, gender)
                WHERE cafe_slug = ? AND whatsapp_number = ?
                """,
                (name, birthday, email, gender, cafe_slug, whatsapp_number),
            )
        return "returning"


def set_opted_in(cafe_slug, whatsapp_number, opted_in):
    """Subscribe or unsubscribe one customer of one cafe."""
    with get_connection() as conn:
        conn.execute(
            "UPDATE customers SET opted_in = ? WHERE cafe_slug = ? AND whatsapp_number = ?",
            (int(opted_in), cafe_slug, whatsapp_number),
        )


def _find_opted_in(cafe_slug, condition=None, *values):
    """Run a query over opted-in customers, optionally for a single cafe."""
    # `condition` is always a fixed string from this file, never user input.
    query = "SELECT * FROM customers WHERE opted_in = 1"
    params = []
    if condition is not None:
        query += f" AND {condition}"
        params.extend(values)
    if cafe_slug is not None:
        query += " AND cafe_slug = ?"
        params.append(cafe_slug)

    with get_connection() as conn:
        return [dict(row) for row in conn.execute(query, params)]


def get_birthdays_today(cafe_slug=None):
    """Opted-in customers whose birthday month and day match today."""
    today = today_ist()
    month_day = today.strftime("%m-%d")
    # In non-leap years, 29 February birthdays are celebrated on 28 February.
    extra = "02-29" if month_day == "02-28" and not calendar.isleap(today.year) else month_day
    # Characters 6-10 of YYYY-MM-DD are MM-DD.
    return _find_opted_in(cafe_slug, "substr(birthday, 6, 5) IN (?, ?)", month_day, extra)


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


def was_any_reminder_sent(customer_id, mode, since):
    """True if this customer got a reminder of any kind since `since`."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM reminder_log WHERE customer_id = ? AND mode = ? AND sent_at >= ?",
            (customer_id, mode, since),
        ).fetchone()
    return row is not None


def log_reminder(customer_id, kind, mode):
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO reminder_log (customer_id, kind, mode, sent_at) VALUES (?, ?, ?, ?)",
            (customer_id, kind, mode, _now()),
        )


# ---------- Reviews (Phase 2) ----------

def get_cafe_settings(cafe_slug):
    """The cafe's review settings, or the defaults if none are saved."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT google_review_url, min_google_stars FROM cafe_settings WHERE cafe_slug = ?",
            (cafe_slug,),
        ).fetchone()
    if row is None:
        return {"google_review_url": None, "min_google_stars": DEFAULT_MIN_GOOGLE_STARS}
    return dict(row)


def save_cafe_settings(cafe_slug, google_review_url, min_google_stars):
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO cafe_settings (cafe_slug, google_review_url, min_google_stars, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (cafe_slug) DO UPDATE SET
                google_review_url = excluded.google_review_url,
                min_google_stars  = excluded.min_google_stars,
                updated_at        = excluded.updated_at
            """,
            (cafe_slug, google_review_url or None, min_google_stars, _now()),
        )


def create_review_token(cafe_slug, phone, customer_name=None, bill_id=None):
    """Make a one-time review link for a bill and return its token.

    A bill means the customer visited, so an existing customer's last_visit is
    updated. If no name is given, the one on the customer's record is used.
    """
    token = secrets.token_urlsafe(16)
    now = _now()
    with get_connection() as conn:
        customer = conn.execute(
            "SELECT id, name FROM customers WHERE cafe_slug = ? AND whatsapp_number = ?",
            (cafe_slug, phone),
        ).fetchone()
        if customer:
            conn.execute("UPDATE customers SET last_visit = ? WHERE id = ?", (now, customer["id"]))
            customer_name = customer_name or customer["name"]
        conn.execute(
            """
            INSERT INTO review_tokens (token, cafe_slug, customer_name, phone, bill_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (token, cafe_slug, customer_name or None, phone, bill_id or None, now),
        )
    return token


def get_review_token(token):
    """The token's row, or None if there is no such token."""
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM review_tokens WHERE token = ?", (token,)).fetchone()
    return dict(row) if row else None


def save_review(token, rating, review_text, is_negative):
    """Use up the token and save the review. False if the token can't be used.

    Both steps are one transaction, and only an unused token can be claimed, so
    a double tap or two open tabs still save a single review.
    """
    with get_connection() as conn:
        claimed = conn.execute(
            "UPDATE review_tokens SET used = 1 WHERE token = ? AND used = 0", (token,)
        )
        if claimed.rowcount != 1:
            return False
        conn.execute(
            """
            INSERT INTO reviews (cafe_slug, token, customer_name, phone, bill_id,
                                 rating, review_text, created_at, is_negative)
            SELECT cafe_slug, token, customer_name, phone, bill_id, ?, ?, ?, ?
            FROM review_tokens WHERE token = ?
            """,
            (rating, review_text, _now(), int(is_negative), token),
        )
    return True


def add_qr_review(cafe_slug, phone, rating, review_text, is_negative):
    """Save a review left through the cafe's permanent QR code."""
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO reviews (cafe_slug, phone, rating, review_text, created_at, is_negative)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (cafe_slug, phone, rating, review_text, _now(), int(is_negative)),
        )


def get_reviews(cafe_slug, view="all"):
    """One cafe's reviews, newest first.

    view: "negative" (still open), "positive" or "all".
    """
    conditions = {
        "negative": " AND is_negative = 1 AND status = 'open'",
        "positive": " AND is_negative = 0",
        "all": "",
    }
    query = "SELECT * FROM reviews WHERE cafe_slug = ?" + conditions[view] + " ORDER BY id DESC"
    with get_connection() as conn:
        return [dict(row) for row in conn.execute(query, (cafe_slug,))]


def get_review_stats(cafe_slug):
    """The numbers for the dashboard's summary cards."""
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*)                                       AS total,
                   AVG(rating)                                    AS average,
                   COALESCE(SUM(is_negative = 0), 0)              AS positive,
                   COALESCE(SUM(is_negative = 1 AND status = 'open'), 0) AS attention
            FROM reviews WHERE cafe_slug = ?
            """,
            (cafe_slug,),
        ).fetchone()
    return dict(row)


def set_review_status(cafe_slug, review_id, status):
    """Mark a review open or resolved. False if this cafe has no such review."""
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE reviews SET status = ? WHERE id = ? AND cafe_slug = ?",
            (status, review_id, cafe_slug),
        )
    return cursor.rowcount == 1
