"""Test suite for the cafe retention MVP.

Run with:  .\\.venv\\Scripts\\python.exe -m pytest -v

Safety: every test uses a throwaway SQLite database, WhatsApp is forced to mock
mode, and httpx.post is blocked so nothing can reach Meta.

A failing test describes behaviour the app SHOULD have but does not yet.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Set before importing the app. load_dotenv never overrides variables that
# already exist, so these win over anything in .env.
ADMIN_KEY = "test-admin-key"
os.environ.update(
    WHATSAPP_MODE="mock",
    WHATSAPP_TOKEN="",
    WHATSAPP_PHONE_NUMBER_ID="",
    ADMIN_API_KEY=ADMIN_KEY,
    BASE_URL="https://example.test",
)

import database  # noqa: E402

# Guard against anything touching the real database before the fixture runs.
database.DB_PATH = Path(tempfile.mkdtemp()) / "guard.db"

import httpx  # noqa: E402
import pytest  # noqa: E402
import qrcode  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

import main  # noqa: E402
import make_qr  # noqa: E402
import reminders  # noqa: E402
import whatsapp  # noqa: E402

PHONE = "9876543210"
STORED = "919876543210"


# ---------- Fixtures and helpers ----------

@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    """Fresh database and no network for every test."""
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setenv("WHATSAPP_MODE", "mock")
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)

    def no_network(*args, **kwargs):
        raise AssertionError("A test tried to call the real WhatsApp API")

    monkeypatch.setattr(httpx, "post", no_network)
    monkeypatch.delenv("RENDER", raising=False)
    main.signup_attempts.clear()  # each test starts with a fresh rate limit
    database.init_db()


@pytest.fixture
def client():
    with TestClient(main.app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture
def sent(monkeypatch):
    """Record every mock message as (number, template, text)."""
    messages = []
    monkeypatch.setattr(whatsapp, "_print_mock_message", lambda *args: messages.append(args))
    return messages


def register(client, slug="demo-cafe", **changes):
    form = {"name": "Asha", "whatsapp_number": PHONE, "birthday": "1995-04-12",
            "consent": "yes", **changes}
    return client.post(f"/{slug}/register", data=form)


def import_csv(client, content, slug="demo-cafe", key=ADMIN_KEY):
    if isinstance(content, str):
        content = content.encode("utf-8")
    headers = {} if key is None else {"X-Admin-Key": key}
    return client.post(
        f"/{slug}/import-csv", headers=headers, files={"file": ("c.csv", content, "text/csv")}
    )


def rows():
    with database.get_connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM customers ORDER BY id")]


def set_field(number, column, value):
    with database.get_connection() as conn:
        conn.execute(f"UPDATE customers SET {column} = ? WHERE whatsapp_number = ?", (value, number))


def dob(years, days=0):
    """A date of birth `years` years ago today (IST), shifted by `days`."""
    return (main.years_ago(database.today_ist(), years) + timedelta(days=days)).isoformat()


def freeze(monkeypatch, *utc):
    """Stop the clock at a UTC moment."""
    instant = datetime(*utc, tzinfo=timezone.utc)

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    monkeypatch.setattr(database, "datetime", FrozenClock)


def add(number=STORED, slug="demo-cafe", birthday=None, days_ago=0, name="Asha"):
    database.add_or_update_customer(slug, name, number, birthday)
    if days_ago:
        old = database.now_ist() - timedelta(days=days_ago)
        set_field(number, "last_visit", old.isoformat(timespec="seconds"))


def templates_sent(messages):
    return [template for _, template, _ in messages]


# ---------- Signup page ----------

def test_signup_page_loads_with_form(client):
    response = client.get("/demo-cafe")
    assert response.status_code == 200
    for expected in ("Demo Cafe", 'action="/demo-cafe/register"', 'name="name"',
                     'name="whatsapp_number"', 'name="birthday"', 'name="email"',
                     'name="gender"', 'name="consent"', "/demo-cafe/unsubscribe"):
        assert expected in response.text


def test_date_picker_limits_match_server_limits(client):
    html = client.get("/demo-cafe").text
    assert f'min="{dob(100)}"' in html
    assert f'max="{dob(13)}"' in html


def test_phone_inputs_hold_exactly_ten_digits(client):
    for url in ("/demo-cafe", "/demo-cafe/unsubscribe"):
        html = client.get(url).text
        for expected in ('minlength="10"', 'maxlength="10"', 'inputmode="numeric"',
                         'pattern="[0-9]{10}"', 'addEventListener("paste"',
                         'addEventListener("input"'):
            assert expected in html, (url, expected)


def test_date_of_birth_is_marked_required(client):
    html = client.get("/demo-cafe").text
    field = html[html.index("Date of Birth"):html.index('name="email"')]
    assert "*" in field and " required " in field and "optional" not in field.split("Email")[0]


@pytest.mark.parametrize("value", ["", "   ", None])
def test_missing_date_of_birth_is_rejected(client, sent, value):
    form = {"name": "Asha", "whatsapp_number": PHONE, "consent": "yes"}
    if value is not None:  # None means the field is not sent at all
        form["birthday"] = value
    response = client.post("/demo-cafe/register", data=form)
    assert response.status_code == 400
    assert "Please enter your date of birth." in response.text
    assert rows() == [] and sent == []


def test_csv_import_still_allows_a_blank_date_of_birth(client):
    response = import_csv(client, f"name,whatsapp_number,birthday\nAsha,{PHONE},\n")
    assert response.json()["imported"] == 1


# ---------- Registration ----------

@pytest.mark.parametrize("number", [
    "9876543210", "+919876543210", "919876543210", "98765 43210", "98765-43210",
    "+91 98765-43210", "  9876543210  ",
])
def test_valid_numbers_are_saved_and_welcomed(client, sent, number):
    response = register(client, whatsapp_number=number)
    assert response.status_code == 200
    assert "WELCOME10" in response.text
    assert [r["whatsapp_number"] for r in rows()] == [STORED]
    assert sent[0][:2] == (STORED, "welcome_coupon")


def test_number_with_leading_zero_is_accepted(client):
    """'09876543210' is a common way to write an Indian mobile number."""
    assert register(client, whatsapp_number="09876543210").status_code == 200


@pytest.mark.parametrize("number", [
    "", "12345", "abcdefghij", "98765abcde", "1234567890", "98765432101", "+1 415 555 0100",
    "९८७६५४३२१०",
])
def test_invalid_numbers_are_rejected(client, sent, number):
    response = register(client, whatsapp_number=number)
    assert response.status_code == 400
    assert "valid 10-digit" in response.text
    assert rows() == [] and sent == []


def test_duplicate_signup_keeps_one_row(client):
    register(client)
    response = register(client, name="Asha K", whatsapp_number="+91 98765 43210")
    assert response.status_code == 200
    assert [r["name"] for r in rows()] == ["Asha"]  # the public form can't rename


def test_duplicate_signup_does_not_resend_welcome_coupon(client, sent):
    register(client)
    register(client)
    assert len(sent) == 1


def test_repeated_signups_are_rate_limited(client):
    codes = [register(client, whatsapp_number=f"98765{i:05d}").status_code for i in range(40)]
    assert 429 in codes, "40 signups in a row from one client were all accepted"


def test_stranger_cannot_resubscribe_an_opted_out_number(client):
    """The form does not verify who owns the number."""
    register(client)
    client.post("/demo-cafe/unsubscribe", data={"whatsapp_number": PHONE})
    register(client, name="Someone Else")
    assert rows()[0]["opted_in"] == 0


def test_stranger_cannot_overwrite_customer_details(client):
    register(client, email="asha@example.com")
    register(client, name="Someone Else", email="other@example.com")
    assert (rows()[0]["name"], rows()[0]["email"]) == ("Asha", "asha@example.com")


def test_consent_is_required(client):
    assert register(client, consent="").status_code == 400
    assert rows() == []


@pytest.mark.parametrize("kind,value", [
    ("today", lambda: database.today_ist().isoformat()),
    ("future", lambda: "2999-01-01"),
    ("age 5", lambda: dob(5)),
    ("one day short of 13", lambda: dob(13, days=1)),
    ("age 101", lambda: dob(101)),
    ("impossible date", lambda: "2001-02-30"),
    ("wrong format", lambda: "12-04-1995"),
    ("compact format", lambda: "19950412"),
])
def test_bad_date_of_birth_is_rejected(client, kind, value):
    response = register(client, birthday=value())
    assert response.status_code == 400, kind
    assert "date of birth" in response.text
    assert rows() == []


@pytest.mark.parametrize("years", [13, 25, 100])
def test_valid_ages_are_accepted(client, years):
    assert register(client, birthday=dob(years)).status_code == 200
    assert rows()[0]["birthday"] == dob(years)


def test_optional_fields_blank(client):
    assert register(client, email="", gender="").status_code == 200
    assert (rows()[0]["email"], rows()[0]["gender"]) == (None, None)


def test_optional_fields_filled(client):
    assert register(client, email="a@example.com", gender="Other").status_code == 200
    assert (rows()[0]["email"], rows()[0]["gender"]) == ("a@example.com", "Other")


@pytest.mark.parametrize("field,value", [
    ("email", "asha@"), ("email", "a b@example.com"), ("gender", "robot"),
    ("name", "   "), ("name", "x" * 81),
])
def test_bad_field_values_are_rejected(client, field, value):
    assert register(client, **{field: value}).status_code == 400
    assert rows() == []


# ---------- Weird input and injection ----------

@pytest.mark.parametrize("name", [
    "O'Brien", "José Ñandú", "आशा शर्मा", "Asha 🎉", "Robert'); DROP TABLE customers;--",
])
def test_unusual_names_are_stored_exactly(client, name):
    assert register(client, name=name).status_code == 200
    assert rows()[0]["name"] == name


def test_sql_injection_in_every_input_is_harmless(client):
    attack = "' OR '1'='1"
    register(client)
    for field in ("whatsapp_number", "birthday", "email", "gender"):
        assert register(client, **{field: attack}).status_code in (200, 400)
    client.post("/demo-cafe/unsubscribe", data={"whatsapp_number": attack})
    client.get("/demo-cafe'; DROP TABLE customers;--")
    import_csv(client, f"name,whatsapp_number\n\"{attack}\",{PHONE}\n")
    assert len(rows()) == 1 and rows()[0]["opted_in"] == 1


def test_html_in_name_is_escaped(client):
    response = register(client, name="<script>alert(1)</script>")
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;" in response.text


def test_name_cannot_carry_a_link_into_a_whatsapp_message(client, sent):
    """Anyone can send this text to any number through the public form."""
    register(client, name="Claim prize at http://evil.example")
    assert not any("http://evil.example" in text for _, _, text in sent)


def test_name_with_line_breaks_is_cleaned_or_rejected(client):
    register(client, name="Asha\r\nTo: 910000000000")
    assert not any("\n" in r["name"] for r in rows())


@pytest.mark.parametrize("path", ["register", "unsubscribe"])
def test_empty_post_returns_400(client, path):
    assert client.post(f"/demo-cafe/{path}", data={}).status_code == 400


@pytest.mark.parametrize("path,expected", [
    ("/", 404), ("/favicon.ico", 404), ("/Demo-Cafe", 404), ("/demo--cafe", 404),
    ("/demo-cafe/nope", 404), ("/demo-cafe/register", 405), ("/demo-cafe/import-csv", 405),
])
def test_unknown_routes(client, path, expected):
    assert client.get(path).status_code == expected


def test_api_docs_are_not_public(client):
    exposed = [p for p in ("/docs", "/redoc", "/openapi.json") if client.get(p).status_code == 200]
    assert exposed == []


def test_config_typo_does_not_break_signup(client, monkeypatch):
    monkeypatch.setenv("WHATSAPP_MODE", "lvie")
    assert register(client).status_code == 200


# ---------- Multi-cafe isolation ----------

def test_cafes_are_isolated(client):
    register(client, slug="cafe-a", name="In A")
    assert database.get_all_opted_in_customers("cafe-b") == []
    assert register(client, slug="cafe-b", name="In B").status_code == 200
    assert [(r["cafe_slug"], r["name"]) for r in rows()] == [("cafe-a", "In A"), ("cafe-b", "In B")]


def test_unsubscribe_affects_one_cafe_only(client):
    register(client, slug="cafe-a")
    register(client, slug="cafe-b")
    client.post("/cafe-a/unsubscribe", data={"whatsapp_number": PHONE})
    assert [r["opted_in"] for r in rows()] == [0, 1]


# ---------- Unsubscribe ----------

def test_unsubscribe_stops_all_reminders(client, sent, monkeypatch):
    freeze(monkeypatch, 2027, 1, 1, 6, 0)
    add(birthday="2000-01-01", days_ago=30)
    response = client.post("/demo-cafe/unsubscribe", data={"whatsapp_number": "+91 98765-43210"})
    assert response.status_code == 200
    assert rows()[0]["opted_in"] == 0
    reminders.main()
    assert sent == []


def test_unsubscribe_unknown_number_looks_the_same(client):
    register(client)
    known = client.post("/demo-cafe/unsubscribe", data={"whatsapp_number": PHONE})
    unknown = client.post("/demo-cafe/unsubscribe", data={"whatsapp_number": "9000000000"})
    assert known.text == unknown.text


# ---------- Admin security and CSV import ----------

@pytest.mark.parametrize("key", [None, "", "wrong", ADMIN_KEY + "x", ADMIN_KEY[:-1]])
def test_import_rejects_bad_keys(client, key):
    assert import_csv(client, f"name,whatsapp_number\nAsha,{PHONE}\n", key=key).status_code == 401
    assert rows() == []


def test_import_is_disabled_when_no_key_is_configured(client, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "")
    assert import_csv(client, "name,whatsapp_number\n", key="").status_code == 401


def test_import_with_correct_key_sends_nothing(client, sent):
    response = import_csv(client, f"name,whatsapp_number,birthday\nAsha,{PHONE},1995-04-12\n")
    assert response.json() == {"imported": 1, "updated": 0, "skipped": 0}
    assert sent == []


def test_import_skips_malformed_rows(client):
    content = (
        "\ufeffName,WhatsApp_Number,birthday,email,gender\n"
        f"Good,{PHONE},,,\n"
        ",9876543211,,,\n"
        "ShortRow\n"
        "BadNumber,12,,,\n"
        "Child,9876543212,2024-01-01,,\n"
        "Extra,9876543213,,,,surplus\n"
        "\n"
        f"Again,{PHONE},,,\n"
    )
    response = import_csv(client, content)
    assert response.status_code == 200
    assert response.json() == {"imported": 1, "updated": 1, "skipped": 5}


@pytest.mark.parametrize("content", [
    b"", b"a,b\n1,2\n", b"\xff\xfe\x00garbage", "नाम,नंबर\n".encode(),
    b"name,whatsapp_number\n" + b"x" * 200_000 + b",9876543210\n",
])
def test_import_rejects_unreadable_files_without_crashing(client, content):
    assert import_csv(client, content).status_code == 400


def test_import_without_a_file_is_a_client_error(client):
    response = client.post("/demo-cafe/import-csv", headers={"X-Admin-Key": ADMIN_KEY})
    assert response.status_code == 422


def test_import_tolerates_an_empty_trailing_column(client):
    response = import_csv(client, f"name,whatsapp_number\nAsha,{PHONE},\n")
    assert response.json()["imported"] == 1


def test_one_stray_quote_does_not_swallow_later_rows(client):
    content = 'name,whatsapp_number\n"Asha,9876543210\nRavi,9876543211\nMeena,9876543212\n'
    import_csv(client, content)
    assert {"Ravi", "Meena"} <= {r["name"] for r in rows()}


def test_import_does_not_count_as_a_visit(client):
    """Re-uploading a list should not reset the 14-day win-back clock."""
    add(days_ago=30)
    before = rows()[0]["last_visit"]
    import_csv(client, f"name,whatsapp_number\nAsha,{PHONE}\n")
    assert rows()[0]["last_visit"] == before


def test_import_does_not_resubscribe(client):
    add()
    database.set_opted_in("demo-cafe", STORED, False)
    import_csv(client, f"name,whatsapp_number\nAsha,{PHONE}\n")
    assert rows()[0]["opted_in"] == 0


# ---------- Reminders ----------

def test_birthday_uses_the_indian_date(sent, monkeypatch):
    freeze(monkeypatch, 2027, 4, 11, 20, 0)  # 12 April, 01:30 in India
    add(birthday="1995-04-12")
    add(number="919876543211", birthday="1995-04-11")
    reminders.main()
    assert [(n, t) for n, t, _ in sent] == [(STORED, "birthday_treat")]


def test_holiday_uses_the_indian_date(sent, monkeypatch):
    freeze(monkeypatch, 2026, 12, 31, 18, 30)  # 1 January, 00:00 in India
    add()
    reminders.main()
    assert templates_sent(sent) == ["holiday_promo"]


def test_winback_after_14_days_only(sent):
    add(days_ago=15)
    add(number="919876543211", days_ago=13)
    reminders.main()
    assert [n for n, t, _ in sent if t == "winback_offer"] == [STORED]


def test_second_run_sends_no_duplicates(sent, monkeypatch):
    freeze(monkeypatch, 2027, 1, 1, 6, 0)
    add(birthday="2000-01-01", days_ago=30)
    reminders.main()
    assert templates_sent(sent) == ["birthday_treat"]  # birthday wins on a shared day
    reminders.main()
    assert len(sent) == 1


def test_winback_repeats_only_after_a_new_visit_and_lapse(sent, monkeypatch):
    freeze(monkeypatch, 2027, 2, 1, 6, 0)
    add()
    for day, expected in [((2027, 2, 16), 1), ((2027, 2, 17), 1)]:
        freeze(monkeypatch, *day, 6, 0)
        reminders.main()
        assert len(sent) == expected
    add()  # they visit again on 17 February
    freeze(monkeypatch, 2027, 3, 5, 6, 0)
    reminders.main()
    assert templates_sent(sent) == ["winback_offer", "winback_offer"]


def test_leap_day_birthday_is_celebrated_in_other_years(sent, monkeypatch):
    add(birthday="2000-02-29")
    for month, day in [(2, 28), (3, 1)]:
        freeze(monkeypatch, 2027, month, day, 6, 0)
        reminders.main()
    assert "birthday_treat" in templates_sent(sent)


def test_at_most_one_message_per_customer_per_day(sent, monkeypatch):
    freeze(monkeypatch, 2027, 1, 1, 6, 0)
    add(birthday="2000-01-01", days_ago=30)
    reminders.main()
    assert len(sent) == 1, f"one customer received {len(sent)} messages"


def test_reminders_tell_customers_how_to_unsubscribe(sent):
    add(days_ago=30)
    reminders.main()
    assert "unsubscribe" in sent[0][2].lower()


def test_mock_runs_do_not_block_live_sends():
    add(days_ago=30)
    reminders.main()
    customer_id = rows()[0]["id"]
    assert database.was_reminder_sent(customer_id, "winback", "mocked", "2000-01-01")
    assert not database.was_reminder_sent(customer_id, "winback", "sent", "2000-01-01")


def test_one_bad_reply_from_meta_does_not_stop_the_batch(monkeypatch):
    """Live code path with a fake httpx.post: nothing leaves this machine."""
    add(days_ago=30)
    add(number="919876543211", days_ago=30)
    monkeypatch.setenv("WHATSAPP_MODE", "live")
    monkeypatch.setenv("WHATSAPP_TOKEN", "fake")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123")
    calls = []

    def html_reply(url, **kwargs):
        calls.append(url)
        return httpx.Response(200, text="<html>proxy error</html>", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", html_reply)
    reminders.main()
    assert len(calls) == 2


# ---------- QR code ----------

@pytest.fixture
def qr_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(make_qr, "OUTPUT_DIR", tmp_path / "qr")


def test_qr_png_encodes_base_url_and_slug(qr_dir, monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://cafes.example.test/")
    path, url = make_qr.make_qr("brew-house")
    assert url == "https://cafes.example.test/brew-house"
    assert path.name == "brew-house_qr.png"

    # Compare the PNG square by square with the expected code for that URL.
    expected = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_H, border=4)
    expected.add_data(url)
    matrix = expected.get_matrix()
    with Image.open(path) as image:
        assert image.format == "PNG"
        assert image.size == (len(matrix) * 12, len(matrix) * 12)
        pixels = image.convert("L")
        actual = [[pixels.getpixel((x * 12 + 6, y * 12 + 6)) < 128 for x in range(len(matrix))]
                  for y in range(len(matrix))]
    assert actual == matrix


@pytest.mark.parametrize("slug", ["Brew House", "../evil", "a/b", "", "-x", "brew_house"])
def test_qr_rejects_bad_slugs(slug):
    with pytest.raises(make_qr.argparse.ArgumentTypeError):
        make_qr.cafe_slug_type(slug)


def test_qr_refuses_base_url_without_http(qr_dir, monkeypatch):
    monkeypatch.setenv("BASE_URL", "192.168.1.20:8000")
    try:
        _, url = make_qr.make_qr("demo-cafe")
    except (ValueError, SystemExit):
        return
    assert url.startswith(("http://", "https://")), f"QR would encode {url!r}"


# ---------- Database ----------

def test_concurrent_signups_make_one_row():
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda _: database.add_or_update_customer("c", "A", STORED), range(40)))
    assert results.count("new") == 1 and len(rows()) == 1


def test_old_database_is_migrated_without_losing_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "old.db")
    with database.get_connection() as conn:
        conn.execute(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY AUTOINCREMENT, cafe_slug TEXT NOT NULL,"
            " name TEXT NOT NULL, whatsapp_number TEXT NOT NULL, birthday TEXT,"
            " last_visit TEXT NOT NULL, opted_in INTEGER DEFAULT 1, created_at TEXT NOT NULL,"
            " UNIQUE (cafe_slug, whatsapp_number))"
        )
        conn.execute("INSERT INTO customers (cafe_slug,name,whatsapp_number,last_visit,created_at)"
                     " VALUES ('c','Old','919876543210','x','x')")
    database.init_db()
    database.init_db()
    assert rows()[0]["name"] == "Old" and rows()[0]["email"] is None


# ---------- DB_PATH setting ----------

def run_python(code, db_path):
    """Run code in a fresh interpreter, so DB_PATH is read again at import."""
    env = {**os.environ, "DB_PATH": db_path, "PYTHONDONTWRITEBYTECODE": "1"}
    project = Path(__file__).parent
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=project, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_db_path_setting_creates_missing_folders(tmp_path):
    target = tmp_path / "var" / "data" / "cafe_retention.db"
    run_python("import database; database.init_db()", str(target))
    assert target.is_file()


@pytest.mark.parametrize("setting,expected", [
    ("", "cafe_retention.db"),             # unset or empty keeps the old location
    ("data/other.db", "data/other.db"),    # relative to the project, not the shell
])
def test_db_path_default_and_relative(setting, expected):
    # Only reads the path; nothing is created or opened.
    shown = run_python("import database; print(database.DB_PATH)", setting)
    assert Path(shown) == Path(__file__).parent / expected


# ---------- POST /admin/run-reminders ----------

def run_endpoint(client, key=ADMIN_KEY):
    headers = {} if key is None else {"X-Admin-Key": key}
    return client.post("/admin/run-reminders", headers=headers)


@pytest.mark.parametrize("key", [None, "", "wrong"])
def test_run_reminders_rejects_bad_keys(client, sent, key):
    add(days_ago=30)
    assert run_endpoint(client, key).status_code == 401
    assert sent == []


def test_run_reminders_is_disabled_when_no_key_is_configured(client, sent, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "")
    add(days_ago=30)
    assert run_endpoint(client, "").status_code == 401
    assert sent == []


def test_run_reminders_reports_sent_then_skipped(client, sent, monkeypatch):
    freeze(monkeypatch, 2027, 2, 1, 6, 0)
    add(birthday="2000-02-01", days_ago=30)
    add(number="919876543211", days_ago=30)

    first = run_endpoint(client)
    assert first.status_code == 200
    assert first.json() == {
        "date": "2027-02-01",
        "mode": "mock",
        "holiday_name": None,
        "birthday": {"sent": 1, "skipped": 0, "failed": 0},
        "holiday": {"sent": 0, "skipped": 0, "failed": 0},
        "winback": {"sent": 1, "skipped": 1, "failed": 0},  # skipped: had the birthday one
    }

    second = run_endpoint(client).json()
    assert second["birthday"] == {"sent": 0, "skipped": 1, "failed": 0}
    assert second["winback"] == {"sent": 0, "skipped": 2, "failed": 0}
    assert templates_sent(sent) == ["birthday_treat", "winback_offer"]


def test_run_reminders_reports_failures(client, monkeypatch):
    add(days_ago=30)
    monkeypatch.setenv("WHATSAPP_MODE", "live")  # no token, so nothing is sent
    response = run_endpoint(client)
    assert response.status_code == 200
    assert response.json()["winback"] == {"sent": 0, "skipped": 0, "failed": 1}
    assert STORED not in response.text


# ==========================================================================
# Phase 2: bill-linked reviews and the owner dashboard
# ==========================================================================

AUTH = {"X-Admin-Key": ADMIN_KEY}
GOOGLE = "https://g.page/r/demo/review"


def review_link(client, slug="demo-cafe", key=ADMIN_KEY, **body):
    headers = {} if key is None else {"X-Admin-Key": key}
    return client.post(f"/api/{slug}/review-link", headers=headers, json={"phone": PHONE, **body})


def new_token(client, slug="demo-cafe", **body):
    return review_link(client, slug, **body).json()["token"]


def submit(client, token, rating=5, text="Lovely coffee"):
    return client.post(f"/review/{token}", json={"rating": rating, "review_text": text})


def leave_review(client, slug="demo-cafe", rating=5, text="Lovely coffee", **body):
    response = submit(client, new_token(client, slug, **body), rating, text)
    assert response.status_code == 200, response.text
    return response


def table(name):
    with database.get_connection() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {name}")]


def settings(client, slug="demo-cafe", url=GOOGLE, stars="4", headers=AUTH):
    return client.post(
        f"/dashboard/{slug}/settings", headers=headers, follow_redirects=False,
        data={"google_review_url": url, "min_google_stars": stars},
    )


def set_status(client, review_id, status="resolved", slug="demo-cafe", headers=AUTH):
    return client.post(
        f"/dashboard/{slug}/reviews/{review_id}/status", headers=headers,
        data={"status": status}, follow_redirects=False,
    )


def view(client, slug="demo-cafe", tab="all"):
    return client.get(f"/dashboard/{slug}?view={tab}", headers=AUTH).text


# ---------- Bill-to-review link ----------

@pytest.mark.parametrize("key", [None, "", "wrong"])
def test_review_link_needs_the_admin_key(client, key):
    assert review_link(client, key=key).status_code == 401
    assert table("review_tokens") == []


def test_review_link_is_disabled_when_no_key_is_configured(client, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "")
    assert review_link(client, key="").status_code == 401


def test_review_link_creates_a_token(client, sent):
    response = review_link(client, phone="+91 98765-43210", customer_name="Ravi", bill_id="B-7")
    assert response.status_code == 200
    token = response.json()["token"]
    assert len(token) >= 22
    assert response.json()["review_url"] == f"https://example.test/review/{token}"
    row = table("review_tokens")[0]
    assert (row["cafe_slug"], row["phone"], row["customer_name"], row["bill_id"], row["used"]) == (
        "demo-cafe", STORED, "Ravi", "B-7", 0)
    assert token != new_token(client)
    assert rows() == [] and sent == []  # no customer is created and nothing is sent


def test_review_link_updates_last_visit_of_this_cafes_customer_only(client):
    add(days_ago=30)
    database.add_or_update_customer("other-cafe", "Asha", STORED)
    set_field(STORED, "last_visit", "2000-01-01T00:00:00")
    token = new_token(client)
    visits = {r["cafe_slug"]: r["last_visit"] for r in rows()}
    assert visits["demo-cafe"] > "2020" and visits["other-cafe"] == "2000-01-01T00:00:00"
    assert database.get_review_token(token)["customer_name"] == "Asha"  # taken from their record


@pytest.mark.parametrize("body", [
    {"phone": "12345"}, {"phone": None}, {"phone": 9876543210}, {"customer_name": 5},
    {"customer_name": "see http://evil.example"}, {"bill_id": "x" * 65}, {"bill_id": ["1"]},
])
def test_review_link_rejects_bad_input(client, body):
    assert review_link(client, **body).status_code == 400
    assert table("review_tokens") == []


# ---------- Review page and submission ----------

def test_review_page_shows_only_rating_and_text(client):
    html = client.get(f"/review/{new_token(client, customer_name='Ravi')}").text
    for expected in ("Demo Cafe", 'data-star="5"', 'id="review-text"', "Copy &amp; Post on Google",
                     "Tap below to copy your review and post it on Google.",
                     "writeText", "execCommand"):
        assert expected in html
    for removed in ("Copy Review Again", "copy-status", "Paste &amp; Post"):
        assert removed not in html
    assert PHONE not in html and "Ravi" not in html and "<input" not in html


def test_route_names_cannot_be_used_as_cafe_names(client):
    for slug in ("review", "dashboard", "api"):
        assert client.get(f"/{slug}").status_code == 404
        assert client.get(f"/{slug}/review").status_code == 404
        with pytest.raises(make_qr.argparse.ArgumentTypeError):
            make_qr.cafe_slug_type(slug)


def test_unknown_token_is_404(client):
    page = client.get("/review/nope")
    assert page.status_code == 404 and "This review link is invalid." in page.text
    assert submit(client, "nope").status_code == 404
    assert table("reviews") == []


def test_token_works_only_once(client):
    token = new_token(client)
    assert submit(client, token).status_code == 200
    page = client.get(f"/review/{token}")
    assert page.status_code == 410 and "already submitted" in page.text
    assert submit(client, token, rating=1).status_code == 409
    assert [r["rating"] for r in table("reviews")] == [5]


def test_concurrent_submissions_save_one_review():
    token = database.create_review_token("demo-cafe", STORED)
    with ThreadPoolExecutor(max_workers=10) as pool:
        saved = list(pool.map(lambda _: database.save_review(token, 5, "ok", False), range(30)))
    assert saved.count(True) == 1 and len(table("reviews")) == 1


def test_high_rating_shows_google_popup_and_attaches_bill_details(client):
    settings(client)
    response = leave_review(client, rating=4, customer_name="Ravi", bill_id=1042)
    assert response.json() == {
        "status": "saved", "show_google_popup": True, "google_review_url": GOOGLE}
    review = table("reviews")[0]
    assert (review["cafe_slug"], review["phone"], review["customer_name"], review["bill_id"],
            review["rating"], review["status"]) == ("demo-cafe", STORED, "Ravi", "1042", 4, "open")
    assert table("review_tokens")[0]["used"] == 1


def test_low_rating_never_shows_google_popup(client):
    settings(client)
    assert leave_review(client, rating=3).json() == {
        "status": "saved", "show_google_popup": False, "google_review_url": None}


def test_no_popup_without_a_google_link(client):
    assert leave_review(client, rating=5).json()["show_google_popup"] is False


def test_three_star_setting(client):
    settings(client, stars="3")
    assert leave_review(client, rating=3).json()["show_google_popup"] is True
    assert leave_review(client, rating=2).json()["show_google_popup"] is False


@pytest.mark.parametrize("rating", [0, 6, -1, "5", 4.5, True, None])
def test_bad_ratings_are_rejected(client, rating):
    token = new_token(client)
    assert submit(client, token, rating=rating).status_code == 400
    assert table("reviews") == [] and table("review_tokens")[0]["used"] == 0


@pytest.mark.parametrize("text", [
    "", "  \n  ", None, 7, "x" * 1001, "Win at http://evil.example", "go to evil.com now",
    "www.evil.example", "evil\u3002com", "visit 192.168.1.1", "ev\u200bil.c\u200bom",
])
def test_bad_review_text_is_rejected_and_token_stays_usable(client, text):
    token = new_token(client)
    assert submit(client, token, text=text).status_code == 400
    assert table("reviews") == []
    assert submit(client, token).status_code == 200


def test_longest_and_multiline_reviews_are_kept(client):
    leave_review(client, text="x" * 1000)
    # Sent as raw JSON: "\ud800" is half an emoji, which httpx won't encode itself.
    body = json.dumps({"rating": 5, "review_text": "  Great.\r\nWill come again \U0001F600\ud800 "})
    response = client.post(f"/review/{new_token(client)}", content=body,
                           headers={"Content-Type": "application/json"})
    assert response.status_code == 200
    assert [r["review_text"] for r in table("reviews")] == [
        "x" * 1000, "Great.\nWill come again \U0001F600"]


def test_review_submissions_are_rate_limited(client):
    codes = [submit(client, "nope").status_code for _ in range(main.REVIEW_LIMIT + 1)]
    assert codes[-1] == 429 and set(codes[:-1]) == {404}
    assert register(client).status_code == 200  # signups are counted separately


# ---------- Dashboard access ----------

def login(client, key=ADMIN_KEY, slug="demo-cafe"):
    return client.post(f"/dashboard/{slug}/login", data={"key": key}, follow_redirects=False)


@pytest.mark.parametrize("headers", [{}, {"X-Admin-Key": "wrong"}])
def test_dashboard_is_protected(client, headers):
    leave_review(client, rating=1, text="secret complaint")
    page = client.get("/dashboard/demo-cafe", headers=headers)
    assert page.status_code == 401 and 'name="key"' in page.text
    assert "secret complaint" not in page.text and STORED not in page.text
    assert set_status(client, 1, headers=headers).status_code == 401
    assert settings(client, headers=headers).status_code == 401
    assert table("reviews")[0]["status"] == "open" and table("cafe_settings") == []


def test_login_sets_an_httponly_cookie(client):
    response = login(client)
    assert response.status_code == 303
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert ADMIN_KEY not in cookie
    assert "Customer Feedback" in client.get("/dashboard/demo-cafe").text
    assert settings(client, headers={}).status_code == 303
    client.post("/dashboard/demo-cafe/logout")
    assert client.get("/dashboard/demo-cafe").status_code == 401


def test_cookie_is_secure_on_render(client, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    assert "secure" in login(client).headers["set-cookie"].lower()


def test_wrong_key_does_not_log_in_and_guessing_is_limited(client):
    response = login(client, key="wrong")
    assert response.status_code == 401 and "set-cookie" not in response.headers
    codes = [login(client, key="wrong").status_code for _ in range(main.LOGIN_LIMIT)]
    assert codes[-1] == 429


@pytest.mark.parametrize("cookie", [
    "", "abc", "9999999999.bad", "99999999999999999999.x", lambda: main.sign_session(1),
])
def test_forged_or_expired_cookies_are_refused(client, cookie):
    value = cookie() if callable(cookie) else cookie
    client.cookies.set("dashboard_session", value)
    assert client.get("/dashboard/demo-cafe").status_code == 401


def test_changing_the_key_logs_everyone_out(client, monkeypatch):
    login(client)
    monkeypatch.setenv("ADMIN_API_KEY", "a-new-key")
    assert client.get("/dashboard/demo-cafe").status_code == 401
    monkeypatch.setenv("ADMIN_API_KEY", "")
    assert client.get("/dashboard/demo-cafe").status_code == 401


# ---------- Dashboard content ----------

def test_dashboard_cards_tabs_and_actions(client):
    assert "No reviews here yet." in view(client)
    leave_review(client, rating=5, text="Superb mocha")
    leave_review(client, rating=2, text="Cold food", customer_name="Ravi", bill_id="B-9")

    assert database.get_review_stats("demo-cafe") == {
        "total": 2, "average": 3.5, "positive": 1, "attention": 1}
    everything = view(client)
    for expected in ("3.5", "Superb mocha", "Cold food", "Ravi", "Bill B-9", "IST",
                     f'href="tel:+{STORED}"', f"https://wa.me/{STORED}?text=Hi%20Ravi",
                     "Free%20Coffee", "50%25%20Off%20Next%20Visit", "Mark Resolved"):
        assert expected in everything, expected

    default = client.get("/dashboard/demo-cafe", headers=AUTH).text
    assert "Cold food" in default and "Superb mocha" not in default
    positive = view(client, tab="positive")
    assert "Superb mocha" in positive and "Cold food" not in positive
    assert "wa.me" not in positive and "tel:" not in positive


def test_resolve_and_reopen(client):
    leave_review(client, rating=1, text="Cold food")
    assert set_status(client, 1).status_code == 303
    assert database.get_review_stats("demo-cafe")["attention"] == 0
    assert "Cold food" not in view(client, tab="negative")
    assert "Reopen" in view(client)
    set_status(client, 1, "open")
    assert "Cold food" in view(client, tab="negative")


def test_bad_status_requests(client):
    leave_review(client, rating=1)
    assert set_status(client, 1, "deleted").status_code == 400
    assert set_status(client, 99).status_code == 404
    assert set_status(client, 10**30).status_code == 404


def test_changing_the_threshold_keeps_open_complaints(client):
    leave_review(client, rating=3, text="Slow service")
    settings(client, stars="3")
    assert "Slow service" in view(client, tab="negative")


def test_review_text_and_names_are_escaped(client):
    leave_review(client, rating=1, text="<script>alert(1)</script>", customer_name="<b>x</b>")
    html = view(client)
    assert "<script>alert(1)</script>" not in html and "<b>x</b>" not in html


def test_reviews_and_settings_are_separate_per_cafe(client):
    settings(client, slug="cafe-a")
    assert leave_review(client, slug="cafe-b").json()["show_google_popup"] is False
    leave_review(client, slug="cafe-a", rating=1, text="Only for A")
    assert "Only for A" not in view(client, "cafe-b")
    assert database.get_review_stats("cafe-b")["total"] == 1
    assert GOOGLE not in view(client, "cafe-b")

    review_id = next(r["id"] for r in table("reviews") if r["cafe_slug"] == "cafe-a")
    assert set_status(client, review_id, slug="cafe-b").status_code == 404
    assert database.get_reviews("cafe-a")[0]["status"] == "open"


# ---------- Settings ----------

def test_settings_are_saved_updated_and_cleared(client):
    assert database.get_cafe_settings("demo-cafe") == {
        "google_review_url": None, "min_google_stars": 4}
    assert settings(client, stars="3").status_code == 303
    assert database.get_cafe_settings("demo-cafe") == {
        "google_review_url": GOOGLE, "min_google_stars": 3}
    assert GOOGLE in view(client)
    settings(client, url="")
    assert database.get_cafe_settings("demo-cafe") == {
        "google_review_url": None, "min_google_stars": 4}
    assert len(table("cafe_settings")) == 1


@pytest.mark.parametrize("url,stars", [
    ("http://g.page/x", "4"), ("javascript:alert(1)", "4"), ("https://", "4"),
    ("https://bad host.com", "4"), ("https://[", "4"), ("https://x.com/" + "a" * 500, "4"),
    (GOOGLE, "2"), (GOOGLE, "5"), (GOOGLE, "abc"), (GOOGLE, ""),
])
def test_bad_settings_are_rejected(client, url, stars):
    assert settings(client, url=url, stars=stars).status_code == 400
    assert table("cafe_settings") == []


def test_phase_1_database_gains_the_new_tables(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "phase1.db")
    database.init_db()
    add()
    with database.get_connection() as conn:
        for name in ("cafe_settings", "review_tokens", "reviews"):
            conn.execute(f"DROP TABLE {name}")
    database.init_db()
    database.init_db()
    assert rows()[0]["name"] == "Asha"
    assert table("cafe_settings") == table("review_tokens") == table("reviews") == []


# ---------- Permanent QR review page ----------

def qr_review(client, rating=5, text="Lovely coffee", slug="demo-cafe", **extra):
    return client.post(f"/{slug}/review", json={"rating": rating, "review_text": text, **extra})


def test_qr_review_page_has_an_optional_phone_field(client):
    html = client.get("/demo-cafe/review").text
    for expected in ("Demo Cafe", 'data-star="5"', 'id="review-text"', "Copy &amp; Post on Google",
                     "Phone number (optional", 'name="whatsapp_number"', 'fetch("/demo-cafe/review"',
                     'addEventListener("paste"'):
        assert expected in html, expected
    field = html[html.index('name="whatsapp_number"'):]
    assert " required" not in field[:field.index(">")]


def test_bill_review_page_has_no_phone_field(client):
    token = new_token(client)
    html = client.get(f"/review/{token}").text
    assert f'fetch("/review/{token}"' in html
    assert "Phone number (optional" not in html and "<input" not in html


def test_qr_positive_review_offers_google_and_can_repeat(client):
    settings(client)
    for _ in range(2):  # the page is reusable
        response = qr_review(client, rating=4)
        assert response.status_code == 200
        assert response.json() == {
            "status": "saved", "show_google_popup": True, "google_review_url": GOOGLE}
    assert [(r["token"], r["phone"], r["bill_id"]) for r in table("reviews")] == [
        (None, None, None)] * 2


def test_qr_negative_review_has_no_popup_and_needs_attention(client):
    settings(client)
    assert qr_review(client, rating=2, text="Cold food").json() == {
        "status": "saved", "show_google_popup": False, "google_review_url": None}
    assert database.get_review_stats("demo-cafe")["attention"] == 1
    page = view(client, tab="negative")
    assert "Cold food" in page and "No phone given" in page and "Mark Resolved" in page
    assert "tel:" not in page and "wa.me" not in page and "+None" not in page


def test_qr_review_uses_the_three_star_setting(client):
    settings(client, stars="3")
    assert qr_review(client, rating=3).json()["show_google_popup"] is True


@pytest.mark.parametrize("phone", [None, "", "   "])
def test_qr_review_phone_may_be_blank(client, phone):
    assert qr_review(client, phone=phone).status_code == 200
    assert table("reviews")[0]["phone"] is None


@pytest.mark.parametrize("phone", [PHONE, "+91 98765-43210", "09876543210"])
def test_qr_review_saves_a_valid_phone(client, phone):
    add(days_ago=30)
    before = rows()
    assert qr_review(client, rating=1, phone=phone).status_code == 200
    assert table("reviews")[0]["phone"] == STORED
    assert f"https://wa.me/{STORED}" in view(client)
    assert rows() == before  # an unverified number never changes a customer record


@pytest.mark.parametrize("phone", ["12345", "1234567890", "abcdefghij", 9876543210, ["x"]])
def test_qr_review_rejects_an_invalid_phone(client, phone):
    assert qr_review(client, phone=phone).status_code == 400
    assert table("reviews") == []


@pytest.mark.parametrize("rating,text", [
    (0, "ok"), (6, "ok"), ("5", "ok"), (5, ""), (5, "x" * 1001), (5, "see http://evil.example"),
])
def test_qr_review_is_validated_like_a_bill_review(client, rating, text):
    assert qr_review(client, rating=rating, text=text).status_code == 400
    assert table("reviews") == []


def test_qr_reviews_share_the_rate_limit(client):
    codes = [qr_review(client).status_code for _ in range(main.REVIEW_LIMIT + 1)]
    assert codes[-1] == 429 and set(codes[:-1]) == {200}
    assert submit(client, "nope").status_code == 429


def test_qr_reviews_stay_with_their_cafe(client):
    qr_review(client, slug="cafe-a", rating=1, text="Only for A")
    assert "Only for A" not in view(client, "cafe-b")


def test_review_link_also_returns_the_permanent_link(client):
    data = review_link(client).json()
    assert data["default_review_url"] == "https://example.test/demo-cafe/review"
    assert data["review_url"] == f"https://example.test/review/{data['token']}"


# ---------- QR code on the dashboard ----------

def test_review_qr_needs_auth(client):
    for headers in ({}, {"X-Admin-Key": "wrong"}):
        response = client.get("/dashboard/demo-cafe/review-qr.png", headers=headers)
        assert response.status_code == 401
        assert response.headers["content-type"] != "image/png"


def test_review_qr_encodes_the_permanent_link(client):
    login(client)  # a browser loads the picture with its cookie
    response = client.get("/dashboard/demo-cafe/review-qr.png")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    expected = io.BytesIO()
    make_qr.qr_image("https://example.test/demo-cafe/review").save(expected)
    assert response.content == expected.getvalue()


def test_saving_settings_shows_the_qr_and_link(client):
    shown = ("Cafe Review QR Code", 'src="/dashboard/demo-cafe/review-qr.png"',
             'download="demo-cafe_review_qr.png"', "Download Review QR (PNG)",
             'value="https://example.test/demo-cafe/review"', "Copy Link")
    assert not any(part in view(client) for part in shown)

    response = settings(client)
    page = client.get(response.headers["location"], headers=AUTH).text
    for part in ("Settings saved.", *shown):
        assert part in page, part

    settings(client, url="")
    assert "Cafe Review QR Code" not in view(client)


# ---------- Upgrading the reviews table ----------

def make_old_reviews_table():
    """The Phase 2 table, where every review had to have a token and a phone."""
    old = database.REVIEWS_TABLE.format(name="reviews")
    old = old.replace("token         TEXT UNIQUE", "token         TEXT NOT NULL UNIQUE")
    old = old.replace("phone         TEXT,", "phone         TEXT NOT NULL,")
    with database.get_connection() as conn:
        conn.execute("DROP TABLE reviews")
        conn.execute(old)


def test_old_reviews_table_is_upgraded_without_losing_rows(client):
    make_old_reviews_table()
    leave_review(client, rating=1, text="Old complaint", bill_id="B-1")
    set_status(client, 1)
    before = table("reviews")

    database.init_db()
    database.init_db()

    assert table("reviews") == before
    with database.get_connection() as conn:
        not_null = {c["name"] for c in conn.execute("PRAGMA table_info(reviews)") if c["notnull"]}
        names = [r["name"] for r in conn.execute("SELECT name FROM sqlite_master")]
    assert not {"token", "phone"} & not_null
    assert "reviews_new" not in names
    assert qr_review(client).status_code == 200
    assert [r["id"] for r in table("reviews")] == [1, 2]


def test_failed_upgrade_changes_nothing(client, monkeypatch):
    make_old_reviews_table()
    leave_review(client, text="Keep me")
    broken = database.REVIEWS_TABLE.replace("review_text   TEXT NOT NULL", "other TEXT")
    monkeypatch.setattr(database, "REVIEWS_TABLE", broken)
    with pytest.raises(database.sqlite3.OperationalError):
        database.init_db()
    assert [r["review_text"] for r in table("reviews")] == ["Keep me"]
    with database.get_connection() as conn:
        names = [r["name"] for r in conn.execute("SELECT name FROM sqlite_master")]
    assert "reviews_new" not in names
