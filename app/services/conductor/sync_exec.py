"""The executor's part for pulls (stage 4): runs a guest's pull on the offsite PBS of a route switched to
`active`, through one of the route's own pull slot jobs, and aborts own pulls (window end, stop).

`executor._Run.attempt` hands every `start_sync` and every abort of an own sync here (`handles`); `act`
calls `on_tick` once per tick. Every PBS write goes through `pbs_write`.

A start, in this order - any "no" leaves one decision row with its reason and nothing is sent:
1. the route is read again: not `active` → `offsite_route_not_active`;
2. a connection with a token for the offsite PBS; no permission hold (after a 403);
3. what runs on the offsite PBS NOW (a fresh read through a connection that may list every task): a sync of
   the same group (an own run of it, or a run of a slot job prepared for it) → `already_running`; a sync
   that names no group into the group's namespace or above it → `offsite_namespace_pull_running`;
4. a slow end (source or offsite datastore) with a backup running, or with a verify running and a pull at that
   end already - beside a verify exactly one pull (fresh read of that end) → `offsite_end_busy`;
5. at most `pulls_per_direction` pulls into the offsite PBS and out of the source PBS (and at most the target's
   `pulls_per_link` own pulls from this one source PBS, where set), counting what runs
   and what this tick started (`guard_one_start`);
6. a free slot `0 … min(pulls_per_direction, MAX_SLOTS) − 1`: its job neither running nor named by an open
   own pull → else `offsite_no_free_slot`; a slot job that does not exist yet is created (row first); a job
   with a slot's id that is not Backup Sentinel's (no MARK) is never touched (`offsite_slot_scheduled` when an own
   one carries a schedule);
7. the group's owner, read fresh (owners are mixed within a namespace); no group yet → the route owner;
   unreadable → `offsite_owner_unreadable`;
8. the switches read again (route mode, global stop/pause, maintenance of both PBS, `cluster_held`) →
   `held_by_switch`; the slot row is written (group, owner) BEFORE the job is prepared; the switches again;
   then the run. A UPID → an own task (route, job, source, the newest pullable source snapshot); no UPID or
   no answer → an own task of unknown outcome (adopted next tick from the running `syncjob` of the same
   token); a refusal → a failed own task (back-off; a 403 holds pulls on that PBS for an hour).

An abort (the planner's, at window end) only of an own open pull the observation shows running, once,
through the connection that started it; the writer refuses a run of another auth-id (it then runs to its
end; logged once). `on_tick`: a global stop or a cluster's stop (both read fresh) aborts own pulls (once
each); overdue groups are announced; idle slot jobs are deleted - of a route no longer `active` at once, of an
active route once the slot has been idle for `SLOT_IDLE_GRACE` (so the PBS lists no pull job that only shows
an old run; the next pull creates its slot job again, step 6).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app import db
from app.services.api_client import APIError
from app.services.conductor import dryrun, estimates, executor, observer, offsite_ids, offsite_observe, pbs_write
from app.services.conductor.model import Action, GroupKey, State
from app.services.conductor.settings import LINE_MBIT, MARK
from app.services.pbs import fetch_group_owner, fetch_sync_job_configs

logger = logging.getLogger(__name__)

ROUTE_NOT_ACTIVE = "offsite_route_not_active"
NO_FREE_SLOT = "offsite_no_free_slot"
NAMESPACE_PULL_RUNNING = "offsite_namespace_pull_running"
END_BUSY = "offsite_end_busy"
OWNER_UNREADABLE = "offsite_owner_unreadable"
SLOT_SCHEDULED = "offsite_slot_scheduled"
BACKED_OFF = "offsite_backed_off"  # an own pull of the group failed just now (settled this tick, after the plan)
CLUSTER_STOP = "offsite_cluster_stop"  # the guest's cluster was stopped: its own pulls are aborted
# The plan saw the state before this tick's settle: an own pull of the group ended OK since the route's cycle start.
PULLED_THIS_CYCLE = "offsite_pulled_this_cycle"
REASONS = (
    ROUTE_NOT_ACTIVE, NO_FREE_SLOT, NAMESPACE_PULL_RUNNING, END_BUSY, OWNER_UNREADABLE, SLOT_SCHEDULED, BACKED_OFF,
    CLUSTER_STOP, PULLED_THIS_CYCLE,
)  # fmt: skip
ROOT_OWNER = "root@pam"  # a sync job without `owner` writes as root@pam (PBS source)
OVERDUE_AFTER = timedelta(days=7)
CLUSTER_STOP_DETAIL = "aborted: cluster_stop"  # executor.ABORT_PREFIX + the reason (literal: import order)
_SLOT_COMMENT = "pull slot - run by Sentinel, do not edit"


def cluster_held(cluster_id: int | None, now: datetime) -> bool:
    """Whether the guest's cluster holds its pulls right now, read again before every write from stage 3's
    per-cluster switches: stopped, or paused until later than `now`, or in a maintenance window of the cluster. A
    guest of no cluster is not held here (the planner never plans its pull). Raises when the switches are
    unreadable (the caller holds the pull)."""
    if cluster_id is None:
        return False
    clusters, _nodes = observer.cluster_switches(now)
    pause, stopped = clusters.get(cluster_id, (None, False))
    if stopped or (pause is not None and pause > now):
        return True
    return observer.maintenance_now(cluster_id, now) is not None


# --- small helpers ---


def _ns_covers(parent: str, ns: str) -> bool:
    return parent == "" or ns == parent or ns.startswith(parent + "/")


def _label(*parts: str) -> str:
    return "/".join(p for p in parts if p)


def route_owner(route_id: int, fallback: str) -> str:
    """The owner a group new on the offsite datastore gets: the emergency job's owner, else the owner of the
    route's first taken-over sync job (absent: root@pam, as PBS does), else `fallback` (the token's id: a
    route that had no job)."""
    rows = db.list_route_jobs(route_id)
    for kind in ("emergency_sync", "sync_job"):
        for row in rows:
            if row["kind"] == kind:
                owner = (row.get("original") or {}).get("owner")
                return str(owner) if owner else ROOT_OWNER
    return fallback


def route_flags(route_id: int) -> tuple[bool, bool]:
    """(encrypted_only, verified_only) of the route's taken-over job (live: both true on every real job);
    without one: both true. An absent key is PBS's default, false."""
    for row in db.list_route_jobs(route_id, kind="sync_job"):
        original = row.get("original") or {}
        return bool(original.get("encrypted-only", False)), bool(original.get("verified-only", False))
    return True, True


