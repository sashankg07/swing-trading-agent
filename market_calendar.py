"""
US stock market (NYSE) trading-day helpers.

Used to validate position open dates: weekends and exchange holidays are
snapped to the previous session that had a regular US equity close.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

_HOLIDAY_CACHE: dict[int, set[date]] = {}


def _nth_weekday(year: int, month: int, n: int, weekday: int) -> date:
    """nth weekday in month (weekday: Mon=0 .. Sun=6)."""
    d = date(year, month, 1)
    while d.weekday() != weekday:
        d += timedelta(days=1)
    d += timedelta(weeks=n - 1)
    return d


def _last_weekday_in_month(year: int, month: int, weekday: int) -> date:
    if month == 12:
        d = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        d = date(year, month + 1, 1) - timedelta(days=1)
    while d.weekday() != weekday:
        d -= timedelta(days=1)
    return d


def _observe_fixed(holiday: date) -> date:
    """NYSE observed date when a fixed holiday falls on a weekend."""
    if holiday.weekday() == 5:
        return holiday - timedelta(days=1)
    if holiday.weekday() == 6:
        return holiday + timedelta(days=1)
    return holiday


def _easter_sunday(year: int) -> date:
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def nyse_holidays(year: int) -> set[date]:
    """Full-day NYSE closures for a calendar year."""
    if year in _HOLIDAY_CACHE:
        return _HOLIDAY_CACHE[year]

    hol: set[date] = set()
    hol.add(_observe_fixed(date(year, 1, 1)))
    hol.add(_nth_weekday(year, 1, 3, 0))   # MLK
    hol.add(_nth_weekday(year, 2, 3, 0))   # Presidents
    hol.add(_easter_sunday(year) - timedelta(days=2))  # Good Friday
    hol.add(_last_weekday_in_month(year, 5, 0))       # Memorial
    if year >= 2022:
        hol.add(_observe_fixed(date(year, 6, 19)))    # Juneteenth
    hol.add(_observe_fixed(date(year, 7, 4)))         # Independence
    hol.add(_nth_weekday(year, 9, 1, 0))   # Labor
    hol.add(_nth_weekday(year, 11, 4, 3))  # Thanksgiving
    hol.add(_observe_fixed(date(year, 12, 25)))       # Christmas

    _HOLIDAY_CACHE[year] = hol
    return hol


def is_us_market_open_day(d: date) -> bool:
    """True when NYSE has a regular full equity session on this calendar date."""
    if d.weekday() >= 5:
        return False
    return d not in nyse_holidays(d.year)


def normalize_market_open_date(d: date) -> date:
    """
    Snap a calendar date to the previous US market session if it is not
    a trading day (weekend or holiday).
    """
    while not is_us_market_open_day(d):
        d -= timedelta(days=1)
    return d


def previous_market_open_date(reference: date | None = None) -> date:
    """Last NYSE session strictly before reference (default: today)."""
    ref = reference or date.today()
    return normalize_market_open_date(ref - timedelta(days=1))


def normalize_iso(iso: str | None) -> str | None:
    if not iso:
        return None
    try:
        d = datetime.strptime(str(iso)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return normalize_market_open_date(d).strftime("%Y-%m-%d")


def previous_market_open_iso(reference: date | None = None) -> str:
    return previous_market_open_date(reference).strftime("%Y-%m-%d")


def normalize_opened_fmt(opened_fmt: str | None) -> str | None:
    """MM/DD/YYYY → validated MM/DD/YYYY on a trading day."""
    if not opened_fmt or opened_fmt == "N/A":
        return None
    try:
        d = datetime.strptime(str(opened_fmt).strip()[:10], "%m/%d/%Y").date()
    except ValueError:
        return None
    fixed = normalize_market_open_date(d)
    return fixed.strftime("%m/%d/%Y")
