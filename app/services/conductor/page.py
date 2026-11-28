"""What the cluster page shows of the conductor settings: the plan per guest,
the proposal from the existing jobs, the datastore dialogs (DB reads in a
fixed number of queries; no per-guest queries)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import db
from app.services import topology_store
from app.services.conductor import proposal_store
from app.services.conductor.prefill import KEEP_KEYS
from app.services.conductor.settings import (
    DAILY_DEFAULT,
    DEFAULT_WINDOWS,
    OFFSITE_DEFAULT,
    WEEKLY_DEFAULT,
    resolve_guest,
)

DEFAULT_CYCLE = [4, "18:00"]  # Friday evening


def route_label(route: Mapping[str, Any]) -> str:
    def side(host: str, store: str, ns: str) -> str:
        return f"{host}/{store}" + (f"/{ns}" if ns else "")

    return f"{side(route['src_host'], route['src_store'], route['src_ns'])} → {side(route['dst_host'], route['dst_store'], route['dst_ns'])}"


def _hhmm(value: Any) -> str:
    return value.strftime("%H:%M") if hasattr(value, "strftime") else str(value)[:5]


def _guest_plans(
    vm_rows: list[dict[str, Any]],
    policies: dict[int, dict[str, Any]],
    settings: dict[str, Any],
    node_fleecing: dict[str, str | None],
    storages: set[str],
    routes: dict[int, dict[str, Any]],
    kinds: dict[int, tuple[str, dict[str, Any]]],
    proposal: Any,
) -> dict[int, dict[str, Any]]:
    plans = {}
    for row in vm_rows:
        policy = policies.get(row["vmid"])
        node = {"fleecing": node_fleecing[row["node_name"]]} if row["node_name"] in node_fleecing else None
        plan = resolve_guest({"is_template": row.get("is_template")}, policy, settings, node, storages)
        route = routes.get(plan.route_id) if plan.route_id else None
        own = proposal_store.has_settings(policy)
        conflict = []
        if kinds.get(row["vmid"], ("",))[0] == "conflict":
            proposed = proposal.guests[row["vmid"]]
            conflict = proposed["conflict"] or [proposed["storage"] or "–"]
        plans[row["vmid"]] = {
            "backup": plan.backup,
            "storage": plan.storage,
            "weekly": plan.cadence == "weekly",
            "offsite": (route["dst_host"], route["dst_store"]) if route else None,
            "problem": plan.problem,
            "conflict": conflict,
            "muted": not own,
        }
    return plans


def _datastores(
    topology: Mapping[str, Any], connections: list[dict[str, Any]], routes: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Per datastore of the diagram that sits on a PBS of this cluster: its
    settings, the namespaces backups or pulls arrive in, and its routes."""
    hosts = proposal_store.pbs_hosts(connections)
    stored = {(d["pbs_host"], d["store"]): d for d in db.list_conductor_datastores()}
    ns_rows = {(n["pbs_host"], n["store"], n["ns"]): n for n in db.list_conductor_namespaces()}
    arriving: dict[str, set[str]] = {}
    backed_up: set[tuple[str, str]] = set()  # (datastore node, namespace) PVE writes to directly
    for edge in topology.get("edges", []):
        arriving.setdefault(edge["to"], set()).add(edge.get("to_ns") or "")
        if edge.get("kind") == "primary":
            backed_up.add((edge["to"], edge.get("to_ns") or ""))
    result = {}
    for column in topology.get("columns", []):
        for group in column:
            host = hosts.get(group.get("conn_id"))
            if not host:
                continue
            for ds in group["stores"]:
                store = ds["store"]
                row = stored.get((host, store)) or db.datastore_defaults(host, store)
                namespaces = [
                    {
                        "ns": ns,
                        "pull": (ds["id"], ns) not in backed_up,  # only a sync writes here: offsite default
                        "daily": (ns_rows.get((host, store, ns)) or {}).get("retention_daily") or {},
                        "weekly": (ns_rows.get((host, store, ns)) or {}).get("retention_weekly") or {},
                    }
                    for ns in sorted(arriving.get(ds["id"], set()))
                ]
                mine = [
                    {
                        "id": r["id"],
                        "label": route_label(r),
                        "windows": r["windows"] or DEFAULT_WINDOWS,
                        "cycle": r["cycle_start"] or DEFAULT_CYCLE,
                        "rate_in": r["rate_in"],
                    }
                    for r in routes
                    if (r["src_host"], r["src_store"]) == (host, store)
                    or (r["dst_host"], r["dst_store"]) == (host, store)
                ]
                result[ds["id"]] = {"host": host, "store": store, "row": row, "namespaces": namespaces, "routes": mine}
    return result


def build(
    cluster: dict[str, Any], vm_rows: list[dict[str, Any]], topology: dict[str, Any] | None, admin: bool
) -> dict[str, Any] | None:
    """None when there is nothing to show: not an admin and the conductor is off."""
    cid = cluster["id"]
    settings = db.get_conductor_cluster(cid)
    if not admin and settings["mode"] == "off":
        return None
    topology = topology if topology is not None else topology_store.load(cid)
    targets = db.list_pve_pbs_targets(cid)
    storages = {t["storage_id"] for t in targets}
    route_rows = db.list_conductor_routes()
    routes = {r["id"]: r for r in route_rows}
    proposal = proposal_store.build(cid, vm_rows, targets, topology)
    policies = db.list_guest_conductor(cid)
    stored_routes = {proposal_store.route_key(r): r["id"] for r in route_rows}
    route_ids = {i: stored_routes.get(proposal_store.route_key(r)) for i, r in enumerate(proposal.routes)}
    default_storage = settings.get("default_storage")
    default_missing = not default_storage and proposal.cluster_default_storage in storages
    kinds = proposal_store.classify(
        proposal,
        policies,
        storages,
        default_storage or (proposal.cluster_default_storage if default_missing else None),
        settings.get("default_offsite_route"),
        route_ids,
    )
    names = {row["vmid"]: row["vm_name"] for row in vm_rows}
    kinds = {vmid: k for vmid, k in kinds.items() if vmid in names}
    plans = _guest_plans(
        vm_rows, policies, settings, db.get_conductor_node_fleecing(cid), storages, routes, kinds, proposal
    )
    conflicts = [
        {"vmid": vmid, "name": names[vmid], "storages": plan["conflict"]}
        for vmid, plan in plans.items()
        if plan["conflict"]
    ]
    open_guests = [vmid for vmid, (kind, _) in kinds.items() if kind == "open"]
    stale = settings.get("default_storage") if settings.get("default_storage") not in (None, *storages) else None
    return {
        "admin": admin,
        "settings": {
            **settings,
            "start_time": _hhmm(settings["start_time"]),
            "night_end": _hhmm(settings["night_end"]),
        },
        "storages": sorted(storages),
        "routes": [{"id": r["id"], "label": route_label(r)} for r in route_rows],
        "plans": plans,
        "conflicts": sorted(conflicts, key=lambda c: c["vmid"]),
        "proposal_open": len(open_guests),
        "proposal_pending": bool(open_guests) or default_missing,
        "stale_default_storage": stale,
        "keep_keys": KEEP_KEYS,
        "defaults": {"daily": DAILY_DEFAULT, "weekly": WEEKLY_DEFAULT, "offsite": OFFSITE_DEFAULT},
        "datastores": _datastores(topology, db.list_pbs_connections(), route_rows),
    }
