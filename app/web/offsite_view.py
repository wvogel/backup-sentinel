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
    if entry["claimed"] and listed:
        done = sum(1 for r in listed if r["state"] == "done")
        k = min(len(listed), done + 1)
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
        detail = " · ".join(x for x in (row["size"], row["rate"], finished) if x)
        volumes.append(
            {
                "key": row["key"],
                "extra": row["extra"],
                "state": state,
                "text": t(f"offsite.vol_{state}"),
                "tip": t("offsite.vol_done_tip", detail=detail) if state == "done" and detail else "",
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
