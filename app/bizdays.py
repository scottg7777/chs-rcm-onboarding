"""Business-day math (Mon-Fri, skipping US federal holidays 2026-2028)."""
from __future__ import annotations

import datetime as dt

HOLIDAYS = {dt.date.fromisoformat(d) for d in [
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07",
    "2026-10-12", "2026-11-11", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06",
    "2027-10-11", "2027-11-11", "2027-11-25", "2027-12-24", "2027-12-31",
    "2028-01-17", "2028-02-21", "2028-05-29", "2028-06-19", "2028-07-04", "2028-09-04", "2028-10-09",
    "2028-11-10", "2028-11-23", "2028-12-25",
]}


def is_bd(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in HOLIDAYS


def roll(d: dt.date) -> dt.date:
    """Same day if a business day, otherwise the next business day."""
    while not is_bd(d):
        d += dt.timedelta(days=1)
    return d


def add_bd(d: dt.date, n: int) -> dt.date:
    d = roll(d)
    while n > 0:
        d += dt.timedelta(days=1)
        if is_bd(d):
            n -= 1
    return d


def bd_between(a: dt.date, b: dt.date) -> int:
    """Business days after a, up to and including b (0 if b <= a)."""
    n, d = 0, a
    while d < b:
        d += dt.timedelta(days=1)
        if is_bd(d):
            n += 1
    return n
