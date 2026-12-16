"""Stage 3: a cluster switched to active (Backup Sentinel runs its backups), handed back, paused, stopped, continued;
its maintenance windows (created, changed, deleted, ended now).

Admin only (state-changing requests default to admin, app.web.auth; the preview is an admin read). Every change is
in the audit log with old -> new. The work is app.services.conductor.cluster_takeover.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette import status
from starlette.datastructures import FormData

from app import db
from app.config import DEFAULT_TIMEZONE
from app.i18n import t
from app.services.conductor import (
    backup_request,
    cluster_takeover,
    maintenance,
    maintenance_view,
    switch_view,
    validate,
)
from app.services.conductor.validate import Invalid
from app.web.common import common_context, settings_actor, templates

router = APIRouter()
logger = logging.getLogger(__name__)


def _cluster(slug: str) -> dict[str, Any]:
    cluster = db.get_cluster_by_slug(slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    return cluster


def _audit(request: Request, event: str, target: str, details: str) -> None:
    try:
        db.append_audit_event(settings_actor(request), event, target, details)
    except Exception:
        logger.exception("Audit entry %s for %s could not be written", event, target)


def _back(slug: str, tab: str = "run", **params: str) -> RedirectResponse:
    """Back to the cluster page: the Run tab (pause, stop, continue) or, with `tab="cluster-active"`, the box
    "Aktiver Betrieb" in the tab "Betrieb" (take over, hand back, what they left to decide)."""
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return RedirectResponse(
        url=f"/clusters/{slug}{'?' + query if query else ''}#{tab}", status_code=status.HTTP_303_SEE_OTHER
    )


async def _run(handler: Any) -> Any:
    try:
        return await run_in_threadpool(handler)
    except Invalid as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/clusters/{cluster_slug}/conductor/activate-preview", response_class=HTMLResponse)
def activate_preview(request: Request, cluster_slug: str) -> HTMLResponse:
    """The confirm box of *Aktiv schalten …* (asks PVE and PBS, GET only; admins only)."""
    if getattr(request.state, "role", "admin") != "admin":
        raise HTTPException(status_code=403, detail="Forbidden")
    cluster = _cluster(cluster_slug)
    pv = cluster_takeover.preview(cluster["id"])
    view = cluster_takeover.row_groups(pv.checks)
    blocked = bool(cluster_takeover.gate_of(pv.checks)) or bool(pv.error)
    return templates.TemplateResponse(
        request,
        "_conductor_cluster_take.html",
        common_context(request) | {"cluster": cluster, "pv": pv, "rv": view, "blocked": blocked},
    )


@router.post("/clusters/{cluster_slug}/conductor/activate")
async def activate(request: Request, cluster_slug: str) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        confirmed = [str(v) for v in form.getlist("confirm_dropped") if isinstance(v, str)]
        result = cluster_takeover.take(cluster["id"], settings_actor(request), datetime.now(UTC), confirmed=confirmed)
        if result.error in ("busy", "tick_busy"):
            raise HTTPException(status_code=409, detail=t("conductor_backup.busy"))
        outcome = "active" if result.done else ("stopped" if result.error else "refused")
        return _back(cluster_slug, "cluster-active", cluster_takeover=outcome)

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/hand-back")
async def hand_back(request: Request, cluster_slug: str) -> RedirectResponse:
    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        result = cluster_takeover.hand_back(cluster["id"], settings_actor(request), datetime.now(UTC))
        if result.error in ("busy", "tick_busy"):
            raise HTTPException(status_code=409, detail=t("conductor_backup.busy"))
        if result.error == "no_return":
            raise HTTPException(status_code=409, detail=t("conductor_backup.no_return_closed"))
        outcome = "handed_back" if result.done else "handed_back_partial"
        return _back(cluster_slug, "cluster-active", cluster_takeover=outcome)

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/no-return")
async def no_return(request: Request, cluster_slug: str) -> RedirectResponse:
    """The button "Kein Zurück": closes the cluster's hand-back for good (admins; nothing is written to PVE)."""

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        done = cluster_takeover.no_return(cluster["id"], settings_actor(request), datetime.now(UTC))
        return _back(cluster_slug, "cluster-active", **({"cluster_takeover": "no_return"} if done else {}))

    return await _run(handle)


