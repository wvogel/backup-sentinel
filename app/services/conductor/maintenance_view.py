"""Maintenance windows as the pages show them (database only, no call to PVE or PBS): the box in the cluster's
tab "Wartung", the status line (that tab and the Run tab) with "extend" and "end", and the wrenches after the
cluster's name (start page, cluster header: one per window, grey while planned, animated while it holds) and the
one at the tab.

The normal state is unmarked: nothing is shown while no window holds, except the box listing the windows.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE
from app.i18n import t
from app.services.conductor import maintenance
from app.services.conductor.maintenance import Occurrence, Span, Window


def _tz() -> ZoneInfo:
    return ZoneInfo(DEFAULT_TIMEZONE)


def clock(value: datetime, now: datetime, tz: ZoneInfo | None = None) -> str:
    """HH:MM in the app's time zone, with the date when it is not today."""
    tz = tz or _tz()
    local, today = value.astimezone(tz), now.astimezone(tz)
    if local.date() == today.date():
        return local.strftime("%H:%M")
    return local.strftime("%d.%m. %H:%M")


def duration_text(minutes: int) -> str:
    days, rest = divmod(int(minutes), 1440)
    if days and not rest:
        return t("maintenance.dur_days_one" if days == 1 else "maintenance.dur_days", days=days)
    hours, mins = divmod(int(minutes), 60)
    if hours and mins:
        return t("maintenance.dur_hm", hours=hours, minutes=mins)
    if hours:
        return t("maintenance.dur_h", hours=hours)
    return t("maintenance.dur_m", minutes=mins)


def kind_text(w: Window) -> str:
    if w.kind == "weekly" and w.weekday is not None and w.start_time is not None:
        return t("maintenance.kind_weekly", day=t(f"maintenance.wd_{w.weekday}"), time=w.start_time.strftime("%H:%M"))
    return t("maintenance.kind_once")


def _when(o: Occurrence, now: datetime, tz: ZoneInfo) -> str:
    local = o.start.astimezone(tz)
    day = t(f"maintenance.wd_{local.weekday()}")
    return f"{day} {local:%d.%m.%Y %H:%M}"


def _form(w: Window, tz: ZoneInfo) -> dict[str, Any]:
    """The edit form's values of a window."""
    hours, minutes = divmod(w.duration_minutes, 60)
    preset = str(w.duration_minutes) if w.duration_minutes in maintenance.PRESETS else "custom"
    if w.kind == "once" and w.start_at is not None:
        local = w.start_at.astimezone(tz)
        return {"kind": "once", "date": local.strftime("%Y-%m-%d"), "time": local.strftime("%H:%M"), "weekday": "",
                "preset": preset, "hours": hours, "minutes": minutes, "reason": w.reason}  # fmt: skip
    return {"kind": "weekly", "date": "", "time": w.start_time.strftime("%H:%M") if w.start_time else "",
            "weekday": w.weekday, "preset": preset, "hours": hours, "minutes": minutes, "reason": w.reason}  # fmt: skip


def row(w: Window, now: datetime, tz: ZoneInfo | None = None) -> dict[str, Any]:
    """One window of the list: its next (or running, or for a past one-time window its only) occurrence."""
    tz = tz or _tz()
    occ = maintenance.next_occurrence(w, now, tz)
    running = occ is not None and occ.start <= now < occ.end
    ended = ""
    if w.ended_at is not None and w.ended_occurrence_start is not None:
        ended = t("maintenance.ended_early", time=clock(w.ended_at, now, tz), user=w.ended_by or "?")
    return {
        "id": w.id,
        "kind": kind_text(w),
        "next": _when(occ, now, tz) if occ else "–",
        "running": running,
        "running_text": t("maintenance.running_until", until=clock(occ.end, now, tz)) if running and occ else "",
        "duration": duration_text(w.duration_minutes),
        "extended": t("maintenance.extended_by", duration=duration_text(occ.extended_minutes))
        if running and occ and occ.extended_minutes
        else "",
        "reason": w.reason,
        "by": w.created_by,
        "ended": ended,
        "form": _form(w, tz),
    }


def box(cluster_id: int, now: datetime) -> dict[str, Any]:
    """The box "Wartungsfenster" of the tab "Wartung": the windows still to come or running (next occurrence first)
    and the past one-time windows (newest first, folded)."""
    tz = _tz()
    windows = [Window.of(r) for r in db.list_maintenance(cluster_id)]
    current = [w for w in windows if not maintenance.past(w, now)]
    past = [w for w in windows if maintenance.past(w, now)]

    def start_of(w: Window) -> datetime:
        occ = maintenance.next_occurrence(w, now, tz)
        return occ.start if occ else datetime.max.replace(tzinfo=UTC)

    return {
        "rows": [row(w, now, tz) for w in sorted(current, key=start_of)],
        "past": [row(w, now, tz) for w in sorted(past, key=start_of, reverse=True)],
        "presets": [{"minutes": m, "label": duration_text(m)} for m in maintenance.PRESETS],
        "weekdays": [{"value": d, "label": t(f"conductor.day_{d}")} for d in range(7)],
        "timezone": DEFAULT_TIMEZONE,
        "today": now.astimezone(tz).strftime("%Y-%m-%d"),
        "reason_max": maintenance.REASON_MAX,
    }


