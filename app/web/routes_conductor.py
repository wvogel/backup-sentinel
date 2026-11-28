"""Settings of the backup conductor, edited where they are shown (admin only:
state-changing requests default to admin, see app.web.auth).

Nothing here starts anything: the operator says what they want, the dry run
(later) shows what would happen. `mode` therefore only knows `off` and `dry_run`.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from starlette import status
from starlette.datastructures import FormData

from app import db
from app.services.conductor import proposal_store, validate
from app.services.conductor.prefill import KEEP_KEYS
from app.services.conductor.storages import fleecing_candidates
from app.services.conductor.validate import Invalid
from app.web.common import settings_actor

router = APIRouter()

_FLEECING_DEFAULT, _FLEECING_OFF = "default", "off"
_INFERRED = "inferred"  # cadence choice: as the backup jobs say
_NODE_FLEECING = "node_fleecing."


def _bad(error: Invalid) -> HTTPException:
    return HTTPException(status_code=400, detail=str(error))


def _cluster(slug: str) -> dict[str, Any]:
    cluster = db.get_cluster_by_slug(slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    return cluster


def _audit(request: Request, event: str, target: str, details: str) -> None:
    try:
        db.append_audit_event(settings_actor(request), event, target, details)
    except Exception:
        pass


def _text(form: FormData, key: str) -> str:
    value = form.get(key)
    return value.strip() if isinstance(value, str) else ""


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)


def _fleecing_value(value: str, allowed: Collection[str], current: Collection[str | None], name: str) -> str | None:
    """What a posted fleecing choice stores: None = "default", "" = "off", else
    a storage of `allowed`. A value that is stored right now (it may have left
    the cluster since) stays acceptable."""
    if value == _FLEECING_DEFAULT:
        return None
    if value in ("", _FLEECING_OFF):
        return ""
    if value not in allowed and not (current and all(value == c for c in current)):
        raise Invalid(f"{name}: {value!r} is not a storage for fleecing here")
    return validate.storage_name(value, name)


async def _run(handler: Callable[[], Any]) -> Any:
    """The handlers talk to the database: not on the event loop."""
    try:
        return await run_in_threadpool(handler)
    except Invalid as error:
        raise _bad(error) from error


@router.post("/clusters/{cluster_slug}/conductor/cluster")
async def update_cluster(request: Request, cluster_slug: str) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        storages = {t["storage_id"] for t in db.list_pve_pbs_targets(cluster["id"])}
        cluster_row = db.get_conductor_cluster(cluster["id"])
        fields: dict[str, Any] = {}
        if "mode" in form:
            fields["mode"] = validate.choice(_text(form, "mode"), validate.MODES, "mode")
        if "start_time" in form:
            fields["start_time"] = validate.hhmm(_text(form, "start_time"), "start_time")
        if "night_end" in form:
            fields["night_end"] = validate.hhmm(_text(form, "night_end"), "night_end")
        if "weekly_day" in form:
            fields["weekly_day"] = validate.weekday(_text(form, "weekly_day"), "weekly_day")
        if "default_storage" in form:
            value = _text(form, "default_storage")
            # An unchanged stale value (no longer a PBS storage) may stay; a new one must exist.
            if value and value != cluster_row.get("default_storage"):
                validate.choice(value, storages, "default_storage")
            fields["default_storage"] = value or None
        if "default_route" in form:
            value = _text(form, "default_route")
            if value:
                route_id = validate.number(value, 1, 2**62, "default_route")
                in_use = {cluster_row.get("default_offsite_route")}
                if route_id not in {r["id"] for r in proposal_store.cluster_routes(cluster["id"], in_use)}:
                    raise Invalid("default_route: no such route for this cluster")
                fields["default_offsite_route"] = route_id
            else:
                fields["default_offsite_route"] = None
        pve_storages = db.list_pve_storages(cluster["id"])
        if "default_fleecing" in form:
            stored = cluster_row.get("default_fleecing")
            value = _fleecing_value(
                _text(form, "default_fleecing"),
                fleecing_candidates(pve_storages),
                [stored] if stored else [],
                "default_fleecing",
            )
            fields["default_fleecing"] = value or ""
        node_fleecing: dict[str, str | None] = {}
        nodes = {n["name"]: n["id"] for n in db.list_nodes(cluster["id"])}
        stored_nodes = db.get_conductor_node_fleecing(cluster["id"])
        for key in form:
            if not key.startswith(_NODE_FLEECING):
                continue
            node = key.removeprefix(_NODE_FLEECING)
            if node not in nodes:
                raise Invalid(f"{key}: no such node")
            if not isinstance(form.get(key), str):
                raise Invalid(f"{key}: not a text value")
            node_fleecing[node] = _fleecing_value(
                _text(form, key),
                fleecing_candidates(pve_storages, node),
                [stored_nodes.get(node)] if stored_nodes.get(node) is not None else [],
                key,
            )
        db.set_conductor_cluster(cluster["id"], **fields)
        for node, value in node_fleecing.items():
            db.set_conductor_node(nodes[node], value)
        shown = {
            **fields,
            **{f"{_NODE_FLEECING}{n}": "default" if v is None else v or "off" for n, v in node_fleecing.items()},
        }
        _audit(request, "conductor.cluster", cluster_slug, ", ".join(f"{k}={v}" for k, v in shown.items()))
        return _redirect(f"/clusters/{cluster_slug}#run")

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/guests")
async def update_guests(request: Request, cluster_slug: str) -> RedirectResponse:
    """The fields posted (not empty) are set on exactly the posted guests: one guest from its
    expanded row (`open` names it: back to that row), several from the selection bar.

    The cadence and "no backup" are one setting for the conductor and for monitoring: they are
    written to the guest's expected backup kind (`backup_policy_override`) as well."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        storages = {t["storage_id"] for t in db.list_pve_pbs_targets(cluster["id"])}
        ids = [validate.number(v, 1, 2**62, "vm_ids") for v in [*form.getlist("vm_ids"), *form.getlist("vm_ids[]")]]
        if not ids:
            raise Invalid("vm_ids: no guest selected")
        guests = db.list_cluster_guests(cluster["id"])
        own = {g["id"]: g["vmid"] for g in guests}
        nodes_of = {g["id"]: g["node_name"] for g in guests}
        detected = {g["id"]: "weekly" if g["backup_kind"] == "weekly" else "daily" for g in guests}
        # The form offers the cluster's storages for a guest whose node is unknown or offline.
        online = {n["name"] for n in db.list_nodes(cluster["id"]) if n.get("status") == "online"}
        if any(i not in own for i in ids):
            raise HTTPException(status_code=404, detail="VM not found")

        fields: dict[str, Any] = {}
        policies = db.list_guest_conductor(cluster["id"])
        cluster_default_route = db.get_conductor_cluster(cluster["id"]).get("default_offsite_route")
        target = _text(form, "target")
        if target:
            if target in ("default", "none"):
                fields["c_backup"] = target
            else:
                kind, _, name = target.partition(":")
                if kind != "storage":
                    raise Invalid("target: not default, none or storage:<name>")
                current = [(policies.get(own[i]) or {}).get("c_storage") for i in ids]
                if name not in storages and not all(name == c for c in current):
                    raise Invalid(f"target: {name!r} is not a PBS storage of this cluster")
                fields |= {"c_backup": "storage", "c_storage": validate.storage_name(name, "target")}
        cadence = _text(form, "cadence")
        if cadence:
            validate.choice(cadence, validate.CADENCE_CHOICES, "cadence")
        offsite = _text(form, "offsite")
        if offsite:
            if offsite in ("default", "none"):
                fields |= {"c_offsite": offsite, "c_route_id": None}
            else:
                kind, _, raw_id = offsite.partition(":")
                if kind != "route":
                    raise Invalid("offsite: not default, none or route:<id>")
                route_id = validate.number(raw_id or "0", 1, 2**62, "offsite")
                in_use = {cluster_default_route} | {(policies.get(own[i]) or {}).get("c_route_id") for i in ids}
                if route_id not in {r["id"] for r in proposal_store.cluster_routes(cluster["id"], in_use)}:
                    raise Invalid("offsite: no such route for this cluster")
                fields |= {"c_offsite": "route", "c_route_id": route_id}
        fleecing = _text(form, "fleecing")
        if fleecing:
            # Each guest's storage must be usable on its own node.
            pve_storages = db.list_pve_storages(cluster["id"])
            value = None
            for i in ids:
                stored = (policies.get(own[i]) or {}).get("c_fleecing")
                value = _fleecing_value(
                    fleecing,
                    fleecing_candidates(pve_storages, nodes_of[i] if nodes_of[i] in online else None),
                    [stored] if stored else [],
                    "fleecing",
                )
            fields["c_fleecing"] = value
        if _text(form, "retention_change"):
            fields["c_retention"] = validate.retention({k: _text(form, k) for k in KEEP_KEYS})

        # The guest whose row the form came from (it has to be one of the posted guests).
        open_raw = _text(form, "open")
        open_id = validate.number(open_raw, 1, 2**62, "open") if open_raw else None
        if open_id is not None and open_id not in ids:
            raise Invalid("open: not one of the posted guests")

        # What each guest gets besides the common fields. The expected backup kind (monitoring) and the
        # conductor's cadence change only where the form changed something about them relative to the
        # STORED state (the cadence shown, "no backup" switched on or off): saving anything else never
        # touches them.
        per_guest: dict[int, dict[str, Any]] = {}
        for i in ids:
            stored = policies.get(own[i]) or {}
            override = stored.get("backup_policy_override")
            shown_cadence = override if override in validate.CADENCES else _INFERRED
            stored_none = (stored.get("c_backup") or "default") == "none"
            switched = bool(target) and (target == "none") != stored_none
            changed = bool(cadence) and cadence != shown_cadence
            extra: dict[str, Any] = {}
            if changed or switched:
                if (target == "none") if target else stored_none:
                    extra["backup_policy_override"] = "none"
                else:
                    extra["backup_policy_override"] = None if cadence in ("", _INFERRED) else cadence
            if cadence and (changed or switched or (cadence != _INFERRED and cadence != stored.get("c_cadence"))):
                extra["c_cadence"] = detected[i] if cadence == _INFERRED else cadence
            per_guest[i] = extra
        expected = {i: e["backup_policy_override"] for i, e in per_guest.items() if "backup_policy_override" in e}
        if not fields and not any(per_guest.values()):
            raise Invalid("nothing to change")

        for vm_id in ids:
            db.upsert_guest_conductor(vm_id, **fields, **per_guest[vm_id])
        shown = ", ".join(f"{k}={v}" for k, v in fields.items())
        if expected:
            shown += ("; " if shown else "") + "expected_kind=" + ",".join(sorted({str(v) for v in expected.values()}))
        _audit(request, "conductor.guests", cluster_slug, f"vmids={','.join(str(own[i]) for i in ids)}; {shown}")
        if open_id is not None:
            return _redirect(f"/clusters/{cluster_slug}?vm={open_id}&saved=1#overview")
        return _redirect(f"/clusters/{cluster_slug}#overview")

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/apply-proposal")
async def apply_proposal(request: Request, cluster_slug: str) -> RedirectResponse:
    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        result = proposal_store.apply(cluster["id"])
        _audit(
            request,
            "conductor.apply_proposal",
            cluster_slug,
            f"applied={result.applied}, conflicts={result.conflicts}, kept={result.kept}",
        )
        query = urlencode({"applied": result.applied, "conflicts": result.conflicts, "kept": result.kept})
        return _redirect(f"/clusters/{cluster_slug}?{query}#run")

    return await _run(handle)


