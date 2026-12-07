"""The readiness rows of stage 3 (backups by Backup Sentinel on a cluster), registered in readiness.py's ACTIVE group.

- `cluster_dry_run`: the cluster is in dry run (no minimum time: the operator removed it on 2026-11-29) or active;
- `target_conflicts` (D8): no guest whose target is undecided (the jobs write it to several storages and it has
  no setting of its own: the guest table's "entscheiden");
- `cluster_jobs`: in dry run one note listing every enabled PVE backup job (all are switched off by the
  takeover), a legacy `vzdump.cron` job ✗; when active ✗ per enabled job that is not Backup Sentinel's own (drift);
- `hourly_retention` (D3): every hourly guest's resolved retention keeps hourly snapshots (keep-hourly);
- `emergency_backup`: when active ✗ per wanted emergency job missing on PVE, per job not pushed for two days, per
  schedule text PVE did not confirm; in dry run a note listing the jobs the takeover will create, and that
  PVE's notifications must reach the admin (fact 6).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from app import db
from app.i18n import t
from app.services.api_client import APIError
from app.services.conductor import proposal_store
from app.services.conductor.readiness import Check, Context, _Reader
from app.services.conductor.settings import MARK

_OWN_PREFIX = "bs-emg-"  # (the PVE writer's OWN_JOB_PREFIX) a job of Backup Sentinel's own: this prefix AND the mark


def _own(job: dict) -> bool:
    return str(job.get("id") or "").startswith(_OWN_PREFIX) and str(job.get("comment") or "").startswith(MARK)


KINDS = ("cluster_dry_run", "target_conflicts", "cluster_jobs", "emergency_backup")


def _title(kind: str) -> str:
    return t(f"conductor_backup.readiness_{kind}_title")


def _cluster_dry_run(ctx: Context, rd: _Reader) -> list[Check]:
    title = _title("cluster_dry_run")
    if ctx.mode == "active":
        return [Check("cluster_dry_run", True, title, t("conductor_backup.readiness_active"), "")]
    # No minimum time in dry run (operator, 2026-11-29): the mode alone counts. A cluster switched to dry run
    # before `dry_run_since` was recorded has none - that must not refuse the takeover.
    if ctx.mode != "dry_run":
        return [Check("cluster_dry_run", False, title, t("conductor_backup.readiness_not_dry_run"),
                      t("conductor_backup.readiness_fix_dry_run"))]  # fmt: skip
    return [Check("cluster_dry_run", True, title, t("conductor_backup.readiness_dry_run_ok"), "")]


def undecided(cluster_id: int) -> list[tuple[int, str]]:
    """(vmid, name) of every guest backed up whose target is undecided (proposal kind "conflict")."""
    from app.services.conductor import page

    settings = db.get_conductor_cluster(cluster_id)
    vm_rows = [r for r in db.list_cluster_guests(cluster_id) if not r.get("gone")]  # L9: gone from PVE: no target
    targets = db.list_pve_pbs_targets(cluster_id)
    storages = {x["storage_id"] for x in targets}
    proposal = proposal_store.build(cluster_id, vm_rows, targets)
    policies = db.list_guest_conductor(cluster_id)
    stored_routes = {proposal_store.route_key(r): r["id"] for r in db.list_conductor_routes()}
    route_ids = {i: stored_routes.get(proposal_store.route_key(r)) for i, r in enumerate(proposal.routes)}
    chosen = proposal_store.defaults(settings, db.get_conductor_node_fleecing(cluster_id), proposal, storages,
                                     route_ids, db.list_pve_storages(cluster_id),
                                     {n["name"] for n in db.list_nodes(cluster_id)},
                                     db.has_conductor_cluster(cluster_id))  # fmt: skip
    kinds = proposal_store.classify(proposal, policies, storages, chosen.storage, chosen.route, route_ids)
    plans, _t = page.load_plans(cluster_id, vm_rows, settings)
    names = {r["vmid"]: str(r.get("name") or "") for r in vm_rows}
    return sorted(
        (vmid, names[vmid])
        for vmid, (kind, _f) in kinds.items()
        if kind == "conflict" and vmid in names and plans.get(vmid) is not None and plans[vmid].backup
    )


def _target_conflicts(ctx: Context, rd: _Reader) -> list[Check]:
    title = _title("target_conflicts")
    found = undecided(ctx.cluster["id"])
    if not found:
        return [Check("target_conflicts", True, title, t("conductor_backup.readiness_conflicts_none"), "")]
    names = ", ".join(f"{n} ({v})" if n else str(v) for v, n in found[:10]) + (
        f" +{len(found) - 10}" if len(found) > 10 else ""
    )
    return [Check("target_conflicts", False, title, t("conductor_backup.readiness_conflicts", count=len(found),
                  names=names), t("conductor_backup.readiness_fix_conflicts"))]  # fmt: skip


def _jobs(ctx: Context, rd: _Reader) -> list[dict]:
    jobs = rd.pve(ctx.cluster, "/cluster/backup")
    if not isinstance(jobs, list):
        raise APIError("not a list")
    return [j for j in jobs if isinstance(j, dict)]


def _enabled(job: dict) -> bool:
    return str(job.get("enabled", 1)).strip().lower() not in ("0", "false", "no", "off")


def _cluster_jobs(ctx: Context, rd: _Reader) -> list[Check]:
    title = _title("cluster_jobs")
    try:
        jobs = _jobs(ctx, rd)
    except APIError as exc:
        return [Check("cluster_jobs", None, title, t("conductor_backup.readiness_jobs_unreadable", error=str(exc)[:200]),
                      "")]  # fmt: skip
    rows = []
    for job in jobs:
        if job.get("type") != "vzdump" and _enabled(job):
            rows.append(Check(f"cluster_jobs:{job.get('id')}", False, title,
                              t("conductor_backup.readiness_legacy_job_named", job=job.get("id")),
                              t("conductor_backup.readiness_fix_legacy")))  # fmt: skip
    foreign = sorted(str(j.get("id")) for j in jobs if _enabled(j) and not _own(j))
    if ctx.mode != "active":  # PVE checks Datastore.Allocate on EACH job's own storage when it is switched off
        from app.services.conductor.readiness import _list_missing, _missing_rights

        storages = sorted({str(j.get("storage")) for j in jobs if _enabled(j) and not _own(j) and j.get("storage")})
        try:
            missing = _missing_rights([(f"/storage/{s}", ("Datastore.Allocate",)) for s in storages],
                                      lambda path: rd.pve(ctx.cluster, "/access/permissions", {"path": path}))  # fmt: skip
        except APIError as exc:
            rows.append(Check("cluster_jobs:rights", None, title, t("conductor_backup.readiness_jobs_unreadable",
                              error=str(exc)[:200]), ""))  # fmt: skip
        else:
            if missing:
                rows.append(Check("cluster_jobs:rights", False, title, t("readiness.rights_missing",
                                  list=_list_missing(missing)), t("readiness.fix_rights_script")))  # fmt: skip
    if ctx.mode == "active":
        for jid in foreign:
            rows.append(Check(f"cluster_jobs:{jid}", False, title, t("conductor_backup.readiness_drift", job=jid),
                              t("conductor_backup.readiness_fix_drift")))  # fmt: skip
        return rows or [Check("cluster_jobs", True, title, t("conductor_backup.readiness_jobs_all_off"), "")]
    if foreign:
        rows.append(Check("cluster_jobs:list", None, title, t("conductor_backup.readiness_jobs_will_be_off",
                          list=", ".join(foreign)), "", info=True))  # fmt: skip
    return rows or [Check("cluster_jobs", True, title, t("conductor_backup.readiness_jobs_none"), "")]


def _emergency_backup(ctx: Context, rd: _Reader) -> list[Check]:
    from app.services.conductor import emergency_backup

    title = _title("emergency_backup")
    now = datetime.now(UTC)
    wanted = emergency_backup.wanted_for(ctx.cluster["id"], now)
    if ctx.mode != "active":
        listed = ", ".join(f"{w.storage} ({t('conductor_backup.cadence_' + w.cadence)})" for w in wanted) or "-"
        return [
            Check("emergency_backup:plan", None, title, t("conductor_backup.readiness_emergency_will", list=listed), "",
                  info=True),
            Check("emergency_backup:notify", None, title, t("conductor_backup.readiness_emergency_notify"), "",
                  info=True),
        ]  # fmt: skip
    try:
        live = {str(j.get("id")) for j in _jobs(ctx, rd) if _own(j)}
    except APIError as exc:
        return [Check("emergency_backup", None, title, t("conductor_backup.readiness_jobs_unreadable",
                      error=str(exc)[:200]), "")]  # fmt: skip
    rows = []
    for w in wanted:
        if w.job_id not in live:
            rows.append(Check(f"emergency_backup:{w.job_id}", False, title,
                              t("conductor_backup.readiness_emergency_missing", job=w.job_id, storage=w.storage), ""))  # fmt: skip
    for jid in emergency_backup.stale(ctx.cluster["id"], now):
        rows.append(Check(f"emergency_backup:{jid}:stale", False, title,
                          t("conductor_backup.readiness_emergency_stale", job=jid), ""))  # fmt: skip
    for jid, text in emergency_backup.unconfirmed(ctx.cluster["id"]).items():
        rows.append(Check(f"emergency_backup:{jid}:schedule", False, title,
                          t("conductor_backup.readiness_emergency_unconfirmed", job=jid, schedule=text), ""))  # fmt: skip
    return rows or [Check("emergency_backup", True, title, t("conductor_backup.readiness_emergency_ok",
                                                             count=len(wanted)), "")]  # fmt: skip


CHECKS: dict[str, Callable[[Context, _Reader], list[Check]]] = {
    "cluster_dry_run": _cluster_dry_run,
    "target_conflicts": _target_conflicts,
    "cluster_jobs": _cluster_jobs,
    "emergency_backup": _emergency_backup,
}


# --- what Backup Sentinel's own backups need of the guests' TARGETS (only those) ---


def _targets(ctx: Context) -> list[dict]:
    """The PVE storages (target rows) the cluster's backed-up guests go to."""
    from app.services.conductor import page

    vm_rows = [r for r in db.list_cluster_guests(ctx.cluster["id"]) if not r.get("gone")]  # L9
    plans, targets = page.load_plans(ctx.cluster["id"], vm_rows)
    used = {p.storage for p in plans.values() if p.backup and p.storage and not p.problem}
    return [x for x in targets if x["storage_id"] in used]


