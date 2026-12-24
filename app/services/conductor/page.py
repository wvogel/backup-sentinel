"""What the cluster page shows of the conductor settings: the plan per guest,
the proposal from the existing jobs, the datastore dialogs (DB reads in a
fixed number of queries; no per-guest queries)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app import db
from app.i18n import t
from app.services import pbs_topology, topology_store
from app.services.backup_status import format_duration
from app.services.conductor import (
    app_defaults,
    fleecing_storage,
    guest_names,
    light,
    pbs_release,
    planner,
    proposal_store,
    restore_timeline,
    switch_view,
)
from app.services.conductor import settings as chain
from app.services.conductor.prefill import KEEP_KEYS
from app.services.conductor.settings import GuestPlan, resolve_guest
from app.services.conductor.storages import fleecing_candidates
from app.services.conductor.storages import labels as storage_labels
from app.services.proxmox_progress import APP_TIMEZONE

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Inherit:
    """Everything the resolution chain reads below the guest, loaded once (a few single queries):
    the app defaults, the PBS rows, the namespace rows and the PBS names the diagram shows."""

    app: Mapping[str, Any]
    pbs: Mapping[str, Mapping[str, Any]]  # pbs_host -> conductor_pbs row
    ns: Mapping[tuple[str, str, str], Mapping[str, Any]]  # (pbs_host, store, ns) -> conductor_namespace row
    names: Mapping[str, str]  # pbs_host -> display name

    def label(self, source: str, host: str = "") -> str:
        """Where a value comes from, in words (the tooltip of a grey placeholder)."""
        if source == chain.PBS:
            return t("conductor.src_pbs", name=self.names.get(host) or host)
        return t(f"conductor.src_{source}")


def load_inherit(names: Mapping[str, str]) -> Inherit:
    return Inherit(
        app_defaults.load(),
        db.list_conductor_pbs(),
        {(n["pbs_host"], n["store"], n["ns"]): n for n in db.list_conductor_namespaces()},
        names,
    )


def _inherited(inh: Inherit, field: str, host: str, ds_row: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """What a datastore's empty GC interval / verify re-check age shows: its value and where it comes from."""
    resolved = chain.resolve_value(field, [(chain.NAMESPACE, ds_row), (chain.PBS, inh.pbs.get(host))], inh.app)
    return {"value": resolved.value, "title": inh.label(resolved.source, host)}


def _read_threads(host: str) -> dict[str, Any]:
    """Whether the datastore's PBS takes a verify's `read-threads` (4.1 on): the field is locked only when
    the kept release says it is older (an unread one leaves it open; the planner then sends nothing)."""
    release = pbs_release.peek(host)
    need = pbs_release.READ_THREADS_FROM
    return {
        "locked": release is not None and release < need,
        "have": f"{release[0]}.{release[1]}" if release else "",
        "need": f"{need[0]}.{need[1]}",
    }


def retention_grid(inh: Inherit, host: str, store: str, ns: str, *, pull: bool) -> dict[str, Any]:
    """One namespace's retention grid, as the Run tab and the datastore dialog show it (one macro,
    templates/_conductor_retention.html): a row for daily and weekly guests, or one row for the
    offsite copies of a namespace a sync writes into. Each row has its own values and, grey, what applies
    without them with where that comes from."""
    ns_row = inh.ns.get((host, store, ns)) or {}
    pbs_row = inh.pbs.get(host)
    rows = []
    for kind in ("offsite",) if pull else ("daily", "weekly"):
        inherited = chain.resolve_retention_sourced(
            None, None if pull else kind, None, pbs_row, inh.app, pull_target=pull
        )
        own = (
            (ns_row.get("retention_weekly") or ns_row.get("retention_daily"))
            if pull
            else ns_row.get(f"retention_{kind}")
        )
        rows.append(
            {
                "kind": kind,
                "label": t(f"conductor.ret_{kind}"),
                "own": own or {},
                # A retention of its own replaces the inherited one whole: grey values only on an empty row.
                "placeholders": {} if own else inherited.value,
                "title": "" if own else inh.label(inherited.source, host),
            }
        )
    legacy = None
    daily, weekly = ns_row.get("retention_daily") or {}, ns_row.get("retention_weekly") or {}
    if pull and daily and weekly and daily != weekly:  # set apart in an older version: saving sets both
        legacy = t("conductor.ret_legacy", daily=_keep_text(daily), weekly=_keep_text(weekly))
    no_prune = bool(ns_row.get("no_prune"))
    return {"host": host, "store": store, "ns": ns, "pull": pull, "rows": rows, "legacy": legacy, "no_prune": no_prune}


def _keep_text(keep: Mapping[str, int]) -> str:
    return ", ".join(f"{k} {v}" for k, v in keep.items())