def _running_backups(cluster_id: int, running_rows: Iterable[Mapping[str, Any]], now: datetime) -> list[str]:
    """ "Noch laufend: Backup von {guest} seit {time}" for every backup of the cluster still running: Backup Sentinel's
    own open ones and those the page found running (a PVE job's)."""
    tz = _tz()
    names = {g["vmid"]: g.get("name") or str(g["vmid"]) for g in db.list_cluster_guests(cluster_id)}
    seen: set[int] = set()
    out = []
    for own in db.open_own_backups(cluster_id):
        vmid = int(own["vmid"]) if own.get("vmid") is not None else None
        if vmid is None or vmid in seen:
            continue
        seen.add(vmid)
        guest = f"{names.get(vmid, vmid)} ({vmid})"
        out.append(t("conductor_backup.maint_still_running", guest=guest, time=clock(own["started_at"], now, tz)))
    for vm in running_rows:
        vmid = int(vm["vmid"])
        if vmid in seen:
            continue
        seen.add(vmid)
        guest = f"{vm.get('name') or vmid} ({vmid})"
        since = vm.get("in_progress_since")
        out.append(
            t("conductor_backup.maint_still_running", guest=guest, time=clock(since, now, tz))
            if since
            else t("conductor_backup.maint_still_running_plain", guest=guest)
        )
    return out


def holding(cluster_id: int, now: datetime) -> Span | None:
    from app.services.conductor import observer

    return observer.maintenance_now(cluster_id, now)


def status(
    cluster_id: int, now: datetime, running_rows: Iterable[Mapping[str, Any]] = (), stopped: bool = False
) -> dict[str, Any] | None:
    """The Run tab's line while a maintenance window holds: "Wartung bis {time} – {reason}", the backups of the
    cluster still running, and whether the cluster's stop is set too (the stop wins in wording). None otherwise."""
    span = holding(cluster_id, now)
    if span is None:
        return None
    return {
        "text": t("conductor_backup.maint_line", until=clock(span.end, now), reason=span.reason),
        "until": span.end,
        "reason": span.reason,
        "mark": mark_text(span, now),
        "running": _running_backups(cluster_id, running_rows, now),
        "stopped": stopped,
        "extend": [{"minutes": m, "label": t("maintenance.extend_step", duration=duration_text(m))}
                   for m in maintenance.EXTEND_STEPS],
    }  # fmt: skip


def mark_text(span: Span, now: datetime) -> str:
    return t("conductor_backup.maint_until", until=clock(span.end, now), reason=span.reason)


def wrenches(now: datetime, cluster_id: int | None = None) -> dict[int, list[dict[str, Any]]]:
    """cluster id -> one wrench per window that holds now or is still to come (next occurrence first; a past
    one-time window has none): its id, whether it holds now (`active`) and its tooltip. One query for all."""
    tz = _tz()
    by_cluster: dict[int, list[tuple[datetime, dict[str, Any]]]] = {}
    for r in db.list_maintenance(cluster_id):
        w = Window.of(r)
        occ = maintenance.next_occurrence(w, now, tz)
        if occ is None or maintenance.past(w, now):
            continue
        active = occ.start <= now < occ.end
        if active:
            tip = t("conductor_backup.maint_until", until=clock(occ.end, now, tz), reason=w.reason)
        else:
            key = "maintenance.planned_weekly" if w.kind == "weekly" else "maintenance.planned_once"
            tip = t(key, kind=kind_text(w), when=_when(occ, now, tz), duration=duration_text(w.duration_minutes),
                    reason=w.reason)  # fmt: skip
        by_cluster.setdefault(w.cluster_id, []).append((occ.start, {"id": w.id, "active": active, "tip": tip}))
    return {cid: [mark for _, mark in sorted(found, key=lambda p: (p[0], p[1]["id"]))]
            for cid, found in by_cluster.items()}  # fmt: skip


def _holding(cluster_id: int, now: datetime) -> list[tuple[Window, Occurrence]]:
    tz = _tz()
    found = []
    for r in db.list_maintenance(cluster_id):
        w = Window.of(r)
        near = maintenance.occurrences(w, now - timedelta(minutes=1), now + timedelta(minutes=1), tz)
        found += [(w, occ) for occ in maintenance.holding(near, now)]
    return found


def extend_now(cluster_id: int, now: datetime, minutes: int, by: str) -> tuple[Window, Occurrence, datetime] | None:
    """Extend the maintenance that holds now by `minutes`: the occurrence that ends last gets them (only that
    occurrence: a weekly series keeps its duration). Returns (window, occurrence, new end), None while no window
    holds; raises `maintenance.Invalid` for a step that is not offered or a window longer than the maximum."""
    holding_now = _holding(cluster_id, now)
    if not holding_now:
        return None
    w, occ = max(holding_now, key=lambda pair: (pair[1].end, pair[0].id))
    total = maintenance.extended_total(w, occ, minutes)
    db.extend_maintenance_occurrence(w.id, occ.start, total, by)
    return w, occ, occ.end + timedelta(minutes=minutes)


def end_now(cluster_id: int, now: datetime, by: str) -> list[tuple[Window, Occurrence]]:
    """End every occurrence of the cluster's windows that holds now (only that occurrence: a weekly series goes
    on next week). Returns what was ended."""
    ended = _holding(cluster_id, now)
    for w, occ in ended:
        db.end_maintenance_occurrence(w.id, occ.start, now, by)
    return ended
