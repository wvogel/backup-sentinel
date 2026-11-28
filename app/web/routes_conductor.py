"""Settings of the backup conductor, edited where they are shown (admin only:
state-changing requests default to admin, see app.web.auth).

Nothing here starts anything: the operator says what they want, the dry run
(later) shows what would happen. `mode` therefore only knows `off` and `dry_run`.
"""

from __future__ import annotations

from collections.abc import Callable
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
from app.services.conductor.validate import Invalid
from app.web.common import settings_actor

router = APIRouter()

_GUEST_BACKUP = ("default", "none", "storage")
_GUEST_OFFSITE = ("default", "none", "route")
_FLEECING_DEFAULT, _FLEECING_OFF = "default", "off"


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
                if route_id not in {r["id"] for r in db.list_conductor_routes()}:
                    raise Invalid("default_route: no such route")
                fields["default_offsite_route"] = route_id
            else:
                fields["default_offsite_route"] = None
        if "default_fleecing" in form:
            value = _text(form, "default_fleecing")
            fields["default_fleecing"] = validate.storage_name(value, "default_fleecing") if value else ""
        db.set_conductor_cluster(cluster["id"], **fields)
        _audit(request, "conductor.cluster", cluster_slug, ", ".join(f"{k}={v}" for k, v in fields.items()))
        return _redirect(f"/clusters/{cluster_slug}#conductor")

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/guests")
async def update_guests(request: Request, cluster_slug: str) -> RedirectResponse:
    """Bulk edit: the fields posted (not empty) are set on exactly the posted guests."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        storages = {t["storage_id"] for t in db.list_pve_pbs_targets(cluster["id"])}
        ids = [validate.number(v, 1, 2**62, "vm_ids") for v in [*form.getlist("vm_ids"), *form.getlist("vm_ids[]")]]
        if not ids:
            raise Invalid("vm_ids: no guest selected")
        own = {g["id"]: g["vmid"] for g in db.list_cluster_guests(cluster["id"])}
        if any(i not in own for i in ids):
            raise HTTPException(status_code=404, detail="VM not found")

        fields: dict[str, Any] = {}
        backup = _text(form, "backup")
        if backup:
            fields["c_backup"] = validate.choice(backup, _GUEST_BACKUP, "backup")
        storage = _text(form, "storage")
        if storage:
            validate.choice(storage, storages, "storage")
            if fields.get("c_backup", "storage") == "storage":
                fields |= {"c_backup": "storage", "c_storage": storage}
        if fields.get("c_backup") == "storage" and "c_storage" not in fields:
            raise Invalid("storage: a target is required")
        cadence = _text(form, "cadence")
        if cadence:
            fields["c_cadence"] = validate.choice(cadence, validate.CADENCES, "cadence")
        offsite = _text(form, "offsite")
        if offsite:
            fields["c_offsite"] = validate.choice(offsite, _GUEST_OFFSITE, "offsite")
            if offsite != "route":
                fields["c_route_id"] = None
            else:
                route_id = validate.number(_text(form, "route_id") or "0", 1, 2**62, "route_id")
                if route_id not in {r["id"] for r in db.list_conductor_routes()}:
                    raise Invalid("route_id: no such route")
                fields["c_route_id"] = route_id
        fleecing = _text(form, "fleecing")
        if fleecing:
            fields["c_fleecing"] = (
                None
                if fleecing == _FLEECING_DEFAULT
                else ""
                if fleecing == _FLEECING_OFF
                else validate.storage_name(fleecing, "fleecing")
            )
        if _text(form, "retention_change"):
            fields["c_retention"] = validate.retention({k: _text(form, k) for k in KEEP_KEYS})
        if not fields:
            raise Invalid("nothing to change")

        for vm_id in ids:
            db.upsert_guest_conductor(vm_id, **fields)
        shown = ", ".join(f"{k}={v}" for k, v in fields.items())
        _audit(request, "conductor.guests", cluster_slug, f"vmids={','.join(str(own[i]) for i in ids)}; {shown}")
        return _redirect(f"/clusters/{cluster_slug}#conductor")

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
        return _redirect(f"/clusters/{cluster_slug}?{query}#conductor")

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
