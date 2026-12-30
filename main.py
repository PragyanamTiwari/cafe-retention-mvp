"""FastAPI app: signup, CSV import, daily reminders, bill-linked reviews and
the cafe owner dashboard.

Run with:  uvicorn main:app --reload
Then open: http://127.0.0.1:8000/demo-cafe
"""

import csv
import hashlib
import hmac
import io
import logging
import os
import re
import secrets
import threading
import time
import unicodedata
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

from dotenv import load_dotenv
from fastapi import Body, Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from database import (
    add_or_update_customer,
    add_qr_review,
    create_review_token,
    get_cafe_settings,
    get_review_stats,
    get_review_token,
    get_reviews,
    init_db,
    save_cafe_settings,
    save_review,
    set_opted_in,
    set_review_status,
    today_ist,
)
from make_qr import qr_image
from reminders import format_cafe_name, run_reminders
from whatsapp import normalize_phone_number, send_whatsapp_message

load_dotenv(Path(__file__).with_name(".env"))

COUPON_CODE = "WELCOME10"
TEMPLATE_NAME = "welcome_coupon"
MIN_AGE, MAX_AGE = 13, 100
GENDERS = ("Male", "Female", "Other")
NO_GENDER = "Prefer not to say"  # stored as empty
RESERVED_SLUGS = {"docs", "redoc", "review", "dashboard", "api"}
MAX_REVIEW_LENGTH = 1000
REVIEW_LIMIT = 20  # review submissions per IP address in the same window as signups
LOGIN_LIMIT = 10   # dashboard logins, to slow down guessing the key
SESSION_SECONDS = 12 * 60 * 60  # how long a dashboard login lasts
SESSION_COOKIE = "dashboard_session"
REVIEW_VIEWS = ("negative", "positive", "all")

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


def is_admin_key(key: str) -> bool:
    """True if `key` is ADMIN_API_KEY. Always False when no key is configured."""
    expected = os.getenv("ADMIN_API_KEY", "")
    # compare_digest takes the same time however much of the key is right.
    return bool(expected) and secrets.compare_digest(key.encode(), expected.encode())


def require_admin_key(x_admin_key: str = Header("")) -> None:
    """Require the X-Admin-Key header to match ADMIN_API_KEY from .env."""
    if not is_admin_key(x_admin_key):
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


def too_many_attempts(ip: str, limit: int = SIGNUP_LIMIT) -> bool:
    """Count this attempt and say whether the address is over the limit.

    Signups use the bare address; other forms add a prefix to count separately.
    """
    now = time.monotonic()
    oldest = now - SIGNUP_WINDOW_SECONDS
    with signup_lock:
        # Forget idle addresses now and then so memory doesn't keep growing.
        if len(signup_attempts) > 1000:
            for key in [k for k, times in signup_attempts.items() if times[-1] < oldest]:
                del signup_attempts[key]

        recent = [t for t in signup_attempts.get(ip, []) if t >= oldest]
        limited = len(recent) >= limit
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

    if contains_link(name):
        raise ValueError("Please enter just your name, without web addresses.")
    return name


def contains_link(text: str) -> bool:
    """True if the text holds something that looks like a web address."""
    # Check a plain copy, so look-alike dots and invisible characters don't slip by.
    plain = unicodedata.normalize("NFKC", text).replace("\u3002", ".")
    plain = "".join(ch for ch in plain if unicodedata.category(ch) != "Cf")
    return bool(LINK_PATTERN.search(plain))


def clean_review_text(text) -> str:
    """Return the review ready to save, or raise ValueError."""
    if not isinstance(text, str):
        text = ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Drop control characters (keeping line breaks) and broken emoji halves.
    text = "".join(ch for ch in text if ch == "\n" or unicodedata.category(ch) not in ("Cc", "Cs"))
    text = text.strip()
    if not text:
        raise ValueError("Please write a few words about your visit.")
    if len(text) > MAX_REVIEW_LENGTH:
        raise ValueError(f"Please keep your review under {MAX_REVIEW_LENGTH} characters.")
    if contains_link(text):
        raise ValueError(
            "Please remove web links. (Tip: put a space after each full stop.)"
        )
    return text


