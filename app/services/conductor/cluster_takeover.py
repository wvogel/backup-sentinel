"""Switching a cluster to `active` and handing it back (stage 3): Backup Sentinel then runs the cluster's backups.

`take(cluster_id, by, now, confirmed=...)` - the checked takeover, in this order, under a named lock per cluster
and the engine's advisory lock (so no tick and no push runs in between):

1. the gate: the fresh readiness checklist (`readiness.check_cluster(fresh=True)`, groups DRY_RUN and ACTIVE,
   with `readiness_backup`'s rows): any row that is not ready and not informational refuses - nothing is sent;
2. the coverage (D8, one target per guest), computed fresh: every (guest, storage) pair an ENABLED job covers
   today that Backup Sentinel will not back up afterwards must be in `confirmed` (the tokens "<vmid>@<storage>" the
   admin ticked in the preview); a pair not confirmed - also one new since the preview - refuses;
3. `emergency_backup.ensure`: every emergency backup job the cluster needs exists with a confirmed schedule,
   else it stops here (nothing of the cluster's own jobs was touched);
4. EVERY enabled backup job of the cluster: remembered (`conductor_takeover`, kind `pve_backup_job`, its config
   as read) BEFORE `pve_write.set_backup_job_enabled(False)`; the row then gets the config the writer read right
   before its write;
5. the cluster's mode -> `active` (`active_since`), the audit entry with old -> new and the lists.

A write failing in 4 stops there: what this take disabled is switched on again at once (and its rows closed),
the mode stays as it was, and anything that could not be undone stays remembered for a hand-back.

`hand_back(cluster_id, by, now)` - mode -> `dry_run` FIRST (no new backup starts; running ones finish), then per
open `pve_backup_job` row: the job gone -> closed (reported); changed since it was remembered (any key but
`next-run`, `enabled`, `digest`) or switched on by a human -> skipped and left alone (reported loudly, the row
stays open); else switched on again exactly. The emergency jobs are removed only when nothing was skipped or
failed (otherwise the push keeps them current).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg

from app import db
from app.services import pve_tasks
from app.services.api_client import APIError
from app.services.conductor import emergency_backup, guest_names, job_options, page, pve_write, readiness
from app.services.conductor.engine import CONDUCTOR_LOCK_ID
from app.services.conductor.readiness import Check
from app.services.conductor.settings import GuestPlan

logger = logging.getLogger(__name__)

LOCK_NAME = "conductor_cluster_switch"
LOCK_WAIT = 30.0
KIND = "pve_backup_job"
_IGNORED = ("next-run", "enabled", "digest")


@dataclass(frozen=True)
class GuestTarget:
    vmid: int
    name: str
    storage: str | None  # None: no backup
    place: str  # "PBS / datastore / namespace" of the storage, or ""
    cadence: str


@dataclass(frozen=True)
class Dropped:
    vmid: int
    name: str
    storage: str
    job_id: str
    reason: str  # "second_target" | "no_backup"

    @property
    def token(self) -> str:
        return f"{self.vmid}@{self.storage}"


@dataclass(frozen=True)
class Coverage:
    targets: list[GuestTarget]
    dropped: list[Dropped]
    changes: list[Changed] = field(default_factory=list)  # I5: what gets backed up differently


@dataclass(frozen=True)
class Changed:
    """A guest Backup Sentinel backs up differently from today's jobs: `new` (no job covers it today) or `cadence`
    (its job's cadence differs from Backup Sentinel's). Confirmed like a dropped pair (`token`)."""

    vmid: int
    name: str
    kind: str  # "new" | "cadence"
    before: str  # the job's cadence ("" for new)
    after: str  # Backup Sentinel's cadence

    @property
    def token(self) -> str:
        return f"{self.kind}:{self.vmid}:{self.before}>{self.after}"


@dataclass(frozen=True)
class OwnerWarning:
    storage: str
    text: str


@dataclass
class Preview:
    checks: list[Check]
    to_disable: list[dict[str, Any]]
    coverage: Coverage
    owners: list[OwnerWarning]
    emergency: list[emergency_backup.WantedJob]
    since: datetime | None
    error: str = ""


@dataclass
class TakeResult:
    done: bool = False
    refused: list[Check] = field(default_factory=list)
    disabled: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    error: str = ""


@dataclass
class HandBackResult:
    done: bool = False
    restored: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    error: str = ""


# --- pure ------------------------------------------------------------------------------------------


def enabled(job: Mapping[str, Any]) -> bool:
    return str(job.get("enabled", 1)).strip().lower() not in ("0", "false", "no", "off")


def legacy(job: Mapping[str, Any]) -> bool:
    """A job of the old vzdump.cron (its config has no `type: vzdump`)."""
    return job.get("type") != "vzdump"


def coverage_of(
    jobs: Iterable[Mapping[str, Any]],
    guests: Iterable[Mapping[str, Any]],
    plans: Mapping[int, GuestPlan],
    all_vmids: set[int],
    places: Mapping[str, str] | None = None,
) -> Coverage:
    """Per guest the ONE target Backup Sentinel will use, and every (guest, storage) pair an enabled job covers today
    that differs from it (D8)."""
    places = places or {}
    guests = sorted(guests, key=lambda g: g["vmid"])
    targets = []
    target_of: dict[int, str | None] = {}
    names: dict[int, str] = {}
    for g in guests:
        plan = plans.get(g["vmid"])
        storage = plan.storage if plan is not None and plan.backup and not plan.problem else None
        target_of[g["vmid"]] = storage
        names[g["vmid"]] = str(g.get("name") or "")
        targets.append(GuestTarget(g["vmid"], names[g["vmid"]], storage, places.get(storage or "", ""),
                                   plan.cadence if plan else "daily"))  # fmt: skip
    dropped: dict[tuple[int, str], Dropped] = {}
    for job in sorted(jobs, key=lambda j: str(j.get("id") or "")):
        storage = str(job.get("storage") or "")
        if not enabled(job) or not storage:
            continue
        for vmid in sorted(target_of):
            if not job_options.covers(job, vmid, all_vmids) or target_of[vmid] == storage:
                continue
            reason = "second_target" if target_of[vmid] else "no_backup"
            dropped.setdefault((vmid, storage), Dropped(vmid, names[vmid], storage, str(job.get("id")), reason))
    changes: list[Changed] = []
    live = [j for j in jobs if enabled(j) and str(j.get("storage") or "")]
    for g in targets:
        if not g.storage:
            continue
        covering = [j for j in live if job_options.covers(j, g.vmid, all_vmids)]
        if not covering:
            changes.append(Changed(g.vmid, g.name, "new", "", g.cadence))
            continue
        on_target = {job_options.job_cadence(j) for j in covering if str(j.get("storage")) == g.storage}
        # stage 3 (D1): no PVE job is hourly (`classify_schedule` knows daily/weekly) - an hourly guest always
        # changes its cadence
        wanted = g.cadence if g.cadence in ("weekly", "hourly") else "daily"
        if on_target and wanted not in on_target:
            changes.append(Changed(g.vmid, g.name, "cadence", sorted(on_target)[0], g.cadence))
    return Coverage(targets, sorted(dropped.values(), key=lambda d: (d.vmid, d.storage)), changes)


def changed(original: Mapping[str, Any], now: Mapping[str, Any]) -> list[str]:
    """The keys (but `next-run`, `enabled`, `digest`) in which a job differs from what was remembered."""

    def norm(value: Any) -> str:
        return json.dumps(value, sort_keys=True) if isinstance(value, (dict, list)) else str(value)

    keys = (set(original) | set(now)) - set(_IGNORED) - {"skipped"}
    return sorted(k for k in keys if norm(original.get(k)) != norm(now.get(k)))


# --- reading ---------------------------------------------------------------------------------------


def _cluster(cluster_id: int) -> Mapping[str, Any]:
    row = next((c for c in db.list_clusters() if c["id"] == cluster_id), None)
    if row is None:
        raise LookupError(f"cluster {cluster_id} not found")
    return row


def _plans(cluster_id: int) -> tuple[list[dict[str, Any]], dict[int, GuestPlan], dict[str, str]]:
    # L9: a guest gone from PVE is neither backed up nor in any job's expansion - the preview leaves it out
    vm_rows = [r for r in db.list_cluster_guests(cluster_id) if not r.get("gone")]
    plans, targets = page.load_plans(cluster_id, vm_rows)
    hosts = {c["id"]: c["name"] for c in db.list_pbs_connections()}
    places = {
        t["storage_id"]: " | ".join(p for p in (hosts.get(t.get("pbs_id")) or t.get("server") or "", t["datastore"],
                                                 t.get("namespace") or "") if p)
        for t in targets
    }  # fmt: skip
    return vm_rows, plans, places


def coverage(cluster_id: int, jobs: list[dict[str, Any]] | None = None) -> Coverage:
    """The coverage of the cluster now (its jobs read from PVE unless given)."""
    if jobs is None:
        jobs = pve_tasks.backup_jobs(_cluster(cluster_id))
    vm_rows, plans, places = _plans(cluster_id)
    return coverage_of(jobs, vm_rows, plans, {r["vmid"] for r in vm_rows}, places)


def to_disable(jobs: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """ALL enabled backup jobs of the cluster that are not Backup Sentinel's own (D8: none is left running)."""
    return [dict(j) for j in sorted(jobs, key=lambda j: str(j.get("id") or "")) if enabled(j)
            and not pve_write.is_own_job(j)]  # fmt: skip


