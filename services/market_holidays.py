"""US holidays on which gold, indices and oil close early or do not open at all (New York dates).

Measured on the broker: Thu 26 Nov 2026 closed 13:00 (indices) / 14:30 (metals, oil) and reopened 18:00; Thu 24 Dec 2026
closed 13:15 / 13:45 and stayed shut until Sun 27 Dec 18:00. The rest of the list is the CME / Globex holiday calendar.
EURUSD keeps its normal hours on most of these days. No network, no broker access: dates only."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from functools import lru_cache

EARLY_CLOSE_MINUTE = 13 * 60          # the first market (indices) stops at 13:00 New York
EARLY_WEEKEND_MINUTE = 12 * 60 + 30   # the weekend rule acts 30 min before that, as on a normal Friday


def _easter(year: int) -> date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def _nth(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _observed(day: date) -> date:
    return day - timedelta(days=1) if day.weekday() == 5 else day + timedelta(days=1) if day.weekday() == 6 else day


@lru_cache(maxsize=16)
def _year(year: int) -> tuple[frozenset[date], frozenset[date]]:
    """(days without a session, days that close early)."""
    new_year = date(year, 1, 1)
    # New Year's Day on a Saturday is not moved to the Friday (31 Dec trades normally); Christmas is.
    closed = {_easter(year) - timedelta(days=2), _observed(date(year, 12, 25))}
    if new_year.weekday() != 5:
        closed.add(_observed(new_year))
    thanksgiving = _nth(year, 11, 3, 4)
    may31 = date(year, 5, 31)
    early = {
        _nth(year, 1, 0, 3), _nth(year, 2, 0, 3), may31 - timedelta(days=may31.weekday()),
        _observed(date(year, 6, 19)), _observed(date(year, 7, 4)), _nth(year, 9, 0, 1),
        thanksgiving, thanksgiving + timedelta(days=1), date(year, 12, 24),
    }
    if date(year, 7, 4).weekday() in (1, 2, 3, 4):
        early.add(date(year, 7, 3))
    return frozenset(closed), frozenset(day for day in early if day.weekday() < 5 and day not in closed)


def is_closed_day(day: date) -> bool:
    return day in _year(day.year)[0]


def is_early_close(day: date) -> bool:
    return day in _year(day.year)[1]


def holiday_break(ny: datetime) -> bool:
    """True in the hours a holiday adds to the normal closed hours of gold (``ny`` = New York time)."""
    minute = ny.hour * 60 + ny.minute
    if minute >= 18 * 60:                       # the evening belongs to the next day's session
        return is_closed_day(ny.date() + timedelta(days=1))
    return is_closed_day(ny.date()) or (is_early_close(ny.date()) and minute >= EARLY_CLOSE_MINUTE)


def weekend_start(ny: datetime, normal_minute: int) -> tuple[date, int]:
    """(day, minute) at which the last session before this week's weekend is about to end, New York time.

    Normally Friday at ``normal_minute``. A Friday holiday moves it to the day before (24 Dec 2026, 31 Dec 2026)
    and an early close moves it to 12:30."""
    day = ny.date() + timedelta(days=4 - ny.weekday())
    while is_closed_day(day):
        day -= timedelta(days=1)
    return day, min(normal_minute, EARLY_WEEKEND_MINUTE) if is_early_close(day) else normal_minute