@dataclass
class _Tick:
    """What this module keeps for one executor tick."""

    jobs: dict[str, dict[str, dict[str, Any]] | None] = field(default_factory=dict)  # host -> sync job configs
    started_into: dict[str, int] = field(default_factory=dict)
    started_out_of: dict[str, int] = field(default_factory=dict)
    started_on_link: dict[tuple[str, str], int] = field(default_factory=dict)  # (source host, target host)
    started_at: dict[tuple[str, str], int] = field(default_factory=dict)  # datastore (either end) -> pulls
    used_slots: set[str] = field(default_factory=set)


def _tick(run: Any) -> _Tick:
    found = run.__dict__.get("_offsite")
    if found is None:
        found = run.__dict__["_offsite"] = _Tick()
    return found


def _jobs(run: Any, host: str, conn: Mapping[str, Any]) -> dict[str, dict[str, Any]] | None:
    tick = _tick(run)
    if host not in tick.jobs:
        try:
            tick.jobs[host] = {str(j["id"]): j for j in fetch_sync_job_configs(dict(conn))}
        except Exception as exc:
            logger.warning("Conductor: sync jobs of PBS %s unreadable (%s); no pull started there", host, exc)
            tick.jobs[host] = None
    return tick.jobs[host]


def _newest_pullable(state: State, key: GroupKey) -> datetime | None:
    snaps = [s for s in state.snaps.get(key, ()) if s.ended is not None and s.verified is not None and s.encrypted]
    return max((s.time for s in snaps), default=None)


def handles(action: Action, run: Any) -> bool:
    """A pull start, or an abort of an own open pull."""
    if action.kind == "start_sync":
        return True
    if action.kind == "abort":
        own = run.own.get(action.upid)
        return own is not None and own["kind"] == "sync"
    return False