def owner_warnings(cluster_id: int, cov: Coverage | None = None) -> list[OwnerWarning]:
    """Per target storage: whether the storage's PBS user owns the guests' existing groups (else the first backup
    fails with `backup owner check failed`, seen live). Read live (the PBS's group list names the owner); a
    storage or listing that cannot be read: "nicht prüfbar". Warnings only, never blocking."""
    from app.i18n import t
    from app.services.conductor.executor import connection_for
    from app.services.pbs import _pbs_get_payload

    cluster = _cluster(cluster_id)
    cov = cov or coverage(cluster_id)
    by_storage: dict[str, set[str]] = {}
    for g in cov.targets:
        if g.storage:
            by_storage.setdefault(g.storage, set()).add(str(g.vmid))
    targets = {t_["storage_id"]: t_ for t_ in db.list_pve_pbs_targets(cluster_id)}
    hosts = {c["id"]: c["api_url"] for c in db.list_pbs_connections()}
    out = []
    for storage, vmids in sorted(by_storage.items()):
        target = targets.get(storage)
        try:
            config = pve_tasks._get(cluster, f"/storage/{storage}")
            user = str((config or {}).get("username") or "")
            api_url = hosts.get(target.get("pbs_id")) if target else None
            from app.services import job_view

            conn = connection_for(job_view.pbs_host(api_url)) if api_url else None
            if not user or conn is None or target is None:
                raise APIError("no user or no PBS connection")
            query = {"ns": target["namespace"]} if target.get("namespace") else None
            payload = _pbs_get_payload(dict(conn), f"/api2/json/admin/datastore/{target['datastore']}/groups",
                                       query=query, retries=0, timeout=8.0)  # fmt: skip
            groups = payload.get("data") or []
        except Exception:
            out.append(OwnerWarning(storage, t("conductor_backup.owner_unknown", storage=storage)))
            continue
        foreign = sorted(
            {str(g.get("owner")) for g in groups if isinstance(g, dict) and str(g.get("backup-id")) in vmids
             and g.get("owner") and str(g.get("owner")) != user}
        )  # fmt: skip
        for owner in foreign:
            out.append(OwnerWarning(storage, t("conductor_backup.owner_differs", storage=storage, owner=owner,
                                               user=user)))  # fmt: skip
    return out


