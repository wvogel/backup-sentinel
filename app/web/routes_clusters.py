from __future__ import annotations

import logging
import time as _time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import ValidationError as PydanticValidationError
from starlette import status

from app import db, db_restore
from app.config import BACKUP_DAY_OFFSET_HOURS, DEFAULT_TIMEZONE
from app.i18n import get_language, t
from app.models import RestoreTestCreate
from app.services import hardware, job_view, report_archive, sync_progress, topology_store
from app.services import offsite_sync as offsite_sync_service
from app.services.backup_status import RESTORE_CLASSES, assess_slow_backup, format_duration
from app.services.bootstrap import slugify_cluster
from app.services.conductor import (
    dryrun,
    proposal_store,
    pve_prune,
    pve_retention,
    readiness,
    switch_view,
    takeover_view,
    timeline_view,
)
from app.services.conductor import page as conductor_page
from app.services.conductor import task_log as conductor_task_log
from app.services.human_format import format_rate, format_size, format_size_disk
from app.services.proxmox_progress import running_backup_progress_cached, running_backup_progress_peek
from app.services.reporting import build_compliance_summary
from app.services.vzdump_log import parse_size
from app.web import activity, offsite_view
from app.web.common import common_context, datetime_local, settings_actor, templates, vol_seg_class
from app.web.sync import background_sync, refresh_sync_job_states, sync_executor, sync_logs, syncing_clusters

router = APIRouter()
logger = logging.getLogger(__name__)

# sync-status cache: (cluster slug, language) → (timestamp, result). The labels
# are translated, so each language needs its own entry.
_sync_status_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_SYNC_STATUS_TTL = 2.0  # Sekunden


