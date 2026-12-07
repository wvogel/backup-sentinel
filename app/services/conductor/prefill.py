"""A proposal for the conductor settings, derived from today's scheduled jobs
(pure: no DB, no network).

The operator says per guest where it is backed up, how often and whether it
gets an offsite copy; `propose` spares the typing by reading what the PVE
backup jobs and the PBS prune/sync jobs already do.

Routes need a pull sync job with a `remote` (a local sync without one yields no
route) whose source PBS is registered: a connection id in the topology and a
`pbs_id` on the cluster's target row. Otherwise the route is dropped.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.services.schedule import classify_schedule

# settings.MARK (not imported: settings -> validate -> prefill would be a cycle); a test keeps them equal
OWN_MARK = "backup-sentinel"

KEEP_KEYS = ("keep-last", "keep-hourly", "keep-daily", "keep-weekly", "keep-monthly", "keep-yearly")


@dataclass(frozen=True)
class Proposal:
    """What the jobs of today say.

    `cluster_default_storage`: the storage most guests (no templates, no
    conflict) are proposed for; a tie goes to the alphabetically first, None
    when no guest has one.
    `guests`: vmid -> {"storage", "cadence", "route", "conflict"}. Only guests a
    job covers are listed (the others follow the cluster default). `storage`
    is None when jobs write to several storages and not exactly one is daily;
    `conflict` then lists those storages (sorted), else it is []. `route` is
    the index into `routes` of the offsite copy of the guest, or None (routes
    have no id before they are stored).
    `routes`: conductor_route rows (src_host, src_store, src_ns, dst_host,
    dst_store, dst_ns, remote_name) from enabled pull sync jobs whose source is
    a datastore/namespace the cluster backs up to.
    `namespaces`: {"pbs_id", "store", "ns", "retention"} from enabled prune
    jobs; retention keeps PBS's keep-* names (ints).
    `cluster_default_route`: index into `routes` of the route most guests (no
    templates, no conflict) would use; None when most use none (a tie goes to
    the first route, not to none).
    `cluster_default_fleecing`: the fleecing storage most enabled PVE backup
    jobs use, "" when most have none (a tie stays "", between storages the
    alphabetically first wins).
    `node_fleecing`: node name -> fleecing storage ("" = off) for nodes whose
    own (node-restricted) jobs differ from the cluster default."""

    cluster_default_storage: str | None
    guests: dict[int, dict[str, Any]] = field(default_factory=dict)
    routes: list[dict[str, Any]] = field(default_factory=list)
    namespaces: list[dict[str, Any]] = field(default_factory=list)
    cluster_default_route: int | None = None
    cluster_default_fleecing: str = ""
    node_fleecing: dict[str, str] = field(default_factory=dict)


def _rows(items: Iterable[Any] | None) -> list[Mapping[str, Any]]:
    return [item for item in items or [] if isinstance(item, Mapping)]


def _raw(job: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = job.get("raw")
    return raw if isinstance(raw, Mapping) else {}


def _enabled(job: Mapping[str, Any]) -> bool:
    return job.get("enabled") is not False and job.get("enabled") != 0


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except TypeError, ValueError:
        return None


def _group_id(vm: Mapping[str, Any]) -> str:
    return f"{'ct' if vm.get('guest_type') == 'lxc' else 'vm'}/{vm['vmid']}"


def _matches(entry: str, group: str) -> bool | None:
    """Whether a filter entry (without include/exclude) matches the group; None
    when it is not a filter PBS knows."""
    kind, _, value = entry.partition(":")
    if kind == "group":
        return value == group
    if kind == "type":
        return group.partition("/")[0] == value
    if kind == "regex":
        try:
            return re.search(value, group) is not None
        except re.error:
            return False
    return None


def _group_included(group_filter: Any, group: str) -> bool:
    """PBS group-filter: a group passes with at least one include (or none at
    all) and no exclude matching it."""
    entries = [group_filter] if isinstance(group_filter, str) else list(group_filter or [])
    includes: list[bool] = []
    for entry in (e.strip() for e in entries if isinstance(e, str)):
        exclude = entry.startswith("exclude:")
        body = entry.removeprefix("exclude:").removeprefix("include:")
        hit = _matches(body, group)
        if hit is None:
            continue
        if exclude:
            if hit:
                return False
        else:
            includes.append(hit)
    return not includes or any(includes)


def _guests(vms: list[Mapping[str, Any]], pve_jobs: list[Mapping[str, Any]]) -> dict[int, dict[str, Any]]:
    known = {vm["vmid"] for vm in vms if isinstance(vm.get("vmid"), int)}
    cadences: dict[int, dict[str, set[str]]] = {}
    for job in pve_jobs:
        storage = str(job.get("storage") or "")
        if job.get("kind") != "backup" or not _enabled(job) or not storage:
            continue
        cadence = classify_schedule(str(job.get("schedule") or ""))
        vmids = job.get("vmids")
        for vmid in vmids if isinstance(vmids, list | tuple | set) else []:
            if vmid in known:
                cadences.setdefault(vmid, {}).setdefault(storage, set()).add(cadence)
    guests = {}
    for vmid, by_storage in sorted(cadences.items()):
        daily = sorted(s for s, c in by_storage.items() if "daily" in c)
        if len(by_storage) == 1:
            storage, conflict = next(iter(by_storage)), []
        else:
            storage, conflict = (daily[0] if len(daily) == 1 else None), sorted(by_storage)
        cadence = "daily" if daily else "weekly"
        guests[vmid] = {"storage": storage, "cadence": cadence, "route": None, "conflict": conflict}
    return guests


def _under(ns: str, parent: str) -> bool:
    return not parent or ns == parent or ns.startswith(parent + "/")


def _routes(
    vms: list[Mapping[str, Any]],
    guests: dict[int, dict[str, Any]],
    pbs_jobs: list[Mapping[str, Any]],
    pbs_targets: list[Mapping[str, Any]],
    topology: Mapping[str, Any] | None,
    pbs_hosts: Mapping[int, str],
) -> list[dict[str, Any]]:
    topology = topology if isinstance(topology, Mapping) else {}
    stores = {
        str(store.get("id")): group.get("conn_id")
        for column in topology.get("columns") or []
        for group in column or []
        for store in group.get("stores") or []
    }
    edges = _rows(topology.get("edges"))
    targets = {str(t.get("storage_id")): t for t in pbs_targets if t.get("storage_id")}
    vm_by_id = {vm["vmid"]: vm for vm in vms if "vmid" in vm}
    routes: list[dict[str, Any]] = []
    route_of: dict[tuple, int] = {}
    for job in pbs_jobs:
        if job.get("kind") != "sync" or not _enabled(job):
            continue
        raw = _raw(job)
        if str(raw.get("sync-direction") or "pull") != "pull" or not raw.get("remote"):
            continue
        # stage 4: Backup Sentinel's own pull slot and emergency sync jobs are no route of their own
        if str(raw.get("id") or job.get("job_id") or "").startswith("bs-") and str(
            raw.get("comment") or job.get("comment") or ""
        ).startswith(OWN_MARK):
            continue
        owner = _int(job.get("owner_id", job.get("pbs_id")))
        dst_host = pbs_hosts.get(owner) if owner is not None else None
        edge = next(
            (
                e
                for e in edges
                if e.get("kind") == "sync"
                and e.get("job_id") == job.get("job_id")
                and (e.get("pbs_id") == owner or (dst_host and pbs_hosts.get(e.get("pbs_id")) == dst_host))
            ),
            None,
        )
        src_pbs = stores.get(str(edge.get("from"))) if edge else None
        src_host = pbs_hosts.get(src_pbs) if src_pbs is not None else None
        src_store, src_ns = str(raw.get("remote-store") or ""), str(raw.get("remote-ns") or "")
        if not (dst_host and src_host and src_store):
            continue
        if not any(
            pbs_hosts.get(t.get("pbs_id")) == src_host
            and t.get("datastore") == src_store
            and (_under(src_ns, str(t.get("namespace") or "")) or _under(str(t.get("namespace") or ""), src_ns))
            for t in targets.values()
        ):
            continue
        key = (src_host, src_store, src_ns, dst_host, str(job.get("store") or ""), str(job.get("ns") or ""))
        if key not in route_of:
            route_of[key] = len(routes)
            routes.append(
                {
                    "src_host": src_host,
                    "src_store": src_store,
                    "src_ns": src_ns,
                    "dst_host": dst_host,
                    "dst_store": key[4],
                    "dst_ns": key[5],
                    "remote_name": str(raw.get("remote") or ""),
                }
            )
        index = route_of[key]
        for vmid, guest in guests.items():
            target = targets.get(str(guest["storage"]))
            vm = vm_by_id.get(vmid)
            if guest["route"] is not None or not target or not vm:
                continue
            if (
                pbs_hosts.get(target.get("pbs_id")) == src_host
                and target.get("datastore") == src_store
                and _under(str(target.get("namespace") or ""), src_ns)
                and _group_included(raw.get("group-filter"), _group_id(vm))
            ):
                guest["route"] = index
    return routes


def _namespaces(pbs_jobs: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result: dict[tuple, dict[str, Any]] = {}
    for job in pbs_jobs:
        if job.get("kind") != "prune" or not _enabled(job):
            continue
        raw = _raw(job)
        retention = {k: n for k in KEEP_KEYS if (n := _int(raw.get(k))) is not None and n > 0}
        owner = _int(job.get("owner_id", job.get("pbs_id")))
        if not retention or owner is None:
            continue
        key = (owner, str(job.get("store") or ""), str(job.get("ns") or ""))
        result.setdefault(key, {"pbs_id": key[0], "store": key[1], "ns": key[2], "retention": retention})
    return list(result.values())


_TRUE = {"1", "true", "yes", "on"}


def parse_fleecing(value: Any) -> str:
    """The storage a job's `fleecing` setting names, "" when fleecing is off or
    the value says nothing usable. PVE writes it as a property string
    (`enabled=1,storage=local-zfs`, the key `enabled` may be left out of a leading `1,storage=x`); a mapping is read the same way. Never raises."""
    try:
        if isinstance(value, Mapping):
            props = {str(k).strip().lower(): str(v).strip() for k, v in value.items()}
        elif isinstance(value, str):
            props = {}
            for index, part in enumerate(value.split(",")):
                key, separator, text = part.partition("=")
                if separator:
                    props[key.strip().lower()] = text.strip()
                elif index == 0 and key.strip():
                    props["enabled"] = key.strip()  # `enabled` is the default key: `1,storage=x`
        else:
            return ""
        return props.get("storage", "") if props.get("enabled", "").lower() in _TRUE else ""
    except Exception:
        return ""


def _majority(values: Iterable[str]) -> str:
    """The most common value; a tie that includes "" stays "", else the first by name."""
    counted = Counter(values)
    if not counted:
        return ""
    top = max(counted.values())
    tied = sorted(v for v, n in counted.items() if n == top)
    return "" if "" in tied else tied[0]


def _fleecing(pve_jobs: list[Mapping[str, Any]]) -> tuple[str, dict[str, str]]:
    jobs = [j for j in pve_jobs if j.get("kind") == "backup" and _enabled(j)]
    default = _majority(parse_fleecing(_raw(j).get("fleecing")) for j in jobs)
    by_node: dict[str, list[str]] = {}
    for job in jobs:
        node = str(job.get("node") or "").strip()
        if node:
            by_node.setdefault(node, []).append(parse_fleecing(_raw(job).get("fleecing")))
    nodes = {node: value for node, values in sorted(by_node.items()) if (value := _majority(values)) != default}
    return default, nodes


def _default_route(guests: dict[int, dict[str, Any]], templates: set[Any]) -> int | None:
    counted = Counter(g["route"] for vmid, g in guests.items() if not g["conflict"] and vmid not in templates)
    if not counted:
        return None
    top = max(counted.values())
    tied = [route for route, n in counted.items() if n == top and route is not None]
    return min(tied, default=None)


def propose(
    vms: Iterable[Mapping[str, Any]],
    pve_jobs: Iterable[Mapping[str, Any]],
    pbs_jobs: Iterable[Mapping[str, Any]],
    pbs_targets: Iterable[Mapping[str, Any]],
    topology: Mapping[str, Any] | None,
    pbs_hosts: Mapping[int, str] | None = None,
) -> Proposal:
    """`pbs_hosts` (pbs_id -> canonical host, app.services.job_view.pbs_host)
    names the servers in the routes; without it no route can be proposed."""
    vm_rows, pve, pbs, targets = _rows(vms), _rows(pve_jobs), _rows(pbs_jobs), _rows(pbs_targets)
    guests = _guests(vm_rows, pve)
    routes = _routes(vm_rows, guests, pbs, targets, topology, pbs_hosts or {})
    templates = {vm.get("vmid") for vm in vm_rows if vm.get("is_template")}
    counted = Counter(
        g["storage"] for vmid, g in guests.items() if g["storage"] and not g["conflict"] and vmid not in templates
    )
    top = max(counted.values(), default=0)
    default = min((s for s, n in counted.items() if n == top), default=None)
    fleecing, node_fleecing = _fleecing(pve)
    return Proposal(
        default, guests, routes, _namespaces(pbs), _default_route(guests, templates), fleecing, node_fleecing
    )