def gate_of(checks: Iterable[Check]) -> list[Check]:
    """The rows that refuse the takeover: of the rows Backup Sentinel's own backups need
    (`readiness_backup.blocks_activation`, an explicit allow-list), every one that is not ready and not
    informational. Every other row is shown, never refuses."""
    from app.services.conductor import readiness_backup

    return [c for c in checks if readiness_backup.blocks_activation(c) and not c.info and c.ok is not True]


def row_groups(checks: Iterable[Check]) -> dict[str, list[dict[str, Any]]]:
    """The preview's rows: `needed` (what the activation checks) and `other` (shown, never refuses)."""
    from app.i18n import t
    from app.services.conductor import readiness_backup

    out: dict[str, list[dict[str, Any]]] = {"needed": [], "other": []}
    for c in checks:
        state, mark = readiness._INFO_STATE if c.info and c.ok is None else readiness._STATE[c.ok]
        row = {"state": state, "mark": mark, "word": t(f"readiness.state_{state}"), "title": c.title,
               "detail": c.detail, "fix": c.fix, "raw": c.raw}  # fmt: skip
        out["needed" if readiness_backup.blocks_activation(c) and not c.info else "other"].append(row)
    return out


def gate(cluster_id: int) -> list[Check]:
    """`gate_of` the fresh checklist."""
    return gate_of(readiness.check_cluster(cluster_id, fresh=True))