@router.post("/clusters/{cluster_slug}/rename")
def rename_cluster(request: Request, cluster_slug: str, name: str = Form(...)) -> RedirectResponse:
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    new_slug = slugify_cluster(name)
    if new_slug != cluster_slug:
        existing = db.get_cluster_by_slug(new_slug)
        if existing:
            raise HTTPException(status_code=409, detail=t("errors.cluster_name_exists"))
    old_name = cluster["name"]
    new_name = name.strip()
    db.rename_cluster(cluster["id"], new_name, new_slug)
    try:
        db.append_audit_event(
            settings_actor(request),
            "cluster.renamed",
            cluster_slug,
            f"old={old_name}, new={new_name}",
        )
    except Exception:
        logger.warning("An audit entry could not be written", exc_info=True)
    return RedirectResponse(url="/settings", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/clusters/{cluster_slug}/delete")
def delete_cluster(request: Request, cluster_slug: str) -> RedirectResponse:
    cluster = db.get_cluster_by_slug(cluster_slug)
    cluster_name = cluster["name"] if cluster else cluster_slug
    deleted = db.delete_cluster(cluster_slug)
    if not deleted:
        raise HTTPException(status_code=404, detail="Cluster not found")
    try:
        db.append_audit_event(
            settings_actor(request),
            "cluster.deleted",
            cluster_slug,
            f"name={cluster_name}",
        )
    except Exception:
        logger.warning("An audit entry could not be written", exc_info=True)
    return RedirectResponse(url="/settings", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/clusters/{cluster_slug}/sync")
def sync_cluster(cluster_slug: str, next: str = Form(default="")) -> RedirectResponse:
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    if not cluster["api_user"] or not cluster["token_id"] or not cluster["token_secret"]:
        raise HTTPException(status_code=409, detail="Cluster is not fully registered")
    if cluster["id"] not in syncing_clusters:
        syncing_clusters.add(cluster["id"])
        sync_executor.submit(background_sync, cluster)
    redirect_url = next if next in ("/settings",) else f"/clusters/{cluster['slug']}"
    return RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)


def running_backup_info(progress: dict | None, typical_seconds: int | None = None) -> dict:
    """Labels for a running backup: banner tile lines, slow warning and row tooltip."""
    progress = progress or {}
    slow = assess_slow_backup(progress, typical_seconds)
    percent = progress.get("percent")
    details: list[str] = []
    if progress.get("written_bytes") and progress.get("target_bytes"):
        details.append(
            t(
                "progress.written_of",
                written=format_size(progress["written_bytes"]),
                total=format_size(progress["target_bytes"]),
            )
        )
    if progress.get("eta_short"):
        details.append(t("cluster.running_until", time=progress["eta_short"]))
    rates: list[str] = []
    read_bps = parse_size(progress.get("read_label"))
    write_bps = parse_size(progress.get("write_label"))
    if read_bps is not None and write_bps is not None:
        read, write = format_rate(read_bps), format_rate(write_bps)
        if read == write:
            rates.append(t("cluster.running_rw", rate=read))
        else:
            rates.append(t("cluster.running_read", rate=read))
            rates.append(t("cluster.running_write", rate=write))
        details.append(" · ".join(rates))
    parts = ([t("cluster.running_percent", pct=percent)] if percent is not None else []) + details
    return {
        "percent": percent,
        # Tile lines in the running banner (size, end, throughput).
        "details": details or [t("cluster.backup_running")],
        "line": " · ".join(parts) or t("cluster.backup_running"),
        "warning": t("cluster.running_slow", typical=format_duration(slow[0])) if slow else "",
        "title": progress.get("title", ""),
        # Disk bar of the tile: one segment per disk (width ∝ size, colour =
        # storage), filled up to what the backup has sent of it.
        "disks": [
            {
                "dev": d["dev"],
                "label": f"{d['dev']} · {format_size_disk(d['size_bytes'])}",
                "tip": f"{d['dev']} {format_size_disk(d['size_bytes'])} · {d['storage']}",
                "cls": vol_seg_class(d["storage"]),
                "flex": max(1, d["size_bytes"] // 1_000_000),
                "fill": d["fill"],
            }
            for d in progress.get("disks") or []
        ],
    }


def running_count_label(count: int) -> str:
    return t("cluster.running_one" if count == 1 else "cluster.running_other", count=count)


@router.get("/api/clusters/{cluster_slug}/sync-progress")
def get_sync_progress(cluster_slug: str) -> JSONResponse:
    """Live progress of the replication syncs running in this cluster's diagram."""
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404)
    # Also notices replications that started or ended since the last sync
    # ("_changed": the page reloads to redraw the diagram).
    try:
        changed = refresh_sync_job_states(cluster["id"])
    except Exception:
        logger.exception("Sync job check failed for cluster %s", cluster["slug"])
        changed = False
    progress: dict = sync_progress.live_progress(cluster["id"])
    if changed:
        progress["_changed"] = True
    return JSONResponse(progress)


@router.get("/api/clusters/{cluster_slug}/sync-status")
def get_sync_status(cluster_slug: str, since: int = 0):
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404)
    cid = cluster["id"]

    now = _time.monotonic()
    cache_key = (cluster_slug, get_language())
    cache_entry = _sync_status_cache.get(cache_key)
    if cache_entry is None or (now - cache_entry[0]) >= _SYNC_STATUS_TTL:
        buf = list(sync_logs.get(cid, []))
        progress, complete = running_backup_progress_cached(
            cluster, [node["name"] for node in db.list_nodes(cluster["id"])]
        )
        typical = db.typical_backup_durations(cid) if progress else {}
        serializable_progress = {
            str(vmid): running_backup_info(item, typical.get(vmid)) for vmid, item in progress.items()
        }
        extra: dict[str, Any] = {}
        try:
            offsite, offsite_pending, offsite_watch = offsite_view.for_cluster(cluster)
            # vmid -> the guest being synced offsite right now (marker, tooltip, volume states).
            extra = {"offsite_sync": offsite, "offsite_pending": offsite_pending, "offsite_watch": offsite_watch}
        except Exception:  # left out: the page keeps what it shows (and ages it out) instead of clearing it
            logger.exception("Offsite sync progress of cluster %s not read", cluster["slug"])
        cached = {
            "syncing": cid in syncing_clusters,
            **extra,
            "log": buf,
            "offset": len(buf),
            "backup_progress": serializable_progress,
            # All nodes answered: what is not listed is not running.
            "backup_progress_complete": complete,
            "running_count_label": running_count_label(len(serializable_progress)),
        }
        _sync_status_cache[cache_key] = (now, cached)
    else:
        cached = cache_entry[1]

    return {**cached, "log": cached["log"][since:]}


@router.get("/api/clusters/{cluster_slug}/vms/{vm_id}/history")
def vm_history(cluster_slug: str, vm_id: int) -> dict:
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster or not db.get_vm_for_cluster(cluster["id"], vm_id):
        raise HTTPException(status_code=404, detail="VM not found")
    return {"events": history_days(db.vm_backup_history(vm_id, days=HISTORY_DAYS), datetime.now(UTC))}


