"""The proposal of a cluster (from its scheduled jobs) and writing it down.

`propose` (prefill.py) is pure; this module feeds it from the database and
applies the part the operator accepts: guests without a conflict and without
settings of their own.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from app import db
from app.services import job_view, topology_store
from app.services.conductor.prefill import Proposal, propose
from app.services.conductor.storages import fleecing_candidates


def has_settings(policy: dict[str, Any] | None) -> bool:
    """Whether the guest has conductor settings of its own (anything but the defaults)."""
    if not policy:
        return False
    return bool(
        policy.get("c_backup") not in (None, "default")
        or policy.get("c_cadence") not in (None, "daily")
        or policy.get("c_offsite") not in (None, "default")
        or policy.get("c_fleecing") is not None
        or policy.get("c_retention")
        or policy.get("c_retention_offsite")
    )


def pbs_hosts(connections: list[dict[str, Any]] | None = None) -> dict[int, str]:
    """pbs_id → canonical host of every registered PBS connection."""
    return {c["id"]: job_view.pbs_host(c["api_url"]) for c in connections or db.list_pbs_connections()}


def pull_targets(
    routes: list[dict[str, Any]] | None = None,
    sync_jobs: list[dict[str, Any]] | None = None,
    hosts: Mapping[int, str] | None = None,
) -> set[tuple[str, str, str]]:
    """(pbs_host, store, ns) of every namespace a sync writes into: the target
    of a stored route or of a pull sync job on a registered PBS — whether or
    not a guest also backs up into it directly. Rows already read can be passed in."""
    routes = db.list_conductor_routes() if routes is None else routes
    sync_jobs = db.list_pbs_sync_jobs() if sync_jobs is None else sync_jobs
    hosts = pbs_hosts() if hosts is None else hosts
    targets = {(r["dst_host"], r["dst_store"], r["dst_ns"] or "") for r in routes}
    targets |= {
        (hosts[j["pbs_id"]], j["store"], j["ns"] or "")
        for j in sync_jobs
        if j.get("direction") == "pull" and j["pbs_id"] in hosts
    }
    return targets


def build(
    cluster_id: int, vms: list[dict[str, Any]], targets: list[dict[str, Any]], topology: dict[str, Any] | None = None
) -> Proposal:
    jobs = db.list_scheduled_jobs(cluster_id)
    return propose(
        vms,
        [j for j in jobs if j["owner_kind"] == "cluster"],
        [j for j in jobs if j["owner_kind"] == "pbs"],
        targets,
        topology if topology is not None else topology_store.load(cluster_id),
        pbs_hosts=pbs_hosts(),
    )


def store_routes(cluster_id: int) -> int:
    """Store the offsite routes the cluster's pull sync jobs give (the operator's
    windows and rate of an existing route stay); returns how many there are."""
    targets = db.list_pve_pbs_targets(cluster_id)
    proposal = build(cluster_id, db.list_cluster_guests(cluster_id), targets)
    for route in proposal.routes:
        db.upsert_conductor_route(**route)
    return len(proposal.routes)


@dataclass(frozen=True)
class Defaults:
    """The cluster defaults in effect once the proposal is taken over: what is
    set stays, what is not set comes from the jobs (when it can be used)."""

    storage: str | None
    route: int | None
    fleecing: str
    fill: dict[str, Any]  # conductor_cluster fields the proposal would set
    node_fill: dict[str, str]  # node name -> fleecing the proposal would set ("" = off)

    @property
    def missing(self) -> bool:
        return bool(self.fill or self.node_fill)


def defaults(
    settings: Mapping[str, Any],
    stored_nodes: Mapping[str, str | None],
    proposal: Proposal,
    storages: set[str],
    route_ids: Mapping[int, int | None],
    pve_storages: list[dict[str, Any]],
    node_names: Collection[str],
    stored: bool = False,
) -> Defaults:
    fill: dict[str, Any] = {}
    storage = settings.get("default_storage")
    if not storage and proposal.cluster_default_storage in storages:
        storage = fill["default_storage"] = proposal.cluster_default_storage
    # Once the cluster has a row of its own, every value in it is the admin's choice
    # (off and none included): only the default target may still be filled in.
    route = settings.get("default_offsite_route")
    proposed_route = (
        route_ids.get(proposal.cluster_default_route) if proposal.cluster_default_route is not None else None
    )
    if not stored and route is None and proposed_route is not None:
        route = fill["default_offsite_route"] = proposed_route
    fleecing = settings.get("default_fleecing") or ""
    if not stored and not fleecing and proposal.cluster_default_fleecing in fleecing_candidates(pve_storages):
        fleecing = fill["default_fleecing"] = proposal.cluster_default_fleecing
    node_fill = {
        node: value
        for node, value in proposal.node_fleecing.items()
        if not stored
        and node in node_names
        and stored_nodes.get(node) is None
        and (value == "" or value in fleecing_candidates(pve_storages, node))
    }
    return Defaults(storage, route, fleecing, fill, node_fill)


def target_host(target: Mapping[str, Any], hosts: Mapping[int, str]) -> str:
    """The registered PBS behind a PVE storage, else the server the storage names."""
    return hosts.get(target.get("pbs_id")) or job_view.pbs_host("//" + str(target.get("server") or ""))


def cluster_routes(
    cluster_id: int,
    in_use: Collection[int | None] = (),
    connections: list[dict[str, Any]] | None = None,
    targets: list[dict[str, Any]] | None = None,
    routes: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The routes of this cluster: copies of a datastore it backs up to, plus
    the routes in `in_use` (what the cluster default or a guest uses already).
    Rows already read can be passed in."""
    hosts = pbs_hosts(connections)
    targets = db.list_pve_pbs_targets(cluster_id) if targets is None else targets
    sources = {(target_host(t, hosts), t["datastore"]) for t in targets}
    return [
        r
        for r in (db.list_conductor_routes() if routes is None else routes)
        if (r["src_host"], r["src_store"]) in sources or r["id"] in in_use
    ]


