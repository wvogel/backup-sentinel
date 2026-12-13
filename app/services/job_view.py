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
# Backup Sentinel's safety net: the emergency backup and prune jobs (`bs-emg-…`) and the emergency sync job of an offsite
# route (`bs-esync-…`). They fire only when Backup Sentinel stops pushing them on. Its on-demand pull jobs (`bs-pull-…`,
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
        "guests": len(job["vmids"] or []) if job["kind"] == "backup" and job.get("vmids") is not None else None,
        "schedule": job.get("schedule") or "",
        "enabled": bool(job.get("enabled", True)),
        "emergency": str(job.get("job_id") or "").startswith(EMERGENCY_PREFIXES),
        "place": (store, job.get("ns") or ""),
    }


def _groups(
    jobs: list[dict[str, Any]], cluster_name: str, pbs_names: dict[int, str], hosts: dict[int, Hashable]
) -> list[dict[str, Any]]:
    ordered = sorted(jobs, key=lambda j: (KIND_ORDER.get(j["kind"], 9), j["job_id"]))
    groups: list[dict[str, Any]] = []
    pve = [_job_row(j) for j in ordered if j["owner_kind"] == "cluster"]
    if pve:
        groups.append({"title": cluster_name, "jobs": pve})
    by_host: dict[Hashable, list[int]] = {}
    for pbs_id in sorted({j["owner_id"] for j in jobs if j["owner_kind"] == "pbs"}):
        by_host.setdefault(hosts.get(pbs_id, pbs_id), []).append(pbs_id)
    for ids in by_host.values():
        title = pbs_names.get(ids[0]) or f"PBS {ids[0]}"
        rows, seen = [], set()
        for j in ordered:
            if j["owner_kind"] != "pbs" or j["owner_id"] not in ids:
                continue
            row = _job_row(j)
            if row["place"][0]:  # never a datastore without its PBS
                row["target"] = f"{title} | {row['target']}"
            if (same := (row["kind"], row["target"], row["schedule"])) not in seen:
                seen.add(same)
                rows.append(row)
        groups.append({"title": title, "jobs": rows, "host": hosts.get(ids[0], ids[0])})
    return groups


def _here(group: dict[str, Any], row: dict[str, Any], places: set[tuple[Hashable, str, str]] | None) -> bool:
    """Whether an emergency job concerns this cluster: its own backup and sync jobs always, a prune job when its
    namespace is one the cluster backs up to or copies into."""
    if places is None or row["kind"] != "prune":
        return True
    return (group.get("host"), *row["place"]) in places