def preview(cluster_id: int) -> Preview:
    from app.services.conductor import readiness_backup

    settings = db.get_conductor_cluster(cluster_id)
    checks = readiness.check_cluster(cluster_id, fresh=True)
    try:
        jobs = pve_tasks.backup_jobs(_cluster(cluster_id))
    except APIError as exc:
        return Preview(checks, [], Coverage([], []), [], [], settings.get("dry_run_since"), error=str(exc))
    cov = coverage(cluster_id, jobs)
    try:
        owners = owner_warnings(cluster_id, cov)
    except Exception as exc:
        logger.warning("Conductor: owner check of cluster %s failed: %s", cluster_id, exc)
        owners = []
    _ = readiness_backup  # (its rows are in `checks`)
    return Preview(checks, to_disable(jobs), cov, owners, emergency_backup.wanted_for(cluster_id, datetime.now().astimezone()),
                   settings.get("dry_run_since"))  # fmt: skip


# --- take ------------------------------------------------------------------------------------------


def _audit(by: str, event: str, cluster_id: int, details: str) -> None:
    try:
        cluster = _cluster(cluster_id)
        db.append_audit_event(by, event, str(cluster.get("slug") or cluster_id), details[:4000])
    except Exception:
        logger.exception("Audit entry %s for cluster %s could not be written", event, cluster_id)


def _refusal(key: str, text: str) -> Check:
    return Check(key, False, text, "", "")


def take(cluster_id: int, by: str, now: datetime, *, confirmed: Collection[str] = ()) -> TakeResult:
    """The checked takeover (see the module docstring)."""
    from app.i18n import t

    with db.try_named_lock(LOCK_NAME, str(cluster_id)) as got:
        if not got:
            return TakeResult(error="busy")
        with db.advisory_lock(CONDUCTOR_LOCK_ID, wait=LOCK_WAIT) as lock:
            if not lock.acquired:
                return TakeResult(error="tick_busy")
            result = _take(cluster_id, by, now, set(confirmed), t)
    _remember_outcome(cluster_id, by, now, result)
    return result


# The last refused or failed take per cluster (shown in the box until a take works; the audit log keeps them all).
_outcomes: dict[int, dict[str, Any]] = {}


def why_lines(result: TakeResult) -> list[str]:
    lines = [f"{c.title}: {c.detail}".rstrip(": ") + (f" ({c.fix})" if c.fix else "") for c in result.refused]
    if result.error:
        lines.append(result.error)
    return lines


