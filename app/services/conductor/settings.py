"""What the operator wants, resolved per guest (pure: no DB, no network).

The settings live per cluster, node, guest, datastore, namespace, offsite
route and PBS (app.db_conductor); `resolve_guest` and `resolve_retention` turn
them into a plan, `in_window` answers whether a time lies in a transfer window.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

Retention = dict[str, int]  # {"keep-daily": 30, "keep-monthly": 6}

DAILY_DEFAULT: Retention = {"keep-daily": 30, "keep-monthly": 6}
WEEKLY_DEFAULT: Retention = {"keep-weekly": 5, "keep-monthly": 6}
OFFSITE_DEFAULT: Retention = {"keep-last": 4}
# Friday evening until Monday morning, and the nights Monday to Thursday.
DEFAULT_WINDOWS: list[dict] = [{"from": [4, "18:00"], "to": [0, "07:00"]}] + [
    {"from": [d, "18:30"], "to": [(d + 1) % 7, "07:00"]} for d in range(4)
]

_WEEK_MINUTES = 7 * 24 * 60


@dataclass(frozen=True)
class GuestPlan:
    backup: bool
    storage: str | None
    cadence: str  # "daily" | "weekly"
    route_id: int | None
    fleecing: str  # "" = off
    retention_override: Retention | None
    problem: str | None  # "no_default_target" | "unknown_storage" | None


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

    def plan(backup: bool, storage: str | None, problem: str | None = None) -> GuestPlan:
        return GuestPlan(backup, storage, cadence, route_id, fleecing, override, problem)

    if mode == "none" or (mode == "default" and vm.get("is_template")):
        return plan(False, None)
    if mode == "storage":
        storage = _get(policy, "c_storage")
        if storage is None:
            return plan(True, None, "no_default_target")
        return plan(True, storage, None if storage in storages else "unknown_storage")
    storage = cluster.get("default_storage") or None
    return plan(True, storage, None if storage else "no_default_target")


def resolve_retention(
    guest_override: Retention | None, cadence: str | None, ns_row: Mapping | None, *, pull_target: bool
) -> Retention:
    """The guest's own retention wins whole; then the namespace's (weekly or
    daily by cadence, an unknown guest counts as daily); then the defaults."""
    if guest_override:
        return dict(guest_override)
    weekly = cadence == "weekly"
    stored = _get(ns_row, "retention_weekly" if weekly else "retention_daily")
    if stored:
        return dict(stored)
    if pull_target:
        return dict(OFFSITE_DEFAULT)
    return dict(WEEKLY_DEFAULT if weekly else DAILY_DEFAULT)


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