def _minutes(form: FormData) -> int:
    value = form.get("minutes")
    if value == "custom":
        value = form.get("minutes_custom")
    return validate.number(str(value or ""), switch_view.PAUSE_MIN, switch_view.PAUSE_MAX, "minutes")


def _change(request: Request, cluster: dict[str, Any], state: str | None, until: datetime | None) -> None:
    now = datetime.now(UTC)
    key = str(cluster["id"])
    old = switch_view.cluster_switch(db.list_switches(), cluster["id"], now)["state"]
    if state is None:
        db.clear_switch("cluster", key)
        new = "running"
    else:
        db.set_switch("cluster", key, state, until, settings_actor(request))
        new = f"{state} until {until.isoformat()}" if until else state
    _audit(request, "conductor.cluster_switch", cluster["slug"], f"{old} -> {new}")


@router.post("/clusters/{cluster_slug}/conductor/pause")
async def pause(request: Request, cluster_slug: str) -> RedirectResponse:
    """The cluster's own pause (15-1440 minutes): no new backup starts, what runs finishes, nothing is aborted."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        minutes = _minutes(form)
        if switch_view.cluster_switch(db.list_switches(), cluster["id"], datetime.now(UTC))["state"] == "stopped":
            raise HTTPException(status_code=409, detail=t("switch.pause_while_stopped"))
        _change(request, cluster, "pause", datetime.now(UTC) + timedelta(minutes=minutes))
        return _back(cluster_slug)

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/stop")
async def stop(request: Request, cluster_slug: str) -> RedirectResponse:
    """The cluster's own stop until "continue": Backup Sentinel's running backups of the cluster are aborted, the emergency
    jobs are no longer pushed (they take over after their time)."""

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        if switch_view.cluster_switch(db.list_switches(), cluster["id"], datetime.now(UTC))["state"] != "stopped":
            _change(request, cluster, "stop", None)
        return _back(cluster_slug)

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/continue")
async def resume(request: Request, cluster_slug: str) -> RedirectResponse:
    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        if switch_view.cluster_switch(db.list_switches(), cluster["id"], datetime.now(UTC))["state"] != "running":
            _change(request, cluster, None, None)
        return _back(cluster_slug)

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/guest/{vmid}/confirm-target")
async def confirm_target(request: Request, cluster_slug: str, vmid: int) -> RedirectResponse:
    """A6: the admin accepts that a guest is backed up to another target than its former job's (a full backup)."""
    form = await request.form()

    def handle() -> RedirectResponse:
        from app.services.conductor import backup_exec

        cluster = _cluster(cluster_slug)
        storage = validate.storage_name(str(form.get("storage") or ""), "storage")
        backup_exec.confirm_target(cluster["id"], vmid, storage)
        _audit(request, "conductor.backup_target_confirmed", cluster_slug, f"guest {vmid} -> {storage}")
        return _back(cluster_slug, "cluster-active")

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/guest/{vmid}/acknowledge")
async def acknowledge_attention(request: Request, cluster_slug: str, vmid: int) -> RedirectResponse:
    """L1: the admin has seen why a guest needs attention (two failed attempts in one night, or PVE refused its
    start): the mark goes until the next such case. Audited."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        if vmid not in {g["vmid"] for g in db.list_cluster_guests(cluster["id"])}:
            raise HTTPException(status_code=404, detail="VM not found")
        now = datetime.now(UTC)
        db.ack_attention(cluster["id"], vmid, now)
        _audit(request, "conductor.attention_acknowledged", cluster_slug, f"guest {vmid}")
        raw = str(form.get("vm_id") or "")
        target = (
            f"/clusters/{cluster_slug}?vm={int(raw)}#overview"
            if raw.isdigit()
            else f"/clusters/{cluster_slug}#overview"
        )
        return RedirectResponse(url=target, status_code=status.HTTP_303_SEE_OTHER)

    return await _run(handle)


def _guest_back(slug: str, form: FormData, **params: str) -> RedirectResponse:
    """Back to the guest's expanded row in the overview."""
    raw = str(form.get("vm_id") or "")
    query = "&".join([*([f"vm={int(raw)}"] if raw.isdigit() else []), *(f"{k}={v}" for k, v in params.items())])
    return RedirectResponse(
        url=f"/clusters/{slug}{'?' + query if query else ''}#overview", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/clusters/{cluster_slug}/conductor/guest/{vmid}/backup-now")
async def backup_now(request: Request, cluster_slug: str, vmid: int) -> RedirectResponse:
    """A backup of this guest on request: now or in the coming night, with an optional comment and the days its
    snapshot stays protected (0: not at all). Admin only, audited. The planner starts it; nothing is sent here."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        run = validate.choice(str(form.get("run") or "now"), ("now", "night"), "run")
        days = 0
        if str(form.get("protect") or "days") != "none":
            days = validate.number(str(form.get("protect_days") or backup_request.PROTECT_DAYS_DEFAULT), 1,
                                   backup_request.PROTECT_DAYS_MAX, "protect_days")  # fmt: skip
        comment = backup_request.comment_text(form.get("comment"))
        try:
            request_id = backup_request.create(cluster, vmid, run=run, comment=comment, protect_days=days,
                                               actor=settings_actor(request), now=datetime.now(UTC))  # fmt: skip
        except backup_request.Refused as refused:
            return _guest_back(cluster_slug, form, backup_refused=refused.reason)
        details = f"guest {vmid}: request {request_id}, {run}, protected {days} d" + (
            f", {comment!r}" if comment else ""
        )
        _audit(request, "conductor.backup_requested", cluster_slug, details)
        return _guest_back(cluster_slug, form)

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/guest/{vmid}/backup-now/{request_id}/withdraw")
async def backup_now_withdraw(request: Request, cluster_slug: str, vmid: int, request_id: int) -> RedirectResponse:
    """Take an open request back (not one whose backup runs: that is never aborted here). Audited."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        if backup_request.withdraw(cluster, vmid, request_id, datetime.now(UTC)):
            _audit(request, "conductor.backup_request_withdrawn", cluster_slug, f"guest {vmid}: request {request_id}")
        return _guest_back(cluster_slug, form)

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/guest/{vmid}/backup-now/{request_id}/release")
async def backup_now_release(request: Request, cluster_slug: str, vmid: int, request_id: int) -> RedirectResponse:
    """End the protection of a requested backup's snapshot early (the plan removes the flag). Audited."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        if backup_request.release(cluster, vmid, request_id, datetime.now(UTC)):
            _audit(request, "conductor.backup_protection_released", cluster_slug,
                   f"guest {vmid}: request {request_id}")  # fmt: skip
        return _guest_back(cluster_slug, form)

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/takeover-item")
async def takeover_item(request: Request, cluster_slug: str) -> RedirectResponse:
    """R4: a job a hand-back left alone - switch it on anyway, or mark it as dealt with (audited)."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        row_id = validate.number(str(form.get("takeover_id") or ""), 1, 2**62, "takeover_id")
        action = validate.choice(str(form.get("action") or ""), ("enable", "dismiss"), "action")
        why = cluster_takeover.resolve_item(cluster["id"], row_id, action, settings_actor(request), datetime.now(UTC))
        if why:
            raise Invalid(f"takeover_id: {why}")
        return _back(cluster_slug, "cluster-active")

    return await _run(handle)


# --- maintenance windows (a planned pause of the cluster with a reason) ---
# Who may: exactly who may pause the cluster - admins (state-changing requests default to admin, app.web.auth;
# the origin check of app.web.csrf covers these forms like every other POST).


def _back_settings(slug: str, **params: str) -> RedirectResponse:
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return RedirectResponse(
        url=f"/clusters/{slug}{'?' + query if query else ''}#run-maintenance", status_code=status.HTTP_303_SEE_OTHER
    )


def _back_from(form: Any, slug: str, **params: str) -> RedirectResponse:
    """Back to the tab the status line was used in (`tab`: the Run tab or the tab "Wartung")."""
    if str(form.get("tab") or "") == "run-maintenance":
        return _back_settings(slug, **params)
    return _back(slug, **params)


def _window(cluster: dict[str, Any], window_id: int) -> dict[str, Any]:
    row = db.get_maintenance(window_id)
    if row is None or row["cluster_id"] != cluster["id"]:
        raise HTTPException(status_code=404, detail="Maintenance window not found")
    return row


def _spec(fields: Any, reason: str) -> str:
    return f"{maintenance.describe(fields, ZoneInfo(DEFAULT_TIMEZONE))} — {reason}"


@router.post("/clusters/{cluster_slug}/conductor/maintenance")
async def maintenance_create(request: Request, cluster_slug: str) -> RedirectResponse:
    """A new maintenance window (one-time or weekly); validated on the server, back to the tab "Wartung"."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        now = datetime.now(UTC)
        try:
            fields = maintenance.parse_form(form, ZoneInfo(DEFAULT_TIMEZONE), now)
        except maintenance.Invalid as error:
            return _back_settings(cluster_slug, maint_error=error.key.removeprefix("maintenance."))
        db.insert_maintenance(cluster["id"], fields, settings_actor(request), now)
        _audit(request, "conductor.maintenance_created", cluster["slug"], f"created: {_spec(fields, fields['reason'])}")
        return _back_settings(cluster_slug, maint="saved")

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/maintenance/{window_id}")
async def maintenance_edit(request: Request, cluster_slug: str, window_id: int) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        row = _window(cluster, window_id)
        now = datetime.now(UTC)
        try:
            fields = maintenance.parse_form(form, ZoneInfo(DEFAULT_TIMEZONE), now)
        except maintenance.Invalid as error:
            return _back_settings(cluster_slug, maint_error=error.key.removeprefix("maintenance."))
        db.update_maintenance(window_id, fields, settings_actor(request), now)
        old = maintenance.describe(row, ZoneInfo(DEFAULT_TIMEZONE))
        new = maintenance.describe(fields, ZoneInfo(DEFAULT_TIMEZONE))
        _audit(
            request, "conductor.maintenance_changed", cluster["slug"], f"changed: {old} -> {new} — {fields['reason']}"
        )
        return _back_settings(cluster_slug, maint="saved")

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/maintenance/{window_id}/delete")
async def maintenance_delete(request: Request, cluster_slug: str, window_id: int) -> RedirectResponse:
    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        row = _window(cluster, window_id)
        db.delete_maintenance(window_id)
        _audit(request, "conductor.maintenance_deleted", cluster["slug"], f"deleted: {_spec(row, row['reason'])}")
        return _back_settings(cluster_slug, maint="deleted")

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/maintenance-end")
async def maintenance_end(request: Request, cluster_slug: str) -> RedirectResponse:
    """End the maintenance that holds now: only the current occurrence of each window (a weekly series goes on
    next week). A manual pause or stop of the cluster is not touched."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        now = datetime.now(UTC)
        for window, occ in maintenance_view.end_now(cluster["id"], now, settings_actor(request)):
            fields = {"kind": window.kind, "start_at": occ.start if window.kind == "once" else None,
                      "weekday": window.weekday, "start_time": window.start_time,
                      "duration_minutes": window.duration_minutes}  # fmt: skip
            _audit(request, "conductor.maintenance_ended", cluster["slug"], f"ended: {_spec(fields, window.reason)}")
        return _back_from(form, cluster_slug)

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/maintenance-extend")
async def maintenance_extend(request: Request, cluster_slug: str) -> RedirectResponse:
    """Extend the maintenance that holds now by one of the offered steps: only the current occurrence (a weekly
    series keeps its duration next week)."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        now = datetime.now(UTC)
        raw = str(form.get("minutes") or "")
        try:
            done = maintenance_view.extend_now(
                cluster["id"], now, int(raw) if raw.isdigit() else 0, settings_actor(request)
            )
        except maintenance.Invalid as error:
            return _back_from(form, cluster_slug, maint_error=error.key.removeprefix("maintenance."))
        if done is None:
            return _back_from(form, cluster_slug, maint_error="err_not_running")
        window, occ, end = done
        fields = {"kind": window.kind, "start_at": occ.start if window.kind == "once" else None,
                  "weekday": window.weekday, "start_time": window.start_time,
                  "duration_minutes": int((end - occ.start).total_seconds() // 60)}  # fmt: skip
        _audit(
            request, "conductor.maintenance_extended", cluster["slug"],
            f"extended: {_spec(fields, window.reason)}",
        )  # fmt: skip
        return _back_from(form, cluster_slug, maint="extended")

    return await _run(handle)
