"""NSE capital-market trading holidays the BreakingTrade poller must not poll on.

On a holiday the vendor keeps serving the previous session's table, so a poll stores the last
session's numbers under the holiday's date (the 2026-12-29 audit found such rows on 2026-09-14,
10-02, 10-20, 11-10 and 11-24). The poller therefore asks is_trading_day() before it polls,
signs in, stores a row, writes a raw reply or sends an alert.

WHY A CHECKED-IN LIST. The repo has two NSE calendars: OpenAlgo's own market_holidays table in
db/openalgo.db (seeded by database/market_calendar_db.py) and
signal_engine/research/reference/nse_calendar.yaml. On 2026-12-29 both covered 2026 and neither
covered 2027. This list carries both years, so the poller needs no database read; the 2026
dates are checked against nse_calendar.yaml by test_breakingtrade_nse_holidays.py.

Sources:
  2026  NSE circular for calendar year 2026, as carried by nse_calendar.yaml and OpenAlgo's
        shipped 2026 seed: 16 weekday holidays (the seed's 17th entry, the 2026-11-08 Muhurat
        session, is a Sunday).
  2027  NSE circular NSE/CMTR/78111 (Circular Ref. No 173/2026) dated 2026-12-22, "Trading
        holidays for the calendar year 2027", capital market segment: 10 weekday holidays.
        2027-10-29 (Diwali Laxmi Pujan) is listed as a holiday; Muhurat trading is held that day
        at timings to be notified later, which is an evening session, not a morning one, so the
        poller does not run. The nine 2027 holidays that fall on a Saturday or Sunday are not
        listed (weekends are excluded anyway).

A year that is not covered (2028 on) falls back to the weekday rule; extend this list when NSE
publishes the next circular (usually in December).
"""

from __future__ import annotations

from datetime import date, datetime

#: Weekday NSE capital-market trading holidays, date -> name as the circular gives it.
NSE_HOLIDAYS: dict = {
    # 2026
    date(2026, 1, 15): "Municipal Corporation Election - Maharashtra",
    date(2026, 1, 26): "Republic Day",
    date(2026, 3, 3): "Holi",
    date(2026, 3, 26): "Shri Ram Navami",
    date(2026, 3, 31): "Shri Mahavir Jayanti",
    date(2026, 4, 3): "Good Friday",
    date(2026, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
    date(2026, 5, 1): "Maharashtra Day",
    date(2026, 5, 28): "Bakri Id",
    date(2026, 6, 26): "Muharram",
    date(2026, 9, 14): "Ganesh Chaturthi",
    date(2026, 10, 2): "Mahatma Gandhi Jayanti",
    date(2026, 10, 20): "Dussehra",
    date(2026, 11, 10): "Diwali Balipratipada",
    date(2026, 11, 24): "Prakash Gurpurb Sri Guru Nanak Dev",
    date(2026, 12, 25): "Christmas",
    # 2027 (NSE/CMTR/78111, 2026-12-22)
    date(2027, 1, 26): "Republic Day",
    date(2027, 3, 10): "Id-Ul-Fitr (Ramadan Eid)",
    date(2027, 3, 22): "Holi",
    date(2027, 3, 26): "Good Friday",
    date(2027, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
    date(2027, 4, 15): "Shri Ram Navami",
    date(2027, 4, 19): "Shri Mahavir Jayanti",
    date(2027, 5, 17): "Bakri Id",
    date(2027, 6, 16): "Muharram",
    date(2027, 10, 29): "Diwali Laxmi Pujan (Muhurat trading only)",
}

#: Years whose full NSE holiday circular is in NSE_HOLIDAYS.
COVERED_YEARS = frozenset({2026, 2027})


def _as_date(day) -> date:
    return day.date() if isinstance(day, datetime) else day


def covers(year: int) -> bool:
    """True when the list holds that year's NSE circular."""
    return year in COVERED_YEARS


def holiday_name(day) -> str | None:
    """The NSE holiday name for `day` (a date or datetime), or None."""
    return NSE_HOLIDAYS.get(_as_date(day))


def is_trading_day(day) -> bool:
    """A weekday that is not a listed NSE holiday."""
    day = _as_date(day)
    return day.weekday() < 5 and day not in NSE_HOLIDAYS


def describe(day) -> str:
    """Why `day` is not a trading day, for a log line (ASCII)."""
    day = _as_date(day)
    if day.weekday() >= 5:
        return f"{day:%Y-%m-%d} is a {day:%A}"
    name = holiday_name(day)
    if name:
        return f"{day:%Y-%m-%d} is an NSE holiday ({name})"
    return f"{day:%Y-%m-%d} is a trading day"