def attempt(run: Any, action: Action) -> None:
    if action.kind == "abort":
        _abort(run, action)
    else:
        _start(run, action)


# --- start ---


def _route(action: Action) -> dict[str, Any] | None:
    return db.get_conductor_route(action.route_id) if action.route_id is not None else None


def _switches_hold(run: Any, action: Action) -> bool:
    """Right before a write: the route's switch, the global switches, maintenance of both PBS and the cluster's
    hold, read again from the database."""
    try:
        route = _route(action)
        pause, stopped, maintenance = observer._switches(run.now)
        held_cluster = cluster_held(action.cluster_id, run.now)
    except Exception:
        logger.exception("Conductor: switches unreadable; pull of %s not started", action.group)
        run.row(action, reason=executor.RECHECK_FAILED)
        return True
    if route is None or route.get("mode") != "active":
        run.row(action, reason=ROUTE_NOT_ACTIVE)
        return True
    hosts = {action.ds[0], action.src[0] if action.src else ""}
    held = [u for u in (pause, *(maintenance.get(h) for h in hosts)) if u is not None and u > run.now]
    if stopped or held or held_cluster:
        run.row(action, reason=executor.HELD_BY_SWITCH)
        return True
    return False


def _target_of(t: Mapping[str, Any], run: Any, slots: Mapping[str, Mapping[str, Any]]) -> tuple[str, str]:
    """(namespace, group) a running sync pulls into: an own run's, a slot job's prepared group, else its
    namespace and "" (a job that names no group)."""
    own = run.own.get(t["upid"])
    if own is not None and own["kind"] == "sync":
        return own["ns"] or "", own["grp"] or ""
    slot = slots.get(t.get("job_id") or "")
    if slot is not None and slot.get("grp"):
        return slot["ns"] or "", str(slot["grp"])
    return t["ns"], ""


def _end_busy(run: Any, ds: tuple[str, str], running: list[dict[str, Any]] | None) -> bool | None:
    """A slow datastore with a backup running, or with a verify running and a pull beside it already - beside a
    verify exactly one pull runs (the planner's `_sync_end_ok`). None: cannot tell. The pulls counted: syncs
    running into `ds`, own open pulls reading it, and what this tick started at either end."""
    if not db.get_conductor_datastore(*ds).get("slow"):
        return False
    if running is None:
        return None
    here = {t["kind"] for t in running if t["store"] == ds[1]}
    if "backup" in here:
        return True
    if "verify" not in here:
        return False
    into = sum(1 for t in running if t["kind"] == "sync" and t["store"] == ds[1])
    out_of = sum(
        1 for own in run.own.values()
        if own["kind"] == "sync" and (own.get("src_host"), own.get("src_store")) == ds
    )  # fmt: skip
    return into + out_of + _tick(run).started_at.get(ds, 0) > 0


def _running_of(run: Any, host: str) -> list[dict[str, Any]] | None:
    conn = run.by_host.get(host)
    if conn is None:
        return None
    return run.running(host, conn)


def _record(run: Any, action: Action, conn: Mapping[str, Any], job_id: str, *, upid: str = "", ended: bool = False,
            ok: bool | None = None, detail: str = "", snapshot: datetime | None = None) -> int | None:  # fmt: skip
    try:
        return db.record_own_task(
            pbs_host=action.ds[0],
            store=action.ds[1],
            ns=action.ns,
            grp=action.group,
            kind="sync",
            upid=upid,
            started_at=run.now,
            ended_at=run.now if ended else None,
            ok=ok,
            detail=detail,
            snapshot_time=snapshot,
            pbs_connection_id=conn["id"],
            src_host=action.src[0] if action.src else "",
            src_store=action.src[1] if action.src else "",
            src_ns=action.src_ns,
            route_id=action.route_id,
            job_id=job_id,
        )
    except Exception:
        if upid:
            logger.error("Conductor: pull %s was STARTED on PBS but could not be recorded; its slot row names the"
                         " group, so it occupies it and is never aborted, and it is not started again", upid,
                         exc_info=True)  # fmt: skip
        else:
            logger.exception("Conductor: recording the pull of %s failed", _label(*action.ds, action.ns, action.group))
        return None


