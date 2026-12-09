"""A route switched to `active` through a checked takeover of its sync jobs, and handed back (stage 4).

`take(route_id, by, now, confirmed=)`: the fresh checklist (`route_readiness.check_route`) must have no ✗ and
no ? (a confirmable ✗ - Backup Sentinel would copy less than today, D7 - only with the admin's explicit confirmation,
audited). Then, under the engine's lock (a tick does not run meanwhile): every exact sync job of the route is
REMEMBERED (its configuration as read, owner and schedule included) and only then loses its `schedule` (sync
jobs have no `disable`); the route's emergency sync job is created; slot 0 is prepared; the route is set to
`active`. A write failing half-way stops there: the mode stays, the result names what was already switched off,
and the hand-back undoes it (it is remembered).

`hand_back(route_id, by, now)`: the route goes back to Dry-Run FIRST (no new pull from then on); Backup Sentinel's own
running pulls are NOT aborted (D4); each remembered job is restored exactly to its remembered schedule - unless
it is gone, has a schedule again, or anything else of it changed since: then it is left as it is, reported
(WARNING, audit) and closed. The emergency sync job is removed; idle slot jobs are deleted (busy ones by the
executor once they ended).

Every PBS write goes through `pbs_write`. One take or hand-back per route at a time.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app import db
from app.services.api_client import APIError
from app.services.conductor import (
    emergency_sync,
    executor,
    job_tidy,
    offsite_ids,
    pbs_write,
    readiness,
    route_readiness,
    sync_exec,
    takeover,
)
from app.services.conductor.engine import CONDUCTOR_LOCK_ID
from app.services.conductor.readiness import Check
from app.services.conductor.settings import MARK
from app.services.pbs import fetch_running_tasks, fetch_sync_job_configs

logger = logging.getLogger(__name__)

_LOCK = "bsentinel.route_takeover"
_SLOT_COMMENT = "pull slot - run by Sentinel, do not edit"
_IGNORED = {"schedule", "digest"}


@dataclass
class RouteTakeResult:
    ok: bool = False
    refused: list[Check] = field(default_factory=list)
    disabled: list[str] = field(default_factory=list)
    failed: str = ""
    busy: bool = False
    emergency_pending: bool = False


@dataclass
class RouteHandBackResult:
    ok: bool = False
    restored: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    emergency_left: bool = False
    busy: bool = False
    failed: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)  # restored, but other keys differ from the remembered job


def _audit(by: str, event: str, target: str, details: str) -> None:
    try:
        db.append_audit_event(by, event, target, details)
    except Exception:
        logger.exception("Audit entry %s for %s could not be written", event, target)


def _target(route: dict[str, Any]) -> str:
    return (
        f"{route['src_host']}/{route['src_store']}" + (f"/{route['src_ns']}" if route["src_ns"] else "")
        + f" -> {route['dst_host']}/{route['dst_store']}" + (f"/{route['dst_ns']}" if route["dst_ns"] else "")
    )  # fmt: skip


def take(route_id: int, by: str, now: datetime, *, confirmed: bool) -> RouteTakeResult:
    with db.try_named_lock(_LOCK, str(route_id)) as mine:
        if not mine:
            return RouteTakeResult(busy=True)
        return _take(route_id, by, now, confirmed)


def _take(route_id: int, by: str, now: datetime, confirmed: bool) -> RouteTakeResult:
    result = RouteTakeResult()
    checks = route_readiness.check_route(route_id, now=now)
    result.refused = route_readiness.blocking(checks, confirmed)
    route = db.get_conductor_route(route_id)
    conn = executor.connection_for(route["dst_host"]) if route else None
    if result.refused or route is None or conn is None:
        return result
    old = route.get("mode") or "off"
    with db.advisory_lock(CONDUCTOR_LOCK_ID, wait=takeover.LOCK_WAIT) as lock:
        if not lock.acquired:
            result.busy = True
            return result
        try:
            live = route_readiness.route_jobs_live(route)
            if live is None:
                raise RuntimeError("the offsite PBS has no connection with a token")
            # A job remembered by an earlier take that stopped half-way (or an incomplete hand back) keeps its row:
            # the original as remembered then, never the schedule-less state of now.
            remembered = {r["job_id"] for r in db.list_route_jobs(route_id, kind="sync_job")}
            for job in live[0]:
                if str(job["id"]) not in remembered:
                    db.remember_route_job(route_id=route_id, pbs_host=route["dst_host"], kind="sync_job",
                                          job_id=str(job["id"]),
                                          original={k: v for k, v in job.items() if k != "host"}, at=now)  # fmt: skip
                if str(job.get("schedule") or "").strip():
                    pbs_write.set_job_disabled(conn, "sync", str(job["id"]), True, schedule=None)
                    result.disabled.append(str(job["id"]))
        except Exception as exc:
            result.failed = executor.short(exc)
            logger.warning("Conductor: takeover of route %s stopped: %s", route_id, result.failed)
            executor._notify("offsite_hand_back_incomplete", _target(route), f"takeover stopped: {result.failed}")
            _audit(by, "conductor.route_activate", _target(route),
                   f"mode {old} -> {old} (stopped: {result.failed}); disabled: {', '.join(result.disabled) or '-'}")  # fmt: skip
            return result
        result.emergency_pending = not emergency_sync.ensure(route_id, now, taking=True)
        _prepare_slot0(route, conn, now)
        db.set_route_mode(route_id, "active")
    result.ok = True
    details = f"mode {old} -> active; disabled: {', '.join(result.disabled) or '-'}"
    if confirmed and any(c.confirm for c in checks if c.ok is False):
        details += "; confirmed: Backup Sentinel copies less than today's jobs"
    if result.emergency_pending:
        details += "; emergency sync job left to the next push"
    _audit(by, "conductor.route_activate", _target(route), details)
    readiness.reset()
    return result


def _prepare_slot0(route: dict[str, Any], conn: Any, now: datetime) -> None:
    """Slot 0 exists before the first pull (the executor creates the others when needed). Never raises."""
    job_id = offsite_ids.pull_job_id(route, 0)
    try:
        jobs = {str(j["id"]): j for j in fetch_sync_job_configs(dict(conn))}
        existing = jobs.get(job_id)
        if existing is not None and not str(existing.get("comment") or "").startswith(MARK):
            return  # someone else's job holds the id: the executor skips the slot
        db.upsert_pull_slot(job_id=job_id, route_id=route["id"], pbs_host=route["dst_host"], store=route["dst_store"],
                            slot=0, at=now)  # fmt: skip
        if existing is None:
            encrypted, verified = sync_exec.route_flags(route["id"])
            pbs_write.create_pull_job(conn, job_id, store=route["dst_store"], remote=route["remote_name"],
                                      remote_store=route["src_store"],
                                      owner=sync_exec.route_owner(route["id"], str(conn["api_token_id"])),
                                      comment=_SLOT_COMMENT, encrypted_only=encrypted, verified_only=verified)  # fmt: skip
    except (APIError, ValueError) as exc:
        logger.warning("Conductor: pull slot 0 of route %s not prepared (the executor tries again): %s", route["id"],
                       executor.short(exc))  # fmt: skip


# --- hand back ---


_IDENTITY = ("store", "ns", "remote", "remote-store", "remote-ns")


def _same_place(job: dict[str, Any], original: dict[str, Any]) -> bool:
    """The job still copies the same thing: store, ns, remote, remote-store, remote-ns as remembered."""
    return all(str(job.get(k) or "") == str(original.get(k) or "") for k in _IDENTITY)


def _differences(job: dict[str, Any], original: dict[str, Any]) -> list[str]:
    """Keys (other than the schedule) whose value differs from what was remembered: reported, not blocking."""
    keys = (set(job) | set(original)) - _IGNORED - set(_IDENTITY)
    return sorted(k for k in keys if job.get(k) != original.get(k))


def hand_back(route_id: int, by: str, now: datetime) -> RouteHandBackResult:
    with db.try_named_lock(_LOCK, str(route_id)) as mine:
        if not mine:
            return RouteHandBackResult(busy=True)
        return _hand_back(route_id, by, now)


def _hand_back(route_id: int, by: str, now: datetime) -> RouteHandBackResult:
    result = RouteHandBackResult()
    route = db.get_conductor_route(route_id)
    if route is None:
        return result
    old = route.get("mode") or "off"
    with db.advisory_lock(CONDUCTOR_LOCK_ID, wait=takeover.LOCK_WAIT) as lock:
        if not lock.acquired:
            result.busy = True
            return result
        # Under the lock to the end: no push or tick between the mode switch, the restores and the removal.
        _restore_all(route, result, now)
    details = (f"mode {old} -> dry_run; restored: {', '.join(result.restored) or '-'}; left as they are:"
               f" {', '.join(result.skipped) or '-'}")  # fmt: skip
    if result.failed:
        details += "; not done: " + "; ".join(result.failed)
    if result.changed:
        details += "; changed since the takeover (schedule restored): " + "; ".join(result.changed)
    if result.emergency_left:
        details += "; emergency sync job left to remove"
    if not result.ok:
        details += "; emergency sync job kept"
    _audit(by, "conductor.route_hand_back", _target(route), details)
    readiness.reset()
    return result


def _restore_all(route: dict[str, Any], result: RouteHandBackResult, now: datetime) -> None:
    route_id = route["id"]
    db.set_route_mode(route_id, "dry_run")  # first: no new pull from now on; running ones run on (D4)
    conn = executor.connection_for(route["dst_host"])
    rows = db.list_route_jobs(route_id, kind="sync_job")
    jobs: dict[str, dict[str, Any]] | None = None
    if conn is not None:
        try:
            jobs = {str(j["id"]): dict(j) for j in fetch_sync_job_configs(dict(conn))}
        except Exception as exc:
            result.failed.append(f"sync jobs unreadable: {executor.short(exc)}")
    else:
        result.failed.append("no PBS connection with a token")
    if jobs is not None and conn is not None:
        for row in rows:
            job_id, original = row["job_id"], dict(row.get("original") or {})
            job = jobs.get(job_id)
            remembered = str(original.get("schedule") or "").strip()
            if job is None and original.get(job_tidy.DELETED):
                # Backup Sentinel deleted it itself (`job_tidy`): created again exactly as remembered.
                try:
                    config = {k: v for k, v in original.items() if k != job_tidy.DELETED}
                    pbs_write.recreate_job(conn, "sync", config)
                except (APIError, ValueError) as exc:
                    result.failed.append(f"{job_id}: {executor.short(exc)}")
                    continue  # the row stays open: the next hand-back tries again
                result.restored.append(job_id)
                db.mark_route_job_restored(row["id"], now)
                continue
            if job is None or str(job.get("schedule") or "").strip():
                # gone, or switched on again by a human: nothing is left without a schedule
                why = "gone" if job is None else "scheduled again"
                logger.warning("Conductor: hand-back of route %s: sync job %s %s since the takeover; left as it is",
                               route_id, job_id, why)  # fmt: skip
                result.skipped.append(job_id)
                db.mark_route_job_restored(row["id"], now)
                continue
            if not _same_place(job, original):
                # it copies something else now: left off, the row stays open (the next hand back sees it)
                logger.warning("Conductor: hand-back of route %s: sync job %s copies another place since the"
                               " takeover; left off", route_id, job_id)  # fmt: skip
                result.skipped.append(job_id)
                result.failed.append(f"{job_id}: store/namespace/remote changed since the takeover, still without"
                                     " a schedule")  # fmt: skip
                continue
            changed = _differences(job, original)
            if changed:  # a comment edit, a re-serialised value, a key a PBS upgrade added: restored and reported
                result.changed.append(f"{job_id}: {', '.join(changed)}")
                logger.info("Conductor: hand-back of route %s: sync job %s changed (%s) since the takeover; its"
                            " schedule is restored", route_id, job_id, ", ".join(changed))  # fmt: skip
            if remembered:
                try:
                    pbs_write.set_job_disabled(conn, "sync", job_id, False, schedule=remembered)
                except (APIError, ValueError) as exc:
                    result.failed.append(f"{job_id}: {executor.short(exc)}")
                    continue  # the row stays open: the next hand-back tries again
            result.restored.append(job_id)
            db.mark_route_job_restored(row["id"], now)
    result.ok = not result.failed
    if result.ok:
        result.emergency_left = not emergency_sync.remove(route_id)
    else:  # a job is still without its schedule: the dead-man's switch stays and keeps being pushed
        executor._notify("offsite_hand_back_incomplete", _target(route), "; ".join(result.failed)[:400])
    if conn is not None:
        _delete_idle_slots(route_id, conn)


def _delete_idle_slots(route_id: int, conn: Any) -> None:
    """Slot jobs neither running nor named by an open own pull (busy ones: the executor, once they ended)."""
    try:
        running = {str(t.get("job_id") or "") for t in fetch_running_tasks(dict(conn))}
        busy = running | {str(r.get("job_id") or "") for r in db.open_own_tasks() if r["kind"] == "sync"}
        jobs = {str(j["id"]) for j in fetch_sync_job_configs(dict(conn))}
        for slot in db.list_pull_slots(route_id):
            if slot["job_id"] in busy:
                continue
            if slot["job_id"] in jobs:
                pbs_write.delete_own_job(conn, "sync", slot["job_id"])
            db.delete_pull_slot(slot["job_id"])
    except Exception as exc:
        logger.warning("Conductor: idle pull slots of route %s not deleted now: %s", route_id, executor.short(exc))