HISTORY_DAYS = 30
_HISTORY_VALUES = ("size_bytes", "duration_seconds", "throughput_bps", "reused_pct", "full_backup")


def history_days(events: list[dict[str, Any]], now: datetime, days: int = HISTORY_DAYS) -> list[dict[str, Any]]:
    """One entry per backup day of the last `days`, oldest first, today last: a bar is a day. A day without a
    backup is an entry of its own (status "none", no values), so the charts keep their time axis."""
    by_day = {event["day"]: event for event in events}
    local = now.astimezone(ZoneInfo(DEFAULT_TIMEZONE)) - timedelta(hours=BACKUP_DAY_OFFSET_HOURS)
    today: date = local.date()
    out = []
    for back in range(days - 1, -1, -1):
        day = today - timedelta(days=back)
        event = by_day.get(day)
        if event is None:
            out.append({"date": day.isoformat(), "label": day.strftime("%d.%m."), "status": "none", "backups": 0}
                       | dict.fromkeys(_HISTORY_VALUES))  # fmt: skip
            continue
        out.append(
            {
                "date": event["started_at"].isoformat(),
                "label": datetime_local(event["started_at"], "%d.%m. %H:%M"),
                "status": event["status"],
                "backups": event["backups"],
            }
            | {key: event[key] for key in _HISTORY_VALUES}
        )
    return out


@router.get("/clusters/{cluster_slug}/vms/{vm_id}/restore-tests", response_class=HTMLResponse)
def vm_restore_tests(request: Request, cluster_slug: str, vm_id: int) -> HTMLResponse:
    """The VM's restore tests as an HTML fragment for its details section."""
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster or not db.get_vm_for_cluster(cluster["id"], vm_id):
        raise HTTPException(status_code=404, detail="VM not found")
    # The last screen picture a test kept is linked at its run, as on /restore (admins only).
    admin = getattr(request.state, "role", "admin") == "admin"
    context = {"entries": db.vm_restore_history(vm_id), "screens": db_restore.screen_stamps() if admin else {}}
    return templates.TemplateResponse(request, "_vm_restore_tests.html", common_context(request) | context)


@router.get("/clusters/{cluster_slug}/vms/{vm_id}/backup-request", response_class=HTMLResponse)
def vm_backup_request(request: Request, cluster_slug: str, vm_id: int) -> HTMLResponse:
    """The VM's box "Backup" (a backup on request: the button for admins, its requests for everyone) as an HTML
    fragment for its details section; empty when there is nothing to show."""
    from app.services.conductor import backup_request

    cluster = db.get_cluster_by_slug(cluster_slug)
    vm = db.get_vm_for_cluster(cluster["id"], vm_id) if cluster else None
    if not cluster or not vm:
        raise HTTPException(status_code=404, detail="VM not found")
    admin = getattr(request.state, "role", "admin") == "admin"
    try:
        box = backup_request.box(cluster, vm, admin, datetime.now(UTC))
    except Exception:
        logger.exception("Backups on request of VM %s in cluster %s could not be read", vm_id, cluster["slug"])
        box = None
    notice = request.query_params.get("refused")
    context = {"cluster": cluster, "box": box, "notice": notice if notice in backup_request.REFUSALS else None}
    return templates.TemplateResponse(request, "_vm_backup_request.html", common_context(request) | context)


@router.get("/clusters/{cluster_slug}/vms/{vm_id}/backup-settings", response_class=HTMLResponse)
def vm_backup_settings(request: Request, cluster_slug: str, vm_id: int) -> HTMLResponse:
    """The VM's backup settings (form for admins, a summary for the other roles) as an HTML
    fragment for its details section; empty when there is nothing to show."""
    cluster = db.get_cluster_by_slug(cluster_slug)
    vm = db.get_vm_for_cluster(cluster["id"], vm_id) if cluster else None
    if not cluster or not vm:
        raise HTTPException(status_code=404, detail="VM not found")
    admin = getattr(request.state, "role", "admin") == "admin"
    try:
        settings = conductor_page.guest_settings(cluster, vm, admin)
    except Exception:
        logger.exception("Backup settings of VM %s in cluster %s could not be read", vm_id, cluster["slug"])
        settings = {"error": True} if admin else None
    context = {"cluster": cluster, "settings": settings}
    return templates.TemplateResponse(request, "_vm_backup_settings.html", common_context(request) | context)


