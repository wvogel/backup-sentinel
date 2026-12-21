"""Precomputed replication diagrams, so the cluster page only reads one row.

Built at the end of every sync (for all clusters: a PBS and its sync jobs can
be shared between clusters) and after PBS settings change.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app import db
from app.services.human_format import format_bitrate
from app.services.pbs_topology import build_topology

logger = logging.getLogger(__name__)

_DATE_KEYS = {"estimated_full_at", "history_start", "last_run_at", "next_run_at", "running_since", "latest"}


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
                store["usage_chart"] = usage_chart(store, days, now)


# The forecast is drawn on while the full date lies no further ahead than this many times the history shown:
# further out the month itself would shrink to a sliver.
CHART_AHEAD = 2


# Backup Sentinel's own forecast: a straight line through the usage of these last days, beside PBS's, which
# draws its line through the whole month. A fresh burst or a recent prune tells in the short one first.
TREND_DAYS = 14
TREND_MIN_DAYS = 7  # values spanning less say no trend
TREND_MIN_POINTS = 4
TREND_MAX_DAYS = 3650  # further out is no forecast


def usage_trend(points: list[Any], start: datetime, delta: int, now: datetime) -> dict[str, Any] | None:
    """When the datastore is full if the last TREND_DAYS go on as they went: least squares through the values
    of those days, carried on to the whole. {"known": False} without enough values; else {"known": True,
    "full_at": datetime | None (None: not filling), "days": the days the line spans}."""
    step = int(delta) / 86400
    first = max(0, len(points) - 1 - round(TREND_DAYS / step))
    known = [(i * step, p) for i, p in enumerate(points) if i >= first and p is not None]
    if len(known) < TREND_MIN_POINTS or known[-1][0] - known[0][0] < TREND_MIN_DAYS:
        return {"known": False}
    n = len(known)
    mean_x, mean_y = sum(x for x, _ in known) / n, sum(y for _, y in known) / n
    spread = sum((x - mean_x) ** 2 for x, _ in known)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in known) / spread  # permille per day
    days = max(1, round(known[-1][0] - known[0][0]))
    at_end = mean_y + slope * (known[-1][0] - mean_x)
    if slope <= 0 or at_end >= 1000:
        return {"known": True, "full_at": None, "days": days}
    to_full = (1000 - at_end) / slope
    full_at = start + timedelta(days=known[-1][0] + to_full)
    if to_full > TREND_MAX_DAYS or full_at <= now:
        full_at = None
    return {"known": True, "full_at": full_at, "days": days}


def usage_chart(
    store: Mapping[str, Any], days_to_full: float | None, now: datetime | None = None
) -> dict[str, Any] | None:
    """What the tooltip's small chart of a datastore's usage needs: the month as PBS keeps it and, where PBS
    expects it full soon enough to draw, how far ahead. {"start", "span_days", "ahead_days" (None: no forecast
    drawn), "points" ("770,771,,774": permille, empty where PBS has no value), "days", "delta_bytes" (the change
    between the first and the last value), "trend" (`usage_trend`), "trend_ahead_days" (None: not drawn)};
    None without a series."""
    points, start, delta = store.get("history"), store.get("history_start"), store.get("history_delta")
    total = store.get("total_bytes")
    if not isinstance(points, list) or not isinstance(start, datetime) or not delta or not total:
        return None
    known = [(i, p) for i, p in enumerate(points) if p is not None]
    if len(known) < 2:
        return None
    span = (len(points) - 1) * int(delta) / 86400
    ahead = days_to_full if days_to_full is not None and 0 < days_to_full <= span * CHART_AHEAD else None
    now = now or datetime.now(UTC)
    trend = usage_trend(points, start, int(delta), now)
    trend_days = (trend["full_at"] - now).total_seconds() / 86400 if trend.get("full_at") else None
    return {
        "start": start,
        "span_days": round(span, 2),
        "ahead_days": round(ahead, 2) if ahead is not None else None,
        "points": ",".join("" if p is None else str(int(p)) for p in points),
        "days": max(1, round((known[-1][0] - known[0][0]) * int(delta) / 86400)),
        "delta_bytes": round((known[-1][1] - known[0][1]) / 1000 * int(total)),
        "trend": trend,
        "trend_ahead_days": round(trend_days, 2)
        if trend_days is not None and trend_days <= span * CHART_AHEAD
        else None,
    }


# Inside one network (the cluster to its near PBS, two datastores of one PBS): no line of a PBS in between.
LOCAL_MBIT = 10_000


def line_bandwidths(topology: dict[str, Any], host_of: Mapping[str, str], line_of: Callable[[str | None], int]) -> None:
    """Give every line of the diagram the bandwidth its arrow is drawn by (`mbit`, said as `rate`) and the
    guests it carries (`vms`, None where the diagram cannot say).

    A sync runs over the lines of both PBS: the smaller one counts. The cluster reaches its near PBS (the
    first column) inside its own network; a PBS further away it reaches over the near PBS's line and that
    PBS's own, again the smaller one. `host_of`: PBS name -> host; `line_of`: host -> its line in Mbit/s."""
    server_of = {s["id"]: g["server"] for col in topology["columns"] for g in col for s in g["stores"]}
    synced = {s["id"]: s.get("synced_vms") for col in topology["columns"] for g in col for s in g["stores"]}

    def line(node_id: str) -> int:
        return line_of(host_of.get(server_of.get(node_id, "")))

    edges = topology["edges"]
    first = [e["to"] for e in edges if e["kind"] == "primary" and (e.get("span") or 1) <= 1]
    near = [line(n) for n in first]
    near_servers = {server_of.get(n) for n in first}
    sources: dict[str, set[str]] = {}
    for e in edges:
        if e["kind"] == "sync":
            sources.setdefault(e["to"], set()).add(server_of.get(e["from"], ""))
    counted: set[str] = set()
    for edge, drawn in zip(edges, topology["lines"], strict=False):
        if edge["kind"] == "primary":
            # A further datastore of the near PBS itself is as near as its first one.
            far = (edge.get("span") or 1) > 1 and server_of.get(edge["to"]) not in near_servers
            mbit = min([line(edge["to"]), *near]) if far else LOCAL_MBIT
            vms = edge.get("vms")
        else:
            same = server_of.get(edge["from"]) == server_of.get(edge["to"])
            mbit = LOCAL_MBIT if same else min(line(edge["from"]), line(edge["to"]))
            # Counted once per datastore, and only where all of it arrives from one PBS.
            vms = None
            if len(sources[edge["to"]]) == 1 and edge["to"] not in counted:
                counted.add(edge["to"])
                vms = synced.get(edge["to"])
        drawn["mbit"] = mbit
        drawn["rate"] = format_bitrate(mbit * 125_000)
        drawn["vms"] = vms


def mark_lines(topology: dict[str, Any]) -> None:
    """`line_bandwidths` from the stored settings (database only); the diagram stays as it is when they
    cannot be read: an arrow without a bandwidth is drawn in the middle width."""
    try:
        from app.services import job_view
        from app.services.conductor import settings as chain

        rows = db.list_conductor_pbs()
        host_of = {str(c.get("name") or ""): job_view.pbs_host(c["api_url"]) for c in db.list_pbs_connections()}
        line_bandwidths(topology, host_of, lambda host: int(chain.resolve_line(rows.get(host or "")).value))
    except Exception:
        logger.exception("Bandwidths of the diagram's lines not read")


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
