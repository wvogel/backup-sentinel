"""What the cluster page shows of the conductor settings: the plan per guest,
the proposal from the existing jobs, the datastore dialogs (DB reads in a
fixed number of queries; no per-guest queries)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import db
from app.i18n import t
from app.services import pbs_topology, topology_store
from app.services.conductor import proposal_store, validate
from app.services.conductor.prefill import KEEP_KEYS
from app.services.conductor.settings import (
    DAILY_DEFAULT,
    DEFAULT_WINDOWS,
    OFFSITE_DEFAULT,
    WEEKLY_DEFAULT,
    GuestPlan,
    resolve_guest,
    resolve_retention,
)
from app.services.conductor.storages import fleecing_candidates

DEFAULT_CYCLE = [4, "18:00"]  # Friday evening


def _side(names: Mapping[str, str], host: str, store: str, ns: str) -> str:
    """`<PBS name>/<store>[/<ns>]`: the name the diagram shows, the host when none is known."""
    return f"{names.get(host) or host}/{store}" + (f"/{ns}" if ns else "")


def route_label(route: Mapping[str, Any], names: Mapping[str, str]) -> str:
    src = _side(names, route["src_host"], route["src_store"], route["src_ns"])
    return f"{src} → {_side(names, route['dst_host'], route['dst_store'], route['dst_ns'])}"


def _hhmm(value: Any) -> str:
    return value.strftime("%H:%M") if hasattr(value, "strftime") else str(value)[:5]


def resolve_plans(
    vm_rows: list[dict[str, Any]],
    policies: Mapping[int, dict[str, Any]],
    settings: Mapping[str, Any],
    node_fleecing: Mapping[str, str | None],
    storages: set[str],
) -> dict[int, GuestPlan]:
    """vmid → the guest's resolved plan (pure; the page and the observer
    resolve guests the same way)."""
    plans = {}
    for row in vm_rows:
        node = {"fleecing": node_fleecing[row["node_name"]]} if row["node_name"] in node_fleecing else None
        plans[row["vmid"]] = resolve_guest(
            {"is_template": row.get("is_template")}, policies.get(row["vmid"]), settings, node, storages
        )
    return plans


def load_plans(
    cluster_id: int, vm_rows: list[dict[str, Any]], settings: Mapping[str, Any] | None = None
) -> tuple[dict[int, GuestPlan], list[dict[str, Any]]]:
    """(vmid → plan, the cluster's PBS storages) from the database, in four queries."""
    settings = settings if settings is not None else db.get_conductor_cluster(cluster_id)
    targets = db.list_pve_pbs_targets(cluster_id)
    plans = resolve_plans(
        vm_rows,
        db.list_guest_conductor(cluster_id),
        settings,
        db.get_conductor_node_fleecing(cluster_id),
        {t["storage_id"] for t in targets},
    )
    return plans, targets


def _guest_plans(
    vm_rows: list[dict[str, Any]],
    policies: dict[int, dict[str, Any]],
    settings: dict[str, Any],
    node_fleecing: dict[str, str | None],
    storages: set[str],
    routes: dict[int, dict[str, Any]],
    kinds: dict[int, tuple[str, dict[str, Any]]],
    proposal: Any,
    names: Mapping[str, str],
) -> dict[int, dict[str, Any]]:
    plans = {}
    resolved = resolve_plans(vm_rows, policies, settings, node_fleecing, storages)
    for row in vm_rows:
        policy = policies.get(row["vmid"])
        plan = resolved[row["vmid"]]
        route = routes.get(plan.route_id) if plan.route_id else None
        own = proposal_store.has_settings(policy)
        conflict = []
        if kinds.get(row["vmid"], ("",))[0] == "conflict":
            proposed = proposal.guests[row["vmid"]]
            conflict = proposed["conflict"] or [proposed["storage"] or "–"]
        offsite = _side(names, route["dst_host"], route["dst_store"], route["dst_ns"]) if route else None
        plans[row["vmid"]] = {
            "backup": plan.backup,
            "storage": plan.storage,
            "weekly": plan.cadence == "weekly",
            "offsite": offsite,
            "problem": plan.problem,
            "conflict": conflict,
            "muted": not own,
            "tip": _plan_tip(plan, offsite, conflict),
        }
    return plans


def _plan_tip(plan: Any, offsite: str | None, conflict: list[str]) -> str:
    """The whole plan as one text (the compact form of the cell shows nothing else)."""
    if conflict:
        return t("conductor.conflict_tip", storages=", ".join(conflict))
    if not plan.backup:
        return t("conductor.no_backup")
    parts = [plan.storage or "–"]
    if plan.cadence == "weekly":
        parts.append(t("conductor.weekly"))
    text = " · ".join(parts)
    if offsite:
        text += f" → {offsite}"
    if plan.problem:
        text += f" · {t('conductor.problem_' + plan.problem)}"
    return text


def _datastores(
    topology: Mapping[str, Any],
    connections: list[dict[str, Any]],
    routes: list[dict[str, Any]],
    names: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """Per datastore of the diagram that sits on a PBS of this cluster: its
    settings, the namespaces backups or pulls arrive in, and its routes."""
    hosts = proposal_store.pbs_hosts(connections)
    stored = {(d["pbs_host"], d["store"]): d for d in db.list_conductor_datastores()}
    ns_rows = {(n["pbs_host"], n["store"], n["ns"]): n for n in db.list_conductor_namespaces()}
    pulled_into = proposal_store.pull_targets(routes, hosts=hosts)
    arriving: dict[str, set[str]] = {}
    for edge in topology.get("edges", []):
        arriving.setdefault(edge["to"], set()).add(edge.get("to_ns") or "")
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
                        # A sync writes here (also when a guest backs up into it): offsite default.
                        "pull": (host, store, ns) in pulled_into,
                        "daily": (ns_rows.get((host, store, ns)) or {}).get("retention_daily") or {},
                        "weekly": (ns_rows.get((host, store, ns)) or {}).get("retention_weekly") or {},
                    }
                    for ns in sorted(arriving.get(ds["id"], set()))
                ]
                mine = [
                    {
                        "id": r["id"],
                        "label": route_label(r, names),
                        "windows": r["windows"] or DEFAULT_WINDOWS,
                        "cycle": r["cycle_start"] or DEFAULT_CYCLE,
                        "rate_in": r["rate_in"],
                    }
                    for r in routes
                    if (r["src_host"], r["src_store"]) == (host, store)
                    or (r["dst_host"], r["dst_store"]) == (host, store)
                ]
                # The headline names the PBS first, as the diagram's box does (its name,
                # the host when no name is known).
                pbs_name = group.get("server") or host
                result[ds["id"]] = {
                    "host": host,
                    "store": store,
                    "title": t("conductor.ds_title", pbs=pbs_name, store=store),
                    "row": row,
                    "namespaces": namespaces,
                    "routes": mine,
                }
    return result