def _fleecing_notice(request: Request) -> dict | None:
    from app.services.conductor import fleecing_storage

    return fleecing_storage.notice(request.query_params)


def _proposal_notice(request: Request) -> dict[str, int] | None:
    """The numbers apply-proposal sends back in the query string."""
    try:
        values = {key: int(request.query_params[key]) for key in ("applied", "conflicts", "kept")}
    except KeyError, ValueError:
        return None
    return values if all(0 <= v < 100_000 for v in values.values()) else None


def _dry_run_on(cluster: dict, topology: dict) -> bool:
    """Whether the Run tab offers the dry-run box (it is loaded when the tab opens)."""
    try:
        return timeline_view.dry_run_on(cluster["id"], topology, db.list_pbs_connections())
    except Exception:
        logger.exception("The dry-run switches of cluster %s could not be read", cluster["slug"])
        return False


def _dry_run_box(cluster: dict, week: bool = False) -> dict | None:
    """The Run tab's dry-run box (None: no dry run on, or it could not be read); `week`: the last seven days
    instead of the last 24 hours."""
    try:
        return timeline_view.load(cluster, back=timeline_view.WEEK if week else timeline_view.BACK)
    except Exception:
        logger.exception("The dry run of cluster %s could not be read", cluster["slug"])
        return None


@router.get("/clusters/{cluster_slug}/conductor/run-fragment", response_class=HTMLResponse)
def dry_run_fragment(request: Request, cluster_slug: str, span: str = "") -> HTMLResponse:
    """The dry-run box on its own (read-only, any role): the Run tab asks for it
    once a minute while it is open. `span=week`: the week view (seven days back)."""
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    run = _dry_run_box(cluster, week=span == "week")
    if run is None:
        return HTMLResponse("", status_code=204)
    return templates.TemplateResponse(
        request, "_conductor_run.html", common_context(request) | {"run": run, "cluster": cluster}
    )


@router.get("/clusters/{cluster_slug}/conductor/lights-fragment", response_class=HTMLResponse)
def lights_fragment(request: Request, cluster_slug: str, dialogs: bool = False) -> HTMLResponse:
    """The maintenance lights of the cluster's diagram on their own (read-only, any role; from the last tick,
    never a new read): the open page asks for them every few seconds, so a task that has ended leaves the
    light and its dialog without a reload. 204 without a recent tick."""
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    try:
        topology = topology_store.load(cluster["id"])
        lights = conductor_page.lights(topology, proposal_store.pbs_hosts(db.list_pbs_connections()))
    except Exception:
        logger.exception("Maintenance lights of cluster %s could not be built", cluster["slug"])
        lights = {}
    if not lights:
        return HTMLResponse("", status_code=204)
    return templates.TemplateResponse(
        request,
        "_conductor_lights_fragment.html",
        common_context(request) | {"lights": lights, "cluster": cluster, "dialogs": dialogs},
    )


def _cluster_owns_task(cluster: dict, task: dict) -> bool:
    """Whether an own task belongs to this cluster's Run tab: its own backup, or a task on a datastore of its
    diagram (what the box shows) - from the stored row, never from what the client sends."""
    if task.get("kind") == "backup":
        return task.get("cluster_id") == cluster["id"]
    host_of = {c["id"]: job_view.pbs_host(c["api_url"]) for c in db.list_pbs_connections()}
    stores = set(dryrun.topology_stores(topology_store.load(cluster["id"]), host_of))
    return (task.get("pbs_host"), task.get("store")) in stores


@router.get("/clusters/{cluster_slug}/conductor/task-log/{task_id}")
def own_task_log(request: Request, cluster_slug: str, task_id: int) -> PlainTextResponse:
    """The end of an own task's log, read live from its PBS (or PVE, an own backup) - admins only (it asks PBS
    and PVE, as the readiness checklist). Plain text: the log is the task's own (untrusted) text, the Run tab
    puts it in with textContent. The task must belong to this cluster (`_cluster_owns_task`); the PBS/PVE and the
    UPID come from the stored row. 502 when the log is gone or its PBS/PVE does not answer; header
    `X-Log-Truncated` when only the last lines are sent."""
    if getattr(request.state, "role", "admin") != "admin":
        raise HTTPException(status_code=403, detail="Forbidden")
    cluster = db.get_cluster_by_slug(cluster_slug)
    task = db.get_own_task(task_id) if cluster else None
    if not cluster or not task or not _cluster_owns_task(cluster, task):
        raise HTTPException(status_code=404, detail="Not found")
    log = conductor_task_log.full_log(task)
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if "error" in log:
        key = "conductor.rt_log_gone_pve" if task["kind"] == "backup" else "conductor.rt_log_gone"
        return PlainTextResponse(t(key), status_code=502, headers=headers)
    if log["truncated"]:
        headers["X-Log-Truncated"] = str(log["first"])
    return PlainTextResponse("\n".join(log["lines"]), headers=headers)