def _remember_outcome(cluster_id: int, by: str, now: datetime, result: TakeResult) -> None:
    if result.done:
        _outcomes.pop(cluster_id, None)
        return
    lines = why_lines(result)
    _outcomes[cluster_id] = {"at": now, "by": by, "lines": lines}
    if result.refused:  # (a stop half-way is audited where it happens)
        _audit(by, "conductor.cluster_activate_refused", cluster_id, "; ".join(lines))
    logger.warning("Conductor: switching cluster %s to active refused: %s", cluster_id, "; ".join(lines))


def last_outcome(cluster_id: int) -> dict[str, Any] | None:
    return _outcomes.get(cluster_id)


def reset() -> None:
    """Forget what is kept in memory (tests: a cluster id is given again after a TRUNCATE)."""
    _outcomes.clear()


def _take(cluster_id: int, by: str, now: datetime, confirmed: set[str], t: Any) -> TakeResult:
    if db.get_conductor_cluster(cluster_id).get("mode") != "dry_run":
        return TakeResult(refused=[_refusal("mode", t("conductor_backup.take_not_dry_run"))])
    refused = gate(cluster_id)
    if refused:
        return TakeResult(refused=refused)
    cluster = _cluster(cluster_id)
    try:
        jobs = pve_tasks.backup_jobs(cluster)
    except APIError as exc:
        return TakeResult(refused=[_refusal("jobs", t("conductor_backup.take_jobs_unreadable", error=str(exc)))])
    if any(legacy(j) and enabled(j) for j in jobs):
        return TakeResult(refused=[_refusal("legacy", t("conductor_backup.readiness_legacy_job"))])
    cov = coverage(cluster_id, jobs)
    open_pairs = [d for d in cov.dropped if d.token not in confirmed]
    open_changes = [c for c in cov.changes if c.token not in confirmed]
    if open_pairs or open_changes:
        return TakeResult(refused=[_refusal(f"dropped:{d.token}", t("conductor_backup.take_unconfirmed",
                                            guest=guest_names.guest_shown({d.vmid: d.name}, d.vmid),
                                            storage=d.storage)) for d in open_pairs]
                          + [_refusal(f"changed:{c.token}", t("conductor_backup.take_change_unconfirmed",
                                      guest=guest_names.guest_shown({c.vmid: c.name}, c.vmid)))
                             for c in open_changes])  # fmt: skip
    ensured = emergency_backup.ensure(cluster_id, now, locked=True, jobs=to_disable(jobs))  # I7: carried from these
    if ensured.failed:
        _audit(by, "conductor.cluster_activate_refused", cluster_id,
               f"emergency backup jobs not created: {', '.join(ensured.failed)}; nothing switched off")  # fmt: skip
        return TakeResult(created=ensured.created, error=t("conductor_backup.take_emergency_failed",
                                                           list=", ".join(ensured.failed)))  # fmt: skip
    result = TakeResult(created=ensured.created)
    remembered_open = {r["job_id"] for r in db.list_cluster_takeover(cluster_id, kind=KIND)}
    rows: list[tuple[str, int | None]] = []
    for job in to_disable(jobs):
        jid = str(job.get("id"))
        try:
            row_id = None
            if jid not in remembered_open:  # an open row keeps the true original (an earlier take stopped half-way)
                row_id = db.remember_cluster_takeover(cluster_id, KIND, jid, job, now)
            switch = pve_write.set_backup_job_enabled(cluster, jid, False)
            if (
                not switch.sent
            ):  # I3: off already (someone switched it off since the preview): Backup Sentinel changed nothing
                if row_id is not None:
                    db.mark_restored(row_id, now)
                continue
            if row_id is not None:
                db.update_takeover_original(row_id, switch.config)
            rows.append((jid, row_id))
            result.disabled.append(jid)
        except (APIError, ValueError, psycopg.Error) as exc:
            logger.warning("Conductor: takeover of cluster %s stopped at job %s: %s", cluster_id, jid, exc)
            # refused: nothing changed (a writer's refusal, or PVE's 4xx); anything else (no answer, >= 500, a proxy's
            # 595/596) may have switched it off: undone as well (the writer reads first)
            refused = isinstance(exc, ValueError) or (isinstance(exc, APIError) and exc.status is not None
                                                      and exc.status < 500)  # fmt: skip
            if row_id is not None and refused:  # nothing was changed on this job: its row goes
                db.mark_restored(row_id, now)
            elif not refused:  # I2: outcome unknown - it may be off now: undone as well (a read first; on: nothing)
                rows.append((jid, row_id))
            undone = _undo(cluster, rows, now)
            result.error = t("conductor_backup.take_stopped", job=jid, error=str(exc)[:200],
                             undone=", ".join(undone) or "-")  # fmt: skip
            _audit(by, "conductor.cluster_activate", cluster_id, f"refused at {jid}: {exc}; undone: {undone}")
            return result
    # A6: a guest whose (confirmed) dropped pair means its target is not where its job wrote: confirmed as well
    differs = {f"{d.vmid}@{g.storage}" for d in cov.dropped if d.reason == "second_target"
               for g in cov.targets if g.vmid == d.vmid and g.storage}  # fmt: skip
    if differs:
        db.add_confirmed_targets(cluster_id, differs)
    db.set_conductor_cluster(cluster_id, mode="active", active_since=now)
    readiness.reset()
    _audit(by, "conductor.cluster_activate", cluster_id,
           f"mode dry_run -> active; disabled: {', '.join(result.disabled) or '-'}; emergency created: "
           f"{', '.join(result.created) or '-'}; confirmed dropped pairs: {', '.join(sorted(confirmed)) or '-'}")  # fmt: skip
    logger.info("Conductor: cluster %s switched to active by %s", cluster_id, by)
    result.done = True
    return result


