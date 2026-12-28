"""Test suite for the cafe retention MVP.

Run with:  .\\.venv\\Scripts\\python.exe -m pytest -v

Safety: every test uses a throwaway SQLite database, WhatsApp is forced to mock
mode, and httpx.post is blocked so nothing can reach Meta.

A failing test describes behaviour the app SHOULD have but does not yet.
"""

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