@router.get("/clusters/{cluster_slug}/conductor/readiness-fragment", response_class=HTMLResponse)
def readiness_fragment(request: Request, cluster_slug: str, fresh: int = 0) -> HTMLResponse:
    """The readiness checklist of the tab "Bereitschaft" (admins only; read-only: it asks
    PVE and PBS with GET requests). Cached for a minute; `?fresh=1` asks again."""
    if getattr(request.state, "role", "admin") != "admin":
        raise HTTPException(status_code=403, detail="Forbidden")
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    try:
        view = readiness.view(readiness.check_cluster(cluster["id"], fresh=bool(fresh)))
    except Exception:
        logger.exception("The readiness of cluster %s could not be checked", cluster["slug"])
        return HTMLResponse("", status_code=503)
    return templates.TemplateResponse(
        request, "_conductor_readiness.html", common_context(request) | {"view": view, "cluster": cluster}
    )


def _ops_problems(cluster_id: int, cluster_active: dict[str, Any] | None) -> list[Any]:
    """Once the cluster's hand-back is closed ("Kein Zurück"): the emergency jobs that are absent or not pushed,
    in the cluster's own namespaces (the tab "Betrieb" marks only these then); else nothing."""
    if not cluster_active or not cluster_active.get("no_return"):
        return []
    try:
        return readiness.emergency_open(cluster_id, activity.cluster_places(cluster_id))
    except Exception:
        logger.exception("The emergency jobs of cluster %s could not be checked", cluster_id)
        return []


def _saved_guest(request: Request, vm_rows: list[dict[str, Any]]) -> str | None:
    """The name of the guest whose settings were just saved (`?vm=<id>&saved=1`, sent back by the
    guests route); only a guest of this cluster counts."""
    if request.query_params.get("saved") != "1":
        return None
    try:
        vm_id = int(request.query_params["vm"])
    except KeyError, ValueError:
        return None
    return next((row["vm_name"] for row in vm_rows if row["id"] == vm_id), None)


