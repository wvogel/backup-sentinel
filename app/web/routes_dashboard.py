from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app import db
from app.config import SYNC_INTERVAL_MINUTES
from app.i18n import SUPPORTED_LANGUAGES
from app.services import pbs_activity, pbs_space, sync_progress
from app.services.backup_status import pbs_sync_state, sync_freshness
from app.services.conductor import pve_prune, switch_view, timeline_view
from app.services.human_format import format_size_coarse
from app.services.proxmox_progress import cached_running_backups
from app.services.reporting import build_compliance_summary
from app.web import activity, common
from app.web.common import common_context, templates, theme_css
from app.web.sync import refresh_sync_job_states_soon

router = APIRouter()
logger = logging.getLogger(__name__)


def _restore_dashboard_panel() -> dict | None:
    """Data for the dashboard's two restore-server tiles (queue + utilization).
    Uses only cheap DB reads and the cached host snapshot — never a live call to
    the restore host, so the home page never blocks on it. None = not configured."""
    import json

    from app.db_restore import list_queued_runs, list_runs, queue_state
    from app.services import restore_config

    if not restore_config.is_configured():
        return None
    running = list_runs(limit=1, status="running")
    snap = None
    raw = db.get_settings_dict().get("restore_server.host_snapshot")
    if raw:
        try:
            snap = json.loads(raw)
        except ValueError, TypeError:
            snap = None
    host = (snap or {}).get("host") or {}
    return {
        "paused": restore_config.queue_paused(),
        "state": queue_state(),
        "run": running[0] if running else None,
        "queued": len(list_queued_runs()),
        "ram_free": host.get("ram_free"),
        "ram_total": host.get("ram_total"),
        "stores": sorted(
            (s for s in host.get("stores", []) if s.get("images")),
            key=lambda s: (s.get("order", 9999), s.get("storage", "")),
        ),
        "snapshot_at": (snap or {}).get("at"),
    }


def _maintenance(cluster_id: int) -> dict | None:
    """For a cluster whose backups Backup Sentinel conducts: how many datastores of its diagram Backup Sentinel also
    maintains (prune, GC, verify - switched to active) and which are still left to the PBS jobs. DB only."""
    try:
        from app.services import topology_store
        from app.services.conductor import dryrun, proposal_store

        stores = dryrun.topology_stores(topology_store.load(cluster_id), proposal_store.pbs_hosts())
        modes = {(d["pbs_host"], d["store"]): d["mode"] for d in db.list_conductor_datastores()}
    except Exception:
        logger.exception("The datastore modes of cluster %s could not be read", cluster_id)
        return None
    if not stores:
        return None
    missing = [f"{host} | {store}" for host, store in stores if modes.get((host, store)) != "active"]
    return {"total": len(stores), "active": len(stores) - len(missing), "missing": missing}


def _own_running() -> timeline_view.OwnRunning | None:
    """Backup Sentinel's open own tasks, read once for the lines and the pulls of this page (None: each reads itself
    and reports its own failure)."""
    try:
        return timeline_view.OwnRunning()
    except Exception:
        return None


def _dry_run_lines(now: datetime, running: timeline_view.OwnRunning | None = None) -> dict[int, str]:
    """cluster id → the muted line for the start page, for every cluster in dry
    run (one grouped query for all clusters; none when it cannot be read)."""
    try:
        return timeline_view.lines_by_cluster(now, running)
    except Exception:
        logger.exception("The dry-run lines of the start page could not be read")
        return {}


def _own_pulls(running: timeline_view.OwnRunning | None = None) -> dict[int, list[str]]:
    """cluster id → Backup Sentinel's running pulls (none when it cannot be read)."""
    try:
        return timeline_view.own_pulls_by_cluster(running)
    except Exception:
        logger.exception("The running pulls of the start page could not be read")
        return {}


def _encryption_total(summaries: list[dict]) -> dict[str, int]:
    """All clusters together, from the per-cluster counts already loaded."""
    total = sum(s["encryption"]["total_backups"] for s in summaries)
    encrypted = sum(s["encryption"]["encrypted_backups"] for s in summaries)
    return {
        "total_backups": total,
        "encrypted_backups": encrypted,
        "pct_encrypted": round(encrypted / total * 100) if total else 100,
    }