def _fleecing_word(value: str | None) -> str:
    """How a stored fleecing value is posted back: default, off or the storage."""
    return "default" if value is None else value or "off"


def _fleecing_choice(value: str, options: list[str]) -> dict[str, Any]:
    """One fleecing select: the value shown and, when it is a storage the
    cluster no longer offers, that value (it stays selectable, marked)."""
    stale = value if value not in ("default", "off", "") and value not in options else None
    return {"value": value, "options": options, "stale": stale}


def _fleecing(
    pve_storages: list[dict[str, Any]], nodes: list[str], shown_default: str, shown_nodes: Mapping[str, str | None]
) -> dict[str, Any]:
    nodes_view = [
        {
            "name": node,
            **_fleecing_choice(_fleecing_word(shown_nodes.get(node)), fleecing_candidates(pve_storages, node)),
        }
        for node in nodes
    ]
    return {
        "default": _fleecing_choice(shown_default, fleecing_candidates(pve_storages)),
        "nodes": nodes_view,
        "nodes_open": any(n["value"] != "default" for n in nodes_view),
    }


def _guest_values(policy: Mapping[str, Any] | None) -> dict[str, Any]:
    """One guest's stored settings as the selects hold them."""
    policy = policy or {}
    backup = policy.get("c_backup") or "default"
    offsite = policy.get("c_offsite") or "default"
    return {
        "target": f"storage:{policy['c_storage']}"
        if backup == "storage" and policy.get("c_storage")
        else ("default" if backup == "storage" else backup),
        "cadence": policy.get("c_cadence") or "daily",
        "offsite": f"route:{policy['c_route_id']}"
        if offsite == "route" and policy.get("c_route_id")
        else ("default" if offsite == "route" else offsite),
        "fleecing": _fleecing_word(policy.get("c_fleecing")),
        "keep": policy.get("c_retention") or {},
    }