def _namespaces(form: FormData) -> list[tuple[str, dict[str, int] | None, dict[str, int] | None]]:
    """(namespace, daily, weekly) from the parallel `ns` list and the
    `ret.<index>.<daily|weekly>.<keep-*>` fields."""
    rows = []
    for index, raw in enumerate(form.getlist("ns")):
        daily, weekly = (
            validate.retention({k: _text(form, f"ret.{index}.{kind}.{k}") for k in KEEP_KEYS})
            for kind in ("daily", "weekly")
        )
        rows.append((validate.namespace(str(raw)), daily, weekly))
    return rows


@router.post("/conductor/datastore")
async def update_datastore(request: Request) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        host, store = _text(form, "pbs_host").lower(), _text(form, "store")
        validate.storage_name(store, "store")
        if host not in proposal_store.pbs_hosts().values():
            raise HTTPException(status_code=404, detail="PBS not found")
        fields: dict[str, Any] = {"slow": bool(_text(form, "slow"))}
        if "mode" in form:
            fields["mode"] = validate.choice(_text(form, "mode"), validate.MODES, "mode")
        if "gc_interval_days" in form:
            fields["gc_interval_days"] = validate.number(_text(form, "gc_interval_days"), 1, 90, "gc_interval_days")
        if "verify_recheck_days" in form:
            fields["verify_recheck_days"] = validate.number(
                _text(form, "verify_recheck_days"), 1, 365, "verify_recheck_days"
            )
        namespaces = _namespaces(form)
        db.set_conductor_datastore(host, store, **fields)
        for ns, daily, weekly in namespaces:
            # No row of nothing: it would keep apply-proposal from filling the namespace in.
            if daily or weekly or db.get_conductor_namespace(host, store, ns) is not None:
                db.set_conductor_namespace(host, store, ns, daily, weekly)
        _audit(
            request,
            "conductor.datastore",
            f"{host}/{store}",
            ", ".join(f"{k}={v}" for k, v in fields.items()) + f", namespaces={len(namespaces)}",
        )
        return _redirect(validate.relative_path(_text(form, "next")))

    return await _run(handle)


@router.post("/conductor/route/{route_id}")
async def update_route(request: Request, route_id: int) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        if route_id not in {r["id"] for r in db.list_conductor_routes()}:
            raise HTTPException(status_code=404, detail="Route not found")
        lists = [form.getlist(k) for k in ("win_from_day", "win_from_time", "win_to_day", "win_to_time")]
        rows = list(zip(*lists, strict=False)) if len({len(x) for x in lists}) == 1 else []
        if not rows and any(lists):
            raise Invalid("windows: incomplete rows")
        fields = {
            "windows": validate.windows(rows),
            "cycle_start": validate.cycle_start(_text(form, "cycle_day"), _text(form, "cycle_time")),
            "rate_in": validate.rate_in(_text(form, "rate_in")),
        }
        db.update_conductor_route(route_id, **fields)
        _audit(
            request, "conductor.route", str(route_id), f"windows={len(fields['windows'])}, rate_in={fields['rate_in']}"
        )
        return _redirect(validate.relative_path(_text(form, "next")))

    return await _run(handle)
