"""Session and expiry helpers. Exchange holidays are NOT modelled (TODO: load NSE holiday list)."""
from __future__ import annotations

import calendar
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
SESSION_OPEN = time(9, 15)
SESSION_CLOSE = time(15, 30)
BARS_PER_SESSION = 75          # 5m candles 09:15 .. 15:25 (start times)


def parse_hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def is_weekday(d: date) -> bool:
    return d.weekday() < 5


def prev_weekday(d: date) -> date:
    d -= timedelta(days=1)
    while not is_weekday(d):
        d -= timedelta(days=1)
    return d


def next_weekday(d: date) -> date:
    d += timedelta(days=1)
    while not is_weekday(d):
        d += timedelta(days=1)
    return d


def last_tuesday(year: int, month: int) -> date:
    last = calendar.monthrange(year, month)[1]
    d = date(year, month, last)
    while d.weekday() != 1:
        d -= timedelta(days=1)
    return d


def monthly_expiries(d: date, n: int = 2) -> list[date]:
    """Stock options: monthly expiry on the last Tuesday (holiday shift not modelled)."""
    out, y, m = [], d.year, d.month
    while len(out) < n:
        e = last_tuesday(y, m)
        if e >= d:
            out.append(e)
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def weekly_expiry(d: date) -> date:
    """Nifty weekly options expire on Tuesday (verify against NSE contract specifications)."""
    return d + timedelta(days=(1 - d.weekday()) % 7)


def session_bar_starts(d: date) -> list[datetime]:
    start = datetime.combine(d, SESSION_OPEN, tzinfo=IST)
    return [start + timedelta(minutes=5 * k) for k in range(BARS_PER_SESSION)]