def _route_choices(
    cluster_id: int,
    used: set[int | None],
    connections: list[dict[str, Any]],
    targets: list[dict[str, Any]],
    route_rows: list[dict[str, Any]],
    names: Mapping[str, str],
) -> list[dict[str, Any]]:
    """The routes of this cluster as the selects offer them: copies of a datastore it backs
    up to, and whatever it already uses."""
    return [
        {"id": r["id"], "label": route_label(r, names)}
        for r in proposal_store.cluster_routes(cluster_id, used, connections, targets, route_rows)
    ]


def _default_labels(
    settings: Mapping[str, Any], routes: Mapping[int, Mapping[str, Any]], names: Mapping[str, str]
) -> dict:
    """What "default" means in the selects, as words (None: nothing is set)."""
    default_route = routes.get(settings.get("default_offsite_route"))
    return {
        "target": settings.get("default_storage"),
        "offsite": route_label(default_route, names) if default_route else None,
        "fleecing": settings.get("default_fleecing") or None,
    }


def _retention_defaults(
    targets: list[dict[str, Any]], hosts: Mapping[int, str]
) -> dict[str, dict[str, dict[str, int]]]:
    """What a guest keeps when it has no retention of its own, by target storage
    ("" = no target): the namespace's retention or the defaults, for daily and weekly guests."""
    ns_rows = {(n["pbs_host"], n["store"], n["ns"]): n for n in db.list_conductor_namespaces()}

    def kinds(row: Mapping[str, Any] | None) -> dict[str, dict[str, int]]:
        return {kind: resolve_retention(None, kind, row, pull_target=False) for kind in ("daily", "weekly")}

    result = {"": kinds(None)}
    for target in targets:
        key = (proposal_store.target_host(target, hosts), target["datastore"], target.get("namespace") or "")
        result[target["storage_id"]] = kinds(ns_rows.get(key))
    return result