def _target_pbs(ctx: Context, rd: _Reader) -> list[Check]:
    """Each target PBS answers, and its connection may list every task (Sys.Audit on /system/tasks): without
    that Backup Sentinel cannot see the datastore's backup slots and starts nothing there."""
    from app.services import job_view
    from app.services.conductor.executor import connection_for

    title = _title("target_pbs")
    hosts = {c["id"]: job_view.pbs_host(c["api_url"]) for c in db.list_pbs_connections()}
    rows = []
    for host in sorted({hosts.get(x.get("pbs_id")) or str(x.get("server") or "") for x in _targets(ctx)}):
        key = f"target_pbs:{host}"
        conn = connection_for(host) if host else None
        if conn is None:
            rows.append(Check(key, False, title, t("conductor_backup.readiness_pbs_none", host=host),
                              t("conductor_backup.readiness_fix_pbs")))  # fmt: skip
            continue
        try:
            rd.pbs(conn, "/version")
            allowed = rd.tasks_allowed(conn)
        except APIError as exc:
            rows.append(Check(key, False, title, t("conductor_backup.readiness_pbs_down", host=host, error=str(exc)[:200]),
                              t("conductor_backup.readiness_fix_pbs")))  # fmt: skip
            continue
        if not allowed:
            rows.append(Check(key, False, title, t("conductor_backup.readiness_pbs_tasks", host=host),
                              t("conductor_backup.readiness_fix_pbs_tasks")))  # fmt: skip
            continue
        rows.append(Check(key, True, title, t("conductor_backup.readiness_pbs_ok", host=host), ""))
    return rows or [Check("target_pbs", True, title, t("conductor_backup.readiness_no_targets"), "")]


