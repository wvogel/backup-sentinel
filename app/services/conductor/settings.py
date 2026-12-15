"""What the operator wants, resolved per guest (pure: no DB, no network).

The settings live per cluster, node, guest, datastore, namespace, offsite
route and PBS (app.db_conductor) and as defaults of the whole app
(app.services.conductor.app_defaults). `resolve_guest` turns them into a plan;
the `resolve_*` functions below walk the chain of inheritance

    guest -> namespace -> PBS -> app -> built-in constant

(or the part of it that applies to a value) over rows that are already loaded
and answer with the value AND where it came from, so the page, the dialogs
and the observer cannot disagree. The built-in constants live here and
nowhere else. `in_window` answers whether a time lies in a transfer window.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.services.conductor import validate

Retention = dict[str, int]  # {"keep-daily": 30, "keep-monthly": 6}

# --- The built-in constants: the last link of every chain --------------------
DAILY_DEFAULT: Retention = {"keep-daily": 30, "keep-monthly": 6}
WEEKLY_DEFAULT: Retention = {"keep-weekly": 5, "keep-monthly": 6}
OFFSITE_DEFAULT: Retention = {"keep-last": 4}
# Friday evening until Monday morning, and the nights Monday to Thursday.
DEFAULT_WINDOWS: list[dict] = [{"from": [4, "18:00"], "to": [0, "07:00"]}] + [
    {"from": [d, "18:30"], "to": [(d + 1) % 7, "07:00"]} for d in range(4)
]

DEFAULT_CYCLE: list = [4, "18:00"]  # the weekly sync cycle starts Friday evening
GC_INTERVAL_DAYS = 7
# The mark in the comment of every job and schedule Backup Sentinel itself owns; one without it is foreign.
MARK = "backup-sentinel"
# A GC is "due" from the last one the task history shows; the history holds HISTORY_DAYS, so a longer
# interval could never be satisfied from it (GC would be always due). One constant for the observer and the sync.
HISTORY_DAYS = 35
GC_INTERVAL_MAX_DAYS = 30
VERIFY_RECHECK_DAYS = 30
VERIFY_EVERY_DAYS = 5  # a group is verified again this many days after its last verification here
START_TIME = "18:30"  # the backup day starts
NIGHT_END = "07:00"  # the night ends, the working day starts
WEEKLY_DAY = 4  # Friday
PULLS_PER_DIRECTION = 1
# Per link (one source PBS -> one target PBS), set at the target PBS: at most this many pulls at once, beside the
# limit per PBS. The built-in is the largest value: no limit of its own.
PULLS_PER_LINK = 8
LINE_MBIT = 600  # a PBS's line, up and down alike: what a first pull's estimate divides its size by
LINE_MBIT_MAX = 100_000
# The daytime window of the hourly cadence (per cluster; stage 3, D1) and N when a guest has none stored.
HOURLY_START = "07:00"
HOURLY_END = "19:00"
HOURLY_EVERY = 1

_WEEK_MINUTES = 7 * 24 * 60

# Where a value comes from, nearest level first.
# `namespace` is the datastore / namespace level; `own` is the cluster or route a value is asked for.
GUEST, NAMESPACE, OWN, PBS, APP, BUILTIN = "guest", "namespace", "own", "pbs", "app", "builtin"
SOURCES = (GUEST, NAMESPACE, OWN, PBS, APP, BUILTIN)
APP_PREFIX = "conductor."  # the keys of the app defaults in the app settings store


@dataclass(frozen=True)
class GuestPlan:
    backup: bool
    storage: str | None
    cadence: str  # "daily" | "weekly" | "hourly"
    route_id: int | None
    fleecing: str  # "" = off
    retention_override: Retention | None
    problem: str | None  # "no_default_target" | "unknown_storage" | None
    # Stage 3 (D1/D2): N of "every N hours" (None unless hourly) and whether the hourly guest keeps its nightly
    # (daily) backup as well.
    hourly_every: int | None = None
    hourly_nightly: bool = True
    # The guest's own retention of its offsite copy (None: the offsite retention of the route's target).
    retention_offsite_override: Retention | None = None


def _get(row: Mapping | None, key: str, default=None):
    if not row:
        return default
    value = row.get(key)
    return default if value is None else value


def resolve_guest(
    vm: Mapping, policy: Mapping | None, cluster: Mapping, node: Mapping | None, storages: set[str]
) -> GuestPlan:
    mode = _get(policy, "c_backup", "default")
    cadence = _get(policy, "c_cadence", "daily")
    offsite = _get(policy, "c_offsite", "default")
    if offsite == "route":
        route_id = _get(policy, "c_route_id")
    elif offsite == "none":
        route_id = None
    else:
        route_id = cluster.get("default_offsite_route")
    if policy and policy.get("c_fleecing") is not None:
        fleecing = policy["c_fleecing"]
    elif node and node.get("fleecing") is not None:
        fleecing = node["fleecing"]
    else:
        fleecing = cluster.get("default_fleecing") or ""
    override = _get(policy, "c_retention")
    every = int(_get(policy, "c_hourly_every", HOURLY_EVERY)) if cadence == "hourly" else None
    nightly = bool(_get(policy, "c_hourly_nightly", True))

    def plan(backup: bool, storage: str | None, problem: str | None = None) -> GuestPlan:
        return GuestPlan(
            backup, storage, cadence, route_id, fleecing, override, problem, every, nightly,
            _get(policy, "c_retention_offsite") if route_id else None,
        )  # fmt: skip

    if mode == "none" or (mode == "default" and vm.get("is_template")):
        return plan(False, None)
    if mode == "storage":
        storage = _get(policy, "c_storage")
        if storage is None:
            return plan(True, None, "no_default_target")
        return plan(True, storage, None if storage in storages else "unknown_storage")
    storage = cluster.get("default_storage") or None
    return plan(True, storage, None if storage else "no_default_target")


@dataclass(frozen=True)
class Resolved:
    """A value and the level it comes from (one of SOURCES)."""

    value: Any
    source: str


BUILTINS: dict[str, Any] = {
    "retention_daily": DAILY_DEFAULT,
    "retention_weekly": WEEKLY_DEFAULT,
    "retention_offsite": OFFSITE_DEFAULT,
    "gc_interval_days": GC_INTERVAL_DAYS,
    "verify_recheck_days": VERIFY_RECHECK_DAYS,
    "verify_every_days": VERIFY_EVERY_DAYS,
    "start_time": START_TIME,
    "night_end": NIGHT_END,
    "weekly_day": WEEKLY_DAY,
    "windows": DEFAULT_WINDOWS,
    "cycle_start": DEFAULT_CYCLE,
    "pulls_per_direction": PULLS_PER_DIRECTION,
    "pulls_per_link": PULLS_PER_LINK,
    "line_mbit": LINE_MBIT,
    "hourly_start": HOURLY_START,  # per cluster only (no app default): `resolve_cluster_value`
    "hourly_end": HOURLY_END,
}


def _hhmm(value: Any) -> str:
    return value.strftime("%H:%M") if hasattr(value, "strftime") else str(value)[:5]


def _parse_retention(text: str) -> Retention | None:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise validate.Invalid("retention: not an object")
    return validate.retention({k: str(v) for k, v in data.items()})


def _parse_windows(text: str) -> list[dict]:
    data = json.loads(text)
    return validate.windows((w["from"][0], w["from"][1], w["to"][0], w["to"][1]) for w in data)


def _parse_cycle(text: str) -> list | None:
    day, time = json.loads(text)
    return validate.cycle_start(str(day), str(time))


# field -> how a stored app default is read (anything it cannot read counts as not set)
_APP_PARSERS: dict[str, Callable[[str], Any]] = {
    "retention_daily": _parse_retention,
    "retention_weekly": _parse_retention,
    "retention_offsite": _parse_retention,
    "gc_interval_days": lambda text: validate.number(text, 1, 3650, "gc_interval_days"),  # clamped on resolve
    "verify_recheck_days": lambda text: validate.number(text, 1, 365, "verify_recheck_days"),
    "verify_every_days": lambda text: validate.number(text, 1, 90, "verify_every_days"),
    "start_time": validate.hhmm,
    "night_end": validate.hhmm,
    "weekly_day": validate.weekday,
    "windows": _parse_windows,
    "cycle_start": _parse_cycle,
    "pulls_per_direction": lambda text: validate.number(text, 1, 8, "pulls_per_direction"),
    "pulls_per_link": lambda text: validate.number(text, 1, 8, "pulls_per_link"),
}
APP_FIELDS = tuple(_APP_PARSERS)


def parse_app_defaults(raw: Mapping[str, str]) -> dict[str, Any]:
    """The app defaults that are set, from the app settings store (`conductor.<field>` -> text; JSON for
    the structured ones). A missing, empty or unreadable value counts as not set: the built-in applies."""
    result: dict[str, Any] = {}
    for field, parse in _APP_PARSERS.items():
        text = raw.get(APP_PREFIX + field)
        if not text:
            continue
        try:
            value = parse(text)
        except ValueError, TypeError, KeyError, IndexError:  # validate.Invalid is a ValueError
            continue
        if value is not None:
            result[field] = value
    return result


def app_default_text(value: Any) -> str:
    """How an app default is stored: JSON for the structured ones, else its text."""
    return json.dumps(value, sort_keys=True) if isinstance(value, (dict, list)) else str(value)


def _unset(value: Any) -> bool:
    return value is None or value == {} or value == []  # 0 is a value (Monday)


def _pick(levels: Iterable[tuple[str, Any]], field: str) -> Resolved:
    for source, value in levels:
        if not _unset(value):
            return Resolved(value, source)
    return Resolved(copy.deepcopy(BUILTINS[field]), BUILTIN)


def resolve_value(
    field: str, levels: Iterable[tuple[str, Mapping | None]], app: Mapping[str, Any] | None = None
) -> Resolved:
    """`field` from the first level (source, row) that has it, then the app defaults, then the built-in.
    A time comes back as "HH:MM"."""
    chain = [(source, (row or {}).get(field)) for source, row in levels]
    chain.append((APP, (app or {}).get(field)))
    result = _pick(chain, field)
    if field == "gc_interval_days":
        return Resolved(min(int(result.value), GC_INTERVAL_MAX_DAYS), result.source)
    if field in ("start_time", "night_end", "hourly_start", "hourly_end"):
        return Resolved(_hhmm(result.value), result.source)
    return result


def resolve_gc_interval(ds_row: Mapping | None, pbs_row: Mapping | None, app: Mapping | None) -> Resolved:
    return resolve_value("gc_interval_days", [(NAMESPACE, ds_row), (PBS, pbs_row)], app)


def resolve_verify_recheck(ds_row: Mapping | None, pbs_row: Mapping | None, app: Mapping | None) -> Resolved:
    return resolve_value("verify_recheck_days", [(NAMESPACE, ds_row), (PBS, pbs_row)], app)


def resolve_verify_every(ds_row: Mapping | None, pbs_row: Mapping | None, app: Mapping | None) -> Resolved:
    return resolve_value("verify_every_days", [(NAMESPACE, ds_row), (PBS, pbs_row)], app)


def resolve_pulls(pbs_row: Mapping | None, app: Mapping | None) -> Resolved:
    return resolve_value("pulls_per_direction", [(PBS, pbs_row)], app)


def resolve_link_pulls(pbs_row: Mapping | None, app: Mapping | None) -> Resolved:
    """Pulls at once from ONE source PBS into this (target) PBS."""
    return resolve_value("pulls_per_link", [(PBS, pbs_row)], app)


def resolve_line(pbs_row: Mapping | None, app: Mapping | None = None) -> Resolved:
    """The PBS's line in Mbit/s (up and down alike): its own value, else the built-in LINE_MBIT."""
    return resolve_value("line_mbit", [(PBS, pbs_row)], app)