def _side(names: Mapping[str, str], host: str, store: str, ns: str) -> str:
    """`<PBS name> / <store>[ / <ns>]`: the name the diagram shows, the host when none is known."""
    return f"{names.get(host) or host} | {store}" + (f" | {ns}" if ns else "")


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
    keep: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    keep_offsite: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    shared: Mapping[int, str] | None = None,
) -> dict[int, dict[str, Any]]:
    """`keep` / `keep_offsite` are `_retention_defaults` / `_offsite_defaults` (what a guest's own retention
    replaces, for the mark's tooltip); `shared` is vmid -> the warning of a group another cluster's guest
    claims as well."""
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
        # A retention of the guest's own is marked as such, also when it equals the default (operator's decision).
        keep_tip = keep_offsite_tip = keep_mark = keep_offsite_mark = None
        if plan.backup and plan.retention_override:
            default = ((keep or {}).get(plan.storage or "") or {}).get(plan.cadence)
            keep_tip = _keep_tip("conductor.keep_tip", plan.retention_override, default)
            keep_mark = _keep_mark(plan.retention_override, default)
        if plan.backup and route and plan.retention_offsite_override:
            default = ((keep_offsite or {}).get(str(route["id"])) or {}).get(plan.storage or "")
            keep_offsite_tip = _keep_tip("conductor.keep_tip_offsite", plan.retention_offsite_override, default)
            keep_offsite_mark = _keep_mark(plan.retention_offsite_override, default)
        shared_tip = (shared or {}).get(row["vmid"]) if plan.backup else None
        plans[row["vmid"]] = {
            "backup": plan.backup,
            "storage": plan.storage,
            "weekly": plan.cadence == "weekly",
            "hourly": (plan.hourly_every or chain.HOURLY_EVERY) if plan.cadence == "hourly" else None,  # stage 3
            "offsite": offsite,
            "problem": plan.problem,
            "conflict": conflict,
            "muted": not own,
            "tip": "\n".join(
                x for x in (_plan_tip(plan, offsite, conflict), keep_tip, keep_offsite_tip, shared_tip) if x
            ),
            "keep_mark": keep_mark,
            "keep_offsite_mark": keep_offsite_mark,
            "shared_tip": shared_tip,
        }
    return plans


def _plan_tip(plan: Any, offsite: str | None, conflict: list[str]) -> str:
    """The whole plan as text (the compact form of the cell shows nothing else): `Backup: <target> · <cadence>`,
    and on a second line `Offsite: <offsite target>` when the guest has one. Lines are joined by a newline
    (the tooltip shows them as lines; labels read them separated by ". ")."""
    if conflict:
        return t("conductor.conflict_tip", storages=", ".join(conflict))
    if not plan.backup:
        return t("conductor.no_backup")
    parts = [plan.storage or "–"]
    if plan.cadence == "weekly":
        parts.append(t("conductor.weekly"))
    elif plan.cadence == "hourly":  # stage 3 (D1)
        parts.append(cadence_text({"cadence": "hourly", "hourly_every": plan.hourly_every,
                                   "hourly_nightly": plan.hourly_nightly}))  # fmt: skip
    first = t("conductor.tip_backup", target=" · ".join(parts))
    if plan.problem:
        first += f" · {t('conductor.problem_' + plan.problem)}"
    lines = [first]
    if offsite:
        lines.append(t("conductor.tip_offsite", target=offsite))
    return "\n".join(lines)


def _gc_times() -> dict[tuple[str, str], dict[str, Any]]:
    """(pbs_host, store) -> `ds_health.gc_times` by the last tick's state, for the datastores it could read;
    {} before the first tick (the tooltip then says nothing about the GC)."""
    try:
        from app.services.conductor import ds_health, engine  # the engine reaches this module

        state = engine.last_state()
        if state is None:
            return {}
        return {d.key: ds_health.gc_times(state, d) for d in state.datastores if d.known}
    except Exception:
        logger.warning("The GC times could not be worked out", exc_info=True)
        return {}


