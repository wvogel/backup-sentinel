"""Precomputed replication diagrams, so the cluster page only reads one row.

Built at the end of every sync (for all clusters: a PBS and its sync jobs can
be shared between clusters) and after PBS settings change.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from app import db
from app.services.pbs_topology import build_topology

logger = logging.getLogger(__name__)

_DATE_KEYS = {"estimated_full_at", "last_run_at", "next_run_at", "running_since", "latest"}


def guests_by_storage(storages_by_vmid: dict[int, list[str]]) -> dict[str, set[int]]:
    """Guests each PVE storage receives direct backups from (per backup jobs)."""
    result: dict[str, set[int]] = {}
    for vmid, storages in storages_by_vmid.items():
        for storage in storages:
            result.setdefault(storage, set()).add(vmid)
    return result


def sync_job_lines(connections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The stored sync jobs as the diagram draws them: one line per route, Backup Sentinel's own pull slot and
    emergency sync jobs folded into it, the line of a route Backup Sentinel pulls showing its own pulls
    (conductor.route_lines; DB only). The stored list as it is when that cannot be read."""
    jobs = db.list_pbs_sync_jobs()
    try:
        from app import db_conductor_report
        from app.services import job_view
        from app.services.conductor import route_lines

        hosts = {c["id"]: job_view.pbs_host(c["api_url"]) for c in connections}
        recorded = {(s["pbs_host"], s["job_id"]) for s in db.list_pull_slots()}
        recorded |= {(r["pbs_host"], r["job_id"]) for r in db.list_route_jobs(kind="emergency_sync")}
        return route_lines.one_line_per_route(
            jobs, hosts, recorded, db.list_conductor_routes(), db_conductor_report.route_pull_states()
        )
    except Exception:
        logger.exception("Folding Backup Sentinel's own sync jobs into the diagram failed; the stored jobs are shown")
        return jobs


def build(cluster_id: int) -> dict[str, Any]:
    connections = db.list_pbs_connections()
    return _named(cluster_id, _build(cluster_id, connections))


def _named(cluster_id: int, topology: dict[str, Any]) -> dict[str, Any]:
    """Each guest with an outdated copy by name (the tooltip never shows a bare vmid)."""
    stale = [s for col in topology.get("columns", []) for g in col for ds in g["stores"] for s in ds["stale_vms"]]
    if stale:
        names = {vm["vmid"]: vm["name"] for vm in db.list_cluster_guests(cluster_id)}
        for entry in stale:
            entry["name"] = names.get(entry["vmid"]) or ""
    return topology


def _build(cluster_id: int, connections: list[dict[str, Any]]) -> dict[str, Any]:
    return build_topology(
        cluster_id,
        db.list_pve_pbs_targets(cluster_id),
        connections,
        sync_job_lines(connections),
        db.list_datastore_usage(),
        guests_by_storage=guests_by_storage(db.job_storages_by_vmid(cluster_id)),
        present_by_store=db.present_guests_by_store(cluster_id),
        copy_windows=db.copy_windows(),
        default_copy_window=db.COPY_WINDOW_DAYS,
    )


def _encode(topology: dict[str, Any]) -> str:
    def default(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        raise TypeError(f"not serialisable: {type(value).__name__}")

    return json.dumps(topology, default=default)


def _decode(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: datetime.fromisoformat(v) if k in _DATE_KEYS and isinstance(v, str) else _decode(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value


def refresh_all() -> None:
    """Rebuild every cluster's diagram (best effort)."""
    for cluster in db.list_clusters():
        try:
            db.save_cluster_topology(cluster["id"], _encode(build(cluster["id"])))
        except Exception:
            logger.exception("Building the topology of cluster %s failed", cluster.get("name"))


# A datastore filling up within these days gets a warning sign (red from
# the critical threshold of assess_datastore_usage on).
FULL_SOON_DAYS = 30
FULL_CRITICAL_DAYS = 14


def mark_full_soon(topology: dict[str, Any], now: datetime) -> None:
    """Flag datastores the PBS expects to be full soon, against today's date
    (the stored diagram may be up to one sync old)."""
    for column in topology["columns"]:
        for group in column:
            for store in group["stores"]:
                full_at = store.get("estimated_full_at")
                days = (full_at - now).total_seconds() / 86400 if full_at else None
                # No sign where the estimate does not count (status ok, see assess_datastore_usage).
                soon = days is not None and 0 < days <= FULL_SOON_DAYS and store.get("status") != "ok"
                store["full_in_days"] = max(1, round(days)) if soon and days is not None else None
                store["full_soon"] = (
                    ("critical" if days <= FULL_CRITICAL_DAYS else "warning") if soon and days is not None else None
                )


def load(cluster_id: int) -> dict[str, Any]:
    """The stored diagram; built once on the spot if there is none yet."""
    stored = db.get_cluster_topology(cluster_id)
    if stored is not None:
        topology = _decode(stored)
    else:
        topology = build(cluster_id)
        db.save_cluster_topology(cluster_id, _encode(topology))
    mark_full_soon(topology, datetime.now(UTC))
    return topology


def sync_target_namespaces(cluster_id: int) -> dict[int, dict[str, set[str]]]:
    """{connection id: {datastore: namespaces}} that sync jobs copy this
    cluster's backups into, through the cluster's own PBS connection.

    Built from the current sync jobs, not the stored diagram: one stored by
    an older version may lack the target connection of its edges."""
    topology = build(cluster_id)
    stores = {s["id"]: s["store"] for column in topology["columns"] for g in column for s in g["stores"]}
    result: dict[int, dict[str, set[str]]] = {}
    for edge in topology["edges"]:
        conn_id, namespace = edge.get("to_conn_id"), edge.get("to_ns")
        if edge.get("kind") == "sync" and conn_id and namespace and edge.get("to") in stores:
            result.setdefault(conn_id, {}).setdefault(stores[edge["to"]], set()).add(namespace)
    return result
