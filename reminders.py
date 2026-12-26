"""Daily reminders: birthdays, 14-day win-backs and holiday promos.

Run once a day (cron or Windows Task Scheduler):  python reminders.py

Running it again is safe. Each customer gets:
  - one birthday message per birthday,
  - one win-back message per absence (again only after they visit and lapse),
  - one holiday message per holiday.
Messages follow WHATSAPP_MODE in .env: "mock" prints, "live" really sends.
"""

from database import (
    get_all_opted_in_customers,
    get_birthdays_today,
    get_inactive_customers,
    init_db,
    log_reminder,
    today_ist,
    was_reminder_sent,
)
from main import format_cafe_name
from whatsapp import get_mode, send_whatsapp_message

INACTIVE_DAYS = 14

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


def send_reminders(customers, kind, template_name, build_message, since=None):
    """Message each customer not yet reminded. Returns (sent, failed) counts.

    `since` is the date from which an earlier reminder counts as a repeat.
    If it is None, the customer's last visit is used.
    """
    mode = "sent" if get_mode() == "live" else "mocked"
    sent = failed = 0

    for customer in customers:
        cutoff = since or customer["last_visit"]
        if was_reminder_sent(customer["id"], kind, mode, cutoff):
            continue

        result = send_whatsapp_message(
            customer["whatsapp_number"], template_name, build_message(customer)
        )
        if result["status"] == "failed":
            # Not logged, so the next run tries again.
            print(f"Failed to send to {result['to']}: {result['error']}")
            failed += 1
        else:
            log_reminder(customer["id"], kind, result["status"])
            sent += 1

    return sent, failed


def birthday_message(customer):
    cafe = format_cafe_name(customer["cafe_slug"])
    return f"Happy Birthday, {customer['name']}! Visit {cafe} today for a birthday treat on us."


def winback_message(customer):
    cafe = format_cafe_name(customer["cafe_slug"])
    return f"Hi {customer['name']}, we miss you at {cafe}! Show this message for a special offer on your next visit."


def main():
    init_db()
    today = today_ist().isoformat()  # the date in India

    birthdays, birthday_failures = send_reminders(
        get_birthdays_today(), "birthday", "birthday_treat", birthday_message, since=today
    )
    winbacks, winback_failures = send_reminders(
        get_inactive_customers(days=INACTIVE_DAYS), "winback", "winback_offer", winback_message
    )

    holiday_name, holidays, holiday_failures = None, 0, 0
    if today in HOLIDAYS:
        holiday_name, promo = HOLIDAYS[today]
        holidays, holiday_failures = send_reminders(
            get_all_opted_in_customers(),
            "holiday",
            "holiday_promo",
            # Name the cafe so customers know who the greeting is from.
            lambda customer: f"{format_cafe_name(customer['cafe_slug'])}: {promo}",
            since=today,
        )

    print(f"\n===== Reminder summary for {today} =====")
    print(f"Birthday reminders sent: {birthdays}")
    print(f"Win-back reminders sent: {winbacks}")
    print(f"Holiday reminders sent:  {holidays} ({holiday_name or 'no holiday today'})")
    failures = birthday_failures + winback_failures + holiday_failures
    if failures:
        print(f"Failed (will retry on the next run): {failures}")


if __name__ == "__main__":
    main()
