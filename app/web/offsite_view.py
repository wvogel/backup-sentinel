"""The words for a guest that is being synced offsite: the marker in the guest list and the
per-volume states of its expanded row (data from `app.services.offsite_sync`)."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from app.i18n import t
from app.services import offsite_sync
from app.web.common import datetime_local


def _snapshot_time(snapshot: str) -> datetime | None:
    try:
        return datetime.strptime(snapshot.split(".")[0].rstrip("Z"), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _now() -> datetime:
    return datetime.now(UTC)


def duration_text(seconds: float) -> str:
    """Whole minutes; hours and minutes from 60 min; days and hours from 24 h ("45 min", "2 h 31 min", "1 d 4 h")."""
    minutes = max(0, int(seconds // 60))
    if minutes >= 24 * 60:
        return f"{minutes // 1440} d {minutes % 1440 // 60} h"
    if minutes >= 60:
        return f"{minutes // 60} h {minutes % 60} min"
    return f"{minutes} min"


def info(entry: dict[str, Any]) -> dict[str, Any]:
    """Texts and volume rows of one guest's offsite sync, for the JSON the page's poll reads."""
    now = entry["now"]
    snap = _snapshot_time(now.snapshot)
    snap_short = datetime_local(snap, "%d.%m. %H:%M") if snap else now.snapshot
    snap_long = datetime_local(snap, "%d.%m.%Y %H:%M") if snap else now.snapshot
    rows = entry["volumes"]
    listed = [r for r in rows if not r["extra"]]
    percent = None if now.percent is None else math.floor(now.percent)
    parts = [t("offsite.tip_snapshot", snapshot=snap_short)]
    tag = t("offsite.tag")
    at = _now()
    if entry["claimed"] and listed:
        done = sum(1 for r in listed if r["state"] == "done")
        k = min(len(listed), done + 1)
        running = next((r for r in listed if r["state"] == "running" and r.get("start")), None)
        if running:
            start = running["start"]
            local = datetime_local(
                start, "%H:%M" if datetime_local(start, "%d.%m.") == datetime_local(at, "%d.%m.") else "%d.%m. %H:%M"
            )
            parts.append(
                t(
                    "offsite.tip_volume_since",
                    k=k,
                    n=len(listed),
                    time=local,
                    duration=duration_text((at - start).total_seconds()),
                )
            )
        else:
            parts.append(t("offsite.tip_volume", k=k, n=len(listed)))
        tag += t("offsite.tag_volume", k=k, n=len(listed))
    if percent is not None:
        parts.append(t("offsite.tip_job", percent=percent))
    tip = t("offsite.label") + ": " + ", ".join(parts)
    started = entry.get("started")
    since = t(
        "offsite.since",
        time=datetime_local(started, "%d.%m. %H:%M") if started else "–",
        snapshot=snap_long,
        target=entry["target"],
    )
    volumes = []
    for row in rows:
        state = row["state"]
        finished = datetime_local(row["at"], "%d.%m. %H:%M") if row.get("at") else ""
        took = ""
        if state == "done" and row.get("start") and row.get("at"):
            took = t("offsite.took", duration=duration_text((row["at"] - row["start"]).total_seconds()))
        detail = " · ".join(x for x in (row["size"], row["rate"], finished, took) if x)
        if state == "running":
            start = row.get("start")
            tip_text = (
                t(
                    "offsite.vol_running_tip",
                    since=datetime_local(start, "%d.%m. %H:%M"),
                    duration=duration_text((at - start).total_seconds()),
                )
                if start
                else since
            )
        else:
            tip_text = t("offsite.vol_done_tip", detail=detail) if state == "done" and detail else ""
            if row.get("there"):  # passed without a word: an earlier, aborted run had copied it
                tip_text = t("offsite.vol_there_tip")
        volumes.append(
            {
                "key": row["key"],
                "extra": row["extra"],
                "state": state,
                "text": t(f"offsite.vol_{state}"),
                "tip": tip_text,
            }
        )
    return {
        "label": t("offsite.label"),
        "tag": tag,
        "tip": tip,
        "percent": percent,
        "since": since,
        "note": t("offsite.ambiguous") if entry["ambiguous"] else "",
        "volumes": volumes,
    }


def payload(entries: dict[int, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(vmid): info(entry) for vmid, entry in entries.items()}


def for_cluster(cluster: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], bool, bool]:
    """(payload, whether a PBS has not been read yet: poll again soon, whether a sync is known to run)."""
    result, pending, watch = offsite_sync.for_cluster(cluster)
    return payload(result), pending, watch


def peek(cluster_id: int) -> dict[str, dict[str, Any]] | None:
    cached = offsite_sync.peek(cluster_id)
    return None if cached is None else payload(cached)
