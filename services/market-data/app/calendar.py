"""Which trading session is the last one whose daily bar is final.

The rule works in the time zone of the exchange, so that it stays right across daylight saving
changes, which New York and Rome make on different dates. Weekends are skipped; holidays are not
listed: on a holiday the source simply has no bar, and the collection records the symbol as
checked for that day (see Symbol.checked_through).
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def last_closed_session(now: datetime, timezone: str, collect_after: time) -> date:
    local = now.astimezone(ZoneInfo(timezone))
    day = local.date()
    if local.weekday() >= 5 or local.time() < collect_after:
        day -= timedelta(days=1)  # today's session is not over (or there is none)
    while day.weekday() >= 5:  # Saturday, Sunday
        day -= timedelta(days=1)
    return day