def build(
    cluster: dict[str, Any], vm_rows: list[dict[str, Any]], topology: dict[str, Any] | None, admin: bool
) -> dict[str, Any] | None:
    """None when there is nothing to show: not an admin and the conductor is off."""
    cid = cluster["id"]
    settings = db.get_conductor_cluster(cid)
    if not admin and settings["mode"] == "off":
        return None
    stored = db.has_conductor_cluster(cid)
    connections = db.list_pbs_connections()
    pbs_names = pbs_topology.display_names(connections)
    topology = topology if topology is not None else topology_store.load(cid)
    targets = db.list_pve_pbs_targets(cid)
    storages = {t["storage_id"] for t in targets}
    pve_storages = db.list_pve_storages(cid)
    node_ids = {n["name"]: n["id"] for n in db.list_nodes(cid)}
    node_fleecing = db.get_conductor_node_fleecing(cid)
    route_rows = db.list_conductor_routes()
    routes = {r["id"]: r for r in route_rows}
    proposal = proposal_store.build(cid, vm_rows, targets, topology)
    policies = db.list_guest_conductor(cid)
    stored_routes = {proposal_store.route_key(r): r["id"] for r in route_rows}
    route_ids = {i: stored_routes.get(proposal_store.route_key(r)) for i, r in enumerate(proposal.routes)}
    chosen = proposal_store.defaults(
        settings, node_fleecing, proposal, storages, route_ids, pve_storages, node_ids, stored
    )
    kinds = proposal_store.classify(proposal, policies, storages, chosen.storage, chosen.route, route_ids)
    names = {row["vmid"]: row["vm_name"] for row in vm_rows}
    kinds = {vmid: k for vmid, k in kinds.items() if vmid in names}
    plans = _guest_plans(vm_rows, policies, settings, node_fleecing, storages, routes, kinds, proposal, pbs_names)
    conflicts = [
        {"vmid": vmid, "name": names[vmid], "storages": plan["conflict"]}
        for vmid, plan in plans.items()
        if plan["conflict"]
    ]
    open_guests = [vmid for vmid, (kind, _) in kinds.items() if kind == "open"]
    stale = settings.get("default_storage") if settings.get("default_storage") not in (None, *storages) else None
    # No row of its own yet: the selects show what the existing jobs say (nothing is written).
    prefilled = not stored and chosen.missing
    shown = (
        {
            "storage": chosen.storage,
            "route": chosen.route,
            "fleecing": chosen.fleecing,
            "nodes": {**node_fleecing, **chosen.node_fill},
        }
        if not stored
        else {
            "storage": settings.get("default_storage"),
            "route": settings.get("default_offsite_route"),
            "fleecing": settings.get("default_fleecing") or "",
            "nodes": node_fleecing,
        }
    )
    # The routes of this cluster: copies of a datastore it backs up to, and whatever it already uses.
    used = {settings.get("default_offsite_route")} | {p.get("c_route_id") for p in policies.values()}
    route_choices = _route_choices(cid, used, connections, targets, route_rows, pbs_names)
    node_of = {row["id"]: row["node_name"] for row in vm_rows}
    # What the selection dialog needs: the node of each guest and the fleecing storages each node can use.
    guest_dialog = {
        "guests": {str(row["id"]): {"node": row["node_name"]} for row in vm_rows},
        # Fleecing storages a guest on each node can use.
        "fleecing_by_node": {node: fleecing_candidates(pve_storages, node) for node in {*node_ids, *node_of.values()}},
    }
    configured = stored or settings["mode"] != "off" or any(proposal_store.has_settings(p) for p in policies.values())
    return {
        "admin": admin,
        "settings": {
            **settings,
            "start_time": _hhmm(settings["start_time"]),
            "night_end": _hhmm(settings["night_end"]),
        },
        "storages": sorted(storages),
        "routes": route_choices,
        "shown": shown,
        "prefilled": prefilled,
        "configured": configured,
        "fleecing": _fleecing(pve_storages, list(node_ids), shown["fleecing"], shown["nodes"]),
        "default_labels": _default_labels(settings, routes, pbs_names),
        "dialog": guest_dialog,
        "plans": plans,
        "conflicts": sorted(conflicts, key=lambda c: c["vmid"]),
        "proposal_open": len(open_guests),
        "run_attention": bool(admin and (open_guests or conflicts)),
        "proposal_pending": bool(open_guests) or chosen.missing,
        "stale_default_storage": stale,
        "keep_keys": KEEP_KEYS,
        "defaults": {"daily": DAILY_DEFAULT, "weekly": WEEKLY_DEFAULT, "offsite": OFFSITE_DEFAULT},
        "datastores": _datastores(topology, connections, route_rows, pbs_names),
    }


def _inferred_kind(vm: Mapping[str, Any]) -> str:
    """The cadence the jobs say (monitoring counts a guest without a job as daily)."""
    return "weekly" if vm.get("backup_kind") == "weekly" else "daily"


def _guest_form(
    vm: Mapping[str, Any],
    policy: Mapping[str, Any] | None,
    settings: Mapping[str, Any],
    nodes: list[dict[str, Any]],
    node_fleecing: Mapping[str, str | None],
    pve_storages: list[dict[str, Any]],
    storages: list[str],
    routes: Mapping[int, Mapping[str, Any]],
    route_ids: set[int],
    names: Mapping[str, str],
) -> dict[str, Any]:
    """What the guest's fields show: its stored values, what "default" means for it, and the
    stored values the choices no longer offer."""
    values = _guest_values(policy)
    override = (policy or {}).get("backup_policy_override")
    # "Automatic" (what the jobs say) is chosen unless the guest has an explicit expected kind.
    detected = _inferred_kind(vm)
    cadence = override if override in validate.CADENCES else "inferred"
    node = vm["node_name"]
    online = {n["name"] for n in nodes if n.get("status") == "online"}
    options = fleecing_candidates(pve_storages, node if node in online else None)  # as the route accepts them
    fleecing_default = (
        settings.get("default_fleecing") or "" if node_fleecing.get(node) is None else node_fleecing[node]
    )
    target_name = values["target"].partition(":")[2] if values["target"].startswith("storage:") else None
    route_id = int(values["offsite"].partition(":")[2]) if values["offsite"].startswith("route:") else None
    return {
        **values,
        "cadence": cadence,
        "detected": detected,
        "target_stale": target_name if target_name and target_name not in storages else None,
        "offsite_stale": (route_label(routes[route_id], names) if route_id in routes else str(route_id))
        if route_id and route_id not in route_ids
        else None,
        "fleecing_default": fleecing_default,
        "fleecing": _fleecing_choice(values["fleecing"], options),
        "node": node,
    }