def clean_google_url(url: str):
    """Return an https:// address, None if blank, or raise ValueError."""
    url = url.strip()
    if not url:
        return None
    error = "The Google review link must be a full https:// address."
    if len(url) > 500 or not url.startswith("https://") or any(ch.isspace() for ch in url):
        raise ValueError(error)
    try:
        host = urlsplit(url).hostname
    except ValueError:
        raise ValueError(error) from None
    if not host or "." not in host:
        raise ValueError(error)
    return url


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


# ---------- Bill-linked reviews ----------
# The /review and /dashboard routes come before the /{cafe_slug} ones.

@app.post("/api/{cafe_slug}/review-link", dependencies=[Depends(require_admin_key)])
def create_review_link(cafe_slug: str, payload: dict = Body(...)):
    """Called by the cafe's billing system; the URL goes in the WhatsApp bill."""
    check_slug(cafe_slug)
    phone = payload.get("phone")
    name = payload.get("customer_name")
    bill_id = payload.get("bill_id")
    try:
        number = clean_number(phone if isinstance(phone, str) else "")
        if name is not None and not isinstance(name, str):
            raise ValueError("customer_name must be text.")
        name = clean_name(name) if name and name.strip() else None
        if bill_id is not None and type(bill_id) not in (str, int):
            raise ValueError("bill_id must be text or a number.")
        bill_id = " ".join(str(bill_id).split()) if bill_id is not None else ""
        if len(bill_id) > 64 or not bill_id.isprintable():
            raise ValueError("bill_id must be up to 64 printable characters.")
    except ValueError as error:
        raise HTTPException(400, str(error)) from None

    token = create_review_token(cafe_slug, number, name, bill_id or None)
    return {
        "token": token,
        "review_url": f"{public_base_url()}/review/{token}",
        "default_review_url": default_review_url(cafe_slug),
    }


def public_base_url() -> str:
    return (os.getenv("BASE_URL") or "http://127.0.0.1:8000").rstrip("/")


def default_review_url(cafe_slug: str) -> str:
    """The cafe's permanent review page, the one its QR code opens."""
    return f"{public_base_url()}/{cafe_slug}/review"


