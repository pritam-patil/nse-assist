"""NSE trading holidays for calendars 2026 and 2027 — a committed constant.

Source, capital-market ("CM") segment:

    2026  https://www.nseindia.com/api/holiday-master?type=trading
    2027  circular NSE/CMTR/78111 of 2026-12-22 (the API still served only 2026)
          https://nsearchives.nseindia.com/content/circulars/CMTR78111.pdf

Committed rather than fetched at runtime for the same reason as the universe: the
ingest stage decides "was there a session on this date?" and that answer must not
change because an API was briefly unreachable. A wrong "no session" silently skips
a day of bars; a wrong "session" makes ingest chase a file that will never exist.

NSE publishes the next year's calendar in December. Add the new year and keep the
old one: early-January runs still ask about December sessions. `assert_covers()`
raises for any date outside the covered years rather than defaulting to "open" —
an uncovered year would otherwise turn every holiday into a phantom
trading day, which is exactly the failure this module exists to prevent.

Dates that fall on a weekend are kept as published; they are redundant against the
weekday check but make the list diffable against NSE's page.
"""

from datetime import date

FIRST_YEAR = 2026
LAST_YEAR = 2027

# The span this file can answer for. Callers that walk a date range clamp to it
# rather than tripping assert_covers() — a 4-year backfill is legitimate, it just
# cannot use this calendar for the part that falls outside.
COVERAGE_START = date(FIRST_YEAR, 1, 1)
COVERAGE_END = date(LAST_YEAR, 12, 31)


def covers(day):
    return COVERAGE_START <= day <= COVERAGE_END

# (ISO date, NSE's own description) — kept as published so a diff against the
# source page is a straight comparison.
TRADING_HOLIDAYS = (
    ("2026-01-15", "Municipal Corporation Election - Maharashtra"),
    ("2026-01-26", "Republic Day"),
    ("2026-02-15", "Mahashivratri"),
    ("2026-03-03", "Holi"),
    ("2026-03-21", "Id-Ul-Fitr (Ramadan Eid)"),
    ("2026-03-26", "Shri Ram Navami"),
    ("2026-03-31", "Shri Mahavir Jayanti"),
    ("2026-04-03", "Good Friday"),
    ("2026-04-14", "Dr. Baba Saheb Ambedkar Jayanti"),
    ("2026-05-01", "Maharashtra Day"),
    ("2026-05-28", "Bakri Id"),
    ("2026-06-26", "Muharram"),
    ("2026-08-15", "Independence Day"),
    ("2026-09-14", "Ganesh Chaturthi"),
    ("2026-10-02", "Mahatma Gandhi Jayanti"),
    ("2026-10-20", "Dussehra"),
    ("2026-11-08", "Diwali Laxmi Pujan"),
    ("2026-11-10", "Diwali-Balipratipada"),
    ("2026-11-24", "Prakash Gurpurb Sri Guru Nanak Dev"),
    ("2026-12-25", "Christmas"),
    ("2027-01-26", "Republic Day"),
    ("2027-03-06", "Mahashivratri"),
    ("2027-03-10", "Id-Ul-Fitr (Ramadan Eid)"),
    ("2027-03-22", "Holi"),
    ("2027-03-26", "Good Friday"),
    ("2027-04-14", "Dr. Baba Saheb Ambedkar Jayanti"),
    ("2027-04-15", "Shri Ram Navami"),
    ("2027-04-19", "Shri Mahavir Jayanti"),
    ("2027-05-01", "Maharashtra Day"),
    ("2027-05-17", "Bakri Id"),
    ("2027-06-16", "Muharram"),
    ("2027-08-15", "Independence Day"),
    ("2027-09-04", "Ganesh Chaturthi"),
    ("2027-10-02", "Mahatma Gandhi Jayanti"),
    ("2027-10-09", "Dussehra"),
    ("2027-10-29", "Diwali Laxmi Pujan"),
    ("2027-10-30", "Diwali-Balipratipada"),
    ("2027-11-14", "Prakash Gurpurb Sri Guru Nanak Dev"),
    ("2027-12-25", "Christmas"),
)

HOLIDAY_DATES = frozenset(day for day, _ in TRADING_HOLIDAYS)
HOLIDAY_NAMES = dict(TRADING_HOLIDAYS)

# Weekend dates NSE traded anyway. "Closed on Saturday and Sunday" is right about
# fifty times a year and wrong the rest, and the wrongness is silent: ingest never
# asks for the file, so the session does not fail, it simply never exists.
#
# Verified by probing every 2026 weekend against the archive rather than recalled —
# 2026-02-01 is the only one so far, and NSE served 2,411 equity bars for it. The
# equivalent 2025 session (Saturday 2025-02-01) is visible in the stored bars.
#
# Two kinds recur and are worth watching for:
#   Budget day     1 February, a full session whenever it lands on a weekend
#   Muhurat        a short ceremonial session on Diwali, itself a listed holiday.
#                  shortcut: treated as closed, so 2026-11-08 (NSE served a file)
#                  and Friday 2027-10-29 are skipped; to ingest them, let a special
#                  session override a holiday in is_trading_day() and the checks.
# A date only belongs here once the archive actually serves a bhavcopy for it.
SPECIAL_SESSIONS = (
    ("2026-02-01", "Union Budget session (Sunday)"),
)

