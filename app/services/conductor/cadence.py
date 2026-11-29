"""The cadence "every N hours within a daily window" (stage 3, D1; pure: no DB, no network).

A guest of cadence `hourly` is backed up at the slots `start + k·N h` (k >= 0) while they lie before the window's
end - local wall-clock times in the cluster's time zone, so 07:00 stays 07:00 across a DST change. The window is
the cluster's (`conductor_cluster.hourly_start/hourly_end`, else the built-in 07:00-19:00), start < end (no wrap).

Missed slots coalesce: what counts at `now` is the LATEST slot at or before it (`hourly_slot`); a slot that passed
without a backup is not caught up later - the next slot counts. Outside the window there is no slot at all.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def _time(value: str | time) -> time:
    if isinstance(value, time):
        return value
    hours, minutes = str(value).split(":")[:2]
    return time(int(hours), int(minutes))


def _local(day: date, at: time, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, at).replace(tzinfo=tz).astimezone(UTC)


def window(day: date, tz: ZoneInfo, start: str | time, end: str | time) -> tuple[datetime, datetime]:
    """The window of local `day` as (start, end) in UTC; the end is exclusive."""
    return _local(day, _time(start), tz), _local(day, _time(end), tz)


def slots(day: date, tz: ZoneInfo, every_h: int, start: str | time, end: str | time) -> list[datetime]:
    """The slots of local `day` in UTC: start, start + N h, ... while before the end (wall-clock steps)."""
    first = datetime.combine(day, _time(start))
    last = datetime.combine(day, _time(end))
    out = []
    wall = first
    while wall < last:
        out.append(wall.replace(tzinfo=tz).astimezone(UTC))
        wall += timedelta(hours=max(int(every_h), 1))
    return out


def hourly_slot(now: datetime, tz: ZoneInfo, every_h: int, start: str | time, end: str | time) -> datetime | None:
    """The latest slot at or before `now` while `now` lies in today's window, else None."""
    day = now.astimezone(tz).date()
    begin, finish = window(day, tz, start, end)
    if not begin <= now < finish:
        return None
    return max((s for s in slots(day, tz, every_h, start, end) if s <= now), default=None)