@router.get("/i18n/{lang}.js")
def i18n_catalogue(lang: str) -> Response:
    """Language and translations for the scripts. The pages link it with the deploy's cache-buster, hence the
    long cache time; it holds the catalogue only, nothing of the instance."""
    if lang not in SUPPORTED_LANGUAGES:
        raise HTTPException(status_code=404)
    return Response(
        common.i18n_script(lang),
        media_type="text/javascript",
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.get("/theme.css")
def theme_stylesheet() -> Response:
    """Colours and own CSS from Settings → Appearance. A stylesheet of its own
    instead of a <style> block, so the CSP needs no exception for inline styles.
    The pages link it with a hash of its content, hence the long cache time."""
    return Response(
        theme_css(), media_type="text/css", headers={"Cache-Control": "private, max-age=31536000, immutable"}
    )


def _switch_line(now: datetime) -> dict | None:
    """The operator's switch as a slim line, while a datastore is conducted or a switch holds."""
    try:
        return switch_view.home_line(now)
    except Exception:
        logger.exception("The conductor's switches could not be read")
        return None


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    # The per-VM governance query is the expensive one: run it once and hand
    # it to everything on this page that needs it.
    all_clusters = db.list_clusters()
    vm_rows = db.vm_governance_rows()
    clusters = db.cluster_summaries(all_clusters, vm_rows)
    restore_tests = db.recent_restore_tests()
    compliance_summary = build_compliance_summary(vm_rows, restore_tests)

    # Running backups live from PVE: the sync's in-progress markers expire
    # after 6 h, so long backups would vanish. Unreachable clusters keep them.
    registered = [c for c in all_clusters if c.get("token_secret")]
    nodes_by_cluster = db.node_names_by_cluster()
    live = cached_running_backups([(c, nodes_by_cluster.get(c["id"], [])) for c in registered])
    slug_by_id = {c["id"]: c["slug"] for c in all_clusters}
    names = {(row["cluster_id"], row["vmid"]): row["vm_name"] for row in vm_rows}
    running_by_slug = {
        slug_by_id[cid]: [names.get((cid, vmid), str(vmid)) for vmid in sorted(progress)]
        for cid, progress in live.items()
        if progress is not None
    }
    id_by_slug = {c["slug"]: c["id"] for c in all_clusters}
    pbs_by_cluster: dict[int, list[dict]] = {}
    for conn in db.list_pbs_connections():
        pbs_by_cluster.setdefault(conn["cluster_id"], []).append(conn)
    now = datetime.now(UTC)
    own_running = _own_running()  # read once for both
    dry_run_lines = _dry_run_lines(now, own_running)
    own_pulls = _own_pulls(own_running)
    try:  # PVE prunes by itself (task 9c): one line in the cluster's card
        pve_counts = pve_prune.counts()
    except Exception:
        logger.exception("The PVE retention of the clusters could not be read")
        pve_counts = {}
    try:  # clusters whose backups Backup Sentinel conducts (switched to active): a shield before the name
        conducted = {row["cluster_id"] for row in db.list_conductor_clusters() if row.get("mode") == "active"}
    except Exception:
        logger.exception("The conductor modes of the clusters could not be read")
        conducted = set()
    try:  # one wrench per maintenance window after the cluster's name (database only)
        from app.services.conductor import maintenance_view

        maint_marks = maintenance_view.wrenches(now)
    except Exception:
        logger.exception("The maintenance windows of the clusters could not be read")
        maint_marks = {}
    # Replications started since the last sync show from the next page load.
    refresh_sync_job_states_soon(list(id_by_slug.values()))
    for summary in clusters:
        if summary["cluster_slug"] in running_by_slug:
            summary["running_vms"] = running_by_slug[summary["cluster_slug"]]
        summary["sync_freshness"] = sync_freshness(
            summary["last_pve_sync_success_at"], summary["last_pve_sync_ok"], now, SYNC_INTERVAL_MINUTES
        )
        cid = id_by_slug.get(summary["cluster_slug"])
        summary["pbs_syncs"] = [
            {
                "id": conn["id"],
                "name": conn["name"],
                "state": pbs_sync_state(conn, now, SYNC_INTERVAL_MINUTES),
                "at": conn.get("last_sync_at"),
                "ok": conn.get("last_sync_ok"),
            }
            for conn in pbs_by_cluster.get(cid, [])
        ]
        # Replication (PBS sync jobs) running into this cluster's datastores,
        # from the precomputed diagram: one stored row per cluster, no PBS call.
        # Where Backup Sentinel pulls, every running pull counts (a route runs several at once), not the route once.
        summary["running_syncs"] = own_pulls.get(cid) or (sync_progress.running_syncs(cid) if cid is not None else [])
        summary["dry_run_line"] = dry_run_lines.get(cid, "")
        summary["pve_prune_count"] = pve_counts.get(cid, 0)
        summary["conducted"] = cid in conducted
        summary["maintenance"] = _maintenance(cid) if cid in conducted else None
        summary["maint_windows"] = maint_marks.get(cid, [])

    context = {
        "clusters": clusters,
        "restore_tests": restore_tests[:10],
        "compliance_summary": compliance_summary,
        "encryption": _encryption_total(clusters),
        "restore_coverage": db.restore_test_coverage(vm_rows),
        "restore_panel": _restore_dashboard_panel(),
        "switch": _switch_line(now),
    }
    return templates.TemplateResponse(request, "dashboard.html", common_context(request) | context)


@router.get("/api/pbs-activity")
def get_pbs_activity(ids: str = "") -> JSONResponse:
    """Garbage collections and verifications running on the given PBS, for the
    symbols and datastore rings of an open page. This poll is the only thing
    that asks the PBS about them (each at most every 30 s): with no page open
    nothing is asked."""
    # "<pbs id>" or "<pbs id>@<cluster id>": for that cluster's page only what concerns it (activity.concerns)
    keys: dict[str, tuple[int, int | None]] = {}
    for part in ids.split(","):
        pbs, _, cluster = part.partition("@")
        if pbs.isdigit() and (not cluster or cluster.isdigit()) and len(keys) < 200:
            keys[part] = (int(pbs), int(cluster) if cluster else None)
    wanted = {pbs for pbs, _cluster in keys.values()}
    conns = [conn for conn in db.list_pbs_connections() if conn["id"] in wanted]
    pbs_activity.refresh(conns)
    known = {conn["id"] for conn in conns}
    views = {key: activity.view(pbs, cluster_id=cluster) for key, (pbs, cluster) in keys.items() if pbs in known}
    return JSONResponse({key: view for key, view in views.items() if view})


_SPACE_SLICES = 6  # guests with a slice of their own in the circle


def _space_parts(result: dict) -> list[dict]:
    """The circle over the list: the datastore's whole size split into the
    largest guests, the other guests, what else is in use, and free room.
    Chunks guests share are spread over them by their size, so the slices
    add up to what the guests take together. Without the datastore's size
    the circle is the counted chunks alone."""
    counted = result["counted_bytes"]
    if not counted:
        return []
    known = [g for g in result["groups"] if g["bytes"]]
    known.sort(key=lambda g: -g["bytes"])
    scale = counted / sum(g["bytes"] for g in known) if known else 0
    parts = [
        {"kind": "guest", "key": g["key"], "bytes": g["bytes"] * scale, "size": g["size"]}
        for g in known[:_SPACE_SLICES]
    ]
    rest = known[_SPACE_SLICES:]
    if rest:
        parts.append(
            {
                "kind": "rest",
                "keys": [g["key"] for g in rest],
                "count": len(rest),
                "bytes": sum(g["bytes"] for g in rest) * scale,
            }
        )
    total, used, avail = result.get("total_bytes"), result["used_bytes"], result["avail_bytes"]
    if used is not None and avail is not None:
        # In use but not counted here: other namespaces, what a garbage
        # collection has yet to remove, the file system itself.
        parts.append({"kind": "other", "bytes": max(0, used - counted)})
        parts.append({"kind": "free", "bytes": avail})
        total = total or used + avail
        result["total_size"] = format_size_coarse(total)
        result["used_size"] = format_size_coarse(used)
        result["avail_size"] = format_size_coarse(avail)
        result["used_pct"] = int(100 * used // total) if total else None  # whole and truncated
    whole = sum(part["bytes"] for part in parts)
    parts = [part for part in parts if part["bytes"] > 0]
    for part in parts:
        part.setdefault("size", format_size_coarse(part["bytes"]))
        part["share"] = round(100 * part["bytes"] / whole, 2) if whole else 0
        del part["bytes"]
    result["counted_size"] = format_size_coarse(counted)
    return parts


@router.get("/api/pbs-space")
def get_pbs_space(pbs: int, store: str) -> JSONResponse:
    """What each guest's backups take on a datastore (app.services.pbs_space),
    for the list a click on its ring opens. Read from the database only: the
    PBS is asked during a sync, never here."""
    result = pbs_space.usage(pbs, store)
    largest = max((group["bytes"] or 0 for group in result["groups"]), default=0)
    for number, group in enumerate(result["groups"]):
        size = group["bytes"]
        group["key"] = f"g{number}"
        group["size"] = format_size_coarse(size) if size is not None else "–"
        group["share"] = round(100 * (size or 0) / largest, 1) if largest else 0  # bar from 0 to the largest guest
    chunk = result["chunk_bytes"]
    result["chunk_size"] = format_size_coarse(chunk) if chunk else None
    result["parts"] = _space_parts(result)
    return JSONResponse(result)