def resolve_cluster_value(field: str, cluster_row: Mapping | None, app: Mapping | None) -> Resolved:
    """start_time, night_end, weekly_day, hourly_start or hourly_end of a cluster: its own value, else the app's,
    else the built-in."""
    return resolve_value(field, [(OWN, cluster_row)], app)


def resolve_route_value(field: str, route_row: Mapping | None, app: Mapping | None) -> Resolved:
    """windows or cycle_start of an offsite route."""
    return resolve_value(field, [(OWN, route_row)], app)


def resolve_retention_sourced(
    guest_override: Retention | None,
    cadence: str | None,
    ns_row: Mapping | None,
    pbs_row: Mapping | None = None,
    app: Mapping | None = None,
    *,
    pull_target: bool,
) -> Resolved:
    """The guest's own retention wins whole; then the namespace's, the PBS's and the app's (weekly or
    daily by cadence, an unknown guest counts as daily; a namespace a sync writes into has the
    offsite retention for every guest); then the built-in.

    A namespace set to "do not prune" (`no_prune`) has NO retention, for every group in it (a guest's own
    retention included): the value is `{}` and the observer prunes nothing there. Never a default."""
    if _get(ns_row, "no_prune"):
        return Resolved({}, NAMESPACE)
    if guest_override:
        return Resolved(dict(guest_override), GUEST)
    field = "retention_offsite" if pull_target else ("retention_weekly" if cadence == "weekly" else "retention_daily")
    if pull_target:  # one retention for every copy: the namespace's weekly row, else its daily one
        stored = _get(ns_row, "retention_weekly") or _get(ns_row, "retention_daily")
    else:
        stored = _get(ns_row, field)
    result = _pick([(NAMESPACE, stored), (PBS, _get(pbs_row, field)), (APP, (app or {}).get(field))], field)
    return Resolved(dict(result.value), result.source)


