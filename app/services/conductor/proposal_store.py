"""The proposal of a cluster (from its scheduled jobs) and writing it down.

`propose` (prefill.py) is pure; this module feeds it from the database and
applies the part the operator accepts: guests without a conflict and without
settings of their own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app import db
from app.services import job_view, topology_store
from app.services.conductor.prefill import Proposal, propose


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
    )


def pbs_hosts(connections: list[dict[str, Any]] | None = None) -> dict[int, str]:
    """pbs_id → canonical host of every registered PBS connection."""
    return {c["id"]: job_view.pbs_host(c["api_url"]) for c in connections or db.list_pbs_connections()}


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


@dataclass(frozen=True)
class Applied:
    applied: int  # guests taken over (or already as proposed)
    conflicts: int  # skipped: the jobs write to several storages (or one that is no PBS storage)
    kept: int  # skipped: the guest has settings of its own


def apply(cluster_id: int) -> Applied:
    cluster = db.get_conductor_cluster(cluster_id)
    guests = {g["vmid"]: g for g in db.list_cluster_guests(cluster_id)}
    targets = db.list_pve_pbs_targets(cluster_id)
    storages = {t["storage_id"] for t in targets}
    proposal = build(cluster_id, list(guests.values()), targets)
    policies = db.list_guest_conductor(cluster_id)

    default_storage = cluster.get("default_storage")
    if not default_storage and proposal.cluster_default_storage in storages:
        default_storage = proposal.cluster_default_storage
        db.set_conductor_cluster(cluster_id, default_storage=default_storage)

    host_of = pbs_hosts()
    route_ids = {index: db.upsert_conductor_route(**route) for index, route in enumerate(proposal.routes)}
    for ns in proposal.namespaces:
        host = host_of.get(ns["pbs_id"])
        if host and db.get_conductor_namespace(host, ns["store"], ns["ns"]) is None:
            db.set_conductor_namespace(host, ns["store"], ns["ns"], ns["retention"], None)

    default_route = cluster.get("default_offsite_route")
    applied = conflicts = kept = 0
    for vmid, proposed in proposal.guests.items():
        if vmid not in guests:
            continue
        if has_settings(policies.get(vmid)):
            kept += 1
            continue
        if proposed["conflict"] or proposed["storage"] not in storages:
            conflicts += 1
            continue
        fields: dict[str, Any] = {}
        if proposed["storage"] != default_storage:
            fields |= {"c_backup": "storage", "c_storage": proposed["storage"]}
        if proposed["cadence"] != "daily":
            fields["c_cadence"] = proposed["cadence"]
        route_id = route_ids.get(proposed["route"]) if proposed["route"] is not None else None
        if route_id is not None and route_id != default_route:
            fields |= {"c_offsite": "route", "c_route_id": route_id}
        elif route_id is None and default_route is not None:
            fields["c_offsite"] = "none"
        if fields:
            db.upsert_guest_conductor(guests[vmid]["id"], **fields)
        applied += 1
    return Applied(applied, conflicts, kept)