def _summary(guest: Mapping[str, Any], labels: Mapping[str, Any], routes: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The same values in words, for the roles that may not change them."""
    off = t("conductor.fleecing_off")
    target = guest["target"]
    target_text = (
        labels["target"] or "–"
        if target == "default"
        else t("conductor.no_backup")
        if target == "none"
        else target.partition(":")[2]
    )
    offsite = guest["offsite"]
    labels_by_id = {f"route:{r['id']}": r["label"] for r in routes}
    offsite_text = (
        labels["offsite"] or t("conductor.none")
        if offsite == "default"
        else t("conductor.none")
        if offsite == "none"
        else labels_by_id.get(offsite) or guest["offsite_stale"] or "–"
    )
    fleecing = guest["fleecing"]["value"]
    fleecing_text = (
        (guest["fleecing_default"] or off) if fleecing == "default" else off if fleecing == "off" else fleecing
    )
    keep = ", ".join(f"{t('conductor.' + key)} {guest['keep'][key]}" for key in KEEP_KEYS if key in guest["keep"])
    return [
        {"label": t("conductor.target"), "value": target_text},
        {
            "label": t("conductor.cadence"),
            "value": t(
                "conductor.cadence_" + (guest["detected"] if guest["cadence"] == "inferred" else guest["cadence"])
            ),
        },
        {"label": t("conductor.offsite"), "value": offsite_text},
        {"label": t("conductor.fleecing"), "value": fleecing_text},
        {"label": t("conductor.retention"), "value": keep or t("conductor.retention_default")},
    ]


def guest_settings(cluster: dict[str, Any], vm: Mapping[str, Any], admin: bool) -> dict[str, Any] | None:
    """The settings box of ONE guest's expanded row (a few bounded reads, nothing per guest of the
    cluster). Same shape the selection dialog's fields take (`storages`, `routes`, `default_labels`,
    `keep_keys`) plus `guest`. None when there is nothing to show: not an admin and the conductor is off."""
    cid = cluster["id"]
    settings = db.get_conductor_cluster(cid)
    if not admin and settings["mode"] == "off":
        return None
    connections = db.list_pbs_connections()
    names = pbs_topology.display_names(connections)
    targets = db.list_pve_pbs_targets(cid)
    storages = sorted({t["storage_id"] for t in targets})
    policy = db.get_guest_conductor(vm["id"])
    route_rows = db.list_conductor_routes()
    used = {settings.get("default_offsite_route"), (policy or {}).get("c_route_id")}
    routes = _route_choices(cid, used, connections, targets, route_rows, names)
    by_id = {r["id"]: r for r in route_rows}
    labels = _default_labels(settings, by_id, names)
    guest = _guest_form(
        vm,
        policy,
        settings,
        db.list_nodes(cid),
        db.get_conductor_node_fleecing(cid),
        db.list_pve_storages(cid),
        storages,
        by_id,
        {r["id"] for r in routes},
        names,
    )
    retention = _retention_defaults(targets, proposal_store.pbs_hosts(connections))
    storage = guest["target"].partition(":")[2] if guest["target"].startswith("storage:") else None
    storage = settings.get("default_storage") if guest["target"] == "default" else storage
    return {
        "admin": admin,
        "vm_id": vm["id"],
        "name": vm["name"],
        "storages": storages,
        "routes": routes,
        "default_labels": labels,
        "keep_keys": KEEP_KEYS,
        "guest": guest,
        "retention": retention,
        "default_storage": settings.get("default_storage"),
        "placeholders": (retention.get(storage) or retention[""])[
            guest["detected"] if guest["cadence"] == "inferred" else guest["cadence"]
        ],
        "summary": _summary(guest, labels, routes),
    }