@router.get("/clusters/{cluster_slug}", response_class=HTMLResponse)
def cluster_detail(request: Request, cluster_slug: str) -> HTMLResponse:
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    vm_rows = db.vm_governance_rows(cluster["id"])
    nodes = db.list_nodes(cluster["id"])
    # Never wait for PVE here: the page's poll fills in progress right away
    # when nothing recent is cached.
    live_backup_progress, live_complete = running_backup_progress_peek(cluster, [node["name"] for node in nodes])
    progress_pending = live_backup_progress is None
    # Offsite syncs: only what a recent poll already found (a PBS is never asked while the page loads).
    offsite_sync = offsite_view.peek(cluster["id"])
    try:  # the stored job state (what the diagram shows): a sync of this cluster's stores runs
        offsite_watch = offsite_sync_service.watching(cluster["id"])
    except Exception:
        logger.exception("Offsite sync state of cluster %s not read", cluster["slug"])
        offsite_watch = False
    progress_pending = progress_pending or offsite_sync is None or (offsite_watch and not offsite_sync)
    offsite_sync = offsite_sync or {}
    # Complete live data from PVE says what runs; the sync's in-progress
    # placeholders (a failed backup leaves one behind) only count without it.
    live_complete = live_backup_progress is not None and live_complete
    live_backup_progress = live_backup_progress or {}
    running_backups = []
    typical = db.typical_backup_durations(cluster["id"]) if live_backup_progress else {}
    for row in vm_rows:
        row["live_backup_progress"] = live_backup_progress.get(row["vmid"])
        row["running"] = None
        if row["live_backup_progress"] or (row["in_progress_since"] and not live_complete):
            row["running"] = running_backup_info(row["live_backup_progress"], typical.get(row["vmid"]))
            running_backups.append(row)
    # What each node is built of and gives out, what each guest is given (tooltips at the node's name and tab and at
    # the guest's name; a pinned guest carries a pin).
    for node in nodes:
        node["hw_tip"] = hardware.node_tooltip(node, vm_rows, t)
    for row in vm_rows:
        row["hw_tip"] = hardware.guest_tooltip(row, t)
        row["pinned"] = bool((row.get("hw") or {}).get("affinity"))
    # Compliance counts every documented test (the list itself lives on /restore).
    restore_tests = db.recent_restore_tests(cluster["id"])
    encryption = db.encryption_audit(cluster["id"])
    topology = topology_store.load(cluster["id"])
    topology_store.mark_lines(topology)
    admin = getattr(request.state, "role", "admin") == "admin"
    try:
        conductor = conductor_page.build(cluster, vm_rows, topology, admin)
    except Exception:
        logger.exception("Conductor settings of cluster %s could not be read", cluster["slug"])
        conductor = None
    try:
        lights = conductor_page.lights(topology, proposal_store.pbs_hosts(db.list_pbs_connections()))
    except Exception:
        logger.exception("Maintenance lights of cluster %s could not be built", cluster["slug"])
        lights = {}
    try:
        switch = switch_view.run_tab_line(cluster["id"], topology, db.list_pbs_connections(), datetime.now(UTC))
    except Exception:
        logger.exception("The conductor's switches for cluster %s could not be read", cluster["slug"])
        switch = None
    try:  # stage 3: the box "Aktiver Betrieb" of the cluster (database only)
        from app.services.conductor import cluster_takeover

        cluster_active = cluster_takeover.page_view(cluster["id"], datetime.now(UTC))
    except Exception:
        logger.exception("The active operation of cluster %s could not be read", cluster["slug"])
        cluster_active = None
    try:  # the shield and the datastore symbol beside the sync button (for every role; database only)
        from app.web.routes_dashboard import _maintenance

        conducted = db.get_conductor_cluster(cluster["id"])["mode"] == "active"
        maintenance = _maintenance(cluster["id"]) if conducted else None
    except Exception:
        logger.exception("The conductor marks of cluster %s could not be read", cluster["slug"])
        conducted, maintenance = False, None
    try:  # PVE prunes by itself (task 9c): from stored data; the box for admins and operators, a marker for all
        pve_box = pve_prune.box(cluster, admin=getattr(request.state, "role", "admin") == "admin")
    except Exception:
        logger.exception("The PVE retention of cluster %s could not be read", cluster["slug"])
        pve_box = None
    role = getattr(request.state, "role", "admin")
    try:  # the cluster's maintenance windows (database only): the tab "Wartung" (admins), the status line, the wrench
        from app.services.conductor import maintenance_view

        now = datetime.now(UTC)
        stopped = bool(cluster_active and (cluster_active.get("switch") or {}).get("state") == "stopped")
        maint_status = maintenance_view.status(cluster["id"], now, running_backups, stopped=stopped)
        maint_box = maintenance_view.box(cluster["id"], now) if admin else None
        maint_windows = maintenance_view.wrenches(now, cluster["id"]).get(cluster["id"], [])
    except Exception:
        logger.exception("The maintenance windows of cluster %s could not be read", cluster["slug"])
        maint_status, maint_box, maint_windows = None, None, []
    run_on = _dry_run_on(cluster, topology)
    gone_box: list[dict] = []
    if run_on:  # v3.43.11: the guests no longer in PVE (database only)
        from app.services.conductor import timeline_view

        gone_box = timeline_view.gone_box(cluster["id"])
    context = {
        "cluster": cluster,
        "pve_box": pve_box if role in ("admin", "operator") else None,
        "pve_count": pve_box["count"] if pve_box else 0,
        "pve_notice": pve_retention.notice(request.query_params),
        "lights": lights,
        "switch": switch,
        "cluster_active": cluster_active,  # stage 3
        "ops_problems": _ops_problems(cluster["id"], cluster_active),
        "conducted": conducted,
        "maintenance": maintenance,
        "maint_status": maint_status,
        "maint_box": maint_box,
        "maint_windows": maint_windows,
        "maint_notice": _maint_notice(request),
        "run": run_on,
        "gone_box": gone_box,
        "nodes": nodes,
        "vm_rows": vm_rows,
        "running_backups": running_backups,
        "running_count_label": running_count_label(len(running_backups)),
        "progress_pending": progress_pending,
        "offsite_sync": offsite_sync,
        "offsite_watch": offsite_watch,
        "compliance_summary": build_compliance_summary(vm_rows, restore_tests),
        "pbs_connections": db.list_pbs_connections(cluster["id"]),
        "topology": sync_progress.with_live_progress(topology),
        "conductor": conductor,
        "conductor_notice": _proposal_notice(request),
        "fleecing_notice": _fleecing_notice(request),
        "takeover_notice": takeover_view.notice(request.query_params),
        "route_takeover_notice": _route_notice(request),  # stage 4: offsite
        "saved_guest": _saved_guest(request, vm_rows),
        "jobs_view": job_view.load_safe(cluster, datetime.now(UTC)),
        "storages_by_vmid": db.job_storages_by_vmid(cluster["id"]),
        "sparklines": db.vm_backup_sparkline_data(cluster["id"], days=31),
        "encryption": encryption,
        "unencrypted_vms": db.unencrypted_vms(cluster["id"]) if encryption["pct_encrypted"] < 100 else [],
    }
    return templates.TemplateResponse(request, "cluster.html", common_context(request) | context)