def _gc_now(row: Mapping[str, Any], times: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The box "Garbage Collection" of an active datastore's dialog (None for any other): the last GC, what
    comes next and the request "GC jetzt". `asked` is the open request by the stored row (the last tick may
    not know it yet: then `wait` is None and the box only says it was asked for)."""
    if row.get("mode") != "active":
        return None
    from app.services.conductor import gc_request

    times = times or {}
    asked = gc_request.open_request(row.get("gc_requested_at"), times.get("last"), datetime.now(UTC))
    return {
        "known": bool(times),
        "last": times.get("last"),
        "running": bool(times.get("running")),
        "next": times.get("next"),
        "hold": times.get("hold"),
        "asked": asked,
        "wait": times.get("wait") if asked and times.get("requested") else None,
    }


def _datastores(
    topology: Mapping[str, Any],
    connections: list[dict[str, Any]],
    routes: list[dict[str, Any]],
    names: Mapping[str, str],
    inh: Inherit,
) -> dict[str, dict[str, Any]]:
    """Per datastore of the diagram that sits on a PBS of this cluster: its
    settings, the namespaces backups or pulls arrive in, and its routes."""
    from app.services.conductor import takeover_view  # (it reaches readiness, which imports this module)

    hosts = proposal_store.pbs_hosts(connections)
    stored = {(d["pbs_host"], d["store"]): d for d in db.list_conductor_datastores()}
    pve_left = _pve_left()
    undo: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in db.list_open_takeovers():
        undo.setdefault((item["pbs_host"], item["store"]), []).append(item)
    pulled_into = proposal_store.pull_targets(routes, hosts=hosts)
    gc_times = _gc_times()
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
                # A sync writes into a namespace (also when a guest backs up into it): the offsite retention.
                namespaces = [
                    retention_grid(inh, host, store, ns, pull=(host, store, ns) in pulled_into)
                    for ns in sorted(arriving.get(ds["id"], set()))
                ]
                mine = [
                    {
                        "id": r["id"],
                        "label": route_label(r, names),
                        "windows": r["windows"] or inherited_windows(inh),
                        "windows_inherited": not r["windows"],
                        "windows_title": inh.label(chain.resolve_route_value("windows", None, inh.app).source),
                        "cycle": r["cycle_start"] or inherited_cycle(inh),
                        "cycle_inherited": not r["cycle_start"],
                        "cycle_title": inh.label(chain.resolve_route_value("cycle_start", None, inh.app).source),
                        "rate_in": r["rate_in"],
                        # --- stage 4: offsite --- the route's own switch (off / Dry-Run / active)
                        "switch": _route_switch(r),
                        # --- end stage 4 ---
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
                    "gc": _inherited(inh, "gc_interval_days", host),
                    "gc_times": gc_times.get((host, store)),  # last and next GC, for the diagram's tooltip
                    "gc_now": _gc_now(row, gc_times.get((host, store))),
                    "verify": _inherited(inh, "verify_recheck_days", host),
                    "verify_every": _inherited(inh, "verify_every_days", host),
                    "read_threads": _read_threads(host),
                    "namespaces": namespaces,
                    "routes": mine,
                    "takeover": takeover_view.dialog_state(
                        row, undo.get((host, store), []), pve_left.get((host, store), [])
                    ),
                }
    return result


# --- stage 4: offsite ---
def _route_switch(route: Mapping[str, Any]) -> dict[str, Any] | None:
    from app.services.conductor import route_view  # imported here: it reaches the engine, which imports this

    try:
        return route_view.route_switch(route, datetime.now(UTC))
    except Exception:
        logger.exception("Conductor: switch of route %s unreadable", route.get("id"))
        return None


# --- end stage 4 ---


def _pve_left() -> dict[tuple[str, str], list[dict[str, Any]]]:
    """What Backup Sentinel switched off in PVE, per datastore its clusters back up into (the hand-back dialogs), read
    once per page."""
    from app.services.conductor import pve_retention  # it reaches pve_prune, which imports this module

    try:
        return pve_retention.by_datastore()
    except Exception:
        logger.exception("The PVE retention rows could not be read")
        return {}


def inherited_windows(inh: Inherit) -> list[dict]:
    return chain.resolve_route_value("windows", None, inh.app).value


def inherited_cycle(inh: Inherit) -> list:
    return chain.resolve_route_value("cycle_start", None, inh.app).value


def _pbs_dialogs(topology: Mapping[str, Any], hosts: Mapping[int, str], inh: Inherit) -> dict[int, dict[str, Any]]:
    """Per registered PBS box of the diagram (by connection id): the dialog of its defaults for all its
    datastores. Keyed by the canonical host; boxes of one PBS show the same values."""
    result: dict[int, dict[str, Any]] = {}
    for column in topology.get("columns", []):
        for group in column:
            conn_id = group.get("conn_id")
            host = hosts.get(conn_id)
            if not host:
                continue
            name = group.get("server") or host
            row = inh.pbs.get(host) or db.pbs_defaults(host)  # the rows are loaded: no query per box
            rows = []
            for kind in ("daily", "weekly", "offsite"):
                inherited = chain.resolve_retention_sourced(
                    None, None if kind == "offsite" else kind, None, None, inh.app, pull_target=kind == "offsite"
                )
                rows.append(
                    {
                        "kind": kind,
                        "label": t(f"conductor.ret_{kind}"),
                        "own": row.get(f"retention_{kind}") or {},
                        "placeholders": {} if row.get(f"retention_{kind}") else inherited.value,
                        "title": "" if row.get(f"retention_{kind}") else inh.label(inherited.source),
                    }
                )
            inherited_pulls = chain.resolve_pulls(None, inh.app)
            inherited_link = chain.resolve_link_pulls(None, inh.app)
            inherited_line = chain.resolve_line(None, inh.app)
            result[conn_id] = {
                "host": host,
                "title": t("conductor.pbs_title", pbs=name),
                "row": row,
                "pulls": {"value": inherited_pulls.value, "title": inh.label(inherited_pulls.source)},
                "link_pulls": {"value": inherited_link.value, "title": inh.label(inherited_link.source)},
                "line": {"value": inherited_line.value, "title": inh.label(inherited_line.source)},
                "gc": _app_only(inh, "gc_interval_days"),
                "verify": _app_only(inh, "verify_recheck_days"),
                "verify_every": _app_only(inh, "verify_every_days"),
                "grid": {"rows": rows},
            }
    return result


def _app_only(inh: Inherit, field: str) -> dict[str, Any]:
    """What an empty field of the PBS dialog shows: no PBS level above the PBS, so the app's value or the built-in."""
    resolved = chain.resolve_value(field, [], inh.app)
    return {"value": resolved.value, "title": inh.label(resolved.source)}


def _fleecing_word(value: str | None) -> str:
    """How a stored fleecing value is posted back: default, off or the storage."""
    return "default" if value is None else value or "off"


def _fleecing_choice(value: str, options: list[str], labels: Mapping[str, str] | None = None) -> dict[str, Any]:
    """One fleecing select: the value shown and, when it is a storage the
    cluster no longer offers, that value (it stays selectable, marked). `labels`: what an option reads
    where its id alone does not say it ("local-lvm | pve/data", storages.labels)."""
    stale = value if value not in ("default", "off", "") and value not in options else None
    return {"value": value, "options": options, "stale": stale, "labels": dict(labels or {})}


def _fleecing(
    pve_storages: list[dict[str, Any]],
    nodes: list[str],
    shown_default: str,
    shown_nodes: Mapping[str, str | None],
    guest_values: Iterable[str | None] = (),
) -> dict[str, Any]:
    labels = storage_labels(pve_storages)
    nodes_view = [
        {
            "name": node,
            **_fleecing_choice(_fleecing_word(shown_nodes.get(node)), fleecing_candidates(pve_storages, node), labels),
        }
        for node in nodes
    ]
    return {
        "default": _fleecing_choice(shown_default, fleecing_candidates(pve_storages), labels),
        "nodes": nodes_view,
        "nodes_open": any(n["value"] != "default" for n in nodes_view),
        # the fleecing storages in use that preallocate their images (a backup of a large disk aborts on them)
        "warnings": fleecing_storage.warnings(
            pve_storages, fleecing_storage.used(shown_default, shown_nodes, guest_values)
        ),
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
        "hourly_every": policy.get("c_hourly_every") or chain.HOURLY_EVERY,  # stage 3 (D1/D2)
        "hourly_nightly": policy.get("c_hourly_nightly") is not False,
        "offsite": f"route:{policy['c_route_id']}"
        if offsite == "route" and policy.get("c_route_id")
        else ("default" if offsite == "route" else offsite),
        "fleecing": _fleecing_word(policy.get("c_fleecing")),
        "keep": policy.get("c_retention") or {},
        "keep_offsite": policy.get("c_retention_offsite") or {},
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
    targets: list[dict[str, Any]], hosts: Mapping[int, str], inh: Inherit, pulled_into: set[tuple[str, str, str]]
) -> dict[str, dict[str, dict[str, Any]]]:
    """What a guest keeps when it has no retention of its own, by target storage ("" = no target):
    the namespace's retention or what it inherits, for daily and weekly guests, each with the words
    for where it comes from."""

    def kinds(host: str, key: tuple[str, str, str] | None) -> dict[str, dict[str, Any]]:
        pull = key in pulled_into
        ns_row = inh.ns.get(key) if key else None
        no_prune = bool(ns_row and ns_row.get("no_prune"))  # nothing applies there, not even a guest's own
        result = {}
        for kind in ("daily", "weekly", "hourly"):  # an hourly guest resolves like a daily one (D3)
            # under "do not prune" the grey values are what would apply without it (the fields are locked)
            found = chain.resolve_retention_sourced(
                None, kind, _prunable(ns_row), inh.pbs.get(host), inh.app, pull_target=pull
            )
            result[kind] = {
                "keep": found.value,
                "source": inh.label(found.source, host),
                "no_prune": no_prune,
                "place": _side(inh.names, *key) if key else "",
            }
        return result

    result = {"": kinds("", None)}
    for target in targets:
        host = proposal_store.target_host(target, hosts)
        key = (host, target["datastore"], target.get("namespace") or "")
        result[target["storage_id"]] = kinds(host, key)
    return result


def _prunable(ns_row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """A namespace row without its "do not prune": what its retention would be."""
    return {**ns_row, "no_prune": False} if ns_row else None


def _offsite_defaults(
    targets: list[dict[str, Any]],
    hosts: Mapping[int, str],
    inh: Inherit,
    route_rows: list[dict[str, Any]],
    pulled_into: set[tuple[str, str, str]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """What a guest's offsite copy keeps without a retention of its own: route id (as text) -> target storage
    -> {keep, source, no_prune, place}, as the observer resolves it (the offsite retention of the nearest
    pull root above where the route lands the group; "do not prune" of that root or of the landing
    namespace). A storage the route does not copy is left out."""
    from app.services.conductor import observer  # (the observer imports this module)

    result: dict[str, dict[str, dict[str, Any]]] = {}
    for route in route_rows:
        for target in targets:
            host = proposal_store.target_host(target, hosts)
            copy = observer._offsite((host, target["datastore"], target.get("namespace") or "", ""), route)
            if copy is None:
                continue
            place = copy[:3]
            above = [r for r in pulled_into if r[:2] == place[:2] and observer._under(place[2], r[2])]
            if not above:
                continue
            root = max(above, key=lambda r: len(r[2]))
            found = chain.resolve_retention_sourced(
                None, None, _prunable(inh.ns.get(root)), inh.pbs.get(root[0]), inh.app, pull_target=True
            )
            result.setdefault(str(route["id"]), {})[target["storage_id"]] = {
                "keep": found.value,
                "source": inh.label(found.source, root[0]),
                "no_prune": any(bool((inh.ns.get(p) or {}).get("no_prune")) for p in (root, place)),
                "place": _side(inh.names, *place),
            }
    return result


def keep_words(keep: Mapping[str, int] | None) -> str:
    """A retention as the form labels say it: "30 tägliche · 6 monatliche"."""
    return " · ".join(f"{keep[k]} {t('conductor.' + k)}" for k in KEEP_KEYS if (keep or {}).get(k))


def _keep_tip(key: str, own: Mapping[str, int], default: Mapping[str, Any] | None) -> str:
    """The tooltip of the mark for a guest's own retention: its values, then the default they replace and
    where that applies ("PBS | datastore | namespace"); under "do not prune" that they have no effect."""
    first = t(key, own=keep_words(own))
    if not default:
        return first
    if default["no_prune"]:
        return f"{first}\n{t('conductor.keep_tip_no_prune', place=default['place'])}"
    return f"{first}\n{t('conductor.keep_tip_default', place=default['place'], keep=keep_words(default['keep']))}"


def _keep_mark(own: Mapping[str, int], default: Mapping[str, Any] | None) -> dict[str, str]:
    """The same for the mark itself, in parts: `place` for the tooltip's headline ("PBS | datastore |
    namespace", "" when no default is known), `text` as rows "name: value" (own, then the default)."""
    rows = [t("conductor.keep_own", own=keep_words(own))]
    if default and default["no_prune"]:
        rows.append(t("conductor.keep_no_prune"))
    elif default:
        rows.append(t("conductor.keep_default", keep=keep_words(default["keep"])))
    return {"place": default["place"] if default else "", "text": "\n".join(rows)}


def keep_resolver(cluster_id: int) -> Callable[[str | None, Mapping[str, int] | None], dict[str, int]]:
    """(target storage, the guest's own retention or None) -> the retention the guest's group gets (the chain, as
    the observer resolves it; an unknown or no storage: the daily default). For D3: an hourly guest needs
    keep-hourly in it."""
    connections = db.list_pbs_connections()
    hosts = proposal_store.pbs_hosts(connections)
    inh = load_inherit(pbs_topology.display_names(connections))
    pulled = proposal_store.pull_targets(db.list_conductor_routes(), hosts=hosts)
    places = {
        t["storage_id"]: (proposal_store.target_host(t, hosts), t["datastore"], t.get("namespace") or "")
        for t in db.list_pve_pbs_targets(cluster_id)
    }

    def resolve(storage: str | None, override: Mapping[str, int] | None) -> dict[str, int]:
        key = places.get(storage or "")
        host = key[0] if key else ""
        return dict(
            chain.resolve_retention(
                dict(override) if override else None, "hourly", inh.ns.get(key) if key else None,
                inh.pbs.get(host), inh.app, pull_target=key in pulled,
            ) or {}
        )  # fmt: skip

    return resolve


def _places(
    cluster_id: int,
    targets: list[dict[str, Any]],
    hosts: Mapping[int, str],
    used_routes: set[int | None],
    connections: list[dict[str, Any]],
    route_rows: list[dict[str, Any]],
) -> dict[tuple[str, str, str], bool]:
    """(host, store, ns) of the namespaces the cluster's guests back up into or an offsite route of it
    copies into -> whether it is an offsite destination only."""
    registered = set(hosts.values())  # only a registered PBS can be written to
    places: dict[tuple[str, str, str], bool] = {}
    for target in targets:
        key = (proposal_store.target_host(target, hosts), target["datastore"], target.get("namespace") or "")
        if key[0] in registered:
            places.setdefault(key, False)
    for route in proposal_store.cluster_routes(cluster_id, used_routes, connections, targets, route_rows):
        if route["dst_host"] in registered:
            places.setdefault((route["dst_host"], route["dst_store"], route["dst_ns"] or ""), True)
    return places


def retention_places(cluster_id: int) -> dict[tuple[str, str, str], bool]:
    """`_places` with everything loaded from the database (what the retention route may write)."""
    connections = db.list_pbs_connections()
    used = {db.get_conductor_cluster(cluster_id).get("default_offsite_route")}
    used |= {p.get("c_route_id") for p in db.list_guest_conductor(cluster_id).values()}
    return _places(
        cluster_id,
        db.list_pve_pbs_targets(cluster_id),
        proposal_store.pbs_hosts(connections),
        used,
        connections,
        db.list_conductor_routes(),
    )


def _retention_block(
    cluster_id: int,
    targets: list[dict[str, Any]],
    hosts: Mapping[int, str],
    used_routes: set[int | None],
    connections: list[dict[str, Any]],
    route_rows: list[dict[str, Any]],
    names: Mapping[str, str],
    inh: Inherit,
    pulled_into: set[tuple[str, str, str]],
    found: Any = None,
) -> list[dict[str, Any]]:
    """The Run tab's retention block: a grid for each namespace the cluster's guests back up into and one
    for each namespace its offsite routes copy into (the same grids and rows as the datastore dialog)."""
    places = _places(cluster_id, targets, hosts, used_routes, connections, route_rows)
    not_pruned = unplaced_counts(hosts, route_rows, found) if places else {}
    grids = []
    for (host, store, ns), offsite_only in places.items():
        grid = retention_grid(inh, host, store, ns, pull=(host, store, ns) in pulled_into)
        place = f"{store} | {ns}" if ns else store
        count = not_pruned.get((host, store, ns), 0)
        unplaced_key = "conductor.ret_unplaced_one" if count == 1 else "conductor.ret_unplaced_other"
        grids.append(
            {
                **grid,
                "parts": [names.get(host) or host, place],
                "prefix": t("conductor.offsite_prefix") if offsite_only else "",
                "unplaced": count,
                "unplaced_text": t(unplaced_key, count=count) if count else "",
            }
        )
    return sorted(grids, key=lambda g: (g["prefix"] != "", g["parts"]))


def retention_guests(hosts: Mapping[int, str], route_rows: list[dict[str, Any]]) -> Any:
    """The observer's `_retention_guests` of every registered cluster (DB only, no PBS or PVE call), for the
    page: the groups nobody prunes and the groups two guests share. None when it cannot be read."""
    from app.services.conductor import observer  # (the observer imports this module)

    try:
        clusters = {c["id"]: c for c in db.list_clusters()}
        settings = {s["cluster_id"]: s for s in db.list_conductor_clusters() if s["cluster_id"] in clusters}
        return observer._retention_guests(clusters, settings, hosts, route_rows)
    except Exception:
        logger.exception("Conductor: the guests' groups could not be read for the page")
        return None


def shared_tips(cluster_id: int, found: Any, names: Mapping[str, str]) -> dict[int, str]:
    """vmid -> the warning for a guest of this cluster whose group (at the backup target or offsite) a guest
    of another cluster claims as well: the same VMID in one namespace. Who the other guest is, where, and
    that the group is pruned by the stricter rule. {} when nothing is shared or it cannot be read."""
    from app.services.conductor import observer  # (the observer imports this module)

    if found is None:
        return {}
    try:
        shared = observer.shared_groups(found.guests)
        if not shared:
            return {}
        tips: dict[int, list[str]] = {}
        cluster_names = {c["id"]: str(c.get("name") or c["id"]) for c in db.list_clusters()}
        rows_of: dict[int, dict[int, dict[str, Any]]] = {}

        def row(g: Any) -> dict[str, Any]:
            if g.cluster_id not in rows_of:
                rows_of[g.cluster_id] = {v["vmid"]: v for v in db.list_cluster_guests(g.cluster_id)}
            return rows_of[g.cluster_id].get(g.vmid) or {}

        def label(g: Any, group: str) -> str:
            name = row(g).get("name") or ""
            return f"{name} {group} ({cluster_names.get(g.cluster_id, g.cluster_id)})".strip()

        for key, guests in sorted(shared.items()):
            # A guest that is no longer in PVE (moved to the other cluster, say) is no duplicate: no warning.
            live = [g for g in guests if not row(g).get("gone")]
            for mine in (g for g in live if g.cluster_id == cluster_id):
                others = ", ".join(label(g, key[3]) for g in live if g is not mine)
                if not others:
                    continue
                tips.setdefault(mine.vmid, []).append(
                    t("conductor.shared_group", guests=others, place=_side(names, *key[:3]))
                )
        return {vmid: "\n".join(lines) for vmid, lines in tips.items()}
    except Exception:
        logger.exception("Conductor: the shared groups of cluster %s could not be told", cluster_id)
        return {}


def unplaced_counts(
    hosts: Mapping[int, str], route_rows: list[dict[str, Any]], found: Any = None
) -> dict[tuple[str, str, str], int]:
    """(host, store, ns) -> how many LISTED groups there Backup Sentinel does not prune because their guest has no backup
    target (no backup, a template, the target unknown): the observer's `unplaced` keys (every registered
    cluster's guests, in the namespaces its cluster writes into), counted where such a group really lies.
    The same DB-only computation as the observer's (no PBS or PVE call); {} when it cannot be read."""
    try:
        found = found if found is not None else retention_guests(hosts, route_rows)
        keys = found.unplaced if found is not None else set()
        if not keys:
            return {}
        counts: dict[tuple[str, str, str], int] = {}
        for row in db.list_snapshot_groups(list(hosts)):
            host = hosts.get(row["pbs_id"])
            key = (host, row["store"], row["ns"] or "", f"{row['backup_type']}/{row['backup_id']}")
            if host and key in keys:
                counts[key[:3]] = counts.get(key[:3], 0) + 1
        return counts
    except Exception:
        logger.exception("Conductor: the groups that are not pruned could not be counted")
        return {}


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
    inh = load_inherit(pbs_names)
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
    gone = {row["vmid"] for row in vm_rows if row.get("vm_gone") or row.get("gone")}  # L9: never "entscheiden"
    kinds = {vmid: k for vmid, k in kinds.items() if vmid in names and vmid not in gone}
    hosts = proposal_store.pbs_hosts(connections)
    pulled_into = proposal_store.pull_targets(route_rows, hosts=hosts)
    found = retention_guests(hosts, route_rows)  # read once: the shared groups and the groups nobody prunes
    plans = _guest_plans(
        vm_rows, policies, settings, node_fleecing, storages, routes, kinds, proposal, pbs_names,
        _retention_defaults(targets, hosts, inh, pulled_into),
        _offsite_defaults(targets, hosts, inh, route_rows, pulled_into),
        shared_tips(cid, found, pbs_names),
    )  # fmt: skip
    for vmid, mark in _request_marks(cid).items():  # a backup on request that waits or runs
        if vmid in plans:
            plans[vmid]["request"] = mark
            plans[vmid]["tip"] = f"{plans[vmid]['tip']}\n{t('backup_request.mark_' + mark)}"
    attention = _attention(cid) if settings["mode"] == "active" else {}  # L1: until an admin acknowledges it
    for vmid, why in attention.items():
        if vmid in plans:
            plans[vmid]["attention"] = why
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
        # What the cluster stores itself ("" / None = inherit) and, grey, what applies without it.
        "settings": {
            **settings,
            "start_time": _hhmm(settings["start_time"]) if settings["start_time"] is not None else "",
            "night_end": _hhmm(settings["night_end"]) if settings["night_end"] is not None else "",
            # stage 3 (D1): the hourly cadence's daytime window
            "hourly_start": _hhmm(settings["hourly_start"]) if settings.get("hourly_start") is not None else "",
            "hourly_end": _hhmm(settings["hourly_end"]) if settings.get("hourly_end") is not None else "",
        },
        "inherit": {
            field: {"value": found.value, "title": inh.label(found.source)}
            for field in ("start_time", "night_end", "weekly_day", "hourly_start", "hourly_end")
            for found in [chain.resolve_cluster_value(field, None, inh.app)]
        },
        "storages": sorted(storages),
        "routes": route_choices,
        "shown": shown,
        "prefilled": prefilled,
        "configured": configured,
        "fleecing": _fleecing(
            pve_storages,
            list(node_ids),
            shown["fleecing"],
            shown["nodes"],
            [p.get("c_fleecing") for p in policies.values()],
        ),
        "default_labels": _default_labels(settings, routes, pbs_names),
        "dialog": guest_dialog,
        "plans": plans,
        "conflicts": sorted(conflicts, key=lambda c: c["vmid"]),
        "proposal_open": len(open_guests),
        "run_attention": bool(admin and (open_guests or conflicts)),
        "proposal_pending": bool(open_guests) or chosen.missing,
        "stale_default_storage": stale,
        "keep_keys": KEEP_KEYS,
        "new_window": chain.DEFAULT_WINDOWS[0],  # what a added window row starts as
        "retention": _retention_block(
            cid, targets, hosts, used, connections, route_rows, pbs_names, inh, pulled_into, found
        ),
        "datastores": _datastores(topology, connections, route_rows, pbs_names, inh),
        "pbs": _pbs_dialogs(topology, hosts, inh),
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
    if (policy or {}).get("c_cadence") == "hourly":  # stage 3: its own cadence (monitoring expects it daily)
        cadence = "hourly"
    else:
        cadence = override if override in ("daily", "weekly") else "inferred"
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
        "fleecing": _fleecing_choice(values["fleecing"], options, storage_labels(pve_storages)),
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
        {"label": t("conductor.cadence"), "value": cadence_text(guest)},
        {"label": t("conductor.offsite"), "value": offsite_text},
        {"label": t("conductor.fleecing"), "value": fleecing_text},
        {"label": t("conductor.retention"), "value": keep or t("conductor.retention_default")},
    ]


def cadence_text(guest: Mapping[str, Any]) -> str:
    """The cadence in words; an hourly one with N and whether the nightly backup stays (stage 3, D1/D2)."""
    if guest["cadence"] == "hourly":
        key = (
            "conductor_backup.cadence_every"
            if guest.get("hourly_nightly", True)
            else "conductor_backup.cadence_every_day_only"
        )
        return t(key, n=guest.get("hourly_every") or chain.HOURLY_EVERY)
    return t("conductor.cadence_" + (guest["detected"] if guest["cadence"] == "inferred" else guest["cadence"]))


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
    hosts = proposal_store.pbs_hosts(connections)
    inh = load_inherit(names)
    pulled_into = proposal_store.pull_targets(route_rows, hosts=hosts)
    retention = _retention_defaults(targets, hosts, inh, pulled_into)
    retention_offsite = _offsite_defaults(targets, hosts, inh, route_rows, pulled_into)
    storage = guest["target"].partition(":")[2] if guest["target"].startswith("storage:") else None
    storage = settings.get("default_storage") if guest["target"] == "default" else storage
    placeholder = (retention.get(storage) or retention[""])[
        guest["detected"] if guest["cadence"] == "inferred" else guest["cadence"]
    ]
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
        # an own retention replaces the default whole: nothing is inherited, nothing shown in grey
        "placeholders": {} if guest["keep"] else placeholder["keep"],
        "placeholder_title": placeholder["source"],
        "no_prune": placeholder["no_prune"],
        # The same for the offsite copy, by route and target storage (conductor.js reads both maps); `offsite`
        # is what the form opens with: None = the guest has no offsite copy, the row is hidden.
        "retention_offsite": retention_offsite,
        "default_route": settings.get("default_offsite_route"),
        "offsite": _offsite_row(guest, storage, settings.get("default_offsite_route"), retention_offsite),
        "summary": _summary(guest, labels, routes),
        "vmid": vm["vmid"],
        "attention": _attention(cid).get(vm["vmid"]) if settings["mode"] == "active" else None,  # L1
    }


def _offsite_row(
    guest: Mapping[str, Any], storage: str | None, default_route: int | None, defaults: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The offsite retention row of a guest's form as it opens: the grey values (none beside own ones), where
    they come from and whether the copy's namespace is set to "do not prune". None without an offsite copy."""
    choice = guest["offsite"]
    route = default_route if choice == "default" else choice.partition(":")[2] if choice.startswith("route:") else None
    if not route:
        return None
    found = (defaults.get(str(route)) or {}).get(storage or "") or {"keep": {}, "source": "", "no_prune": False}
    return {
        "placeholders": {} if guest["keep_offsite"] else found["keep"],
        "title": found["source"],
        "no_prune": found["no_prune"],
    }


def _request_marks(cluster_id: int) -> dict[int, str]:
    """vmid -> "waiting" | "running" of the open backups on request; never takes the page down."""
    from app.services.conductor import backup_request  # (it reaches the planner)

    try:
        return backup_request.open_marks(cluster_id)
    except Exception:
        logger.exception("Conductor: the open backups on request could not be read")
        return {}


def _attention(cluster_id: int) -> dict[int, str]:
    """L1: the guests that need attention (`timeline_view.attention_guests`); never takes the page down."""
    from app.services.conductor import timeline_view  # (it reaches the executor, which imports this module)

    try:
        return timeline_view.attention_guests(cluster_id, datetime.now(UTC))
    except Exception:
        logger.exception("Conductor: the guests that need attention could not be read")
        return {}


# --- the maintenance light of each registered PBS box --------------------------------------------

LIGHT_MAX_AGE = timedelta(minutes=5)  # a tick older than this is not shown (ticks run every minute)


def _clock(value: datetime) -> str:
    return value.astimezone(APP_TIMEZONE).strftime("%H:%M")


def _light_line(line: light.LightLine, now: datetime, label: Any = None, pbs: str = "") -> dict[str, str]:
    """`label`: (pbs_host, store, ns, group) -> "NAME vm/100" (`guest_names.labeller`); a line's group is never
    shown without its guest's name where it is known."""
    kind = line.kind
    what = line.what
    if line.key is not None and label is not None and what.endswith(line.key[3]):
        what = what[: -len(line.key[3])] + label(line.key)
    if pbs:  # a datastore is never named without its PBS
        what = f"{pbs}{restore_timeline.PATH}{what}"
    if kind.startswith("wait_"):  # stage 5: a queued restore test that waits (cost_key: the reason)
        store = line.what.split(light.PATH, 1)[0]
        reason = restore_timeline.reason_words(line.cost_key, store, pbs)
        return {"text": t("conductor.restore_gate.light_wait", what=what, reason=reason), "since": "", "cost": ""}
    text = t(f"light.line_{kind}", what=what)
    # The same in columns (`cols`): what kind, where, since when, how long, what stopping it costs - a short
    # word in the colour of its weight, the sentence behind it.
    cols = {"kind": t(f"light.kind_{kind.removeprefix('due_')}"), "what": what, "at": "", "duration": ""}
    if kind.startswith("due_"):
        due = kind == "due_gc" and line.since and line.since > now
        when = t("light.due_at", time=_clock(line.since)) if due else ""
        cols.update(at=_clock(line.since) if due else "", short=t("light.short_due"), tone="ok")
        return {"text": text, "since": when, "cost": t("light.cost_due"), "cols": cols}
    duration = format_duration(int((now - line.since).total_seconds()))
    since = t("light.since", time=_clock(line.since), duration=duration)
    cols.update(
        at=_clock(line.since),
        duration=duration,
        short=t(f"light.short_{line.cost_key}"),
        tone=LIGHT_TONE.get(line.cost_key, "ok"),
    )
    return {"text": text, "since": since, "cost": t(f"light.cost_{line.cost_key}"), "cols": cols}


# What stopping a running task weighs, in the colour it gives the light (`light._RUNNING`): red for work that
# is lost or fetched again, yellow for what is cheaply made up; what is only due has none.
LIGHT_TONE = {"gc": "critical", "restore": "critical", "sync": "critical", "pulled": "critical",
              "verify": "warning", "prune": "warning", "backup": "warning"}  # fmt: skip


def _maintenance_free(found: light.Light, running: list[dict[str, str]], now: datetime) -> str:
    """When a PBS in maintenance is free: now (nothing runs there), about HH:MM (the longest remaining estimate,
    only when every running task has one) or not foreseeable."""
    if not running:
        return t("light.maint_free_now")
    if found.free_from is None:
        return t("light.maint_free_unknown")
    if found.free_from <= now:
        return t("light.maint_free_soon")
    return t("light.maint_free_from", time=_clock(found.free_from))


def _restore_verdicts(state: Any) -> tuple[Any, ...]:
    """Stage 5: the planner's word on the queued restore tests of the last tick (none on an error)."""
    if not state.restore_queue:
        return ()
    from app.services.conductor import engine

    try:
        return planner.restore_verdicts(engine.real_state(state))
    except Exception:
        return ()


def lights(
    topology: Mapping[str, Any], hosts: Mapping[int, str], now: datetime | None = None
) -> dict[int, dict[str, Any]]:
    """Per registered PBS box of the diagram (by connection id): the view of its maintenance light, from the
    last tick's observation and real plan (never a new read). Empty without a recent tick (the conductor is
    off): no dot and no guessed colour. A PBS whose datastores the last tick could not read is "unknown"."""
    from app.services.conductor import engine

    last = engine.last()
    if last is None:
        return {}
    obs, plan = last
    state = obs.state
    now = now or datetime.now(UTC)
    if now - state.now > LIGHT_MAX_AGE:
        return {}
    result: dict[int, dict[str, Any]] = {}
    verdicts = _restore_verdicts(state)  # stage 5: once per request, not per PBS
    label = guest_names.labeller(state)
    try:
        switches = db.list_switches()
    except Exception:
        switches = []
    for column in topology.get("columns", []):
        for group in column:
            conn_id = group.get("conn_id")
            host = hosts.get(conn_id)
            mine = [d for d in state.datastores if d.key[0] == host]
            if not host or not mine:
                continue  # the tick does not look at this PBS: no data
            name = group.get("server") or host
            found = light.pbs_light(
                state,
                plan,
                host,
                state.now,
                gc_est_s=obs.gc_est_s,
                verify_est_s=obs.verify_est_s,
                restore=verdicts,
            )
            unread = [d.key[1] for d in mine if not d.known]
            color = found.color
            if unread and color == "green":
                color = "unknown"
            waiting = ("due_", "wait_")
            running = [_light_line(li, state.now, label, name) for li in found.lines if not li.kind.startswith(waiting)]
            due = [_light_line(li, state.now, label, name) for li in found.lines if li.kind.startswith(waiting)]
            notes = []
            if unread:
                notes.append(
                    t("light.unread", stores=", ".join(f"{name}{restore_timeline.PATH}{s}" for s in sorted(unread)))
                )
            if color == "green":
                notes.append(t("light.free"))
            maint = switch_view.maintenance(switches, host, now)
            free = _clock(found.free_from) if found.free_from and color == "red" else ""
            word = t(f"light.word_{color}")
            aria = t("light.aria", pbs=name, word=word)
            free_line = ""
            if maint:
                aria += ", " + t("light.maint_word")
                free_line = _maintenance_free(found, running, state.now)
            result[conn_id] = {
                "id": conn_id,
                "host": host,
                "maintenance": maint,
                "free_line": free_line,
                "color": color,
                "word": word,
                "aria": aria,
                "title": t("light.title", pbs=name),
                "running": running,
                "due": due,
                "notes": notes,
                "free_from": t("light.free_from", time=free) if free and not maint else "",
                "as_of": t("light.as_of", time=_clock(state.now)),
            }
    return result