def _failed(run: Any, action: Action, conn: Mapping[str, Any], job_id: str, exc: BaseException) -> None:
    if isinstance(exc, APIError) and exc.status == 403:
        detail = executor.PERMISSION
        executor.readiness.reset()
        executor._permission_held[("sync", action.ds)] = run.now + executor.PERMISSION_HOLD
    elif isinstance(exc, ValueError):
        detail = f"refused: {exc}"[:200]
    else:
        detail = executor.short(exc)
    logger.warning("Conductor: pull of %s refused: %s", _label(*action.ds, action.ns, action.group), detail)
    task_id = _record(run, action, conn, job_id, ended=True, ok=False, detail=detail)
    run.row(action, task_id=task_id)


def _free_slot(
    run: Any, action: Action, route: Mapping[str, Any], conn: Mapping[str, Any], running: list[dict[str, Any]]
) -> tuple[str | None, str | None]:
    """(slot job id, None) of a free slot, created when missing; or (None, reason)."""
    jobs = _jobs(run, action.ds[0], conn)
    if jobs is None:
        return None, executor.RECHECK_FAILED
    limit = min(int(run.obs.state.pulls_per_direction.get(action.ds[0], 1)), offsite_ids.MAX_SLOTS)
    busy = {str(t.get("job_id") or "") for t in running} | {
        str(r.get("job_id") or "") for r in db.open_own_tasks() if r["kind"] == "sync"
    }
    tick = _tick(run)
    stored = {s["job_id"] for s in db.list_pull_slots(route["id"])}
    reason = NO_FREE_SLOT
    for slot in range(max(1, limit)):
        job_id = offsite_ids.pull_job_id(route, slot)
        if job_id in busy or job_id in tick.used_slots:
            continue
        job = jobs.get(job_id)
        if job is not None and not str(job.get("comment") or "").startswith(MARK):
            continue  # a job of someone else under this id: never touched
        if job is not None and str(job.get("schedule") or "").strip():
            reason = SLOT_SCHEDULED  # an own slot job with a schedule (edited by a human): not used
            continue
        if job is None:
            db.upsert_pull_slot(job_id=job_id, route_id=route["id"], pbs_host=action.ds[0], store=action.ds[1],
                                slot=slot, at=run.now)  # fmt: skip
            encrypted, verified = route_flags(route["id"])
            pbs_write.create_pull_job(
                conn,
                job_id,
                store=action.ds[1],
                remote=str(route["remote_name"]),
                remote_store=str(route["src_store"]),
                owner=route_owner(route["id"], str(conn["api_token_id"])),
                comment=_SLOT_COMMENT,
                encrypted_only=encrypted,
                verified_only=verified,
            )
            jobs[job_id] = {"id": job_id, "comment": MARK}
        elif job_id not in stored:
            db.upsert_pull_slot(job_id=job_id, route_id=route["id"], pbs_host=action.ds[0], store=action.ds[1],
                                slot=slot, at=run.now)  # fmt: skip
        tick.used_slots.add(job_id)
        return job_id, None
    return None, reason


def _group_pulls(run: Any, action: Action) -> list[dict[str, Any]]:
    return [
        r
        for r in db.list_own_tasks(run.now - timedelta(days=2))
        if r["kind"] == "sync"
        and (r["pbs_host"], r["store"], r["ns"] or "", r["grp"] or "") == (*action.ds, action.ns, action.group)
    ]


def _backed_off(run: Any, action: Action, rows: list[dict[str, Any]] | None = None) -> bool:
    """The plan saw an observation from before this tick's settle: an own pull of the group that failed (or
    whose outcome stayed unknown) since is backed off here as the observer will next tick."""
    rows = _group_pulls(run, action) if rows is None else rows
    until = observer.backoff_until((r["started_at"], r["ended_at"], r["ok"]) for r in rows)
    return until is not None and until > run.now


