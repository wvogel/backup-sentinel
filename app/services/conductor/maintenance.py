"""Maintenance windows of a cluster: a planned pause with a reason, one-time or weekly (pure: no I/O, no clock).

A window is a `conductor_maintenance` row (`Window.of`). Its occurrences are computed here, in the app's time
zone for the weekly ones:

- a one-time window starts at its stored UTC instant;
- a weekly window starts on its weekday (Monday = 0) at its local start time. A start in the hour skipped when
  the clocks go forward moves to the next valid local time (02:30 -> 03:00); a start in the hour repeated when
  they go back happens once, at its first occurrence;
- the duration is real elapsed time (a 2-hour window across the change is still 2 hours long);
- "extend" adds minutes to the occurrence that holds only (`extended_occurrence_start` / `extended_minutes` on
  the row): a weekly series keeps its duration next week;
- "end now" ends only the occurrence that holds (`ended_occurrence_start` / `ended_at` on the row): a weekly
  series continues next week; an ended or past one-time window is kept as history (`past`).

Overlapping windows of a cluster form one maintenance (`merged`, `active`): the union of the intervals, every
reason that holds.

While a cluster is in maintenance it starts no backup (hourly guests included) and none of its guests'
offsite pulls are started - the same gate as the cluster's pause (`planner._cluster_may_start`); what runs
finishes, nothing is aborted, prune/GC/verify go on, the emergency backup jobs keep being pushed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

KINDS = ("once", "weekly")
MIN_MINUTES = 15
MAX_MINUTES = 7 * 24 * 60
REASON_MAX = 200
PRESETS = (60, 120, 240, 480)  # the form's quick choices (1 h, 2 h, 4 h, 8 h)
EXTEND_STEPS = (30, 60, 120)  # "extend" while a window holds: by this many minutes per click
KEEP_PAST_DAYS = 90  # an over one-time window is deleted this long after its end
# How far the observer reads occurrences (the dry-run timeline looks 24 h back and 12 h ahead; a night began at
# most a day ago).
HORIZON_BACK = timedelta(days=2)
HORIZON_AHEAD = timedelta(days=2)


@dataclass(frozen=True, slots=True)
class Window:
    id: int
    cluster_id: int
    kind: str  # once | weekly
    start_at: datetime | None  # once: UTC
    weekday: int | None  # weekly: Monday = 0
    start_time: time | None  # weekly: local
    duration_minutes: int
    reason: str
    created_by: str = ""
    ended_occurrence_start: datetime | None = None
    ended_at: datetime | None = None
    ended_by: str = ""
    extended_occurrence_start: datetime | None = None
    extended_minutes: int = 0

    def extra_minutes(self, start: datetime) -> int:
        """The minutes the occurrence that began at `start` was extended by."""
        return self.extended_minutes if self.extended_occurrence_start == start else 0

    @classmethod
    def of(cls, row: Mapping[str, Any]) -> Window:
        return cls(
            id=int(row["id"]),
            cluster_id=int(row["cluster_id"]),
            kind=str(row["kind"]),
            start_at=row.get("start_at"),
            weekday=row.get("weekday"),
            start_time=row.get("start_time"),
            duration_minutes=int(row["duration_minutes"]),
            reason=str(row.get("reason") or ""),
            created_by=str(row.get("created_by") or ""),
            ended_occurrence_start=row.get("ended_occurrence_start"),
            ended_at=row.get("ended_at"),
            ended_by=str(row.get("ended_by") or ""),
            extended_occurrence_start=row.get("extended_occurrence_start"),
            extended_minutes=int(row.get("extended_minutes") or 0),
        )


@dataclass(frozen=True, slots=True)
class Occurrence:
    window_id: int
    start: datetime  # UTC
    end: datetime  # UTC (an occurrence ended early: when it was ended)
    reason: str
    planned_end: datetime  # the end without "end now" (an extension included)
    ended_early: bool = False
    extended_minutes: int = 0


@dataclass(frozen=True, slots=True)
class Span:
    """Overlapping occurrences as one maintenance (union)."""

    start: datetime
    end: datetime
    reasons: tuple[str, ...]

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)


def local_start(day: date, at: time, tz: ZoneInfo) -> datetime:
    """`at` on local `day` in UTC. Skipped (clocks forward): the next valid local time; repeated (clocks back):
    the first one."""
    naive = datetime.combine(day, at)
    for minutes in range(0, 24 * 60):
        candidate = naive + timedelta(minutes=minutes)
        aware = candidate.replace(tzinfo=tz, fold=0)
        instant = aware.astimezone(UTC)
        if instant.astimezone(tz).replace(tzinfo=None) == candidate:
            return instant
    raise AssertionError("unreachable: a day has a valid local time")


def _with_end(w: Window, start: datetime) -> Occurrence:
    extra = w.extra_minutes(start)
    planned = start + timedelta(minutes=w.duration_minutes + extra)
    ended = w.ended_occurrence_start == start and w.ended_at is not None and w.ended_at < planned
    end = max(start, w.ended_at) if ended and w.ended_at is not None else planned
    return Occurrence(w.id, start, end, w.reason, planned, ended, extra)


def occurrences(w: Window, since: datetime, until: datetime, tz: ZoneInfo) -> list[Occurrence]:
    """The window's occurrences that overlap [since, until), oldest first (an occurrence ended at its start has
    no length and is left out)."""
    found: list[Occurrence] = []
    if w.kind == "once":
        if w.start_at is not None:
            found.append(_with_end(w, w.start_at))
    elif w.kind == "weekly" and w.weekday is not None and w.start_time is not None:
        back = timedelta(minutes=w.duration_minutes + w.extended_minutes) + timedelta(days=8)
        day = (since - back).astimezone(tz).date()
        last = until.astimezone(tz).date() + timedelta(days=1)
        while day <= last:
            if day.weekday() == w.weekday:
                found.append(_with_end(w, local_start(day, w.start_time, tz)))
            day += timedelta(days=1)
    return [o for o in found if o.end > o.start and o.end > since and o.start < until]


def all_occurrences(windows: Iterable[Window], since: datetime, until: datetime, tz: ZoneInfo) -> list[Occurrence]:
    out = [o for w in windows for o in occurrences(w, since, until, tz)]
    return sorted(out, key=lambda o: (o.start, o.end, o.window_id))


def merged(occs: Iterable[Occurrence]) -> list[Span]:
    """Overlapping (or touching) occurrences as one span each: the union, with every reason once."""
    spans: list[Span] = []
    for o in sorted(occs, key=lambda o: (o.start, o.end)):
        if spans and o.start <= spans[-1].end:
            last = spans[-1]
            reasons = last.reasons if o.reason in last.reasons else (*last.reasons, o.reason)
            spans[-1] = Span(last.start, max(last.end, o.end), reasons)
        else:
            spans.append(Span(o.start, o.end, (o.reason,)))
    return spans


def active(spans: Iterable[Span], now: datetime) -> Span | None:
    """The maintenance that holds at `now` (start <= now < end), or None."""
    return next((s for s in spans if s.start <= now < s.end), None)


def holding(occs: Iterable[Occurrence], now: datetime) -> list[Occurrence]:
    """The occurrences that hold at `now` (what "end now" ends)."""
    return [o for o in occs if o.start <= now < o.end]


def extended_total(w: Window, occ: Occurrence, minutes: int) -> int:
    """The occurrence's extension after `minutes` more (raises `Invalid`: not a step, or longer than the
    maximum in all)."""
    if minutes not in EXTEND_STEPS:
        raise Invalid("maintenance.err_extend")
    total = occ.extended_minutes + minutes
    if w.duration_minutes + total > MAX_MINUTES:
        raise Invalid("maintenance.err_duration_range", min=MIN_MINUTES, max_days=MAX_MINUTES // 1440)
    return total


def next_occurrence(w: Window, now: datetime, tz: ZoneInfo) -> Occurrence | None:
    """The occurrence that holds now, else the next one; a one-time window that is over: its only one."""
    if w.kind == "once":
        occs = occurrences(w, datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC), tz)
        return occs[0] if occs else (_with_end(w, w.start_at) if w.start_at else None)
    occs = occurrences(w, now, now + timedelta(days=8) + timedelta(minutes=w.duration_minutes), tz)
    return occs[0] if occs else None


def past(w: Window, now: datetime) -> bool:
    """A one-time window that is over (its end passed, or it was ended): history."""
    if w.kind != "once" or w.start_at is None:
        return False
    return _with_end(w, w.start_at).end <= now


def during(spans: Iterable[Span], start: datetime, end: datetime) -> list[Span]:
    """The spans that overlap [start, end)."""
    return [s for s in spans if s.start < end and s.end > start]


def covers(spans: Iterable[Span], moment: datetime) -> bool:
    return any(s.start <= moment < s.end for s in spans)


# --- validation (the form) ---


class Invalid(ValueError):
    """A field of the form is wrong; the message is for the user (i18n key + params)."""

    def __init__(self, key: str, **params: Any) -> None:
        super().__init__(key)
        self.key = key
        self.params = params


def parse_reason(raw: str) -> str:
    reason = " ".join(str(raw or "").split())
    if not reason:
        raise Invalid("maintenance.err_reason_missing")
    if len(reason) > REASON_MAX:
        raise Invalid("maintenance.err_reason_long", max=REASON_MAX)
    return reason


def parse_duration(preset: str, hours: str, minutes: str) -> int:
    """Minutes from a preset ("60", "120", ...) or, with preset "custom" (or none), hours + minutes."""
    preset = str(preset or "").strip()
    if preset and preset != "custom":
        if not preset.isdigit():
            raise Invalid("maintenance.err_duration")
        total = int(preset)
    else:
        h, m = str(hours or "").strip() or "0", str(minutes or "").strip() or "0"
        if not (h.isdigit() and m.isdigit()):
            raise Invalid("maintenance.err_duration")
        total = int(h) * 60 + int(m)
    if not MIN_MINUTES <= total <= MAX_MINUTES:
        raise Invalid("maintenance.err_duration_range", min=MIN_MINUTES, max_days=MAX_MINUTES // 1440)
    return total


def parse_clock(raw: str) -> time:
    text = str(raw or "").strip()
    hours, sep, minutes = text.partition(":")
    if not (sep and hours.isdigit() and minutes.isdigit() and len(minutes) == 2 and 0 < len(hours) <= 2):
        raise Invalid("maintenance.err_time")
    h, m = int(hours), int(minutes)
    if h > 23 or m > 59:
        raise Invalid("maintenance.err_time")
    return time(h, m)


def parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(str(raw or "").strip())
    except ValueError as exc:
        raise Invalid("maintenance.err_date") from exc


def parse_weekday(raw: str) -> int:
    text = str(raw or "").strip()
    if not (text.isdigit() and 0 <= int(text) <= 6):
        raise Invalid("maintenance.err_weekday")
    return int(text)


def parse_form(form: Mapping[str, Any], tz: ZoneInfo, now: datetime) -> dict[str, Any]:
    """The row's fields from the form (raises `Invalid`). A one-time window is entered in local time; one that
    would be over already is refused."""
    kind = str(form.get("kind") or "").strip()
    if kind not in KINDS:
        raise Invalid("maintenance.err_kind")
    duration = parse_duration(
        str(form.get("preset") or ""), str(form.get("hours") or ""), str(form.get("minutes") or "")
    )
    reason = parse_reason(str(form.get("reason") or ""))
    fields: dict[str, Any] = {"kind": kind, "duration_minutes": duration, "reason": reason,
                              "start_at": None, "weekday": None, "start_time": None}  # fmt: skip
    if kind == "once":
        start = local_start(parse_date(str(form.get("date") or "")), parse_clock(str(form.get("time") or "")), tz)
        if start + timedelta(minutes=duration) <= now:
            raise Invalid("maintenance.err_in_past")
        fields["start_at"] = start
    else:
        fields["weekday"] = parse_weekday(str(form.get("weekday") or ""))
        fields["start_time"] = parse_clock(str(form.get("time") or ""))
    return fields


def describe(fields: Mapping[str, Any], tz: ZoneInfo) -> str:
    """The window in a few language-neutral words for the audit log and the report: "once · 2026-12-01 22:00 ·
    120 min" / "weekly_1 · 22:00 · 120 min" (the report translates each part)."""
    minutes = f"{fields['duration_minutes']} min"
    if fields["kind"] == "once" and fields.get("start_at") is not None:
        return f"once · {fields['start_at'].astimezone(tz):%Y-%m-%d %H:%M} · {minutes}"
    at = fields.get("start_time")
    return f"weekly_{fields.get('weekday')} · {at:%H:%M} · {minutes}" if at is not None else f"weekly · {minutes}"
