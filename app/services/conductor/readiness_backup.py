"""The readiness rows of stage 3 (backups by Sentinel on a cluster), registered in readiness.py's ACTIVE group.

- `cluster_dry_run`: the cluster is in dry run (no minimum time: the operator removed it on 2026-11-29) or active;
- `target_conflicts` (D8): no guest whose target is undecided (the jobs write it to several storages and it has
  no setting of its own: the guest table's "entscheiden");
- `cluster_jobs`: in dry run one note listing every enabled PVE backup job (all are switched off by the
  takeover), a legacy `vzdump.cron` job ✗; when active ✗ per enabled job that is not Sentinel's own (drift);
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

_OWN_PREFIX = "bs-emg-"  # (the PVE writer's OWN_JOB_PREFIX) a job of Sentinel's own: this prefix AND the mark


def _own(job: dict) -> bool:
    return str(job.get("id") or "").startswith(_OWN_PREFIX) and str(job.get("comment") or "").startswith(MARK)


KINDS = ("cluster_dry_run", "target_conflicts", "cluster_jobs", "emergency_backup")


def _title(kind: str) -> str:
    return t(f"conductor_backup.readiness_{kind}_title")


def _cluster_dry_run(ctx: Context, rd: _Reader) -> list[Check]:
    title = _title("cluster_dry_run")
    if ctx.mode == "active":
        return [Check("cluster_dry_run", True, title, t("conductor_backup.readiness_active"), "")]
    since = db.get_conductor_cluster(ctx.cluster["id"]).get("dry_run_since")
    if ctx.mode != "dry_run" or since is None:
        return [Check("cluster_dry_run", False, title, t("conductor_backup.readiness_not_dry_run"),
                      t("conductor_backup.readiness_fix_dry_run"))]  # fmt: skip
    return [Check("cluster_dry_run", True, title, t("conductor_backup.readiness_dry_run_ok"), "")]


def undecided(cluster_id: int) -> list[tuple[int, str]]:
    """(vmid, name) of every guest backed up whose target is undecided (proposal kind "conflict")."""
    from app.services.conductor import page

    settings = db.get_conductor_cluster(cluster_id)
    vm_rows = db.list_cluster_guests(cluster_id)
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