def resolve_retention(
    guest_override: Retention | None,
    cadence: str | None,
    ns_row: Mapping | None,
    pbs_row: Mapping | None = None,
    app: Mapping | None = None,
    *,
    pull_target: bool,
) -> Retention:
    """The value of `resolve_retention_sourced`."""
    return resolve_retention_sourced(guest_override, cadence, ns_row, pbs_row, app, pull_target=pull_target).value


def _minute(weekday_time: list) -> int:
    weekday, hhmm = weekday_time
    hours, minutes = hhmm.split(":")
    return int(weekday) * 1440 + int(hours) * 60 + int(minutes)


def in_window(windows: list[dict], at: datetime, tz: ZoneInfo) -> tuple[bool, datetime | None]:
    """(inside?, end of the current window in UTC or None). Windows are local
    wall-clock times in `tz` (Monday = 0), may wrap the week end; the end is
    exclusive. Working in wall-clock keeps "07:00" at 07:00 across DST changes."""
    local = at.astimezone(tz)
    now = local.weekday() * 1440 + local.hour * 60 + local.minute
    week_start = datetime(local.year, local.month, local.day) - timedelta(days=local.weekday())
    best: datetime | None = None
    for window in windows:
        start, end = _minute(window["from"]), _minute(window["to"])
        if end <= start:
            end += _WEEK_MINUTES
        for shift in (0, _WEEK_MINUTES):
            if start <= now + shift < end:
                wall = week_start + timedelta(minutes=end - shift)
                finish = wall.replace(tzinfo=tz).astimezone(UTC)
                if best is None or finish > best:
                    best = finish
    return (best is not None, best)