_MAINT_ERRORS = frozenset({
    "err_kind", "err_reason_missing", "err_reason_long", "err_duration", "err_duration_range", "err_time", "err_date",
    "err_weekday", "err_in_past", "err_extend", "err_not_running",
})  # fmt: skip


def _maint_notice(request: Request) -> dict[str, Any] | None:
    """The outcome of a maintenance form (`?maint=saved|deleted|extended`, `?maint_error=<key>`): a known key only."""
    from app.services.conductor import maintenance

    error = request.query_params.get("maint_error")
    if error in _MAINT_ERRORS:
        return {"ok": False, "text": t(f"maintenance.{error}", max=maintenance.REASON_MAX, min=maintenance.MIN_MINUTES,
                                       max_days=maintenance.MAX_MINUTES // 1440)}  # fmt: skip
    done = request.query_params.get("maint")
    if done in ("saved", "deleted", "extended"):
        return {"ok": True, "text": t(f"maintenance.notice_{done}")}
    return None


def save_manual_restore_tests(
    request: Request,
    vms: list[tuple[str, dict]],
    tested_at: str,
    result: str,
    recovery_type: str,
    duration_minutes: int,
    evidence_note: str,
) -> int:
    """Document restore tests by hand for ``vms`` (``(cluster slug, guest row)``
    pairs, possibly of several clusters). Validates everything first, so a bad
    entry leaves nothing saved; each saved test is audited. Returns the count."""
    try:
        parsed_date = datetime.fromisoformat(tested_at).date()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=t("errors.invalid_date")) from exc
    if not vms or any(vm is None for _slug, vm in vms):
        raise HTTPException(status_code=404, detail="VM not found")
    try:
        payloads = [
            RestoreTestCreate(
                vm_id=vm["id"],
                tested_at=parsed_date,
                result=result,
                recovery_type=recovery_type,
                duration_minutes=duration_minutes,
                evidence_note=evidence_note,
            )
            for _slug, vm in vms
        ]
    except PydanticValidationError as exc:
        # Surface the first validation problem to the user instead of a 500.
        first = exc.errors()[0]
        raise HTTPException(
            status_code=400,
            detail=f"{'.'.join(str(p) for p in first['loc'])}: {first['msg']}",
        ) from exc
    for (slug, vm), payload in zip(vms, payloads, strict=True):
        db.create_restore_test(**payload.model_dump())
        try:
            db.append_audit_event(
                settings_actor(request),
                "restore_test.added",
                f"{slug}/{vm['vmid']}",
                f"result={result}, recovery_type={recovery_type}, duration={duration_minutes}min",
            )
        except Exception:
            logger.warning("An audit entry could not be written", exc_info=True)
    return len(payloads)


@router.post("/clusters/{cluster_slug}/restore-tests")
def add_restore_test(
    request: Request,
    cluster_slug: str,
    vm_id: list[int] = Form(...),
    tested_at: str = Form(...),
    result: str = Form(...),
    recovery_type: str = Form(...),
    duration_minutes: int = Form(...),
    evidence_note: str = Form(""),
) -> RedirectResponse:
    """Kept for old bookmarks and scripts; the form now lives on /restore."""
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    vms = [(cluster_slug, db.get_vm_for_cluster(cluster["id"], single_vm_id)) for single_vm_id in vm_id]
    count = save_manual_restore_tests(request, vms, tested_at, result, recovery_type, duration_minutes, evidence_note)
    return RedirectResponse(url=f"/restore?manual={count}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/clusters/{cluster_slug}/restore-class")
def update_restore_class(
    cluster_slug: str,
    vm_id: int = Form(...),
    restore_class: str = Form(...),
) -> RedirectResponse:
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    if not db.get_vm_for_cluster(cluster["id"], vm_id):
        raise HTTPException(status_code=404, detail="VM not found")
    if restore_class not in RESTORE_CLASSES:
        raise HTTPException(status_code=400, detail="Unsupported restore class")
    db.update_vm_restore_class(vm_id, restore_class)
    return RedirectResponse(url=f"/clusters/{cluster['slug']}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/clusters/{cluster_slug}/pbs/{pbs_id}/settings")
def update_pbs_settings(
    request: Request, cluster_slug: str, pbs_id: int, namespace: str = Form(""), aliases: str = Form("")
) -> RedirectResponse:
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    if not db.update_pbs_settings(cluster["id"], pbs_id, namespace, aliases):
        raise HTTPException(status_code=404, detail="PBS not found")
    topology_store.refresh_all()
    try:
        db.append_audit_event(
            settings_actor(request),
            "pbs.settings",
            cluster_slug,
            f"pbs_id={pbs_id}, namespace={db.normalize_namespace(namespace)},"
            f" aliases={','.join(db.normalize_aliases(aliases))}",
        )
    except Exception:
        logger.warning("An audit entry could not be written", exc_info=True)
    return RedirectResponse(url="/settings", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/clusters/{cluster_slug}/report-since")
def update_report_since(request: Request, cluster_slug: str, report_since: str = Form("")) -> RedirectResponse:
    """First month the NIS2 report measures the cluster in ("YYYY-MM"; empty: since it was added)."""
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    value = report_since.strip()
    try:
        month = datetime.strptime(value, "%Y-%m").date() if value else None
    except ValueError:
        raise HTTPException(status_code=400, detail="Month must be YYYY-MM") from None
    if month != cluster.get("report_since"):
        db.set_cluster_report_since(cluster["id"], month)
        report_archive.request_archive_rebuild()
        sync_executor.submit(report_archive.rebuild_report_archive)  # now, not with the next sync
        try:
            db.append_audit_event(
                settings_actor(request), "cluster.report_since", cluster_slug, f"report_since={value or '-'}"
            )
        except Exception:
            logger.warning("An audit entry could not be written", exc_info=True)
    return RedirectResponse(url="/settings", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/clusters/{cluster_slug}/pbs/{pbs_id}/delete")
def delete_pbs_connection(request: Request, cluster_slug: str, pbs_id: int) -> RedirectResponse:
    pbs_name = str(pbs_id)
    try:
        cluster = db.get_cluster_by_slug(cluster_slug)
        if cluster:
            for conn in db.list_pbs_connections(cluster["id"]):
                if conn["id"] == pbs_id:
                    pbs_name = conn["name"]
                    break
    except Exception:
        pass
    db.delete_pbs_connection(pbs_id)
    topology_store.refresh_all()
    try:
        db.append_audit_event(
            settings_actor(request),
            "pbs.deleted",
            cluster_slug,
            f"pbs_name={pbs_name}",
        )
    except Exception:
        logger.warning("An audit entry could not be written", exc_info=True)
    return RedirectResponse(url="/settings", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/api/clusters/{cluster_slug}/bootstrap-status")
def bootstrap_status(cluster_slug: str) -> JSONResponse:
    cluster = db.get_cluster_by_slug(cluster_slug)
    if not cluster:
        raise HTTPException(status_code=404)
    pbs_conns = db.list_pbs_connections(cluster["id"])
    return JSONResponse(
        {
            "pve_registered": cluster["registered_at"] is not None,
            "pbs_count": len(pbs_conns),
            "last_pve_sync_ok": cluster.get("last_pve_sync_ok"),
        }
    )


# --- stage 4: offsite ---
def _route_notice(request: Request) -> dict | None:
    from app.services.conductor import route_view

    try:
        return route_view.notice(request.query_params)
    except Exception:
        return None


# --- end stage 4 ---