SPECIAL_SESSION_DATES = frozenset(day for day, _ in SPECIAL_SESSIONS)
SPECIAL_SESSION_NAMES = dict(SPECIAL_SESSIONS)

def assert_covers(day):
    """Raise if `day` is outside the years this file describes.

    Deliberately loud. Silently answering "not a holiday" for 2028 would make every
    2028 holiday look like a session with a missing bhavcopy, and ingest would retry
    a file that is never going to exist.
    """
    if not covers(day):
        raise RuntimeError(
            f"{day} is outside {FIRST_YEAR}-{LAST_YEAR}: src/holidays_2026.py needs the "
            f"calendar NSE publishes for {day.year} "
            f"(https://www.nseindia.com/api/holiday-master?type=trading)"
        )


def is_holiday(day):
    assert_covers(day)
    return day.isoformat() in HOLIDAY_DATES


def is_trading_day(day):
    """True when NSE's cash market holds a session on `day`.

    A published holiday always wins over the weekend exception: a special session
    is announced *because* the date would otherwise be closed, so the two lists
    never legitimately overlap and assert_consistent() rejects it if they do.
    """
    assert_covers(day)
    iso = day.isoformat()
    if iso in HOLIDAY_DATES:
        return False
    if iso in SPECIAL_SESSION_DATES:
        return True
    return day.weekday() < 5


def describe(day):
    """Why `day` is not a session, or None when it is one."""
    iso = day.isoformat()
    name = HOLIDAY_NAMES.get(iso)
    if name:
        return f"holiday: {name}"
    if iso in SPECIAL_SESSION_DATES:
        return None  # a session, despite the weekend
    if day.weekday() >= 5:
        return "weekend"
    return None


def trading_days_between(start, end):
    """Every session from `start` to `end` inclusive, oldest first."""
    from datetime import timedelta

    days, current = [], start
    while current <= end:
        if is_trading_day(current):
            days.append(current)
        current += timedelta(days=1)
    return days


# How much notice you get before this file stops working. NSE publishes the next
# year's calendar in December, so 60 days puts the first warning in early November
# — after publication, and with two months to act.
EXPIRY_WARNING_DAYS = 60


def days_until_expiry(today=None):
    """Calendar days until this file can no longer answer a question."""
    return (COVERAGE_END - (today or date.today())).days


def expiry_warning(today=None):
    """A sentence when the calendar is close to running out, else None.

    THIS FILE HAS A HARD STOP AND IT IS SILENT UNTIL THE DAY IT ARRIVES.

    assert_covers() raises for any date outside its years — correctly, since
    guessing "not a holiday" for next year would make every holiday look like a
    session with a missing bhavcopy. But the consequence is that on the first
    trading day of the following year every scheduled run fails, alerts, and keeps
    failing until someone extends this file. Nothing before that day says a word.

    A known outage with a known date should be a countdown, not a surprise.
    """
    remaining = days_until_expiry(today)
    if remaining > EXPIRY_WARNING_DAYS:
        return None
    if remaining < 0:
        return (f"calendar EXPIRED {abs(remaining)} day(s) ago — every run is failing "
                f"until src/holidays_2026.py is extended to {LAST_YEAR + 1}")
    return (f"calendar expires in {remaining} day(s) ({COVERAGE_END}) — add NSE's "
            f"{LAST_YEAR + 1} calendar to src/holidays_2026.py before then, or "
            f"every scheduled run from {LAST_YEAR + 1}-01-01 fails")


def assert_consistent():
    """Guards the edits that quietly break a calendar: a duplicate date, a date from
    an uncovered year, or an unparseable one. Called by the doctor stage."""
    seen = [day for day, _ in TRADING_HOLIDAYS]
    duplicates = sorted({d for d in seen if seen.count(d) > 1})
    if duplicates:
        raise RuntimeError(f"duplicate holidays: {', '.join(duplicates)}")
    for day in seen:
        parsed = date.fromisoformat(day)
        if not covers(parsed):
            raise RuntimeError(f"{day} is not in {FIRST_YEAR}-{LAST_YEAR}")
    weekday_holidays = sum(1 for d in seen if date.fromisoformat(d).weekday() < 5)

    # A date cannot be both closed and open. If NSE ever publishes that, the
    # contradiction should stop a run rather than be silently resolved by ordering.
    both = sorted(SPECIAL_SESSION_DATES & HOLIDAY_DATES)
    if both:
        raise RuntimeError(f"date(s) listed as both holiday and special session: {', '.join(both)}")
    for day in SPECIAL_SESSION_DATES:
        parsed = date.fromisoformat(day)
        if not covers(parsed):
            raise RuntimeError(f"special session {day} is not in {FIRST_YEAR}-{LAST_YEAR}")
        if parsed.weekday() < 5:
            raise RuntimeError(f"special session {day} is a weekday — it needs no exception")

    return (f"{len(seen)} holidays in {FIRST_YEAR}-{LAST_YEAR}, {weekday_holidays} on weekdays, "
            f"{len(SPECIAL_SESSIONS)} weekend session(s)")