def build_view(
    jobs: list[dict[str, Any]],
    collisions: list[Collision],
    cluster_name: str,
    pbs_names: dict[int, str],
    hosts: dict[int, Hashable] | None = None,
    own: list[dict[str, Any]] | None = None,
    places: set[tuple[Hashable, str, str]] | None = None,
) -> dict[str, Any] | None:
    """Jobs grouped PVE first, then one group per PBS host (`hosts`: PBS id -> host; one PBS registered twice -
    one token per cluster - is listed once, its identical rows once); collisions newest first.
    `emergency`: the same groups with Backup Sentinel's emergency jobs only (what the page lists while the cluster is
    active: its former jobs are switched off then). `own`: Backup Sentinel's emergency backup and sync jobs, which the
    job inventory leaves out on purpose (rows of the same shape, from Backup Sentinel's own records): they are listed
    in `emergency` only. `places`: the (PBS host, datastore, namespace) this cluster's backups and offsite copies
    live in - `emergency` then lists an emergency prune job only for one of them (a PBS serves other clusters
    too); None: no filter. None when there is nothing scheduled to show."""
    if not jobs and not own:
        return None
    hosts = hosts or {}
    groups = _groups(jobs, cluster_name, pbs_names, hosts)
    with_own = _groups([*jobs, *(own or [])], cluster_name, pbs_names, hosts) if own else groups
    rows = [
        {
            "kind": c.kind,
            # never a datastore without its PBS
            "store": " | ".join(p for p in (pbs_names.get(c.pbs_id) if c.pbs_id is not None else "", c.store) if p),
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
        {"title": g["title"], "jobs": mine}
        for g in with_own
        if (mine := [j for j in g["jobs"] if j["emergency"] and _here(g, j, places)])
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
    own = own_emergency_jobs(cluster["id"])
    if not jobs and not own:
        return None
    pbs_ids = sorted({j["owner_id"] for j in [*jobs, *own] if j["owner_kind"] == "pbs"})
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
    names = {i: v["name"] for i, v in labels.items()}
    return build_view(jobs, collisions, cluster["name"], names, hosts, own, own_places(cluster["id"]))


def own_places(cluster_id: int) -> set[tuple[Hashable, str, str]] | None:
    """(PBS host, datastore, namespace) of the cluster's backup targets and of the destinations of its offsite
    routes. None when they cannot be read (the list is then not filtered)."""
    from app import db
    from app.services.conductor import proposal_store

    try:
        connections = db.list_pbs_connections()
        targets = db.list_pve_pbs_targets(cluster_id)
        hosts = proposal_store.pbs_hosts(connections)
        places: set[tuple[Hashable, str, str]] = {
            (proposal_store.target_host(t, hosts), t["datastore"], t.get("namespace") or "") for t in targets
        }
        for route in proposal_store.cluster_routes(cluster_id, (), connections, targets):
            places.add((route["dst_host"], route["dst_store"], route["dst_ns"] or ""))
        return places
    except Exception:
        logger.exception("The datastores of cluster %s could not be read", cluster_id)
        return None


def own_emergency_jobs(cluster_id: int) -> list[dict[str, Any]]:
    """Backup Sentinel's emergency backup jobs in PVE and the emergency sync jobs of the cluster's offsite routes, as
    job rows. The inventory (`scheduled_jobs`) leaves Backup Sentinel's own PVE jobs and sync jobs out on purpose - they
    are no jobs to take over or to plan around -, so they come from Backup Sentinel's own records: the open takeover
    rows and the route jobs. The backup job's schedule is the text last seen on the job ("" until the first tick
    after a start). A failure lists none."""
    from app import db
    from app.services.conductor import emergency_backup, proposal_store

    rows: list[dict[str, Any]] = []
    try:
        for row in db.list_cluster_takeover(cluster_id, kind=emergency_backup.KIND):
            rows.append(
                {
                    "owner_kind": "cluster",
                    "owner_id": cluster_id,
                    "kind": "backup",
                    "job_id": row["job_id"],
                    "storage": str((row.get("original") or {}).get("storage") or ""),
                    "schedule": emergency_backup.last_schedule(cluster_id, row["job_id"]),
                    "enabled": True,
                    "vmids": None,  # the guests are chosen in the job itself (all but ..., or a list)
                }
            )
        routes = proposal_store.cluster_routes(cluster_id)
        ids = {pbs_host(c.get("api_url") or ""): c["id"] for c in reversed(db.list_pbs_connections())} if routes else {}
        for route in routes:
            owner = ids.get(route["dst_host"])
            if owner is None:
                continue
            for row in db.list_route_jobs(route["id"], kind="emergency_sync"):
                rows.append(
                    {
                        "owner_kind": "pbs",
                        "owner_id": owner,
                        "kind": "sync",
                        "job_id": row["job_id"],
                        "store": route["dst_store"],
                        "ns": route["dst_ns"] or "",
                        "schedule": str((row.get("original") or {}).get("schedule") or ""),
                        "enabled": True,
                        "vmids": [],
                    }
                )
    except Exception:
        logger.exception("Emergency jobs of cluster %s could not be listed", cluster_id)
        return []
    return rows


def _never_slow(pbs_id: int, store: str) -> bool:
    return False