def _target_keep(ctx: Context, rd: _Reader) -> list[Check]:
    """A target storage with a keep limit makes vzdump with remove=0 fail once a guest has that many backups there
    (PVE source: "There is a max backup limit of N enforced by the target storage"): blocking, per target."""
    from app.services.conductor import job_retention
    from app.services.proxmox import storage_retention

    def _keep_limit(config: dict) -> str | None:
        """The retention a storage (or a node's vzdump defaults) carries, None when it keeps everything -
        the same reading as the sync and readiness.storage_keep."""
        text = storage_retention(dict(config))
        return text if job_retention.parse_pve(text) else None

    title = _title("target_keep")
    rows = []
    # from the LIST (Datastore.Audit/AllocateSpace suffice; it carries the full config), as the sync reads it
    try:
        listing = rd.pve(ctx.cluster, "/storage")
        by_id = (
            {str(i.get("storage")): i for i in listing if isinstance(i, dict)} if isinstance(listing, list) else None
        )
        list_error = "" if by_id is not None else "unexpected answer"
    except APIError as exc:
        by_id, list_error = None, str(exc)[:200]
    for x in sorted(_targets(ctx), key=lambda r: r["storage_id"]):
        sid = x["storage_id"]
        config = by_id.get(sid) if by_id is not None else None
        if config is None:
            rows.append(Check(f"target_keep:{sid}", None, title, t("conductor_backup.readiness_jobs_unreadable",
                              error=list_error or f"storage {sid} is not in PVE's storage list"), ""))  # fmt: skip
            continue
        limit = _keep_limit(config) if isinstance(config, dict) else None
        for node in (
            () if limit else ctx.nodes
        ):  # R8: vzdump takes the node's vzdump.conf rule when the storage has none
            try:
                defaults = rd.pve(ctx.cluster, f"/nodes/{node}/vzdump/defaults", {"storage": sid})
            except APIError as exc:
                rows.append(Check(f"target_keep:{sid}:{node}", None, title, t("conductor_backup.readiness_jobs_unreadable",
                                  error=str(exc)[:200]), ""))  # fmt: skip
                continue
            node_limit = (
                _keep_limit({"prune-backups": (defaults or {}).get("prune-backups")})
                if isinstance(defaults, dict)
                else None
            )
            if node_limit:
                limit = f"{node_limit} ({node})"
                break
        if limit:
            rows.append(Check(f"target_keep:{sid}", False, title, t("conductor_backup.readiness_keep_limit", storage=sid,
                              limit=limit), t("conductor_backup.readiness_fix_keep_limit")))  # fmt: skip
        else:
            rows.append(
                Check(f"target_keep:{sid}", True, title, t("conductor_backup.readiness_keep_ok", storage=sid), "")
            )
    return rows or [Check("target_keep", True, title, t("conductor_backup.readiness_no_targets"), "")]