def _open_or_pulled(run: Any, action: Action, rows: list[dict[str, Any]]) -> str | None:
    """Read after this tick's settle (the plan saw the state before it): an own pull of the group still open
    (not settled, or of unknown outcome) -> already_running; one that ended OK since the route's cycle start ->
    offsite_pulled_this_cycle. Never two pulls of one group per cycle, also when the plan came too early. A pull
    that copied nothing (its log read: no volume) stands for the cycle as the observation counts it
    (offsite_observe (c)): not once a source snapshot became pullable after it - until v4.35.0 this guard still
    refused the pull the plan then owed."""
    if any(r["ended_at"] is None for r in rows):
        return executor.ALREADY_RUNNING
    route = next((r for r in run.obs.state.routes if r.id == action.route_id), None)
    key = (*action.ds, action.ns, action.group)
    if route is not None and any(
        r["ok"]
        and r["ended_at"] >= route.cycle_start
        and not (r.get("pull_fetched") == [] and offsite_observe.pullable_since(run.obs.state, key, r["ended_at"]))
        for r in rows
    ):
        return PULLED_THIS_CYCLE
    return None


def _start(run: Any, action: Action) -> None:
    route = _route(action)
    if route is None or route.get("mode") != "active":
        run.row(action, reason=ROUTE_NOT_ACTIVE)
        return
    if run._held("sync", action):
        return
    rows = _group_pulls(run, action)
    if _backed_off(run, action, rows):
        run.row(action, reason=BACKED_OFF)
        return
    if (reason := _open_or_pulled(run, action, rows)) is not None:
        run.row(action, reason=reason)
        return
    conn = run._conn(action)
    if conn is None:
        return
    host, store = action.ds
    running = run.running(host, conn)
    if running is None:
        run.row(action, reason=executor.RECHECK_FAILED)
        return
    slots = {s["job_id"]: s for s in db.list_pull_slots()}
    for t in running:
        if t["kind"] != "sync" or t["store"] != store:
            continue
        ns, group = _target_of(t, run, slots)
        if group and (ns, group) == (action.ns, action.group):
            logger.info("Conductor: a pull of %s already runs; not started again", action.group)
            run.row(action, reason=executor.ALREADY_RUNNING)
            return
        if not group and _ns_covers(ns, action.ns):
            run.row(action, reason=NAMESPACE_PULL_RUNNING)
            return
    src_running = _running_of(run, action.src[0]) if action.src else None
    for ds, rows in ((action.ds, running), (action.src, src_running)):
        if ds is None:
            continue
        busy = _end_busy(run, ds, rows)
        if busy is None:
            run.row(action, reason=executor.RECHECK_FAILED)
            return
        if busy:
            run.row(action, reason=END_BUSY)
            return
    limits = run.obs.state.pulls_per_direction
    tick = _tick(run)
    into = sum(1 for t in running if t["kind"] == "sync") + tick.started_into.get(host, 0)
    out_of = tick.started_out_of.get(action.src[0], 0) if action.src else 0
    if into >= limits.get(host, 1) or (action.src and out_of >= limits.get(action.src[0], 1)):
        run._guard(("pull", host), f"more pulls into {host} than allowed in one tick held back")
        run.row(action, reason=executor.GUARD_ONE_START)
        return
    if action.src and (on_link := run.obs.state.pulls_per_link.get(host)) is not None:
        # The limit per link, counted live: Backup Sentinel's own pulls from this source (their slot job names the route).
        from_src = {r["id"] for r in db.list_conductor_routes() if r["src_host"] == action.src[0]}
        link = (action.src[0], host)
        live = sum(
            1 for t in running
            if t["kind"] == "sync" and (slots.get(t.get("job_id") or "") or {}).get("route_id") in from_src
        )  # fmt: skip
        if live + tick.started_on_link.get(link, 0) >= on_link:
            run._guard(("pull-link", link), f"more pulls from {action.src[0]} into {host} than allowed held back")
            run.row(action, reason=executor.GUARD_ONE_START)
            return
    if _switches_hold(run, action):  # read again before the first write (a slot job may be created next)
        return
    try:
        job_id, reason = _free_slot(run, action, route, conn, running)
    except (APIError, ValueError) as exc:
        logger.warning("Conductor: pull slot of route %s could not be created: %s", route["id"], executor.short(exc))
        run.row(action, reason=executor.RECHECK_FAILED)
        return
    if job_id is None:
        run.row(action, reason=reason)
        return
    try:
        owner = fetch_group_owner(dict(conn), store, action.ns, action.group)
    except Exception as exc:
        logger.warning("Conductor: owner of %s unreadable (%s); not pulled", _label(*action.ds, action.ns,
                       action.group), exc)  # fmt: skip
        run.row(action, reason=OWNER_UNREADABLE)
        return
    owner = owner or route_owner(route["id"], str(conn["api_token_id"]))
    if _switches_hold(run, action):  # again right before the slot row and the PUT
        return
    encrypted, verified = route_flags(route["id"])
    try:
        db.prepare_pull_slot(job_id, ns=action.ns, remote_ns=action.src_ns, grp=action.group, owner=owner, at=run.now)
        pbs_write.prepare_pull(conn, job_id, store=store, remote=str(route["remote_name"]),
                               remote_store=str(route["src_store"]), ns=action.ns, remote_ns=action.src_ns,
                               group=action.group, owner=owner,
                               rate_in=str(route.get("rate_in") or ""), encrypted_only=encrypted,
                               verified_only=verified)  # fmt: skip
    except (APIError, ValueError) as exc:
        if executor._unknown(exc):  # the job may be prepared or not: nothing run; the next tick prepares again
            logger.warning("Conductor: preparing the pull of %s: no answer (%s); not run", action.group, exc)
            run.row(action, reason=executor.OUTCOME_UNKNOWN)
            return
        _failed(run, action, conn, job_id, exc)
        return
    if _switches_hold(run, action):
        return
    tick.started_into[host] = tick.started_into.get(host, 0) + 1
    for end in (action.ds, action.src):
        if end is not None:
            tick.started_at[end] = tick.started_at.get(end, 0) + 1
    if action.src:
        tick.started_out_of[action.src[0]] = tick.started_out_of.get(action.src[0], 0) + 1
        link = (action.src[0], host)
        tick.started_on_link[link] = tick.started_on_link.get(link, 0) + 1
    snapshot = _newest_pullable(run.obs.state, (*action.src, action.src_ns, action.group)) if action.src else None
    try:
        upid = pbs_write.run_pull(conn, job_id, expect={
            "store": store, "remote": str(route["remote_name"]), "remote_store": str(route["src_store"]),
            "ns": action.ns, "remote_ns": action.src_ns, "group": action.group, "owner": owner,
            "encrypted_only": encrypted, "verified_only": verified,
        })  # fmt: skip
    except (APIError, ValueError) as exc:
        if executor._unknown(exc):
            logger.warning("Conductor: pull of %s: no answer (%s); outcome unknown", action.group, exc)
            task_id = _record(run, action, conn, job_id, detail=executor.UNKNOWN, snapshot=snapshot)
            run.row(action, task_id=task_id, reason=executor.OUTCOME_UNKNOWN)
            return
        _failed(run, action, conn, job_id, exc)
        return
    if upid is None:  # PBS answered without a task id (LF 7/13): adopted from the running syncjob next tick
        logger.info("Conductor: pull of %s started without a task id in the answer; outcome unknown", action.group)
        task_id = _record(run, action, conn, job_id, detail=executor.UNKNOWN, snapshot=snapshot)
        run.row(action, task_id=task_id, reason=executor.OUTCOME_UNKNOWN)
        return
    task_id = _record(run, action, conn, job_id, upid=upid, snapshot=snapshot)
    seconds, basis = _estimated(run, action, tick)
    if basis is not None:  # a first pull, guessed by size: what it assumed, for the next guess
        db.note_own_task_estimate(task_id, *basis)
    run.row(action, seconds=seconds, upid=upid, task_id=task_id)