def open_spans(
    windows: list[dict], at: datetime, tz: ZoneInfo, days: int = 14
) -> tuple[tuple[datetime, datetime], ...]:
    """The stretches (from, to; UTC) in which a window is open from `at` on, for `days` ahead - what a pull's
    expected end counts its remaining time in. A window open at `at` starts at `at`; windows that touch or
    overlap are one stretch. A window without a known end closes the list."""
    spans: list[tuple[datetime, datetime]] = []
    horizon, t = at + timedelta(days=days), at
    while t < horizon and len(spans) < 64:
        is_open, end = in_window(windows, t, tz)
        if not is_open:
            start = next_window_start(windows, t, tz)
            if start is None:
                break
            t = start
            is_open, end = in_window(windows, t, tz)
            if not is_open:  # a window of no length
                t += timedelta(minutes=1)
                continue
        if end is None or end <= t:
            spans.append((t, horizon))
            break
        if spans and spans[-1][1] >= t:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((t, end))
        t = end
    return tuple(spans)


def next_window_start(windows: list[dict], at: datetime, tz: ZoneInfo) -> datetime | None:
    """The next start of any window strictly after `at` (UTC), None without windows. Wall-clock like
    `in_window`."""
    local = at.astimezone(tz)
    now = local.weekday() * 1440 + local.hour * 60 + local.minute
    week_start = datetime(local.year, local.month, local.day) - timedelta(days=local.weekday())
    best: datetime | None = None
    for window in windows:
        ahead = (_minute(window["from"]) - now) % _WEEK_MINUTES or _WEEK_MINUTES
        start = (week_start + timedelta(minutes=now + ahead)).replace(tzinfo=tz).astimezone(UTC)
        if best is None or start < best:
            best = start
    return best