def _undo(cluster: Mapping[str, Any], rows: list[tuple[str, int | None]], now: datetime) -> list[str]:
    """Switch on again what this take switched off (newest first); what works is closed."""
    undone = []
    for jid, row_id in reversed(rows):
        try:
            pve_write.set_backup_job_enabled(cluster, jid, True)
        except (APIError, ValueError) as exc:
            logger.error("Conductor: job %s could not be switched on again (%s); it stays for the hand-back", jid, exc)
            continue
        if row_id is not None:
            db.mark_restored(row_id, now)
        undone.append(jid)
    return undone


# --- hand back -------------------------------------------------------------------------------------


def hand_back(cluster_id: int, by: str, now: datetime) -> HandBackResult:
    """Hand the cluster back to its own jobs (see the module docstring)."""
    with db.try_named_lock(LOCK_NAME, str(cluster_id)) as got:
        if not got:
            return HandBackResult(error="busy")
        with db.advisory_lock(CONDUCTOR_LOCK_ID, wait=LOCK_WAIT) as lock:
            if not lock.acquired:
                return HandBackResult(error="tick_busy")
            return _hand_back(cluster_id, by, now)


def _hand_back(cluster_id: int, by: str, now: datetime) -> HandBackResult:
    if db.get_conductor_cluster(cluster_id).get("no_return_at"):
        return HandBackResult(error="no_return")
    old = db.get_conductor_cluster(cluster_id).get("mode")
    if old == "active":
        db.set_conductor_cluster(cluster_id, mode="dry_run", active_since=None)  # FIRST: nothing new starts
    result = HandBackResult()
    cluster = _cluster(cluster_id)
    rows = db.list_cluster_takeover(cluster_id, kind=KIND)
    try:
        live = {str(j.get("id")): j for j in pve_tasks.backup_jobs(cluster)} if rows else {}
    except APIError as exc:
        result.error = str(exc)
        _audit(by, "conductor.cluster_hand_back", cluster_id, f"mode {old} -> dry_run; jobs unreadable: {exc}")
        return result
    failed = False
    for row in rows:
        jid = row["job_id"]
        original = dict(row["original"] or {})
        now_job = live.get(jid)
        if now_job is None:
            db.mark_restored(row["id"], now)
            result.skipped.append(f"{jid}: gone")
            logger.warning("Conductor: hand-back of cluster %s: job %s is gone; nothing restored", cluster_id, jid)
            continue
        diff = changed(original, now_job)
        if not enabled(original):  # never switch on a job that was off before
            db.mark_restored(row["id"], now)
            continue
        if not diff and enabled(now_job):  # I1: someone switched it on again, unchanged: nothing left to restore
            db.mark_restored(row["id"], now)
            result.restored.append(f"{jid} (already on)")
            continue
        if diff and enabled(now_job):  # R4: on again (changed by someone): nothing left to restore
            db.mark_restored(row["id"], now)
            result.restored.append(f"{jid} (on, changed by someone)")
            continue
        if diff:
            why = f"changed ({', '.join(diff)})"
            db.update_takeover_original(row["id"], {**original, "skipped": why})
            result.skipped.append(f"{jid}: {why}")
            logger.warning("Conductor: hand-back of cluster %s: job %s %s; left alone", cluster_id, jid, why)
            continue
        try:
            pve_write.set_backup_job_enabled(cluster, jid, True)
        except (APIError, ValueError) as exc:
            failed = True
            result.skipped.append(f"{jid}: {str(exc)[:200]}")
            logger.warning("Conductor: hand-back of cluster %s: job %s not switched on: %s", cluster_id, jid, exc)
            continue
        db.mark_restored(row["id"], now)
        result.restored.append(jid)
    if not result.skipped and not failed:
        removed = emergency_backup.remove(cluster_id, locked=True)
        result.removed = removed.removed
        if removed.failed:
            result.error = ", ".join(removed.failed)
    result.done = not result.error and not failed
    _audit(by, "conductor.cluster_hand_back", cluster_id,
           f"mode {old} -> dry_run; restored: {', '.join(result.restored) or '-'}; skipped: "
           f"{'; '.join(result.skipped) or '-'}; emergency removed: {', '.join(result.removed) or '-'}")  # fmt: skip
    readiness.reset()
    return result