def _backup_rights(ctx: Context, rd: _Reader) -> list[Check]:
    """R7: the PVE token's rights Backup Sentinel's backups need - VM.Backup on /vms, Sys.Modify on / (the job changes,
    performance/bwlimit), Datastore.AllocateSpace and Datastore.Allocate on the TARGET storages (the vzdump; the
    emergency jobs are created there), Datastore.AllocateSpace on the fleecing storages. (Datastore.Allocate on
    the storages of the jobs to switch off: row `cluster_jobs`.) Not every PBS storage of the cluster."""
    from app.services.conductor import page
    from app.services.conductor.readiness import _list_missing, _missing_rights

    title = _title("backup_rights")
    vm_rows = [r for r in db.list_cluster_guests(ctx.cluster["id"]) if not r.get("gone")]  # L9
    plans, _t = page.load_plans(ctx.cluster["id"], vm_rows)
    targets = sorted({x["storage_id"] for x in _targets(ctx)})
    fleecing = sorted({p.fleecing for p in plans.values() if p.backup and p.fleecing} - set(targets))
    wanted: list[tuple[str, tuple[str, ...]]] = [("/vms", ("VM.Backup",)), ("/", ("Sys.Modify",))]
    wanted += [(f"/storage/{s}", ("Datastore.AllocateSpace", "Datastore.Allocate")) for s in targets]
    wanted += [(f"/storage/{s}", ("Datastore.AllocateSpace",)) for s in fleecing]
    try:
        missing = _missing_rights(wanted, lambda path: rd.pve(ctx.cluster, "/access/permissions", {"path": path}))
    except APIError as exc:
        return [
            Check(
                "backup_rights", None, title, t("conductor_backup.readiness_jobs_unreadable", error=str(exc)[:200]), ""
            )
        ]
    if missing:
        return [Check("backup_rights", False, title, t("readiness.rights_missing", list=_list_missing(missing)),
                      t("readiness.fix_rights_script"))]  # fmt: skip
    return [Check("backup_rights", True, title, t("conductor_backup.readiness_rights_ok"), "")]


