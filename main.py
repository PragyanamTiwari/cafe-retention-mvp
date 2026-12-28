"""FastAPI app: cafe signup page, registration, CSV import and daily reminders.

Run with:  uvicorn main:app --reload
Then open: http://127.0.0.1:8000/demo-cafe
"""

import csv
import logging
import os
import re
import secrets
import threading
import time
import unicodedata
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from database import add_or_update_customer, init_db, set_opted_in, today_ist
from reminders import format_cafe_name, run_reminders
from whatsapp import normalize_phone_number, send_whatsapp_message

load_dotenv(Path(__file__).with_name(".env"))

COUPON_CODE = "WELCOME10"
TEMPLATE_NAME = "welcome_coupon"
MIN_AGE, MAX_AGE = 13, 100
GENDERS = ("Male", "Female", "Other")
NO_GENDER = "Prefer not to say"  # stored as empty
RESERVED_SLUGS = {"docs", "redoc"}

# Signup limit per IP address. Generous, because customers on one cafe Wi-Fi or
# mobile network can share an address. Kept in memory: resets on restart.
SIGNUP_LIMIT = 20
SIGNUP_WINDOW_SECONDS = 10 * 60
signup_attempts: dict[str, list[float]] = {}
signup_lock = threading.Lock()

# Names are sent in WhatsApp messages, so they must not carry links.
LINK_PATTERN = re.compile(
    r"https?|www|://"
    r"|\S\.(?:com|in|net|org|co|io|me|ly|gl|xyz|info|biz|app|link|top|shop|online|site|click|ru|cn|uk|us)"
    r"(?![A-Za-z])"
    r"|\d{1,3}(?:\.\d{1,3}){3}",
    re.IGNORECASE,
)