# --- no way back -----------------------------------------------------------------------------------


def no_return(cluster_id: int, by: str, now: datetime) -> bool:
    """Close the hand-back of an ACTIVE cluster for good (the button "Kein Zurück"): from now on `hand_back`
    refuses, the box offers no hand-back and the tab "Betrieb" shows no takeover checklist. The remembered PVE
    jobs are DISCARDED (their rows closed; in PVE they stay switched off as they are): the emergency backup jobs
    are Backup Sentinel's own from then on - a new one takes nothing from a former job, and the next push removes what
    an existing one once took over (`emergency_backup.CARRIED_KEYS`). False: the cluster is not active, or it
    was closed already."""
    with db.try_named_lock(LOCK_NAME, str(cluster_id)) as got:
        if not got:
            return False
        settings = db.get_conductor_cluster(cluster_id)
        if settings.get("mode") != "active" or settings.get("no_return_at"):
            return False
        db.set_conductor_cluster(cluster_id, no_return_at=now, no_return_by=by)
        gone = db.list_cluster_takeover(cluster_id, kind=KIND)
        for row in gone:
            db.mark_restored(row["id"], now)
    _audit(by, "conductor.cluster_no_return", cluster_id,
           f"hand-back closed for good; remembered jobs discarded: {', '.join(r['job_id'] for r in gone) or '-'}")  # fmt: skip
    readiness.reset()
    return True


# --- what the Run tab shows (database only) --------------------------------------------------------


def _refused_guests(cluster_id: int, now: datetime) -> dict[int, str]:
    from app.services.conductor import backup_exec

    return backup_exec.refused_guests(cluster_id, now)


def _target_held(cluster_id: int) -> dict[int, tuple[str, list[str]]]:
    from app.services.conductor import backup_exec

    return backup_exec.target_held(cluster_id)


def _backups_held(cluster_id: int, now: datetime) -> str | None:
    from app.services.conductor import backup_exec

    return backup_exec.held(cluster_id, now)


