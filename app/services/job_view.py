"""The data behind the cluster page's "Scheduled jobs" box (no templates, no queries
except `load`)."""

from __future__ import annotations

import logging
from collections.abc import Hashable
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from app.services.job_collisions import Collision, find_collisions

logger = logging.getLogger(__name__)
WINDOW = timedelta(days=7)
KIND_ORDER = {"backup": 0, "sync": 1, "prune": 2, "verify": 3, "gc": 4}
# Sentinel's safety net: the emergency backup and prune jobs (`bs-emg-…`) and the emergency sync job of an offsite
# route (`bs-esync-…`). They fire only when Sentinel stops pushing them on. Its on-demand pull jobs (`bs-pull-…`,
# no schedule) are not among them.
EMERGENCY_PREFIXES = ("bs-emg-", "bs-esync-")


def pbs_host(api_url: str) -> str:
    """Lower-cased hostname of a PBS URL; one PBS registered twice has one host."""
    return (urlparse(api_url or "").hostname or "").lower()


def _job_row(job: dict[str, Any]) -> dict[str, Any]:
    store = job.get("store") or ""
    target = job.get("storage") or (f"{store} | {job['ns']}" if store and job.get("ns") else store)
    return {
        "kind": job["kind"],
        "target": target,
        "guests": len(job.get("vmids") or []) if job["kind"] == "backup" else None,
        "schedule": job.get("schedule") or "",
        "enabled": bool(job.get("enabled", True)),
        "emergency": str(job.get("job_id") or "").startswith(EMERGENCY_PREFIXES),
    }


def build_view(
    jobs: list[dict[str, Any]],
    collisions: list[Collision],
    cluster_name: str,
    pbs_names: dict[int, str],
    hosts: dict[int, Hashable] | None = None,
) -> dict[str, Any] | None:
    """Jobs grouped PVE first, then one group per PBS host (`hosts`: PBS id -> host; one PBS registered twice -
    one token per cluster - is listed once, its identical rows once); collisions newest first.
    `emergency`: the same groups with Sentinel's emergency jobs only (what the page lists while the cluster is
    active: its former jobs are switched off then). None when there is nothing scheduled to show."""
    if not jobs:
        return None
    hosts = hosts or {}
    ordered = sorted(jobs, key=lambda j: (KIND_ORDER.get(j["kind"], 9), j["job_id"]))
    groups: list[dict[str, Any]] = []
    pve = [_job_row(j) for j in ordered if j["owner_kind"] == "cluster"]
    if pve:
        groups.append({"title": cluster_name, "jobs": pve})
    by_host: dict[Hashable, list[int]] = {}
    for pbs_id in sorted({j["owner_id"] for j in jobs if j["owner_kind"] == "pbs"}):
        by_host.setdefault(hosts.get(pbs_id, pbs_id), []).append(pbs_id)
    for ids in by_host.values():
        rows, seen = [], set()
        for j in ordered:
            if j["owner_kind"] != "pbs" or j["owner_id"] not in ids:
                continue
            row = _job_row(j)
            if (same := (row["kind"], row["target"], row["schedule"])) not in seen:
                seen.add(same)
                rows.append(row)
        groups.append({"title": pbs_names.get(ids[0]) or f"PBS {ids[0]}", "jobs": rows})
    rows = [
        {
            "kind": c.kind,
            "store": c.store,
            "node": c.node,
            "start": c.start,
            "end": c.end,
            "writers": c.detail.get("writers"),
            "limit": c.detail.get("limit"),
            "stores": ", ".join(c.detail.get("storages") or []),
        }
        for c in sorted(collisions, key=lambda c: c.start, reverse=True)
    ]
    emergency = [
        {"title": g["title"], "jobs": own} for g in groups if (own := [j for j in g["jobs"] if j["emergency"]])
    ]
    return {"groups": groups, "emergency": emergency, "collisions": rows}


def load_safe(cluster: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    """`load`, but a failure only hides the box instead of failing the page."""
    try:
        return load(cluster, now)
    except Exception:
        logger.exception("Scheduled jobs box failed for cluster %s", cluster.get("id"))
        return None


def load(cluster: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    """Three queries (jobs, PBS tasks, backup events) plus one for the PBS names."""
    from app import db

    jobs = db.list_scheduled_jobs(cluster["id"])
    if not jobs:
        return None
    pbs_ids = sorted({j["owner_id"] for j in jobs if j["owner_kind"] == "pbs"})
    labels = db.pbs_connection_labels(pbs_ids)
    since = now - WINDOW
    # A PBS without a URL cannot be matched to another registration: it stays its own id (never merged).
    hosts: dict[int, Hashable] = {i: pbs_host(labels.get(i, {}).get("api_url", "")) or i for i in pbs_ids}
    collisions = find_collisions(
        db.list_pbs_tasks(pbs_ids, since),
        db.list_collision_events(cluster["id"], since),
        _never_slow,
        now,
        same_pbs=lambda pbs_id: hosts.get(pbs_id, pbs_id),
    )
    return build_view(jobs, collisions, cluster["name"], {i: v["name"] for i, v in labels.items()}, hosts)


def _never_slow(pbs_id: int, store: str) -> bool:
    return False
