"""Form values of the conductor settings, checked (pure: no DB, no network).

Every function returns the value in the form the settings tables store and
raises `Invalid` (a ValueError) with a short English reason otherwise; the
routes turn that into a 400.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from app.services.conductor.prefill import KEEP_KEYS

MODES = ("off", "dry_run")  # what the cluster FORM may set: "active" only through the checked takeover
# A cluster's switch (stage 3): reached only through POST /clusters/{slug}/conductor/activate, left only through
# the hand-back.
CLUSTER_MODES = ("off", "dry_run", "active")
# A datastore's switch. "active" is reached only through the checked takeover (POST /conductor/datastore/activate)
# and left only through the hand-back; the ordinary datastore form offers MODES alone.
DATASTORE_MODES = ("off", "dry_run", "active")
CADENCES = ("daily", "weekly", "hourly")  # hourly: every N hours within the cluster's daytime window (D1)
# What the guest form posts for the cadence: "inferred" = as the backup jobs say (no cadence of its own).
CADENCE_CHOICES = (*CADENCES, "inferred")
TABS = (
    "overview",
    "run",
    "run-maintenance",
    "run-settings",
    "run-readiness",
    "run-jobs",
)  # the cluster page's tabs, as URL fragments
# Boxes of the cluster page a link may point at (tabs.js opens their tab and scrolls to them).
BOXES = ("cluster-active", "dryrun", "readiness", "pve-prune", "gone-guests")
SETTINGS_TABS = ("cluster", "restore", "conductor", "benachrichtigungen", "appearance", "audit")  # of /settings

_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$", re.ASCII)
_BYTE_SIZE = re.compile(r"^\d+(\.\d+)?(B|[KMGT](i?B)?)?$", re.ASCII)
_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
_NAMESPACE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*$")


class Invalid(ValueError):
    pass


def choice(value: str, allowed: Iterable[str], name: str) -> str:
    if value not in allowed:
        raise Invalid(f"{name}: {value!r} is not one of {', '.join(allowed)}")
    return value


def number(value: str, low: int, high: int, name: str) -> int:
    try:
        text = str(value).strip()
        if not text.isascii():
            raise ValueError(text)
        result = int(text)
    except ValueError:
        raise Invalid(f"{name}: not a whole number") from None
    if not low <= result <= high:
        raise Invalid(f"{name}: must be between {low} and {high}")
    return result


def weekday(value: str, name: str = "weekday") -> int:
    return number(value, 0, 6, name)


def hhmm(value: str, name: str = "time") -> str:
    match = _HHMM.match(str(value).strip())
    if not match:
        raise Invalid(f"{name}: not a time (HH:MM)")
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def hourly_every(value: str) -> int:
    """N of the cadence "every N hours" (1..12)."""
    return number(value, 1, 12, "hourly_every")


def hourly_window(start: str, end: str) -> tuple[str, str]:
    """The daytime window of the hourly cadence: two times, start before end (no wrap past midnight)."""
    begin, finish = hhmm(start, "hourly_start"), hhmm(end, "hourly_end")
    if begin >= finish:
        raise Invalid("hourly window: the start must lie before the end (no wrap past midnight)")
    return begin, finish


def storage_name(value: str, name: str = "storage") -> str:
    value = str(value).strip()
    if not _ID.match(value):
        raise Invalid(f"{name}: not a storage name")
    return value


def namespace(value: str) -> str:
    """PBS namespace path ("" is the root)."""
    value = "/".join(part for part in str(value).strip().split("/") if part)
    if value and not _NAMESPACE.match(value):
        raise Invalid("namespace: not a namespace path")
    return value


def rate_in(value: str) -> str:
    """A PBS byte size ("50MiB") or empty (no limit)."""
    value = str(value).strip()
    if value and not _BYTE_SIZE.match(value):
        raise Invalid("rate_in: not a byte size such as 50MiB")
    return value


def retention(fields: Mapping[str, str]) -> dict[str, int] | None:
    """{"keep-daily": 30, …} from the keep-* values; 0 or empty leaves a key
    out, nothing left means "no override" (None)."""
    unknown = set(fields) - set(KEEP_KEYS)
    if unknown:
        raise Invalid(f"retention: unknown field(s) {', '.join(sorted(unknown))}")
    result: dict[str, int] = {}
    for key in KEEP_KEYS:
        raw = str(fields.get(key) or "").strip()
        if raw and (count := number(raw, 0, 999, key)):
            result[key] = count
    return result or None


def windows(rows: Iterable[tuple[str, str, str, str]]) -> list[dict]:
    """[{"from": [weekday, "HH:MM"], "to": [weekday, "HH:MM"]}] from
    (from-day, from-time, to-day, to-time) rows; a fully empty row is skipped,
    at least one window is required."""
    result = []
    for from_day, from_time, to_day, to_time in rows:
        if not any(str(v).strip() for v in (from_day, from_time, to_day, to_time)):
            continue
        result.append(
            {
                "from": [weekday(from_day, "from"), hhmm(from_time, "from")],
                "to": [weekday(to_day, "to"), hhmm(to_time, "to")],
            }
        )
    if not result:
        raise Invalid("windows: at least one window is required")
    return result


def cycle_start(day: str, time: str) -> list | None:
    """[weekday, "HH:MM"] or None when both are empty."""
    if not str(day).strip() and not str(time).strip():
        return None
    return [weekday(day, "cycle day"), hhmm(time, "cycle time")]


def relative_path(value: str, default: str = "/") -> str:
    """A path on this server (no scheme, no host); anything else is `default`.
    The only fragment kept is the name of a tab: of the Settings page on `/settings`, else of the cluster page
    (or one of its boxes, see BOXES)."""
    value = str(value or "").strip()
    if (
        not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or any(ord(c) < 32 for c in value)
        or ":" in value.split("?", 1)[0]
    ):
        return default
    path, _, fragment = value.partition("#")
    tabs = SETTINGS_TABS if path.split("?", 1)[0] == "/settings" else TABS + BOXES
    return f"{path}#{fragment}" if fragment in tabs else path


# --- stage 4: offsite ---
# A route's switch as the ordinary form sets it: `active` only through the checked takeover.
ROUTE_MODES = ("off", "dry_run")
# --- end stage 4 ---