def _estimated(run: Any, action: Action, tick: Any) -> tuple[int, tuple[int, int] | None]:
    """(seconds, (bytes, bit/s) or None) of the pull just started. A first pull's guess by size shares the line
    with the pulls started beside it in this tick too (the observed state does not show them yet)."""
    state = run.obs.state
    seconds = dryrun.expected_seconds(action, state, run.obs)
    basis = state.sync_est_basis.get((*action.ds, action.ns, action.group))
    if basis is None or not action.src:
        return seconds, None
    size, bps = basis
    dst, src = action.ds[0], action.src[0]
    # the pulls started beside it in its own direction (itself is among both counts)
    into, out_of = tick.started_into.get(dst, 0) - 1, tick.started_out_of.get(src, 0) - 1
    now_bps = estimates.line_share(state.tasks, state.line_mbit, dst, src, LINE_MBIT, max(0, into), max(0, out_of))
    return max(1, int(seconds * bps / max(1, now_bps))), (size, now_bps)


# --- abort ---


def _send_abort(run: Any, own: Mapping[str, Any], detail: str) -> bool:
    conn = run.by_id.get(own["pbs_connection_id"])
    if conn is None:
        return False
    upid = own["upid"]
    try:
        pbs_write.abort_own_pull(conn, upid, auth_id=str(conn["api_token_id"]))
    except ValueError as exc:  # not a sync job run, or another auth-id started it: it runs to its end
        if upid not in executor._abort_logged:
            executor._abort_logged[upid] = run.now
            logger.warning("Conductor: abort of pull %s refused by the writer; it runs to its end: %s", upid, exc)
            executor._notify("offsite_pull_not_aborted", _label(own["pbs_host"], own["store"], own["ns"], own["grp"]),
                             f"{detail}: {exc}"[:400])  # fmt: skip
        return False
    except APIError as exc:
        if upid not in executor._abort_logged:
            executor._abort_logged[upid] = run.now
            logger.warning("Conductor: abort of pull %s failed: %s", upid, executor.short(exc))
            executor._notify("offsite_pull_not_aborted", _label(own["pbs_host"], own["store"], own["ns"], own["grp"]),
                             f"{detail}: {executor.short(exc)}"[:400])  # fmt: skip
        return False
    try:
        db.note_own_task(own["id"], detail)
    except Exception:
        logger.exception("Conductor: abort of %s sent but not noted", upid)
    return True