def page_view(cluster_id: int, now: datetime) -> dict[str, Any]:
    """The box *Aktiver Betrieb*: the cluster's mode, what a hand-back switches on again, the cluster's switch."""
    from app.services.conductor import switch_view

    settings = db.get_conductor_cluster(cluster_id)
    mode = settings.get("mode") or "off"
    rows = db.list_cluster_takeover(cluster_id, kind=KIND)
    skipped = [
        f"{r['job_id']}: {(r['original'] or {}).get('skipped')}" for r in rows if (r["original"] or {}).get("skipped")
    ]
    items = [{"id": r["id"], "job": r["job_id"], "why": (r["original"] or {}).get("skipped")} for r in rows
             if (r["original"] or {}).get("skipped")]  # fmt: skip
    names = guest_names.of_cluster(cluster_id) if mode == "active" else {}
    closed = settings.get("no_return_at") if mode == "active" else None
    return {
        "mode": mode,
        "active_since": settings.get("active_since"),
        "can_take": mode == "dry_run" and not rows,
        "can_hand_back": (mode == "active" or bool(rows)) and not closed,
        "can_no_return": mode == "active" and not closed,
        "no_return": {"at": closed, "by": settings.get("no_return_by") or ""} if closed else None,
        "undo": [r["job_id"] for r in rows],
        "skipped": skipped,
        "items": items if mode != "active" else [],
        "switch": switch_view.cluster_switch(db.list_switches(), cluster_id, now) if mode == "active" else None,
        "refused": last_outcome(cluster_id) if mode != "active" else None,
        "held": _backups_held(cluster_id, now) if mode == "active" else None,
        "target_held": _target_held(cluster_id) if mode == "active" else {},
        "refused_guests": _refused_guests(cluster_id, now) if mode == "active" else {},
        "guest": lambda vmid: guest_names.guest_shown(names, vmid),  # "NAME (100)": never the bare vmid
    }


# --- monitoring of an active cluster (the hourly sync) ---------------------------------------------


def expected_from_conductor(cluster_id: int, vms: list[dict[str, Any]]) -> bool:
    """For a cluster in `active` the guests' expected backup kind and storages come from the CONDUCTOR (its jobs
    are switched off, only Backup Sentinel's emergency jobs are left): `backup_kind` daily/weekly (hourly counts as
    daily) or none, `backup_storages` the one target. Returns whether it applied (other clusters: untouched)."""
    if db.get_conductor_cluster(cluster_id).get("mode") != "active":
        return False
    rows = [{"vmid": v["vmid"], "is_template": v.get("is_template"), "node_name": v.get("node_name")} for v in vms]
    plans, _targets = page.load_plans(cluster_id, rows)
    for vm in vms:
        plan = plans.get(vm["vmid"])
        if plan is None or not plan.backup or plan.problem or not plan.storage:
            vm["backup_kind"], vm["backup_storages"] = "none", []
        else:
            vm["backup_kind"] = "weekly" if plan.cadence == "weekly" else "daily"
            vm["backup_storages"] = [plan.storage]
    return True


def resolve_item(cluster_id: int, row_id: int, action: str, by: str, now: datetime) -> str:
    """R4: a job a hand-back left alone (changed while off): `enable` switches it on (the writer reads first) and
    closes its row, `dismiss` only closes it (the admin dealt with it). Only while the cluster is not active.
    Returns "" or why not."""
    if db.get_conductor_cluster(cluster_id).get("mode") == "active":
        return "active"
    row = next((r for r in db.list_cluster_takeover(cluster_id, kind=KIND) if r["id"] == row_id), None)
    if row is None:
        return "no_such_item"
    if action == "enable":
        try:
            pve_write.set_backup_job_enabled(_cluster(cluster_id), row["job_id"], True)
        except (APIError, ValueError) as exc:
            return str(exc)[:200]
    elif action != "dismiss":
        return "bad_action"
    db.mark_restored(row_id, now)
    _audit(by, "conductor.cluster_hand_back_item", cluster_id, f"{row['job_id']}: {action}")
    return ""
