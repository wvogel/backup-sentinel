"""The operator's switches as the pages show them: the global pause/stop (status line of the Run tab's box),
a PBS in maintenance (its light dialog) and the marker at the *Backup* nav item.

Reads the `conductor_switches` rows; an expired `until` simply no longer counts (nothing deletes the row on
read, a later set replaces it)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from app import db
from app.i18n import t
from app.services.proxmox_progress import APP_TIMEZONE

PAUSE_MIN, PAUSE_MAX = 15, 1440
MAINTENANCE_MIN, MAINTENANCE_MAX, MAINTENANCE_DEFAULT = 1, 1440, 120
PAUSE_CHOICES = (30, 60, 120, 240)


def _live(row: Mapping[str, Any], now: datetime) -> bool:
    return row["until"] is None or row["until"] > now


def clock(value: datetime, now: datetime) -> str:
    """HH:MM in the app's time zone, with the date when it is not today."""
    local, today = value.astimezone(APP_TIMEZONE), now.astimezone(APP_TIMEZONE)
    if local.date() == today.date():
        return local.strftime("%H:%M")
    return local.strftime("%d.%m. %H:%M")


def global_switch(rows: Iterable[Mapping[str, Any]], now: datetime) -> dict[str, Any]:
    """{state: running | paused | stopped, until, since, by, text} of the global switch."""
    for row in rows:
        if row["scope"] != "global" or row["state"] not in ("pause", "stop") or not _live(row, now):
            continue
        by = row.get("set_by") or ""
        if row["state"] == "stop":
            state, text = "stopped", t("switch.stopped", time=clock(row["set_at"], now) if row.get("set_at") else "?")
        else:
            state = "paused"
            text = t("switch.paused", time=clock(row["until"], now)) if row["until"] else t("switch.paused_open")
        return {"state": state, "until": row["until"], "since": row.get("set_at"), "by": by, "text": text}
    return {"state": "running", "until": None, "since": None, "by": "", "text": t("switch.running")}


def maintenance(rows: Iterable[Mapping[str, Any]], host: str, now: datetime) -> dict[str, Any] | None:
    """The maintenance switch of a PBS (canonical host) while it holds, else None."""
    for row in rows:
        if row["scope"] == "pbs" and row["key"] == host and row["state"] == "maintenance" and _live(row, now):
            until = row["until"]
            return {
                "until": until,
                "by": row.get("set_by") or "",
                "text": t("switch.maint_until", time=clock(until, now)) if until else t("switch.maint_open"),
            }
    return None


def describe(row: Mapping[str, Any] | None, now: datetime) -> str:
    """A switch row in a few words for the audit log (`running` when none holds)."""
    if row is None or not _live(row, now):
        return "running"
    until = row["until"]
    return f"{row['state']} until {until.isoformat(timespec='minutes')}" if until else row["state"]


def nav_state(now: datetime) -> str:
    """The marker at the Backup nav item by the operator's switch and Sentinel's own work: stopped | paused |
    running (an own task is open) | "" (the dry run is the caller's to add; nothing conducted and no switch
    set: no marker, as in production today)."""
    sw = global_switch(db.list_switches(), now)["state"]
    if sw != "running":
        return sw
    return "running" if db.open_own_tasks() else ""