def _abort(run: Any, action: Action) -> None:
    task = next((t for t in run.obs.state.tasks if t.upid == action.upid), None)
    own = run.own.get(action.upid)
    if task is None or not task.ours or task.kind != "sync" or own is None or own["kind"] != "sync":
        run.row(action, reason=executor.NOT_ABORTABLE)
        return
    if str(own["detail"] or "").startswith(executor.ABORT_PREFIX):
        run.row(action, task_id=own["id"], reason=executor.ABORT_SENT)
        return
    if _send_abort(run, own, f"{executor.ABORT_PREFIX}: {action.reason}"[:200]):
        run.row(action, task_id=own["id"])
    else:
        run.row(action, task_id=own["id"], reason=executor.ABORT_FAILED)


def _abort_all(run: Any, rows: Iterable[Mapping[str, Any]], detail: str, reason: str) -> None:
    for own in rows:
        if str(own["detail"] or "").startswith(executor.ABORT_PREFIX):
            continue
        action = Action(kind="abort", ds=(own["pbs_host"], own["store"]), ns=own["ns"], group=own["grp"],
                        upid=own["upid"], reason=reason)  # fmt: skip
        if _send_abort(run, own, detail):
            run.row(action, task_id=own["id"])


# --- once per tick ---


def overdue_groups(state: State) -> list[GroupKey]:
    """Offsite groups of guests on an ACTIVE route whose newest pullable source snapshot is not offsite and whose
    last successful pull lies before the route's cycle start minus 7 days (or never)."""
    routes = {r.id: r for r in state.routes if r.mode == "active"}
    out = []
    for g in state.guests:
        r = routes.get(g.route_id) if g.route_id is not None else None
        if r is None or g.offsite is None or g.target is None:
            continue
        newest = _newest_pullable(state, g.target)
        if newest is None or any(s.time == newest and s.ended is not None for s in state.snaps.get(g.offsite, ())):
            continue
        last = state.last_sync.get(g.offsite)
        if last is None or last < r.cycle_start - OVERDUE_AFTER:
            out.append(g.offsite)
    return sorted(set(out))