def hourly_without_keep(cluster_id: int) -> list[tuple[int, str]]:
    """(vmid, name) of every hourly guest (backed up, still in PVE) whose resolved retention keeps no hourly
    snapshots (D3: no keep-hourly >= 1)."""
    from app.services.conductor import page

    vm_rows = [r for r in db.list_cluster_guests(cluster_id) if not r.get("gone")]
    plans, _t = page.load_plans(cluster_id, vm_rows)
    hourly = [r for r in vm_rows if plans[r["vmid"]].cadence == "hourly" and plans[r["vmid"]].backup]
    if not hourly:
        return []
    resolve = page.keep_resolver(cluster_id)
    return [
        (r["vmid"], str(r.get("name") or ""))
        for r in hourly
        if int(resolve(plans[r["vmid"]].storage, plans[r["vmid"]].retention_override).get("keep-hourly") or 0) < 1
    ]


def _hourly_retention(ctx: Context, rd: _Reader) -> list[Check]:
    """D3: an hourly guest's retention must keep hourly snapshots, or the prune after each run leaves one of the
    day's. ✗ in dry run and when active (the guest form refuses it; this catches a namespace changed since)."""
    title = _title("hourly_retention")
    found = hourly_without_keep(ctx.cluster["id"])
    if not found:
        return [Check("hourly_retention", True, title, t("conductor_backup.readiness_hourly_ok"), "")]
    names = ", ".join(f"{n} ({v})" if n else str(v) for v, n in found[:10]) + (
        f" +{len(found) - 10}" if len(found) > 10 else ""
    )
    return [Check("hourly_retention", False, title, t("conductor_backup.readiness_hourly_missing", count=len(found),
                  names=names), t("conductor_backup.readiness_fix_hourly"))]  # fmt: skip


CHECKS["hourly_retention"] = _hourly_retention
CHECKS["backup_rights"] = _backup_rights
CHECKS["target_pbs"] = _target_pbs
CHECKS["target_keep"] = _target_keep
KINDS = (*KINDS, "backup_rights", "target_pbs", "target_keep", "hourly_retention")

# The cluster's activation gate blocks ONLY on these (an explicit allow-list: a row of any other kind - offsite
# pulls, PBS rights for prune/GC/verify, foreign duties, PBS versions, the stage-2 storage keep row, the stage-2
# `pve_rights` (it asks Datastore.Allocate on every PBS storage) - is shown but never refuses). `versions` blocks
# only by its PVE row.
GATE_KINDS = frozenset({"backup_rights", "pve_running", "cluster_dry_run", "target_conflicts", "guest_targets",
                        "cluster_jobs", "target_pbs", "target_keep", "emergency_backup",
                        "hourly_retention"})  # fmt: skip
GATE_KEYS = frozenset({"versions:pve"})


def blocks_activation(check: Check) -> bool:
    return check.key in GATE_KEYS or check.kind in GATE_KINDS