logger = logging.getLogger("uvicorn.error")
templates = Jinja2Templates(directory=Path(__file__).with_name("templates"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


# The API docs pages are switched off so visitors can't browse the routes.
app = FastAPI(
    title="Cafe Retention MVP",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


# ---------- Helpers ----------

def check_slug(cafe_slug: str) -> None:
    """Allow slugs like "demo-cafe"; anything else (e.g. favicon.ico) is a 404."""
    if cafe_slug in RESERVED_SLUGS or not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", cafe_slug):
        raise HTTPException(status_code=404, detail="Cafe not found")


def require_admin_key(x_admin_key: str = Header("")) -> None:
    """Require the X-Admin-Key header to match ADMIN_API_KEY from .env.

    If ADMIN_API_KEY is not set, every request is rejected.
    """
    expected = os.getenv("ADMIN_API_KEY", "")
    # compare_digest takes the same time however much of the key is right.
    if not expected or not secrets.compare_digest(x_admin_key.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Missing or wrong admin key")


def client_ip(request: Request) -> str:
    """The visitor's IP address.

    On Render (which sets the RENDER variable) requests arrive through a proxy,
    and the visitor is the first address in X-Forwarded-For. Elsewhere that
    header is ignored, because anyone can send a fake one.
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if os.getenv("RENDER") and forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def too_many_signups(ip: str) -> bool:
    """Count this attempt and say whether the address is over the limit."""
    now = time.monotonic()
    oldest = now - SIGNUP_WINDOW_SECONDS
    with signup_lock:
        # Forget idle addresses now and then so memory doesn't keep growing.
        if len(signup_attempts) > 1000:
            for key in [k for k, times in signup_attempts.items() if times[-1] < oldest]:
                del signup_attempts[key]

        recent = [t for t in signup_attempts.get(ip, []) if t >= oldest]
        limited = len(recent) >= SIGNUP_LIMIT
        if not limited:
            recent.append(now)
        signup_attempts[ip] = recent
    return limited


def clean_name(name: str) -> str:
    """Put the name on one line and refuse links. Raises ValueError."""
    name = " ".join(name.split())  # newlines and tabs become single spaces
    name = "".join(ch for ch in name if unicodedata.category(ch) != "Cc")
    if not name or len(name) > 80:
        raise ValueError("Please enter your name (up to 80 characters).")

    # Check a plain copy, so look-alike dots and invisible characters don't slip by.
    plain = unicodedata.normalize("NFKC", name).replace("\u3002", ".")
    plain = "".join(ch for ch in plain if unicodedata.category(ch) != "Cf")
    if LINK_PATTERN.search(plain):
        raise ValueError("Please enter just your name, without web addresses.")
    return name


def clean_number(whatsapp_number: str) -> str:
    """Return a valid Indian mobile number as 91XXXXXXXXXX or raise ValueError."""
    number = normalize_phone_number(whatsapp_number.strip())
    # 91 followed by a 10-digit Indian mobile number.
    if not re.fullmatch(r"91[6-9][0-9]{9}", number):
        raise ValueError("Please enter a valid 10-digit Indian mobile number.")
    return number


def years_ago(day: date, years: int) -> date:
    """The same calendar day `years` earlier (29 Feb becomes 28 Feb if needed)."""
    try:
        return day.replace(year=day.year - years)
    except ValueError:
        return day.replace(year=day.year - years, day=28)


def birthday_limits():
    """(earliest, latest) date of birth allowed today, in India."""
    today = today_ist()
    return years_ago(today, MAX_AGE), years_ago(today, MIN_AGE)


def clean_customer(
    name: str, whatsapp_number: str, birthday: str, email: str = "", gender: str = ""
) -> dict:
    """Validate one customer. Returns the cleaned fields or raises ValueError.

    The form and the CSV import share this, so both follow the same rules.
    """
    name = clean_name(name)
    number = clean_number(whatsapp_number)

    birthday = birthday.strip()
    if birthday:
        error = "Please enter a valid date of birth (YYYY-MM-DD)."
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", birthday):
            raise ValueError(error)
        try:
            parsed = date.fromisoformat(birthday)
        except ValueError:
            raise ValueError(error) from None
        earliest, latest = birthday_limits()
        if parsed > latest:
            raise ValueError(
                f"Please enter a valid date of birth (must be at least {MIN_AGE} years old)."
            )
        if parsed < earliest:
            raise ValueError(
                f"Please enter a valid date of birth (age cannot be over {MAX_AGE} years)."
            )

    email = email.strip()
    if email and (len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)):
        raise ValueError("Please enter a valid email address.")

    gender = gender.strip().capitalize()  # accepts "male", "FEMALE" from a CSV
    if gender == NO_GENDER.capitalize():
        gender = ""
    if gender and gender not in GENDERS:
        raise ValueError("Please choose a gender from the list.")

    return {
        "name": name,
        "whatsapp_number": number,
        "birthday": birthday or None,
        "email": email or None,
        "gender": gender or None,
    }


def parse_csv_line(line: str) -> list[str]:
    """Split one CSV line. Raises csv.Error if its quoting is broken."""
    return next(csv.reader([line], strict=True), [])


def render_signup(request: Request, cafe_slug: str, status_code: int = 200, **extra):
    earliest, latest = birthday_limits()
    context = {
        "cafe_slug": cafe_slug,
        "cafe_name": format_cafe_name(cafe_slug),
        "min_birthday": earliest.isoformat(),
        "max_birthday": latest.isoformat(),
        "genders": GENDERS,
        "no_gender": NO_GENDER,
        "form": {},
        **extra,
    }
    return templates.TemplateResponse(request, "signup.html", context, status_code=status_code)


# ---------- Routes ----------
# These are plain "def" on purpose: FastAPI runs them in a thread pool, so the
# blocking sqlite3 and httpx calls don't stall other requests.

@app.post("/admin/run-reminders", dependencies=[Depends(require_admin_key)])
def run_daily_reminders():
    """Run today's reminders, for a scheduler to call once a day.

    Calling it again the same day sends nothing twice.
    """
    return run_reminders()


@app.get("/{cafe_slug}", response_class=HTMLResponse)
def signup_page(request: Request, cafe_slug: str):
    check_slug(cafe_slug)
    return render_signup(request, cafe_slug)


@app.post("/{cafe_slug}/register", response_class=HTMLResponse)
def register(
    request: Request,
    cafe_slug: str,
    # Default to "" so missing fields get our friendly message, not raw JSON.
    name: str = Form(""),
    whatsapp_number: str = Form(""),
    birthday: str = Form(""),
    consent: str = Form(""),
    email: str = Form(""),
    gender: str = Form(""),
):
    check_slug(cafe_slug)
    # What they typed, to refill the form if something is wrong.
    form = {
        "name": name,
        "whatsapp_number": whatsapp_number,
        "birthday": birthday,
        "email": email,
        "gender": gender,
    }

    if too_many_signups(client_ip(request)):
        error = "Too many signups from this connection. Please try again in a few minutes."
        return render_signup(request, cafe_slug, status_code=429, error=error, form=form)

    try:
        if consent != "yes":
            raise ValueError("Please tick the box to agree to receive offers.")
        customer = clean_customer(name, whatsapp_number, birthday, email, gender)
        # Required on the signup form; CSV imports may still leave it blank.
        if not customer["birthday"]:
            raise ValueError("Please enter your date of birth.")
    except ValueError as error:
        return render_signup(request, cafe_slug, status_code=400, error=str(error), form=form)

    # The form can't prove who owns a number, so for an existing customer it only
    # records the visit: details and opt-out choice stay as they are.
    status = add_or_update_customer(cafe_slug, **customer, update_details=False)

    # Only new customers get the welcome message.
    if status == "new":
        result = send_whatsapp_message(
            customer["whatsapp_number"],
            TEMPLATE_NAME,
            f"Hi {customer['name']}, welcome to the {format_cafe_name(cafe_slug)} VIP Club! "
            f"Use {COUPON_CODE} for 10% off your next visit.",
        )
        # The customer is saved and sees the coupon on screen even if sending fails.
        if result["status"] == "failed":
            logger.error("WhatsApp send failed for %s: %s", cafe_slug, result["error"])

    # Same screen for new and returning, so it doesn't reveal who is a customer.
    return render_signup(
        request, cafe_slug, success=True, customer_name=customer["name"], coupon_code=COUPON_CODE
    )


def render_unsubscribe(request: Request, cafe_slug: str, status_code: int = 200, **extra):
    context = {"cafe_slug": cafe_slug, "cafe_name": format_cafe_name(cafe_slug), **extra}
    return templates.TemplateResponse(request, "unsubscribe.html", context, status_code=status_code)


@app.get("/{cafe_slug}/unsubscribe", response_class=HTMLResponse)
def unsubscribe_page(request: Request, cafe_slug: str):
    check_slug(cafe_slug)
    return render_unsubscribe(request, cafe_slug)


@app.post("/{cafe_slug}/unsubscribe", response_class=HTMLResponse)
def unsubscribe(request: Request, cafe_slug: str, whatsapp_number: str = Form("")):
    check_slug(cafe_slug)
    try:
        number = clean_number(whatsapp_number)
    except ValueError as error:
        return render_unsubscribe(request, cafe_slug, status_code=400, error=str(error))

    set_opted_in(cafe_slug, number, False)
    # Same answer for unknown numbers, so this can't reveal who is a customer.
    return render_unsubscribe(request, cafe_slug, success=True)


@app.post("/{cafe_slug}/import-csv", dependencies=[Depends(require_admin_key)])
def import_csv(cafe_slug: str, file: UploadFile = File(...)):
    """Import customers from a CSV. No WhatsApp messages are sent.

    Required columns: name, whatsapp_number. Optional: birthday, email, gender.
    Each customer must be on one line. Importing is not counted as a visit.
    """
    check_slug(cafe_slug)
    bad_file = HTTPException(400, "File must be a UTF-8 encoded CSV")

    try:
        # "utf-8-sig" also handles the invisible marker Excel puts at the start.
        lines = re.split(r"\r\n|\r|\n", file.file.read().decode("utf-8-sig"))
        if any(len(line) > 10_000 for line in lines):
            raise bad_file
        headers = [header.strip().lower() for header in parse_csv_line(lines[0])]
    except (UnicodeDecodeError, csv.Error):
        raise bad_file from None
    if "name" not in headers or "whatsapp_number" not in headers:
        raise HTTPException(
            400, "CSV header needs name,whatsapp_number (optional: birthday,email,gender)"
        )

    summary = {"imported": 0, "updated": 0, "skipped": 0}
    # One line at a time, so a stray quote can only spoil its own row.
    for line in lines[1:]:
        if not line.strip():
            continue
        try:
            values = parse_csv_line(line)
            # Extra empty columns are fine; extra data means the row is malformed.
            if any(value.strip() for value in values[len(headers):]):
                raise ValueError("Too many columns")
            row = dict(zip(headers, values))
            customer = clean_customer(
                row.get("name", ""),
                row.get("whatsapp_number", ""),
                row.get("birthday", ""),
                row.get("email", ""),
                row.get("gender", ""),
            )
        except (csv.Error, ValueError):
            summary["skipped"] += 1
            continue

        status = add_or_update_customer(cafe_slug, **customer, record_visit=False)
        summary["imported" if status == "new" else "updated"] += 1

    return summary