_ROUTE_KEY = ("src_host", "src_store", "src_ns", "dst_host", "dst_store", "dst_ns")


def route_key(route: Mapping[str, Any]) -> tuple:
    return tuple(route[k] for k in _ROUTE_KEY)


def guest_fields(
    proposed: Mapping[str, Any], default_storage: str | None, default_route: int | None, route_id: int | None
) -> dict[str, Any]:
    """What taking the proposal over changes for one guest (empty: it already is so).
    `route_id` is the stored id of the proposed route (None: none proposed, or not stored yet)."""
    fields: dict[str, Any] = {}
    if proposed["storage"] != default_storage:
        fields |= {"c_backup": "storage", "c_storage": proposed["storage"]}
    if proposed["cadence"] != "daily":
        fields["c_cadence"] = proposed["cadence"]
    if proposed["route"] is not None:
        if route_id != default_route or route_id is None:
            fields |= {"c_offsite": "route", "c_route_id": route_id}
    elif default_route is not None:
        fields["c_offsite"] = "none"
    return fields


def classify(
    proposal: Proposal,
    policies: Mapping[int, dict[str, Any]],
    storages: set[str],
    default_storage: str | None,
    default_route: int | None,
    route_ids: Mapping[int, int | None],
) -> dict[int, tuple[str, dict[str, Any]]]:
    """vmid -> (kind, fields): "kept" (own settings), "conflict" (several or
    no PBS storage), "open" (apply would write `fields`) or "done" (already so)."""
    result: dict[int, tuple[str, dict[str, Any]]] = {}
    for vmid, proposed in proposal.guests.items():
        if has_settings(policies.get(vmid)):
            result[vmid] = ("kept", {})
        elif proposed["conflict"] or proposed["storage"] not in storages:
            result[vmid] = ("conflict", {})
        else:
            route_id = route_ids.get(proposed["route"]) if proposed["route"] is not None else None
            fields = guest_fields(proposed, default_storage, default_route, route_id)
            result[vmid] = ("open" if fields else "done", fields)
    return result


@dataclass(frozen=True)
class Applied:
    applied: int  # guests written
    conflicts: int  # skipped: the jobs write to several storages (or one that is no PBS storage)
    kept: int  # skipped: the guest has settings of its own


def apply(cluster_id: int) -> Applied:
    cluster = db.get_conductor_cluster(cluster_id)
    stored = db.has_conductor_cluster(cluster_id)
    guests = {g["vmid"]: g for g in db.list_cluster_guests(cluster_id) if not g.get("gone")}  # L9
    targets = db.list_pve_pbs_targets(cluster_id)
    storages = {t["storage_id"] for t in targets}
    proposal = build(cluster_id, list(guests.values()), targets)
    policies = db.list_guest_conductor(cluster_id)

    host_of = pbs_hosts()
    route_ids = {index: db.upsert_conductor_route(**route) for index, route in enumerate(proposal.routes)}
    for ns in proposal.namespaces:
        host = host_of.get(ns["pbs_id"])
        if not host:
            continue
        row = db.get_conductor_namespace(host, ns["store"], ns["ns"])
        # A namespace set to "do not prune" is a setting of its own: never filled in.
        if row is None or not (row["retention_daily"] or row["retention_weekly"] or row.get("no_prune")):
            db.set_conductor_namespace(host, ns["store"], ns["ns"], ns["retention"], None)

    nodes = {n["name"]: n["id"] for n in db.list_nodes(cluster_id)}
    chosen = defaults(
        cluster,
        db.get_conductor_node_fleecing(cluster_id),
        proposal,
        storages,
        route_ids,
        db.list_pve_storages(cluster_id),
        nodes,
        stored,
    )
    if chosen.fill:
        db.set_conductor_cluster(cluster_id, **chosen.fill)
    for node, value in chosen.node_fill.items():
        db.set_conductor_node(nodes[node], value)

    kinds = classify(proposal, policies, storages, chosen.storage, chosen.route, route_ids)
    applied = conflicts = kept = 0
    for vmid, (kind, fields) in kinds.items():
        if vmid not in guests:
            continue
        if kind == "kept":
            kept += 1
        elif kind == "conflict":
            conflicts += 1
        elif kind == "open":
            db.upsert_guest_conductor(guests[vmid]["id"], **fields)
            applied += 1
    return Applied(applied, conflicts, kept)