def render_review(request: Request, state: str, status_code: int = 200, **extra):
    """state: "form", "used" or "invalid". ask_phone shows the optional phone box."""
    return templates.TemplateResponse(
        request,
        "review.html",
        {"state": state, "max_length": MAX_REVIEW_LENGTH, **extra},
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/review/{token}", response_class=HTMLResponse)
def review_page(request: Request, token: str):
    bill = get_review_token(token)
    if bill is None:
        return render_review(request, "invalid", status_code=404)
    cafe_name = format_cafe_name(bill["cafe_slug"])
    if bill["used"]:
        return render_review(request, "used", status_code=410, cafe_name=cafe_name)
    settings = get_cafe_settings(bill["cafe_slug"])
    return render_review(
        request,
        "form",
        cafe_name=cafe_name,
        submit_url=f"/review/{token}",
        min_stars=settings["min_google_stars"],
    )


def check_review_limit(request: Request) -> None:
    if too_many_attempts(f"review:{client_ip(request)}", REVIEW_LIMIT):
        raise HTTPException(429, "Too many attempts. Please try again in a few minutes.")


def read_review(payload: dict):
    """(rating, text) from a submitted review, or a 400 error."""
    rating = payload.get("rating")
    if type(rating) is not int or not 1 <= rating <= 5:
        raise HTTPException(400, "Please choose from 1 to 5 stars.")
    try:
        return rating, clean_review_text(payload.get("review_text"))
    except ValueError as error:
        raise HTTPException(400, str(error)) from None


def review_saved(settings: dict, positive: bool) -> dict:
    """The answer to a submitted review: whether to offer Google."""
    google_url = settings["google_review_url"]
    show_popup = positive and bool(google_url)
    return {
        "status": "saved",
        "show_google_popup": show_popup,
        "google_review_url": google_url if show_popup else None,
    }


@app.post("/review/{token}")
def submit_review(request: Request, token: str, payload: dict = Body(...)):
    check_review_limit(request)
    already_used = HTTPException(409, "Feedback for this visit has already been submitted.")
    bill = get_review_token(token)
    if bill is None:
        raise HTTPException(404, "This review link is invalid.")
    if bill["used"]:
        raise already_used

    rating, text = read_review(payload)
    settings = get_cafe_settings(bill["cafe_slug"])
    positive = rating >= settings["min_google_stars"]
    if not save_review(token, rating, text, is_negative=not positive):
        raise already_used  # another tab got there first
    return review_saved(settings, positive)


# The permanent review page behind the cafe's QR code. It can be used any number
# of times, and anyone can open it, so the phone number is not verified.

@app.get("/{cafe_slug}/review", response_class=HTMLResponse)
def cafe_review_page(request: Request, cafe_slug: str):
    check_slug(cafe_slug)
    return render_review(
        request,
        "form",
        cafe_name=format_cafe_name(cafe_slug),
        submit_url=f"/{cafe_slug}/review",
        min_stars=get_cafe_settings(cafe_slug)["min_google_stars"],
        ask_phone=True,
    )


@app.post("/{cafe_slug}/review")
def submit_cafe_review(request: Request, cafe_slug: str, payload: dict = Body(...)):
    check_slug(cafe_slug)
    check_review_limit(request)
    rating, text = read_review(payload)

    phone = payload.get("phone")
    if phone is None or (isinstance(phone, str) and not phone.strip()):
        number = None
    else:
        try:
            number = clean_number(phone if isinstance(phone, str) else "")
        except ValueError as error:
            raise HTTPException(400, str(error)) from None

    settings = get_cafe_settings(cafe_slug)
    positive = rating >= settings["min_google_stars"]
    add_qr_review(cafe_slug, number, rating, text, is_negative=not positive)
    return review_saved(settings, positive)


# ---------- Owner dashboard ----------

def sign_session(expires: int) -> str:
    """The login cookie: an expiry time signed with the admin key.

    The key itself is never stored in the browser, and changing it logs
    everyone out.
    """
    key = os.getenv("ADMIN_API_KEY", "").encode()
    signature = hmac.new(key, f"dashboard:{expires}".encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{signature}"


def has_dashboard_access(request: Request) -> bool:
    """Allow the X-Admin-Key header (API use) or a valid login cookie (browser)."""
    if is_admin_key(request.headers.get("x-admin-key", "")):
        return True
    if not os.getenv("ADMIN_API_KEY"):
        return False
    cookie = request.cookies.get(SESSION_COOKIE, "")
    expires = cookie.partition(".")[0]
    if not re.fullmatch(r"[0-9]{1,12}", expires) or int(expires) < time.time():
        return False
    return secrets.compare_digest(cookie.encode(), sign_session(int(expires)).encode())


def render_dashboard(request: Request, cafe_slug: str, status_code: int = 200, **extra):
    """The dashboard, or (with login=True) its login form."""
    context = {"cafe_slug": cafe_slug, "cafe_name": format_cafe_name(cafe_slug), **extra}
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        context,
        status_code=status_code,
        headers={"Cache-Control": "no-store"},  # keep phone numbers out of caches
    )


def login_required(request: Request, cafe_slug: str):
    return render_dashboard(request, cafe_slug, status_code=401, login=True)


def dashboard_data(cafe_slug: str, view: str) -> dict:
    """Everything the dashboard shows for one cafe."""
    cafe_name = format_cafe_name(cafe_slug)
    reviews = get_reviews(cafe_slug, view)
    for review in reviews:
        created = datetime.fromisoformat(review["created_at"])
        review["date"] = created.strftime("%d %b %Y, %I:%M %p")
        greeting = f"Hi {review['customer_name'] or 'there'}, this is {cafe_name}. "
        apology = "We're really sorry your recent visit wasn't up to the mark. "
        # No phone (possible for QR reviews) means nobody to send an offer to.
        review["offers"] = [] if not review["phone"] else [
            (label, f"https://wa.me/{review['phone']}?text={quote(greeting + apology + offer)}")
            for label, offer in (
                ("Free Coffee", "Please enjoy a Free Coffee on us - just show this message."),
                ("50% Off", "Please enjoy 50% Off Next Visit - just show this message."),
            )
        ]
    return {
        "view": view,
        "reviews": reviews,
        "stats": get_review_stats(cafe_slug),
        "settings": get_cafe_settings(cafe_slug),
        "review_url": default_review_url(cafe_slug),
    }


def back_to_dashboard(cafe_slug: str, query: str):
    # 303 makes the browser follow with a GET, so refreshing won't resubmit.
    return RedirectResponse(f"/dashboard/{cafe_slug}?{query}", status_code=303)


@app.get("/dashboard/{cafe_slug}", response_class=HTMLResponse)
def dashboard(request: Request, cafe_slug: str, view: str = "negative", saved: str = ""):
    check_slug(cafe_slug)
    if not has_dashboard_access(request):
        return login_required(request, cafe_slug)
    if view not in REVIEW_VIEWS:
        view = "negative"
    return render_dashboard(
        request, cafe_slug, saved=bool(saved), **dashboard_data(cafe_slug, view)
    )


@app.get("/dashboard/{cafe_slug}/review-qr.png")
def review_qr(request: Request, cafe_slug: str):
    """The QR code for the counter, drawn fresh so it follows BASE_URL."""
    check_slug(cafe_slug)
    if not has_dashboard_access(request):
        raise HTTPException(401, "Please log in to the dashboard.")
    picture = io.BytesIO()
    qr_image(default_review_url(cafe_slug)).save(picture)
    return Response(
        picture.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"}
    )


@app.post("/dashboard/{cafe_slug}/login", response_class=HTMLResponse)
def dashboard_login(request: Request, cafe_slug: str, key: str = Form("")):
    check_slug(cafe_slug)
    if too_many_attempts(f"login:{client_ip(request)}", LOGIN_LIMIT):
        error = "Too many attempts. Please try again in a few minutes."
        return render_dashboard(request, cafe_slug, status_code=429, login=True, error=error)
    if not is_admin_key(key):
        return render_dashboard(
            request, cafe_slug, status_code=401, login=True, error="Wrong access key."
        )
    response = back_to_dashboard(cafe_slug, "view=negative")
    response.set_cookie(
        SESSION_COOKIE,
        sign_session(int(time.time()) + SESSION_SECONDS),
        max_age=SESSION_SECONDS,
        path="/dashboard",
        httponly=True,  # page scripts can't read it
        samesite="lax",  # other websites can't submit the dashboard forms with it
        secure=bool(os.getenv("RENDER")) or request.url.scheme == "https",
    )
    return response


@app.post("/dashboard/{cafe_slug}/logout")
def dashboard_logout(cafe_slug: str):
    check_slug(cafe_slug)
    response = back_to_dashboard(cafe_slug, "view=negative")
    response.delete_cookie(SESSION_COOKIE, path="/dashboard")
    return response


@app.post("/dashboard/{cafe_slug}/reviews/{review_id}/status")
def change_review_status(
    request: Request,
    cafe_slug: str,
    review_id: int,
    status: str = Form(""),
    view: str = Form("negative"),
):
    check_slug(cafe_slug)
    if not has_dashboard_access(request):
        return login_required(request, cafe_slug)
    if status not in ("open", "resolved"):
        raise HTTPException(400, "status must be open or resolved")
    # IDs above SQLite's limit would crash the query, so treat them as unknown.
    if not 0 < review_id < 2**63 or not set_review_status(cafe_slug, review_id, status):
        raise HTTPException(404, "Review not found")
    return back_to_dashboard(cafe_slug, f"view={view if view in REVIEW_VIEWS else 'negative'}")


@app.post("/dashboard/{cafe_slug}/settings", response_class=HTMLResponse)
def change_settings(
    request: Request,
    cafe_slug: str,
    google_review_url: str = Form(""),
    min_google_stars: str = Form(""),
):
    check_slug(cafe_slug)
    if not has_dashboard_access(request):
        return login_required(request, cafe_slug)
    try:
        url = clean_google_url(google_review_url)
        if min_google_stars not in ("3", "4"):
            raise ValueError("Minimum stars must be 3 or 4.")
    except ValueError as error:
        data = dashboard_data(cafe_slug, "negative")
        return render_dashboard(request, cafe_slug, status_code=400, error=str(error), **data)
    save_cafe_settings(cafe_slug, url, int(min_google_stars))
    return back_to_dashboard(cafe_slug, "saved=1")


# ---------- Signup ----------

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

    if too_many_attempts(client_ip(request)):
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