def on_tick(run: Any) -> None:
    """Stop aborts own pulls; overdue groups are announced; idle slot jobs of routes not active are deleted."""
    state = run.obs.state
    pulls = sorted((r for r in run.own.values() if r["kind"] == "sync"), key=lambda r: r["id"])
    if pulls:
        _abort_on_stop(run, pulls)
    for key in overdue_groups(state):
        executor._notify("offsite_overdue", _label(*key))
    _delete_idle_slots(run)


def _abort_on_stop(run: Any, pulls: list[Mapping[str, Any]]) -> None:
    """The global stop, else a cluster's stop, read fresh (as stage 3's backups do): the global stop aborts every
    own pull (`global_stop`), a cluster's stop the own pulls of its guests' offsite groups (`offsite_cluster_stop`).
    A pause aborts nothing. Switches unreadable: the observation's (read at the start of the tick)."""
    state = run.obs.state
    try:
        _pause, global_stopped, _maintenance = observer._switches(run.now)
        clusters, _nodes = observer.cluster_switches(run.now)
        stopped = {cid for cid, (_p, stop) in clusters.items() if stop}
    except Exception:
        logger.exception("Conductor: switches unreadable; the observed stop decides the abort of own pulls")
        global_stopped = state.global_stopped
        stopped = {c.id for c in state.clusters if c.stopped}
    if global_stopped:
        _abort_all(run, pulls, executor.STOP_DETAIL, executor.GLOBAL_STOP)
        return
    if stopped:
        keys = {g.offsite for g in state.guests if g.cluster_id in stopped and g.offsite}
        mine = [r for r in pulls if (r["pbs_host"], r["store"], r["ns"] or "", r["grp"] or "") in keys]
        _abort_all(run, mine, CLUSTER_STOP_DETAIL, CLUSTER_STOP)


SLOT_IDLE_GRACE = timedelta(minutes=30)
_idle_since: dict[str, datetime] = {}  # slot job id of an active route -> the first tick that saw it idle


def reset_idle() -> None:
    _idle_since.clear()


def _delete_idle_slots(run: Any) -> None:
    try:
        slots = db.list_pull_slots()
        if not slots:
            return
        modes = {r["id"]: r.get("mode") for r in db.list_conductor_routes()}
        open_jobs = {str(r.get("job_id") or "") for r in db.open_own_tasks() if r["kind"] == "sync"}
    except Exception:
        logger.exception("Conductor: pull slots unreadable")
        return
    running_jobs = {t.job_id for t in run.obs.state.tasks if t.job_id}
    used = _tick(run).used_slots
    for job_id in set(_idle_since) - {s["job_id"] for s in slots}:
        del _idle_since[job_id]
    for slot in slots:
        active = modes.get(slot["route_id"]) == "active"
        if slot["job_id"] in open_jobs | running_jobs | used:
            _idle_since.pop(slot["job_id"], None)
            continue
        if active and run.now - _idle_since.setdefault(slot["job_id"], run.now) < SLOT_IDLE_GRACE:
            continue
        conn = run.by_host.get(slot["pbs_host"])
        if conn is None:
            continue
        try:
            jobs = _jobs(run, slot["pbs_host"], conn)
            if jobs is None:
                continue
            fresh = run.running(slot["pbs_host"], conn)
            if fresh is None or any(t.get("job_id") == slot["job_id"] for t in fresh):
                continue
            route = db.get_conductor_route(slot["route_id"])  # read again right before the delete
            if (route is not None and route.get("mode") == "active") != active:
                continue
            if slot["job_id"] in jobs:
                pbs_write.delete_own_job(conn, "sync", slot["job_id"])
                jobs.pop(slot["job_id"], None)  # this tick's list: a start after this creates the job again
            db.delete_pull_slot(slot["job_id"])
            _idle_since.pop(slot["job_id"], None)
        except (APIError, ValueError) as exc:
            logger.warning("Conductor: idle pull slot %s not deleted: %s", slot["job_id"], executor.short(exc))
