"""Daily reminders: birthdays, 14-day win-backs and holiday promos.

Run once a day, either way:
  - python reminders.py  (cron or Windows Task Scheduler)
  - POST /admin/run-reminders  (when the database is on the web server's disk)

Running it again is safe. Each customer gets at most one reminder a day, in this
order of priority: birthday, holiday, win-back. And only:
  - one birthday message per birthday,
  - one holiday message per holiday,
  - one win-back message per absence (again only after they visit and lapse).
Messages follow WHATSAPP_MODE in .env: "mock" prints, "live" really sends.
"""

import os
import threading

from database import (
    get_all_opted_in_customers,
    get_birthdays_today,
    get_inactive_customers,
    init_db,
    log_reminder,
    today_ist,
    was_any_reminder_sent,
    was_reminder_sent,
)
from whatsapp import get_mode, send_whatsapp_message

INACTIVE_DAYS = 14

# Stops two requests running reminders at once and messaging people twice.
run_lock = threading.Lock()

# "YYYY-MM-DD": (holiday name, promo message)
# Lunar and regional dates can shift by a day: check and edit them beforehand.
# Add the next year's dates here before 2027 ends.
HOLIDAYS = {
    "2027-01-01": ("New Year's Day", "Happy New Year! Kick off 2027 with 15% off your next coffee — show code NEWYEAR15."),
    "2027-01-26": ("Republic Day", "Happy Republic Day! Enjoy a special festive combo at our cafe today."),
    "2027-03-10": ("Eid-ul-Fitr", "Eid Mubarak! Celebrate with your loved ones over coffee & desserts — 15% off today with code EID15."),
    "2027-03-23": ("Holi", "Happy Holi! Wash off the colors and cool down with our special chilled drinks — 15% off with code HOLI15."),
    "2027-05-17": ("Eid-ul-Adha", "Eid Mubarak! Drop by with family and friends for a festive treat today."),
    "2027-08-15": ("Independence Day", "Happy Independence Day! Celebrate freedom with a special coffee treat today."),
    "2027-08-17": ("Raksha Bandhan", "Happy Raksha Bandhan! Bring your sibling along and enjoy a special Rakhi discount today."),
    "2027-10-09": ("Dussehra", "Happy Dussehra! Celebrate the festival with your favorite brew — 15% off today."),
    "2027-10-29": ("Diwali", "Happy Diwali! Wishing you light and joy — enjoy 15% off festive combos with code DIWALI15."),
    "2027-12-25": ("Christmas", "Merry Christmas! Warm up with our holiday specials — 15% off with code XMAS15."),
}


def format_cafe_name(cafe_slug):
    """demo-cafe -> Demo Cafe"""
    return " ".join(word.capitalize() for word in cafe_slug.split("-"))


def unsubscribe_line(customer):
    base_url = (os.getenv("BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
    return f"To unsubscribe: {base_url}/{customer['cafe_slug']}/unsubscribe"


def send_reminders(customers, kind, template_name, build_message, today, handled, since=None):
    """Message each customer not yet reminded. Returns sent/skipped/failed counts.

    `handled` holds the ids already tried in this run, so call this in order of
    priority. `since` is the date from which an earlier reminder of this kind
    counts as a repeat; if it is None, the customer's last visit is used.
    """
    mode = "sent" if get_mode() == "live" else "mocked"
    counts = {"sent": 0, "skipped": 0, "failed": 0}

    for customer in customers:
        cutoff = since or customer["last_visit"]
        if (
            customer["id"] in handled
            or was_any_reminder_sent(customer["id"], mode, today)
            or was_reminder_sent(customer["id"], kind, mode, cutoff)
        ):
            counts["skipped"] += 1
            continue
        handled.add(customer["id"])

        try:
            text = f"{build_message(customer)} {unsubscribe_line(customer)}"
            result = send_whatsapp_message(customer["whatsapp_number"], template_name, text)
            if result["status"] != "failed":
                log_reminder(customer["id"], kind, result["status"])
        except Exception as error:  # one customer's problem must not stop the rest
            result = {"status": "failed", "error": repr(error)}

        if result["status"] == "failed":
            # Not logged, so the next run tries again.
            print(f"Failed to send to {customer['whatsapp_number']}: {result['error']}")
            counts["failed"] += 1
        else:
            counts["sent"] += 1

    return counts


def birthday_message(customer):
    cafe = format_cafe_name(customer["cafe_slug"])
    return f"Happy Birthday, {customer['name']}! Visit {cafe} today for a birthday treat on us."


def winback_message(customer):
    cafe = format_cafe_name(customer["cafe_slug"])
    return f"Hi {customer['name']}, we miss you at {cafe}! Show this message for a special offer on your next visit."


def run_reminders():
    """Send today's reminders and return a summary (counts only, no personal data)."""
    with run_lock:
        init_db()
        today = today_ist().isoformat()  # the date in India
        handled = set()  # each customer gets at most one reminder per day

        # The order here is the priority: birthday, then holiday, then win-back.
        birthday = send_reminders(
            get_birthdays_today(), "birthday", "birthday_treat", birthday_message,
            today, handled, since=today,
        )

        holiday_name, holiday = None, {"sent": 0, "skipped": 0, "failed": 0}
        if today in HOLIDAYS:
            holiday_name, promo = HOLIDAYS[today]
            holiday = send_reminders(
                get_all_opted_in_customers(),
                "holiday",
                "holiday_promo",
                # Name the cafe so customers know who the greeting is from.
                lambda customer: f"{format_cafe_name(customer['cafe_slug'])}: {promo}",
                today,
                handled,
                since=today,
            )

        winback = send_reminders(
            get_inactive_customers(days=INACTIVE_DAYS), "winback", "winback_offer",
            winback_message, today, handled,
        )

    return {
        "date": today,
        "mode": get_mode(),
        "holiday_name": holiday_name,
        "birthday": birthday,
        "holiday": holiday,
        "winback": winback,
    }


def main():
    summary = run_reminders()
    holiday_name = summary["holiday_name"] or "no holiday today"

    print(f"\n===== Reminder summary for {summary['date']} =====")
    print(f"Birthday reminders sent: {summary['birthday']['sent']}")
    print(f"Win-back reminders sent: {summary['winback']['sent']}")
    print(f"Holiday reminders sent:  {summary['holiday']['sent']} ({holiday_name})")
    failures = sum(summary[kind]["failed"] for kind in ("birthday", "holiday", "winback"))
    if failures:
        print(f"Failed (will retry on the next run): {failures}")


if __name__ == "__main__":
    main()
